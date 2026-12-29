"""Check imports and method budgets on a local Git merge without checking it out."""

import argparse
import importlib
import pkgutil
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

PACKAGE = Path("src/xxn_lite_loop")
TOTAL_LIMIT = 24_000


def check_imports():
    sys.path.insert(0, str(PACKAGE.parent.resolve()))
    try:
        package = importlib.import_module(PACKAGE.name)
        count = 1
        for module in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
            importlib.import_module(module.name)
            count += 1
    except SystemExit as exc:
        raise ImportError("module exited during import") from exc
    print(f"modules={count}")


def check_methods():
    # Use the checkout's limits even if the candidate changes its own checker.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from xxn_lite_loop.skills_catalog import _check_method_size

    sizes = {}
    errors = []
    for path in sorted((PACKAGE / "methods").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        sizes[f"methods/{path.name}"] = len(text)
        _check_method_size(path.name, text, errors)
    if not sizes:
        raise SystemExit("missing methods/*.md")
    for error in errors:
        match = re.search(r"(\d+) > (\d+)", error)
        if match:
            unit = "行" if "行数" in error else "字符"
            error += f" 超出 {int(match[1]) - int(match[2])} {unit}"
        print(error, file=sys.stderr)
    total = sum(sizes.values())
    if total > TOTAL_LIMIT:
        print(f"methods/ {total} > {TOTAL_LIMIT} 超出 {total - TOTAL_LIMIT} 字符", file=sys.stderr)
        for name, size in sizes.items():
            print(f"{name} {size}", file=sys.stderr)
    if errors or total > TOTAL_LIMIT:
        raise SystemExit(1)
    print(f"methods={total}/{TOTAL_LIMIT} remaining={TOTAL_LIMIT - total}")


def probe(target, candidate):
    version = subprocess.check_output(["git", "--version"], text=True)
    match = re.search(r"(\d+)\.(\d+)", version)
    if not match or (int(match[1]), int(match[2])) < (2, 38):
        raise SystemExit(f"Git >= 2.38 required, got {version.strip()}")
    merge = subprocess.run(
        ["git", "-c", "core.quotePath=false", "merge-tree", "--write-tree", "--name-only", "--", target, candidate],
        stdout=subprocess.PIPE, encoding="utf-8",
    )
    if merge.returncode:
        reason = "merge conflict" if merge.returncode == 1 else f"git merge-tree failed ({merge.returncode})"
        raise SystemExit(f"{reason}\n{merge.stdout.strip()}")
    tree = merge.stdout.splitlines()[0]
    print(f"tree={tree}", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "merge.tar"
        subprocess.run(["git", "archive", "--format=tar", f"--output={archive}", tree, "src"], check=True)
        with tarfile.open(archive) as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(tmp, filter="data")
            else:  # Python 3.11.0–3.11.3
                root = Path(tmp).resolve()
                for entry in tar:
                    if not (entry.isfile() or entry.isdir()) or not (root / entry.name).resolve().is_relative_to(root):
                        raise ValueError(f"unexpected archive member: {entry.name}")
                    tar.extract(entry, root)
        for check in ("check_imports", "check_methods"):
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c",
                 "import runpy, sys; runpy.run_path(sys.argv[1])[sys.argv[2]]()",
                 Path(__file__).resolve(), check],
                cwd=tmp,
            )
            if result.returncode:
                return result.returncode
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()
    raise SystemExit(probe(args.target, args.candidate))
