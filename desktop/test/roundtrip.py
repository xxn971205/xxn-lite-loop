"""Exercise each legal field and layer separately through the installed CLI."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from smoke import fixture


def run(root):
    env = fixture(root)
    repo = "sample/project-0"
    registry = Path(env["LOOP_CONFIG"])
    registry.write_text(json.dumps(dict(owner="tester", forge="github", repos=[repo],
                                       repos_config={repo: {"local_path": str(root)}})), encoding="utf-8")
    subprocess.run(["git", "init", "-q", root], check=True)
    subprocess.run(["git", "-C", root, "remote", "add", "origin", f"https://github.com/{repo}.git"], check=True)
    cli = Path(sys.executable).parent / ("loop.exe" if os.name == "nt" else "loop")

    def call(verb, request=None):
        return json.loads(subprocess.check_output(
            [cli, "desktop", verb, "--schema", "desktop.v1", "--json"], env=env, cwd=root.parent,
            input=json.dumps(request).encode() if request else None))

    def layer(data, scope):
        return data["personal"] if scope == "personal" else data["repos"][0]["config"]

    keys, count = set(), 0
    for field in call("capabilities")["fields"]:
        if field["lock"] or "personal" not in field["layers"]:
            continue
        key = field["key"]
        keys.add(key)
        for scope in field["layers"]:
            op = dict(layer=scope, key=key)
            if scope == "repo":
                op["repo"] = repo
            value = field["default"] if field["type"] != "model" else ["oak", "elm"]
            if key == "follow.mode":
                value = "external"
            for change in [dict(op, op="set", value=value), dict(op, op="remove")]:
                plan = call("config-preview", dict(edits=[change]))
                reply = call("config-apply", dict(edits=[change], preview_id=plan["preview_id"]))
                assert reply["targets"][0]["state"] == "verified", change
                actual = layer(call("config-read"), scope)
                expected = layer(plan, scope)
                assert actual["declarations"] == expected["declarations"], change
                assert actual["effective"] == expected["effective"], change
                assert actual["sources"] == expected["sources"], change
                assert (key in actual["declarations"]) == (change["op"] == "set"), change
            count += 1
    assert (len(keys), count) == (41, 65)
    print("TE-23: 41 fields, 65 layer round trips, independent CLI preview/apply/read OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="偏好逐项 ") as tmp:
        run(Path(tmp))
