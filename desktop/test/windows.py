"""Run from desktop/ on Windows x64 with the repository Python environment."""
import os
import shutil
import subprocess
import sys
from pathlib import Path


def run(*args):
    subprocess.run(args, check=True, timeout=600)


if __name__ == "__main__":
    python = sys.executable
    if sys.platform != "win32":
        sys.exit("Windows required")
    os.environ.pop("ELECTRON_RUN_AS_NODE", None)
    if not os.environ.get("MAKENSIS") and not shutil.which("makensis"):
        compiler = Path(os.environ["ProgramFiles(x86)"]) / "NSIS/makensis.exe"
        if not compiler.is_file():
            run("choco", "install", "nsis", "-y", "--no-progress")
        os.environ["MAKENSIS"] = str(compiler)
    run(python, "package.py", "win")
    run(python, "test/upgrade.py")
    run(python, "package.py", "runner")
    runner = Path("build/runner/electron.exe").resolve()
    for name in ("walks", "navigation", "interaction", "workspace"):
        run(runner, f"test/{name}.cjs")
    run(python, "test/smoke.py", runner)
    run(python, "test/smoke.py", runner, "--sample")
