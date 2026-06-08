"""Associate the .kaboom project extension with Anthony Intra so double-clicking
a project file opens the app on it.

Registers under HKEY_CURRENT_USER (no admin rights needed). Run it once:
    python associer_kaboom.py            (uses pythonw + the launcher script)
    python associer_kaboom.py "C:\\path\\AnthonyIntra.exe"   (use a built .exe)

Re-run after moving the app folder or after building a new .exe.
"""
from __future__ import annotations

import ctypes
import sys
import winreg
from pathlib import Path

EXT = ".kaboom"
PROGID = "AnthonyIntra.Project"
FRIENDLY = "Projet Anthony Intra"
BASE = Path(__file__).resolve().parent
LAUNCHER = BASE / "layers_profiles_desktop.py"


def _open_command() -> str:
    # If a built .exe is passed, point the association at it; otherwise launch
    # the Python launcher with pythonw (no console window).
    if len(sys.argv) > 1 and sys.argv[1].lower().endswith(".exe"):
        exe = Path(sys.argv[1]).resolve()
        return f'"{exe}" "%1"'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = Path(sys.executable)
    return f'"{pythonw}" "{LAUNCHER}" "%1"'


def _set(subkey: str, value: str, name: str = "") -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def main() -> None:
    command = _open_command()
    _set(rf"Software\Classes\{EXT}", PROGID)
    _set(rf"Software\Classes\{PROGID}", FRIENDLY)
    _set(rf"Software\Classes\{PROGID}\shell\open\command", command)
    # Tell Explorer the association changed so it takes effect immediately.
    try:
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
    except Exception:
        pass
    print(f"Association {EXT} -> {FRIENDLY} : OK")
    print(f"  commande d'ouverture : {command}")
    print("Double-clique maintenant un fichier .kaboom pour ouvrir l'app dessus.")


if __name__ == "__main__":
    main()
