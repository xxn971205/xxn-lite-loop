import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from smoke import fixture


def app_pids(bundle):
    binary = str(bundle / "Contents/MacOS/Electron")
    rows = subprocess.check_output(["ps", "-axo", "pid,command"], text=True).splitlines()
    return [int(pid) for pid, command in (row.strip().split(maxsplit=1) for row in rows)
            if command.startswith(binary + " ")]


def launch(root):
    env = fixture(root)
    bundle = root / "Lite Loop.app"
    subprocess.run(["ditto", "-xk", "build/Lite-Loop-arm64.zip", root], check=True)
    shim = root / ".local/bin/loop"
    shim.parent.mkdir(parents=True)
    shim.write_text("""#!/bin/sh
[ -z "$ELECTRON_RUN_AS_NODE" ] || exit 6
printf '%s\\n' "$*" >> "$HOME/seen"
if [ "$2" = observe ]; then
  "$CLI" "$@" > "$HOME/result" || exit 7
  /bin/cat "$HOME/result"
else
  exec "$CLI" "$@"
fi
""", encoding="utf-8")
    shim.chmod(0o755)
    env.update(PATH="/usr/bin:/bin", CLI=str(Path(sys.executable).parent / "loop"), ELECTRON_RUN_AS_NODE="1")
    args = ["open", "-n", "-g"]
    for key in ["LOOP_CONFIG", "LOOP_STORE", "XXN_LOOP_HOME", "HOME", "PATH", "ELECTRON_RUN_AS_NODE", "CLI"]:
        args.extend(["--env", key + "=" + env[key]])
    args.extend([str(bundle), "--args", "--user-data-dir=" + str(root / "profile")])
    try:
        start = time.monotonic()
        subprocess.run(args, check=True)
        result = root / "result"
        while time.monotonic() - start < 15 and not (result.exists() and result.stat().st_size):
            time.sleep(0.025)
        time.sleep(0.5)
        assert (root / "seen").read_text().splitlines() == [
            "--version", "desktop capabilities --schema desktop.v1 --json", "desktop observe --schema desktop.v1 --json",
        ]
        assert len(json.loads(result.read_text(encoding="utf-8"))["status"]["issues"]) == 16
        assert app_pids(bundle)
        print("LaunchServices, non-PATH discovery, RunAsNode disabled, 16 live issues OK")
    finally:
        for pid in app_pids(bundle):
            os.kill(pid, signal.SIGTERM)
        time.sleep(0.5)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="工作台 启动 ") as directory:
        launch(Path(directory).resolve())
