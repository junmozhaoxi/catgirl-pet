"""Create Windows shortcuts (.lnk) with the catgirl icon for one-click console-free launch."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def create_windows_shortcut(
    lnk_path: Path,
    target_exe: Path,
    arguments: str,
    working_dir: Path,
    icon_path: Path,
    description: str = "猫猫桌宠 · Windows AI 桌面伙伴",
) -> None:
    """Create a .lnk shortcut via Windows Script Host (no external Python packages needed)."""
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut({_ps_quote(str(lnk_path))}); "
        f"$sc.TargetPath = {_ps_quote(str(target_exe))}; "
        f"$sc.Arguments = {_ps_quote(arguments)}; "
        f"$sc.WorkingDirectory = {_ps_quote(str(working_dir))}; "
        f"$sc.IconLocation = {_ps_quote(str(icon_path) + ',0')}; "
        f"$sc.Description = {_ps_quote(description)}; "
        "$sc.Save()"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or "PowerShell shortcut creation failed").strip())


def get_desktop_dir() -> Path:
    """Resolve the real Windows Desktop folder (handles redirected OneDrive desktops)."""
    res = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "[Environment]::GetFolderPath('Desktop')",
        ],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    desktop = (res.stdout or "").strip()
    if desktop:
        return Path(desktop)
    return Path.home() / "Desktop"


def create_pet_shortcuts(
    project_root: Path | None = None,
    *,
    desktop: bool = True,
    project_dir: bool = True,
) -> list[Path]:
    """Generate icon-bearing shortcuts pointing to .venv\\Scripts\\pythonw.exe main.py."""
    root = Path(project_root or PROJECT_ROOT).resolve()
    pythonw = root / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.exists():
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.exists():
            pythonw = Path(sys.executable)
    main_py = root / "main.py"
    icon_path = root / "assets" / "app_icon.ico"
    if not icon_path.exists():
        icon_path = root / "assets" / "tray_icon.png"

    created: list[Path] = []
    targets: list[Path] = []
    if project_dir:
        targets.append(root / "猫猫桌宠.lnk")
    if desktop:
        targets.append(get_desktop_dir() / "猫猫桌宠.lnk")

    for lnk in targets:
        create_windows_shortcut(
            lnk_path=lnk,
            target_exe=pythonw,
            arguments=f'"{main_py}"',
            working_dir=root,
            icon_path=icon_path,
        )
        created.append(lnk)
    return created


def main() -> int:
    parser = argparse.ArgumentParser(description="Create Windows shortcuts with catgirl icon.")
    parser.add_argument("--no-desktop", action="store_true", help="Only create shortcut in project folder.")
    parser.add_argument("--desktop-only", action="store_true", help="Only create shortcut on Desktop.")
    args = parser.parse_args()

    paths = create_pet_shortcuts(
        desktop=not args.no_desktop,
        project_dir=not args.desktop_only,
    )
    for p in paths:
        print(f"[ok] 已创建快捷方式：{p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
