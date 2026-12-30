"""Build the macOS arm64 login sidecar (PyInstaller) and place it for Tauri.

The sidecar serves the web workspace and the phone-login API on loopback so the
packaged app can run phone login without a separately started `tgconvertor web`.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

TARGET = "aarch64-apple-darwin"
NAME = "tgconvertor-login-server"
ROOT = Path(__file__).resolve().parent.parent


def build(target: str = TARGET, dist: Path | None = None, work: Path | None = None) -> Path:
    dist = (dist or ROOT / "src-tauri" / "desktop-build").resolve()
    work = (work or ROOT / "src-tauri" / "desktop-build" / "work").resolve()
    spec = ROOT / "src-tauri" / "desktop-build"
    dist.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--console",
        "--name",
        NAME,
        "--target-architecture",
        "arm64" if target == TARGET else "x86_64",
        "--distpath",
        str(dist),
        "--workpath",
        str(work),
        "--specpath",
        str(spec),
        "--paths",
        str(ROOT),
        "--collect-submodules",
        "telethon",
        "--hidden-import",
        "TGConvertor.desktop_server",
        "--hidden-import",
        "TGConvertor.web_server",
        "--hidden-import",
        "TGConvertor.login",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "pytest",
        str(ROOT / "scripts" / "desktop_server_main.py"),
    ]
    subprocess.run(command, check=True, cwd=ROOT)
    built = dist / NAME
    if not built.is_file():
        raise SystemExit(f"PyInstaller did not produce {built}")
    binaries = ROOT / "src-tauri" / "binaries"
    binaries.mkdir(parents=True, exist_ok=True)
    destination = binaries / f"{NAME}-{target}"
    if destination.exists():
        destination.unlink()
    shutil.copy2(built, destination)
    print(f"Sidecar built: {destination}")
    return built


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", default=TARGET, choices=[TARGET, "x86_64-apple-darwin"])
    parser.add_argument("--dist", type=Path, default=None)
    parser.add_argument("--work", type=Path, default=None)
    args = parser.parse_args()
    build(target=args.target, dist=args.dist, work=args.work)


if __name__ == "__main__":
    main()
