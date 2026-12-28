"""Exercise archive replacement in a disposable home, never the user's installation."""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from launch import launch
from smoke import fixture


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_payload(folder):
    assert {p.name: digest(p) for p in folder.iterdir()} == {
        p.name: digest(p) for p in Path("build/app").iterdir()
    }, "installed application differs from the tested build"


def windows_launch(folder, root, env, previous):
    seen = root / "seen"
    seen.unlink(missing_ok=True)
    (root / "sitecustomize.py").write_text(
        'import os, sys\nwith open(os.environ["SMOKE_TRACE"], "a") as stream:\n'
        '    print(" ".join(sys.argv[1:]), file=stream)\n', encoding="utf-8")
    env.update(PATH=str(Path(sys.executable).parent), SMOKE_TRACE=str(seen), PYTHONPATH=str(root))
    proc = subprocess.Popen([folder / "Lite Loop.exe", "--user-data-dir=" + str(root / "profile")],
                            env=env, cwd=root)
    try:
        expected = "status --json" if previous else "desktop observe --schema desktop.v1 --json"
        for _ in range(200):
            if seen.exists() and expected in seen.read_text().splitlines():
                break
            if proc.poll() is not None:
                raise RuntimeError(f"Installed EXE exited early: {proc.returncode}")
            time.sleep(0.1)
        else:
            raise RuntimeError("Packaged EXE did not request " + expected)
        time.sleep(1)
        assert proc.poll() is None
        print("Windows packaged process requested", expected)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def check(root, previous, windows):
    env = fixture(root)
    cli = Path(sys.executable).parent / ("loop.exe" if os.name == "nt" else "loop")
    prefs = root / "loop-home/preferences.yaml"
    prefs.write_text("review_limit: 2\n", encoding="utf-8")
    protected = [cli, prefs, Path(env["LOOP_CONFIG"]), Path(env["LOOP_STORE"])]
    before = [digest(p) for p in protected]
    archive = "Lite-Loop-x64.exe" if windows else "Lite-Loop-arm64.zip"
    candidate = Path("build", archive).resolve()
    stages = [("candidate", candidate)]
    if previous:
        assert digest(candidate) != digest(previous), "expected a distinct previous build"
        stages = [("install", previous), ("upgrade", candidate), ("rollback", previous)]
    folder = root / ("Programs/Lite Loop" if windows else "Lite Loop.app")
    for step, package in stages:
        if folder.exists():
            shutil.rmtree(folder)
        print(step, package.name, digest(package), flush=True)
        if windows:
            subprocess.run(["7z", "x", "-y", "-bso0", "-o" + str(folder), package], check=True)
            assert (folder / "Lite Loop.exe").is_file()
            resources = folder / "resources"
        else:
            subprocess.run(["ditto", "-xk", package, root], check=True)
            subprocess.run(["codesign", "--verify", "--deep", "--strict", folder], check=True)
            resources = folder / "Contents/Resources"
        assert not (resources / "default_app.asar").exists()
        if package == candidate:
            verify_payload(resources / "app")
        if not windows:
            launch(root, env, previous=package != candidate)
        elif os.name == "nt":
            windows_launch(folder, root, env, package != candidate)
        else:
            print("Windows extraction only. EXE startup untested on this platform.")
        assert [digest(p) for p in protected] == before
    shutil.rmtree(folder)
    assert not folder.exists() and [digest(p) for p in protected] == before
    print("Isolated removal OK, CLI, preferences, registry and ledger unchanged")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, help="Trusted 3.2 trial ZIP or NSIS installer")
    parser.add_argument("--windows", action="store_true", default=sys.platform == "win32")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="工作台 升级 ") as tmp:
        check(Path(tmp).resolve(), args.previous, args.windows)
