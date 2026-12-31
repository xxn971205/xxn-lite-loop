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
    registry = home / ".loop-config.json"
    Path(env["LOOP_CONFIG"]).rename(registry)
    env["LOOP_CONFIG"] = str(registry)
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
    settings["repos_config"]["sample/project-1"].update(
        tracks={"daily": {"base": "main"}, "stable": {"base": "release"}}, default_track="daily")
    registry.write_text(json.dumps(settings), encoding="utf-8")
    before = {p: p.read_bytes() for p in [registry, personal, *root.glob("*/.xxn-loop/*")]}
    subprocess.run([electron, "test/config.cjs", root, "follow"], env=env, check=True, timeout=60)
    if "--follow-only" in sys.argv:
        return
    if "--save-only" not in sys.argv:
        subprocess.run([electron, "test/config.cjs", root], env=env, check=True, timeout=100)
    assert not (root / "3/.xxn-loop/preferences.yaml").exists()
    assert all(p.read_bytes() == raw for p, raw in before.items())
    (root / "sitecustomize.py").write_text("""
import os
if os.environ.get("FIXTURE_PARTIAL"):
    from xxn_lite_loop import desktop_apply
    write = desktop_apply.atomic_write_text
    def fail_project(path, *args, **kwargs):
        if path.parent.name == ".xxn-loop":
            raise OSError("fixture")
        return write(path, *args, **kwargs)
    desktop_apply.atomic_write_text = fail_project
    desktop_apply.write_order = lambda drafts: [None, "sample/project-1"]
""", encoding="utf-8")
    env["PYTHONPATH"] = str(root)
    subprocess.run([electron, "test/config.cjs", root, "save"], env=env, check=True, timeout=100)
    env.pop("PYTHONPATH")
    subprocess.run([electron, "test/config.cjs", root, "reopen"], env=env, check=True, timeout=45)
    assert registry.read_bytes() == before[registry]
    subprocess.run([electron, "test/config.cjs", root, "registration"], env=env, check=True, timeout=60)
    entry = settings["repos_config"]["sample/project-1"]
    entry["allow_mainline_merge"] = True
    del entry["default_track"]
    assert json.loads(registry.read_bytes()) == settings
    assert "review_limit: 4" in personal.read_text(encoding="utf-8")
    assert "review_limit: 2" in (root / "1/.xxn-loop/preferences.yaml").read_text(encoding="utf-8")
    assert all(b"personal-marker" not in p.read_bytes() for p in home.glob(".desktop-*"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="配置与原文 ") as tmp:
        run(Path(tmp), Path(sys.argv[1]).resolve())
