"""Builds dist/flow-ctx.exe and dist/flow-ctx-<version>-<platform>.zip (the asset rokit installs)."""
import platform
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).parent
SRC = ROOT / "src"
version = re.search(r'^VERSION = "([^"]+)"', (SRC / "flow_ctx.py").read_text(encoding="utf-8"), re.M).group(1)

# tasks imports its plugin modules inside main(), so name them for PyInstaller's analysis
hidden = [x for m in ("tasks", "dfiles", "feed", "reviews", "intake", "hours") for x in ("--hidden-import", m)]
subprocess.run([sys.executable, "-m", "PyInstaller", "--onefile", "--noconfirm", "--clean", "--name", "flow-ctx",
                "--paths", str(SRC), *hidden, str(SRC / "flow_ctx.py")], cwd=ROOT, check=True)

exe = ROOT / "dist" / ("flow-ctx.exe" if sys.platform == "win32" else "flow-ctx")
osname = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
arch = "aarch64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
out = ROOT / "dist" / f"flow-ctx-{version}-{osname}-{arch}.zip"
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    z.write(exe, exe.name)
print(out)
