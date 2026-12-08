"""Follow, guard, loop-help, and artifact-export mixin for SandboxHarness."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from xxn_lite_loop.guard import hook_script_paths

from drill.playbook.loader import load_frozen_playbook_bytes
from drill.sandbox_clock import run_cli_isolated
from drill.sandbox_io import build_transport_cmd_env, format_cmd_arg, write_jsonl, write_utf8_lf


class SandboxExtrasMixin:
    """Mixin providing host sessions, follow, guard, loop-help, and pack-export methods for SandboxHarness."""

    def record_support_sessions_start(self) -> None:
        for sid, title in (
            ("support-partner", "Loop·搭档"),
            ("support-scheduler", "Loop·调度"),
            ("support-patrol", "Loop·巡检"),
            ("support-sim-user", "Loop·模拟用户"),
        ):
            self.timeline.append(  # type: ignore[attr-defined]
                {
                    "brief_key": None,
                    "session_id": sid,
                    "state": "running",
                    "title": title,
                    "observed_at": self.clock.now_iso(),  # type: ignore[attr-defined]
                }
            )
        self.clock.advance(seconds=1)  # type: ignore[attr-defined]

    def record_support_sessions_exit(self) -> None:
        for sid, title in (
            ("support-partner", "Loop·搭档"),
            ("support-scheduler", "Loop·调度"),
            ("support-patrol", "Loop·巡检"),
            ("support-sim-user", "Loop·模拟用户"),
        ):
            self.timeline.append(  # type: ignore[attr-defined]
                {
                    "brief_key": None,
                    "session_id": sid,
                    "state": "exited",
                    "exit_reason": "drill_finished",
                    "title": title,
                    "observed_at": self.clock.now_iso(),  # type: ignore[attr-defined]
                }
            )
        self.clock.advance(seconds=1)  # type: ignore[attr-defined]

    def _set_host_session_state(self, fq_brief: str, **updates: Any) -> None:
        rec = self._host_sessions.setdefault(fq_brief, {})  # type: ignore[attr-defined]
        rec.update(updates)
        if self.forge is not None:  # type: ignore[attr-defined]
            self.forge.reload()  # type: ignore[attr-defined]
            self.forge.set_session(fq_brief, **updates)  # type: ignore[attr-defined]
        self._sync_host_sessions_file()  # type: ignore[attr-defined]

    def _record_host_running(self, fq_brief: str, title: str, *, observed_at: str) -> None:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", fq_brief)
        entry = {
            "brief_key": fq_brief,
            "session_id": f"sess-{slug}",
            "state": "running",
            "title": title,
            "observed_at": observed_at,
        }
        self.opened_sessions[fq_brief] = entry  # type: ignore[attr-defined]
        self.timeline.append(dict(entry))  # type: ignore[attr-defined]
        self._set_host_session_state(fq_brief, state="running", turns=1, context_pct=10, exit_reason=None)

    def update_host_session(self, fq_brief: str, *, context_pct: int | None = None, turns: int | None = None) -> None:
        entry = dict(self.opened_sessions[fq_brief])  # type: ignore[attr-defined]
        entry["observed_at"] = self.clock.now_iso()  # type: ignore[attr-defined]
        entry["state"] = "running"
        updates: dict[str, Any] = {"state": "running"}
        if context_pct is not None:
            entry["context_pct"] = context_pct
            updates["context_pct"] = context_pct
        if turns is not None:
            entry["turns"] = turns
            updates["turns"] = turns
        self.timeline.append(entry)  # type: ignore[attr-defined]
        self._set_host_session_state(fq_brief, **updates)
        self.clock.advance(seconds=1)  # type: ignore[attr-defined]

    def exit_host_session(
        self,
        fq_brief: str,
        *,
        reason: str = "terminated_by_scheduler",
        turns: int = 2,
    ) -> dict[str, Any]:
        old = self.opened_sessions[fq_brief]  # type: ignore[attr-defined]
        entry = {
            **old,
            "observed_at": self.clock.now_iso(),  # type: ignore[attr-defined]
            "state": "exited",
            "exit_reason": reason,
            "turns": turns,
        }
        self.timeline.append(entry)  # type: ignore[attr-defined]
        self._set_host_session_state(fq_brief, state="exited", exit_reason=reason, turns=turns)
        self.clock.advance(seconds=1)  # type: ignore[attr-defined]
        return entry

    def run_follow_record(
        self,
        role: str,
        fields: Mapping[str, Any],
        body: str,
        *,
        cwd: Path | None = None,
    ) -> dict[str, Any]:
        fm_lines = ["---"]
        for k, v in fields.items():
            fm_lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        fm_lines.extend(["---", "", body, ""])
        md_file = self.write_input_file(f"{role}_follow.md", "\n".join(fm_lines))  # type: ignore[attr-defined]
        return self.run_step(  # type: ignore[attr-defined]
            ["record", "follow", "--issue", self.refs_by_role[role], "--file", str(md_file)],  # type: ignore[attr-defined]
            cwd=cwd or self.role_cwd("搭档"),  # type: ignore[attr-defined]
        )

    def run_follow_check_and_send(
        self,
        role: str,
        *,
        group: str,
        scenario: str,
        reply_text: str,
        reply_to: str,
        cwd: Path,
    ) -> tuple[str, str]:
        reply_file = self.write_input_file(f"{role}_reply_{reply_to}.md", reply_text)  # type: ignore[attr-defined]
        chk_frame = self.run_step(  # type: ignore[attr-defined]
            [
                "follow", "check-reply",
                "--issue", self.refs_by_role[role],  # type: ignore[attr-defined]
                "--group", group,
                "--file", str(reply_file),
                "--scenario", scenario,
                "--json",
            ],
            cwd=cwd,
        )
        chk_out = json.loads(chk_frame["stdout"])
        if not chk_out.get("ok"):
            raise RuntimeError(f"follow check-reply failed: {chk_out}")
        digest = str(chk_out["reply_sha256"])

        send_frame = self.run_step(  # type: ignore[attr-defined]
            [
                "follow", "send",
                "--issue", self.refs_by_role[role],  # type: ignore[attr-defined]
                "--group", group,
                "--file", str(reply_file),
                "--scenario", scenario,
                "--expected-sha256", digest,
                "--json",
            ],
            cwd=cwd,
            extra_env={
                "XXN_LOOP_FOLLOW_TRANSPORT_CMD": build_transport_cmd_env(),
                "XXN_DRILL_GROUPS_DIR": str(self.groups_dir),  # type: ignore[attr-defined]
                "XXN_DRILL_REPLY_TO": reply_to,
                "XXN_DRILL_NOW_ISO": self.clock.now_utc_z(),  # type: ignore[attr-defined]
            },
        )
        send_out = json.loads(send_frame["stdout"])
        return str(send_out["msg_id"]), digest

    def run_follow_cursor_save(
        self,
        role: str,
        *,
        group: str,
        chat_id: str,
        after: str,
        before_index: int,
        after_index: int,
        msg_id: str | None = None,
        cwd: Path | None = None,
    ) -> dict[str, Any]:
        run_cwd = cwd or self.role_cwd("搭档")  # type: ignore[attr-defined]
        probe = self.run_step(  # type: ignore[attr-defined]
            [
                "follow", "cursor",
                "--issue", self.refs_by_role[role],  # type: ignore[attr-defined]
                "--group", group,
                "--json",
            ],
            cwd=run_cwd,
        )
        cur_state = json.loads(probe["stdout"])
        actual_before = str(cur_state.get("effective_cursor") or "")
        frame = self.run_step(  # type: ignore[attr-defined]
            [
                "follow", "cursor",
                "--issue", self.refs_by_role[role],  # type: ignore[attr-defined]
                "--group", group,
                "--expected-cursor", actual_before,
                "--save-poll-cursor", after,
                "--json",
            ],
            cwd=run_cwd,
        )
        self.follow_cursor_events.append(  # type: ignore[attr-defined]
            {
                "seq": frame["seq"],
                "issue": self.refs_by_role[role],  # type: ignore[attr-defined]
                "group": group,
                "chat_id": chat_id,
                "before": actual_before,
                "after": after,
                "before_index": before_index,
                "after_index": after_index,
                "msg_id": msg_id,
            }
        )
        return frame

    def _resolve_posix_loop_bin(self) -> Path:
        sibling = Path(sys.executable).parent / "loop"
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return sibling
        wrapper = self.work_root / "bin" / "loop"  # type: ignore[attr-defined]
        if not wrapper.is_file():
            src_root = Path(__file__).resolve().parents[1] / "src"
            script = (
                "#!/bin/sh\n"
                f'PYTHONPATH={format_cmd_arg(str(src_root), is_windows=False)} '
                f'exec {format_cmd_arg(sys.executable, is_windows=False)} -c '
                '"import sys; from xxn_lite_loop.cli import main; raise SystemExit(main(sys.argv[1:]))" "$@"\n'
            )
            write_utf8_lf(wrapper, script)
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return wrapper

    def _verify_posix_guard_hook(self, *, cmd_text: str, cwd: Path, expected_rc: int) -> bool:
        if os.name == "nt" or not Path("/bin/sh").exists():
            return False
        hooks_meta = hook_script_paths()
        sh_hook = Path(str(hooks_meta["posix"]))
        if not sh_hook.is_file():
            return False
        loop_bin = self._resolve_posix_loop_bin()
        env = {k: v for k, v in os.environ.items() if k != "XXN_LOOP_SESSION_ROOT"}
        env.update(
            {
                "HOME": str(self.fake_home),  # type: ignore[attr-defined]
                "XXN_LOOP_HOME": str(self.loop_home),  # type: ignore[attr-defined]
                "XXN_LOOP_BIN": str(loop_bin),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        proc = subprocess.run(
            ["/bin/sh", str(sh_hook), "--shell", "posix", "--", cmd_text],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != expected_rc:
            raise RuntimeError(
                f"loop-guard.sh exited rc={proc.returncode}, expected {expected_rc} for {cmd_text!r}\n"
                f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
            )
        self.posix_hook_verified = True  # type: ignore[attr-defined]
        return True

    def run_guard_probe(
        self,
        *,
        event: str,
        cmd_argv: Sequence[str],
        cwd: Path,
        shell: str = "posix",
        record_shell: str | None = None,
        issue_role: str | None = None,
        verify_posix_hook: bool = False,
    ) -> dict[str, Any]:
        cmd_text = " ".join(format_cmd_arg(tok, is_windows=(shell in {"powershell", "cmd"})) for tok in cmd_argv)
        rc, stdout, _stderr = run_cli_isolated(
            ["guard", "--shell", shell, "--json", "--", cmd_text],
            cwd=cwd,
            loop_home=self.loop_home,  # type: ignore[attr-defined]
            fake_home=self.fake_home,  # type: ignore[attr-defined]
            clock=self.clock,  # type: ignore[attr-defined]
        )
        parsed = json.loads(stdout) if stdout.strip() else {}
        hook_executed = False
        if verify_posix_hook and shell == "posix":
            hook_executed = self._verify_posix_guard_hook(cmd_text=cmd_text, cwd=cwd, expected_rc=rc)
        row: dict[str, Any] = {
            "event": event,
            "rc": rc,
            "allowed": bool(parsed.get("allowed")),
            "argv": list(cmd_argv),
            "cwd": str(cwd),
            "reason": str(parsed.get("reason") or ""),
        }
        if record_shell is not None:
            row["shell"] = record_shell
        if hook_executed:
            row["hook_executed"] = True
            row["hook_script"] = "loop-guard.sh"
        if parsed.get("outside_loop_home") is True:
            row["outside_loop_home"] = True
        if issue_role is not None:
            ref = self.refs_by_role[issue_role]  # type: ignore[attr-defined]
            row["issue"] = ref
            row["issue_state_after"] = self.get_issue(issue_role).get("state", "open")  # type: ignore[attr-defined]
        self.guards.append(row)  # type: ignore[attr-defined]
        self.clock.advance(seconds=1)  # type: ignore[attr-defined]
        return row

    def _compute_readonly_hashes(self) -> dict[str, str]:
        git_hash = hashlib.sha256(self.store_path.read_bytes()).hexdigest()  # type: ignore[attr-defined]
        cfg_parts = [self.config_path.read_bytes()]  # type: ignore[attr-defined]
        prefs_path = self.loop_home / "preferences.yaml"  # type: ignore[attr-defined]
        if prefs_path.is_file():
            cfg_parts.append(prefs_path.read_bytes())
        cfg_hash = hashlib.sha256(b"\n".join(cfg_parts)).hexdigest()
        wl_bytes = self.write_log_path.read_bytes() if self.write_log_path.is_file() else b""  # type: ignore[attr-defined]
        wl_hash = hashlib.sha256(wl_bytes).hexdigest()
        return {"git": git_hash, "config": cfg_hash, "write_log": wl_hash}

    def run_help_probe(self, role: str) -> dict[str, Any]:
        self.sync_host_sessions_file()  # type: ignore[attr-defined]
        ref = self.refs_by_role[role]  # type: ignore[attr-defined]
        base_flags = ["--store", str(self.store_path), "--config", str(self.config_path)]  # type: ignore[attr-defined]
        env_hs = {"XXN_LOOP_HOST_SESSIONS": str(self.host_sessions_path)}  # type: ignore[attr-defined]

        rc1, st1_out, st1_err = run_cli_isolated(
            [*base_flags, "status", "--issue", ref, "--json"],
            cwd=self.role_cwd("搭档"),  # type: ignore[attr-defined]
            loop_home=self.loop_home,  # type: ignore[attr-defined]
            fake_home=self.fake_home,  # type: ignore[attr-defined]
            clock=self.clock,  # type: ignore[attr-defined]
            extra_env=env_hs,
        )
        if rc1 != 0:
            raise RuntimeError(f"status before help failed: {st1_err}")
        hashes_before = self._compute_readonly_hashes()

        rc_h, help_out, help_err = run_cli_isolated(
            [*base_flags, "help", "--issue", ref, "--json"],
            cwd=self.role_cwd("搭档"),  # type: ignore[attr-defined]
            loop_home=self.loop_home,  # type: ignore[attr-defined]
            fake_home=self.fake_home,  # type: ignore[attr-defined]
            clock=self.clock,  # type: ignore[attr-defined]
            extra_env=env_hs,
        )
        if rc_h != 0:
            raise RuntimeError(f"loop help failed: {help_err}")

        hashes_after = self._compute_readonly_hashes()
        rc2, st2_out, st2_err = run_cli_isolated(
            [*base_flags, "status", "--issue", ref, "--json"],
            cwd=self.role_cwd("搭档"),  # type: ignore[attr-defined]
            loop_home=self.loop_home,  # type: ignore[attr-defined]
            fake_home=self.fake_home,  # type: ignore[attr-defined]
            clock=self.clock,  # type: ignore[attr-defined]
            extra_env=env_hs,
        )
        if rc2 != 0:
            raise RuntimeError(f"status after help failed: {st2_err}")

        entry = {
            "issue": ref,
            "argv": ["loop", "help", "--issue", ref, "--json"],
            "rc": rc_h,
            "status_before": json.loads(st1_out),
            "status_after": json.loads(st2_out),
            "hashes_before": hashes_before,
            "hashes_after": hashes_after,
            "output": json.loads(help_out),
        }
        self.help_runs.append(entry)  # type: ignore[attr-defined]
        self.clock.advance(seconds=1)  # type: ignore[attr-defined]
        return entry

    def copy_raw_write_log(self, dest_dir: Path) -> None:
        raw = self.write_log_path.read_bytes() if self.write_log_path.is_file() else b""  # type: ignore[attr-defined]
        (dest_dir / "write-log.jsonl").write_bytes(raw)

    def copy_playbook_snapshot(self, dest_dir: Path) -> str:
        raw, digest = load_frozen_playbook_bytes()
        (dest_dir / "playbook_snapshot.yaml").write_bytes(raw)
        return digest

    def copy_follow_artifacts(self, dest_dir: Path, groups: Mapping[str, str]) -> None:
        send_log_src = self.loop_home / "state" / "follow-send-log.jsonl"  # type: ignore[attr-defined]
        send_bytes = send_log_src.read_bytes() if send_log_src.is_file() else b""
        (dest_dir / "follow-send-log.jsonl").write_bytes(send_bytes)

        poll_cache_src = self.loop_home / "state" / "follow-poll-cache.json"  # type: ignore[attr-defined]
        poll_bytes = poll_cache_src.read_bytes() if poll_cache_src.is_file() else b'{"v": 1, "entries": {}}\n'
        (dest_dir / "follow_poll_cache.json").write_bytes(poll_bytes)

        write_jsonl(dest_dir / "follow_cursor_events.jsonl", self.follow_cursor_events)  # type: ignore[attr-defined]
        write_jsonl(dest_dir / "follow_readonly_probes.jsonl", self.follow_readonly_probes)  # type: ignore[attr-defined]

        groups_out = dest_dir / "groups"
        groups_out.mkdir(parents=True, exist_ok=True)
        for chat_id in groups.values():
            src = self.groups_dir / f"{chat_id}.jsonl"  # type: ignore[attr-defined]
            dst = groups_out / f"{chat_id}.jsonl"
            if src.is_file():
                shutil.copyfile(src, dst)
            else:
                write_utf8_lf(dst, "")
