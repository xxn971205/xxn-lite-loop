"""Console entrypoint for xxn-lite-loop with UTF-8 stdio adaptation."""

from __future__ import annotations

import sys

from .loop import main as loop_main


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    return loop_main(argv)
