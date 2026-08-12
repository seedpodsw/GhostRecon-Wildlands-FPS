#!/usr/bin/env python3
"""
FPS driver — frame-synced camera (kills shadow/HUD flicker)
Last Rites / TU24 play release (was v17).

Why v16 still flickered
-----------------------
External WriteProcessMemory on cam+0x30/+0x70 races the game's per-frame
view / shadow / UI cameras. Props improved with dual-slot spam; shadows
and HUD still tore.

This build
----------
1) Crash-safe head hide (sil-skip on HeadRender + skip draw/enable + head_fn_mem).
2) Hook hot cam-copy 0xDB67A56; Python fills eye/bias/yaw state, hook applies
   same-frame to cam + optional body basis (no external cam WPM).
3) On foot: body-root eye — hard XY when still, soft-track while moving
   (async hard-track shook the cam). Soft Z for crouch.
4) Standing look→body yaw via hook copy only. Off while move / loot / veh.
5) RMB ADS: keep FPS through the aim blend, then pause for scope/zoom UI;
   head stays hidden the whole time.
6) Vehicles: cabin eye from player root + body basis (left/fwd into LHD
   driver seat). Head bone is roof-high and biased right — do not use it.
"""
import atexit
import ctypes
import ctypes.wintypes as wt
import math
import struct
import subprocess
import time


user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.ReadProcessMemory.argtypes = [
    wt.HANDLE, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)
]
kernel32.WriteProcessMemory.argtypes = [
    wt.HANDLE, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)
]
kernel32.VirtualProtectEx.argtypes = [
    wt.HANDLE, ctypes.c_uint64, ctypes.c_size_t, wt.DWORD, ctypes.POINTER(wt.DWORD)
]

CAM_PTR = 0x4BC22A0
ENT_LIST = 0x4BA7150
HEAD_CMP_SITE = 0x146C755F  # cmp [rbx+30],0 — fires even when draw calls are skipped
DRAW_CALL_SITE = 0x146C757C
ENABLE_CALL_SITE = 0x146C75A0
# Past DRAW/ENABLE and the trailing [rdx+0x1b0] call — sil=1 still hit that one.
HEAD_RENDER_EXIT = 0x146C75E2
# Child mesh hide byte (same pattern as Breakpoint / live comps @+0x54).
HEAD_HIDE_FLAG = 0xE5
# Local player head only. 0x29F3AE0 is a type-sibling that floods cmp-capture
# with a non-head object (arr in module, count garbage) → head=no, mesh visible.
HEAD_TYPE_RVAS = (0x29F3940,)
# Cold leftover from old CT; hot path confirmed live:
CAM_HOOK_COLD = 0xC05D149
CAM_HOOK = 0xDB67A56
CAVE_RVA = 0x13740600
# FOV final-store sites (TU24) — movss [rax+0x38],xmm0 (Tavreth FOV2-style path).
# More than two: earlier pair often never hit the active view camera.
FOV_SITES = (
    0xC0956F0,   # copy [rcx+38] -> [rax+38] (FOV2 analogue)
    0x1469C938,  # store after cam helper
    0xC061C7C,   # constant FOV store
    0x81F0721,   # scaled FOV into [rax+38]
    0x1469B7F8,  # addss into [rax+38]
)
FOV_ORIG = bytes.fromhex("F30F114038")  # movss [rax+38], xmm0
# Tavreth FOV1: if fov > base: fov = (fov-base)*scale + base (keeps sprint kick).
FOV_BASE = 0.815  # same threshold as original FOV1multiplier+4
FOV_SCALE = 1.55  # default FPS widen (was 1.38; too subtle / often no visual)
FOV_STEP = 0.08
FOV_MIN, FOV_MAX = 1.00, 2.20
# Cave FOV block @ +0x780: scale, base, hits, pad, fov_obj, last_raw
FOV_OFF_SCALE = 0x780
FOV_OFF_BASE = 0x784
FOV_OFF_HITS = 0x788
FOV_OFF_OBJ = 0x790
FOV_OFF_RAW = 0x798
FOV_STUB_OFF = 0x800
EYE_STAND = 1.70
# Crouch root is higher; 1.05 sat in the chest after ADS exit. Nudge up a hair.
EYE_CROUCH = 1.12
# Prone: pelvis≈ground; head is ahead on XY, not +1.7 Z (that floats above body).
# Head bone keeps standing dz even when flat — build eye from root+fwd.
EYE_PRONE = 0.28
PRONE_FWD = 0.62
# Seated eye — cabin/heli upright; lean profile for bikes / banked craft.
EYE_VEHICLE = 0.74
EYE_BIKE = 0.62
# Viewmodel framing: horizontal view-forward + world-down.
# Full look-vector dives into neck/chest when pitched; flatten Z.
LOOK_FWD = 0.28
LOOK_DOWN = 0.06
# Crouch fills more of the near FOV — push farther out of the torso mesh.
LOOK_FWD_CROUCH = 0.38
LOOK_DOWN_CROUCH = 0.10
# Extra push while ADS (body-stable eye — head bone jitters during aim anim).
LOOK_FWD_ADS = 0.34
LOOK_DOWN_ADS = 0.08
LOOK_FWD_ADS_CROUCH = 0.42
LOOK_DOWN_ADS_CROUCH = 0.12
# Cabin (car / truck / heli): push eye forward out of torso/face mesh.
VEH_SEAT_LEFT = -0.04
VEH_SEAT_FWD = 0.14
LOOK_FWD_VEH = 0.30
LOOK_DOWN_VEH = 0.05
# Extra position nudge published as bias while seated (cabin).
VEH_BIAS_FWD = 0.12
VEH_BIAS_DOWN = 0.04
# Bike / lean: toward bars/wheel (already clear of the back).
VEH_BIKE_LEFT = 0.00
VEH_BIKE_FWD = 0.26
LOOK_FWD_BIKE = 0.32
LOOK_DOWN_BIKE = 0.08
VEH_BIKE_BIAS_FWD = 0.10
VEH_BIKE_BIAS_DOWN = 0.05
# Detect bike even when upright: torso tuck (fwd tips down) or banked up.
VEH_LEAN_UP_Z = 0.92
VEH_BIKE_TUCK_FZ = -0.10
# Wide cabin FOV — cars + helis; bikes a touch tighter.
FOV_SCALE_VEH = 1.68
FOV_SCALE_BIKE = 1.60
# state+0xA0: left, seat_fwd, eye_z, look_fwd, look_down (5x f32)
VEH_SEAT_STATE = 0xA0
# Hold windows: aim/move/loot anims thrash bones; keep body eye through them.
ADS_HOLD_S = 0.28
# Keep FPS eye through the shoulder-cam blend; pause only once the game
# ADS/scope cam is ready. Instant pause flashes 3rd person before the scope.
ADS_PAUSE_DELAY_S = 0.14
# After scope release: snap bias/eye (ease-from-zero left cam in the crouch mesh).
ADS_EXIT_SNAP_S = 0.20
MOVE_HOLD_S = 0.45
# Hold-E loot yaws toward the crate — pause look→body or the view spins 360°.
INTERACT_HOLD_S = 0.55
# Re-apply head hide this often (game re-enables draw bits while driving/prone).
# Every tick — face bits pop back in fast on Last Rites.
HEAD_HIDE_EVERY = 1
# Soft look→body yaw (standing only). Low alpha = less mesh micro-shake.
BODY_YAW_SMOOTH = 0.14
# Ignore tiny look noise so we don't republish yaw every tick.
BODY_YAW_MIN_DOT = 0.9997
# Body eye: hard XY when still. Soft XY while moving. NEVER soft world-Z —
# crouch raises the root while eh drops; blending world-Z buried the cam.
EYE_MOVE_XY = 0.55
EYE_EH_SMOOTH = 0.50       # settled height-offset chase
EYE_EH_STANCE = 0.88       # during stand↔crouch↔prone handoff
# Keep soft-track briefly after WASD so stop doesn't hard-snap XY.
MOVE_SETTLE_S = 0.14
# Stance follows Ctrl/C immediately — no ghost crouch after Ctrl-up.
STANCE_BLEND_S = 0.12
STANCE_STAND, STANCE_CROUCH, STANCE_PRONE = 0, 1, 2
# Bias ease (ADS enter/exit) + calmer look-axis during loco.
BIAS_EASE = 0.18
BIAS_LOOK_MOVE = 0.18
BIAS_STANCE_EASE = 0.55
# Vehicle latch: mount snap (only when NOT already seated) + seat bone.
# Speed never starts a latch (sprint false-positive). Hold refreshes quietly.
VEH_BONE_DXY = 0.28
VEH_SPEED_HOLD = 1.2
VEH_ENTER_SNAP = 3.5  # mount teleport only (driving/heli motion is not a mount)
VEH_HOLD_S = 6.0
VK_SHIFT = 0x10  # sprint — never treat as vehicle
# Local head proximity skip (type-mismatch path) — meters^2.
LOCAL_HEAD_DIST2 = 6.25  # 2.5m
# Standing head-bone dz vs root (feet). Used only to confirm "back on foot".
STAND_HEAD_DZ_MIN, STAND_HEAD_DZ_MAX = 1.35, 2.15
# Prone bone: head is low and ahead of pelvis (not standing dz).
PRONE_DZ_MAX = 0.55
PRONE_DXY_MIN = 0.35
VK_F1, VK_RBUTTON, VK_LCONTROL, VK_RCONTROL = 0x70, 0x02, 0xA2, 0xA3
VK_E = 0x45  # use / loot / interact
VK_C = 0x43  # prone toggle (Wildlands default; Z is drone)
VK_WASD = (0x57, 0x41, 0x53, 0x44)
VK_ADD, VK_SUBTRACT = 0x6B, 0x6D
VK_OEM_PLUS, VK_OEM_MINUS = 0xBB, 0xBD
VK_OEM_RBRACKET, VK_OEM_LBRACKET = 0xDD, 0xDB
VK_PRIOR, VK_NEXT = 0x21, 0x22  # PageUp / PageDown — reliable vs game binds
FOV_UP_KEYS = (VK_ADD, VK_OEM_PLUS, VK_OEM_RBRACKET, VK_PRIOR)
FOV_DOWN_KEYS = (VK_SUBTRACT, VK_OEM_MINUS, VK_OEM_LBRACKET, VK_NEXT)

RESTORE = [
    (HEAD_CMP_SITE, bytes.fromhex("807B30007424")),
    (DRAW_CALL_SITE, bytes.fromhex("41FF90F0010000")),
    (ENABLE_CALL_SITE, bytes.fromhex("41FF9090010000")),
    (CAM_HOOK, bytes.fromhex("0F284A300F294930C3")),
    (CAM_HOOK_COLD, bytes.fromhex("0F284A300F294930C3")),
] + [(rva, FOV_ORIG) for rva in FOV_SITES]

