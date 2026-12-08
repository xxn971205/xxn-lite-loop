"""CLI entrypoint for local end-to-end drill sandboxes (full_5_12, gitlab_diff_pack, both)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from drill.sandbox_full import run_full_sandbox  # noqa: E402
from drill.sandbox_gitlab import run_gitlab_sandbox  # noqa: E402


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run pure-local xxn-lite-loop drill sandboxes")
    parser.add_argument(
        "--profile",
        required=True,
        choices=["full_5_12", "gitlab_diff_pack", "both"],
        help="Evidence pack profile to execute",
    )
    parser.add_argument("--out", required=True, type=Path, help="Output directory for evidence-pack.v1")
    parser.add_argument(
        "--visibility",
        default="private",
        choices=["private", "public"],
        help="Repository visibility mode for full_5_12 (default: private, G1)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    args = build_parser().parse_args(argv)
    out_dir = args.out.resolve()

    if args.profile == "full_5_12":
        manifest = run_full_sandbox(out_dir, visibility=args.visibility)
        summary = {"profile": "full_5_12", "out": str(out_dir), "issues": manifest["issues"]}
    elif args.profile == "gitlab_diff_pack":
        manifest = run_gitlab_sandbox(out_dir)
        summary = {"profile": "gitlab_diff_pack", "out": str(out_dir), "issues": manifest["issues"]}
    else:
        full_out = out_dir / "full_5_12"
        gl_out = out_dir / "gitlab_diff_pack"
        m_full = run_full_sandbox(full_out, visibility=args.visibility)
        m_gl = run_gitlab_sandbox(gl_out)
        summary = {
            "profile": "both",
            "full_5_12": {"out": str(full_out), "issues": m_full["issues"]},
            "gitlab_diff_pack": {"out": str(gl_out), "issues": m_gl["issues"]},
        }

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
