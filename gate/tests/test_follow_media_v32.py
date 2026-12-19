"""Unit & security contract tests for Follow PR-2 (Issue #97 Phase 2):
- Controlled read-only image fetch (`loop follow fetch-media`)
- 5 bitmap magic whitelist (PNG/JPEG/GIF/WebP/BMP) vs SVG/HTML/PDF/script/forged-ext/empty/oversized rejection
- Zero `--output`/`--out` CLI option & strict identifier/bounds validation
- Symlink / Windows reparse point / hard-link / staging path-escape rejection with zero residue
- Bound-chat & message body `file_key` ownership verification (`image`, `post`, `merge_forward`)
- I5 role/issue/stopped/closed/active-follow boundaries
- Idempotent cache hit (0 download calls), FakeForge vs real `lark-cli` isolation, `rc=3` network/timeout cleanup
- Zero Git comments & zero write-log writes
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from xxn_lite_loop import follow as follow_mod  # noqa: E402
from xxn_lite_loop import follow_media, loop as loop_mod  # noqa: E402
from xxn_lite_loop.action_recheck import fold_issue_for_command  # noqa: E402
from xxn_lite_loop.design_validate import ValidationError  # noqa: E402
from xxn_lite_loop.forge import ForgeNetworkError  # noqa: E402
from xxn_lite_loop.schema import render_record_comment  # noqa: E402
from xxn_lite_loop.store import FakeForge  # noqa: E402
from xxn_lite_loop.write_log import JsonlWriteLogStore, file_lock  # noqa: E402

SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 16
SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
SAMPLE_GIF87 = b"GIF87a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
SAMPLE_GIF89 = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
SAMPLE_WEBP = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00" + b"\x00" * 12
SAMPLE_BMP = b"BM" + b"\x20\x00\x00\x00" + b"\x00" * 26


def _seed_follow_issue(
    root: Path,
    home: Path,
    *,
    repo: str = "o/r",
    group: str = "联调群",
    chat_id: str = "oc_tech_01",
    active_follow: bool = True,
    stopped_brief: bool = False,
    closed_issue: bool = False,
) -> tuple[FakeForge, Path, Path, str, Path, Path, JsonlWriteLogStore]:
    store_path = root / "forge.json"
    cfg_path = root / "cfg.json"
    cfg_path.write_text(json.dumps({"owner": "alice", "repos": [repo]}), encoding="utf-8")
    forge = FakeForge(store_path)
    issue_obj = forge.create_issue(
        repo=repo,
        title="联调图片排查",
        body="# 需求说明\n内容\n# 设计\n内容\n# 测试期望\n内容\n",
        assignee="alice",
        labels=["loop"],
    )
    issue_ref = issue_obj["ref"]
    partner_dir = home / "roles" / "搭档"
    partner_dir.mkdir(parents=True, exist_ok=True)
    follow_dir = home / "work" / f"{repo.replace('/', '+')}-1" / "跟进#1" / repo.replace("/", "+")
    follow_dir.mkdir(parents=True, exist_ok=True)
    (home / "group-aliases.yaml").write_text(f"aliases:\n  {group}: {chat_id}\n", encoding="utf-8")

    wl = JsonlWriteLogStore(home / "write-log.jsonl")
    records: list[dict[str, Any]] = [
        {
            "v": 1, "kind": "intake", "key": "intake", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-09T09:59:00Z", "owner": "alice", "source": "用户", "repos": [repo],
            "brought": {"需求说明": "内容", "设计": "内容", "测试期望": "内容", "阶段拆分": "无"},
        },
        {
            "v": 1, "kind": "plan", "key": "plan:v1", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-09T10:00:00Z", "version": 1,
            "stages": [{"id": "3.1", "name": "实现", "task": "编码", "done_when": ["通过"]}],
            "gates": {"进入阶段交付": "自动"}, "follow_group": group,
        },
        {
            "v": 1, "kind": "run", "key": "run:1", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-09T10:01:00Z", "state": "on",
        },
        {
            "v": 1, "kind": "follow", "key": "follow:开始:1", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-09T10:02:00Z", "action": "开始", "group": group,
        },
        {
            "v": 1, "kind": "brief", "key": "brief:跟进#1", "by": "调度", "stage": "跟进", "attempt": 1,
            "refs": [], "at": "2026-12-09T10:03:00Z", "title": "跟进", "session": "跟进",
            "done_when": ["持续跟进"], "workdir": str(follow_dir),
        },
    ]
    if stopped_brief:
        records.append({
            "v": 1, "kind": "stopped", "key": "stopped:brief:跟进#1", "by": "调度", "stage": "跟进",
            "attempt": 1, "refs": ["brief:跟进#1"], "at": "2026-12-09T10:04:00Z",
            "brief": "brief:跟进#1", "reason": "已停跟",
        })
    if not active_follow:
        records.append({
            "v": 1, "kind": "follow", "key": "follow:停:2", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-09T10:05:00Z", "action": "停", "group": group,
        })
    if closed_issue:
        records.append({
            "v": 1, "kind": "close", "key": "close", "by": "搭档", "stage": "", "refs": [],
            "at": "2026-12-09T10:06:00Z", "result": "完成", "reason": "已收尾",
        })

    for rec in records:
        c = forge.add_comment(issue_ref, render_record_comment("联调图片排查", rec, ""), author="alice")
        wl.append(issue_ref, c, rec)

    return forge, store_path, cfg_path, issue_ref, partner_dir, follow_dir, wl


def _make_fetch_args(
    issue_ref: str,
    *,
    message_id: str = "om_img_001",
    file_key: str = "img_v3_001",
    group: str | None = None,
    media_type: str = "image",
    max_bytes: int = 10_485_760,
    as_json: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        follow_action="fetch-media",
        issue=issue_ref,
        group=group,
        message_id=message_id,
        file_key=file_key,
        media_type=media_type,
        max_bytes=max_bytes,
        json=as_json,
    )


def _image_msg_resp(chat_id: str, message_id: str, file_key: str, *, deleted: bool = False) -> dict[str, Any]:
    return {
        "data": {
            "items": [
                {
                    "message_id": message_id,
                    "chat_id": chat_id,
                    "deleted": deleted,
                    "msg_type": "image",
                    "body": {"content": json.dumps({"image_key": file_key})},
                }
            ]
        }
    }


def _run_fetch_media_call(
    forge: FakeForge,
    issue_ref: str,
    *,
    cwd: Path,
    home: Path,
    args: SimpleNamespace,
    read_transport_fn: Any = None,
    write_log: Any = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str]:
    out_buf = io.StringIO()
    prev_cwd = os.getcwd()
    env = {"XXN_LOOP_HOME": str(home), **(extra_env or {})}
    try:
        os.chdir(cwd)
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("XXN_LOOP_SESSION_ROOT", None)
            with redirect_stdout(out_buf):
                rc = follow_mod.cmd_follow(
                    args,
                    forge,
                    {"owner": "alice", "repos": ["o/r"]},
                    file_lock_fn=file_lock,
                    write_log=write_log,
                    fold_issue_fn=fold_issue_for_command,
                    read_transport_fn=read_transport_fn,
                )
    finally:
        os.chdir(prev_cwd)
    return rc, out_buf.getvalue()


class TestFollowMediaValidationAndMagic(unittest.TestCase):
    def test_magic_detection_whitelist_vs_disallowed_formats(self) -> None:
        self.assertEqual(follow_media.detect_allowed_image_format(SAMPLE_PNG), ("png", "image/png"))
        self.assertEqual(follow_media.detect_allowed_image_format(SAMPLE_JPEG), ("jpg", "image/jpeg"))
        self.assertEqual(follow_media.detect_allowed_image_format(SAMPLE_GIF87), ("gif", "image/gif"))
        self.assertEqual(follow_media.detect_allowed_image_format(SAMPLE_GIF89), ("gif", "image/gif"))
        self.assertEqual(follow_media.detect_allowed_image_format(SAMPLE_WEBP), ("webp", "image/webp"))
        self.assertEqual(follow_media.detect_allowed_image_format(SAMPLE_BMP), ("bmp", "image/bmp"))

        for bad_payload in (
            b"",
            b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
            b"<?xml version='1.0'?><svg></svg>",
            b"<!DOCTYPE html><html><body>hi</body></html>",
            b"%PDF-1.7\n1 0 obj",
            b"#!/bin/sh\necho pwned\n",
            b"\x7fELF\x02\x01\x01\x00",
            b"BM" + b"\x00" * 10,  # truncated BMP < 26 bytes
            b"RIFF\x10\x00\x00\x00WAVEfmt ",  # RIFF WAV, not WEBP
            b"plain text pretending to be png",
        ):
            self.assertIsNone(follow_media.detect_allowed_image_format(bad_payload), f"Must reject {bad_payload[:24]!r}")

    def test_cli_parser_rejects_output_flags_and_non_image_type(self) -> None:
        parser = loop_mod.build_parser()
        for bad_argv in (
            ["follow", "fetch-media", "--issue", "o/r#1", "--message-id", "om_1", "--file-key", "img_1", "--output", "/tmp/a.png"],
            ["follow", "fetch-media", "--issue", "o/r#1", "--message-id", "om_1", "--file-key", "img_1", "--out", "/tmp/a.png"],
            ["follow", "fetch-media", "--issue", "o/r#1", "--message-id", "om_1", "--file-key", "img_1", "--type", "file"],
        ):
            with self.subTest(argv=bad_argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    parser.parse_args(bad_argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_identifier_and_max_bytes_validation(self) -> None:
        for bad_fk in ("file_123", "../img_1", "img_a/b", "img_a b", "", 123):
            with self.assertRaises(ValidationError):
                follow_media.validate_follow_file_key(bad_fk)
        for bad_mb in (0, -1, 20_971_521, True, False, "100"):
            with self.assertRaises(ValidationError):
                follow_media.validate_max_media_bytes(bad_mb)
        self.assertEqual(follow_media.validate_max_media_bytes(1), 1)
        self.assertEqual(follow_media.validate_max_media_bytes(20_971_520), 20_971_520)


class TestFollowMediaSecurityAndBehavior(unittest.TestCase):
    def test_all_five_bitmap_formats_cache_hit_and_zero_git_or_writelog_writes(self) -> None:
        cases = (
            ("png", "image/png", SAMPLE_PNG),
            ("jpg", "image/jpeg", SAMPLE_JPEG),
            ("gif", "image/gif", SAMPLE_GIF89),
            ("webp", "image/webp", SAMPLE_WEBP),
            ("bmp", "image/bmp", SAMPLE_BMP),
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            forge, _, _, issue_ref, _, follow_dir, wl = _seed_follow_issue(root, home)
            pre_comments = len(forge.get_issue(issue_ref)["comments"])
            pre_wl = (home / "write-log.jsonl").read_text(encoding="utf-8")

            for idx, (expected_ext, expected_mime, payload) in enumerate(cases, start=1):
                mid = f"om_bmp_{idx}"
                fkey = f"img_v3_bmp_{idx}"
                dl_calls: list[dict[str, Any]] = []

                def _transport(req: dict[str, Any], *, _p: bytes = payload, _m: str = mid, _f: str = fkey, _dl: list[dict[str, Any]] = dl_calls) -> dict[str, Any]:
                    if req["operation"] == "get_message":
                        return _image_msg_resp("oc_tech_01", _m, _f)
                    if req["operation"] == "download_resource":
                        _dl.append(req)
                        Path(req["output_path"]).write_bytes(_p)
                        return {"ok": True, "data": {"saved_path": req["output"]}}
                    raise AssertionError(f"unexpected op: {req}")

                rc1, out1 = _run_fetch_media_call(
                    forge, issue_ref, cwd=follow_dir, home=home,
                    args=_make_fetch_args(issue_ref, message_id=mid, file_key=fkey),
                    read_transport_fn=_transport, write_log=wl,
                )
                self.assertEqual(rc1, 0)
                data1 = json.loads(out1)
                self.assertTrue(data1["ok"])
                self.assertEqual(data1["ext"], expected_ext)
                self.assertEqual(data1["mime_type"], expected_mime)
                self.assertEqual(data1["size_bytes"], len(payload))
                self.assertEqual(data1["sha256"], hashlib.sha256(payload).hexdigest())
                self.assertFalse(data1["cached"])
                self.assertEqual(len(dl_calls), 1)

                cached_path = Path(data1["cache_path"])
                self.assertTrue(cached_path.is_file())
                self.assertEqual(cached_path.read_bytes(), payload)
                self.assertTrue(cached_path.resolve().is_relative_to((home / "cache" / "follow-media").resolve()))
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(os.lstat(cached_path).st_mode), 0o600)

                # Staging directory must be completely cleaned up
                staging_root = home / "cache" / "follow-media" / ".staging"
                self.assertEqual(list(staging_root.iterdir()) if staging_root.exists() else [], [])

                # Second call -> idempotent cache hit with ZERO download requests
                rc2, out2 = _run_fetch_media_call(
                    forge, issue_ref, cwd=follow_dir, home=home,
                    args=_make_fetch_args(issue_ref, message_id=mid, file_key=fkey),
                    read_transport_fn=_transport, write_log=wl,
                )
                self.assertEqual(rc2, 0)
                data2 = json.loads(out2)
                self.assertTrue(data2["cached"])
                self.assertEqual(data2["cache_path"], data1["cache_path"])
                self.assertEqual(data2["sha256"], data1["sha256"])
                self.assertEqual(len(dl_calls), 1, "Idempotent cache hit must not invoke download again")

                # Cache hit with smaller --max-bytes must reject Stage A
                with self.assertRaises(ValidationError):
                    _run_fetch_media_call(
                        forge, issue_ref, cwd=follow_dir, home=home,
                        args=_make_fetch_args(issue_ref, message_id=mid, file_key=fkey, max_bytes=max(1, len(payload) - 1)),
                        read_transport_fn=_transport, write_log=wl,
                    )

            self.assertEqual(len(forge.get_issue(issue_ref)["comments"]), pre_comments)
            self.assertEqual((home / "write-log.jsonl").read_text(encoding="utf-8"), pre_wl)

    def test_post_and_merge_forward_ownership_vs_cross_group_recalled_and_wrong_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            forge, _, _, issue_ref, _, follow_dir, wl = _seed_follow_issue(root, home)

            # 1) `post` embedded image succeeds
            post_body = {"zh_cn": {"title": "排查截图", "content": [[{"tag": "text", "text": "如图"}, {"tag": "img", "image_key": "img_post_1"}]]}}
            dl_count = {"n": 0}

            def _post_transport(req: dict[str, Any]) -> dict[str, Any]:
                if req["operation"] == "get_message":
                    return {"data": {"items": [{"message_id": "om_post_1", "chat_id": "oc_tech_01", "deleted": False, "msg_type": "post", "body": {"content": json.dumps(post_body)}}]}}
                dl_count["n"] += 1
                Path(req["output_path"]).write_bytes(SAMPLE_PNG)
                return {"ok": True}

            rc_p, out_p = _run_fetch_media_call(
                forge, issue_ref, cwd=follow_dir, home=home,
                args=_make_fetch_args(issue_ref, message_id="om_post_1", file_key="img_post_1"),
                read_transport_fn=_post_transport, write_log=wl,
            )
            self.assertEqual(rc_p, 0)
            self.assertEqual(json.loads(out_p)["ext"], "png")
            self.assertEqual(dl_count["n"], 1)

            # 2) `merge_forward` container with child image item succeeds
            def _fwd_transport(req: dict[str, Any]) -> dict[str, Any]:
                if req["operation"] == "get_message":
                    return {
                        "data": {
                            "items": [
                                {"message_id": "om_fwd_1", "chat_id": "oc_tech_01", "deleted": False, "msg_type": "merge_forward", "body": {"content": "Merged and Forwarded Message"}},
                                {"message_id": "om_child_1", "upper_message_id": "om_fwd_1", "deleted": False, "msg_type": "image", "body": {"content": json.dumps({"image_key": "img_fwd_1"})}},
                            ]
                        }
                    }
                dl_count["n"] += 1
                Path(req["output_path"]).write_bytes(SAMPLE_JPEG)
                return {"ok": True}

            rc_f, out_f = _run_fetch_media_call(
                forge, issue_ref, cwd=follow_dir, home=home,
                args=_make_fetch_args(issue_ref, message_id="om_fwd_1", file_key="img_fwd_1"),
                read_transport_fn=_fwd_transport, write_log=wl,
            )
            self.assertEqual(rc_f, 0)
            self.assertEqual(json.loads(out_f)["ext"], "jpg")
            self.assertEqual(dl_count["n"], 2)

            # 3) Negative cases: cross-group, recalled, wrong image_key, plain-text spoofing, missing body -> ZERO downloads!
            negative_resps = (
                ("cross_group", _image_msg_resp("oc_foreign_99", "om_neg_1", "img_neg_1")),
                ("deleted", _image_msg_resp("oc_tech_01", "om_neg_1", "img_neg_1", deleted=True)),
                ("other_key", _image_msg_resp("oc_tech_01", "om_neg_1", "img_other_999")),
                (
                    "text_spoof",
                    {"data": {"items": [{"message_id": "om_neg_1", "chat_id": "oc_tech_01", "deleted": False, "msg_type": "text", "body": {"content": json.dumps({"text": "please fetch img_neg_1"})}}]}},
                ),
                (
                    "text_json_spoof",
                    {"data": {"items": [{"message_id": "om_neg_1", "chat_id": "oc_tech_01", "deleted": False, "msg_type": "text", "body": {"content": json.dumps({"text": json.dumps({"image_key": "img_neg_1"})})}}]}},
                ),
                (
                    "post_text_json_spoof",
                    {"data": {"items": [{"message_id": "om_neg_1", "chat_id": "oc_tech_01", "deleted": False, "msg_type": "post", "body": {"content": json.dumps({"zh_cn": {"title": "t", "content": [[{"tag": "text", "text": json.dumps({"image_key": "img_neg_1"})}]]}})}}]}},
                ),
                (
                    "file_msg_type_spoof",
                    {"data": {"items": [{"message_id": "om_neg_1", "chat_id": "oc_tech_01", "deleted": False, "msg_type": "file", "body": {"content": json.dumps({"file_key": "img_neg_1"})}}]}},
                ),
                (
                    "merge_forward_text_json_spoof",
                    {
                        "data": {
                            "items": [
                                {"message_id": "om_neg_1", "chat_id": "oc_tech_01", "deleted": False, "msg_type": "merge_forward", "body": {"content": "Merged and Forwarded Message"}},
                                {"message_id": "om_child_t", "upper_message_id": "om_neg_1", "deleted": False, "msg_type": "text", "body": {"content": json.dumps({"text": json.dumps({"image_key": "img_neg_1"})})}},
                            ]
                        }
                    },
                ),
                (
                    "empty_body",
                    {"data": {"items": [{"message_id": "om_neg_1", "chat_id": "oc_tech_01", "deleted": False, "msg_type": "image"}]}},
                ),
            )
            for label, resp in negative_resps:
                with self.subTest(negative=label):
                    bad_dl = {"n": 0}

                    def _bad_transport(req: dict[str, Any], _resp: dict[str, Any] = resp, _bdl: dict[str, int] = bad_dl) -> dict[str, Any]:
                        if req["operation"] == "get_message":
                            return _resp
                        _bdl["n"] += 1
                        raise AssertionError("Download must never execute when chat/key check fails")

                    with self.assertRaises(ValidationError):
                        _run_fetch_media_call(
                            forge, issue_ref, cwd=follow_dir, home=home,
                            args=_make_fetch_args(issue_ref, message_id="om_neg_1", file_key="img_neg_1"),
                            read_transport_fn=_bad_transport, write_log=wl,
                        )
                    self.assertEqual(bad_dl["n"], 0)

    def test_disallowed_payloads_oversize_and_zero_staging_residue(self) -> None:
        bad_payloads = (
            ("svg", b"<svg xmlns='http://www.w3.org/2000/svg'><rect/></svg>", 1024),
            ("html", b"<html><body>xss</body></html>", 1024),
            ("pdf", b"%PDF-1.7\n...", 1024),
            ("empty", b"", 1024),
            ("forged_ext_text", b"not a png at all", 1024),
            ("oversize_png", SAMPLE_PNG + b"\x00" * 64, len(SAMPLE_PNG)),
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            forge, _, _, issue_ref, _, follow_dir, wl = _seed_follow_issue(root, home)

            for idx, (label, payload, limit) in enumerate(bad_payloads, start=1):
                with self.subTest(payload_case=label):
                    mid = f"om_bad_{idx}"
                    fkey = f"img_bad_{idx}"

                    def _tr(req: dict[str, Any], _p: bytes = payload, _m: str = mid, _f: str = fkey) -> dict[str, Any]:
                        if req["operation"] == "get_message":
                            return _image_msg_resp("oc_tech_01", _m, _f)
                        # Deliberately give forged .png filename when testing forged_ext_text
                        out_name = "forged.png" if label == "forged_ext_text" else req["output"]
                        (Path(req["staging_dir"]) / out_name).write_bytes(_p)
                        return {"ok": True, "data": {"saved_path": out_name}}

                    with self.assertRaises(ValidationError):
                        _run_fetch_media_call(
                            forge, issue_ref, cwd=follow_dir, home=home,
                            args=_make_fetch_args(issue_ref, message_id=mid, file_key=fkey, max_bytes=limit),
                            read_transport_fn=_tr, write_log=wl,
                        )
                    staging_root = home / "cache" / "follow-media" / ".staging"
                    self.assertEqual(list(staging_root.iterdir()) if staging_root.exists() else [], [])
                    # Zero cached files published
                    issue_sha16 = hashlib.sha256("o/r#1".encode("utf-8")).hexdigest()[:16]
                    issue_dir = home / "cache" / "follow-media" / issue_sha16
                    self.assertFalse(issue_dir.exists() and any(issue_dir.iterdir()))

    def test_symlink_reparse_hardlink_and_saved_path_escape_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            forge, _, _, issue_ref, _, follow_dir, wl = _seed_follow_issue(root, home)

            def _base_tr(req: dict[str, Any]) -> dict[str, Any]:
                if req["operation"] == "get_message":
                    return _image_msg_resp("oc_tech_01", req["message_id"], "img_sec_1")
                Path(req["output_path"]).write_bytes(SAMPLE_PNG)
                return {"ok": True}

            # 1) saved_path escaping staging (relative `../` and absolute outside staging)
            outside_png = root / "outside.png"
            outside_png.write_bytes(SAMPLE_PNG)
            for label, bad_saved in (("rel_escape", "../escape.png"), ("abs_escape", str(outside_png))):
                with self.subTest(escape=label):
                    def _esc_tr(req: dict[str, Any], _bs: str = bad_saved) -> dict[str, Any]:
                        if req["operation"] == "get_message":
                            return _image_msg_resp("oc_tech_01", "om_esc_1", "img_sec_1")
                        if _bs.startswith(".."):
                            (Path(req["staging_dir"]).parent / "escape.png").write_bytes(SAMPLE_PNG)
                        return {"ok": True, "data": {"saved_path": _bs}}

                    with self.assertRaises(ValidationError):
                        _run_fetch_media_call(
                            forge, issue_ref, cwd=follow_dir, home=home,
                            args=_make_fetch_args(issue_ref, message_id="om_esc_1", file_key="img_sec_1"),
                            read_transport_fn=_esc_tr, write_log=wl,
                        )
                    (home / "cache" / "follow-media" / ".staging" / "escape.png").unlink(missing_ok=True)
                    staging_root = home / "cache" / "follow-media" / ".staging"
                    self.assertEqual([p for p in staging_root.iterdir() if p.name.startswith("dl-")], [])

            # 2) Hard link (`st_nlink == 2`) in staging rejected
            hard_src = root / "hard_src.png"
            hard_src.write_bytes(SAMPLE_PNG)

            def _hardlink_tr(req: dict[str, Any]) -> dict[str, Any]:
                if req["operation"] == "get_message":
                    return _image_msg_resp("oc_tech_01", "om_hl_1", "img_sec_1")
                os.link(hard_src, req["output_path"])
                return {"ok": True}

            with self.assertRaises(ValidationError):
                _run_fetch_media_call(
                    forge, issue_ref, cwd=follow_dir, home=home,
                    args=_make_fetch_args(issue_ref, message_id="om_hl_1", file_key="img_sec_1"),
                    read_transport_fn=_hardlink_tr, write_log=wl,
                )

            # 3) Simulated Windows FILE_ATTRIBUTE_REPARSE_POINT on ancestor cache dir rejected
            orig_lstat = os.lstat
            cache_dir = home / "cache"
            cache_dir.mkdir(exist_ok=True)
            resolved_cache_dir = cache_dir.resolve()

            def _fake_reparse_lstat(p: Any, *a: Any, **kw: Any) -> Any:
                res = orig_lstat(p, *a, **kw)
                if Path(p) in (cache_dir, resolved_cache_dir):
                    return SimpleNamespace(
                        st_mode=res.st_mode,
                        st_ino=res.st_ino,
                        st_dev=res.st_dev,
                        st_nlink=res.st_nlink,
                        st_size=res.st_size,
                        st_file_attributes=follow_media.FILE_ATTRIBUTE_REPARSE_POINT,
                    )
                return res

            with mock.patch("xxn_lite_loop.follow_media.os.lstat", side_effect=_fake_reparse_lstat):
                with self.assertRaises(ValidationError) as ctx_rp:
                    _run_fetch_media_call(
                        forge, issue_ref, cwd=follow_dir, home=home,
                        args=_make_fetch_args(issue_ref, message_id="om_rp_1", file_key="img_sec_1"),
                        read_transport_fn=_base_tr, write_log=wl,
                    )
                self.assertIn("重解析点", str(ctx_rp.exception))

            # 4) POSIX/symlink tests (skip only if OS refuses symlink creation)
            try:
                probe_sym = root / "probe_sym"
                os.symlink(outside_png, probe_sym)
                probe_sym.unlink()
                can_symlink = True
            except OSError:
                can_symlink = False

            if can_symlink:
                # 4a) Downloaded target in staging is a symlink -> rejected
                def _sym_target_tr(req: dict[str, Any]) -> dict[str, Any]:
                    if req["operation"] == "get_message":
                        return _image_msg_resp("oc_tech_01", "om_sym_t", "img_sec_1")
                    os.symlink(outside_png, req["output_path"])
                    return {"ok": True}

                with self.assertRaises(ValidationError):
                    _run_fetch_media_call(
                        forge, issue_ref, cwd=follow_dir, home=home,
                        args=_make_fetch_args(issue_ref, message_id="om_sym_t", file_key="img_sec_1"),
                        read_transport_fn=_sym_target_tr, write_log=wl,
                    )

                # 4b) Ancestor `<loop_home>/cache/follow-media/<issue_sha16>` is a symlink -> rejected
                evil_dir = root / "evil_cache_dir"
                evil_dir.mkdir()
                issue_sha16 = hashlib.sha256("o/r#1".encode("utf-8")).hexdigest()[:16]
                issue_link = home / "cache" / "follow-media" / issue_sha16
                issue_link.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(evil_dir, issue_link)
                try:
                    with self.assertRaises(ValidationError):
                        _run_fetch_media_call(
                            forge, issue_ref, cwd=follow_dir, home=home,
                            args=_make_fetch_args(issue_ref, message_id="om_sym_a", file_key="img_sec_1"),
                            read_transport_fn=_base_tr, write_log=wl,
                        )
                    self.assertEqual(list(evil_dir.iterdir()), [])
                finally:
                    issue_link.unlink()

                # 4c) Pre-existing cached file is a symlink -> rejected (never returns cached=True)
                issue_link.mkdir(parents=True, exist_ok=True)
                fk_sha16 = hashlib.sha256(b"img_sec_1").hexdigest()[:16]
                cached_sym = issue_link / f"om_sym_c_{fk_sha16}.png"
                os.symlink(outside_png, cached_sym)
                try:
                    with self.assertRaises(ValidationError):
                        _run_fetch_media_call(
                            forge, issue_ref, cwd=follow_dir, home=home,
                            args=_make_fetch_args(issue_ref, message_id="om_sym_c", file_key="img_sec_1"),
                            read_transport_fn=_base_tr, write_log=wl,
                        )
                finally:
                    cached_sym.unlink()

                # 4d) `<loop_home>` itself as a symlink (with and without trailing slash) -> rejected BEFORE canonicalization
                sym_home = root / "sym-loop-home"
                os.symlink(home, sym_home)
                try:
                    for env_home in (str(sym_home), f"{sym_home}/"):
                        with self.assertRaises(ValidationError) as ctx_sh:
                            _run_fetch_media_call(
                                forge, issue_ref, cwd=root, home=home,
                                args=_make_fetch_args(issue_ref, message_id="om_sym_h", file_key="img_sec_1"),
                                read_transport_fn=_base_tr, write_log=wl,
                                extra_env={"XXN_LOOP_HOME": env_home},
                            )
                        self.assertIn("符号链接", str(ctx_sh.exception))
                finally:
                    sym_home.unlink()

    def test_i5_roles_cross_issue_stopped_inactive_closed_and_group_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            forge, _, _, issue_ref, partner_dir, follow_dir, wl = _seed_follow_issue(root, home)

            def _ok_tr(req: dict[str, Any]) -> dict[str, Any]:
                if req["operation"] == "get_message":
                    return _image_msg_resp("oc_tech_01", req["message_id"], req.get("file_key", "img_i5_1"))
                Path(req["output_path"]).write_bytes(SAMPLE_PNG)
                return {"ok": True}

            # 1) All 6 non-allowed roles inside Loop home rejected
            disallowed_dirs = {
                "调度": home / "roles" / "调度",
                "巡检": home / "roles" / "巡检",
                "阶段": home / "work" / "o+r-1" / "3.1#1" / "o+r",
                "修复": home / "work" / "o+r-1" / "3.修-B1#1" / "o+r",
                "复盘": home / "work" / "o+r-1" / "6#1" / "o+r",
                "裁决": home / "work" / "o+r-1" / "裁决+3.1#1#1" / "o+r",
            }
            for role_name, rdir in disallowed_dirs.items():
                rdir.mkdir(parents=True, exist_ok=True)
                with self.subTest(disallowed_role=role_name), self.assertRaises(ValidationError):
                    _run_fetch_media_call(
                        forge, issue_ref, cwd=rdir, home=home,
                        args=_make_fetch_args(issue_ref, message_id="om_i5_1", file_key="img_i5_1"),
                        read_transport_fn=_ok_tr, write_log=wl,
                    )

            # 2) Cross-issue follow workdir rejected
            other_follow = home / "work" / "o+r-2" / "跟进#1" / "o+r"
            other_follow.mkdir(parents=True, exist_ok=True)
            with self.assertRaises(ValidationError):
                _run_fetch_media_call(
                    forge, issue_ref, cwd=other_follow, home=home,
                    args=_make_fetch_args(issue_ref, message_id="om_i5_1", file_key="img_i5_1"),
                    read_transport_fn=_ok_tr, write_log=wl,
                )

            # 3) Explicit --group mismatching ledger_group rejected
            with self.assertRaises(ValidationError):
                _run_fetch_media_call(
                    forge, issue_ref, cwd=follow_dir, home=home,
                    args=_make_fetch_args(issue_ref, group="别的群", message_id="om_i5_1", file_key="img_i5_1"),
                    read_transport_fn=_ok_tr, write_log=wl,
                )

            # 4) Partner allowed
            rc_part, out_part = _run_fetch_media_call(
                forge, issue_ref, cwd=partner_dir, home=home,
                args=_make_fetch_args(issue_ref, group="联调群", message_id="om_i5_ok", file_key="img_i5_1"),
                read_transport_fn=_ok_tr, write_log=wl,
            )
            self.assertEqual(rc_part, 0)
            self.assertTrue(json.loads(out_part)["ok"])

        # 5) Stopped follow brief rejected (with schema-valid stopped record & zero corrupt records)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            forge, _, _, issue_ref, _, follow_dir, wl = _seed_follow_issue(root, home, stopped_brief=True)
            folded_st = fold_issue_for_command(forge.get_issue(issue_ref), "alice", write_log=wl, forge=forge)
            self.assertEqual(folded_st.corrupted, [], f"stopped fixture must be valid without corrupt records: {folded_st.corrupted}")
            self.assertIn("stopped:brief:跟进#1", folded_st.by_key)
            with self.assertRaises(ValidationError) as ctx_stop:
                _run_fetch_media_call(
                    forge, issue_ref, cwd=follow_dir, home=home,
                    args=_make_fetch_args(issue_ref, message_id="om_st_1", file_key="img_st_1"),
                    read_transport_fn=lambda req: _image_msg_resp("oc_tech_01", "om_st_1", "img_st_1"),
                    write_log=wl,
                )
            self.assertIn("已记 stopped", str(ctx_stop.exception))

        # 6) Inactive follow (follow(停)) rejects 跟进 session, allows 搭档 while issue still open
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            forge, _, _, issue_ref, partner_dir, follow_dir, wl = _seed_follow_issue(root, home, active_follow=False)

            def _inact_tr(req: dict[str, Any]) -> dict[str, Any]:
                if req["operation"] == "get_message":
                    return _image_msg_resp("oc_tech_01", "om_in_1", "img_in_1")
                Path(req["output_path"]).write_bytes(SAMPLE_PNG)
                return {"ok": True}

            with self.assertRaises(ValidationError):
                _run_fetch_media_call(
                    forge, issue_ref, cwd=follow_dir, home=home,
                    args=_make_fetch_args(issue_ref, message_id="om_in_1", file_key="img_in_1"),
                    read_transport_fn=_inact_tr, write_log=wl,
                )
            rc_p, _ = _run_fetch_media_call(
                forge, issue_ref, cwd=partner_dir, home=home,
                args=_make_fetch_args(issue_ref, message_id="om_in_1", file_key="img_in_1"),
                read_transport_fn=_inact_tr, write_log=wl,
            )
            self.assertEqual(rc_p, 0)

        # 7) Closed issue rejects BOTH 跟进 and 搭档
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            forge, _, _, issue_ref, partner_dir, follow_dir, wl = _seed_follow_issue(root, home, closed_issue=True)
            for d in (follow_dir, partner_dir):
                with self.assertRaises(ValidationError):
                    _run_fetch_media_call(
                        forge, issue_ref, cwd=d, home=home,
                        args=_make_fetch_args(issue_ref, message_id="om_cl_1", file_key="img_cl_1"),
                        read_transport_fn=lambda req: _image_msg_resp("oc_tech_01", "om_cl_1", "img_cl_1"),
                        write_log=wl,
                    )

    def test_fakeforge_isolation_real_lark_argv_and_network_timeout_rc3_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".xxn-loop"
            forge, _, _, issue_ref, _, follow_dir, wl = _seed_follow_issue(root, home)

            # 1) FakeForge without read_transport_fn or XXN_LOOP_FOLLOW_LARK_READ_CMD must fail Stage A (never real lark-cli)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("XXN_LOOP_FOLLOW_LARK_READ_CMD", None)
                with self.assertRaises(ValidationError) as ctx_sim:
                    _run_fetch_media_call(
                        forge, issue_ref, cwd=follow_dir, home=home,
                        args=_make_fetch_args(issue_ref, message_id="om_sim_1", file_key="img_sim_1"),
                        read_transport_fn=None, write_log=wl,
                    )
                self.assertIn("模拟账本模式下禁止回落真实", str(ctx_sim.exception))

            # 2) Real Forge mode (non-FakeForge): rejects XXN_LOOP_FOLLOW_LARK_READ_CMD even when empty;
            #    otherwise invokes exact lark-cli argv with cwd == staging_dir!
            class _RealLikeForge:
                def __init__(self, inner: FakeForge) -> None:
                    self._inner = inner

                def refresh(self) -> None:
                    self._inner.refresh()

                def get_issue(self, ref: str) -> dict[str, Any]:
                    return self._inner.get_issue(ref)

            real_forge = _RealLikeForge(forge)
            with self.assertRaises(ValidationError):
                _run_fetch_media_call(
                    real_forge, issue_ref, cwd=follow_dir, home=home,  # type: ignore[arg-type]
                    args=_make_fetch_args(issue_ref, message_id="om_real_1", file_key="img_real_1"),
                    read_transport_fn=None, write_log=wl,
                    extra_env={"XXN_LOOP_FOLLOW_LARK_READ_CMD": ""},
                )

            captured_calls: list[tuple[list[str], str | None]] = []

            def _fake_subproc_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                captured_calls.append((list(argv), kwargs.get("cwd")))
                if "api" in argv:
                    return subprocess.CompletedProcess(
                        argv, 0,
                        json.dumps(_image_msg_resp("oc_tech_01", "om_real_2", "img_real_2")).encode("utf-8"),
                        b"",
                    )
                # Download call: write payload.bin inside kwargs["cwd"] (staging_dir)
                cwd_p = Path(str(kwargs["cwd"]))
                (cwd_p / "payload.bin").write_bytes(SAMPLE_PNG)
                return subprocess.CompletedProcess(argv, 0, b'{"ok": true}', b"")

            with (
                mock.patch("xxn_lite_loop.follow_lark.resolve_executable_on_path", return_value="/usr/local/bin/lark-cli"),
                mock.patch("xxn_lite_loop.follow_media.resolve_executable_on_path", return_value="/usr/local/bin/lark-cli"),
                mock.patch("xxn_lite_loop.follow_lark.subprocess.run", side_effect=_fake_subproc_run),
                mock.patch("xxn_lite_loop.follow_media.subprocess.run", side_effect=_fake_subproc_run),
            ):
                os.environ.pop("XXN_LOOP_FOLLOW_LARK_READ_CMD", None)
                rc_r, out_r = _run_fetch_media_call(
                    real_forge, issue_ref, cwd=follow_dir, home=home,  # type: ignore[arg-type]
                    args=_make_fetch_args(issue_ref, message_id="om_real_2", file_key="img_real_2"),
                    read_transport_fn=None, write_log=wl,
                )
            self.assertEqual(rc_r, 0)
            self.assertEqual(json.loads(out_r)["ext"], "png")
            self.assertEqual(len(captured_calls), 2)
            dl_argv, dl_cwd = captured_calls[1]
            self.assertEqual(
                dl_argv,
                [
                    "/usr/local/bin/lark-cli", "im", "+messages-resources-download",
                    "--as", "bot", "--message-id", "om_real_2", "--file-key", "img_real_2",
                    "--type", "image", "--output", "payload.bin", "--format", "json",
                ],
            )
            self.assertIsNotNone(dl_cwd)
            self.assertIn(".staging", str(dl_cwd))

            # 3) Network timeout & exit code 4 raise ForgeNetworkError (rc=3) and clean staging completely
            for err_kind in ("timeout", "rc4"):
                with self.subTest(network_err=err_kind):
                    def _net_subproc(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
                        if "api" in argv:
                            return subprocess.CompletedProcess(
                                argv, 0,
                                json.dumps(_image_msg_resp("oc_tech_01", "om_net_1", "img_net_1")).encode("utf-8"),
                                b"",
                            )
                        if err_kind == "timeout":
                            raise subprocess.TimeoutExpired(argv, 60.0)
                        return subprocess.CompletedProcess(argv, 4, b"", b"network down")

                    with (
                        mock.patch("xxn_lite_loop.follow_lark.resolve_executable_on_path", return_value="/usr/local/bin/lark-cli"),
                        mock.patch("xxn_lite_loop.follow_media.resolve_executable_on_path", return_value="/usr/local/bin/lark-cli"),
                        mock.patch("xxn_lite_loop.follow_lark.subprocess.run", side_effect=_net_subproc),
                        mock.patch("xxn_lite_loop.follow_media.subprocess.run", side_effect=_net_subproc),
                    ):
                        with self.assertRaises(ForgeNetworkError):
                            _run_fetch_media_call(
                                real_forge, issue_ref, cwd=follow_dir, home=home,  # type: ignore[arg-type]
                                args=_make_fetch_args(issue_ref, message_id="om_net_1", file_key="img_net_1"),
                                read_transport_fn=None, write_log=wl,
                            )
                    staging_root = home / "cache" / "follow-media" / ".staging"
                    self.assertEqual(list(staging_root.iterdir()) if staging_root.exists() else [], [])


if __name__ == "__main__":
    unittest.main()
