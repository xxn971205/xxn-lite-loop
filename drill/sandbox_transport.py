"""Offline controlled follow-send transport invoked via XXN_LOOP_FOLLOW_TRANSPORT_CMD."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


def _now_utc_iso() -> str:
    env_now = (os.environ.get("XXN_DRILL_NOW_ISO") or "").strip()
    if env_now:
        return env_now
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def main() -> int:
    raw = sys.stdin.buffer.read().decode("utf-8")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        print("transport payload must be a JSON object", file=sys.stderr)
        return 1

    groups_dir_raw = (os.environ.get("XXN_DRILL_GROUPS_DIR") or "").strip()
    if not groups_dir_raw:
        print("missing XXN_DRILL_GROUPS_DIR", file=sys.stderr)
        return 1
    groups_dir = Path(groups_dir_raw)
    groups_dir.mkdir(parents=True, exist_ok=True)

    chat_id = str(payload.get("resolved_chat_id") or "").strip()
    text = str(payload.get("text") or "")
    if not chat_id or not text:
        print("missing resolved_chat_id or text in payload", file=sys.stderr)
        return 1

    reply_to = (os.environ.get("XXN_DRILL_REPLY_TO") or "").strip() or None
    explicit_msg_id = (os.environ.get("XXN_DRILL_BOT_MSG_ID") or "").strip()
    if explicit_msg_id:
        msg_id = explicit_msg_id
    elif reply_to and reply_to.startswith("om_in"):
        msg_id = "om_bot" + reply_to[len("om_in") :]
    else:
        sig = hashlib.sha256(f"{chat_id}|{text}".encode("utf-8")).hexdigest()[:8]
        msg_id = f"om_bot_{sig}"

    group_file = groups_dir / f"{chat_id}.jsonl"
    row = {
        "msg_id": msg_id,
        "sender_role": "bot",
        "text": text,
        "reply_to": reply_to,
        "at": _now_utc_iso(),
    }
    line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
    with group_file.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)

    sys.stdout.write(json.dumps({"msg_id": msg_id}, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
