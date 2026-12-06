"""100% offline unit tests for gate.probes.gitlab_hidden_block_probe."""

from __future__ import annotations

import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest import mock

from gate.probes import gitlab_hidden_block_probe as probe


class TestHiddenBlockCodec(unittest.TestCase):
    def test_multiline_roundtrip_with_chinese_nested_json_and_special_chars(self) -> None:
        payload = {
            "v": 1,
            "kind": "probe",
            "key": "probe:roundtrip:1",
            "by": "巡检",
            "nested": {
                "desc": '中文引号"双"与\'单\'、反斜杠\\、符号<>&以及闭合符-->测试',
                "lines": "第一行\n第二行\t缩进",
                "items": [{"id": 1, "label": "阶段交付"}, {"id": 2, "ok": True}],
            },
        }
        visible_body = "## 标题：阶段进度\n\n第一行正文：包含中文与 `inline code`。\n第二行正文：包含 \"引号\" 与 \\反斜杠\\。"
        comment = probe.build_probe_comment(visible_body, payload, multiline=True)

        parsed = probe.parse_hidden_block(comment)
        self.assertTrue(parsed.ok, parsed.error)
        self.assertEqual(parsed.block_style, "multi_line")
        self.assertEqual(parsed.payload, payload)
        self.assertEqual(parsed.visible_body, visible_body)
        self.assertFalse(parsed.html_comment_escaped)
        self.assertFalse(parsed.html_comment_stripped)

        comparison = probe.compare_roundtrip(comment, payload, comment.replace("\n", "\r\n"))
        self.assertTrue(comparison["ok"], comparison)
        self.assertEqual(comparison["verdict"], "PASS")
        self.assertTrue(comparison["html_comment_preserved"])
        self.assertFalse(comparison["html_comment_escaped"])
        self.assertFalse(comparison["html_comment_stripped"])
        self.assertTrue(comparison["payload_roundtrip_match"])
        self.assertTrue(comparison["chinese_preserved"])
        self.assertTrue(comparison["newlines_preserved"])
        self.assertEqual(comparison["field_diffs"], [])

    def test_single_line_block_roundtrip_and_format_validation(self) -> None:
        payload = {"v": 1, "kind": "brief", "key": "brief:1", "title": "单行格式验证"}
        comment = probe.build_probe_comment("单行隐藏块正文", payload, multiline=False)
        self.assertIn("<!-- loop:v1 {", comment)

        parsed = probe.parse_hidden_block(comment)
        self.assertTrue(parsed.ok, parsed.error)
        self.assertEqual(parsed.block_style, "single_line")
        self.assertEqual(parsed.payload, payload)

        # Missing whitespace separator after `loop:v1` must fail format validation
        bad_format = '正文\n\n<!-- loop:v1{"v":1,"kind":"probe","key":"k"} -->'
        bad_parsed = probe.parse_hidden_block(bad_format)
        self.assertFalse(bad_parsed.ok)
        self.assertEqual(bad_parsed.error_code, "invalid_format")

        # Non-object JSON payload must fail payload type validation
        non_dict = "正文\n\n<!-- loop:v1 [1, 2, 3] -->"
        non_dict_parsed = probe.parse_hidden_block(non_dict)
        self.assertFalse(non_dict_parsed.ok)
        self.assertEqual(non_dict_parsed.error_code, "invalid_payload_type")

    def test_missing_corrupted_escaped_and_multiple_blocks(self) -> None:
        no_block = probe.parse_hidden_block("普通评论正文\n\n没有任何隐藏注释。")
        self.assertFalse(no_block.ok)
        self.assertEqual(no_block.error_code, "no_hidden_block")
        self.assertTrue(no_block.html_comment_stripped)
        self.assertFalse(no_block.html_comment_escaped)

        escaped_block = probe.parse_hidden_block("普通评论\n\n&lt;!-- loop:v1 {\"v\":1} --&gt;")
        self.assertFalse(escaped_block.ok)
        self.assertEqual(escaped_block.error_code, "no_hidden_block")
        self.assertTrue(escaped_block.html_comment_escaped)
        self.assertFalse(escaped_block.html_comment_stripped)

        broken_json = '正文\n\n<!-- loop:v1\n{"v": 1, "broken": \n-->'
        broken_parsed = probe.parse_hidden_block(broken_json)
        self.assertFalse(broken_parsed.ok)
        self.assertEqual(broken_parsed.error_code, "invalid_json")

        multi_blocks = (
            "正文\n\n"
            '<!-- loop:v1 {"v":1,"kind":"probe","key":"a"} -->\n\n'
            '<!-- loop:v1 {"v":1,"kind":"probe","key":"b"} -->'
        )
        multi_parsed = probe.parse_hidden_block(multi_blocks)
        self.assertFalse(multi_parsed.ok)
        self.assertEqual(multi_parsed.error_code, "multiple_blocks")


