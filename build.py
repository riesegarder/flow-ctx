"""Builds dist/flow-ctx.exe (the `ctx` command; rokit names it by the alias) and dist/flow-ctx-<version>-<platform>.zip.

Nuitka onefile, unpacked once per version into the user cache (%LOCALAPPDATA%\\flow-ctx\\<version> on Windows) and run
from there after. PyInstaller's onefile unpacked ~20 MB to a fresh temp folder on every run: 3-5 s per command, paid by
every Claude Code hook. yt-dlp isn't bundled (it was most of the size). Nuitka checks the cached files' sizes and checksums on each start and unpacks again if they differ.
"""
import platform
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).parent
SRC = ROOT / "src"
DIST = ROOT / "dist"
version = re.search(r'^VERSION = "([^"]+)"', (SRC / "ctx.py").read_text(encoding="utf-8"), re.M).group(1)
numeric = ".".join((re.findall(r"\d+", version) + ["0"] * 4)[:4])  # Windows file versions are four numbers

# commands import their modules when run, so name them for Nuitka
MODULES = ("discord_sync", "trello_sync", "setup_check", "project", "secret", "store", "net", "index", "live", "reading", "view",
           "timeparse", "files", "agents", "prompt", "post", "gateway")
exe = DIST / ("flow-ctx.exe" if sys.platform == "win32" else "flow-ctx")
subprocess.run([sys.executable, "-m", "nuitka", "--onefile", "--assume-yes-for-downloads", "--remove-output",
                f"--output-dir={DIST}", f"--output-filename={exe.name}",
                f"--onefile-tempdir-spec={{CACHE_DIR}}/flow-ctx/{version}",
                f"--include-module={','.join(MODULES)}",
                "--nofollow-import-to=yt_dlp",  # not bundled: video links use the yt-dlp on PATH
                f"--file-version={numeric}", f"--product-version={numeric}", "--product-name=flow-ctx", "--file-description=ctx: local copy of a Discord server and Trello board",
                "--company-name=riesegarder", "--copyright=Copyright (c) 2026 riesegarder",
                "--windows-console-mode=force", str(SRC / "ctx.py")], cwd=ROOT, check=True)
shutil.rmtree(DIST / "ctx.build", ignore_errors=True)

osname = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
arch = "aarch64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
out = DIST / f"flow-ctx-{version}-{osname}-{arch}.zip"
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    z.write(exe, exe.name)
print(out)
