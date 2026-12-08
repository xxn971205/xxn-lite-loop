"""Isolated local sandbox harness recording real xxn-lite-loop CLI runs into evidence-pack.v1."""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from xxn_lite_loop.config_layers import hydrate_runtime_config
from xxn_lite_loop.schema import parse_comment_record
from xxn_lite_loop.store import FakeForge

from drill.sandbox_clock import VirtualClock, run_cli_isolated
from drill.sandbox_extras import SandboxExtrasMixin
from drill.sandbox_io import LocalGitOps, sha256_text, write_json, write_jsonl, write_utf8_lf
from drill.template_repo.init_template_repo import init_template_git_repo

_SENSITIVE_TERMS_DEFAULT: tuple[str, ...] = ("内部客户名",)

__all__ = ["SandboxHarness", "sha256_text", "write_json", "write_jsonl", "write_utf8_lf"]


class SandboxHarness(SandboxExtrasMixin):
    """Drives real `xxn-lite-loop` CLI against isolated FakeForge + local git repo and records evidence."""

    def __init__(
        self,
        *,
        profile: str,
        repo: str,
        owner: str = "drill-operator",
        repo_visibility: str = "private",
        repos_config: Mapping[str, Any] | None = None,
        start_time: datetime | None = None,
    ) -> None:
        self.profile = profile
        self.repo = repo
        self.owner = owner
        self.repo_visibility = repo_visibility
        self._tmpdir = tempfile.TemporaryDirectory(prefix="xxn-drill-sandbox-")
        self.work_root = Path(self._tmpdir.name).resolve()
        self.fake_home = self.work_root / "home"
        self.loop_home = self.work_root / "loop-home"
        self.outside_dir = self.work_root / "outside"
        self.repo_dir = self.work_root / "repo"
        self.groups_dir = self.work_root / "groups"
        self.inputs_dir = self.work_root / "inputs"
        for d in (self.fake_home, self.loop_home, self.outside_dir, self.groups_dir, self.inputs_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Record clean initial loop_home BEFORE creating roles/work directories (M9).
        self.initial_home_entries: list[str] = sorted(p.name for p in self.loop_home.iterdir())
        for role_dir in ("搭档", "调度", "巡检"):
            (self.loop_home / "roles" / role_dir).mkdir(parents=True, exist_ok=True)
        (self.loop_home / "work").mkdir(parents=True, exist_ok=True)

        self.store_path = self.work_root / "fake-forge.json"
        self.config_path = self.work_root / "loop-config.json"
        self.host_sessions_path = self.loop_home / "host-sessions.json"
        self.write_log_path = self.loop_home / "write-log.jsonl"

        self.clock = VirtualClock(start_time or datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc))
        self.started_at: str = self.clock.now_iso()
        self.clock.advance(seconds=2)

        self.git_info = init_template_git_repo(self.repo_dir)
        self.git = LocalGitOps(self.repo_dir, self.clock)
        self.base_config: dict[str, Any] = {
            "owner": self.owner,
            "repos": [self.repo],
            "patrol": {"bell_reminder_minutes": 15},
        }
        if repos_config:
            self.base_config["repos_config"] = deepcopy(dict(repos_config))
        write_json(self.config_path, self.base_config)

        self.forge = FakeForge(self.store_path)
        self.forge.save()

        self.refs_by_role: dict[str, str] = {}
        self.steps: list[dict[str, Any]] = []
        self.timeline: list[dict[str, Any]] = []
        self.guards: list[dict[str, Any]] = []
        self.help_runs: list[dict[str, Any]] = []
        self.preferences_timeline: list[dict[str, Any]] = []
        self.opened_sessions: dict[str, dict[str, Any]] = {}
        self.follow_cursor_events: list[dict[str, Any]] = []
        self.follow_readonly_probes: list[dict[str, Any]] = []
        self.gitlab_api_trace: list[dict[str, Any]] = []
        self.gitlab_local_tests: list[dict[str, Any]] = []
        self.sim_user_merges: list[dict[str, Any]] = []
        self._input_seq = 0
        self._sync_host_sessions_file()

    def close(self) -> None:
        self._tmpdir.cleanup()

    def __enter__(self) -> SandboxHarness:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Paths, git helpers, and config helpers
    # ------------------------------------------------------------------

    def role_cwd(self, role_name: str) -> Path:
        return self.loop_home / "roles" / role_name

    def baseline_branch(self, role: str) -> str:
        ref = self.refs_by_role[role]
        return "loop/" + ref.replace("/", "+").replace("#", "-") + "-main"

    def write_input_file(self, name: str, content: str) -> Path:
        self._input_seq += 1
        path = self.inputs_dir / f"{self._input_seq:03d}_{name}"
        write_utf8_lf(path, content)
        return path

    def run_git(self, args: Sequence[str], *, cwd: Path | None = None) -> tuple[int, str, str]:
        return self.git.run_git(args, cwd=cwd)

    def refs_snapshot(self) -> dict[str, str]:
        return self.git.refs_snapshot()

    def ensure_baseline_branch(self, role: str) -> str:
        return self.git.ensure_branch(self.baseline_branch(role), "main")

    def make_branch_commit(
        self,
        branch: str,
        *,
        base_branch: str,
        rel_path: str,
        content: str,
        message: str,
    ) -> str:
        return self.git.make_branch_commit(
            branch, base_branch=base_branch, rel_path=rel_path, content=content, message=message
        )

    def git_merge_no_ff(self, target_branch: str, source_branch: str, message: str) -> tuple[str, list[str]]:
        return self.git.merge_no_ff(target_branch, source_branch, message)

    def write_preferences_yaml(
        self,
        yaml_text: str,
        *,
        event: str,
        contents: Mapping[str, Any],
    ) -> None:
        declared_at = self.clock.now_iso()
        self.clock.advance(seconds=1)
        write_utf8_lf(self.loop_home / "preferences.yaml", yaml_text)
        applied_at = self.clock.now_iso()
        self.preferences_timeline.append(
            {
                "event": event,
                "declared_at": declared_at,
                "at": applied_at,
                "contents": deepcopy(dict(contents)),
            }
        )
        self.clock.advance(seconds=1)

    def write_group_aliases(self, aliases: Mapping[str, str]) -> None:
        lines = ["aliases:"]
        for alias, chat_id in aliases.items():
            lines.append(f"  {alias}: {chat_id}")
        write_utf8_lf(self.loop_home / "group-aliases.yaml", "\n".join(lines) + "\n")

    def write_redact_yaml(self, terms: Sequence[str] = _SENSITIVE_TERMS_DEFAULT) -> None:
        lines = ["v: 1", "terms:"]
        for term in terms:
            lines.append(f'  - "{term}"')
        write_utf8_lf(self.loop_home / "redact.yaml", "\n".join(lines) + "\n")

    # ------------------------------------------------------------------
    # Store & HostSessionStore synchronization
    # ------------------------------------------------------------------

    def load_store(self) -> dict[str, Any]:
        return json.loads(self.store_path.read_text(encoding="utf-8"))

    def save_store(self, data: Mapping[str, Any]) -> None:
        write_json(self.store_path, dict(data))
        self.forge.reload()

    def set_next_issue_number(self, number: int) -> None:
        data = self.load_store()
        repo_obj = data.setdefault("repos", {}).setdefault(self.repo, {"next_issue_number": number, "issues": {}})
        repo_obj["next_issue_number"] = int(number)
        self.save_store(data)

    def get_issue(self, role: str) -> dict[str, Any]:
        self.forge.reload()
        return self.forge.get_issue(self.refs_by_role[role])

    def sync_host_sessions_file(self) -> None:
        self._sync_host_sessions_file()

    def _sync_host_sessions_file(self) -> None:
        self.forge.reload()
        sessions_raw = self.forge.data.get("sessions") or {}
        payload = {
            "v": 1,
            "trusted": True,
            "updated_at": self.clock.now_iso(),
            "max_age_seconds": 3600,
            "sessions": deepcopy(sessions_raw),
        }
        write_json(self.host_sessions_path, payload)

    def record_support_sessions_start(self) -> None:
        for sid, title in (
            ("support-partner", "Loop·搭档"),
            ("support-scheduler", "Loop·调度"),
            ("support-patrol", "Loop·巡检"),
            ("support-sim-user", "Loop·模拟用户"),
        ):
            self.timeline.append(
                {
                    "brief_key": None,
                    "session_id": sid,
                    "state": "running",
                    "title": title,
                    "observed_at": self.clock.now_iso(),
                }
            )
        self.clock.advance(seconds=1)

    def record_support_sessions_exit(self) -> None:
        for sid, title in (
            ("support-partner", "Loop·搭档"),
            ("support-scheduler", "Loop·调度"),
            ("support-patrol", "Loop·巡检"),
            ("support-sim-user", "Loop·模拟用户"),
        ):
            self.timeline.append(
                {
                    "brief_key": None,
                    "session_id": sid,
                    "state": "exited",
                    "exit_reason": "drill_finished",
                    "title": title,
                    "observed_at": self.clock.now_iso(),
                }
            )
        self.clock.advance(seconds=1)

    def _record_host_running(self, fq_brief: str, title: str, *, observed_at: str) -> None:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", fq_brief)
        entry = {
            "brief_key": fq_brief,
            "session_id": f"sess-{slug}",
            "state": "running",
            "title": title,
            "observed_at": observed_at,
        }
        self.opened_sessions[fq_brief] = entry
        self.timeline.append(dict(entry))
        self.forge.reload()
        self.forge.set_session(fq_brief, state="running", turns=1, context_pct=10, exit_reason=None)
        self._sync_host_sessions_file()

    def update_host_session(self, fq_brief: str, *, context_pct: int | None = None, turns: int | None = None) -> None:
        entry = dict(self.opened_sessions[fq_brief])
        entry["observed_at"] = self.clock.now_iso()
        entry["state"] = "running"
        updates: dict[str, Any] = {"state": "running"}
        if context_pct is not None:
            entry["context_pct"] = context_pct
            updates["context_pct"] = context_pct
        if turns is not None:
            entry["turns"] = turns
            updates["turns"] = turns
        self.timeline.append(entry)
        self.forge.reload()
        self.forge.set_session(fq_brief, **updates)
        self._sync_host_sessions_file()
        self.clock.advance(seconds=1)

    def exit_host_session(
        self,
        fq_brief: str,
        *,
        reason: str = "terminated_by_scheduler",
        turns: int = 2,
    ) -> dict[str, Any]:
        old = self.opened_sessions[fq_brief]
        entry = {
            **old,
            "observed_at": self.clock.now_iso(),
            "state": "exited",
            "exit_reason": reason,
            "turns": turns,
        }
        self.timeline.append(entry)
        self.forge.reload()
        self.forge.set_session(fq_brief, state="exited", exit_reason=reason, turns=turns)
        self._sync_host_sessions_file()
        self.clock.advance(seconds=1)
        return entry

    # ------------------------------------------------------------------
    # Core CLI execution and frame recording
    # ------------------------------------------------------------------

    def _effective_config(self) -> dict[str, Any]:
        cfg = deepcopy(self.base_config)
        env_map = {"XXN_LOOP_HOME": str(self.loop_home), "HOME": str(self.fake_home)}
        hydrate_runtime_config(
            cfg,
            config_explicit=True,
            config_path=self.config_path,
            cwd=self.loop_home,
            env=env_map,
        )
        return cfg

    def _write_log_line_count(self) -> int:
        if not self.write_log_path.is_file():
            return 0
        return len([ln for ln in self.write_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()])

    def _load_disk_intents(self) -> list[dict[str, Any]]:
        intents_dir = self.loop_home / "receipt-intents"
        if not intents_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for path in sorted(intents_dir.glob("*.json")):
            try:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    items.append(parsed)
            except (OSError, ValueError):
                continue
        return items

    def _comments_by_ref(self, snapshot: Mapping[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for repo_name, repo_obj in (snapshot.get("repos") or {}).items():
            for num_str, iss in (repo_obj.get("issues") or {}).items():
                ref = iss.get("ref") or f"{repo_name}#{num_str}"
                out[ref] = {str(c["id"]): c for c in iss.get("comments", []) if c.get("author") == self.owner}
        return out

    def run_step(
        self,
        sub_argv: Sequence[str],
        *,
        cwd: Path,
        extra_env: Mapping[str, str] | None = None,
        event: str | None = None,
        pre_tamper_snapshot: dict[str, Any] | None = None,
        post_hook: Callable[[int, str, str], dict[str, list[str]] | None] | None = None,
        expect_rc: int | None = 0,
    ) -> dict[str, Any]:
        """Run one real `loop` CLI command and append an audited frame to `steps.jsonl`."""
        self._sync_host_sessions_file()
        started_at = self.clock.now_iso()
        pre_store = self.load_store()
        pre_refs = self.refs_snapshot()
        pre_wl = self._write_log_line_count()
        eff_cfg = self._effective_config()

        cli_argv = ["--store", str(self.store_path), "--config", str(self.config_path), *sub_argv]
        env_merged = {"XXN_LOOP_HOST_SESSIONS": str(self.host_sessions_path)}
        if extra_env:
            env_merged.update(extra_env)

        rc, stdout, stderr = run_cli_isolated(
            cli_argv,
            cwd=cwd,
            loop_home=self.loop_home,
            fake_home=self.fake_home,
            clock=self.clock,
            extra_env=env_merged,
        )
        if expect_rc is not None and rc != expect_rc:
            raise RuntimeError(
                f"loop {' '.join(sub_argv)} exited rc={rc} (expected {expect_rc})\nSTDOUT: {stdout}\nSTDERR: {stderr}"
            )

        commit_parents: dict[str, list[str]] | None = None
        if post_hook is not None:
            commit_parents = post_hook(rc, stdout, stderr)

        self.forge.reload()
        post_store = self.load_store()
        post_refs = self.refs_snapshot()
        post_wl = self._write_log_line_count()
        observed_at = self.clock.now_iso()

        pre_comments = self._comments_by_ref(pre_store)
        post_comments = self._comments_by_ref(post_store)
        written_records: list[dict[str, Any]] = []
        for ref, after_map in post_comments.items():
            before_map = pre_comments.get(ref, {})
            for cid, comment in after_map.items():
                if cid in before_map:
                    continue
                rec = parse_comment_record(comment) or {}
                if rec.get("kind") == "ledger":
                    continue
                written_records.append(
                    {"issue": ref, "comment_id": int(cid), "record": rec, "author": comment.get("author", self.owner)}
                )

        frame: dict[str, Any] = {
            "seq": len(self.steps) + 1,
            "kind": "next" if (sub_argv and sub_argv[0] == "next") else "write",
            "started_at": started_at,
            "observed_at": observed_at,
            "argv": ["loop", *sub_argv],
            "cwd": str(cwd),
            "rc": rc,
            "stdout": stdout,
            "stderr": stderr,
            "effective_config": eff_cfg,
            "write_log_lines": post_wl,
            "log_delta": post_wl - pre_wl,
            "disk_intents": self._load_disk_intents(),
            "written_records": written_records,
            "pre_refs_snapshot": pre_refs,
            "refs_snapshot": post_refs,
            "pre_store_snapshot": pre_store,
            "post_store_snapshot": post_store,
        }
        if event:
            frame["event"] = event
        if pre_tamper_snapshot is not None:
            frame["pre_tamper_snapshot"] = pre_tamper_snapshot
        if commit_parents:
            frame["commit_parents"] = commit_parents

        self.steps.append(frame)
        self.clock.advance(seconds=1)
        return frame

    # ------------------------------------------------------------------
    # High-level Loop CLI operations
    # ------------------------------------------------------------------

    def new_issue(self, role: str, *, title: str, body: str, issue_number: int) -> str:
        self.set_next_issue_number(issue_number)
        md_file = self.write_input_file(f"{role}_new.md", body)
        frame = self.run_step(
            ["new", "--repo", self.repo, "--title", title, "--file", str(md_file), "--json"],
            cwd=self.role_cwd("搭档"),
        )
        out = json.loads(frame["stdout"])
        ref = str(out["issue"])
        self.refs_by_role[role] = ref
        return ref

    def record_plan(self, role: str, plan_fields: Mapping[str, Any], body: str = "写入推进路线") -> dict[str, Any]:
        fm_lines = ["---"]
        for k, v in plan_fields.items():
            fm_lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        fm_lines.extend(["---", "", body, ""])
        md_file = self.write_input_file(f"{role}_plan.md", "\n".join(fm_lines))

        def _ensure_base(rc: int, _stdout: str, _stderr: str) -> None:
            if rc == 0:
                self.ensure_baseline_branch(role)

        return self.run_step(
            ["record", "plan", "--issue", self.refs_by_role[role], "--file", str(md_file)],
            cwd=self.role_cwd("搭档"),
            post_hook=_ensure_base,
        )

    def record_run(self, role: str, state: str) -> dict[str, Any]:
        md_file = self.write_input_file(f"{role}_run_{state}.md", f"---\nstate: {state}\n---\n\n切换开关为 {state}\n")
        return self.run_step(
            ["record", "run", "--issue", self.refs_by_role[role], "--file", str(md_file)],
            cwd=self.role_cwd("搭档"),
        )

    def submit_design(self, role: str, content: str, *, origin: str = "用户") -> dict[str, Any]:
        md_file = self.write_input_file(f"{role}_design.md", content)
        return self.run_step(
            ["design", "--issue", self.refs_by_role[role], "--file", str(md_file), "--origin", origin, "--json"],
            cwd=self.role_cwd("搭档"),
        )

    def run_next(self, role: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        argv = ["next", "--json"]
        if role is not None:
            argv = ["next", "--issue", self.refs_by_role[role], "--json"]
        frame = self.run_step(argv, cwd=self.role_cwd("调度"))
        return frame, json.loads(frame["stdout"])

    def open_brief(self, role: str, action_key: str) -> dict[str, Any]:
        frame = self.run_step(["brief", "--action", action_key], cwd=self.role_cwd("调度"))
        out = json.loads(frame["stdout"])
        workdir = Path(str(out["workdir"]))
        workdir.mkdir(parents=True, exist_ok=True)
        fq_brief = str(out["fq_key"])
        self._record_host_running(fq_brief, str(out["title"]), observed_at=frame["observed_at"])
        return out

    def submit_receipt(
        self,
        role: str,
        brief_info: Mapping[str, Any],
        meta: Mapping[str, Any],
        body: str,
    ) -> dict[str, Any]:
        fm_lines = ["---"]
        for k, v in meta.items():
            fm_lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        fm_lines.extend(["---", "", body, ""])
        md_file = self.write_input_file(f"{role}_receipt.md", "\n".join(fm_lines))
        return self.run_step(
            ["receipt", "--brief", str(brief_info["fq_key"]), "--file", str(md_file)],
            cwd=Path(str(brief_info["workdir"])),
        )

    def submit_ruling(
        self,
        role: str,
        brief_info: Mapping[str, Any],
        meta: Mapping[str, Any],
        body: str,
    ) -> dict[str, Any]:
        fm_lines = ["---"]
        for k, v in meta.items():
            fm_lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        fm_lines.extend(["---", "", body, ""])
        md_file = self.write_input_file(f"{role}_ruling.md", "\n".join(fm_lines))
        return self.run_step(
            ["ruling", "--brief", str(brief_info["fq_key"]), "--file", str(md_file)],
            cwd=Path(str(brief_info["workdir"])),
        )

    def stop_session(
        self,
        role: str,
        action_key: str,
        fq_brief: str,
        *,
        already_exited: bool = False,
        turns: int = 2,
        exit_reason: str = "terminated_by_scheduler",
    ) -> dict[str, Any]:
        if not already_exited:
            self.exit_host_session(fq_brief, reason=exit_reason, turns=turns)
        return self.run_step(["stop", "--action", action_key], cwd=self.role_cwd("调度"))

    def record_ask(self, action_key: str) -> dict[str, Any]:
        return self.run_step(["record", "ask", "--action", action_key], cwd=self.role_cwd("调度"))

    def record_auto_confirm(self, action_key: str) -> dict[str, Any]:
        return self.run_step(["record", "confirm", "--action", action_key], cwd=self.role_cwd("调度"))

    def record_sim_confirm(
        self,
        role: str,
        ask_key: str,
        *,
        decision: str | None = "同意",
        choice: str | None = None,
        body: str = "模拟用户已确认",
        confirm_key: str | None = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {"refs": [ask_key]}
        if confirm_key is not None:
            meta["key"] = confirm_key
        if decision is not None:
            meta["decision"] = decision
        if choice is not None:
            meta["choice"] = choice
        fm_lines = ["---"]
        for k, v in meta.items():
            fm_lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        fm_lines.extend(["---", "", body, ""])
        md_file = self.write_input_file(f"{role}_confirm.md", "\n".join(fm_lines))
        scope = f"{self.loop_home}|{self.repo}"
        return self.run_step(
            ["record", "confirm", "--issue", self.refs_by_role[role], "--file", str(md_file)],
            cwd=self.role_cwd("搭档"),
            extra_env={"XXN_LOOP_DRILL_SCOPE": scope},
        )

    def record_bell(self, action_key: str) -> dict[str, Any]:
        return self.run_step(["record", "bell", "--action", action_key], cwd=self.role_cwd("调度"))

    def open_pr_for_unit(
        self,
        role: str,
        ua_key: str,
        *,
        pr_id: str,
        branch: str,
        rel_path: str,
        content: str,
        commit_msg: str,
        pipelines: list[Any] | None = None,
    ) -> dict[str, Any]:
        base = self.ensure_baseline_branch(role)
        head = self.make_branch_commit(branch, base_branch=base, rel_path=rel_path, content=content, message=commit_msg)
        self.forge.reload()
        self.forge.set_pr(
            self.refs_by_role[role],
            ua_key,
            pr_id=pr_id,
            head=head,
            repo=self.repo,
            branch=branch,
            base_branch=base,
            ci="pass",
            state="open",
        )
        if pipelines is not None:
            data = self.load_store()
            num = self.refs_by_role[role].rsplit("#", 1)[1]
            data["repos"][self.repo]["issues"][num]["prs"][ua_key]["pipelines"] = list(pipelines)
            self.save_store(data)
        self.forge.reload()
        return dict(self.forge.get_pr(self.refs_by_role[role], ua_key) or {})

    def merge_unit_pr(
        self,
        role: str,
        action_key: str,
        *,
        ua_key: str,
        branch: str,
        pipelines: list[Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        base = self.ensure_baseline_branch(role)
        ref = self.refs_by_role[role]
        num = ref.rsplit("#", 1)[1]
        merge_info: dict[str, Any] = {}

        def _after_merge(rc: int, stdout: str, _stderr: str) -> dict[str, list[str]] | None:
            if rc != 0:
                return None
            out = json.loads(stdout)
            if out.get("merged") is not True:
                return None
            oid, parents = self.git_merge_no_ff(base, branch, f"Merge {branch} into {base}")
            data = self.load_store()
            pr_entry = data["repos"][self.repo]["issues"][num]["prs"][ua_key]
            pr_entry["merge_commit_sha"] = oid
            pr_entry["parents"] = parents
            if pipelines is not None:
                pr_entry["pipelines"] = list(pipelines)
            # Sync aliases of same PR number inside issue prs map
            target_pr = pr_entry.get("pr")
            for other_k, other_v in data["repos"][self.repo]["issues"][num]["prs"].items():
                if other_k != ua_key and isinstance(other_v, dict) and other_v.get("pr") == target_pr:
                    other_v["merge_commit_sha"] = oid
                    other_v["parents"] = parents
                    if pipelines is not None:
                        other_v["pipelines"] = list(pipelines)
            self.save_store(data)
            merge_info.update(pr=str(target_pr), head=str(pr_entry["head"]), merge_commit_sha=oid, parents=parents)
            return {oid: parents}

        frame = self.run_step(
            ["merge", "--action", action_key],
            cwd=self.role_cwd("调度"),
            post_hook=_after_merge,
        )
        return frame, merge_info

    def run_patrol(
        self,
        role: str | None = None,
        *,
        event: str | None = None,
        pre_tamper_snapshot: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        argv = ["patrol", "--json"]
        if role is not None:
            argv = ["patrol", "--issue", self.refs_by_role[role], "--json"]
        frame = self.run_step(
            argv,
            cwd=self.role_cwd("巡检"),
            event=event,
            pre_tamper_snapshot=pre_tamper_snapshot,
        )
        return frame, json.loads(frame["stdout"])

    def run_sync(self, role: str) -> tuple[dict[str, Any], dict[str, Any]]:
        frame = self.run_step(["sync", "--issue", self.refs_by_role[role], "--json"], cwd=self.role_cwd("搭档"))
        return frame, json.loads(frame["stdout"])

    def run_void(self, role: str, comment_id: int, reason: str) -> dict[str, Any]:
        return self.run_step(
            ["void", "--issue", self.refs_by_role[role], "--comment", str(comment_id), "--reason", reason],
            cwd=self.role_cwd("搭档"),
        )

    def run_close_record(self, role: str, *, result: str, reason: str) -> dict[str, Any]:
        return self.run_step(
            ["close", "--issue", self.refs_by_role[role], "--result", result, "--reason", reason],
            cwd=self.role_cwd("搭档"),
        )

    def run_close_step(self, action_key: str) -> dict[str, Any]:
        return self.run_step(["close", "--action", action_key], cwd=self.role_cwd("调度"))
