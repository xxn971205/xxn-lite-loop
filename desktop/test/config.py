import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from smoke import fixture


def run(root, electron):
    env = fixture(root)
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), str(Path(shutil.which("git")).parent)])
    home = Path(env["XXN_LOOP_HOME"])
    registry = Path(env["LOOP_CONFIG"])
    settings = json.loads(registry.read_text())
    settings["repos_config"] = {}
    personal = home / "preferences.yaml"
    personal.write_text("""review_limit: 2
retro: true
follow:
  readonly_probe_hints: [first, second]
confirm:
  确认开工: 开
gates:
  进入环境验证: 停
models:
  stage:
    - model: oak@high
      use: 分析
    - model: elm
""", encoding="utf-8")
    (home / "hints.md").write_text("personal-marker", encoding="utf-8")
    for n, repo in enumerate(settings["repos"]):
        path = root / str(n)
        subprocess.run(["git", "init", "--quiet", path], check=True)
        subprocess.run(["git", "-C", path, "remote", "add", "origin", f"https://github.com/{repo}.git"], check=True)
        settings["repos_config"][repo] = {"local_path": str(path), "allow_no_ci": n == 0}
        folder = path / ".xxn-loop"
        folder.mkdir()
        if n < 3:
            text = ["review_limit: 3\n", "gates:\n  进入环境验证: 自动\nretro: false\n", "confirm:\n  确认开工: 开\n"][n]
            (folder / "preferences.yaml").write_text(text, encoding="utf-8")
        (folder / "hints.md").write_text(f"team-marker-{n}", encoding="utf-8")
        if n == 0:
            (folder / "hints.local.md").write_text("local-marker", encoding="utf-8")
    registry.write_text(json.dumps(settings), encoding="utf-8")
    before = {p: p.read_bytes() for p in [registry, personal, *root.glob("*/.xxn-loop/*")]}
    subprocess.run([electron, "test/config.cjs", root], env=env, check=True, timeout=100)
    assert not (root / "3/.xxn-loop/preferences.yaml").exists()
    assert all(p.read_bytes() == raw for p, raw in before.items())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="配置与原文 ") as tmp:
        run(Path(tmp), Path(sys.argv[1]).resolve())
