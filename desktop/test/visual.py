"""Replay the verified offline prototype and candidate with the same renderer."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compare(runner, pack):
    prototype = pack / "Lite-Loop"
    manifest = pack / "校验/原型清单.json"
    if digest(manifest) != json.loads(Path("prototype/sources.json").read_text())["manifestSha256"]:
        raise ValueError("Unexpected prototype manifest")
    subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", pack / "核验.py"], check=True)
    env = os.environ.copy()
    env.pop("ELECTRON_RUN_AS_NODE", None)
    command = [runner, Path("test/replay.cjs").resolve(), pack]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for entry, page in [("replay", "工作台"), ("spec", "设计规范")]:
            folder = root / "build" / entry
            folder.mkdir(parents=True)
            shutil.copyfile(prototype / (page + ".html"), folder / "index.html")
        subprocess.run(command, env=env, cwd=root, check=True)
        subprocess.run(command, env=env, check=True)
        rows = ["id,original_sha256,candidate_sha256"]
        different = []
        for number in range(1, 49):
            path = Path(f"build/screens/{number:02}.png")
            expected, actual = digest(root / path), digest(path)
            rows.append(f"{number:02},{expected},{actual}")
            if expected != actual:
                different.append(number)
        Path("build/screens/parity.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        if different:
            raise ValueError(f"Same-renderer visual differences: {different}")
        print("45 workbench and 3 spec screens match the original HTML byte for byte")


if __name__ == "__main__":
    compare(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