class TestTokenRedaction(unittest.TestCase):
    def test_redact_tokens_masks_glab_tokens_headers_urls_and_env(self) -> None:
        raw = (
            "Token: glpat-1234567890abcdefXYZ\n"
            "Authorization: Bearer super_secret_bearer_token\n"
            "PRIVATE-TOKEN: pvt_secret_987654\n"
            '{"access_token": "oauth_json_secret", "gitlab_token": "env_secret_value"}\n'
            "remote=https://oauth2:url_password_123@gitlab.example.com/group/repo.git\n"
            "GLAB_TOKEN=cli_env_token_abc"
        )
        with mock.patch.dict(os.environ, {"GITLAB_TOKEN": "raw_env_secret_val_999"}):
            masked = probe.redact_tokens(raw + "\nraw_env_secret_val_999")

        for leaked in (
            "glpat-1234567890abcdefXYZ",
            "super_secret_bearer_token",
            "pvt_secret_987654",
            "oauth_json_secret",
            "env_secret_value",
            "url_password_123",
            "cli_env_token_abc",
            "raw_env_secret_val_999",
        ):
            self.assertNotIn(leaked, masked)
        self.assertIn("[REDACTED]", masked)


class TestWriteProbeSafeguardsAndMockedRoundtrip(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, dict[str, object]]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = probe.main(argv)
        return code, json.loads(buf.getvalue())

    def test_write_probe_rejects_missing_required_flags_without_subprocess(self) -> None:
        invalid_invocations = [
            ["--write-probe", "--host", "gitlab.com", "--project", "owner/repo", "--issue", "1"],
            ["--write-probe", "--allow-write-probe", "--project", "owner/repo", "--issue", "1"],
            ["--write-probe", "--allow-write-probe", "--host", "gitlab.com", "--issue", "1"],
            ["--write-probe", "--allow-write-probe", "--host", "gitlab.com", "--project", "owner/repo"],
            ["--write-probe", "--allow-write-probe", "--host", "gitlab.com", "--project", "noslash", "--issue", "1"],
            ["--write-probe", "--allow-write-probe", "--host", "gitlab.com", "--project", "owner/repo", "--issue", "0"],
        ]
        with mock.patch("gate.probes.gitlab_hidden_block_probe.subprocess.run") as mocked_run:
            for argv in invalid_invocations:
                with self.subTest(argv=argv):
                    code, output = self._run_cli(argv)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(output["verdict"], "REJECTED")
                    self.assertFalse(output["ok"])
            mocked_run.assert_not_called()

    def test_default_check_auth_readonly_and_timeout_handling(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "--version" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="glab 1.116.0 (e8436ca8a)\n", stderr="")
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="gitlab.com: 401 Unauthorized (token=glpat-secret1234567890)",
            )

        with mock.patch("gate.probes.gitlab_hidden_block_probe.subprocess.run", side_effect=fake_run) as mocked_run:
            code, output = self._run_cli([])

        self.assertEqual(code, 1)
        self.assertTrue(output["read_only"])
        self.assertEqual(output["host"], "gitlab.com")
        self.assertEqual(output["glab_version"], "glab 1.116.0 (e8436ca8a)")
        self.assertFalse(output["ok"])
        stderr_out = output["auth_check"]["stderr"]  # type: ignore[index]
        self.assertNotIn("glpat-secret1234567890", stderr_out)
        self.assertIn("[REDACTED]", stderr_out)
        self.assertEqual(mocked_run.call_count, 2)

        with mock.patch(
            "gate.probes.gitlab_hidden_block_probe.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["glab"], timeout=1.0),
        ):
            code_timeout, out_timeout = self._run_cli(["--check-auth", "--host", "gitlab.example.com", "--timeout", "1"])
        self.assertEqual(code_timeout, 1)
        self.assertTrue(out_timeout["version_check"]["timed_out"])  # type: ignore[index]
        self.assertTrue(out_timeout["auth_check"]["timed_out"])  # type: ignore[index]

    def test_write_probe_mocked_pass_and_tampered_failures(self) -> None:
        captured: dict[str, str] = {}

        def fake_run_pass(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "POST" in cmd:
                body_obj = json.loads(str(kwargs["input"]))
                captured["sent_body"] = body_obj["body"]
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"id": 8801, "body": captured["sent_body"]}, ensure_ascii=False),
                    stderr="",
                )
            if "GET" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"id": 8801, "body": captured["sent_body"]}, ensure_ascii=False),
                    stderr="",
                )
            raise AssertionError(f"unexpected cmd: {cmd}")

        base_argv = [
            "--write-probe",
            "--allow-write-probe",
            "--host",
            "gitlab.example.com",
            "--project",
            "my-group/sandbox-repo",
            "--issue",
            "7",
        ]
        with mock.patch("gate.probes.gitlab_hidden_block_probe.subprocess.run", side_effect=fake_run_pass) as mocked_run:
            code, output = self._run_cli(base_argv)

        self.assertEqual(code, 0)
        self.assertEqual(output["verdict"], "PASS")
        self.assertTrue(output["ok"])
        self.assertEqual(output["note_id"], 8801)
        cmp_data = output["comparison"]  # type: ignore[assignment]
        self.assertTrue(cmp_data["html_comment_preserved"])  # type: ignore[index]
        self.assertFalse(cmp_data["html_comment_escaped"])  # type: ignore[index]
        self.assertFalse(cmp_data["html_comment_stripped"])  # type: ignore[index]
        self.assertTrue(cmp_data["payload_roundtrip_match"])  # type: ignore[index]
        self.assertTrue(cmp_data["chinese_preserved"])  # type: ignore[index]
        self.assertTrue(cmp_data["newlines_preserved"])  # type: ignore[index]
        # Verify URL encoding of project path and JSON Content-Type header in glab api POST
        post_cmd = mocked_run.call_args_list[0].args[0]
        get_cmd = mocked_run.call_args_list[1].args[0]
        self.assertIn("projects/my-group%2Fsandbox-repo/issues/7/notes", post_cmd)
        self.assertIn("projects/my-group%2Fsandbox-repo/issues/7/notes/8801", get_cmd)
        header_pairs = [(post_cmd[i], post_cmd[i + 1]) for i in range(len(post_cmd) - 1) if post_cmd[i] == "-H"]
        self.assertIn(("-H", "Content-Type: application/json"), header_pairs)

        # Case A: Platform strips HTML comments completely
        def fake_run_stripped(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "POST" in cmd:
                body_obj = json.loads(str(kwargs["input"]))
                captured["sent_body"] = body_obj["body"]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": 8802}), stderr="")
            visible_only = captured["sent_body"].split("<!-- loop:v1")[0].strip()
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"id": 8802, "body": visible_only}, ensure_ascii=False),
                stderr="",
            )

        with mock.patch("gate.probes.gitlab_hidden_block_probe.subprocess.run", side_effect=fake_run_stripped):
            code_strip, out_strip = self._run_cli(base_argv)
        self.assertEqual(code_strip, 1)
        self.assertEqual(out_strip["verdict"], "FAIL")
        self.assertFalse(out_strip["comparison"]["html_comment_preserved"])  # type: ignore[index]
        self.assertTrue(out_strip["comparison"]["html_comment_stripped"])  # type: ignore[index]
        self.assertFalse(out_strip["comparison"]["html_comment_escaped"])  # type: ignore[index]

        # Case B: Platform escapes HTML comments (&lt;!-- ... --&gt;)
        def fake_run_escaped(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "POST" in cmd:
                body_obj = json.loads(str(kwargs["input"]))
                captured["sent_body"] = body_obj["body"]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": 8803}), stderr="")
            escaped_body = captured["sent_body"].replace("<!--", "&lt;!--").replace("-->", "--&gt;")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"id": 8803, "body": escaped_body}, ensure_ascii=False),
                stderr="",
            )

        with mock.patch("gate.probes.gitlab_hidden_block_probe.subprocess.run", side_effect=fake_run_escaped):
            code_esc, out_esc = self._run_cli(base_argv)
        self.assertEqual(code_esc, 1)
        self.assertEqual(out_esc["verdict"], "FAIL")
        self.assertFalse(out_esc["comparison"]["html_comment_preserved"])  # type: ignore[index]
        self.assertTrue(out_esc["comparison"]["html_comment_escaped"])  # type: ignore[index]
        self.assertFalse(out_esc["comparison"]["html_comment_stripped"])  # type: ignore[index]

        # Case C: Platform alters nested JSON field / Chinese content inside block
        def fake_run_mutated_field(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "POST" in cmd:
                body_obj = json.loads(str(kwargs["input"]))
                captured["sent_body"] = body_obj["body"]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": 8804}), stderr="")
            mutated_body = captured["sent_body"].replace("中文条目", "???")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"id": 8804, "body": mutated_body}, ensure_ascii=False),
                stderr="",
            )

        with mock.patch("gate.probes.gitlab_hidden_block_probe.subprocess.run", side_effect=fake_run_mutated_field):
            code_mut, out_mut = self._run_cli(base_argv)
        self.assertEqual(code_mut, 1)
        self.assertEqual(out_mut["verdict"], "FAIL")
        self.assertTrue(out_mut["comparison"]["html_comment_preserved"])  # type: ignore[index]
        self.assertFalse(out_mut["comparison"]["payload_roundtrip_match"])  # type: ignore[index]
        self.assertFalse(out_mut["comparison"]["chinese_preserved"])  # type: ignore[index]
        self.assertTrue(out_mut["comparison"]["field_diffs"])  # type: ignore[index]

    def test_write_probe_enforces_json_content_type_and_handles_gitlab14_415(self) -> None:
        captured: dict[str, str] = {}

        def _has_json_content_type(cmd: list[str]) -> bool:
            return any(
                cmd[i] == "-H" and cmd[i + 1].lower() == "content-type: application/json"
                for i in range(len(cmd) - 1)
            )

        def fake_gitlab14_strict(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "POST" in cmd:
                if not _has_json_content_type(cmd):
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr='glab: HTTP 415 Unsupported Media Type: {"error":"The provided content-type \'\' is not supported."}',
                    )
                body_obj = json.loads(str(kwargs["input"]))
                captured["sent_body"] = body_obj["body"]
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"id": 9901, "body": captured["sent_body"]}, ensure_ascii=False),
                    stderr="",
                )
            if "GET" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"id": 9901, "body": captured["sent_body"]}, ensure_ascii=False),
                    stderr="",
                )
            raise AssertionError(f"unexpected cmd: {cmd}")

        base_argv = [
            "--write-probe",
            "--allow-write-probe",
            "--host",
            "gitlab.example.local",
            "--project",
            "acme/demo-repo",
            "--issue",
            "1",
        ]

        # Fixed write-probe sends `-H Content-Type: application/json` and passes GitLab 14 strict check
        with mock.patch("gate.probes.gitlab_hidden_block_probe.subprocess.run", side_effect=fake_gitlab14_strict) as mocked_run:
            code_ok, out_ok = self._run_cli(base_argv)
        self.assertEqual(code_ok, 0)
        self.assertEqual(out_ok["verdict"], "PASS")
        self.assertTrue(out_ok["ok"])
        post_cmd = mocked_run.call_args_list[0].args[0]
        self.assertTrue(_has_json_content_type(post_cmd), f"missing Content-Type header in {post_cmd!r}")

        # Negative control: if the Content-Type header were stripped/omitted, GitLab 14 returns 415 -> FAIL at create_note
        def fake_missing_header_415(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            stripped_cmd: list[str] = []
            idx = 0
            while idx < len(cmd):
                if cmd[idx] == "-H" and idx + 1 < len(cmd) and cmd[idx + 1].lower().startswith("content-type:"):
                    idx += 2
                    continue
                stripped_cmd.append(cmd[idx])
                idx += 1
            return fake_gitlab14_strict(stripped_cmd, **kwargs)

        with mock.patch("gate.probes.gitlab_hidden_block_probe.subprocess.run", side_effect=fake_missing_header_415):
            code_415, out_415 = self._run_cli(base_argv)
        self.assertEqual(code_415, 1)
        self.assertFalse(out_415["ok"])
        self.assertEqual(out_415["verdict"], "FAIL")
        self.assertEqual(out_415["stage"], "create_note")
        self.assertIn("415", str(out_415["error"]))


if __name__ == "__main__":
    unittest.main()
