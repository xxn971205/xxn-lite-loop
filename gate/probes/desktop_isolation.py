"""Build both Python distributions and exercise each installation without Node."""

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

from gate.cli_worker import scrub_hermetic_env
from gate.tests.test_status_json import assert_valid_status_v1


def check_members(names: list[str]) -> None:
    leaked = [
        n for n in names
        if n.startswith("desktop/") or n.partition("/")[2].startswith("desktop/")
        or n.endswith((".css", ".jsx", ".mjs", ".js", ".tsx"))
    ]
    if leaked:
        raise ValueError(f"Desktop files in Python package: {leaked}")


def check_install(archive: Path, uv: str) -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        bin_dir = root / "clean" / ("Scripts" if os.name == "nt" else "bin")
        python = bin_dir / ("python.exe" if os.name == "nt" else "python")
        cli = bin_dir / ("loop.exe" if os.name == "nt" else "loop")
        env = scrub_hermetic_env(os.environ)
        env.update(PATH=str(bin_dir), XXN_LOOP_HOME=str(root / "home"), PYTHONUTF8="1")
        env.pop("PYTHONPATH", None)
        env.pop("VIRTUAL_ENV", None)

        def run(*args: str | Path) -> str:
            return subprocess.check_output(args, cwd=root, env=env, text=True, encoding="utf-8")

        run(uv, "venv", "--offline", "--python", sys.executable, "clean")
        run(uv, "pip", "install", "--offline", "--no-deps", "--python", python, archive)
        requirements = run(
            python, "-I", "-c", "from importlib.metadata import requires; print(requires('xxn-lite-loop') or [])"
        )
        if requirements.strip() != "[]":
            raise ValueError(f"Unexpected Python dependencies: {requirements}")
        run(cli, "--help")
        (root / "config.json").write_text('{"owner":"alice","repos":["team/api"]}', encoding="utf-8")
        payload = json.loads(run(cli, "--config", "config.json", "--store", "store.json", "status", "--json"))
        assert_valid_status_v1(payload)
        print(f"{archive.name}: no desktop files or runtime dependencies, help and status.v1 OK")


def main() -> None:
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv required")
    with tempfile.TemporaryDirectory() as dist:
        subprocess.run([uv, "build", "--offline", "--wheel", "--sdist", "--out-dir", dist], check=True)
        wheel, = Path(dist).glob("*.whl")
        source, = Path(dist).glob("*.tar.gz")
        with zipfile.ZipFile(wheel) as zf:
            check_members(zf.namelist())
        with tarfile.open(source) as tf:
            check_members(tf.getnames())
        for archive in (wheel, source):
            check_install(archive, uv)


if __name__ == "__main__":
    main()
