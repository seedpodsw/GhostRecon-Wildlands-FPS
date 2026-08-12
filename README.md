# Ghost Recon Wildlands — First Person (Last Rites / TU24)

**EAC stubs** + **FPS driver** for offline / modded play.

Credits: **Tavreth** (1st Person), **SunBeam** (EAC stubs).

| File | Role |
|------|------|
| `fps_driver.py` | First-person camera + head hide |
| `eac_stubs/` | SunBeam EAC override DLLs |
| `use_mod.bat` / `use_og.bat` | Install stubs + run, or restore stock EAC |

Game path default: `C:\Program Files (x86)\Steam\steamapps\common\Wildlands`  
(`WILDLANDS_PATH` to override)

---

## Install

```bat
git clone https://github.com/seedpodsw/GhostRecon-Wildlands-FPS.git
cd GhostRecon-Wildlands-FPS
use_mod.bat
```

Run as Admin if the game is under Program Files. Load into the world → **F1**.

```bat
python -u toggle_game_files.py eac --run --driver
```

Stock EAC back: `use_og.bat`

---

## Controls

| Key | Action |
|-----|--------|
| **F1** | First / third person |
| **RMB** | ADS / scope (pause FPS cam) |
| **Ctrl** | Crouch eye |
| **C** | Prone eye |
| **Page Up / Down** | FOV wider / narrower |
| **]/ / [** or **Numpad +/-** | FOV (same) |

---

## Manual EAC

```text
eac_stubs\EasyAntiCheat_x64.dll  →  Wildlands\EasyAntiCheat\
eac_stubs\EasyAntiCheat_x86.dll  →  Wildlands\EasyAntiCheat\
```

Then: `python -u fps_driver.py`

Does not ship `GRW.exe`. Offline / modded only.
