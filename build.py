"""Builds dist/flow-ctx.exe (the `ctx` command; rokit names it by the alias) and dist/flow-ctx-<version>-<platform>.zip."""
import platform
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).parent
SRC = ROOT / "src"
version = re.search(r'^VERSION = "([^"]+)"', (SRC / "ctx.py").read_text(encoding="utf-8"), re.M).group(1)

# commands import their modules when run, so name them for PyInstaller's analysis
MODULES = ("discord_sync", "trello_sync", "setup_check", "project", "secret", "store", "net", "index", "live", "reading", "view",
           "timeparse", "files", "agents", "prompt", "post")
hidden = [x for m in MODULES for x in ("--hidden-import", m)]
# yt-dlp is bundled for video links; it loads its extractors by name
hidden += ["--collect-submodules", "yt_dlp"]
subprocess.run([sys.executable, "-m", "PyInstaller", "--onefile", "--noconfirm", "--clean", "--name", "flow-ctx",
                "--paths", str(SRC), *hidden, str(SRC / "ctx.py")], cwd=ROOT, check=True)

exe = ROOT / "dist" / ("flow-ctx.exe" if sys.platform == "win32" else "flow-ctx")
osname = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
arch = "aarch64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
out = ROOT / "dist" / f"flow-ctx-{version}-{osname}-{arch}.zip"
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    z.write(exe, exe.name)
print(out)
