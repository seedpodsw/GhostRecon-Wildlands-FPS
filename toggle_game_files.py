#!/usr/bin/env python3
"""
Toggle Wildlands between stock (OG) EAC/GRW and offline mod stubs + FPS driver.

Usage:
  python toggle_game_files.py status
  python toggle_game_files.py eac          # backup stock EAC, install stubs only
  python toggle_game_files.py og           # restore stock EAC (+ GRW backup if present)
  python toggle_game_files.py mod          # install EAC stubs (+ mod GRW if you have one)
  python toggle_game_files.py mod --run --driver
  python toggle_game_files.py og --run

Env:
  WILDLANDS_PATH  override game folder (default Steam Wildlands path)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

MODS = os.path.dirname(os.path.abspath(__file__))
GAME = os.environ.get(
    "WILDLANDS_PATH",
    r"C:\Program Files (x86)\Steam\steamapps\common\Wildlands",
)
SETS = os.path.join(MODS, "file_sets")
MOD_SET = os.path.join(SETS, "mod")
OG_SET = os.path.join(SETS, "og")
STATE = os.path.join(MODS, "file_toggle_state.json")
STUB_DIR = os.path.join(MODS, "eac_stubs")

GRW = os.path.join(GAME, "GRW.exe")
GRW_BACKUP = os.path.join(GAME, "GRW_backup.exe")
EAC_DIR = os.path.join(GAME, "EasyAntiCheat")
EAC64 = os.path.join(EAC_DIR, "EasyAntiCheat_x64.dll")
EAC86 = os.path.join(EAC_DIR, "EasyAntiCheat_x86.dll")
EAC_BAK_DIR = os.path.join(EAC_DIR, "backup_original_eac")
EAC64_OG = os.path.join(EAC_BAK_DIR, "EasyAntiCheat_x64.dll")
EAC86_OG = os.path.join(EAC_BAK_DIR, "EasyAntiCheat_x86.dll")
EAC64_STUB = os.path.join(STUB_DIR, "EasyAntiCheat_x64.dll")
EAC86_STUB = os.path.join(STUB_DIR, "EasyAntiCheat_x86.dll")

# Real EAC x64 is ~700KB+; SunBeam stubs are a few KB.
STUB_SIZE_MAX = 20_000


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_dirs() -> None:
    os.makedirs(MOD_SET, exist_ok=True)
    os.makedirs(os.path.join(MOD_SET, "EasyAntiCheat"), exist_ok=True)
    os.makedirs(OG_SET, exist_ok=True)
    os.makedirs(os.path.join(OG_SET, "EasyAntiCheat"), exist_ok=True)
    os.makedirs(EAC_BAK_DIR, exist_ok=True)


def save_state(mode: str) -> None:
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump({"mode": mode, "updated": time.time()}, f, indent=2)


def load_state() -> str:
    if not os.path.isfile(STATE):
        return "unknown"
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f).get("mode", "unknown")
    except Exception:
        return "unknown"


def kill_named(names: tuple[str, ...]) -> None:
    for name in names:
        subprocess.run(
            ["taskkill", "/F", "/IM", name],
            capture_output=True,
            text=True,
        )


def kill_fps_drivers() -> None:
    try:
        subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
                "| Where-Object { $_.CommandLine -match 'fps_driver' } "
                "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }",
            ],
            text=True,
        )
    except Exception:
        pass


def copy_file(src: str, dst: str) -> None:
    if not os.path.isfile(src):
        raise FileNotFoundError(src)
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    last = None
    for _ in range(8):
        try:
            shutil.copy2(src, dst)
            return
        except OSError as e:
            last = e
            time.sleep(0.35)
    raise last  # type: ignore[misc]


def require_stubs() -> None:
    if not os.path.isfile(EAC64_STUB) or not os.path.isfile(EAC86_STUB):
        raise SystemExit(
            f"Missing EAC stubs in {STUB_DIR}\n"
            "Need EasyAntiCheat_x64.dll + EasyAntiCheat_x86.dll (SunBeam)."
        )


def is_stub_dll(path: str) -> bool:
    return os.path.isfile(path) and os.path.getsize(path) <= STUB_SIZE_MAX


def backup_stock_eac() -> None:
    """Keep one copy of the real EAC DLLs before first stub install."""
    ensure_dirs()
    for live, bak in ((EAC64, EAC64_OG), (EAC86, EAC86_OG)):
        if not os.path.isfile(live):
            continue
        if os.path.isfile(bak):
            continue
        if is_stub_dll(live):
            print(f"  skip backup (already stub): {os.path.basename(live)}")
            continue
        copy_file(live, bak)
        print(f"  backed up stock {os.path.basename(live)} -> backup_original_eac/")


def install_eac_stubs() -> None:
    require_stubs()
    if not os.path.isdir(GAME):
        raise SystemExit(f"Game folder not found: {GAME}\nSet WILDLANDS_PATH if needed.")
    ensure_dirs()
    kill_fps_drivers()
    kill_named(("GRW.exe", "rungame.exe"))
    time.sleep(0.5)
    backup_stock_eac()
    copy_file(EAC64_STUB, EAC64)
    copy_file(EAC86_STUB, EAC86)
    save_state("mod")
    print("  EAC dlls <- eac_stubs/ (SunBeam)")
    print("Mode: EAC stubs installed (offline / modded)")


def snapshot_mod_from_live() -> None:
    ensure_dirs()
    print("  snapshotting live files -> file_sets/mod/")
    if os.path.isfile(GRW):
        copy_file(GRW, os.path.join(MOD_SET, "GRW.exe"))
    for live, name in ((EAC64, "EasyAntiCheat_x64.dll"), (EAC86, "EasyAntiCheat_x86.dll")):
        dst = os.path.join(MOD_SET, "EasyAntiCheat", name)
        if os.path.isfile(live):
            copy_file(live, dst)
        elif name.endswith("x64.dll") and os.path.isfile(EAC64_STUB):
            copy_file(EAC64_STUB, dst)
        elif name.endswith("x86.dll") and os.path.isfile(EAC86_STUB):
            copy_file(EAC86_STUB, dst)


def detect_mode() -> str:
    if is_stub_dll(EAC64):
        return "mod"
    if os.path.isfile(GRW) and os.path.isfile(GRW_BACKUP):
        if sha256(GRW) == sha256(GRW_BACKUP):
            return "og"
    if os.path.isfile(EAC64) and not is_stub_dll(EAC64):
        return "og"
    return "unknown"


def switch_og() -> None:
    ensure_dirs()
    print("Switching to OG (stock) files...")
    kill_fps_drivers()
    kill_named(("GRW.exe", "rungame.exe"))
    time.sleep(0.8)

    if not os.path.isfile(EAC64_OG) or not os.path.isfile(EAC86_OG):
        raise SystemExit(
            "No stock EAC backup at EasyAntiCheat/backup_original_eac/.\n"
            "Verify Steam files, or restore your own backup of the real EAC DLLs."
        )

    if os.path.isfile(GRW_BACKUP):
        copy_file(GRW_BACKUP, GRW)
        print("  GRW.exe <- GRW_backup.exe")
    else:
        print("  GRW.exe left as-is (no GRW_backup.exe)")

    copy_file(EAC64_OG, EAC64)
    copy_file(EAC86_OG, EAC86)
    save_state("og")
    print("  EAC dlls <- backup_original_eac/")
    print("Mode: OG")


def switch_mod() -> None:
    """Install EAC stubs; restore modded GRW only if a local snapshot exists."""
    print("Switching to modded / offline files...")
    install_eac_stubs()

    mod_grw = os.path.join(MOD_SET, "GRW.exe")
    if os.path.isfile(mod_grw):
        copy_file(mod_grw, GRW)
        print("  GRW.exe <- file_sets/mod/GRW.exe")
    else:
        print("  GRW.exe left as-is (no local mod snapshot — fine for Last Rites + FPS driver)")
    print("Mode: MOD")


def run_game() -> None:
    if not os.path.isfile(GRW):
        raise SystemExit(f"Missing {GRW}")
    print("Launching GRW.exe...")
    subprocess.Popen([GRW], cwd=GAME)


def run_fps_driver() -> None:
    driver = os.path.join(MODS, "fps_driver.py")
    print("Starting fps_driver.py...")
    subprocess.Popen(
        [sys.executable, "-u", driver],
        cwd=MODS,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )


def status() -> None:
    print(f"Mods folder : {MODS}")
    print(f"Game folder : {GAME}")
    print(f"Live detect : {detect_mode()}")
    print(f"Saved state : {load_state()}")
    if os.path.isfile(GRW) and os.path.isfile(GRW_BACKUP):
        print(f"GRW == backup: {sha256(GRW) == sha256(GRW_BACKUP)}")
    eac_sz = os.path.getsize(EAC64) if os.path.isfile(EAC64) else -1
    print(f"EAC x64 size: {eac_sz}  (stub~4608, real~700000+)")
    print(f"Stub pack   : {os.path.isdir(STUB_DIR) and os.path.isfile(EAC64_STUB)}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Toggle OG <-> EAC stubs / modded Wildlands")
    ap.add_argument("mode", choices=("og", "mod", "eac", "status", "toggle"))
    ap.add_argument("--run", action="store_true", help="Launch GRW after switch")
    ap.add_argument(
        "--driver",
        action="store_true",
        help="With mod/eac --run, also start fps_driver.py",
    )
    args = ap.parse_args()

    if args.mode == "status":
        status()
        return

    if args.mode == "toggle":
        args.mode = "og" if detect_mode() == "mod" else "mod"

    if args.mode == "og":
        switch_og()
        if args.run:
            run_game()
    elif args.mode == "eac":
        install_eac_stubs()
        if args.run:
            run_game()
            if args.driver:
                time.sleep(2.0)
                run_fps_driver()
    else:
        switch_mod()
        if args.run:
            run_game()
            if args.driver:
                time.sleep(2.0)
                run_fps_driver()

    print("\nQuick cmds:")
    print("  python toggle_game_files.py eac --run --driver")
    print("  python toggle_game_files.py og")
    print("  python toggle_game_files.py status")


if __name__ == "__main__":
    try:
        main()
    except PermissionError:
        print(
            "Permission denied writing into the game folder.\n"
            "Re-run from an elevated prompt, or move the game out of Program Files.",
            file=sys.stderr,
        )
        sys.exit(1)