_cleanup = {"h": None, "base": None}


class ME(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("th32ModuleID", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("GlblcntUsage", wt.DWORD), ("ProccntUsage", wt.DWORD),
        ("modBaseAddr", ctypes.POINTER(ctypes.c_byte)), ("modBaseSize", wt.DWORD),
        ("hModule", wt.HMODULE), ("szModule", ctypes.c_wchar * 256), ("szExePath", ctypes.c_wchar * 260),
    ]


def rb(h, a, n):
    b = (ctypes.c_char * n)()
    g = ctypes.c_size_t()
    if not kernel32.ReadProcessMemory(h, a, b, n, ctypes.byref(g)):
        return None
    return bytes(b[: g.value])


def wb(h, a, data):
    buf = (ctypes.c_char * len(data)).from_buffer_copy(data)
    g = ctypes.c_size_t()
    if not kernel32.WriteProcessMemory(h, a, buf, len(data), ctypes.byref(g)):
        raise OSError(ctypes.get_last_error())


def wb_ok(h, a, data):
    """WriteProcessMemory that returns False on failure (no raise)."""
    buf = (ctypes.c_char * len(data)).from_buffer_copy(data)
    g = ctypes.c_size_t()
    return bool(
        kernel32.WriteProcessMemory(h, a, buf, len(data), ctypes.byref(g))
    )


def u64(h, a):
    b = rb(h, a, 8)
    return struct.unpack("<Q", b)[0] if b and len(b) == 8 else None


def u16(h, a):
    b = rb(h, a, 2)
    return struct.unpack("<H", b)[0] if b and len(b) == 2 else None


def f32(h, a):
    b = rb(h, a, 4)
    return struct.unpack("<f", b)[0] if b and len(b) == 4 else None


def get_module(pid):
    snap = kernel32.CreateToolhelp32Snapshot(0x18, pid)
    me = ME()
    me.dwSize = ctypes.sizeof(me)
    ok = kernel32.Module32FirstW(snap, ctypes.byref(me))
    while ok:
        if me.szModule.lower() == "grw.exe":
            base = ctypes.cast(me.modBaseAddr, ctypes.c_void_p).value
            size = me.modBaseSize
            kernel32.CloseHandle(snap)
            return base, size
        ok = kernel32.Module32NextW(snap, ctypes.byref(me))
    raise RuntimeError("GRW not found")


def get_base(pid):
    return get_module(pid)[0]


def vprot(h, addr, size=0x1000):
    old = wt.DWORD()
    kernel32.VirtualProtectEx(h, addr & ~0xFFF, size, 0x40, ctypes.byref(old))


def restore_sites(h, base):
    for rva, exp in RESTORE:
        cur = rb(h, base + rva, len(exp))
        if cur and cur != exp:
            vprot(h, base + rva)
            wb(h, base + rva, exp)
            print(f"  restored {rva:#x}")


def _atexit_restore():
    h, base = _cleanup["h"], _cleanup["base"]
    if h and base:
        try:
            restore_sites(h, base)
        except Exception:
            pass


def wait_for_game():
    while True:
        try:
            out = subprocess.check_output(
                [
                    "powershell", "-NoProfile", "-Command",
                    "try { (Get-Process GRW -ErrorAction Stop).Id } catch { '' }",
                ],
                text=True,
            ).strip()
            if out:
                pid = int(out.split()[0])
                time.sleep(3)
                out2 = subprocess.check_output(
                    [
                        "powershell", "-NoProfile", "-Command",
                        "try { (Get-Process GRW -ErrorAction Stop).Id } catch { '' }",
                    ],
                    text=True,
                ).strip()
                if out2 and int(out2.split()[0]) == pid:
                    return pid
                print("GRW exited early, still waiting...")
                continue
        except Exception:
            pass
        print("Waiting for GRW.exe...")
        time.sleep(2)


def kill_other_drivers():
    try:
        out = subprocess.check_output(
            [
                "powershell", "-NoProfile", "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                "Where-Object { $_.CommandLine -match 'fps_driver' } | "
                "Select-Object -ExpandProperty ProcessId",
            ],
            text=True,
        )
    except Exception:
        return
    me = ctypes.windll.kernel32.GetCurrentProcessId()
    for line in out.split():
        try:
            pid = int(line.strip())
        except ValueError:
            continue
        if pid != me:
            subprocess.call(
                ["taskkill", "/PID", str(pid), "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            print(f"  killed other driver PID={pid}")


def _head_type_addrs(base, h=None):
    """
    Thunk RVAs only (+ preferred image base).

    Do NOT include resolved E9 destinations — those can be shared and caused
    false head matches (cmp-capture crashes / wrong hide).
    """
    out = []
    for rva in HEAD_TYPE_RVAS:
        out.append(base + rva)
        out.append(0x140000000 + rva)
    seen, uniq = set(), []
    for a in out:
        if a not in seen:
            seen.add(a)
            uniq.append(a)
    return uniq


def head_type_ok(h, base, ptr):
    """Type/vt match only — enough to latch + rely on epilogue-skip."""
    if not ptr or ptr < 0x10000000000 or ptr > 0x7FFFFFFFFFFF:
        return False
    if base <= ptr < base + 0x20000000:
        return False
    vt = u64(h, ptr + 8)
    if not vt or vt < 0x10000000000:
        return False
    t = u64(h, vt + 0x1F0)
    return t in _head_type_addrs(base, h)


def head_comps_ok(h, base, ptr):
    """Child array present — required for head_fn_mem hide writes."""
    count = u16(h, ptr + 0x4A)
    if count is None or count == 0 or count > 128:
        count = u16(h, ptr + 0x48)
    if count is None or count == 0 or count > 128:
        return False
    arr = u64(h, ptr + 0x40)
    if not arr or arr < 0x10000000000 or (base <= arr < base + 0x20000000):
        return False
    return True


def head_ptr_ok(h, base, ptr):
    return head_type_ok(h, base, ptr) and head_comps_ok(h, base, ptr)


def look_dir(h, cam):
    """
    Out-of-face horizontal axis (read-only).

    right×up put the cam behind the collar (staring at the back). Use the
    opposite (up×right), flatten world-Z so pitch doesn't dive into the body.
    """
    rx = f32(h, cam + 0x00) or 0.0
    ry = f32(h, cam + 0x04) or 0.0
    rz = f32(h, cam + 0x08) or 0.0
    ux = f32(h, cam + 0x20) or 0.0
    uy = f32(h, cam + 0x24) or 0.0
    uz = f32(h, cam + 0x28) or 0.0
    # out of face = up × right
    fx = uy * rz - uz * ry
    fy = uz * rx - ux * rz
    mag = math.sqrt(fx * fx + fy * fy)
    if mag < 1e-4:
        fx = f32(h, cam + 0x10) or 0.0
        fy = f32(h, cam + 0x14) or 0.0
        mag = math.sqrt(fx * fx + fy * fy) or 1.0
    return fx / mag, fy / mag, 0.0


def head_fn_mem(h, ptr, hide):
    """
    Hide/show head child meshes.

    Live comps use low-byte 0xE5 when hidden (not just bit2). Always rewrite
    so the game can't restore face draw bits between ticks.
    """
    dl = 1 if hide else 0
    cur = rb(h, ptr + 0x68, 1)
    if not cur:
        return False
    count = u16(h, ptr + 0x4A) or 0
    if count == 0 or count > 128:
        count = u16(h, ptr + 0x48) or 0
    arr = u64(h, ptr + 0x40)
    if not arr:
        return False
    wrote = 0
    for i in range(min(count, 128)):
        ent = u64(h, arr + i * 8)
        if not ent or ent < 0x10000000000 or ent > 0x7FFFFFFFFFFF:
            continue
        fb = rb(h, ent + 0x54, 2)
        if not fb:
            continue
        flags = struct.unpack("<H", fb)[0]
        if hide:
            new_flags = (flags & 0xFF00) | HEAD_HIDE_FLAG
        else:
            new_flags = flags & 0xFF00  # clear hide byte
        # Stale child ptrs throw ERROR_NOACCESS (998) — skip, don't kill driver.
        if wb_ok(h, ent + 0x54, struct.pack("<H", new_flags)):
            wrote += 1
    wb_ok(h, ptr + 0x68, bytes([dl]))
    return wrote > 0 or cur[0] == dl


def build_skip_stub(cave, state, base, vfunc_disp, resume_addr, types):
    stub = bytearray()
    stub += b"\x41\x57\x41\x56"  # push r15,r14

    stub += b"\x4D\x8B\xB8\xF0\x01\x00\x00"  # r15 = [r8+0x1F0]

    jnz_patches = []
    for i, t in enumerate(types):
        stub += b"\x49\xBE" + struct.pack("<Q", t)
        stub += b"\x4D\x39\xF7"
        if i < len(types) - 1:
            stub += b"\x74\x00"
            jnz_patches.append(len(stub) - 1)
        else:
            stub += b"\x0F\x85\x00\x00\x00\x00"
            jnz_last = len(stub) - 4

    matched = len(stub)
    for at in jnz_patches:
        rel = matched - (at + 1)
        if not -128 <= rel <= 127:
            raise RuntimeError("je8 out of range")
        stub[at] = rel & 0xFF

    # Always publish candidate (Python latches only after head_ptr_ok).
    stub += b"\x49\xBE" + struct.pack("<Q", state + 0x08)
    stub += b"\x49\x89\x1E"      # mov [r14], rbx
    stub += b"\x49\xBE" + struct.pack("<Q", state + 0x10)
    stub += b"\x49\xFF\x06"

    # Hide draw/enable whenever FPS is on (including ADS — stay first person).
    stub += b"\x49\xBE" + struct.pack("<Q", state + 0x00)
    stub += b"\x45\x0F\xB6\x3E"
    stub += b"\x45\x85\xFF"
    stub += b"\x0F\x84\x00\x00\x00\x00"
    jz_fps = len(stub) - 4

    stub += b"\x41\x5E\x41\x5F"
    stub += b"\xE9\x00\x00\x00\x00"
    jmp_skip = len(stub) - 4

    do_call = len(stub)
    struct.pack_into("<i", stub, jz_fps, do_call - (jz_fps + 4))
    struct.pack_into("<i", stub, jnz_last, do_call - (jnz_last + 4))

    stub += b"\x41\x5E\x41\x5F"
    stub += b"\x41\xFF\x90" + struct.pack("<I", vfunc_disp)
    stub += b"\xE9\x00\x00\x00\x00"
    jmp_resume = len(stub) - 4

    struct.pack_into("<i", stub, jmp_skip, resume_addr - (cave + jmp_skip + 4))
    struct.pack_into("<i", stub, jmp_resume, resume_addr - (cave + jmp_resume + 4))
    return bytes(stub)


def install_call_hook(h, base, site_rva, cave, state, vfunc_disp, expected, types):
    site = base + site_rva
    orig = rb(h, site, 7)
    if not orig:
        raise RuntimeError(f"unreadable {site_rva:#x}")
    if orig != expected:
        if orig[0] == 0xE9:
            vprot(h, site)
            wb(h, site, expected)
        else:
            raise RuntimeError(f"{site_rva:#x} mismatch {orig.hex()}")

    resume = site + 7
    stub = build_skip_stub(cave, state, base, vfunc_disp, resume, types)
    if len(stub) > 0xF0:
        raise RuntimeError(f"stub too large ({len(stub)})")
    vprot(h, cave, 0x1000)
    wb(h, cave, stub)
    vprot(h, site)
    wb(h, site, b"\xE9" + struct.pack("<i", cave - (site + 5)) + b"\x90\x90")
    print(f"  skip-hook {site_rva:#x} ({len(stub)} bytes)")


def install_cmp_capture(h, base, cave, state, types, mod_size):
    """
    HeadRender cmp hook: capture head + hard-skip known head types while fps_on.

    Type-miss falls through to the original cmp — do NOT chase bone pointers
    here (unverified [bone+0x80] AVs and took GRW down on F1).
    """
    site = base + HEAD_CMP_SITE
    expected = bytes.fromhex("807B30007424")
    orig = rb(h, site, 6)
    if not orig:
        raise RuntimeError("cmp site unreadable")
    if orig != expected:
        if orig[0] == 0xE9:
            vprot(h, site)
            wb(h, site, expected)
        else:
            raise RuntimeError(f"cmp site mismatch {orig.hex()}")

    fallthrough = site + 6  # test sil / jne …
    je_target = fallthrough + 0x24
    epilogue = base + HEAD_RENDER_EXIT
    vt_max = base + mod_size - 0x200

    stub = bytearray()
    stub += b"\x41\x57\x41\x56\x50"  # r15,r14,rax

    # Fast path: if !fps_on, never touch [rbx+8]
    stub += b"\x49\xBE" + struct.pack("<Q", state + 0x00)
    stub += b"\x41\x0F\xB6\x06"
    stub += b"\x84\xC0"
    stub += b"\x0F\x84\x00\x00\x00\x00"
    jz_fps = len(stub) - 4

    # vt = [rbx+8]; must be inside mapped module and 8-aligned
    stub += b"\x48\x8B\x43\x08"
    stub += b"\x48\x85\xC0"
    stub += b"\x0F\x84\x00\x00\x00\x00"
    jz_orig = len(stub) - 4
    stub += b"\x48\xA9\x07\x00\x00\x00"
    stub += b"\x0F\x85\x00\x00\x00\x00"
    jnz_align = len(stub) - 4
    stub += b"\x49\xBE" + struct.pack("<Q", base)
    stub += b"\x4C\x39\xF0"
    stub += b"\x0F\x82\x00\x00\x00\x00"
    jb_lo = len(stub) - 4
    stub += b"\x49\xBE" + struct.pack("<Q", vt_max)
    stub += b"\x4C\x39\xF0"
    stub += b"\x0F\x83\x00\x00\x00\x00"
    jae_hi = len(stub) - 4

    stub += b"\x4C\x8B\xB8\xF0\x01\x00\x00"  # r15=[vt+0x1F0]

    jnz_patches = []
    for i, t in enumerate(types):
        stub += b"\x49\xBE" + struct.pack("<Q", t)
        stub += b"\x4D\x39\xF7"
        if i < len(types) - 1:
            stub += b"\x74\x00"
            jnz_patches.append(len(stub) - 1)
        else:
            stub += b"\x0F\x85\x00\x00\x00\x00"
            jnz_last = len(stub) - 4

    matched = len(stub)
    for at in jnz_patches:
        rel = matched - (at + 1)
        if not -128 <= rel <= 127:
            raise RuntimeError("cmp je8 out of range")
        stub[at] = rel & 0xFF

    # Publish candidate, then leave HeadRender before any mesh vfunc.
    stub += b"\x49\xBE" + struct.pack("<Q", state + 0x08)
    stub += b"\x49\x89\x1E"
    stub += b"\x49\xBE" + struct.pack("<Q", state + 0x10)
    stub += b"\x49\xFF\x06"
    stub += b"\x58\x41\x5E\x41\x5F"
    stub += b"\xE9" + struct.pack("<i", epilogue - (cave + len(stub) + 5))

    do_orig = len(stub)
    for at in (jz_fps, jz_orig, jnz_align, jb_lo, jae_hi, jnz_last):
        struct.pack_into("<i", stub, at, do_orig - (at + 4))

    stub += b"\x58\x41\x5E\x41\x5F"
    stub += b"\x80\x7B\x30\x00"
    stub += b"\x0F\x84\x00\x00\x00\x00"
    je_at = len(stub) - 4
    struct.pack_into("<i", stub, je_at, je_target - (cave + je_at + 4))
    stub += b"\xE9\x00\x00\x00\x00"
    jmp_at = len(stub) - 4
    struct.pack_into("<i", stub, jmp_at, fallthrough - (cave + jmp_at + 4))

    # cmp@+0x580 must stay below state@+0x700 (0x180 bytes).
    if len(stub) > 0x180:
        raise RuntimeError(f"cmp stub too large ({len(stub)}), overlaps state@+0x700")
    vprot(h, cave, 0x1000)
    wb(h, cave, stub)
    vprot(h, site)
    wb(h, site, b"\xE9" + struct.pack("<i", cave - (site + 5)) + b"\x90")
    print(
        f"  cmp-capture {HEAD_CMP_SITE:#x} ({len(stub)} bytes, "
        f"epilogue-skip, {len(types)} types)"
    )


_player_p = {"p": 0}


def _read_xform_at(h, p):
    """Read (x,y,z,p) from a transform node, or None if stale."""
    if not p:
        return None
    x, y, z = f32(h, p + 0x50), f32(h, p + 0x54), f32(h, p + 0x58)
    if x is None or y is None or z is None:
        return None
    if abs(x) > 1e6 or abs(y) > 1e6 or abs(z) > 1e6:
        return None
    return x, y, z, p


def find_player_root(h, base):
    """Return (x, y, z) of local player root, or None."""
    xform = find_player_xform(h, base)
    if not xform:
        return None
    return xform[0], xform[1], xform[2]


def find_player_xform(h, base):
    """
    Return (x, y, z, p) for local player transform node.

    Layout (live TU24): horizontal basis at p+0x20 / +0x30, up at +0x40,
    position at +0x50. Cache p — re-walking the entity list every tick
    while moving added cam jitter.
    """
    cached = _read_xform_at(h, _player_p["p"])
    if cached:
        return cached

    lst = u64(h, base + ENT_LIST)
    if not lst:
        return None
    arr = u64(h, lst + 0x50)
    if not arr:
        return None
    for i in range(64):
        ent = u64(h, arr + i * 8)
        if not ent:
            continue
        inner = u64(h, ent + 0x18)
        if not inner:
            continue
        fl = rb(h, inner + 0x3FC, 1)
        if not fl or fl[0] == 0:
            continue
        p = u64(h, ent + 0x10)
        if not p:
            continue
        p = u64(h, p + 0xE0)
        if not p:
            continue
        p = u64(h, p + 0x10C0)
        if not p:
            continue
        got = _read_xform_at(h, p)
        if not got:
            continue
        _player_p["p"] = p
        return got
    _player_p["p"] = 0
    return None


def body_look_xy(fx, fy):
    """Unit horizontal look for body yaw (None if degenerate)."""
    mag = math.sqrt(fx * fx + fy * fy)
    if mag < 1e-4:
        return None
    return fx / mag, fy / mag


def pack_body_basis(fx, fy):
    """
    Horizontal yaw basis bytes for p+0x20 (right, forward, up).

    Flat up=(0,0,1): reading live lean up from another thread tore the matrix
    and still lost the anim race. Hook applies this blob same-frame instead.
    """
    xy = body_look_xy(fx, fy)
    if not xy:
        return None
    fx, fy = xy
    return struct.pack(
        "<ffffffffffff",
        fy, -fx, 0.0, 0.0,
        fx, fy, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
    )


def smooth_look_xy(fx, fy, prev, alpha=None):
    """Exponential yaw smooth; prev is (fx,fy) or None."""
    xy = body_look_xy(fx, fy)
    if not xy:
        return prev
    if not prev:
        return xy
    tx, ty = xy
    px, py = prev
    a = BODY_YAW_SMOOTH if alpha is None else alpha
    mx = px * (1.0 - a) + tx * a
    my = py * (1.0 - a) + ty * a
    out = body_look_xy(mx, my)
    return out if out else xy


def look_changed(a, b, min_dot=BODY_YAW_MIN_DOT):
    """True if horizontal looks differ enough to bother the mesh."""
    if not a or not b:
        return True
    return a[0] * b[0] + a[1] * b[1] < min_dot


def publish_body_yaw(h, state, p, fx, fy):
    """
    Publish body_ptr + basis for the cam hook (hook copies same-frame).

    No Python gap-fill — WPM at ~500Hz races anim and jitters the mesh
    against the locked FPS cam (3rd person looks fine because we skip this).
    """
    blob = pack_body_basis(fx, fy)
    if not p or not blob:
        wb(h, state + 0x40, struct.pack("<Q", 0))
        return False
    wb(h, state + 0x50, blob)
    wb(h, state + 0x40, struct.pack("<Q", p))
    return True


def eye_from_head(h, hp):
    """[[head+0x20]+0x80] — live eye / seat bone when valid."""
    bone = u64(h, hp + 0x20)
    if not bone or bone < 0x10000000000 or bone > 0x7FFFFFFFFFFF:
        return None
    x, y, z = f32(h, bone + 0x80), f32(h, bone + 0x84), f32(h, bone + 0x88)
    if x is None or y is None or z is None:
        return None
    if abs(x) < 1.0 and abs(y) < 1.0 and abs(z) < 1.0:
        return None
    if abs(x) > 1e6 or abs(y) > 1e6 or abs(z) > 1e6:
        return None
    return x, y, z


def seated_in_vehicle(root, bone, speed=0.0, snap=False, already=False, sprinting=False):
    """
    Vehicle latch (driver cabin eye).

    Fresh latch: mount teleport OR seat-biased head bone — never speed alone
    (on-foot sprint was falsely latching → EYE_VEHICLE ≈ ground cam).
    Already latched: hold while rolling, unless sprinting on foot.
    """
    if sprinting and not snap:
        # Shift-sprint is on-foot; don't start/refresh veh from speed/creep.
        if not already:
            return False
        if bone and root:
            dxy = math.hypot(bone[0] - root[0], bone[1] - root[1])
            dz = bone[2] - root[2]
            if dxy < VEH_BONE_DXY * 0.5 and STAND_HEAD_DZ_MIN <= dz <= STAND_HEAD_DZ_MAX:
                return False
    if snap:
        return True
    if already and speed >= VEH_SPEED_HOLD:
        return True
    if not root or not bone:
        return False
    dxy = math.hypot(bone[0] - root[0], bone[1] - root[1])
    return dxy >= VEH_BONE_DXY


def local_head_near(h, ptr, root):
    """True if head bone is near player root (vehicle type-sibling path)."""
    if not root or not ptr:
        return False
    bone = eye_from_head(h, ptr)
    if not bone:
        return False
    dx = bone[0] - root[0]
    dy = bone[1] - root[1]
    dz = bone[2] - root[2]
    return (dx * dx + dy * dy + dz * dz) <= LOCAL_HEAD_DIST2


def on_foot_again(root, bone, speed=0.0):
    """Bone proof we're standing on foot — clear false veh latch even while sprinting."""
    if not root or not bone:
        return False
    dxy = math.hypot(bone[0] - root[0], bone[1] - root[1])
    if dxy >= VEH_BONE_DXY * 0.5:
        return False
    dz = bone[2] - root[2]
    return STAND_HEAD_DZ_MIN <= dz <= STAND_HEAD_DZ_MAX


def bone_pose_prone(root, bone):
    """
    Infer prone from head bone vs root.

    True  = flat / head-ahead prone pose
    False = clearly standing
    None  = crouch/transition/unknown (don't fight the user)
    """
    if not root or not bone:
        return None
    dxy = math.hypot(bone[0] - root[0], bone[1] - root[1])
    dz = bone[2] - root[2]
    if STAND_HEAD_DZ_MIN <= dz <= STAND_HEAD_DZ_MAX and dxy < 0.40:
        return False
    if dz <= PRONE_DZ_MAX and dxy >= PRONE_DXY_MIN:
        return True
    return None


def _horiz_unit(x, y):
    mag = math.hypot(x, y)
    if mag < 1e-4:
        return None
    return x / mag, y / mag


def _basis_vec(h, rp, off):
    """Read a 3-vector basis column; None if bad."""
    if not rp:
        return None
    x, y, z = f32(h, rp + off), f32(h, rp + off + 4), f32(h, rp + off + 8)
    if x is None or y is None or z is None:
        return None
    mag = math.sqrt(x * x + y * y + z * z)
    if mag < 1e-4:
        return None
    return x / mag, y / mag, z / mag


def classify_veh(h, rp):
    """
    'lean' = motorcycle (tuck/bank) — body-up eye + fwd toward bars/wheel.
    'cabin' = car, truck, heli upright.
    """
    if not rp:
        return "cabin"
    up = _basis_vec(h, rp, 0x40)
    fwd = _basis_vec(h, rp, 0x30)
    if up and up[2] < VEH_LEAN_UP_Z:
        return "lean"
    # Upright bike still pitches the torso toward the bars.
    if fwd and fwd[2] < VEH_BIKE_TUCK_FZ:
        return "lean"
    return "cabin"


def veh_seat_params(profile):
    """(left, seat_fwd, eye_z, look_fwd, look_down, fov)."""
    if profile == "lean":
        return (
            VEH_BIKE_LEFT,
            VEH_BIKE_FWD,
            EYE_BIKE,
            LOOK_FWD_BIKE,
            LOOK_DOWN_BIKE,
            FOV_SCALE_BIKE,
        )
    return (
        VEH_SEAT_LEFT,
        VEH_SEAT_FWD,
        EYE_VEHICLE,
        LOOK_FWD_VEH,
        LOOK_DOWN_VEH,
        FOV_SCALE_VEH,
    )


def vehicle_cabin_eye(h, root, rp, profile=None):
    """
    Driver eye in body space: pos - left*right + fwd*along + up*eye_z - world_down.

    Body-up (not world-Z) tracks motorcycle lean / heli bank. Fallback only —
    live path is the cam-hook same-frame copy of these seat params.
    """
    if not root:
        return None
    if profile is None:
        profile = classify_veh(h, rp)
    left, seat_fwd, eye_z, look_fwd, look_down, _fov = veh_seat_params(profile)
    along = seat_fwd + look_fwd
    if not rp:
        return root[0], root[1], root[2] + eye_z - look_down
    right = _basis_vec(h, rp, 0x20)
    fwd = _basis_vec(h, rp, 0x30)
    up = _basis_vec(h, rp, 0x40)
    if not right or not fwd or not up:
        return root[0], root[1], root[2] + eye_z - look_down
    return (
        root[0] - right[0] * left + fwd[0] * along + up[0] * eye_z,
        root[1] - right[1] * left + fwd[1] * along + up[1] * eye_z,
        root[2] - right[2] * left + fwd[2] * along + up[2] * eye_z - look_down,
    )


def publish_veh_seat_state(h, state, rp, enabled, profile=None):
    """Cam-hook cabin eye: flag + body_ptr + seat params (same-frame pos/basis)."""
    if (
        not enabled
        or not rp
        or rp < 0x10000000000
        or rp > 0x7FFFFFFFFFFF
    ):
        wb(h, state + 0x03, b"\x00")
        wb(h, state + 0x40, struct.pack("<Q", 0))
        return
    if profile is None:
        profile = classify_veh(h, rp)
    left, seat_fwd, eye_z, look_fwd, look_down, _fov = veh_seat_params(profile)
    wb(
        h,
        state + VEH_SEAT_STATE,
        struct.pack("<fffff", left, seat_fwd, eye_z, look_fwd, look_down),
    )
    wb(h, state + 0x40, struct.pack("<Q", rp))
    wb(h, state + 0x03, b"\x01")


def publish_player_root(h, state, root):
    """Feed cmp-hook proximity skip (state+0x90 xyz, +0x9C valid)."""
    if not root:
        wb(h, state + 0x9C, b"\x00")
        return
    wb(h, state + 0x90, struct.pack("<fff", root[0], root[1], root[2]))
    wb(h, state + 0x9C, b"\x01")


def lerp3(prev, eye, a):
    """Exponential blend of two xyz tuples."""
    return (
        prev[0] * (1.0 - a) + eye[0] * a,
        prev[1] * (1.0 - a) + eye[1] * a,
        prev[2] * (1.0 - a) + eye[2] * a,
    )


def stance_of(crouch=False, prone=False):
    if prone:
        return STANCE_PRONE
    if crouch:
        return STANCE_CROUCH
    return STANCE_STAND


def eh_for_stance(stance):
    if stance == STANCE_PRONE:
        return EYE_PRONE
    if stance == STANCE_CROUCH:
        return EYE_CROUCH
    return EYE_STAND


def stance_target_eye(h, root, rp, stance, eh):
    """World eye from root + height offset (+ prone forward)."""
    if not root:
        return None
    x, y = root[0], root[1]
    if stance == STANCE_PRONE and rp:
        fwd = _horiz_unit(f32(h, rp + 0x30) or 0.0, f32(h, rp + 0x34) or 0.0)
        if fwd:
            x += fwd[0] * PRONE_FWD
            y += fwd[1] * PRONE_FWD
    return x, y, root[2] + eh


def track_stance_eye(h, prev, root, rp, stance, eh_smooth, eh_tgt, moving, snap, eh_alpha):
    """
    Root-relative stance eye.

    Z = root.z + eh (eh blends). Soft world-Z was wrong for crouch.
    XY hard when still; soft only while moving/settling.
    """
    if root is None:
        return prev, eh_smooth
    if snap or eh_smooth is None:
        eh_smooth = eh_tgt
    else:
        a = eh_alpha
        eh_smooth = eh_smooth * (1.0 - a) + eh_tgt * a
    tgt = stance_target_eye(h, root, rp, stance, eh_smooth)
    if tgt is None:
        return prev, eh_smooth
    if prev is None or snap:
        return tgt, eh_smooth
    if moving:
        m = EYE_MOVE_XY
        return (
            prev[0] * (1.0 - m) + tgt[0] * m,
            prev[1] * (1.0 - m) + tgt[1] * m,
            tgt[2],
        ), eh_smooth
    return tgt, eh_smooth


def write_eye_state(h, state, eye):
    if eye is None:
        return
    wb(h, state + 0x20, struct.pack("<ffff", eye[0], eye[1], eye[2], 1.0))


def write_bias_state(h, state, bx, by, fwd, down):
    wb(
        h, state + 0x30,
        struct.pack("<ffff", bx * fwd, by * fwd, -down, 0.0),
    )


def clear_body_yaw(h, state):
    wb(h, state + 0x40, struct.pack("<Q", 0))


def body_eye_at(root, crouch=False, prone=False):
    st = stance_of(crouch=crouch, prone=prone)
    return stance_target_eye(None, root, None, st, eh_for_stance(st))


def bias_targets(crouch=False, ads_eye=False, prone=False):
    """Look-forward/down for hipfire vs ADS, standing / crouch / prone."""
    if prone:
        # Slightly more fwd — prone fills the near FOV with shoulders.
        if ads_eye:
            return LOOK_FWD_ADS_CROUCH, LOOK_DOWN_ADS_CROUCH
        return LOOK_FWD_CROUCH, LOOK_DOWN_CROUCH
    if ads_eye and crouch:
        return LOOK_FWD_ADS_CROUCH, LOOK_DOWN_ADS_CROUCH
    if ads_eye:
        return LOOK_FWD_ADS, LOOK_DOWN_ADS
    if crouch:
        return LOOK_FWD_CROUCH, LOOK_DOWN_CROUCH
    return LOOK_FWD, LOOK_DOWN


def prone_eye_from_root(h, root, rp):
    """Prone eye: low Z + along body forward (pelvis → head)."""
    return stance_target_eye(h, root, rp, STANCE_PRONE, EYE_PRONE)


def update_root_speed(root, last_root, last_t, now, prev_speed):
    """Return (speed, last_root, last_t)."""
    if root is None:
        return prev_speed, last_root, last_t
    if last_root is None or last_t <= 0:
        return prev_speed, root, now
    dt = now - last_t
    if dt < 0.05:
        return prev_speed, last_root, last_t
    dx = root[0] - last_root[0]
    dy = root[1] - last_root[1]
    return math.hypot(dx, dy) / dt, root, now


def install_cam_hook(h, base, cave, state):
    """
    Same-frame eye apply (kills mesh/camera chase jitter).

    Vehicle: cabin eye from live body pos/basis + seat params (state+0xA0).
    On foot: Python eye buffer (optional bone if head_trusted).

    state:
      +0x00 fps_on (u8)
      +0x01 ads_pause (u8) — RMB: let game own cam (scope/zoom UI)
      +0x02 head_trusted (u8) — Python sets only after head_ptr_ok + bone eye
      +0x03 veh_cam (u8) — same-frame cabin eye from body_ptr + seat params
      +0x08 head_ptr (u64)
      +0x10 skips (u64)
      +0x18 hook_hits (u64)
      +0x20 eye xyzw (4x f32)  — Python fallback
      +0x30 eye bias xyzw (4x f32) — look forward/down nudge
      +0x40 body_ptr (u64) — veh eye / on-foot yaw publish
      +0x50 body basis (12x f32) — right/fwd/up at p+0x20 (on-foot only)
      +0x90 player root xyz (3x f32) — cmp near-head skip
      +0x9C root_valid (u8)
      +0xA0 seat left,fwd,eye_z,look_fwd,look_down (5x f32)
    """
    site = base + CAM_HOOK
    expected = bytes.fromhex("0F284A300F294930C3")
    orig = rb(h, site, 9)
    if not orig:
        raise RuntimeError("cam hook unreadable")
    if orig[:9] != expected:
        if orig[0] == 0xE9:
            print(f"  cam already hooked {orig[:8].hex()} — restoring")
            vprot(h, site)
            wb(h, site, expected)
        else:
            raise RuntimeError(f"cam site mismatch {orig.hex()}")

    code = bytearray()
    # push rcx, rdx, rax
    code += b"\x51\x52\x50"

    # bump hook_hits
    code += b"\x48\xB8" + struct.pack("<Q", state + 0x18)
    code += b"\x48\xFF\x00"

    # if !fps_on -> orig
    code += b"\x48\xB8" + struct.pack("<Q", state + 0x00)
    code += b"\x0F\xB6\x00"
    code += b"\x84\xC0"
    code += b"\x0F\x84\x00\x00\x00\x00"
    jz_orig = len(code) - 4

    # if ads_pause -> orig (scope zoom overlay needs game ADS cam)
    code += b"\x48\xB8" + struct.pack("<Q", state + 0x01)
    code += b"\x0F\xB6\x00"
    code += b"\x84\xC0"
    code += b"\x0F\x85\x00\x00\x00\x00"
    jnz_ads = len(code) - 4

    # cmp rcx, [cam_ptr]  (rcx still live; rax scratch ok)
    code += b"\x48\xB8" + struct.pack("<Q", base + CAM_PTR)
    code += b"\x48\x3B\x08"
    code += b"\x0F\x85\x00\x00\x00\x00"
    jnz_orig = len(code) - 4

    # Vehicle: eye from live body pos/basis + seat params (kills async flicker).
    code += b"\x48\xB8" + struct.pack("<Q", state + 0x03)
    code += b"\x0F\xB6\x00"
    code += b"\x84\xC0"
    code += b"\x0F\x84\x00\x00\x00\x00"
    jz_foot = len(code) - 4

    code += b"\x48\xB8" + struct.pack("<Q", state + 0x40)
    code += b"\x48\x8B\x00"          # rax = body
    code += b"\x48\x85\xC0"
    code += b"\x0F\x84\x00\x00\x00\x00"
    jz_veh_buf = len(code) - 4
    # Reject non-canonical / low usermode junk before any load (F1 AV guard).
    code += b"\x48\x89\xC2"          # mov rdx, rax
    code += b"\x48\xC1\xEA\x2F"      # shr rdx, 47
    code += b"\x0F\x85\x00\x00\x00\x00"
    jnz_veh_buf = len(code) - 4
    code += b"\x48\xBA" + struct.pack("<Q", 0x10000000000)
    code += b"\x48\x39\xD0"          # cmp rax, rdx
    code += b"\x0F\x82\x00\x00\x00\x00"
    jb_veh_buf = len(code) - 4

    code += b"\x0F\x10\x48\x50"      # movups xmm1, [rax+0x50] pos
    code += b"\x0F\x10\x50\x20"      # movups xmm2, [rax+0x20] right
    code += b"\x0F\x10\x58\x30"      # movups xmm3, [rax+0x30] fwd
    code += b"\x48\xBA" + struct.pack("<Q", state + VEH_SEAT_STATE)

    code += b"\xF3\x0F\x10\x02"      # movss xmm0, [rdx] left
    code += b"\x0F\xC6\xC0\x00"      # shufps xmm0,xmm0,0
    code += b"\x0F\x59\xD0"          # mulps xmm2, xmm0
    code += b"\x0F\x5C\xCA"          # subps xmm1, xmm2

    code += b"\xF3\x0F\x10\x42\x04"  # movss xmm0, [rdx+4] seat_fwd
    code += b"\xF3\x0F\x58\x42\x0C"  # addss xmm0, [rdx+12] look_fwd
    code += b"\x0F\xC6\xC0\x00"
    code += b"\x0F\x59\xD8"          # mulps xmm3, xmm0
    code += b"\x0F\x58\xCB"          # addps xmm1, xmm3

    # + up * eye_z  (body-up tracks bike lean / heli bank — not world Z)
    code += b"\x0F\x10\x50\x40"      # movups xmm2, [rax+0x40] up
    code += b"\xF3\x0F\x10\x42\x08"  # movss xmm0, [rdx+8] eye_z
    code += b"\x0F\xC6\xC0\x00"
    code += b"\x0F\x59\xD0"          # mulps xmm2, xmm0
    code += b"\x0F\x58\xCA"          # addps xmm1, xmm2

    # world Z -= look_down (bars/dash in lower FOV)
    code += b"\x48\x83\xEC\x10"
    code += b"\x0F\x11\x0C\x24"
    code += b"\xF3\x0F\x10\x44\x24\x08"
    code += b"\xF3\x0F\x5C\x42\x10"  # subss xmm0, [rdx+0x10] look_down
    code += b"\xF3\x0F\x11\x44\x24\x08"
    code += b"\x0F\x10\x0C\x24"
    code += b"\x48\x83\xC4\x10"
    code += b"\xE9\x00\x00\x00\x00"
    jmp_veh_write = len(code) - 4

    # on-foot: bone only if Python marked head_trusted
    foot = len(code)
    struct.pack_into("<i", code, jz_foot, foot - (jz_foot + 4))
    code += b"\x48\xB8" + struct.pack("<Q", state + 0x02)
    code += b"\x0F\xB6\x00"
    code += b"\x84\xC0"
    code += b"\x0F\x84\x00\x00\x00\x00"
    jz_buf = len(code) - 4

    # try bone: head=[state+8]; if null -> buffer
    code += b"\x48\xB8" + struct.pack("<Q", state + 0x08)
    code += b"\x48\x8B\x00"          # rax = head
    code += b"\x48\x85\xC0"
    code += b"\x0F\x84\x00\x00\x00\x00"
    jz_buf2 = len(code) - 4
    code += b"\x48\x8B\x40\x20"      # rax = [head+0x20] bone
    code += b"\x48\x85\xC0"
    code += b"\x0F\x84\x00\x00\x00\x00"
    jz_buf3 = len(code) - 4
    # movups xmm1, [rax+0x80]  — disp32 (0x80 as disp8 is -128!)
    code += b"\x0F\x10\x88\x80\x00\x00\x00"
    code += b"\xE9\x00\x00\x00\x00"
    jmp_write = len(code) - 4

    # buffer fallback
    buf = len(code)
    struct.pack_into("<i", code, jz_buf, buf - (jz_buf + 4))
    struct.pack_into("<i", code, jz_buf2, buf - (jz_buf2 + 4))
    struct.pack_into("<i", code, jz_buf3, buf - (jz_buf3 + 4))
    struct.pack_into("<i", code, jz_veh_buf, buf - (jz_veh_buf + 4))
    struct.pack_into("<i", code, jnz_veh_buf, buf - (jnz_veh_buf + 4))
    struct.pack_into("<i", code, jb_veh_buf, buf - (jb_veh_buf + 4))
    code += b"\x48\xB8" + struct.pack("<Q", state + 0x20)
    code += b"\x0F\x10\x08"          # movups xmm1, [rax]

    write = len(code)
    struct.pack_into("<i", code, jmp_write, write - (jmp_write + 4))
    struct.pack_into("<i", code, jmp_veh_write, write - (jmp_veh_write + 4))
    # add eye bias (forward/down) then force w=1
    code += b"\x48\xB8" + struct.pack("<Q", state + 0x30)
    code += b"\x0F\x10\x00"          # movups xmm0, [rax]
    code += b"\x0F\x58\xC8"          # addps xmm1, xmm0
    code += b"\x48\x83\xEC\x10"
    code += b"\x0F\x11\x0C\x24"      # movups [rsp], xmm1
    code += b"\xC7\x44\x24\x0C\x00\x00\x80\x3F"
    code += b"\x0F\x10\x0C\x24"
    code += b"\x48\x83\xC4\x10"
    # rcx is under rax on stack: push order rcx,rdx,rax → top=rax, then rdx, rcx
    code += b"\x48\x8B\x4C\x24\x10"  # mov rcx, [rsp+0x10]
    code += b"\x0F\x11\x49\x30"
    code += b"\x0F\x11\x49\x70"

    # On-foot only: same-frame body basis copy. Veh uses body_ptr for eye —
    # overwriting basis there fights the vehicle anim and shakes the mesh.
    code += b"\x48\xB8" + struct.pack("<Q", state + 0x03)
    code += b"\x0F\xB6\x00"
    code += b"\x84\xC0"
    code += b"\x0F\x85\x00\x00\x00\x00"
    jnz_skip_body = len(code) - 4

    code += b"\x48\xB8" + struct.pack("<Q", state + 0x40)
    code += b"\x48\x8B\x00"          # rax = body_ptr
    code += b"\x48\x85\xC0"
    code += b"\x0F\x84\x00\x00\x00\x00"
    jz_body = len(code) - 4
    code += b"\x48\xBA" + struct.pack("<Q", state + 0x50)
    code += b"\x0F\x10\x02"          # movups xmm0, [rdx]
    code += b"\x0F\x11\x40\x20"      # movups [rax+0x20], xmm0
    code += b"\x0F\x10\x42\x10"
    code += b"\x0F\x11\x40\x30"
    code += b"\x0F\x10\x42\x20"
    code += b"\x0F\x11\x40\x40"
    body_done = len(code)
    struct.pack_into("<i", code, jz_body, body_done - (jz_body + 4))
    struct.pack_into("<i", code, jnz_skip_body, body_done - (jnz_skip_body + 4))

    code += b"\x58\x5A\x59\xC3"      # pop rax,rdx,rcx ; ret

    do_orig = len(code)

    def patch(at):
        struct.pack_into("<i", code, at, do_orig - (at + 4))

    for at in (jz_orig, jnz_ads, jnz_orig):
        patch(at)

    # orig copy — restore rcx/rdx from stack (top=rax, rdx, rcx)
    code += b"\x48\x8B\x4C\x24\x10"  # rcx
    code += b"\x48\x8B\x54\x24\x08"  # rdx
    code += b"\x0F\x28\x4A\x30"
    code += b"\x0F\x29\x49\x30"
    code += b"\x58\x5A\x59\xC3"

    # cam@+0x300 must stay below cmp@+0x580; state lives at +0x700.
    if len(code) > 0x270:
        raise RuntimeError(f"cam stub too large ({len(code)}), overlaps cmp@+0x580")
    vprot(h, cave, 0x1000)
    wb(h, cave, bytes(code))
    vprot(h, site)
    wb(h, site, b"\xE9" + struct.pack("<i", cave - (site + 5)) + b"\x90\x90\x90\x90")
    print(
        f"  cam hooked {CAM_HOOK:#x} -> {cave - base:#x} "
        f"({len(code)} bytes, veh-sameframe+bias+body-copy)"
    )



def key_down(vk):
    return (user32.GetAsyncKeyState(vk) & 0x8000) != 0


def install_fov_hooks(h, base, cave, scale_addr):
    """
    Hook movss [rax+0x38],xmm0 with Tavreth FOV1 scaling:

      if xmm0 > base: xmm0 = (xmm0 - base) * scale + base
      movss [rax+0x38], xmm0

    Also records fov object + raw value so Python can force-write if a later
    store path bypasses these hooks.
    """
    hooked = 0
    code_at = cave + FOV_STUB_OFF
    base_addr = cave + FOV_OFF_BASE
    hits_addr = cave + FOV_OFF_HITS
    obj_addr = cave + FOV_OFF_OBJ
    raw_addr = cave + FOV_OFF_RAW
    for site_rva in FOV_SITES:
        site = base + site_rva
        orig = rb(h, site, 5)
        if not orig:
            print(f"  FOV site {site_rva:#x} unreadable — skip")
            continue
        if orig[0] == 0xE9:
            vprot(h, site)
            wb(h, site, FOV_ORIG)
            orig = FOV_ORIG
        if orig != FOV_ORIG:
            print(f"  FOV site {site_rva:#x} bytes={orig.hex()} — skip")
            continue

        stub = bytearray()
        # save vanilla FOV + object for Python force-path
        stub += b"\x50"  # push rax
        stub += b"\x48\xA3" + struct.pack("<Q", obj_addr)  # mov [obj],rax
        stub += b"\xF3\x0F\x11\x05\x00\x00\x00\x00"  # movss [rip+raw],xmm0
        raw_at = len(stub) - 4
        stub += b"\x48\xFF\x05\x00\x00\x00\x00"  # inc qword [rip+hits]
        hits_at = len(stub) - 4
        stub += b"\x58"  # pop rax

        # Tavreth FOV1: comiss / jb skip / subss base / mulss scale / addss base
        stub += b"\x0F\x2F\x05\x00\x00\x00\x00"  # comiss xmm0,[rip+base]
        cmp_at = len(stub) - 4
        stub += b"\x72\x00"  # jb skip
        jb_at = len(stub) - 1
        stub += b"\xF3\x0F\x5C\x05\x00\x00\x00\x00"  # subss xmm0,[base]
        sub_at = len(stub) - 4
        stub += b"\xF3\x0F\x59\x05\x00\x00\x00\x00"  # mulss xmm0,[scale]
        mul_at = len(stub) - 4
        stub += b"\xF3\x0F\x58\x05\x00\x00\x00\x00"  # addss xmm0,[base]
        add_at = len(stub) - 4
        skip_at = len(stub)
        stub[jb_at] = skip_at - (jb_at + 1)

        stub += b"\xF3\x0F\x11\x40\x38"  # movss [rax+38],xmm0
        stub += b"\xE9\x00\x00\x00\x00"
        jmp_at = len(stub) - 4

        stub_addr = code_at

        def rip_disp(at, target, end):
            struct.pack_into("<i", stub, at, target - (stub_addr + end))

        # end offsets = instruction end relative to stub start for each rip-rel
        rip_disp(raw_at, raw_addr, raw_at + 4)
        rip_disp(hits_at, hits_addr, hits_at + 4)
        rip_disp(cmp_at, base_addr, cmp_at + 4)
        rip_disp(sub_at, base_addr, sub_at + 4)
        rip_disp(mul_at, scale_addr, mul_at + 4)
        rip_disp(add_at, base_addr, add_at + 4)
        struct.pack_into("<i", stub, jmp_at, (site + 5) - (stub_addr + len(stub)))

        if code_at + len(stub) > cave + 0x1000:
            print(f"  FOV stub overflow at {site_rva:#x} — stop")
            break
        vprot(h, stub_addr)
        wb(h, stub_addr, bytes(stub))
        vprot(h, site)
        wb(h, site, b"\xE9" + struct.pack("<i", stub_addr - (site + 5)))
        print(f"  FOV hooked {site_rva:#x} -> {stub_addr - base:#x} ({len(stub)}b)")
        hooked += 1
        code_at += (len(stub) + 15) & ~15
    return hooked


def write_fov_scale(h, cave, scale):
    wb(h, cave + FOV_OFF_SCALE, struct.pack("<f", float(scale)))
    wb(h, cave + FOV_OFF_BASE, struct.pack("<f", float(FOV_BASE)))


def read_fov_hits(h, cave):
    b = rb(h, cave + FOV_OFF_HITS, 8)
    return struct.unpack("<Q", b)[0] if b and len(b) == 8 else 0


def force_fov_write(h, cave, scale):
    """
    If hooks captured a FOV object, rewrite [obj+0x38] from last raw * formula.
    Fights late stores that bypass our hooked sites.
    """
    ob = rb(h, cave + FOV_OFF_OBJ, 8)
    rb_ = rb(h, cave + FOV_OFF_RAW, 4)
    if not ob or not rb_ or len(ob) != 8 or len(rb_) != 4:
        return None
    obj = struct.unpack("<Q", ob)[0]
    raw = struct.unpack("<f", rb_)[0]
    if obj < 0x10000 or obj > 0x7FFFFFFFFFFF:
        return None
    if not (0.25 < raw < 2.8):
        return None
    if raw <= FOV_BASE:
        out = raw
    else:
        out = (raw - FOV_BASE) * scale + FOV_BASE
    wb(h, obj + 0x38, struct.pack("<f", out))
    return out


def apply_fov_formula(raw, scale):
    if raw is None:
        return None
    if raw <= FOV_BASE:
        return raw
    return (raw - FOV_BASE) * scale + FOV_BASE


def main():
    kill_other_drivers()
    pid = wait_for_game()
    h = kernel32.OpenProcess(0x1F0FFF, False, pid)
    base, mod_size = get_module(pid)
    _cleanup["h"], _cleanup["base"] = h, base
    atexit.register(_atexit_restore)

    print(f"FPS driver (synced cam + cmp head capture) PID={pid}")
    print(f"  module size {mod_size:#x}")
    restore_sites(h, base)

    cave = base + CAVE_RVA
    # Layout: draw@0, enable@0x180, cam@0x300 (<0x270), cmp@0x580, state@0x700,
    # FOV block@0x780 (scale/base/hits/obj/raw), FOV stubs@0x800.
    state = cave + 0x700
    fov_scale_addr = cave + FOV_OFF_SCALE
    vprot(h, cave, 0x1000)
    # Clear through seat params (+0xA0); FOV block rewritten next.
    wb(h, state, b"\x00" * 0xC0)
    wb(h, cave + FOV_OFF_SCALE, b"\x00" * 0x30)  # scale..raw
    write_fov_scale(h, cave, 1.0)

    types = _head_type_addrs(base, h)
    print(f"  head types: {len(types)} ({', '.join(hex(t - base) if base <= t < base + mod_size else hex(t) for t in types)})")

    install_call_hook(
        h, base, DRAW_CALL_SITE, cave + 0x00, state, 0x1F0,
        bytes.fromhex("41FF90F0010000"), types,
    )
    install_call_hook(
        h, base, ENABLE_CALL_SITE, cave + 0x180, state, 0x190,
        bytes.fromhex("41FF9090010000"), types,
    )
    install_cam_hook(h, base, cave + 0x300, state)
    install_cmp_capture(h, base, cave + 0x580, state, types, mod_size)
    n_fov = install_fov_hooks(h, base, cave, fov_scale_addr)
    print(
        f"F1=FPS | RMB=ADS/scope | C=prone eye | 3rd (head on) | "
        f"bias {LOOK_FWD}/{LOOK_DOWN} | "
        f"FOV*{FOV_SCALE:.2f} (PgUp/Dn ]/[ Numpad+/- , {n_fov} hooks) | "
        f"eye=root-track+move-soft | yaw=hook-soft | veh=driver-seat\n"
    )

    for vk in (VK_F1, *FOV_UP_KEYS, *FOV_DOWN_KEYS):
        user32.GetAsyncKeyState(vk)
    time.sleep(0.25)
    user32.GetAsyncKeyState(VK_F1)

    fps_on = False
    was_f1 = False
    was_ads = False
    was_ads_pause = False
    was_fov_up = was_fov_down = False
    ignore_until = time.time() + 1.5
    n = 0
    last_head = 0
    latched_hp = 0  # survive capture gaps after vehicles / prone
    hide_armed = False
    hide_tick = 0
    show_left = 0
    stale_head = 0
    ads_until = 0.0
    ads_down_at = 0.0
    ads_exit_until = 0.0
    move_until = 0.0
    interact_until = 0.0
    veh_until = 0.0
    stance_until = 0.0
    body_look = None
    pub_look = None
    bias_look = None
    smooth_eye = None
    eh_smooth = None
    last_stance = STANCE_STAND
    last_root = None
    last_root_t = 0.0
    root_speed = 0.0
    bias_fwd = LOOK_FWD
    bias_down = LOOK_DOWN
    prone_on = False
    was_c = False
    was_in_veh = False
    veh_profile = "cabin"
    last_veh_profile = None
    fov_scale = FOV_SCALE

    def clear_mode_state(keep_head=False):
        nonlocal ads_until, ads_down_at, ads_exit_until
        nonlocal move_until, interact_until, veh_until, stance_until
        nonlocal body_look, pub_look, bias_look, smooth_eye, eh_smooth, last_root
        nonlocal root_speed, bias_fwd, bias_down, prone_on, last_stance, was_in_veh
        nonlocal veh_profile, last_veh_profile
        nonlocal latched_hp, hide_tick, hide_armed
        ads_until = ads_down_at = ads_exit_until = 0.0
        move_until = interact_until = veh_until = 0.0
        stance_until = 0.0
        body_look = pub_look = bias_look = smooth_eye = eh_smooth = last_root = None
        root_speed = 0.0
        bias_fwd, bias_down = LOOK_FWD, LOOK_DOWN
        prone_on = False
        was_in_veh = False
        veh_profile = "cabin"
        last_veh_profile = None
        last_stance = STANCE_STAND
        if not keep_head:
            latched_hp = 0
            hide_tick = 0
            hide_armed = False
        _player_p["p"] = 0
        wb(h, state + 0x01, b"\x00")
        publish_veh_seat_state(h, state, None, False)

    while True:
        if not kernel32.ReadProcessMemory(
            h, base, (ctypes.c_char * 1)(), 1, ctypes.byref(ctypes.c_size_t())
        ):
            print("Game closed.")
            return

        now = time.time()
        f1 = key_down(VK_F1)
        if now >= ignore_until and f1 and not was_f1:
            hp = u64(h, state + 0x08) or 0
            if not fps_on:
                # Prime eye buffer before enabling hook (avoid writing 0,0,0).
                eye = None
                if head_type_ok(h, base, hp):
                    eye = eye_from_head(h, hp)
                if eye is None:
                    root = find_player_root(h, base)
                    if root:
                        eye = (root[0], root[1], root[2] + EYE_STAND)
                if eye is not None:
                    wb(h, state + 0x20, struct.pack("<ffff", eye[0], eye[1], eye[2], 1.0))
                wb(h, state + 0x02, b"\x00")
                wb(h, state + 0x00, b"\x01")
                write_fov_scale(h, cave, fov_scale)
                fps_on = True
                last_head = 0
                show_left = 0
                stale_head = 0
                # Keep latched head across F1 so mesh doesn't pop back in.
                clear_mode_state(keep_head=True)
                if head_type_ok(h, base, hp):
                    latched_hp = hp
                print(
                    f"F1 -> FIRST PERSON (hooked cam; RMB pauses for scope; "
                    f"FOV*{fov_scale:.2f})",
                    flush=True,
                )
            else:
                wb(h, state + 0x00, b"\x00")
                wb(h, state + 0x01, b"\x00")
                wb(h, state + 0x02, b"\x00")
                write_fov_scale(h, cave, 1.0)
                fps_on = False
                clear_body_yaw(h, state)
                show_hp = latched_hp if head_type_ok(h, base, latched_hp) else hp
                if show_hp and head_comps_ok(h, base, show_hp):
                    head_fn_mem(h, show_hp, False)
                hide_armed = False
                last_head = 0
                show_left = 400
                stale_head = 0
                clear_mode_state(keep_head=False)
                print("F1 -> 3rd person (head on, cam released)", flush=True)
        was_f1 = f1

        fov_up = any(key_down(k) for k in FOV_UP_KEYS)
        fov_down = any(key_down(k) for k in FOV_DOWN_KEYS)
        if fps_on and fov_up and not was_fov_up:
            fov_scale = min(FOV_MAX, round(fov_scale + FOV_STEP, 2))
            write_fov_scale(h, cave, fov_scale)
            forced = force_fov_write(h, cave, fov_scale)
            hits = read_fov_hits(h, cave)
            print(
                f"  FOV*{fov_scale:.2f} hits={hits}"
                + (f" raw-> {forced:.3f}" if forced is not None else " (waiting FOV store)"),
                flush=True,
            )
        if fps_on and fov_down and not was_fov_down:
            fov_scale = max(FOV_MIN, round(fov_scale - FOV_STEP, 2))
            write_fov_scale(h, cave, fov_scale)
            forced = force_fov_write(h, cave, fov_scale)
            hits = read_fov_hits(h, cave)
            print(
                f"  FOV*{fov_scale:.2f} hits={hits}"
                + (f" raw-> {forced:.3f}" if forced is not None else " (waiting FOV store)"),
                flush=True,
            )
        was_fov_up, was_fov_down = fov_up, fov_down

        ads = key_down(VK_RBUTTON)
        if ads:
            ads_until = now + ADS_HOLD_S
            if not was_ads:
                ads_down_at = now
        else:
            ads_down_at = 0.0
        ads_eye = ads or now < ads_until
        # Hand cam to game only after the shoulder blend — not on RMB edge.
        ads_pause = bool(
            ads and ads_down_at and (now - ads_down_at) >= ADS_PAUSE_DELAY_S
        )
        # Crouch = Ctrl held only. Ghost hold after Ctrl-up caused stand↔crouch chaos.
        crouch = key_down(VK_LCONTROL) or key_down(VK_RCONTROL)
        c_key = key_down(VK_C)
        moving = any(key_down(k) for k in VK_WASD)
        if moving:
            move_until = now + MOVE_HOLD_S
        move_eye = moving or now < move_until
        # Soft XY through move hold + short settle (avoids stop XY snap).
        soft_eye = move_eye or (now < move_until + MOVE_SETTLE_S)
        using = key_down(VK_E)
        if using:
            interact_until = now + INTERACT_HOLD_S
        interact_eye = using or now < interact_until

        if fps_on:
            wb(h, state + 0x01, b"\x01" if ads_pause else b"\x00")
            if ads_pause and not was_ads_pause:
                print("  ADS — scope cam (after FPS hold)")
            elif was_ads_pause and not ads_pause:
                # Scope → FPS: snap framing to current stance (no ghost crouch).
                ads_exit_until = now + ADS_EXIT_SNAP_S
                bias_fwd, bias_down = bias_targets(
                    crouch=crouch, ads_eye=False, prone=bool(prone_on),
                )
                bias_look = None
                smooth_eye = None
                eh_smooth = None
                hide_armed = False
                print("  ADS off — FPS cam resumed (snap bias/eye)", flush=True)
            elif was_ads and not ads:
                print("  ADS off — FPS cam resumed")

            eye = None
            src = "?"
            xform = find_player_xform(h, base)
            root = (xform[0], xform[1], xform[2]) if xform else None
            publish_player_root(h, state, root)

            # Latch on type OR near-root bone (vehicle type-siblings). Comps often
            # empty in vehicles — was head=no; epilogue/near-skip still hides.
            cand = u64(h, state + 0x08) or 0
            cand_ok = head_type_ok(h, base, cand) or local_head_near(h, cand, root)
            if cand_ok:
                if cand != latched_hp:
                    tag = ""
                    if not head_type_ok(h, base, cand):
                        tag = " (near)"
                    elif not head_comps_ok(h, base, cand):
                        tag = " (no-comps)"
                    print(f"  head latch {cand:#x}{tag}", flush=True)
                latched_hp = cand
            hp = 0
            if latched_hp and (
                head_type_ok(h, base, latched_hp)
                or local_head_near(h, latched_hp, root)
            ):
                hp = latched_hp
            elif latched_hp > 0x10000000000:
                hp = latched_hp  # transient fail — keep trying hide

            if hp and head_comps_ok(h, base, hp):
                hide_tick += 1
                vis = rb(h, hp + 0x68, 1)
                need_hide = (
                    (not hide_armed)
                    or (vis is not None and vis[0] != 1)
                    or (hide_tick % HEAD_HIDE_EVERY == 0)
                )
                if need_hide:
                    ok = head_fn_mem(h, hp, True)
                    if ok and not hide_armed:
                        print(f"  head_fn hide {hp:#x}")
                    if ok:
                        hide_armed = True
                        last_head = hp

            bone = eye_from_head(h, hp) if hp else None
            if bone:
                stale_head = 0
            elif hp:
                stale_head += 1

            # Mount teleport only when not already seated (heli/drive motion ≠ mount).
            already_veh = now < veh_until
            veh_snap = False
            if (not already_veh) and root and last_root and last_root_t > 0:
                dt_snap = now - last_root_t
                if 0.02 <= dt_snap <= 0.30:
                    snap_dxy = math.hypot(
                        root[0] - last_root[0], root[1] - last_root[1],
                    )
                    if snap_dxy >= VEH_ENTER_SNAP:
                        veh_snap = True

            root_speed, last_root, last_root_t = update_root_speed(
                root, last_root, last_root_t, now, root_speed,
            )

            # Vehicle / heli cabin — snap or seat bone; never sprint speed.
            sprinting = bool(key_down(VK_SHIFT))
            if seated_in_vehicle(
                root, bone, root_speed,
                snap=veh_snap, already=already_veh, sprinting=sprinting,
            ):
                if not already_veh:
                    print(
                        f"  VEH latch"
                        f"{' snap' if veh_snap else ' seat'}"
                        f" spd={root_speed:.1f}",
                        flush=True,
                    )
                veh_until = now + VEH_HOLD_S
            elif already_veh and on_foot_again(root, bone, root_speed):
                veh_until = 0.0
                print("  VEH clear (on foot)", flush=True)
            in_veh = now < veh_until
            rp = xform[3] if xform else None
            if in_veh:
                veh_profile = classify_veh(h, rp)
                _l, _f, _ez, _lf, _ld, veh_fov = veh_seat_params(veh_profile)
                write_fov_scale(h, cave, max(fov_scale, veh_fov))
                if not was_in_veh or veh_profile != last_veh_profile:
                    tag = "bike/lean" if veh_profile == "lean" else "cabin"
                    print(f"  VEH {tag} FOV*{max(fov_scale, veh_fov):.2f}", flush=True)
                    last_veh_profile = veh_profile
            elif was_in_veh and not in_veh:
                write_fov_scale(h, cave, fov_scale)
                last_stance = stance_of(
                    crouch=key_down(VK_LCONTROL) or key_down(VK_RCONTROL),
                    prone=False,
                )
                eh_smooth = None
                smooth_eye = None
                last_veh_profile = None
                print(f"  FOV*{fov_scale:.2f} (on foot)", flush=True)
            was_in_veh = in_veh

            # Prone eye follows body pose — C toggle alone stuck prone after stand
            # (felt like a random zoom into the ground camera).
            if in_veh:
                if prone_on:
                    prone_on = False
            else:
                bp = bone_pose_prone(root, bone)
                if bp is False and prone_on:
                    prone_on = False
                    eh_smooth = None
                    smooth_eye = None
                    print("  prone off (standing)", flush=True)
                elif bp is True and not prone_on:
                    prone_on = True
                    eh_smooth = None
                    smooth_eye = None
                    print("  prone on (bone)", flush=True)
                if c_key and not was_c:
                    # Manual nudge; standing bone clears it next if you stood up.
                    prone_on = not prone_on
                    eh_smooth = None
                    smooth_eye = None
                    print("  PRONE eye ON" if prone_on else "  prone eye off", flush=True)
                if crouch and prone_on:
                    prone_on = False
                    eh_smooth = None
                    smooth_eye = None
                    print("  prone off (crouch)", flush=True)

            cam = u64(h, base + CAM_PTR)
            fx = fy = fz = 0.0
            rx = ry = 0.0
            if cam:
                fx, fy, fz = look_dir(h, cam)
                rx = f32(h, cam + 0x00) or 0.0
                ry = f32(h, cam + 0x04) or 0.0

            # Exclusive modes: VEH > prone > crouch > stand.
            head_trusted = False
            prone = bool(prone_on) and not in_veh
            crouch_eye = bool(crouch) and not prone and not in_veh
            stance = stance_of(crouch=crouch_eye, prone=prone)

            stance_snap = False
            if not in_veh and stance != last_stance:
                stance_until = now + STANCE_BLEND_S
                stance_snap = True
                eh_smooth = None
                smooth_eye = None
                bias_look = None
                clear_body_yaw(h, state)
                pub_look = None
                bias_fwd, bias_down = bias_targets(
                    crouch=crouch_eye, ads_eye=ads_eye, prone=prone,
                )
                tag = {
                    STANCE_PRONE: "prone",
                    STANCE_CROUCH: "crouch",
                    STANCE_STAND: "stand",
                }.get(stance, "?")
                print(f"  stance -> {tag}", flush=True)
            if not in_veh:
                last_stance = stance
            stance_blend = (not in_veh) and (now < stance_until)

            # During ADS entry hold, stay on body/cabin/prone eye (no 3rd flash).
            eh_tgt = eh_for_stance(stance)
            if in_veh and not ads_pause and root:
                eye = vehicle_cabin_eye(h, root, rp, profile=veh_profile)
                src = "veh-bike" if veh_profile == "lean" else "veh-cabin"
            elif root and not in_veh and not ads_pause:
                eye = stance_target_eye(h, root, rp, stance, eh_tgt)
                if prone:
                    src = "body-prone"
                elif ads:
                    src = "body-ads-enter"
                elif ads_eye:
                    src = "body-ads"
                elif interact_eye:
                    src = "body-use"
                elif moving:
                    src = "body-move"
                elif crouch_eye:
                    src = "body-crouch"
                else:
                    src = "body"
            elif root and ads_pause:
                eye = stance_target_eye(h, root, rp, stance, eh_tgt)
                src = "ads-pause"

            # Stale bone: keep latched head for hide — never wipe to head=no.
            if not in_veh and stale_head >= 90:
                stale_head = 0

            # Never trust bone eye in the cam hook — head bone = inside-skull /
            # roof seat. Body/cabin buffer only.
            wb(h, state + 0x02, b"\x00")
            if eye is None and root:
                if in_veh:
                    eye = vehicle_cabin_eye(h, root, rp, profile=veh_profile)
                    src = "veh-bike" if veh_profile == "lean" else "veh-cabin"
                else:
                    eye = stance_target_eye(h, root, rp, stance, eh_tgt)
                    src = "body"

            # Roof guard (cabin only): seat root + standing +1.7m punches roof.
            # Lean/bike uses body-up height — world dz is supposed to shrink.
            if (
                root
                and eye
                and in_veh
                and veh_profile == "cabin"
                and (eye[2] - root[2]) > (EYE_VEHICLE + 0.35)
            ):
                eye = vehicle_cabin_eye(h, root, rp, profile="cabin") or (
                    root[0], root[1], root[2] + EYE_VEHICLE
                )
                src = "roof-guard"

            ads_exit_snap = now < ads_exit_until
            if in_veh and not ads_pause:
                # Buffer is fallback only — live eye is cam-hook same-frame.
                smooth_eye = eye
                eh_smooth = None
            elif ads_exit_snap and root is not None:
                eh_smooth = eh_tgt
                smooth_eye = stance_target_eye(h, root, rp, stance, eh_smooth)
            elif root is not None and not in_veh:
                eh_a = EYE_EH_STANCE if (stance_blend or stance_snap) else EYE_EH_SMOOTH
                smooth_eye, eh_smooth = track_stance_eye(
                    h,
                    smooth_eye,
                    root,
                    rp,
                    stance,
                    eh_smooth,
                    eh_tgt,
                    moving=soft_eye or ads,
                    snap=stance_snap,
                    eh_alpha=eh_a,
                )
            else:
                smooth_eye = eye
            # Always keep buffer primed (hook fallback if bone blips).
            write_eye_state(h, state, smooth_eye)

            if ads_pause:
                # Scope owns framing once we hand off.
                bias_fwd, bias_down = 0.0, 0.0
                bias_look = None
                write_bias_state(h, state, 0.0, 0.0, 0.0, 0.0)
                publish_veh_seat_state(h, state, None, False)
                clear_body_yaw(h, state)
                pub_look = None
            elif in_veh:
                # Seat params clear most mesh; bias finishes the forward push.
                _l, _sf, _ez, _lf, look_down, veh_fov = veh_seat_params(veh_profile)
                live_fov = max(fov_scale, veh_fov)
                write_fov_scale(h, cave, live_fov)
                force_fov_write(h, cave, live_fov)
                if veh_profile == "lean":
                    bias_fwd, bias_down = VEH_BIKE_BIAS_FWD, VEH_BIKE_BIAS_DOWN
                else:
                    bias_fwd, bias_down = VEH_BIAS_FWD, VEH_BIAS_DOWN
                if rp:
                    fwd = _basis_vec(h, rp, 0x30)
                    if fwd:
                        fxy = _horiz_unit(fwd[0], fwd[1])
                        if fxy:
                            write_bias_state(
                                h, state, fxy[0], fxy[1], bias_fwd, bias_down,
                            )
                        else:
                            write_bias_state(h, state, 0.0, 0.0, 0.0, bias_down)
                    else:
                        write_bias_state(h, state, 0.0, 0.0, 0.0, bias_down)
                else:
                    write_bias_state(h, state, 0.0, 0.0, 0.0, bias_down)
                publish_veh_seat_state(h, state, rp, True, profile=veh_profile)
                bias_look = None
                pub_look = None
            else:
                publish_veh_seat_state(h, state, None, False)
                tgt_fwd, tgt_down = bias_targets(
                    crouch=crouch_eye, ads_eye=ads_eye, prone=prone,
                )
                if ads_exit_snap or stance_snap or (ads_eye and bias_fwd < tgt_fwd):
                    bias_fwd, bias_down = tgt_fwd, tgt_down
                else:
                    ease = BIAS_STANCE_EASE if stance_blend else BIAS_EASE
                    bias_fwd = bias_fwd * (1.0 - ease) + tgt_fwd * ease
                    bias_down = bias_down * (1.0 - ease) + tgt_down * ease
                if soft_eye and not ads_exit_snap and not stance_snap:
                    bias_look = smooth_look_xy(fx, fy, bias_look, BIAS_LOOK_MOVE)
                else:
                    bias_look = body_look_xy(fx, fy)

                if cam:
                    bx, by = bias_look if bias_look else (fx, fy)
                    write_bias_state(h, state, bx, by, bias_fwd, bias_down)

                    # Standing look→body only. Move/loot/prone/crouch: anim owns yaw
                    # (crouch yaw publish shoved the torso into the lens).
                    yaw_ok = (
                        (not interact_eye)
                        and (not move_eye)
                        and (not prone)
                        and (not crouch_eye)
                        and (not stance_blend)
                    )
                    if yaw_ok and xform and smooth_eye is not None:
                        body_look = smooth_look_xy(fx, fy, body_look)
                        _rx, _ry, rz, rp = xform
                        eye_dz = smooth_eye[2] - rz
                        if body_look and 0.7 <= eye_dz <= 2.2:
                            if look_changed(pub_look, body_look):
                                publish_body_yaw(
                                    h, state, rp, body_look[0], body_look[1],
                                )
                                pub_look = body_look
                            else:
                                wb(h, state + 0x40, struct.pack("<Q", rp))
                        else:
                            clear_body_yaw(h, state)
                            pub_look = None
                    else:
                        clear_body_yaw(h, state)
                        pub_look = None
                else:
                    write_bias_state(h, state, 0.0, 0.0, 0.0, 0.0)
                    clear_body_yaw(h, state)

            if not ads_pause:
                force_fov_write(h, cave, fov_scale if not in_veh else max(
                    fov_scale,
                    FOV_SCALE_BIKE if veh_profile == "lean" else FOV_SCALE_VEH,
                ))

            n += 1
            if n % 200 == 0:
                hits = u64(h, state + 0x18) or 0
                skips = u64(h, state + 0x10) or 0
                fov_hits = read_fov_hits(h, cave)
                cam = u64(h, base + CAM_PTR)
                cz = f32(h, cam + 0x38) if cam else None
                head_s = f"{hp:#x}" if hp else "no"
                vis = rb(h, hp + 0x68, 1) if hp else None
                pose = (
                    "veh" if in_veh
                    else ("prone" if prone else ("crouch" if crouch_eye else "stand"))
                )
                print(
                    f"  sync hits={hits} caps={skips} head={head_s} "
                    f"vis68={vis[0] if vis else '-'} src={src} camz={cz} "
                    f"{pose}"
                    f"{' ADS' if ads_eye and not in_veh else ''}"
                    f"{' move' if moving else ''}"
                    f"{' USE' if interact_eye else ''}"
                    f" spd={root_speed:.1f} fovhits={fov_hits} FOV*{fov_scale:.2f}"
                )
        else:
            # 3rd person: keep forcing head visible if we ever hid it.
            publish_player_root(h, state, None)
            publish_veh_seat_state(h, state, None, False)
            hp = u64(h, state + 0x08) or 0
            if head_type_ok(h, base, hp) and head_comps_ok(h, base, hp):
                vis = rb(h, hp + 0x68, 1)
                if show_left > 0 or (vis and vis[0] != 0):
                    head_fn_mem(h, hp, False)
            if show_left > 0:
                show_left -= 1
            wb(h, state + 0x01, b"\x00")

        was_ads = ads
        was_ads_pause = ads_pause if fps_on else False
        was_c = c_key
        time.sleep(0.003 if fps_on else 0.006)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
        _atexit_restore()
