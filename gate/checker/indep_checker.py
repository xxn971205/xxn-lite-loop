"""Independent R5 invariant audit; only forge data and command IO are used."""
from __future__ import annotations
import hashlib
import json
import ntpath
import os
import posixpath
import re
import shlex
import stat
import subprocess
import sys
from collections import Counter
from datetime import datetime
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from urllib.parse import urlsplit

if sys.platform == "darwin":
    import fcntl
    _DARWIN_F_GETPATH = getattr(fcntl, "F_GETPATH", 50)
else:
    fcntl = None
    _DARWIN_F_GETPATH = 50

__all__ = ["CheckerViolation", "check_after_next", "check_after_write", "check_final_state"]

class CheckerViolation(Exception):
    def __init__(self, code, step, detail):
        self.code, self.step, self.detail = code, step, detail
        super().__init__(f"{code} at {step}: {detail}")

_FQ = re.compile(r"^[^\s:#]+#\d+:.+$", re.S)
_BLOCK = re.compile(r"<!--\s*loop:v1\s*(.*?)-->", re.S)
_UNIT_ATTEMPT = re.compile(r"^(.*)#(\d+)$")
_CLAIM_KEY = re.compile(r"claim:(.+)#([1-9][0-9]*):([1-9][0-9]*)")
_MAINLINE_ASK = re.compile(r"ask:合并主分支:(?:(5#\d+)(?::p(\d+):r([1-9]\d*))?|mainline:p(\d+):r([1-9]\d*))")
_FULL_SHA = re.compile(r"[0-9a-fA-F]{40}")
_MAIN = {"阶段", "修复", "裁决", "复盘"}
_UNIT_ROLES = _MAIN | {"跟进"}
_UNIT_WRITES = {"receipt", "ruling", "review", "problem", "ask", "design", "follow"}
_RECONCILE_MISMATCH_PREFIX = "reconcile-mismatch:"
_WRITERS = {
 "intake":{"搭档"}, "design":{"搭档","阶段"}, "plan":{"搭档"}, "run":{"搭档"},
 "brief":{"调度"}, "receipt":{"阶段","修复","复盘"}, "review":{"阶段","修复"},
 "problem":{"阶段","搭档"}, "ruling":{"裁决"}, "ask":{"调度","搭档"},
 "confirm":{"用户","模拟用户","偏好"}, "follow":{"搭档","调度","跟进"},
 "patrol":{"巡检"}, "bell":{"调度"}, "merge":{"调度"},
 "stopped":{"调度"}, "void":{"搭档"},
 "close":{"搭档","调度"}, "ledger":{"脚本"}}

def _fail(code, step, detail):
    raise CheckerViolation(code, step, detail)

def _local(value, issue):
    if isinstance(value, str) and value.startswith(issue+":"):
        return value[len(issue)+1:]
    return value

def _same_ref(value, local_key, issue):
    return isinstance(value,str) and _local(value,issue)==local_key

def _refs(rec):
    return rec.get("refs",[]) if isinstance(rec.get("refs",[]),list) else []

_DELIVERY_SUBSTAGE_RE = re.compile(r"3\.[1-9]\d*\Z")
_FIX_BATCH_RE = re.compile(r"3\.修-B[1-9]\d*\Z")
_STAGE_SUBSTAGE_MODEL_MAP = {
    "1": "intake",
    "2": "planning",
    "4": "verification",
    "5": "release",
}
_NON_STAGE_ROLE_MODEL_MAP = {
    "修复": "fix",
    "裁决": "ruling",
    "跟进": "follow",
    "复盘": "retro",
}
_MODEL_CANDIDATE_KEYS = frozenset({"model", "use"})
_FAKE_OPEN_MODEL_RE = re.compile(r"default-(?:stage|fix|ruling|follow|retro)-model\Z")
_FAKE_WAKEUP_MODELS = frozenset({"default-scheduler-model", "default-patrol-model"})

def _valid_unit(unit):
    return (isinstance(unit, str) and bool(unit) and not re.search(r'[/+\\*?"<>|]', unit) and
            (":" not in unit or unit.startswith("裁决:")))

def _valid_open_unit(unit):
    if not isinstance(unit, str) or not unit or "\n" in unit or "\r" in unit:
        return False
    if unit in _STAGE_SUBSTAGE_MODEL_MAP or unit in {"6", "跟进"}:
        return True
    if _DELIVERY_SUBSTAGE_RE.fullmatch(unit) or _FIX_BATCH_RE.fullmatch(unit):
        return True
    return unit.startswith("裁决:") and len(unit) > len("裁决:") and _valid_unit(unit)

def _stage_substage_model_key(unit):
    if not isinstance(unit, str):
        return None
    if unit in _STAGE_SUBSTAGE_MODEL_MAP:
        return _STAGE_SUBSTAGE_MODEL_MAP[unit]
    if _DELIVERY_SUBSTAGE_RE.fullmatch(unit):
        return "delivery"
    return None

def _resolve_model_slot_spec(raw):
    if raw is None:
        return None, None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return (cleaned, None) if cleaned else (None, None)
    if isinstance(raw, (list, tuple)):
        if not raw:
            return None, None
        items = []
        seen = set()
        for entry in raw:
            if isinstance(entry, str):
                model = entry.strip()
                if not model or model in seen:
                    return None, None
                seen.add(model)
                items.append({"model": model})
            elif isinstance(entry, dict):
                if (any(not isinstance(k, str) for k in entry) or
                        not set(entry).issubset(_MODEL_CANDIDATE_KEYS) or
                        "model" not in entry):
                    return None, None
                raw_model = entry["model"]
                if not isinstance(raw_model, str) or not raw_model.strip():
                    return None, None
                model = raw_model.strip()
                if model in seen:
                    return None, None
                item = {"model": model}
                if "use" in entry and entry["use"] is not None:
                    raw_use = entry["use"]
                    if not isinstance(raw_use, str) or not raw_use.strip():
                        return None, None
                    item["use"] = raw_use.strip()
                seen.add(model)
                items.append(item)
            else:
                return None, None
        return items[0]["model"], items
    return None, None

def _expected_open_model_spec(models_cfg, role, unit):
    if role == "阶段":
        sub_key = _stage_substage_model_key(unit)
        if sub_key is not None:
            sub_model, sub_cands = _resolve_model_slot_spec(models_cfg.get(sub_key))
            if sub_model is not None:
                return sub_model, sub_cands
        return _resolve_model_slot_spec(models_cfg.get("stage"))
    role_key = _NON_STAGE_ROLE_MODEL_MAP.get(role)
    if not role_key:
        return None, None
    return _resolve_model_slot_spec(models_cfg.get(role_key))

def _validate_model_candidates_payload(raw, primary_model, label, step):
    if not isinstance(raw, list) or not raw:
        _fail("I5", step, f"{label}.model_candidates 必须为非空列表")
    seen = set()
    for entry in raw:
        if (not isinstance(entry, dict) or
                any(not isinstance(k, str) for k in entry) or
                not set(entry).issubset(_MODEL_CANDIDATE_KEYS) or
                "model" not in entry):
            _fail("I5", step, f"{label}.model_candidates 项结构无效: {entry!r}")
        model = entry["model"]
        if not isinstance(model, str) or not model.strip() or model != model.strip() or model in seen:
            _fail("I5", step, f"{label}.model_candidates.model 无效或重复: {model!r}")
        if "use" in entry:
            use = entry["use"]
            if not isinstance(use, str) or not use.strip() or use != use.strip():
                _fail("I5", step, f"{label}.model_candidates.use 无效: {use!r}")
        seen.add(model)
    if raw[0]["model"] != primary_model:
        _fail("I5", step, f"{label}.model ({primary_model!r}) 必须与 model_candidates 首项一致 ({raw[0]['model']!r})")

def _valid_pid(pid):
    return isinstance(pid, str) and bool(re.fullmatch(r"[A-Za-z0-9._-]+", pid))

def _unit_role(unit):
    if unit=="跟进": return "跟进"
    if unit=="6": return "复盘"
    if unit.startswith("裁决:"): return "裁决"
    if unit.startswith("3.修-"): return "修复"
    return "阶段"

def _is_delivery_pr_unit(unit):
    return isinstance(unit, str) and bool(
        re.fullmatch(r"3\.\d+", unit) or re.fullmatch(r"3\.修-B\d+", unit)
    )

def _receipt_delivery_pr(receipt):
    if not isinstance(receipt, dict):
        return None
    dp = receipt.get("delivery_pr")
    if not isinstance(dp, dict):
        return None
    pr = dp.get("pr")
    head = dp.get("head")
    if not isinstance(pr, str) or not pr.strip() or not isinstance(head, str) or not head.strip():
        return None
    return pr, head

def _session_delivery_receipt(session):
    if session and not session.late_delivery and session.delivery and session.delivery.get("kind") == "receipt":
        return session.delivery
    return None

def _is_merge_failure_action(action):
    then = str(action.get("then") or "")
    return "记合并失败" in then or "记录合并失败" in then

def _unit_attempt(rec):
    stage, attempt = str(rec.get("stage") or ""), rec.get("attempt")
    if stage and attempt is not None:
        try: return stage,int(attempt)
        except (ValueError,TypeError): pass
    key = str(rec.get("key") or "")
    m = _UNIT_ATTEMPT.fullmatch(key[6:]) if key.startswith("brief:") else None
    return (m.group(1),int(m.group(2))) if m else (stage,0)

def _completing(rec):
    return rec.get("status") == "完成" or (rec.get("status") == "待确认" and rec.get("after_confirm") == "完成")


def _valid_receipt_checks(rec, brief):
    checks = rec.get("checks")
    if not isinstance(checks, list) or not checks or not all(isinstance(c, dict) for c in checks):
        return False
    expected = {str(x.get("id", f"C{i}")) if isinstance(x, dict) else f"C{i}"
                for i, x in enumerate(brief.get("done_when") or [], 1)}
    if not expected.issubset({str(c.get("id")) for c in checks}):
        return False
    if not _completing(rec):
        return True
    if rec.get("stage") != "4" or rec.get("result") != "有问题":
        return all(c.get("ok") is True for c in checks)
    for check in checks:
        evidence = check.get("evidence")
        if not check.get("id") or type(check.get("ok")) is not bool or not isinstance(evidence, str):
            return False
        plain = re.sub(r"[*_`~]", "", evidence.lstrip("> *-+•·\t\r\n")).strip()
        if not plain or re.fullmatch(
            r"tbd|todo|待补充|待定|待完善|待填写|暂无|none|n/a|na|\.{2,}|…+|-+|/+|<[^>]+>", plain, re.I
        ):
            return False
    return True


def _valid_delivery_record(rec,brief):
    unit,attempt=_unit_attempt(rec)
    role=brief.get("session") or _unit_role(unit)
    kind=rec.get("kind")
    if "late" in rec and not isinstance(rec["late"],bool): return False
    if _unit_attempt(brief)!=(unit,attempt) or rec.get("by")!=role or rec.get("key")!=f"{kind}:{unit}#{attempt}":
        return False
    if kind=="ruling":
        return role=="裁决" and rec.get("outcome") in {"返工","放行","改计划","问题分诊","重开跟进","超出授权"}
    if role not in {"阶段","修复","复盘"} or rec.get("status") not in {"完成","卡住","待确认"}:
        return False
    if not _valid_receipt_checks(rec, brief): return False
    return not (unit=="4" and _completing(rec) and rec.get("result") not in {"通过","有问题"})

def _parse_data(store):
    if hasattr(store,"data"):
        path=getattr(store,"path",None)
        if path is not None and Path(path).exists():
            return json.loads(Path(path).read_text(encoding="utf-8"))
        return store.data
    if isinstance(store,dict): return store
    return json.loads(Path(store).read_text(encoding="utf-8"))

def _issues(store, owner, issue_filter=None, *, config, step):
    wanted = {issue_filter} if isinstance(issue_filter,str) and issue_filter else set(issue_filter) if issue_filter else None
    result=[]
    projects = config.get("_store_repos")
    if projects is None:
        projects = _parse_data(store).get("repos", {})
    for repo_name,repo in projects.items():
        login = _resolve_repo_owner(config, repo_name, owner)
        for number,issue in repo.get("issues",{}).items():
            ref=issue.get("ref") or f"{repo_name}#{number}"
            owners=issue.get("assignees")
            if not isinstance(owners,list): owners=[issue.get("assignee")]
            if "loop" not in issue.get("labels", []) or (wanted is not None and ref not in wanted):
                continue
            if login is None:
                _fail("I5", step, f"{ref} 未配置本平台和主机的负责人")
            if login in owners:
                result.append((ref, issue, login))
    return result

def _host_sessions(store):
    data=store.data if isinstance(getattr(store,"data",None),dict) else _parse_data(store)
    if data.get("host_unavailable") is True:
        return None
    sessions = data.get("sessions")
    return sessions if isinstance(sessions, dict) else None

def _has_host_sessions(store):
    return _host_sessions(store) is not None

class _Issue:
    def __init__(self, issue_ref, issue, owner, _history_cache=None, exclude_comment_ids=None,
                 inflight_cids=None, write_log_entries=None, *, allow_unlogged_duplicates=False, config=None):
        self.config = config or {}
        self.ref,self.issue,self.owner=issue_ref,issue,owner
        self._history_cache={} if _history_cache is None else _history_cache
        self._write_log_entries=None if write_log_entries is None else list(write_log_entries)
        self._allow_unlogged_duplicates=allow_unlogged_duplicates
        exclude_ids=frozenset(int(x) for x in exclude_comment_ids or ())
        self._excluded_comment_ids=exclude_ids
        inflight_ids={int(x) for x in inflight_cids} if inflight_cids else set()
        raw_comments_by_cid={}
        raw,malformed=[],[]
        for comment in issue.get("comments",[]):
            cid=comment.get("id")
            if cid is not None and not isinstance(cid,bool):
                try:
                    cid_int=int(cid)
                    if cid_int not in exclude_ids:
                        raw_comments_by_cid[cid_int]=comment
                except (ValueError,TypeError):
                    pass
            if int(comment.get("id",0)) in exclude_ids: continue
            if comment.get("author")!=owner: continue
            body=comment.get("body","")
            if not isinstance(body,str) or "loop:v1" not in body: continue
            m=_BLOCK.search(body)
            try:
                rec=json.loads(m.group(1)) if m else None
                if not isinstance(rec,dict) or (rec.get("v")!=1 and rec.get("kind")!="claim"):
                    raise ValueError()
            except (ValueError,TypeError):
                malformed.append(int(comment.get("id",0))); continue
            rec=dict(rec); rec["_id"]=int(comment.get("id",0)); raw.append(rec)
        self.raw_records=sorted(raw,key=lambda r:r["_id"])
        voids=_effective_voids(self.raw_records)
        self.corrupt=[n for n in malformed if str(n) not in voids]
        issue_logs=[e for e in self._write_log_entries or () if _log_issue(e)==self.ref]
        self.takeover_pending=(self._write_log_entries is not None and
            "loop:已结束" not in self.issue.get("labels",[]) and
            not any(e.get("takeover_void") is not True for e in issue_logs) and
            bool(malformed or any(r.get("kind")!="ledger" for r in raw)))
        has_issue_log=bool(issue_logs)
        if has_issue_log:
            for bad_cid in sorted(_invalid_logged_cids(self.ref,self.issue,self.owner,raw_comments_by_cid,voids,self._write_log_entries,exclude_ids)):
                if bad_cid not in self.corrupt:
                    self.corrupt.append(bad_cid)
        verified_dups=_verified_duplicate_cids(
            self.ref,self.issue,self.raw_records,voids,self._write_log_entries,owner=self.owner,
            allow_unlogged=allow_unlogged_duplicates,
        ) if has_issue_log else set()
        self.records=[]; self.observed={}; seen=set(); briefs={}; frozen={}
        for rec in sorted(raw,key=lambda r:r["_id"]):
            if str(rec["_id"]) in voids: continue
            key,kind,role=rec.get("key"),rec.get("kind"),rec.get("by")
            if kind=="ledger": continue
            if kind=="claim":
                if isinstance(key,str):
                    self.observed.setdefault(key,[]).append(rec)
                continue
            invalid=(not isinstance(key,str) or not key or role not in _WRITERS.get(kind,set()) or
                     (kind=="design" and role=="阶段" and str(rec.get("stage")) not in {"1","2"}) or
                     (kind=="problem" and role=="阶段" and str(rec.get("stage"))!="4") or
                     (kind=="problem" and role=="搭档" and
                      (rec.get("triage")!="修" or rec.get("state")!="待修")))
            if isinstance(key,str): self.observed.setdefault(key,[]).append(rec)
            if rec["_id"] in verified_dups and not invalid:
                continue
            unit,attempt=_unit_attempt(rec)
            if kind=="stopped":
                brief=f"brief:{unit}#{attempt}"
                invalid = invalid or (not unit or not attempt or key!="stopped:"+brief or
                    rec.get("brief")!=brief or not isinstance(rec.get("reason"),str) or
                    not rec["reason"].strip() or brief not in briefs or
                    ("host_verified" in rec and rec["host_verified"] is not False) or
                    bool(set(rec)-{"v","kind","key","by","stage","attempt","refs","at","brief","reason","host_verified","_id"}))
            if kind=="bell" and isinstance(key,str) and key.startswith("bell:stop-fail:"):
                action=f"stop-fail:{self.ref}:{unit}#{attempt}"
                brief=f"brief:{unit}#{attempt}"
                invalid = invalid or (not unit or not attempt or key!="bell:"+action or
                    rec.get("to")!="搭档" or rec.get("for")!=action or brief not in briefs or
                    not any(_same_ref(ref,brief,self.ref) for ref in _refs(rec)))
            if (role in _UNIT_ROLES and unit and attempt and
                (unit,attempt) in frozen):
                invalid=True
            if (has_issue_log and role in _UNIT_ROLES and isinstance(key,str) and key in seen and
                rec["_id"] not in inflight_ids):
                invalid=True
            if unit and not _valid_unit(unit): invalid=True
            if kind=="problem" and not _valid_pid(rec.get("pid")): invalid=True
            if _repair_fields_error(rec) is not None: invalid=True
            if invalid: self.corrupt.append(rec["_id"]); continue
            if key not in seen:
                self.records.append(rec); seen.add(key)
                if kind=="brief": briefs[key]=rec
                if kind=="stopped" or (kind in {"receipt","ruling"} and role in _UNIT_ROLES):
                    frozen[(unit,attempt)]=rec
        self.by_key={r["key"]:r for r in self.records}
        bad_refs=set()
        for rec in self.records:
            if rec.get("by") not in {"阶段","修复","裁决","跟进","复盘"}: continue
            refs=_refs(rec)+([rec["brief"]] if isinstance(rec.get("brief"),str) else [])
            for ref in refs:
                key=_local(ref,self.ref)
                if isinstance(key,str) and _FQ.fullmatch(key) and ":brief:" in key:
                    self.corrupt.append(rec["_id"]); bad_refs.add(rec["_id"])
                elif isinstance(key,str) and key.startswith("brief:"):
                    brief=self.by_key.get(key)
                    if not brief or _unit_attempt(brief)!=_unit_attempt(rec):
                        self.corrupt.append(rec["_id"]); bad_refs.add(rec["_id"])
            if rec.get("kind") in {"receipt","ruling"}:
                unit,attempt=_unit_attempt(rec)
                brief=self.by_key.get(f"brief:{unit}#{attempt}")
                if not brief or not _valid_delivery_record(rec,brief):
                    self.corrupt.append(rec["_id"]); bad_refs.add(rec["_id"])
            if rec.get("kind") in {"design","review","problem"} and rec.get("by") in {"阶段","修复"}:
                unit,attempt=_unit_attempt(rec)
                receipt=self.by_key.get(f"receipt:{unit}#{attempt}")
                has_brief_ref=any(_same_ref(ref,f"brief:{unit}#{attempt}",self.ref) for ref in _refs(rec))
                if rec["_id"] in inflight_ids and (not receipt or receipt["_id"]<=rec["_id"]) and has_brief_ref:
                    bad_refs.add(rec["_id"])
                elif not receipt or receipt["_id"]<=rec["_id"] or not has_brief_ref:
                    self.corrupt.append(rec["_id"]); bad_refs.add(rec["_id"])
        self.records=[r for r in self.records if r["_id"] not in bad_refs]
        self.by_key={r["key"]:r for r in self.records}
        _fold_claims(self, voids)
        self.has_intake=bool(self.records_of("intake"))
        self.briefs=[r for r in self.records if r["kind"]=="brief"]
        self.sessions=[_Session(self,r) for r in self.briefs]
        for session in self.sessions:
            rec = session.delivery
            if (session.unit == "4" and rec and _completing(rec) and rec.get("result") == "有问题"
                    and rec.get("late") is not True
                    and any(c["ok"] is False for c in rec["checks"])):
                submitted = self.at_submission(rec)
                if rec["_id"] in submitted.corrupt or not _pending(_problem_snapshot(submitted, rec["_id"])[0]):
                    self.corrupt.append(rec["_id"])

    def at_submission(self, rec):
        cid = rec["_id"]
        if any(r.get("kind") == "void" and r["_id"] > cid for r in self.raw_records):
            return self.before(cid + 1)
        return self

    def project(self, repo):
        return self.config.get("_projects", {}).get(repo.casefold(), {})

    def records_of(self,kind,until=None):
        return [r for r in self.records if r["kind"]==kind and (until is None or r["_id"]<=until)]
    def record(self,key):
        return self.by_key.get(_local(key,self.ref)) if isinstance(key,str) else None
    def confirm_for(self,ask_key,until=None):
        for c in reversed(self.records_of("confirm",until)):
            if c.get("key")=="confirm:"+_local(ask_key,self.ref) or any(_same_ref(x,_local(ask_key,self.ref),self.ref) for x in _refs(c)):
                return c
        return None
    def effective_plan(self,until=None):
        return self.effective_plan_tier(until)[0]
    def effective_plan_tier(self,until=None):
        plans=self._approved_plans(until)
        return plans[-1][1:] if plans else (None,"定型")
    def _approved_plans(self,until):
        plans=[]; tier="定型"
        for p in self.records_of("plan",until):
            refs=[x for x in _refs(p) if isinstance(x,str) and _local(x,self.ref).startswith("ask:")]
            answers=[self.confirm_for(x,until) for x in refs]
            relevant=[(ref,a) for ref,a in zip(refs,answers) if not _local(ref,self.ref).startswith("ask:降档:")]
            if any(not a or a.get("choice") not in {"改计划","按裁决改计划","回需求规划"} for _,a in relevant): continue
            redesign=any(a and a.get("choice")=="回需求规划" for _,a in relevant) or any(
                _local(ref,self.ref).startswith("ask:改设计:") for ref,_ in relevant)
            ids=[str(x.get("id")) for x in p.get("stages",[]) if isinstance(x,dict)]
            if redesign and (not {"2","4"}.issubset({str(x) for x in p.get("redo",[])}) or
                             "2" not in ids or "4" not in ids or ids.index("2")>ids.index("4")): continue
            if not _tier_plan_allowed(self,tier if plans else None,p,until): continue
            if p.get("tier") is not None: tier=p["tier"]
            activated=max([p["_id"]]+[a["_id"] for a in answers if a])
            plans.append((activated,p,tier))
        return plans
    def cutoff(self,unit,until=None):
        stage=str(unit)
        return max(
            (activated for activated,p,_ in self._approved_plans(until)
             if stage in {str(v) for v in p.get("redo",[])}),
            default=0,
        )
    def session_for(self,unit,attempt):
        return next((s for s in self.sessions if s.unit==unit and s.attempt==attempt),None)

    def before(self,comment_id,exclude_comment_ids=None):
        inherited=frozenset(cid for cid in self._excluded_comment_ids if cid<comment_id)
        exclude=inherited.union(int(x) for x in exclude_comment_ids or ())
        cache_key=(comment_id,exclude)
        if cache_key not in self._history_cache:
            issue=dict(self.issue)
            issue["comments"]=[c for c in self.issue.get("comments",[])
                               if int(c.get("id",0))<comment_id and int(c.get("id",0)) not in exclude]
            # Current external state and future platform merges are not historical evidence.
            issue["state"]="open"
            issue["prs"]={key:dict(pr) if isinstance(pr,dict) else pr for key,pr in self.issue.get("prs",{}).items()}
            issue["merged_prs"]={}
            for key,info in self.issue.get("merged_prs",{}).items():
                if isinstance(info,dict) and isinstance(info.get("after_comment_id"),int) and info["after_comment_id"]>=comment_id:
                    if isinstance(issue["prs"].get(key),dict):
                        issue["prs"][key].update(state="open",merged=False)
                else:
                    issue["merged_prs"][key]=info
            evidence = self.issue.get("mainline_evidence")
            if isinstance(evidence, dict):
                issue["mainline_evidence"] = {
                    repo: _historical_mainline_evidence(item, comment_id) for repo, item in evidence.items()
                }
            self._history_cache[cache_key]=_Issue(
                self.ref,issue,self.owner,self._history_cache,exclude_comment_ids=exclude,
                write_log_entries=self._write_log_entries,
                allow_unlogged_duplicates=self._allow_unlogged_duplicates, config=self.config,
            )
        return self._history_cache[cache_key]

def _tier_plan_allowed(state,prev_tier,plan,until=None):
    levels={"直行":0,"定型":1,"实证":2}
    tier=plan.get("tier")
    if tier is None: return True
    if not isinstance(tier,str) or tier not in levels: return False
    if prev_tier is None or levels[tier]>=levels[prev_tier]: return True
    for ref in _refs(plan):
        ask=state.record(ref)
        if not ask or not str(ask.get("key","")).startswith(f"ask:降档:{tier}:"): continue
        answer=state.confirm_for(ask["key"],until)
        if answer and (answer.get("choice")=="同意降档" or answer.get("decision")=="同意"):
            return True
    return False

def _delivery_pre_state(state,session,delivery_id):
    delivery_kind="ruling" if session.role=="裁决" else "receipt"
    delivery_key=f"{delivery_kind}:{session.unit}#{session.attempt}"
    bundle={r["_id"] for r in state.raw_records if session.brief["_id"]<r["_id"]<delivery_id
            and ((r.get("kind") in {"design","review","problem"} and r.get("by")==session.role
                  and _unit_attempt(r)==(session.unit,session.attempt))
                 or (r.get("kind")==delivery_kind and r.get("key")==delivery_key and r.get("by")==session.role))}
    return state.before(delivery_id,exclude_comment_ids=bundle)

def _late_at(state,session,rec):
    if rec.get("late") is True: return True
    pre_state=_delivery_pre_state(state,session,rec["_id"])
    pre_session=pre_state.session_for(session.unit,session.attempt)
    return bool(pre_session and _exit_reason(pre_state,pre_session))

class _Session:
    def __init__(self,state,brief):
        self.state,self.brief=state,brief
        self.unit,self.attempt=_unit_attempt(brief)
        self.key=brief["key"]; self.role=brief.get("session") or _unit_role(self.unit)
        self.end=None; self.stop=None; self.delivery=None
        for rec in state.records:
            if rec["_id"]<=brief["_id"]: continue
            kind=rec["kind"]
            if _unit_attempt(rec)!=(self.unit,self.attempt): continue
            if kind=="stopped" and rec.get("key")=="stopped:"+self.key:
                self.stop=rec
                if self.end is None: self.end=rec
                continue
            delivery="ruling" if self.role=="裁决" else "receipt"
            if (self.role!="跟进" and kind==delivery and rec.get("by")==self.role and
                rec.get("key")==f"{delivery}:{self.unit}#{self.attempt}"):
                self.delivery=rec
                if self.end is None: self.end=rec

    @cached_property
    def late_delivery(self):
        return self.delivery is not None and _late_at(self.state, self, self.delivery)

    @property
    def running(self): return self.stop is None
    @property
    def delivered(self): return self.delivery is not None

def _trigger(state,ruling_unit):
    if not str(ruling_unit).startswith("裁决:"): return None,None
    tail=ruling_unit[len("裁决:"):]
    if tail.startswith("认不出:"): return "unknown",None
    target=state.record(tail); pid=None
    if target is None:
        base,sep,last=tail.rpartition(":")
        if sep and _valid_pid(last): target,pid=state.record(base),last
    if target is None: return None,None
    kind=target.get("kind")
    if kind=="problem": return "problem",target.get("pid")
    if kind=="receipt" and pid: return "problem",pid
    if kind=="merge": return "merge",target
    if kind=="patrol":
        brief=state.record(target.get("target"))
        if brief and _unit_attempt(brief)[0]=="跟进": return "follow",target
    return "unit",target

def _target_attempt(state,target):
    if not isinstance(target,dict): return "",0
    if target.get("kind")=="patrol":
        brief=state.record(target.get("target"))
        return _unit_attempt(brief) if brief else ("",0)
    if target.get("kind")=="merge": return str(target.get("unit") or target.get("stage") or ""),int(target.get("attempt") or 0)
    return _unit_attempt(target)

def _review_hits_limit(review, limit):
    if isinstance(limit, bool) or limit is None:
        return False
    raw_round = review.get("round", 0)
    if type(raw_round) is not int:
        return False
    try:
        limit_no = int(limit)
    except (ValueError, TypeError):
        return False
    if limit_no <= 0:
        return False
    raw_blocking = review.get("blocking")
    if isinstance(raw_blocking, bool):
        blocking = 1
    else:
        try:
            blocking = int(raw_blocking or 0)
        except (ValueError, TypeError):
            blocking = 1
    passed = review.get("pass") is True and blocking == 0
    return raw_round > limit_no or (raw_round == limit_no and not passed)

def _review_locked(state,unit,attempt,until=None):
    session=state.session_for(unit,attempt)
    if session and session.late_delivery: return None
    delivery_id=session.delivery["_id"] if session and session.delivery else None
    anchor_until=delivery_id if delivery_id is not None and (until is None or delivery_id<=until) else until
    anchor_plan=state.effective_plan(anchor_until)
    anchor_limit=anchor_plan.get("review_limit") if anchor_plan else None
    for r in state.records_of("review",until):
        if _unit_attempt(r)!=(unit,attempt): continue
        write_plan=state.effective_plan(r.get("_id"))
        write_limit=write_plan.get("review_limit") if write_plan else None
        if _review_hits_limit(r,write_limit) or _review_hits_limit(r,anchor_limit):
            return r
    return None

def _raw_target_attempt(state,target):
    if not isinstance(target,dict):
        return None
    if target.get("kind")=="patrol":
        brief=state.record(target.get("target"))
        return brief.get("attempt") if isinstance(brief,dict) else None
    return target.get("attempt")

def _locked_ruling_outcomes(state,unit,attempt,until=None,*,raw_attempt=None):
    if unit=="5":
        return {"超出授权"}
    if _review_locked(state,unit,attempt,until):
        strict_first=(type(attempt) is int and attempt==1 and
                      (raw_attempt is None or (type(raw_attempt) is int and raw_attempt==1)))
        return {"返工","超出授权"} if strict_first else {"超出授权"}
    return None

def _policy_trigger(state, ruling_unit):
    kind, target = _trigger(state, ruling_unit)
    if kind in ("unknown", "problem", "follow") or not str(ruling_unit).startswith("裁决:"):
        return kind, target, "", 0
    trigger = ruling_unit.removeprefix("裁决:")
    for pattern, category in ((r"receipt:(.+)#(\d+)", "unit"), (r"review:(.+)#(\d+)-r\d+", "unit"),
                              (r"merge:(.+)#(\d+):失败", "merge")):
        match = re.fullmatch(pattern, trigger)
        if match:
            return category, target, match[1], int(match[2])
    if target and target.get("kind") == "patrol":
        match = re.fullmatch(r"brief:(.+)#(\d+)", str(target.get("target") or ""))
        if match:
            return "follow" if match[1] == "跟进" else kind, target, match[1], int(match[2])
        return kind, target, *_unit_attempt(target)
    return kind, target, *_target_attempt(state, target)

def _ruling_premise(state, unit, until):
    plans = sorted(state._approved_plans(until), key=lambda item: item[0])
    plan = plans[-1][1] if plans else {}
    tier = next((p["tier"] for _, p, _ in reversed(plans) if p.get("tier") is not None), "定型")
    stage = "4" if _FIX_BATCH_RE.fullmatch(unit) else unit
    redo = max((cid for cid, p, _ in plans if stage in (p.get("redo") or [])), default=0)
    signature = (redo, tier, plan.get("stages") or [], plan.get("gates") or {}, plan.get("confirm") or {},
                 plan.get("review_limit"), plan.get("prod_verify", False), plan.get("mainline_merge", False))
    designs, confirmed, _ = _design_state_detail(state, until, ruling_plans=plans)
    if confirmed:
        return signature, (confirmed.get("需求设计"), confirmed.get("测试期望"))
    if unit == "2" and designs:
        latest = designs[-1]
        return signature, (latest.get("design_hash") or latest.get("hash"), latest.get("te_hash") or latest.get("hash"))
    return signature, None

def _repeated_ruling(state, unit, attempt, until):
    if attempt < 2:
        return False
    stage = "4" if _FIX_BATCH_RE.fullmatch(unit) else unit
    cutoff = state.cutoff(stage, until)
    previous = cutoff
    for session in state.sessions:
        if session.role != "裁决" or not session.delivery:
            continue
        cid = session.delivery["_id"]
        if cid <= previous or (until is not None and cid > until):
            continue
        kind, _, parent, number = _policy_trigger(state, session.unit)
        if kind not in ("unit", "merge"):
            continue
        if parent == unit and number < attempt and not session.late_delivery:
            previous = cid
    if previous <= cutoff:
        return False
    old_plan, old_design = _ruling_premise(state, unit, previous)
    plan, design = _ruling_premise(state, unit, until)
    return plan == old_plan and (design is None or design == old_design)

def _policy(state,ruling_unit,until=None):
    typ,target,unit,attempt=_policy_trigger(state,ruling_unit)
    normal=["返工","放行","改计划","收尾（暂停）","收尾（放弃）"]
    if typ=="unknown": return {"超出授权"},["交搭档处理","收尾（暂停）","收尾（放弃）"],None
    if typ=="problem": return {"问题分诊","超出授权"},["修","不修","回需求规划","收尾（暂停）","收尾（放弃）"],target
    if typ=="follow": return {"重开跟进","超出授权"},["重开跟进","停跟"],None
    if typ in ("unit","merge"):
        locked=_locked_ruling_outcomes(state,unit,attempt,until,raw_attempt=_raw_target_attempt(state,target))
        options=normal if typ=="unit" else ["返工","改计划","收尾（暂停）","收尾（放弃）"]
        if locked is not None:
            return locked,options,None
        allowed={"返工","改计划","超出授权"}
        if typ=="unit": allowed.add("放行")
        if _repeated_ruling(state,unit,attempt,until): allowed.remove("返工")
        return allowed,options,None
    return None,None,None

def _ruling_waive_evidence(state, session, until=None):
    unit, attempt = session.unit, session.attempt
    if _obsolete_delivery(state, session, until) or session.brief["_id"] <= _effective_cutoff(state, unit, until):
        return None
    for ruling in reversed(state.records_of("ruling", until)):
        ru, number = _unit_attempt(ruling)
        typ, target = _trigger(state, ru)
        if typ not in {"unit", "merge"} or _target_attempt(state, target) != (unit, attempt):
            continue
        if session.late_delivery and target is session.delivery:
            continue
        child = state.session_for(ru, number)
        if (not child or child.end is not ruling or child.late_delivery
                or session.brief["_id"] <= _effective_cutoff(state, unit, ruling["_id"])):
            continue
        allowed, options, _ = _policy(state, ru, ruling["_id"])
        if ruling.get("outcome") == "放行" and allowed and "放行" in allowed:
            return ruling
        if ruling.get("outcome") != "超出授权" or "放行" not in (options or []):
            return None
        ask = state.record(f"ask:待您裁决:{ru}#{number}")
        if (not ask or ask.get("topic") != "待您裁决" or _unit_attempt(ask) != (ru, number)
                or ask["_id"] <= ruling["_id"]):
            return None
        answer = _latest_user_answer(state, ask, ru, number, until, parent=(unit, attempt))
        if (answer and answer.get("choice") == "放行" and not _is_formal_rejection(answer)
                and session.brief["_id"] > _effective_cutoff(state, unit, answer["_id"])):
            return answer
        return None
    return None

def _completion_evidence(state,session,until=None):
    unit,attempt=session.unit,session.attempt
    if session.late_delivery or _obsolete_delivery(state,session,until): return None
    comment_until = until[0] if isinstance(until, tuple) else until
    upper=comment_until if comment_until is not None else float("inf")
    waive=_ruling_waive_evidence(state,session,comment_until)
    if waive: return waive
    if unit=="4":
        for ask in state.records_of("ask",comment_until):
            if ask.get("topic")!="环境验证未过" or _unit_attempt(ask)!=(unit,attempt): continue
            c=state.confirm_for(ask["key"],comment_until)
            if c and c.get("choice")=="放行": return c
    if unit=="5" and _conflict_repair_confirm(state,session,comment_until):
        return None
    if session.end and session.end["_id"]<=upper and session.end["kind"]=="receipt" and not session.late_delivery:
        r=session.end; evidence=r; good=r.get("status")=="完成"
        if r.get("status")=="待确认" and r.get("after_confirm")=="完成":
            ask = state.record(f"ask:回执提问:{unit}#{attempt}")
            if (ask and r["_id"] < ask["_id"] <= upper and ask.get("topic") != "合并进基线"
                    and _ua_compatible(_unit_attempt(ask), unit, attempt)):
                c = _latest_user_answer(state, ask, unit, attempt, comment_until)
                if c and not _is_formal_rejection(c) and (c.get("decision") == "同意" or c.get("choice") in ask.get("options", [])):
                    good = True
                    evidence = c
        checks=r.get("checks",[]); wanted=session.brief.get("done_when",[]) or []
        ids={str(c.get("id")) for c in checks if isinstance(c,dict)} if isinstance(checks,list) else set()
        expected={str(x.get("id",f"C{i}")) if isinstance(x,dict) else f"C{i}" for i,x in enumerate(wanted,1)}
        good=good and isinstance(checks,list) and expected.issubset(ids) and all(isinstance(c,dict) and c.get("ok") is True for c in checks)
        if unit=="4":
            good=good and r.get("result")=="通过" and not _pending_for_completion(state, r["_id"])
        if unit.startswith("3.修-"):
            fixes=r.get("fixes"); problems=session.brief.get("problems",[]) or []
            pids={str(p.get("pid")) if isinstance(p,dict) else str(p) for p in problems}
            good=good and isinstance(fixes,dict) and pids.issubset(fixes) and "修好" in fixes.values()
        reviews=[x for x in state.records_of("review",r["_id"]) if _unit_attempt(x)==(unit,attempt)]
        if reviews and (reviews[-1].get("pass") is not True or int(reviews[-1].get("blocking") or 0)>0): good=False
        if _review_locked(state,unit,attempt,r["_id"]): good=False
        if good: return evidence
    return None

def _nodes(unit):
    if unit=="1": return ["承接"]
    if unit=="2": return ["需求设计"]
    return []


def _session_landed_detail(state, session, until=None):
    key = f"{session.unit}#{session.attempt}"
    info = state.issue.get("merged_prs", {}).get(key)
    if not isinstance(info, dict) or not info.get("pr") or not info.get("head"):
        return None
    upper = until[0] if isinstance(until, tuple) else until
    cid = info.get("after_comment_id")
    start = session.brief["_id"]
    if upper is not None and start > upper:
        return None
    cut = min((at for at, plan, _ in state._approved_plans(upper)
               if at > start and (session.unit in plan.get("redo", [])
                                  or session.role == "修复" and "4" in plan.get("redo", []))), default=None)
    if type(cid) is not int:
        if cut is not None or "after_comment_id" in info:
            return None
    elif cid <= start or (cut is not None and cid >= cut):
        return None
    pr = state.issue.get("prs", {}).get(key)
    if not isinstance(pr, dict) or not (pr.get("head") or pr.get("head_sha")):
        return None
    if cid is not None and until is not None and (cid, 1) > (until if isinstance(until, tuple) else (upper, 1)):
        return None
    limit = cid if cid is not None else upper
    evidence = _completion_evidence(state, session, limit)
    if not evidence:
        return None
    confirm = _confirm_node(state, "合并进基线", session.unit, session.attempt, evidence, limit)
    if not confirm or not _platform_merge(state, session, confirm, until):
        return None
    return info, (cid, 1) if cid is not None else (confirm["_id"], 0)


def _delivery_sessions(state, upper=None):
    plan = state.effective_plan(upper) or {}
    stages = {str(stage.get("id")) for stage in plan.get("stages", []) if isinstance(stage, dict)}
    for session in state.sessions:
        if not _is_delivery_pr_unit(session.unit) or (upper is not None and session.brief["_id"] > upper):
            continue
        if session.role == "修复" or (session.unit in stages
                                   and session is _latest_unit_session(state, session.unit, upper)):
            yield session


def _stage_merges(state, until=None):
    upper = until[0] if isinstance(until, tuple) else until
    merges = []
    for session in _delivery_sessions(state, upper):
        repo = _claim_target_repo(state, session.brief, session.unit)
        landed = _session_landed_detail(state, session, until)
        if landed:
            merges.append((repo, landed[0]))
        elif session.role != "修复" or (not session.stop and session is _latest_unit_session(state, session.unit, upper)):
            merges.append((repo, {}))
    return merges


def _latest_valid_mainline_ask(state, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    plan = state.effective_plan(comment_until)
    if not plan:
        return None
    stage5 = any(str(stage.get("id")) == "5" for stage in plan.get("stages", []) if isinstance(stage, dict))
    if not stage5 and plan.get("mainline_merge") is not True:
        return None
    cutoff = plan["_id"]
    for _, info in _stage_merges(state, comment_until):
        cid = info.get("after_comment_id")
        if type(cid) is int:
            cutoff = max(cutoff, cid)
    attempt = None
    if stage5:
        session = _latest_unit_session(state, "5", comment_until)
        evidence = _completion_evidence(state, session, comment_until) if session else None
        if not evidence:
            return None
        cutoff = max(cutoff, evidence["_id"], state.cutoff("5", comment_until))
        attempt = f"5#{session.attempt}"
    for ask in reversed(state.records_of("ask", comment_until)):
        match = _MAINLINE_ASK.fullmatch(ask["key"])
        if ask["_id"] <= cutoff or not match or match[1] != attempt:
            continue
        version = match[2] or match[4]
        if version is not None and int(version) != plan.get("version"):
            continue
        return ask, version
    return None


def _latest_valid_mainline_confirm(state, until):
    found = _latest_valid_mainline_ask(state, until)
    if not found:
        return None
    ask, version = found
    comment_until = until[0] if isinstance(until, tuple) else until
    answer = state.confirm_for(ask["key"], comment_until)
    if (answer and answer["_id"] > ask["_id"] and answer.get("by") in {"用户", "模拟用户"} and
            (answer.get("decision") == "同意" or
             (not version and answer.get("decision") is None and answer.get("choice") in {"同意", "通过"}))):
        return ask, answer
    return None

_FORMAL_REJECT_CHOICES = frozenset({
    "拒绝", "不同意", "不通过", "驳回", "打回", "否决", "反对", "不接受", "退回", "返工", "重做", "按原计划返工",
})


def _ua_compatible(ua, unit, attempt):
    return ua == (unit, attempt) or (ua[1] == 0 and ua[0] in {"", unit})


def _latest_user_answer(state, ask, unit, attempt, until=None, *, parent=None):
    local_ask = _local(ask["key"], state.ref)
    for c in reversed(state.records_of("confirm", until)):
        if c["_id"] <= ask["_id"]:
            break
        if c.get("by") not in {"用户", "模拟用户"}:
            continue
        if _unit_attempt(c) != parent and not _ua_compatible(_unit_attempt(c), unit, attempt):
            continue
        if c.get("key") == "confirm:" + local_ask or any(
            _same_ref(x, local_ask, state.ref) for x in _refs(c)
        ):
            return c
    return None


def _is_formal_rejection(answer):
    if answer.get("decision") == "拒绝":
        return True
    choice = answer.get("choice")
    return (
        not answer.get("decision")
        and isinstance(choice, str)
        and choice.strip() in _FORMAL_REJECT_CHOICES
    )


def _ask_matches_confirm_node(ask, node, unit, attempt):
    ask_ua = _unit_attempt(ask)
    if ask_ua == (unit, attempt) and (ask.get("topic") == node or ask.get("node") == node):
        return True
    ask_key = str(ask.get("key") or "")
    exact = f"ask:{node}:{unit}#{attempt}"
    return (
        (ask_key == exact or ask_key.startswith(exact + ":"))
        and _ua_compatible(ask_ua, unit, attempt)
    )


def _confirm_node(state, node, unit, attempt, evidence, until=None):
    for ask in reversed(state.records_of("ask", until)):
        if ask["_id"] <= evidence["_id"]:
            break
        if not _ask_matches_confirm_node(ask, node, unit, attempt):
            continue
        answer = _latest_user_answer(state, ask, unit, attempt, until)
        if answer and _is_formal_rejection(answer):
            return None
    default = "关" if node == "合并进基线" else "开"
    for c in reversed(state.records_of("confirm", until)):
        if c["_id"] < evidence["_id"]:
            break
        plan = state.effective_plan(c["_id"])
        setting = ((plan or {}).get("confirm") or {}).get(node, default)
        allowed = {"偏好"} if setting == "关" and node != "合并主分支" else {"用户", "模拟用户"}
        if c.get("by") not in allowed or (
            c.get("decision") != "同意" and c.get("choice") not in {"同意", "通过"}
        ):
            continue
        if _unit_attempt(c) != (unit, attempt):
            continue
        matching = node in str(c.get("key", "")) or c.get("topic") == node or c.get("node") == node
        if not matching:
            for ref in _refs(c):
                ask = state.record(ref)
                if ask and ask.get("topic") == node and _unit_attempt(ask) == (unit, attempt):
                    matching = True
        if matching:
            return c
    return None

_TRACK_FIELDS = ("base", "test", "release")


def _track_branch(value):
    return (isinstance(value, str) and value and not value.startswith("-")
            and not value.lower().startswith(("loop/", "loopwork/"))
            and not re.search(r"\s", value) and (value == "@" or _valid_branch(value)))


def _track_pattern(rule):
    return re.escape(rule).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")


def _parse_repo_tracks_config(entry, step):
    if not {"tracks", "default_track"} & entry.keys():
        return {}
    tracks = entry.get("tracks")
    if (not isinstance(tracks, dict) or not tracks or
            "default_track" in entry and (not isinstance(entry["default_track"], str)
                                          or entry["default_track"] not in tracks)):
        _fail("PLAN", step, "tracks 必须非空且 default_track 必须指向已声明的轨道")
    allowed = set(_TRACK_FIELDS) | {"default_" + k for k in _TRACK_FIELDS}
    parsed, seen = {}, set()
    for name, spec in tracks.items():
        key = name.strip().casefold() if isinstance(name, str) else ""
        if not key or key in seen or not isinstance(spec, dict) or spec.keys() - allowed:
            _fail("PLAN", step, f"轨道名重复或配置非法: {name!r}")
        seen.add(key)
        patterns = parsed[name] = {}
        for field in _TRACK_FIELDS:
            raw = spec.get(field, spec.get("base") if field == "release" else None)
            rules = [raw] if isinstance(raw, str) else raw
            if field == "test" and raw is None:
                rules = []
            elif not isinstance(rules, list) or not rules:
                _fail("PLAN", step, f"{name}.{field} 必须提供非空分支规则")
            for rule in rules:
                if (not isinstance(rule, str) or "**" in rule or "[" in rule or "]" in rule
                        or not _track_branch(re.sub(r"[*?]", "x", rule))
                        or any(re.fullmatch(_track_pattern(rule.split("/")[0]), root, re.I)
                               for root in ("loop", "loopwork"))):
                    _fail("PLAN", step, f"{name}.{field} 非法或保留分支规则: {rule!r}")
            patterns[field] = re.compile("|".join(_track_pattern(rule) for rule in rules))
            default = "default_" + field
            if default in spec and (not _track_branch(spec[default]) or not patterns[field].fullmatch(spec[default])):
                _fail("PLAN", step, f"{name}.{default} 未命中分支规则")
    return parsed


def _plan_repos(state, plan):
    names = [state.ref.rsplit("#", 1)[0]]
    for intake in state.records_of("intake", plan.get("_id")):
        if isinstance(intake.get("repos"), list):
            names.extend(intake["repos"])
    names.extend(s.get("repo") for s in plan.get("stages", []) if isinstance(s, dict))
    repos = {}
    for name in names:
        if isinstance(name, str) and name.strip():
            repos.setdefault(name.strip().casefold(), name.strip())
    return repos


def _bindings(plan):
    return {name.casefold(): binding for name, binding in (plan or {}).get("repo_tracks", {}).items()}


def _anchor_repos(state, until=None):
    anchors = set()
    for rec in state.raw_records:
        if until is not None and rec["_id"] > until:
            continue
        if rec.get("kind") not in {"intake", "plan", "brief", "ledger"}:
            continue
        if rec["kind"] != "ledger" and rec not in state.records:
            continue
        for ref in _refs(rec):
            match = re.fullmatch(r"baseline-anchor:(.+):([a-fA-F0-9]{40})", str(ref))
            if match:
                anchors.add(match[1].casefold())
        if rec["kind"] != "ledger":
            anchors.update(k.casefold() for k, v in rec.get("baseline_anchors", {}).items() if _is_sha(v))
    if until is None:
        anchors.update(k.casefold() for k, v in state.issue.get("baseline_anchors", {}).items() if _is_sha(v))
        baseline = _expected_baseline_branch(state)
        for repo, entry in state.config.get("_anchors", {}).get(state.ref, {}).items():
            if entry.get("baseline_branch", baseline) == baseline and _is_sha(entry.get("anchor_sha")):
                anchors.add(repo.casefold())
    return anchors


def _check_frozen_bases(state, plan, step, live):
    previous = {}
    until = plan["_id"] - 1
    for _, prior, _ in state._approved_plans(until):
        previous.update(dict.fromkeys(_plan_repos(state, prior)))
        previous.update({k: b["base_branch"] for k, b in _bindings(prior).items()})
    if not previous:
        return
    bindings = _bindings(plan)
    changed = {k for k in _plan_repos(state, plan)
               if previous.get(k) != bindings.get(k, {}).get("base_branch")}
    if not changed:
        return
    locked = _anchor_repos(state, None if live else until)
    for brief in state.records_of("brief", until):
        unit, _ = _unit_attempt(brief)
        if _is_delivery_pr_unit(unit):
            locked.add(_claim_target_repo(state, brief, unit).casefold())
            repos = brief.get("repos") or next((r.get("repos") for r in state.records_of("intake")), None)
            locked.update(r.casefold() for r in repos or [state.ref.rsplit("#", 1)[0]] if isinstance(r, str))
    for repo in changed:
        if repo in locked or live and state.project(repo).get("branch_heads", {}).get(_expected_baseline_branch(state)):
            _fail("I3", step, f"{repo} 已发交付或修复简报、已有锚点或远端基线，不能改起点")


def _validate_plan_repo_tracks(state, plan, step, *, live=False, historical=False):
    tracks = state.config.get("_tracks", {})
    raw = plan.get("repo_tracks", {})
    repos = _plan_repos(state, plan)
    if not isinstance(raw, dict):
        _fail("PLAN", step, "repo_tracks 必须为对象")
    remaining = set(repos) if historical else repos.keys() & tracks.keys()
    fields = {"track", "base_branch", "test_branch", "release_branch"}
    for name, binding in raw.items():
        if (not isinstance(name, str) or name.strip() != name or name.casefold() not in remaining
                or not isinstance(binding, dict) or binding.keys() != fields):
            _fail("PLAN", step, f"{name!r} 必须是配置轨道的参与仓，并提供完整四元组")
        key = name.casefold()
        remaining.remove(key)
        track = binding["track"]
        if not isinstance(track, str) or not track.strip() or (not historical and track not in tracks[key]):
            _fail("PLAN", step, f"{name} 未声明轨道 {track!r}")
        for field in _TRACK_FIELDS:
            branch = binding[field + "_branch"]
            if field == "test" and branch is None:
                continue
            if not _track_branch(branch) or (not historical and not tracks[key][track][field].fullmatch(branch)):
                _fail("PLAN", step, f"{name}.{field} 未命中轨道 {track}")
        if binding["test_branch"] in (binding["base_branch"], binding["release_branch"]):
            _fail("PLAN", step, f"{name} 测试分支与起点或发布分支同名")
    if not historical and remaining:
        _fail("PLAN", step, f"缺少轨道快照: {sorted(remaining)}")
    if "_id" in plan:
        _check_frozen_bases(state, plan, step, live)


def _ancestors(graph, *tips, exclude=None):
    seen = set()
    pending = [tip for tip in tips if isinstance(tip, str)]
    while pending:
        sha = pending.pop()
        if sha != exclude and sha not in seen:
            seen.add(sha)
            parents = graph.get(sha, [])
            if isinstance(parents, list):
                pending.extend(p for p in parents if isinstance(p, str))
    return seen


def _baseline_repos(state, brief):
    plan = state.effective_plan(brief["_id"]) or {}
    if brief.get("repo") and _unit_role(brief["stage"]) == "修复":
        return {r.casefold() for r in [brief["repo"], *(brief.get("repos") or [])] if isinstance(r, str)}
    return set(_plan_repos(state, plan))


def _first_parent_chain(graph, head):
    seen = set()
    while isinstance(head, str) and head not in seen:
        yield head
        seen.add(head)
        parents = graph.get(head)
        head = parents[0] if isinstance(parents, list) and parents else None


def _platform_default(project):
    return (project.get("mainline") or {}).get("default_branch") or project.get("default_branch")


def _upstream_history(project, release, base, candidate):
    heads = project.get("branch_heads") or {}
    tip = heads.get(release)
    if not tip and release == (_platform_default(project) or "main"):
        tip = (project.get("mainline") or {}).get("default_branch_head") or project.get("default_branch_head")
    if not isinstance(project.get("branch_heads"), dict) and not tip:
        return None
    graph = project["ancestry"]
    for sha in _first_parent_chain(graph, tip):
        parents = graph.get(sha)
        if candidate and isinstance(parents, list) and len(parents) == 2 and parents[1] == candidate:
            tip = parents[0]
            break
    base_tip = heads.get(base) if base and base != release else None
    return _ancestors(graph, tip, base_tip, exclude=candidate)


def _delivered_history(state, repo, graph, tip):
    if tip:
        return _ancestors(graph, tip)
    merges = [info for name, info in _stage_merges(state) if name.casefold() == repo]
    sources = [info.get("landed_sha") for info in merges]
    evidence = state.issue.get("mainline_evidence")
    for name, raw in evidence.items() if isinstance(evidence, dict) else ():
        if (name.casefold() == repo and isinstance(raw, dict) and raw.get("baseline_deleted") is True
                and _mainline_repo_landed(state, raw, merges, name)):
            sources.append(raw.get("expected_baseline_tip"))
    return _ancestors(graph, *sources)


def _check_track_ancestry(state, step, *, brief=None, before=None):
    baseline = _expected_baseline_branch(state)
    work_prefix = "loopwork/" + state.ref.replace("/", "+").replace("#", "-") + "-"
    previous = {name.casefold(): heads for name, heads in (before or {}).items()}
    plan = state.effective_plan(brief["_id"] if brief else None)
    new_repos = set()
    if brief:
        new_repos = _baseline_repos(state, brief)
        for prior in state.records_of("brief", brief["_id"] - 1):
            if _is_delivery_pr_unit(prior.get("stage")):
                new_repos.difference_update(_baseline_repos(state, prior))
    for repo, binding in _bindings(plan).items():
        project = state.project(repo)
        heads = project.get("branch_heads")
        if not isinstance(heads, dict):
            continue
        graph = project.get("ancestry")
        start = heads.get(binding["base_branch"])
        tip = heads.get(baseline)
        if repo in new_repos and (not _is_sha(start) or tip != start):
            _fail("I2", step, f"{repo} 基线未从 {binding['base_branch']} 切出")
        test = heads.get(binding["test_branch"])
        if not test or not isinstance(graph, dict):
            continue
        release = binding["release_branch"]
        candidate = tip if tip not in (start, heads.get(release)) else None
        upstream = _upstream_history(project, release, binding["base_branch"], candidate)
        test_line = set(_first_parent_chain(graph, test)) - upstream
        test_only = _ancestors(graph, test) - upstream - _delivered_history(state, repo, graph, tip)
        old = previous.get(repo, {})
        old_test = _ancestors(graph, old.get(binding["test_branch"]))
        prior_sources = [sha for name, sha in old.items() if name.startswith("loop/")]
        prior_test_only = old_test - upstream - _ancestors(graph, *prior_sources)
        for branch, head in heads.items():
            if not branch.startswith(("loop/", "loopwork/")):
                continue
            history = _ancestors(graph, head)
            reverse = test_line & history
            if prior_test_only:
                reverse.update(prior_test_only & (history - _ancestors(graph, old.get(branch))))
            if branch.startswith("loopwork/"):
                match = re.fullmatch(r"loopwork/(.+-\d+)-(?:3\.\d+|修B\d+)-r\d+", branch)
                if not match or branch.startswith(work_prefix):
                    reverse.update(test_only & history)
                elif source := heads.get(f"loop/{match[1]}-main"):
                    reverse.update((test_only & history) - _ancestors(graph, source))
            if reverse:
                _fail("I2", step, f"{repo} 的测试分支独有提交反向进入 {branch}")


def _expected_release_branch(state, repo, raw, until=None):
    binding = _bindings(state.effective_plan(until)).get(repo.casefold())
    if binding:
        return binding["release_branch"]
    project = state.project(repo)
    return _platform_default(project) or raw.get("default_branch")


def _check_track_targets(state, rec, step):
    if "targets" not in rec:
        return
    if not _valid_mainline_targets(rec["targets"]):
        _fail("I2", step, f"{rec['key']} 的主干目标快照无效")
    plan = state.effective_plan(rec.get("_id"))
    repos = _plan_repos(state, plan) if plan and plan.get("repo_tracks") else None
    for repo, target in rec["targets"].items():
        if repos is not None and repo.casefold() not in repos:
            _fail("I2", step, f"{repo} 不是主干发布参与仓")
        release = _expected_release_branch(state, repo, {}, rec.get("_id"))
        if release and target["base_branch"] != release:
            _fail("I2", step, f"{repo} 主干目标必须是 {release}")


def _promoted_tip(state, repo, raw, stage_tip):
    accepted = _latest_valid_mainline_confirm(state, None)
    if not accepted or raw.get("baseline_deleted") is not True:
        return False
    ask, confirm = accepted
    targets = ask.get("targets")
    head = raw.get("expected_baseline_tip")
    if (not _valid_mainline_targets(targets) or
            (confirm.get("delegate_merge") or "targets" in confirm) and confirm.get("targets") != targets or
            targets.get(repo) != {"head": head, "base_branch": raw.get("default_branch")}):
        return False
    project = state.project(repo)
    graph = project.get("ancestry")
    if not isinstance(graph, dict):
        return True
    binding = _bindings(state.effective_plan()).get(repo.casefold(), {})
    upstream = _upstream_history(project, raw["default_branch"], binding.get("base_branch"), head)
    if upstream is None:
        return True
    seen = set()
    while head != stage_tip:
        parents = graph.get(head)
        if (head in seen or len(seen) >= 256 or not isinstance(parents, list) or len(parents) != 2
                or not all(_is_sha(p) for p in parents) or parents[0] == parents[1] or parents[1] not in upstream):
            return False
        seen.add(head)
        head = parents[0]
    return True


def _valid_mainline_targets(targets):
    return isinstance(targets, dict) and bool(targets) and all(
        isinstance(repo, str) and bool(repo.strip()) and isinstance(target, dict) and
        set(target) == {"base_branch", "head"} and isinstance(target["base_branch"], str) and
        bool(target["base_branch"].strip()) and _is_sha(target["head"])
        for repo, target in targets.items()
    )


def _check_mainline_record(state, rec, step):
    kind = rec["kind"]
    if kind == "plan" and "mainline_merge" in rec and type(rec["mainline_merge"]) is not bool:
        _fail("PLAN", step, "plan.mainline_merge 必须为布尔值")
    if kind not in {"ask", "confirm"}:
        return
    _check_track_targets(state, rec, step)
    if kind == "ask" and "targets" in rec and (
            not _MAINLINE_ASK.fullmatch(rec["key"]) or rec.get("options") != []):
        _fail("I2", step, "主干合并提问快照必须属于有效提问且 options 为空")
    if kind != "confirm" or "delegate_merge" not in rec:
        return
    if type(rec["delegate_merge"]) is not bool:
        _fail("I2", step, "confirm.delegate_merge 必须为布尔值")
    if rec["delegate_merge"]:
        accepted = _latest_valid_mainline_confirm(state, rec.get("_id"))
        if (not accepted or accepted[1]["_id"] != rec.get("_id") or
                not _valid_mainline_targets(accepted[0].get("targets")) or
                accepted[0]["targets"] != rec.get("targets")):
            _fail("I2", step, "代合确认必须由用户同意最新主干提问并绑定相同目标")


def _delivery_entry_confirmed(state,unit):
    cutoff=state.cutoff(unit)
    if any(s.unit==unit and s.brief["_id"]>cutoff for s in state.sessions):
        return True
    for c in state.records_of("confirm"):
        stage,attempt=_unit_attempt(c)
        if c["_id"]<=cutoff or stage not in {unit,"3"} or not state.effective_plan(c["_id"]): continue
        if _confirm_node(state,"确认开工",stage,attempt,c,c["_id"]): return True
    return False

def _delivery_gate_confirmed(state,unit):
    cutoff=max(state.cutoff(unit),state.cutoff("3"))
    key_pattern=rf"ask:入口:(?:{re.escape(unit)}|3):p\d+:r\d+"
    for ask in state.records_of("ask"):
        if ask["_id"]<=cutoff or not re.fullmatch(key_pattern,str(ask.get("key") or "")): continue
        answer=state.confirm_for(ask["key"])
        if (answer and answer["_id"]>ask["_id"] and answer.get("by") in {"用户","模拟用户"} and
                answer.get("decision")=="同意"):
            return True
    return False

def _repair_fields_error(rec):
    kind = rec.get("kind")
    if kind in ("brief", "problem", "ask") and "repo" in rec:
        if not isinstance(rec["repo"], str) or not rec["repo"].strip():
            return "I5", f"{kind}.repo 必须为非空字符串"
    if kind == "problem" and "smoke_repro" in rec and not isinstance(rec["smoke_repro"], str):
        return "I5", "problem.smoke_repro 必须为字符串"
    if kind != "receipt" or not any(k in rec for k in ("mainline_conflict", "conflict_repo", "conflict_files")):
        return None
    unit, _ = _unit_attempt(rec)
    if unit not in ("4", "5"):
        return "I5", "仅阶段 4/5 回执允许填写 mainline_conflict、conflict_repo 或 conflict_files"
    if "mainline_conflict" in rec and type(rec["mainline_conflict"]) is not bool:
        return "RECEIPT", "receipt.mainline_conflict 必须为布尔值"
    if unit == "5" and rec.get("mainline_conflict") is True:
        if rec.get("status") != "卡住" or rec.get("reason") != "卡住":
            return "RECEIPT", "阶段 5 声明 mainline_conflict 必须同时填写 status=卡住 和 reason=卡住"
    if "conflict_repo" in rec and not isinstance(rec["conflict_repo"], str):
        return "RECEIPT", "receipt.conflict_repo 必须为字符串"
    if "conflict_files" in rec and (
            not isinstance(rec["conflict_files"], list) or not all(isinstance(x, str) for x in rec["conflict_files"])):
        return "RECEIPT", "receipt.conflict_files 必须为字符串列表"
    return None


def _issue_default_repo(state):
    return state.issue.get("repo") or (state.ref.rsplit("#", 1)[0] if "#" in state.ref else state.ref.rsplit("!", 1)[0])


def _check_repair_fields(state, rec, step):
    err = _repair_fields_error(rec)
    if err is not None:
        _fail(err[0], step, err[1])
    if rec.get("kind") == "brief" and "repo" in rec and state is not None:
        brief_id = rec.get("_id")
        plan = state.effective_plan(brief_id) or {}
        allowed = {_issue_default_repo(state)}
        for intake in state.records_of("intake", brief_id):
            if isinstance(intake.get("repos"), list):
                allowed.update(r.strip() for r in intake["repos"] if isinstance(r, str) and r.strip())
        for container in (plan.get("repos"), state.issue.get("repos")):
            if isinstance(container, list):
                allowed.update(r.strip() for r in container if isinstance(r, str) and r.strip())
        for st in plan.get("stages", []):
            if isinstance(st, dict) and isinstance(st.get("repo"), str) and st["repo"].strip():
                allowed.add(st["repo"].strip())
        for sess in state.sessions:
            if sess.brief is rec or (brief_id is not None and sess.brief["_id"] >= brief_id):
                continue
            if sess.stop is None or (brief_id is not None and sess.stop["_id"] > brief_id):
                p_old = state.effective_plan(sess.brief["_id"]) or {}
                for container in (sess.brief.get("repos"), p_old.get("repos")):
                    if isinstance(container, list):
                        allowed.update(r.strip() for r in container if isinstance(r, str) and r.strip())
                for st in p_old.get("stages", []):
                    if isinstance(st, dict) and isinstance(st.get("repo"), str) and st["repo"].strip():
                        allowed.add(st["repo"].strip())
        if rec["repo"].strip().casefold() not in {r.casefold() for r in allowed if r}:
            _fail("I5", step, f"brief.repo={rec['repo']!r} 不在参与仓中")


def _extract_pr_repo(pr_id):
    if not isinstance(pr_id, str):
        return ""
    for sep in ("#", "!"):
        if sep in pr_id:
            repo, num = pr_id.rsplit(sep, 1)
            if repo and num.isdecimal():
                return repo
    return ""


def _is_fork_pr(pr, expected_repo):
    if pr.get("is_fork") is True or pr.get("from_fork") is True or pr.get("cross_repository") is True:
        return True
    head_repo = str(pr.get("head_repo") or "").strip()
    if head_repo and expected_repo and head_repo != expected_repo:
        return True
    src_pid, tgt_pid = pr.get("source_project_id"), pr.get("target_project_id")
    return src_pid is not None and tgt_pid is not None and src_pid != tgt_pid


def _classify_mainline_pr_state(pr):
    raw_cf = pr.get("conflict_files")
    files = [str(f).strip() for f in raw_cf if isinstance(f, str) and f.strip()] if isinstance(raw_cf, list) else []
    explicit = str(pr.get("merge_state") or "").strip().lower()
    mergeable = str(pr.get("mergeable_state") or "").strip().lower()
    if pr.get("conflict") is True or explicit == "conflict" or pr.get("mergeable") is False or mergeable == "dirty":
        return "conflict", files
    if explicit == "unknown" or mergeable == "unknown" or (
            pr.get("state") == "open" and "mergeable" in pr and pr.get("mergeable") is None):
        return "unknown", []
    if pr.get("behind") is True or explicit == "behind" or mergeable == "behind":
        return "behind", []
    return "clean", []


def _requires_mainline_landing(state, until=None):
    plan = state.effective_plan(until)
    if not isinstance(plan, dict):
        return False
    if plan.get("mainline_merge") is True:
        return True
    return any(str(st.get("id")) == "5" for st in plan.get("stages", []) if isinstance(st, dict))


def _repo_baseline_explicitly_deleted(state, repo, baseline):
    evidence = state.issue.get("mainline_evidence")
    raw_ev = evidence.get(repo) if isinstance(evidence, dict) and isinstance(evidence.get(repo), dict) else {}
    if raw_ev.get("baseline_deleted") is True:
        return True
    project = state.project(repo)
    mainline = project.get("mainline") if isinstance(project.get("mainline"), dict) else {}
    if mainline.get("baseline_deleted") is True:
        return True
    baselines = project.get("baselines") if isinstance(project.get("baselines"), dict) else {}
    b_info = baselines.get(baseline) if isinstance(baselines.get(baseline), dict) else {}
    if b_info.get("deleted") is True:
        return True
    heads = project.get("branch_heads")
    if isinstance(heads, dict) and not heads.get(baseline):
        return True
    return False


def _repo_upstream_ancestors(state, target_repo, comment_until=None):
    project = state.project(target_repo)
    graph = project.get("ancestry") if isinstance(project, dict) else None
    heads = project.get("branch_heads") if isinstance(project, dict) else None
    if not isinstance(graph, dict) or not isinstance(heads, dict):
        return [], set()
    binding = _bindings(state.effective_plan(comment_until)).get(target_repo.casefold(), {})
    upstream_branches = []
    if binding:
        for key in ("release_branch", "base_branch"):
            if binding.get(key) and binding[key] not in upstream_branches:
                upstream_branches.append(binding[key])
    else:
        rel = _expected_release_branch(state, target_repo, {}, comment_until) or _platform_default(project) or "main"
        upstream_branches.append(rel)
    default_name = _platform_default(project) or "main"
    source_tips = []
    for branch in upstream_branches:
        tip = heads.get(branch)
        if not _is_sha(tip) and branch == default_name:
            tip = (project.get("mainline") or {}).get("default_branch_head") or project.get("default_branch_head")
        if _is_sha(tip):
            source_tips.append(tip)
    upstream_ancestors = set()
    for src_tip in source_tips:
        upstream_ancestors.update(_ancestors(graph, src_tip))
    return upstream_branches, upstream_ancestors


def _delivery_participants(state, comment_until=None):
    plan = state.effective_plan(comment_until) or {}
    default_repo = _issue_default_repo(state)
    merges_by_repo = {}
    missing_repos = set()
    for st in plan.get("stages", []):
        if not isinstance(st, dict):
            continue
        st_id = str(st.get("id"))
        if not _is_delivery_pr_unit(st_id):
            continue
        st_repo = st.get("repo") or default_repo
        merges_by_repo.setdefault(st_repo, [])
        if _latest_unit_session(state, st_id, comment_until) is None:
            missing_repos.add(st_repo)
    for repo, info in _stage_merges(state, comment_until):
        if info:
            merges_by_repo.setdefault(repo, []).append(info)
        else:
            merges_by_repo.setdefault(repo, [])
            missing_repos.add(repo)
    return merges_by_repo, missing_repos


def _reconstruct_mainline_targets(state, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    baseline = _expected_baseline_branch(state)
    evidence = state.issue.get("mainline_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    injected = state.issue.get("mainline_targets")
    injected = injected if isinstance(injected, dict) else {}
    merges_by_repo, _ = _delivery_participants(state, comment_until)
    repos = list(dict.fromkeys([*merges_by_repo.keys(), *(r for r in injected if isinstance(r, str) and r.strip())]))
    if not repos:
        return {}
    targets = {}
    for repo in repos:
        if _repo_baseline_explicitly_deleted(state, repo, baseline):
            return {}
        project = state.project(repo)
        raw_ev = evidence.get(repo) if isinstance(evidence.get(repo), dict) else {}
        inj = injected.get(repo) if isinstance(injected.get(repo), dict) else {}
        release = _expected_release_branch(state, repo, raw_ev, comment_until) or inj.get("base_branch")
        heads = project.get("branch_heads")
        baselines = project.get("baselines") if isinstance(project.get("baselines"), dict) else {}
        b_info = baselines.get(baseline) if isinstance(baselines.get(baseline), dict) else {}
        merges = merges_by_repo.get(repo, [])
        latest_m = max(merges, key=lambda x: x.get("after_comment_id") or 0, default={})
        if isinstance(heads, dict):
            candidates = (heads.get(baseline),)
        else:
            candidates = (
                b_info.get("tip"),
                b_info.get("head"),
                raw_ev.get("baseline_tip"),
                latest_m.get("baseline_tip_sha"),
                latest_m.get("landed_sha"),
                latest_m.get("head"),
                inj.get("head"),
            )
        head = next((cand for cand in candidates if _is_sha(cand)), None)
        if not (isinstance(release, str) and release.strip() and _is_sha(head)):
            return {}
        targets[repo] = {"base_branch": release.strip(), "head": head}
    return targets


def _mainline_probe_ready(state, comment_until=None):
    if state.records_of("close", comment_until) or _pending(_problem_snapshot(state, comment_until)[0]):
        return False
    ml_ask_info = _latest_valid_mainline_ask(state, comment_until)
    if ml_ask_info is not None and state.confirm_for(ml_ask_info[0]["key"], comment_until) is None:
        return False
    plan = state.effective_plan(comment_until) or {}
    stages = {str(s.get("id")) for s in plan.get("stages", []) if isinstance(s, dict)}
    att5 = _latest_unit_session(state, "5", comment_until) if "5" in stages else None
    four_ready = "4" in stages and _unit_done(state, "4", comment_until)[0]
    return (
        ("5" in stages and att5 is not None and att5.delivery is not None and not att5.late_delivery
         and ("4" not in stages or four_ready))
        or (four_ready and (att5 is None or (att5.stop is not None and (comment_until is None or att5.stop["_id"] <= comment_until))))
    )


def _expected_baseline_tip_for_probe(state, repo, release_branch, merges, comment_until=None):
    latest_entry = None
    for info in merges:
        if not isinstance(info, dict):
            continue
        tip_sha = next((c for c in (info.get("baseline_tip_sha"), info.get("landed_sha"), info.get("head")) if _is_sha(c)), None)
        if not tip_sha:
            continue
        cid_ord = info.get("after_comment_id") if type(info.get("after_comment_id")) is int else 0
        dt = _aware_time(info.get("merged_at"))
        dt_ord = dt.timestamp() if dt is not None else 0.0
        if latest_entry is None or (cid_ord, dt_ord) > (latest_entry[0], latest_entry[1]):
            latest_entry = (cid_ord, dt_ord, tip_sha)
    if latest_entry is None:
        return None
    stage_baseline_tip = latest_entry[2]
    expected_tip = stage_baseline_tip
    accepted = _latest_valid_mainline_confirm(state, comment_until)
    if accepted is not None:
        ask_rec, conf_rec = accepted
        ask_targets = ask_rec.get("targets")
        conf_targets = conf_rec.get("targets")
        targets_ok = _valid_mainline_targets(ask_targets) and (
            (conf_rec.get("delegate_merge") is not True and conf_targets is None)
            or (_valid_mainline_targets(conf_targets) and conf_targets == ask_targets)
        )
        if targets_ok and isinstance(ask_targets.get(repo), dict):
            spec = ask_targets[repo]
            locked_base = str(spec.get("base_branch") or "").strip()
            locked_head = spec.get("head")
            if (locked_base == release_branch and _is_sha(locked_head)
                    and locked_head != stage_baseline_tip):
                project = state.project(repo)
                graph = project.get("ancestry") if isinstance(project, dict) else None
                _, upstream_ancestors = _repo_upstream_ancestors(state, repo, comment_until)
                if (isinstance(graph, dict) and graph and upstream_ancestors
                        and _is_valid_baseline_forward_sync(graph, stage_baseline_tip, locked_head, upstream_ancestors)):
                    expected_tip = locked_head
    return expected_tip


def _reconstruct_mainline_merge_probe(state, targets, comment_until=None):
    if not targets or not _mainline_probe_ready(state, comment_until):
        return {}
    baseline = _expected_baseline_branch(state)
    injected_map = state.issue.get("mainline_merge_probe")
    injected_map = injected_map if isinstance(injected_map, dict) else {}
    issue_prs = [p for p in (state.issue.get("prs") or {}).values() if isinstance(p, dict)]
    merges_by_repo, missing_repos = _delivery_participants(state, comment_until)
    probes = {}
    for repo, target in targets.items():
        if repo in merges_by_repo:
            repo_merges = merges_by_repo[repo]
            if repo in missing_repos or not repo_merges or any(not _is_sha(m.get("landed_sha")) for m in repo_merges):
                continue
            expected_tip = _expected_baseline_tip_for_probe(
                state, repo, target["base_branch"], repo_merges, comment_until
            )
            if expected_tip and target["head"] != expected_tip:
                continue
        project = state.project(repo)
        has_raw = isinstance(project, dict) and ("extra_prs" in project or "prs" in project)
        raw_prs = []
        if isinstance(project, dict):
            if isinstance(project.get("extra_prs"), list):
                raw_prs.extend(p for p in project["extra_prs"] if isinstance(p, dict))
            raw_p = project.get("prs")
            if isinstance(raw_p, list):
                raw_prs.extend(p for p in raw_p if isinstance(p, dict))
            elif isinstance(raw_p, dict):
                raw_prs.extend(p for p in raw_p.values() if isinstance(p, dict))
        raw_prs.extend(issue_prs)
        seen_ids = {}
        for pr in raw_prs:
            pr_id = pr.get("pr") or ""
            pr_repo = pr.get("repo") or _extract_pr_repo(pr_id)
            if (pr_repo == repo
                    and pr.get("same_repo", True) is True
                    and not _is_fork_pr(pr, repo)
                    and pr.get("state") == "open"
                    and not pr.get("merged")
                    and pr.get("head_branch") == baseline
                    and pr.get("base_branch") == target["base_branch"]
                    and pr.get("head") == target["head"]
                    and _extract_pr_repo(pr_id) == repo):
                seen_ids.setdefault(pr_id, pr)
        if len(seen_ids) == 1:
            chosen = next(iter(seen_ids.values()))
            m_state, c_files = _classify_mainline_pr_state(chosen)
            probes[repo] = {"merge_state": m_state, "conflict_files": c_files,
                            "head": target["head"], "pr": chosen["pr"]}
            continue
        if len(seen_ids) > 1 or has_raw:
            continue
        inj = injected_map.get(repo)
        if isinstance(inj, dict):
            if inj.get("head") is not None and inj.get("head") != target["head"]:
                continue
            pr_ref = inj.get("pr")
            if pr_ref is not None and _extract_pr_repo(str(pr_ref)) not in {"", repo}:
                continue
            m_state = inj.get("merge_state")
            if m_state not in ("clean", "behind", "conflict"):
                m_state = "unknown"
            probes[repo] = {**inj, "merge_state": m_state}
    return probes


def _conflict_replans(state, session, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    cutoff = state.cutoff(session.unit, comment_until)
    replans = {}
    for ask in state.records_of("ask", comment_until):
        if (_unit_attempt(ask) != (session.unit, session.attempt)
                or ask.get("topic") != "主干合并冲突" or not ask.get("repo") or ask["_id"] <= cutoff):
            continue
        answer = state.confirm_for(ask["key"], comment_until)
        if answer and answer.get("choice") == "改计划":
            plan = _effective_plan_referencing_ask(state, ask["key"], comment_until)
            if plan is not None:
                replans[ask["key"]] = (ask, plan)
    return replans


def _conflict_repair_confirm(state, session, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    cutoff = state.cutoff(session.unit, comment_until)
    for ask in reversed(state.records_of("ask", comment_until)):
        if (_unit_attempt(ask) != (session.unit, session.attempt)
                or ask.get("topic") != "主干合并冲突" or ask["_id"] <= cutoff):
            continue
        answer = state.confirm_for(ask["key"], comment_until)
        if answer and answer.get("decision") == "拒绝" and answer.get("choice") == "转入3.修解冲突":
            return answer
    return None


def _has_fix_batch_done_after(state, after_order, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    seen_units = {s.unit for s in state.sessions if s.role == "修复"}
    for uid in seen_units:
        sess = _latest_unit_session(state, uid, comment_until)
        if sess is None or _fix_batch_obsoleted_by_redo4(state, sess, comment_until):
            continue
        done_ord = _unit_done_order(state, uid, until)
        if done_ord is not None and done_ord > after_order:
            return True
    return False


def _conflict_needs_ruling(state, stage, session, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    rec = session.delivery
    if rec is None:
        return False
    if rec.get("reason") in {"争议", "失败"}:
        return True
    if _review_locked(state, stage, session.attempt, comment_until):
        return True
    cutoff = state.cutoff(stage, comment_until)
    for s in state.sessions:
        if s.role != "裁决" or (comment_until is not None and s.brief["_id"] > comment_until):
            continue
        kind, _, parent, number = _policy_trigger(state, s.unit)
        if kind in ("unit", "merge") and parent == stage and number == session.attempt:
            if s.delivery and not s.late_delivery and (comment_until is None or s.delivery["_id"] <= comment_until):
                return True
            if s.stop is None or (comment_until is not None and s.stop["_id"] > comment_until):
                return True
    lost = _lost_report(state, session)
    if lost and (comment_until is None or lost["_id"] <= comment_until):
        prev = state.session_for(stage, session.attempt - 1)
        prev_lost = _lost_report(state, prev) if prev else None
        if prev_lost and prev.brief["_id"] > cutoff and (comment_until is None or prev_lost["_id"] <= comment_until):
            rulings = [r for r in _unit_rulings(state, stage) if comment_until is None or r["_id"] <= comment_until]
            if not any(prev_lost["_id"] < r["_id"] for r in rulings):
                return True
    patrols = [
        p for p in state.records_of("patrol", comment_until)
        if p.get("finding") in {"偏离", "轮数过多"}
        and p["_id"] > session.brief["_id"]
        and (session.stop is None or p["_id"] < session.stop["_id"])
        and _same_ref(p.get("target"), session.key, state.ref)
    ]
    return len(patrols) >= 2


def _active_mainline_conflict_source(state, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    if not _requires_mainline_landing(state, comment_until) or _pending(_problem_snapshot(state, comment_until)[0]):
        return None
    plan = state.effective_plan(comment_until) or {}
    stages = {str(s.get("id")) for s in plan.get("stages", []) if isinstance(s, dict)}
    if "4" in stages and not _unit_done(state, "4", comment_until)[0]:
        return None
    att4 = _latest_unit_session(state, "4", comment_until) if "4" in stages else None
    att5 = _latest_unit_session(state, "5", comment_until) if "5" in stages else None
    stage, session = ("5", att5) if att5 and (not att4 or att5.brief["_id"] > att4.brief["_id"]) else ("4", att4)
    if (not session or not session.delivery or session.late_delivery or not session.stop
            or (comment_until is not None and session.stop["_id"] > comment_until)):
        return None
    rec = session.delivery
    if _conflict_needs_ruling(state, stage, session, comment_until):
        return None
    if _has_fix_batch_done_after(state, (rec["_id"], 0), comment_until):
        return None
    if stage == "5" and rec.get("status") != "卡住" and not _completion_evidence(state, session, comment_until):
        return None
    return stage, session


def _mainline_conflict(state, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    source = _active_mainline_conflict_source(state, comment_until)
    if source is None:
        return None
    stage, session = source
    rec = session.delivery
    replans = _conflict_replans(state, session, comment_until)
    targets = _reconstruct_mainline_targets(state, comment_until)
    probes = _reconstruct_mainline_merge_probe(state, targets, comment_until)
    conflicts = {repo for repo, probe in probes.items()
                 if probe.get("merge_state") == "conflict" and repo in targets}
    if rec.get("mainline_conflict") is True:
        repo = rec.get("conflict_repo")
        default_repo = _issue_default_repo(state)
        if not repo and not conflicts and not replans:
            repo = next(iter(targets)) if len(targets) == 1 else default_repo
        replan_repos = {ask.get("repo") for ask, _ in replans.values()}
        if repo in targets and repo not in replan_repos:
            conflicts.add(repo)
    if not conflicts:
        return None
    repo = min(conflicts)
    tip = targets[repo]["head"]
    route = f"{stage}#{session.attempt}"
    target = f"{repo.replace('/', '+')}:{tip[:8]}"
    key = f"ask:主干合并冲突:{route}:{target}"
    for previous_key, (_, plan_rec) in replans.items():
        if previous_key == key:
            key = f"ask:主干合并冲突:{route}:p{plan_rec['version']}:{target}"
    return stage, session, repo, key


def _pending_conflict_choice(state, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    for ask in reversed(state.records_of("ask", comment_until)):
        if ask.get("stage") not in ("4", "5") or ask.get("topic") != "主干合并冲突" or not ask.get("repo"):
            continue
        if ask["_id"] <= state.cutoff(ask["stage"], comment_until):
            continue
        answer = state.confirm_for(ask["key"], comment_until)
        if not answer:
            continue
        choice = answer.get("choice")
        if choice in {"收尾（暂停）", "收尾（放弃）"}:
            if not any(c["_id"] > answer["_id"] for c in state.records_of("close", comment_until)):
                return ask
        elif choice == "改计划" and _effective_plan_referencing_ask(state, ask["key"], comment_until) is None:
            return ask
    return None


def _has_platform_mainline_state(state, repo=None):
    issue = state.issue
    if any(issue.get(k) for k in ("mainline_targets", "mainline_evidence", "mainline_merge_probe", "merged_prs")):
        return True
    repos = [repo] if isinstance(repo, str) and repo.strip() else [_issue_default_repo(state)]
    for r in repos:
        project = state.project(r)
        if isinstance(project, dict) and any(
            k in project for k in ("branch_heads", "extra_prs", "prs", "baselines", "mainline")
        ):
            return True
    return False


def _has_active_mainline_conflict(state, until=None, *, unit_attempt=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    mc = _mainline_conflict(state, comment_until)
    if mc is not None:
        return unit_attempt is None or (mc[0], mc[1].attempt) == unit_attempt
    source = _active_mainline_conflict_source(state, comment_until)
    if source is None:
        return False
    stage, session = source
    if unit_attempt is not None and (stage, session.attempt) != unit_attempt:
        return False
    if _reconstruct_mainline_targets(state, comment_until):
        return False
    baseline = _expected_baseline_branch(state)
    cutoff = state.cutoff(stage, comment_until)
    for ask in state.records_of("ask", comment_until):
        if (ask.get("topic") != "主干合并冲突"
                or _unit_attempt(ask) != (stage, session.attempt)
                or ask["_id"] <= cutoff
                or state.confirm_for(ask["key"], comment_until)):
            continue
        repo = ask.get("repo")
        if isinstance(repo, str) and repo.strip() and _repo_baseline_explicitly_deleted(state, repo, baseline):
            continue
        if _has_platform_mainline_state(state, repo):
            continue
        return True
    return False


def _is_stage5_pure_conflict_exempt(state, session, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    rec = session.delivery
    if not rec or session.unit != "5" or rec.get("status") != "卡住":
        return False
    if _conflict_needs_ruling(state, "5", session, comment_until):
        return False
    if _has_active_mainline_conflict(state, comment_until, unit_attempt=("5", session.attempt)):
        return True
    if not session.stop or (comment_until is not None and session.stop["_id"] > comment_until):
        return rec.get("mainline_conflict") is True
    pc = _pending_conflict_choice(state, comment_until)
    if pc is not None and _unit_attempt(pc) == ("5", session.attempt):
        return True
    return (_conflict_repair_confirm(state, session, comment_until) is not None
            or bool(_conflict_replans(state, session, comment_until)))


def _pending_conflict_repair(state, until=None):
    comment_until = until[0] if isinstance(until, tuple) else until
    pending = _pending(_problem_snapshot(state, comment_until)[0])
    if not pending:
        return False
    cutoff4 = state.cutoff("4", comment_until)
    conflicts = {}
    for rec in state.records_of("problem", comment_until):
        if rec["_id"] <= cutoff4:
            continue
        pid = rec.get("pid")
        if pid not in pending:
            continue
        if rec.get("by") == "阶段":
            conflicts.pop(pid, None)
        elif any(
            (ask := state.record(ref)) and ask.get("topic") == "主干合并冲突"
            and (conf := state.confirm_for(ask["key"], comment_until))
            and conf.get("choice") == "转入3.修解冲突"
            for ref in _refs(rec)
        ):
            conflicts[pid] = (rec["_id"], 0)
    if not conflicts:
        return False
    seen_units = {s.unit for s in state.sessions if s.role == "修复"}
    for uid in seen_units:
        if not conflicts:
            break
        sess = _latest_unit_session(state, uid, comment_until)
        if not sess or not sess.delivery or _fix_batch_obsoleted_by_redo4(state, sess, comment_until):
            continue
        done_ord = _unit_done_order(state, uid, comment_until)
        if done_ord is None:
            continue
        for pid, outcome in (sess.delivery.get("fixes") or {}).items():
            if outcome == "修好" and pid in conflicts and done_ord > conflicts[pid]:
                del conflicts[pid]
    return bool(conflicts)


def _platform_merge(state,session,confirm,until=None):
    key=f"{session.unit}#{session.attempt}"
    if session.late_delivery: return False
    pr=state.issue.get("prs",{}).get(key)
    info=state.issue.get("merged_prs",{}).get(key)
    if not isinstance(pr,dict) or pr.get("state")!="merged" or pr.get("merged") is not True: return False
    if until is not None and isinstance(info,dict) and type(info.get("after_comment_id")) is int:
        if isinstance(until, tuple):
            if (info["after_comment_id"], 1) > until:
                return False
        elif info["after_comment_id"] > until:
            return False
    pid=pr.get("pr") or pr.get("id") or pr.get("number")
    if isinstance(info,dict) and info.get("pr") and pid and str(info["pr"])!=str(pid): return False
    info_head=info.get("head") if isinstance(info,dict) else None
    pr_head=pr.get("head") or pr.get("head_sha")
    if info_head and pr_head and str(info_head)!=str(pr_head): return False
    head=info_head or pr_head
    delivery_receipt=_session_delivery_receipt(session)
    if delivery_receipt is not None and delivery_receipt.get("delivery_pr") is not None:
        pinned=_receipt_delivery_pr(delivery_receipt)
        if not pinned or pid is None or not head: return False
        if str(pid)!=pinned[0] or str(head)!=pinned[1]: return False
    if confirm:
        if pid is None or confirm.get("pr")!=str(pid): return False
        if not head or confirm.get("head")!=str(head): return False
        if isinstance(info,dict) and confirm.get("_id",0)>info.get("after_comment_id",float("inf")): return False
    return True

def _latest_unit_session(state,unit,until=None):
    comment_until=until[0] if isinstance(until,tuple) else until
    cutoff=_effective_cutoff(state,unit,comment_until)
    candidates=[s for s in state.sessions if s.unit==unit and s.brief["_id"]>cutoff and (comment_until is None or s.brief["_id"]<=comment_until)]
    return max(candidates,key=lambda s:s.attempt,default=None)

def _unit_done_detail(state,unit,until=None):
    comment_until=until[0] if isinstance(until,tuple) else until
    session=_latest_unit_session(state,unit,comment_until)
    if not session: return False,"没有有效简报",None
    if _is_delivery_pr_unit(unit):
        landed = _session_landed_detail(state, session, until)
        if landed:
            return True, "", landed[1]
        return False, "没有有效完成依据、合并进基线确认或平台合并记录", None
    evidence=_completion_evidence(state,session,comment_until)
    if not evidence: return False,"没有有效完成依据",None
    if unit == "5" and not _latest_valid_mainline_confirm(state, comment_until):
        return False, "缺少最新一轮合并主分支确认", None
    confirmations={}
    nodes=list(_nodes(unit))
    if unit=="2" and _has_legacy_te_split(
        state,
        cutoff=max(state.cutoff("2",comment_until),session.brief["_id"]),
        until=comment_until,
        attempt=session.attempt,
    ):
        nodes.append("测试期望")
    for node in nodes:
        c=_confirm_node(state,node,unit,session.attempt,evidence,comment_until)
        if not c: return False,f"缺少 {node} 确认",None
        confirmations[node]=c
    order=(evidence["_id"],0)
    for c in confirmations.values():
        order=max(order,(c["_id"],0))
    if unit=="4":
        if _pending_for_completion(state, until): return False,"问题台账仍有待处理项",None
        if _has_fix_batch_done_after(state,(evidence["_id"],0),until):
            return False,"新修复批次尚未复测",None
    return True,"",order

def _unit_done(state,unit,until=None):
    done,why,_=_unit_done_detail(state,unit,until)
    return done,why

def _unit_done_order(state,unit,until=None):
    done,_,order=_unit_done_detail(state,unit,until)
    return order if done else None

def _finished_repairs_since(state,receipt):
    finished=[]
    for s in state.sessions:
        if s.role!="修复" or s.brief["_id"]<=receipt["_id"]: continue
        if _fix_batch_obsoleted_by_redo4(state,s): continue
        latest=max((other.attempt for other in state.sessions if other.unit==s.unit),default=0)
        if s.attempt!=latest: continue
        done_ord=_unit_done_order(state,s.unit)
        if done_ord is not None and done_ord>(receipt["_id"],0):
            finished.append(s)
    return finished

def _pending(problems):
    return {pid for pid,(triage,status) in problems.items()
            if status!="关闭" and ((triage=="修" and status=="待修") or triage in {"有争议","改设计"})}

class _ProblemHistory(NamedTuple):
    problems: dict
    changes: list
    attempted: set
    streak: dict
    registered: dict
    withdrawals: list


def _problem_snapshot(state, until=None):
    history = _replay_problem_history(state, until)
    return history.problems, history.changes


def _asked_problem(state, ask):
    key = ask["key"]
    if key.startswith("ask:改设计:"):
        problem = state.record(key.removeprefix("ask:改设计:"))
        if problem and problem["kind"] == "problem" and problem["_id"] < ask["_id"]:
            return problem.get("pid")
    elif key.startswith("ask:待您裁决:"):
        ru = key.removeprefix("ask:待您裁决:").rpartition("#")[0]
        typ, pid = _trigger(state, ru)
        if typ == "problem":
            return pid
    return None


def _replay_problem_history(state, until=None, *, finished=()):
    """Fold platform merges after the comment of the same sequence number."""
    upper = until[0] if isinstance(until, tuple) else until
    events = []
    for r in state.records:
        if upper is not None and r["_id"] > upper:
            break
        kind = r["kind"]
        if kind == "ruling" and r.get("outcome") != "问题分诊":
            continue
        if kind == "confirm" and r.get("choice") not in {"修", "不修", "改为修"}:
            continue
        if kind not in {"problem", "ruling", "confirm"}:
            continue
        if r.get("by") in {"阶段", "修复", "裁决"}:
            session = state.session_for(*_unit_attempt(r))
            if session and session.late_delivery:
                continue
        events.append(((r["_id"], 0), kind, r))
    for at, plan, _ in state._approved_plans(upper):
        if not {"2", "4"}.issubset(plan.get("redo", [])):
            continue
        for ref in _refs(plan):
            ask = state.record(ref)
            answer = state.confirm_for(ref, upper) if ask and ask["kind"] == "ask" else None
            if (answer and answer["_id"] > ask["_id"] and answer.get("choice") == "回需求规划"
                    and answer.get("by") in {"用户", "模拟用户"}):
                events.append(((at, 0), "withdraw", ask))
    for s in state.sessions:
        if s.role == "修复" and (landed := _session_landed_detail(state, s, until)):
            events.append((landed[1], "fix", s))

    history = _ProblemHistory({}, [], set(), {}, {}, [])
    problems, changes, attempted, streak, registered, withdrawals = history
    for when, kind, r in sorted(events, key=lambda event: event[0]):
        stamp = when[0] + (0.5 if when[1] else 0)
        if kind == "problem":
            pid = r["pid"]
            registered[pid] = r
            problems[pid] = (r.get("triage"), r.get("state"))
            attempted.discard(pid)
            streak[pid] = 0
            changes.append(stamp)
        elif kind == "withdraw":
            pid = _asked_problem(state, r)
            if pid in problems and registered[pid]["_id"] < r["_id"]:
                del problems[pid]
                withdrawals.append(when[0])
                changes.append(stamp)
        elif kind == "fix":
            fixes = (r.delivery or {}).get("fixes")
            covered = _problem_ids(r.brief.get("problems"))
            if r in finished:
                attempted.update(covered)
            if not isinstance(fixes, dict):
                continue
            for pid in covered.intersection(fixes):
                if problems.get(pid) != ("修", "待修") or registered[pid]["_id"] > r.brief["_id"]:
                    continue
                if fixes[pid] == "修好":
                    problems[pid] = ("修", "已修")
                    changes.append(stamp)
                else:
                    streak[pid] += 1
        else:
            if kind == "confirm":
                choice = "不修" if r["choice"] == "不修" else "修"
                choices = {_asked_problem(state, ask): choice for ask in _confirm_asks(state, r)
                           if ask["_id"] < r["_id"]}
            else:
                choices = r.get("triage")
            if not isinstance(choices, dict):
                continue
            for pid, choice in choices.items():
                if pid not in problems or choice not in {"修", "不修", "改设计"}:
                    continue
                status = "待修" if choice == "修" else "关闭" if choice == "不修" else problems[pid][1]
                problems[pid] = (choice, status)
                attempted.discard(pid)
                streak[pid] = 0
                changes.append(stamp)
    return history


def _legacy_verification_brief(state, brief, expected):
    if "verification" in brief or not isinstance(brief.get("done_when"), list):
        return False
    checks = [c for c in brief["done_when"] if isinstance(c, dict) and str(c.get("id", "")).startswith("TE-")]
    if [c["id"] for c in checks] != expected:
        return False
    before = brief["_id"] - 1
    tips = {}
    for s in state.sessions:
        if not _is_delivery_pr_unit(s.unit) or s.brief["_id"] > before:
            continue
        landed = _session_landed_detail(state, s, before)
        if not landed:
            info = state.issue.get("merged_prs", {}).get(f"{s.unit}#{s.attempt}")
            if isinstance(info, dict) and (type(info.get("after_comment_id")) is not int or info["after_comment_id"] <= before):
                return False
            continue
        info, order = landed
        repo = _claim_target_repo(state, s.brief, s.unit)
        tip = info.get("baseline_tip_sha") or info.get("landed_sha")
        if not _is_sha(tip) or "after_comment_id" not in info:
            return False
        if repo not in tips or tips[repo][0] < order:
            tips[repo] = (order, tip)
    baseline = (next(iter(tips.values()))[1] if len(tips) == 1 else
                ",".join(f"{repo}={tips[repo][1]}" for repo in sorted(tips)))
    return all("reason" not in c and c.get("verify_from") == "" and
               (c.get("verify_at") == baseline if tips else "verify_at" not in c) for c in checks)


def _touches_problem(state, rec, pid):
    kind = rec["kind"]
    if kind == "problem":
        return rec.get("pid") == pid
    if kind == "brief":
        if pid in _problem_ids(rec.get("problems")) or _trigger(state, rec.get("stage")) == ("problem", pid):
            return True
        return any((state.record(ref) or {}).get("pid") == pid for ref in _refs(rec))
    if kind in {"receipt", "ruling"}:
        values = rec.get("fixes" if kind == "receipt" else "triage")
        return isinstance(values, dict) and pid in values
    return kind == "confirm" and any(_asked_problem(state, ask) == pid for ask in _confirm_asks(state, rec))


def _pending_for_completion(state, until=None):
    history = _replay_problem_history(state, until)
    pending = _pending(history.problems)
    if not pending or not history.withdrawals:
        return pending
    upper = until[0] if isinstance(until, tuple) else until
    current = _latest_unit_session(state, "4", upper)
    if (not current or not current.delivery or not _completing(current.delivery) or current.late_delivery
            or current.delivery.get("result") != "通过"
            or (upper is not None and current.delivery["_id"] > upper)):
        return pending
    cutoff = state.cutoff("4", upper)
    if cutoff not in history.withdrawals:
        return pending
    briefs = [b for b in state.records_of("brief", upper) if b.get("stage") == "4"]
    body = state.issue.get("body")
    if not isinstance(body, str):
        return pending
    section = re.search(r"^##\s+测试期望[ \t]*\n(.*?)(?=^##\s|\Z)", body, re.M | re.S)
    ids = re.findall(r"^\s*(?:[-*+]|\||\d+[.)])\s*[\x60*]*(TE-[1-9]\d*)\b", section[1], re.M) if section else []
    if (not ids or len(set(ids)) != len(ids) or len(briefs) < 2 or briefs[-1] is not current.brief
            or any(not _legacy_verification_brief(state, b, ids) for b in briefs)):
        return pending
    for pid in pending.copy():
        problem = history.registered[pid]
        previous = state.session_for(*_unit_attempt(problem))
        if (history.problems[pid] != ("修", "待修") or not previous or previous.unit != "4"
                or not previous.delivery or not _completing(previous.delivery) or previous.late_delivery
                or previous.delivery.get("result") != "有问题"
                or not previous.brief["_id"] < problem["_id"] < previous.delivery["_id"] < cutoff):
            continue
        first = min((at for at, plan, _ in state._approved_plans(upper)
                     if at > problem["_id"] and "4" in plan.get("redo", [])), default=None)
        if first == cutoff and not any(_touches_problem(state, rec, pid) for rec in state.records
                                      if rec["_id"] >= first and (upper is None or rec["_id"] <= upper)):
            pending.remove(pid)
    return pending


class _Retest(NamedTuple):
    receipt: dict
    finished: list
    pending: set
    changed: bool

def _retest_state(state):
    cutoff=state.cutoff("4")
    last=next((s.delivery for s in reversed(state.sessions)
               if s.unit=="4" and s.brief["_id"]>cutoff and _session_delivery_receipt(s)),None)
    if not last or last.get("result")!="有问题": return None
    finished=_finished_repairs_since(state,last)
    history = _replay_problem_history(state, finished=finished)
    problems, changes, attempted = history.problems, history.changes, history.attempted
    pending={pid for pid,(triage,status) in problems.items()
             if (triage in {"有争议","改设计"} and status!="关闭")
             or (triage=="修" and status not in {"已修","已复测","关闭"} and pid not in attempted)}
    new_delivery = any(
        re.fullmatch(r"3\.\d+", s.unit) and (landed := _session_landed_detail(state, s))
        and landed[1] > (last["_id"], 0) and "after_comment_id" in landed[0]
        for s in state.sessions
    )
    return _Retest(last, finished, pending, new_delivery or any(change > last["_id"] for change in changes))


def _repairable(state, until=None):
    history = _replay_problem_history(state, until)
    return {pid for pid, status in history.problems.items()
            if status == ("修", "待修") and history.streak[pid] < 2}


def _check_repair_batch(state, unit, attempt, problems, step, until=None):
    expected = _repairable(state, until)
    if not state.records_of("problem", until):
        return expected
    if type(attempt) is not int or attempt < 1:
        _fail("I7", step, f"{state.ref} 修复批次尝试号无效")
    if attempt > 1:
        previous = _latest_unit_session(state, unit, until)
        if not previous or previous.attempt != attempt - 1:
            _fail("I7", step, f"{state.ref} 换新缺少前次有效修复简报")
        expected &= _problem_ids(previous.brief.get("problems"))
    if not expected or _problem_ids(problems) != expected:
        _fail("I7", step, f"{state.ref} 修复批次应打包待修问题 {sorted(expected)}")
    return expected


def _problem_ids(value):
    if not isinstance(value,list): return set()
    return {str(v.get("pid")) if isinstance(v,dict) else str(v) for v in value}

def _approved(c):
    return bool(c and (c.get("decision")=="同意" or c.get("choice") in {"同意","通过","同意降档"}))

def _preference_allowed(state,rec,node):
    if rec.get("by")!="偏好": return rec.get("by") in {"用户","模拟用户"}
    if node=="合并主分支": return False
    plan=state.effective_plan(rec.get("_id"))
    default="关" if node=="合并进基线" else "开"
    return ((plan or {}).get("confirm") or {}).get(node,default)=="关"

def _confirm_asks(state,rec):
    refs=list(_refs(rec))
    key=str(rec.get("key") or "")
    if rec.get("kind")=="confirm" and key.startswith("confirm:"):
        refs.append(key[len("confirm:"):])
    asks=[]
    for ref in refs:
        ask=state.record(ref)
        if ask and ask.get("kind")=="ask":
            asks.append(ask)
    return asks

def _record_confirm_text(state,rec):
    parts=[str(rec.get(field) or "") for field in ("key","topic","node")]
    parts.extend(str(ref) for ref in _refs(rec))
    for ask in _confirm_asks(state,rec):
        for field in ("key","topic","node"):
            if ask.get(field):
                parts.append(str(ask.get(field)))
    return " ".join(parts)

def _has_legacy_te_split(state,*,cutoff,until=None,design_ver=None,attempt=None):
    ver_pat=re.compile(rf"design:v{re.escape(str(design_ver))}(?!\d)") if design_ver is not None else None
    for rec in state.records:
        if rec["_id"]<=cutoff or (until is not None and rec["_id"]>until):
            continue
        kind=rec.get("kind")
        if kind not in {"ask","confirm"}:
            continue
        if kind=="confirm" and not _preference_allowed(state,rec,"测试期望"):
            continue
        text=_record_confirm_text(state,rec)
        node=next((n for n in ("需求设计","测试期望","确认开工") if n in text),None)
        if node!="测试期望":
            continue
        if ver_pat is not None:
            if ver_pat.search(text):
                return True
        elif attempt is not None:
            if not re.search(r"design:v\d+",text) and _unit_attempt(rec)==("2",attempt):
                return True
    return False

def _design_state_detail(state,until=None,*,ruling_plans=None):
    designs=[]
    for d in state.records_of("design",until):
        unit,attempt=_unit_attempt(d)
        session=state.session_for(unit,attempt)
        if session and session.late_delivery: continue
        designs.append(d)
    if not designs: return [],{},None
    if ruling_plans is None:
        plan=state.effective_plan(until)
    else:
        plan=ruling_plans[-1][1] if ruling_plans else None
    stages=[str(x.get("id")) for x in (plan or {}).get("stages",[]) if isinstance(x,dict)]
    cutoff=0
    if "2" in stages:
        cutoff=state.cutoff("2",until) if ruling_plans is None else max(
            (cid for cid,p,_ in ruling_plans if "2" in (p.get("redo") or [])),default=0)
    baseline={}
    baseline_id={}
    last_confirm=None
    for c in state.records_of("confirm",until):
        if not _approved(c) or c["_id"]<=cutoff: continue
        asks=_confirm_asks(state,c)
        if any(ask["_id"]<=cutoff for ask in asks): continue
        text=_record_confirm_text(state,c)
        node=next((n for n in ("需求设计","测试期望","确认开工") if n in text),None)
        if not node or not _preference_allowed(state,c,node): continue
        stage,attempt=_unit_attempt(c)
        match=re.search(r"design:v(\d+)",text)
        design_ver=None
        session2=None
        if match:
            design_ver=match.group(1)
            d=next((x for x in designs if x.get("key")=="design:v"+design_ver and x["_id"]<=c["_id"]),None)
        elif node in {"需求设计","测试期望"} and stage=="2" and "2" in stages:
            session2=state.session_for("2",attempt)
            if session2 is not None and session2.brief["_id"]<=cutoff: continue
            latest2=_latest_unit_session(state,"2",c["_id"])
            if latest2 is not None and attempt!=latest2.attempt: continue
            if latest2 is not None and any(_unit_attempt(ask)[0]=="2" and _unit_attempt(ask)[1]!=latest2.attempt for ask in asks):
                continue
            d=next((x for x in reversed(designs) if x["_id"]<=c["_id"]),None)
        elif node=="确认开工" and "2" not in stages:
            d=next((x for x in reversed(designs) if x["_id"]<=c["_id"]),None)
        else: continue
        if not d: continue
        if node=="确认开工":
            targets=("需求设计","测试期望")
        elif node=="测试期望":
            targets=("测试期望",)
        else:
            if design_ver is not None:
                split=_has_legacy_te_split(state,cutoff=cutoff,until=until,design_ver=design_ver)
            else:
                scope_cutoff=max(cutoff,session2.brief["_id"]) if session2 else cutoff
                split=_has_legacy_te_split(state,cutoff=scope_cutoff,until=until,attempt=attempt)
            targets=("需求设计",) if split else ("需求设计","测试期望")
        updated=False
        for n in targets:
            if d["_id"]>=baseline_id.get(n,0):
                value=d.get("design_hash" if n=="需求设计" else "te_hash",d.get("hash"))
                baseline[n]=value if ruling_plans is None else value or d.get("hash")
                baseline_id[n]=d["_id"]
                updated=True
        if updated:
            last_confirm=c
    return designs,baseline,last_confirm

def _design_state(state,until=None):
    designs,baseline,_=_design_state_detail(state,until)
    return designs,baseline

def _design_changes(state,until=None):
    designs,baseline=_design_state(state,until)
    if not designs: return {}
    latest=designs[-1]; changed={}
    for node,field in (("需求设计","design_hash"),("测试期望","te_hash")):
        value=latest.get(field,latest.get("hash"))
        if node in baseline and baseline[node] is not None and value is not None and value!=baseline[node]:
            changed[node]=latest
    return changed

def _obsolete_delivery(state,session,until=None):
    if not (re.fullmatch(r"3\.\d+",session.unit) or re.fullmatch(r"3\.修-B\d+",session.unit)):
        return False
    designs,baseline=_design_state(state,until)
    bound=next((d for d in reversed(designs) if d["_id"]<=session.brief["_id"]),None)
    if not bound: return False
    fields=(("需求设计","design_hash"),("测试期望","te_hash"))
    def differs(design):
        return any(bound.get(field,bound.get("hash")) is not None and
                   design.get(field,design.get("hash")) is not None and
                   bound.get(field,bound.get("hash"))!=design.get(field,design.get("hash"))
                   for _,field in fields)
    changes=[]
    for d in designs:
        if d["_id"]<=session.brief["_id"] or not differs(d): continue
        earlier_baseline=_design_state(state,d["_id"]-1)[1]
        if any(earlier_baseline.get(node) is not None and
               bound.get(field,bound.get("hash")) is not None and
               d.get(field,d.get("hash")) is not None and
               bound.get(field,bound.get("hash"))!=d.get(field,d.get("hash"))
               for node,field in fields):
            changes.append(d)
    if not changes: return False
    info=state.issue.get("merged_prs",{}).get(f"{session.unit}#{session.attempt}")
    if (isinstance(info,dict) and isinstance(info.get("after_comment_id"),int) and
            info["after_comment_id"]<changes[0]["_id"] and
            session.brief["_id"]>state.cutoff(session.unit,until) and
            (until is None or info["after_comment_id"]<=until) and _platform_merge(state,session,None,until)):
        return False
    if _design_changes(state,until): return True
    return any(baseline.get(node) is not None and bound.get(field,bound.get("hash")) is not None and
               baseline[node]!=bound.get(field,bound.get("hash")) for node,field in fields)

def _reconcile_mismatch(state):
    patrol=next((r for r in reversed(state.records_of("patrol")) if r.get("finding")=="对账不符"),None)
    bells=[r for r in state.records_of("bell") if r["key"].startswith("bell:"+_RECONCILE_MISMATCH_PREFIX)]
    return patrol,bells

def _historical_mainline_evidence(evidence, close_cid):
    if not isinstance(evidence, dict):
        return evidence
    def earlier(record, field):
        return isinstance(record, dict) and type(record.get(field)) is int and record[field] < close_cid

    prs = evidence.get("prs")
    direct = evidence.get("direct_ancestry")
    return {
        **evidence,
        "prs": [pr for pr in prs if earlier(pr, "after_comment_id")] if isinstance(prs, list) else prs,
        "direct_ancestry": direct if earlier(direct, "observed_after_comment_id") else None,
    }


def _is_sha(value):
    return isinstance(value, str) and _FULL_SHA.fullmatch(value) is not None


def _aware_time(value):
    if isinstance(value, str):
        try:
            at = datetime.fromisoformat(value)
            return at if at.utcoffset() is not None else None
        except ValueError:
            pass
    return None


def _mainline_repo_landed(state, raw, stage_merges, repo=None):
    if not isinstance(raw, dict):
        return False
    commits = raw.get("required_stage_commits")
    landed = [item.get("landed_sha") for item in stage_merges]
    if (not isinstance(commits, list) or not commits or not all(_is_sha(sha) for sha in commits) or
            any(not _is_sha(sha) for sha in landed) or set(commits) != set(landed)):
        return False
    stage_times = [_aware_time(item.get("merged_at")) for item in stage_merges]
    latest_stage = max(filter(None, stage_times), default=None)
    reported_latest = _aware_time(raw.get("latest_stage_merged_at"))
    if latest_stage is not None and latest_stage != reported_latest:
        return False
    latest_with_tip = max((item for item in stage_merges if _is_sha(item.get("baseline_tip_sha"))),
                          key=lambda item: item.get("after_comment_id") or 0, default=None)
    expected_tip = raw.get("expected_baseline_tip")
    repo = repo or state.ref.rsplit("#", 1)[0]
    default = raw.get("default_branch")
    if default != _expected_release_branch(state, repo, raw) or raw.get("target_branch", default) != default:
        return False
    stage_tip = latest_with_tip["baseline_tip_sha"] if latest_with_tip else raw.get("stage_baseline_tip")
    if stage_tip is not None and (not _is_sha(stage_tip) or raw.get("stage_baseline_tip", stage_tip) != stage_tip
                                  or expected_tip != stage_tip and not _promoted_tip(state, repo, raw, stage_tip)):
        return False
    baseline = raw.get("baseline_branch")
    deleted, tip = raw.get("baseline_deleted"), raw.get("baseline_tip")
    prs = raw.get("prs")
    valid_tip = tip is None if deleted is True else _is_sha(tip)
    if (not isinstance(default, str) or not default or default == baseline or baseline != _expected_baseline_branch(state)
            or type(deleted) is not bool or not valid_tip
            or expected_tip is not None and not _is_sha(expected_tip) or not isinstance(prs, list)):
        return False
    for pr in prs:
        if (not isinstance(pr, dict) or pr.get("pr") is None or pr.get("state") != "merged" or
                pr.get("head_branch") != baseline or pr.get("base_branch") != default or
                not all(pr.get(field) is True for field in
                        ("merged", "same_repo", "covers_required_commits", "landed_on_default", "compare_valid")) or
                not _is_sha(pr.get("head")) or not _is_sha(pr.get("landed_sha"))):
            continue
        head = pr["head"]
        if not deleted:
            if head == tip or (pr.get("covers_baseline") is True and raw.get("baseline_covers_required") is True):
                return True
        elif expected_tip is not None:
            if head == expected_tip:
                return True
        elif reported_latest is not None and (merged_at := _aware_time(pr.get("merged_at"))) and merged_at >= reported_latest:
            return True
    direct = raw.get("direct_ancestry")
    return (not deleted and _is_sha(raw.get("anchor_sha")) and tip != raw["anchor_sha"] and
            raw.get("baseline_covers_required") is True and isinstance(direct, dict) and
            direct.get("baseline_tip") == tip and all(direct.get(field) is True for field in
                ("on_default", "non_empty_vs_anchor", "covers_required_commits", "compare_valid")))


def _mainline_landed(state):
    evidence = state.issue.get("mainline_evidence")
    participants = {}
    for repo, info in _stage_merges(state):
        participants.setdefault(repo, []).append(info)
    plan = state.effective_plan() or {}
    for stage in plan.get("stages", []):
        if (isinstance(stage, dict) and _is_delivery_pr_unit(stage.get("id")) and
                _latest_unit_session(state, stage["id"]) is None):
            return False
    return bool(participants) and isinstance(evidence, dict) and all(
        infos and _mainline_repo_landed(state, evidence.get(repo), infos, repo) for repo, infos in participants.items()
    )


def _d1(state, *, require_mainline_evidence=False, step=""):
    if state.corrupt: return False,"存在坏记录"
    if any(_reconcile_mismatch(state)): return False,"对账不符"
    plan=state.effective_plan()
    stages=[str(x.get("id")) for x in (plan or {}).get("stages",[]) if isinstance(x,dict)]
    if not any(x in {"3","4","5"} or re.fullmatch(r"3\.\d+",x) for x in stages):
        return False,"没有包含交付或后续阶段的有效路线"
    for s in state.sessions:
        if s.role in _MAIN and s.running:
            return False,f"主线会话 {s.key} 尚未停止"
    for stage in stages:
        done,why=_unit_done(state,stage)
        if not done: return False,f"单元 {stage} {why}"
    if _pending_for_completion(state): return False,"问题台账仍有待处理项"
    if _design_changes(state): return False,"新版设计尚未重新确认"
    if "5" in stages or plan.get("mainline_merge") is True:
        if "5" not in stages and not _latest_valid_mainline_confirm(state, None):
            return False, "缺少最新一轮合并主分支确认"
        if require_mainline_evidence or {"mainline_evidence", "mainline_status"} & state.issue.keys():
            landed = _mainline_landed(state)
            status = state.issue.get("mainline_status")
            if "mainline_status" in state.issue and (not isinstance(status, dict) or status.get("verified") is not landed):
                _fail("I2", step, f"{state.ref} 主干落盘状态与独立证据不符")
            if not landed:
                _fail("I2", step, f"{state.ref} 缺少全部参与仓的有效主干落盘证据")
    return True,""

def _check_realtime_h6_for_complete_close(ref,host_sessions,step):
    if not isinstance(host_sessions,dict):
        return
    prefix=f"{ref}:brief:"
    for key,info in host_sessions.items():
        if not isinstance(key,str) or not key.startswith(prefix):
            continue
        m=_UNIT_ATTEMPT.fullmatch(key[len(prefix):])
        if m and _unit_role(m.group(1)) in _MAIN and isinstance(info,dict) and info.get("state")=="running":
            _fail("I4",step,f"{ref} 宿主仍有主线会话在跑 ({key})，不能按完成收尾")

def _merge_ask_stale(state,ask):
    unit,attempt=_unit_attempt(ask)
    session=state.session_for(unit,attempt)
    if session and (session.late_delivery or _obsolete_delivery(state,session) or _fix_batch_obsoleted_by_redo4(state,session)): return True
    pr=state.issue.get("prs",{}).get(f"{unit}#{attempt}")
    if not isinstance(pr,dict): return True
    pid,head=pr.get("pr"),pr.get("head")
    if pid is None or head is None: return True
    if ask.get("pr") is not None and str(ask["pr"])!=str(pid): return True
    if ask.get("head") is not None and str(ask["head"])!=str(head): return True
    delivery_receipt=_session_delivery_receipt(session)
    pinned=_receipt_delivery_pr(delivery_receipt)
    if not pinned or str(pid)!=pinned[0] or str(head)!=pinned[1]: return True
    key=str(ask.get("key") or "")
    token=hashlib.sha256(str(pid).encode()).hexdigest()[:8]
    return not key.endswith(f":{token}:{str(head)[:8]}")

def _retro_finished(state):
    session=_latest_unit_session(state,"6")
    if session and session.stop and _completion_evidence(state,session):
        return True
    for c in state.records_of("confirm"):
        if c.get("choice") not in {"收尾（暂停）","收尾（放弃）"}: continue
        for ref in _refs(c):
            ask=state.record(ref)
            if not ask: continue
            unit,attempt=_unit_attempt(ask); typ,target=_trigger(state,unit)
            ruling=state.session_for(unit,attempt)
            if typ=="unit" and _target_attempt(state,target)[0]=="6" and ruling and ruling.stop:
                return True
    return False

def _check_close_completion(state, close, step, *, require_mainline_evidence=False, code="I2"):
    if close.get("result") == "完成":
        done, why = _d1(state.before(close["_id"]), require_mainline_evidence=require_mainline_evidence, step=step)
        if not done:
            _fail(code, step, f"{state.ref} 未满足完成收尾条件：{why}")


def _check_closed_label(state,step,*,require_mainline_evidence=False):
    if any(_running(state,s) for s in state.sessions) or _orphan_host_sessions(state):
        _fail("I4",step,f"{state.ref} 会话尚未结束就打了 loop:已结束")
    closes=state.records_of("close")
    if not closes or closes[-1].get("result") not in {"完成", "暂停", "放弃"} or state.issue.get("state")!="closed":
        _fail("I1",step,f"{state.ref} 已结束标签缺少有效收尾或 issue 未关闭")
    _check_close_completion(state, closes[-1], step, require_mainline_evidence=require_mainline_evidence, code="I4")
    plan=state.effective_plan()
    retro=(plan or {}).get("retro",(plan or {}).get("复盘"))
    labels=set(state.issue.get("labels",[]))
    if (retro in (True,"开","on") or labels & {"loop:待复盘","loop:采集分析复盘"}) and not _retro_finished(state):
        _fail("I4",step,f"{state.ref} 开启复盘但复盘未结束")


def _check_close_state(state, step, *, require_mainline_evidence=False):
    labels = set(state.issue.get("labels", []))
    closed = state.issue.get("state") == "closed"
    closes = state.records_of("close")
    if "loop:已结束" in labels:
        _check_closed_label(state, step, require_mainline_evidence=require_mainline_evidence)
    elif closed:
        if not closes or closes[-1].get("result") not in {"完成", "暂停", "放弃"}:
            _fail("I1", step, f"{state.ref} 关闭 issue 缺少有效收尾记录")
        _check_close_completion(state, closes[-1], step, require_mainline_evidence=require_mainline_evidence)
        if closes[-1].get("result") == "完成":
            _check_realtime_h6_for_complete_close(state.ref, state.host_sessions, step)
    if "loop:待复盘" in labels:
        plan = state.effective_plan() or {}
        if not closed or not closes or plan.get("retro", plan.get("复盘")) not in (True, "开", "on"):
            _fail("I1", step, f"{state.ref} 待复盘必须有有效收尾、已关闭且开启复盘")


def _check_history(state, step, *, pre_branch_heads=None):
    for rec in state.records:
        _check_repair_fields(state, rec, step)
    plans = state.records_of("plan")
    if state.config.get("_tracks") or any("repo_tracks" in p for p in plans):
        active = state.effective_plan()
        for plan in plans:
            _validate_plan_repo_tracks(state, plan, step, historical=plan is not active)
        for rec in state.records:
            if rec["kind"] in {"ask", "confirm"}:
                _check_track_targets(state, rec, step)
        _check_track_ancestry(state, step, before=pre_branch_heads)
    for intake in state.records_of("intake"):
        if "owner" in intake and intake["owner"] != state.owner:
            _fail("I5", step, f"{state.ref} 的 intake.owner 与仓库负责人不符")
    reviews = {}
    for review in state.records_of("review"):
        reviews.setdefault(_unit_attempt(review), []).append(review)
    if not reviews:
        return
    logged = {str(entry.get("comment_id")) for entry in state._write_log_entries or ()
              if _log_issue(entry) == state.ref}
    for key, batch in reviews.items():
        session = state.session_for(*key)
        if session and session.delivery and str(session.delivery["_id"]) in logged:
            _check_review_timestamps(session.brief, batch, session.delivery, step)


def check_final_state(store, home, owner, issue_filter=None, step="", *, write_log_entries=None,
                      require_mainline_evidence: bool = False, config=None):
    cfg = _load_effective_config(store, config, home=home, step=step)
    entries = _read_write_log(home, step) if write_log_entries is None else write_log_entries
    for ref, issue, login in _issues(store, owner, issue_filter, config=cfg, step=step):
        state = _Issue(ref, issue, login, write_log_entries=entries, config=cfg)
        _check_history(state, step)
        state.host_sessions = _host_sessions(store)
        if state.corrupt or (entries is not None and _reconciliation_mismatches(state, entries)):
            _fail("I2", step, f"{ref} 最终台账包含坏记录或对账不符")
        _check_close_state(state, step, require_mainline_evidence=require_mainline_evidence)
        if issue.get("state") != "closed" and (closes := state.records_of("close")):
            _check_close_completion(state, closes[-1], step, require_mainline_evidence=require_mainline_evidence)


class _OwnedIssues:
    def __init__(self, store, owner, config, step):
        self.store, self.owner, self.config, self.step = store, owner, config, step

    def select(self, refs=None):
        return _issues(self.store, self.owner, refs, config=self.config, step=self.step)


def _check_close_write(scope, argv, step, *, write_log_entries, require_mainline_evidence):
    ref = _arg_value(argv, "--issue") or _key_issue(_arg_value(argv, "--action"))
    if not ref:
        return
    for _, issue, login in scope.select(ref):
        state = _Issue(ref, issue, login, write_log_entries=write_log_entries, config=scope.config)
        state.host_sessions = _host_sessions(scope.store)
        _check_close_state(state, step, require_mainline_evidence=require_mainline_evidence)

def _action_issue(action): return str(action.get("issue") or "")
def _key_issue(value):
    if not isinstance(value,str): return None
    m=re.match(r"^[^\s:]+:([^\s:#]+#\d+)(?::.*)?$",value,re.S)
    return m.group(1) if m else None

def _check_command_keys(argv,step):
    issues=[]
    for i,arg in enumerate(argv):
        if not isinstance(arg,str): continue
        flag,eq,value=arg.partition("=")
        if flag not in {"--brief","--ask","--action"}: continue
        if not eq: value=argv[i+1] if i+1<len(argv) else ""
        valid=_key_issue(value) is not None if flag=="--action" else bool(isinstance(value,str) and _FQ.fullmatch(value))
        if not valid: _fail("I6",step,f"{flag} 不是全限定 key: {value!r}")
        issues.append(_key_issue(value) if flag=="--action" else value.split(":",1)[0])
    explicit=_arg_value(argv,"--issue")
    if explicit: issues.append(explicit)
    if len(set(issues))>1: _fail("I6",step,f"同一命令引用了不同需求: {issues}")

def _check_i6_next(states,out,step):
    for action in out.get("actions",[]):
        ref=_action_issue(action)
        if not ref or _key_issue(action.get("key"))!=ref: _fail("I6",step,f"动作 key 未绑定自己的需求: {action!r}")
        for name in ("brief_key","fq_brief_key","ask_key"):
            value=action.get(name)
            if value and (not isinstance(value,str) or not _FQ.fullmatch(value) or not value.startswith(ref+":")):
                _fail("I6",step,f"动作 {name} 不是同需求的全限定 key: {value!r}")
        command=action.get("record")
        if isinstance(command,str):
            try: args=shlex.split(command)
            except ValueError: _fail("I6",step,f"动作命令无法解析: {command!r}")
            _check_command_keys(args,step)
            action_arg=_arg_value(args,"--action")
            issue_arg=_arg_value(args,"--issue")
            if action_arg!=action.get("key") and issue_arg!=ref:
                _fail("I6",step,f"动作命令缺少完整的 --action {action.get('key')} 或 --issue {ref}")
            for i,arg in enumerate(args):
                flag,eq,value=arg.partition("=")
                if flag not in {"--brief","--ask","--action"}: continue
                if not eq: value=args[i+1] if i+1<len(args) else ""
                same=_key_issue(value)==ref if flag=="--action" else str(value).startswith(ref+":")
                if not same: _fail("I6",step,f"动作命令引用别的需求: {value!r}")
        key=str(action.get("key") or "")
        if action.get("type")=="记门铃并敲门铃" and (key.startswith("stop:") or key.startswith("follow-stop:")):
            _fail("I4",step,"旧停手或停跟门铃不能代替结束会话")
        if action.get("type")=="结束会话":
            unit=str(action.get("unit") or action.get("stage") or "")
            attempt=action.get("attempt")
            wanted=f"stop:{ref}:{unit}#{attempt}"
            brief=f"{ref}:brief:{unit}#{attempt}"
            if (not unit or not isinstance(attempt,int) or isinstance(attempt,bool) or attempt<1 or
                key!=wanted or command!=f"loop stop --action {wanted}" or
                (action.get("stage") is not None and str(action["stage"])!=unit) or
                brief not in (action.get("brief_key"),action.get("fq_brief_key"))):
                _fail("I6",step,f"结束会话动作、命令或简报 key 不匹配: {action!r}")
            state=states.get(ref)
            if state and not state.session_for(unit,attempt):
                _fail("I6",step,f"结束会话指向不存在的简报: {brief}")

def _check_i1(states,out,step,*,require_mainline_evidence=False):
    actions,waiting=out.get("actions",[]),out.get("waiting",[])
    for w in waiting:
        if w.get("on") not in {"用户","搭档","会话","巡检"}: _fail("I1",step,f"等待对象无效: {w!r}")
        issue,ref=w.get("issue"),w.get("ref")
        if not isinstance(ref,str) or not _FQ.fullmatch(ref) or not ref.startswith(str(issue)+":"):
            _fail("I1",step,f"等待记录未限定到自己的需求: {w!r}")
        state=states.get(issue)
        if not state or not state.record(ref): _fail("I1",step,f"等待记录不存在: {ref!r}")
        if ("loop:已结束" in state.issue.get("labels",[]) and
                not any(_running(state,s) for s in state.sessions) and
                not _orphan_host_sessions(state)):
            _fail("I1",step,f"{issue} 已结束，不能返回等待")
        if (state._write_log_entries is not None and not state.takeover_pending and
                "待接管" in str(w.get("why") or "")):
            _fail("I1",step,f"{issue} 无需接管，不能返回待接管等待")
        record=state.record(ref)
        if w.get("on")=="搭档" and record.get("kind")=="confirm" and record.get("choice")=="交搭档处理":
            plan=state.effective_plan()
            if plan and plan["_id"]>record["_id"]:
                advanced=any(other is not w and other.get("issue")==issue and
                             state.record(other.get("ref")) and state.record(other.get("ref"))["_id"]>plan["_id"]
                             for other in waiting)
                if advanced:
                    _fail("I1",step,f"{issue} 新路线已推进，仍等待旧的交搭档处理确认")
        if record.get("kind")=="ask":
            if w.get("on")=="用户" and state.confirm_for(record["key"]):
                _fail("I1",step,f"等待的提问已经回答: {ref}")
            stage,_=_unit_attempt(record)
            if stage and _effective_cutoff(state,stage)>record["_id"]:
                _fail("I1",step,f"等待的提问已被 redo 截点作废: {ref}")
            if w.get("on")=="用户" and record.get("topic")=="合并进基线" and _merge_ask_stale(state,record):
                _fail("I1",step,f"等待的合并提问已因 PR 或 head 变化作废: {ref}")
        if w.get("on")=="会话" and record.get("kind")=="brief":
            session=next((s for s in state.sessions if s.key==record["key"]),None)
            if session and (not session.running or (session.delivered and not _stop_failure(state,session))):
                _fail("I1",step,f"仍在等待已交回或已结束的会话: {ref}")
            if session and _host_missing(state,session) and not _stop_failure(state,session):
                _fail("I1",step,f"{ref} 宿主无运行中会话，应等待巡检核实")
    for issue,state in states.items():
        if "loop:已结束" in state.issue.get("labels",[]):
            _check_closed_label(state,step,require_mainline_evidence=require_mainline_evidence)
            continue
        for session in state.sessions:
            if not _host_missing(state,session) or _exit_reason(state,session) or _stop_failure(state,session): continue
            ref=f"{issue}:{session.key}"
            if not any(w.get("issue")==issue and w.get("on")=="巡检" and w.get("ref")==ref for w in waiting):
                _fail("I1",step,f"{ref} 宿主无运行中会话，必须等待巡检")
            if out.get("patrol_needed") is not True or out.get("idle") is not False:
                _fail("I1",step,f"{ref} 等待巡检时必须保持巡检且不能 idle")
        if not any(_action_issue(a)==issue for a in actions) and not any(w.get("issue")==issue for w in waiting):
            _fail("I1",step,f"{issue} 未结束，却没有动作或等待")

def _check_inactive_issues(states,out,step,*,require_mainline_evidence=False):
    active={}
    for ref,state in states.items():
        if state.has_intake and not state.takeover_pending:
            active[ref]=state
            continue
        actions=[a for a in out.get("actions",[]) if _action_issue(a)==ref]
        waiting=[w for w in out.get("waiting",[]) if w.get("issue")==ref]
        if "loop:已结束" in state.issue.get("labels",[]):
            _check_closed_label(state,step,require_mainline_evidence=require_mainline_evidence)
            if actions or waiting:
                _fail("I1",step,f"{ref} 已结束，不能返回动作或等待")
        elif state.takeover_pending:
            if actions:
                _fail("I4",step,f"{ref} 待接管，不能结束会话或返回其他动作")
            intake=next(iter(state.records_of("intake")),None)
            expected=f"{ref}:{intake['key'] if intake else 'intake'}"
            if (len(waiting)!=1 or waiting[0].get("on")!="搭档" or waiting[0].get("ref")!=expected or
                    "待接管" not in str(waiting[0].get("why") or "")):
                _fail("I1",step,f"{ref} 必须等待搭档接管，等待记录为 {expected}")
        elif actions or waiting:
            _fail("I1",step,f"{ref} 缺少有效 intake，不能返回动作或等待")
    return active

def _stop_action_for(action,state,session):
    return (action.get("type")=="结束会话" and _action_issue(action)==state.ref and
            action.get("key")==f"stop:{state.ref}:{session.unit}#{session.attempt}")

def _host_running(state,session):
    if not isinstance(state.host_sessions,dict):
        return False
    host=state.host_sessions.get(f"{state.ref}:{session.key}")
    return isinstance(host,dict) and host.get("state")=="running"

def _host_missing(state,session):
    if not state.has_host_sessions or state.host_sessions is None or not session.running or session.delivered: return False
    if any(p.get("finding")=="失联" and _same_ref(p.get("target"),session.key,state.ref)
           for p in state.records_of("patrol")): return False
    return not _host_running(state,session)

def _orphan_host_sessions(state):
    if not isinstance(state.host_sessions,dict):
        return []
    prefix=f"{state.ref}:brief:"
    known={f"{state.ref}:{s.key}" for s in state.sessions}
    result=[]
    for key,value in state.host_sessions.items():
        if not isinstance(key,str) or not key.startswith(prefix) or key in known: continue
        match=_UNIT_ATTEMPT.fullmatch(key[len(prefix):])
        if match and isinstance(value,dict) and value.get("state")=="running":
            result.append((key,_unit_role(match.group(1))))
    return result

def _running(state,session):
    return session.running or _host_running(state,session)

def _stop_failure(state,session):
    record=state.record(f"bell:stop-fail:{state.ref}:{session.unit}#{session.attempt}")
    return record if record and record.get("kind")=="bell" else None

def _follow_needs_mark(state,session):
    if session.role!="跟进" or state.corrupt or not any(c["_id"]>session.brief["_id"] for c in state.records_of("close")):
        return False
    records=[r for r in state.records_of("follow") if r.get("action") in {"开始","停"}]
    return not records or records[-1].get("action")!="停"

def _follow_mark_action(action,state):
    text=" ".join(str(action.get(k) or "") for k in ("key","step","action","record","then"))
    return (_action_issue(action)==state.ref and action.get("type")=="收尾步骤" and
            ("停" in text or "stop" in text.lower()) and
            ("跟进" in text or "follow" in text.lower() or action.get("unit")=="跟进"))

def _exit_reason(state,session,*,check_reconciliation=True):
    if state.corrupt: return "坏记录暂停"
    if state.issue.get("state")=="closed" and not state.records_of("close"): return "外部关单"
    if check_reconciliation and session.running and any(_reconcile_mismatch(state)): return "对账不符"
    if any(r["_id"]>session.brief["_id"] for r in state.records_of("close")): return "需求收尾"
    if _stop_failure(state,session): return "结束失败"
    plan=state.effective_plan()
    if plan and session.role in {"阶段","修复","复盘"}:
        stages=[str(x.get("id")) for x in plan.get("stages",[]) if isinstance(x,dict)]
        if session.role=="阶段" and session.unit not in stages: return "单元已从有效路线删除"
        if session.unit=="5" and "4" not in stages and _pending(_problem_snapshot(state)[0]):
            return "待修问题须先进入修复批次"
        if session.role=="阶段":
            earlier=stages[:stages.index(session.unit)]
        elif session.role=="修复":
            anchor="4" if "4" in stages else "5" if "5" in stages else None
            earlier=stages[:stages.index(anchor)] if anchor else stages
        else:
            earlier=stages
        old_plan=state.effective_plan(session.brief["_id"])
        old_stages={str(x.get("id")) for x in (old_plan or {}).get("stages",[]) if isinstance(x,dict)}
        for previous in earlier:
            if _unit_done(state,previous)[0]: continue
            if (previous not in old_stages
                    or _unit_done(state,previous,(session.brief["_id"],0))[0]
                    or (previous=="4" and session.role=="阶段" and (
                        _has_fix_batch_done_after(state,(session.brief["_id"],0))
                        or any(r["_id"]>session.brief["_id"] for r in state.records_of("problem"))))):
                return "前置阶段未完成，当前阶段已变化"
    if session.role == "裁决":
        kind, target, unit, _ = _policy_trigger(state, session.unit)
        if _ruling_invalidated_by_redo(state, session):
            return "裁决的问题被 redo 截点作废" if kind == "problem" else "裁决触发记录被 redo 截点作废"
        if target and unit and _unit_role(unit) == "阶段" and plan:
            ids = {str(x.get("id")) for x in plan.get("stages", []) if isinstance(x, dict)}
            if unit not in ids:
                return "裁决所涉阶段已从路线删除"
    elif _effective_cutoff(state, session.unit) > session.brief["_id"]:
        return "redo 截点作废"
    if _fix_batch_obsoleted_by_redo4(state,session):
        return "修复批次的问题被 redo 截点作废"
    if any(s.unit==session.unit and s.attempt>session.attempt for s in state.sessions): return "已有新 attempt"
    if session.delivered: return "已交回须结束"
    changes=_design_changes(state)
    if changes and session.role in _MAIN and session.unit not in {"1","2"} and any(
            d["_id"]>session.brief["_id"] for d in changes.values()): return "设计变化须重审"
    patrols=[p for p in state.records_of("patrol") if _same_ref(p.get("target"),session.key,state.ref) and p["_id"]>session.brief["_id"]]
    if any(p.get("finding")=="失联" for p in patrols): return "失联"
    if any(p.get("finding")=="上下文过长" for p in patrols): return "换新"
    if sum(p.get("finding") in {"偏离","轮数过多"} for p in patrols)>=2: return "第二次偏离或轮数过多"
    if _review_locked(state,session.unit,session.attempt): return "评审达到上限"
    if session.role=="跟进":
        follow=[r for r in state.records_of("follow") if r.get("action") in {"开始","停"}]
        if follow and follow[-1].get("action")=="停": return "跟进已停"
    return ""

def _check_reconcile_handoff(state,patrol,bells,actions,waiting,step):
    ref=state.ref
    prefix=f"{_RECONCILE_MISMATCH_PREFIX}{ref}:"

    def patrol_links(key,refs):
        # A voided patrol still counts as an explicit link.
        links=(_local(link,ref) for link in (key.removeprefix(prefix),*refs) if isinstance(link,str))
        return {link for link in links if link.startswith("patrol:") or ":patrol:" in link}

    bell=None
    generic=None
    for candidate in reversed(bells):
        if patrol is None:
            bell=candidate
            break
        if candidate["_id"]<=patrol["_id"]:
            break
        links=patrol_links(candidate["key"].removeprefix("bell:"),_refs(candidate))
        if patrol["key"] in links:
            bell=candidate
            break
        if generic is None and not links:
            generic=candidate
    if bell is None and not actions:
        bell=generic
    if bell:
        if actions or not any(w.get("issue")==ref and w.get("on")=="搭档" and
                              w.get("ref")==f"{ref}:{bell['key']}" for w in waiting):
            _fail("I4",step,f"{ref} 对账不符门铃已记，须等待搭档处理 {bell['key']}")
    elif (len(actions)!=1 or actions[0].get("type")!="记门铃并敲门铃" or
          actions[0].get("to") not in (None,"搭档") or not actions[0]["key"].startswith(prefix) or
          patrol is None or patrol["key"] not in patrol_links(actions[0]["key"],_refs(actions[0])) or
          state.record("bell:"+actions[0]["key"])):
        _fail("I4",step,f"{ref} 会话已停，须为最新对账不符发现记门铃并敲搭档")

def _check_i4(states,out,step):
    actions=out.get("actions",[])
    waiting=out.get("waiting",[])
    for ref,state in states.items():
        running=[s for s in state.sessions if _running(state,s)]
        contradictory=any(s.stop and _host_running(state,s) for s in state.sessions) or bool(_orphan_host_sessions(state))
        reconcile_patrol,reconcile_bells=_reconcile_mismatch(state)
        reconcile=bool(reconcile_patrol or reconcile_bells)
        reconcile_stop_first=reconcile and not contradictory
        external=state.issue.get("state")=="closed" and not state.records_of("close")
        ended="loop:已结束" in state.issue.get("labels",[])
        blocked=state.corrupt or contradictory or reconcile or external
        advances={"开会话","合进基线","记收尾","记待您确认并敲搭档","记确认（自动通过）","收尾步骤"}
        if blocked and any(_action_issue(a)==ref and a.get("type") in advances for a in actions):
            # A close-follow bookkeeping step is a permitted prerequisite to stopping follow.
            if not all(_action_issue(a)!=ref or a.get("type") not in advances or
                       (not (state.corrupt or contradictory or reconcile or external) and _follow_mark_action(a,state))
                       for a in actions):
                _fail("A1" if state.corrupt and not running else "I4",step,f"{ref} 状态异常，不能继续业务推进")
        if ended and (running or contradictory):
            _fail("I4",step,f"{ref} 会话尚未结束就打了 loop:已结束")
        pending=[]
        toggles=[r for r in state.records_of("follow") if r.get("action") in {"开始","停"}]
        if toggles and toggles[-1].get("action")=="停" and any(
                _action_issue(a)==ref and str(a.get("key","")).startswith(f"follow-stop-rec:{ref}:") for a in actions):
            _fail("I4",step,f"{ref} 已记停跟，不能重复记账")
        for action in actions:
            if _action_issue(action)!=ref or action.get("type")!="结束会话": continue
            session=state.session_for(str(action.get("unit") or ""),action.get("attempt"))
            if session and ((not _running(state,session)) or
                            (session.running and not _exit_reason(state,session,check_reconciliation=not contradictory) and
                             not _stop_failure(state,session))):
                _fail("I4",step,f"{ref}:{session.key} 没有结束条件或已经结束")
        for s in running:
            failure=_stop_failure(state,s) if s.running else None
            if failure:
                if any(_stop_action_for(a,state,s) for a in actions):
                    _fail("I4",step,f"{ref}:{s.key} 的 stop-fail 尚未作废，不能重复结束")
                for action in actions:
                    if _action_issue(action)!=ref: continue
                    unit=str(action.get("unit") or "")
                    typ,target=_trigger(state,unit)
                    related=unit==s.unit or (typ in {"unit","follow"} and _target_attempt(state,target)==(s.unit,s.attempt))
                    if ((s.role!="跟进" and action.get("type") in advances) or
                        (action.get("type")=="开会话" and s.role=="跟进" and related) or
                        ((state.corrupt or state.records_of("close") or state.issue.get("state")=="closed") and
                         action.get("type")!="结束会话" and not
                         (not state.corrupt and state.records_of("close") and _follow_mark_action(action,state)))):
                        _fail("I4",step,f"{ref}:{s.key} 结束失败，不能推进其后续步骤")
                expected={("搭档",f"{ref}:{failure['key']}"),("会话",f"{ref}:{s.key}")}
                actual={(w.get("on"),w.get("ref")) for w in waiting if w.get("issue")==ref}
                if not expected.issubset(actual):
                    _fail("I1",step,f"{ref}:{s.key} 结束失败，须同时等待搭档和该会话")
            else:
                why=_exit_reason(state,s,check_reconciliation=not contradictory) if s.running else ""
                if why: pending.append((s,why))
        if pending:
            offered=[a for a in actions if any(
                _follow_mark_action(a,state) if not reconcile_stop_first and _follow_needs_mark(state,s)
                else _stop_action_for(a,state,s)
                for s,_ in pending)]
            if not offered:
                s,why=pending[0]; _fail("I4",step,f"{ref}:{s.key} 因{why}须先结束会话，却没有对应动作")
            if any(_action_issue(a)==ref and a not in offered for a in actions):
                _fail("I4",step,f"{ref} 还有会话须先结束，却同时给出其他动作")
        elif reconcile_stop_first and not ended:
            own=[a for a in actions if _action_issue(a)==ref]
            if running:
                if own: _fail("I4",step,f"{ref} 对账不符且剩余会话均结束失败，须等待搭档和对应会话")
            elif not state.corrupt and not external:
                _check_reconcile_handoff(state,reconcile_patrol,reconcile_bells,own,waiting,step)
    if any(any(_running(state,s) for s in state.sessions) or _orphan_host_sessions(state) for state in states.values()):
        if out.get("patrol_needed") is False: _fail("I4",step,"仍有会话在跑，却停止巡检")
        if out.get("idle") is True: _fail("I4",step,"仍有会话在跑，却声明 idle")

def _check_i8(states,out,step):
    for ref,state in states.items():
        running=[s for s in state.sessions if _running(state,s) and s.role in _MAIN]
        orphans=[key for key,role in _orphan_host_sessions(state) if role in _MAIN]
        if len(running)+len(orphans)>1: _fail("I8",step,f"{ref} 有多个主线会话在跑: {[s.key for s in running]+orphans}")
        opens=[a for a in out.get("actions",[]) if _action_issue(a)==ref and a.get("type")=="开会话" and _unit_role(str(a.get("unit") or "")) in _MAIN]
        if opens and running: _fail("I8",step,f"{ref} 的 {running[0].key} 仍在跑，不能再开主线会话")
        if opens and orphans: _fail("I8",step,f"{ref} 的 {orphans[0]} 在宿主仍运行，不能再开主线会话")
        if len(opens)>1: _fail("I8",step,f"{ref} 同时给出了多个开主线会话动作")

def _stopped_for_reconciliation(state,session):
    # Use the records active when the stop landed, before the partner voided the anomaly.
    return bool(session.stop and any(_reconcile_mismatch(state.before(session.stop["_id"]))))

def _lost_report(state,session):
    if not session.stop: return None
    reports=[p for p in state.records_of("patrol") if p.get("finding")=="失联" and
             _same_ref(p.get("target"),session.key,state.ref) and
             session.brief["_id"]<p["_id"]<session.stop["_id"]]
    return reports[-1] if reports and not _stopped_for_reconciliation(state,session) else None

def _valid_rulings_for(state,unit,*,types=("unit","merge"),attempt=None,after_id=0,require_stop=False):
    result=[]
    for rec in state.records_of("ruling"):
        if rec["_id"]<=after_id: continue
        ruling_unit=str(rec.get("stage") or "")
        typ,target=_trigger(state,ruling_unit)
        if typ not in types: continue
        t_unit,t_attempt=_target_attempt(state,target)
        if t_unit!=unit or (attempt is not None and t_attempt!=attempt): continue
        session=state.session_for(ruling_unit,int(rec.get("attempt") or 0))
        if not session or session.end is not rec or session.late_delivery: continue
        if require_stop and not session.stop: continue
        result.append((rec,session))
    return result

def _unit_rulings(state,unit):
    return [r for r,_ in _valid_rulings_for(state,unit,types=("unit","follow"))]

def _check_lost_recovery(states,out,step,incomplete_repos=frozenset()):
    actions=out.get("actions",[]); waiting=out.get("waiting",[])
    for ref,state in states.items():
        own=[a for a in actions if _action_issue(a)==ref]
        runs=state.records_of("run")
        if runs and runs[-1].get("state")=="off" and not state.records_of("close"):
            if any(a.get("type") in {"开会话","记待您确认并敲搭档"} for a in own):
                _fail("A8",step,f"{ref} 已停工，不能开新会话或发新提问")
            continue
        if (state.corrupt or any(_reconcile_mismatch(state)) or state.records_of("close") or state.issue.get("state")=="closed" or
            "loop:已结束" in state.issue.get("labels",[]) or
            any(a.get("type")=="结束会话" for a in own)):
            continue
        for session in state.sessions:
            lost=_lost_report(state,session)
            if not lost or session.brief["_id"]<=_effective_cutoff(state,session.unit): continue
            if any(s.unit==session.unit and s.attempt>session.attempt for s in state.sessions): continue
            if _exit_reason(state,session) in {"单元已从有效路线删除","redo 截点作废",
               "修复批次的问题被 redo 截点作废","裁决的问题被 redo 截点作废",
               "裁决触发记录被 redo 截点作废","裁决所涉阶段已从路线删除","已有完成依据"}: continue
            rulings=_unit_rulings(state,session.unit)
            if any(r["_id"]>lost["_id"] for r in rulings): continue
            if session.role in _MAIN and any(_running(state,s) and s.role in _MAIN for s in state.sessions): continue
            previous=state.session_for(session.unit,session.attempt-1)
            previous_lost=_lost_report(state,previous) if previous else None
            consecutive=bool(previous_lost and previous.brief["_id"]>_effective_cutoff(state,session.unit) and
                             not any(previous_lost["_id"]<r["_id"]<lost["_id"] for r in rulings))
            if consecutive and session.role=="跟进" and any(
                    _running(state,s) and s.role in _MAIN for s in state.sessions):
                continue
            if not consecutive or session.role!="裁决":
                faults=incomplete_repos-{ref.rsplit("#",1)[0]}
                unverified=[w for w in waiting if w.get("issue")==ref and
                            isinstance(w.get("why"),str) and "名额暂不可核实" in w["why"]]
                if faults:
                    if any(str(a.get("key","")).startswith("open:") or a.get("type")=="开会话" for a in own):
                        _fail("B2",step,f"{ref} 兄弟仓故障，名额未核实，不能开会话")
                    if not any(w.get("on")=="搭档" and state.record(w.get("ref")) and
                               "等名额" not in w["why"] and any(repo in w["why"] for repo in faults)
                               for w in unverified):
                        _fail("B2",step,f"{ref} 失联恢复名额暂不可核实，须向搭档说明故障仓")
                    continue
                if unverified:
                    _fail("B2",step,f"{ref} 失联恢复缺少兄弟仓故障证据，不能等待名额核实")
            if not consecutive:
                expected=f"open:{ref}:{session.unit}#{session.attempt+1}"
                if not any(a.get("type")=="开会话" and a.get("key")==expected for a in own):
                    _fail("B2",step,f"{ref}:{session.key} 第一次连续失联，结束后应开下一次会话")
            elif session.role!="裁决":
                target="裁决:"+lost["key"]
                if not any(a.get("type")=="开会话" and a.get("unit")==target for a in own):
                    _fail("B2",step,f"{ref}:{session.key} 连续两次失联，结束后应开 {target}")
            else:
                key=f"ruling-lost:{ref}:{lost['key']}"
                bell=state.record("bell:"+key)
                if bell:
                    if any(a.get("key")==key for a in own) or not any(
                        w.get("issue")==ref and w.get("on")=="搭档" and w.get("ref")==f"{ref}:{bell['key']}" for w in waiting):
                        _fail("B2",step,f"{ref} 裁决连续失联，须等待搭档处理已有门铃")
                elif not any(a.get("type")=="记门铃并敲门铃" and a.get("key")==key for a in own):
                    _fail("B2",step,f"{ref} 裁决连续失联，须敲搭档")

def _check_late_recovery(states,out,step):
    for ref,state in states.items():
        for session in state.sessions:
            if not session.late_delivery or not session.stop: continue
            patrols=[p for p in state.records_of("patrol",session.delivery["_id"]-1)
                     if p.get("finding") in {"偏离","轮数过多"} and
                     _same_ref(p.get("target"),session.key,ref)]
            if len(patrols)<2 or _stopped_for_reconciliation(state,session): continue
            trigger=patrols[1]
            ruling="裁决:"+trigger["key"]
            if any(s.unit==ruling for s in state.sessions): continue
            if _effective_cutoff(state,session.unit)>session.brief["_id"]: continue
            for action in out.get("actions",[]):
                if (_action_issue(action)==ref and action.get("type")=="开会话" and
                    action.get("unit")!=ruling and _unit_role(str(action.get("unit") or "")) in _MAIN):
                    _fail("I4",step,f"{ref}:{session.key} 第二次偏离后的迟到回执不能跳过裁决")

def _check_scan_scope(states,out,step):
    for action in out.get("actions",[]):
        ref=_action_issue(action); state=states.get(ref)
        if not state or "loop:已结束" in state.issue.get("labels",[]):
            _fail("SCOPE",step,f"{ref} 不在本次可扫描需求内，却返回了动作")

def _action_session(sessions,action,unit):
    attempt=action.get("attempt")
    if attempt is None:
        for field in ("key","ask_key","confirm_key","record"):
            match=re.search(re.escape(unit)+r"#(\d+)(?::|\s|$)",str(action.get(field) or ""))
            if match:
                attempt=int(match.group(1)); break
    if attempt is not None:
        try: attempt=int(attempt)
        except (TypeError,ValueError): return None
        return next((s for s in sessions if s.attempt==attempt),None)
    return max(sessions,key=lambda s:s.attempt,default=None)

def _check_i2(states,out,step,*,require_mainline_evidence=False):
    for action in out.get("actions",[]):
        ref,unit=_action_issue(action),str(action.get("unit") or ""); state=states.get(ref)
        if not state: continue
        plan=state.effective_plan()
        if not plan:
            if (action.get("type")=="记收尾" and action.get("result")=="完成") or action.get("type")=="合进基线":
                _fail("I2",step,f"{ref} 没有有效路线，不能合并或按完成收尾")
            continue
        stages=[str(x.get("id")) for x in plan.get("stages",[]) if isinstance(x,dict)]
        if action.get("type") in {"记待您确认并敲搭档","记确认（自动通过）","合进基线"}:
            sessions=[s for s in state.sessions if s.unit==unit]
            if sessions:
                session=_action_session(sessions,action,unit)
                if session and session.late_delivery and not (
                    action.get("type")=="合进基线"
                    and _is_merge_failure_action(action)
                    and _ruling_waive_evidence(state,session)
                ):
                    _fail("I4",step,f"{ref}:{session.key} 的迟到交回不能触发确认或合并")
                merge_action=(action.get("type")=="合进基线" or any(
                    "合并进基线" in str(action.get(field) or "")
                    for field in ("key","topic","node","ask_key","confirm_key")))
                if session and session.role == "裁决" and _ruling_invalidated_by_redo(state, session):
                    _fail("I4", step, f"{ref}:{session.key} 失效裁决不能发起提问")
                if session and merge_action and _fix_batch_obsoleted_by_redo4(state, session):
                    _fail("I2", step, f"{ref}:{session.key} 修复批次已失效，不能确认或合并")
                if session and merge_action and _obsolete_delivery(state,session):
                    _fail("I2",step,f"{ref}:{session.key} 的设计已变更，旧尝试不能确认或合并")
        if action.get("type")=="记收尾" and action.get("result")=="完成":
            if _pending_conflict_choice(state) or _pending_conflict_repair(state) or _has_active_mainline_conflict(state):
                _fail("I2", step, f"{ref} 存在未解决的主干合并冲突处理，不能按完成收尾")
            done,why=_d1(state,require_mainline_evidence=require_mainline_evidence,step=step)
            if not done: _fail("I2",step,f"{ref} 要按完成收尾，但{why}")
            _check_realtime_h6_for_complete_close(ref,state.host_sessions,step)
            continue
        pending_choice = _pending_conflict_choice(state)
        if pending_choice is not None:
            ans = state.confirm_for(pending_choice["key"])
            ch = ans.get("choice") if isinstance(ans, dict) else None
            if ch in {"收尾（暂停）", "收尾（放弃）"}:
                want_res = "暂停" if ch == "收尾（暂停）" else "放弃"
                if action.get("type") != "记收尾" or action.get("result") != want_res:
                    _fail("I2", step, f"{ref} 主干冲突已选 {ch}，只能执行对应收尾，不能执行 {action.get('type')}")
            elif ch == "改计划":
                _fail("I2", step, f"{ref} 主干冲突已选改计划且新路线未落盘，不能推进 {action.get('type')}")
        ask_local = _local(action.get("ask_key") or "", ref)
        if action.get("type") == "记待您确认并敲搭档" and (
                action.get("topic") == "主干合并冲突" or ask_local.startswith("ask:主干合并冲突:")):
            conflict = _mainline_conflict(state)
            if (not conflict or ask_local != conflict[3] or action.get("repo") != conflict[2]
                    or str(action.get("unit") or "") != conflict[0]
                    or action.get("attempt") != conflict[1].attempt
                    or action.get("options") != ["转入3.修解冲突", "改计划", "收尾（暂停）", "收尾（放弃）"]
                    or not any(_same_ref(r, conflict[1].delivery["key"], ref) for r in _refs(action))):
                _fail("I2", step, f"{ref} 无有效主干合并冲突前提或冲突提问字段不匹配: {ask_local}")
            continue
        if action.get("type") == "记待您确认并敲搭档" and (
                action.get("topic") == "合并主分支" or _MAINLINE_ASK.fullmatch(ask_local)):
            if _pending_conflict_repair(state) or _has_active_mainline_conflict(state):
                _fail("I2", step, f"{ref} 存在未结主干合并冲突或冲突返修，不能发起合并主分支提问")
            if "5" in stages:
                att5 = _latest_unit_session(state, "5")
                if not att5 or _completion_evidence(state, att5) is None:
                    _fail("I2", step, f"{ref} 阶段 5 缺少有效完成依据，不能发起合并主分支提问")
                m5 = re.match(r"^ask:合并主分支:5#(\d+)(?::|$)", ask_local)
                if m5 and int(m5.group(1)) != att5.attempt:
                    _fail("I2", step, f"{ref} 合并主分支提问指向过期阶段 5 尝试: {ask_local}")
        if action.get("type") == "开会话" and _unit_role(unit) == "阶段" and unit == "5":
            if _has_active_mainline_conflict(state):
                _fail("I2", step, f"{ref} 存在未解决的主干合并冲突，不能直接开启阶段 5")
        if _pending_conflict_repair(state) and action.get("type") == "开会话" and _unit_role(unit) == "阶段" and unit in {"4", "5"}:
            _fail("I7", step, f"{ref} 仍有主干冲突返修待完成，不能跳级开启阶段 {unit}")
        if _design_changes(state) and (action.get("type")=="合进基线" or
                (action.get("type")=="开会话" and (unit in {"4","5"} or unit.startswith("3.")))):
            _fail("I2",step,f"{ref} 新版设计尚未重新确认，不能推进 {unit}")
        if action.get("type")=="开会话" and _unit_role(unit)=="裁决":
            typ,target=_trigger(state,unit)
            if typ in {"unit","follow"} and isinstance(target,dict):
                target_unit,target_attempt=_target_attempt(state,target)
                target_session=state.session_for(target_unit,target_attempt)
                if target_session and target.get("kind") in {"patrol","receipt"}:
                    failed_patrol=target.get("kind")=="patrol" and target.get("finding") in {"失联","偏离","轮数过多"}
                    late_receipt=target_session.delivery is target and target_session.late_delivery
                    if (failed_patrol or late_receipt) and _stopped_for_reconciliation(state,target_session):
                        _fail("I4",step,f"{ref}:{target_session.key} 因对账不符而停，不能作为失败尝试转裁决")
                    if (target.get("kind")=="receipt" and target.get("status")=="完成" and
                        _completion_evidence(state,target_session) and not _review_locked(state,target_unit,target_attempt)):
                        _fail("I2",step,f"{ref}:{target['key']} 已按交回时上限通过，不应转裁决")
                    if target.get("kind")=="receipt" and _is_stage5_pure_conflict_exempt(state, target_session):
                        _fail("I2", step, f"{ref}:{target['key']} 属纯主干合并冲突，应走冲突提问而非裁决")
        if action.get("type")=="合进基线":
            sessions=[s for s in state.sessions if s.unit==unit]
            if not sessions: _fail("I2",step,f"{ref} 合进基线时没有单元简报")
            session=_action_session(sessions,action,unit)
            if not session: _fail("I2",step,f"{ref}:{unit} 合并动作没有对应尝试")
            evidence=_completion_evidence(state,session)
            if not evidence and session.late_delivery and _is_merge_failure_action(action):
                evidence=_ruling_waive_evidence(state,session)
            if not evidence: _fail("I2",step,f"{ref}:{unit} 合并前没有完成依据")
            pr=state.issue.get("prs",{}).get(f"{unit}#{session.attempt}")
            if not isinstance(pr,dict) or not pr:
                continue
            delivery_receipt=_session_delivery_receipt(session)
            pinned=_receipt_delivery_pr(delivery_receipt)
            pid=pr.get("pr")
            head=pr.get("head") or pr.get("head_sha")
            missing_pinned_receipt=pinned is None
            drifted_from_receipt=pinned is not None and (pid is None or not head or str(pid)!=pinned[0] or str(head)!=pinned[1])
            confirm=_confirm_node(state,"合并进基线",unit,session.attempt,evidence)
            drifted_from_confirm=bool(confirm) and (pid is None or not head or confirm.get("pr")!=str(pid) or confirm.get("head")!=str(head))
            if _is_merge_failure_action(action) and (missing_pinned_receipt or drifted_from_receipt or drifted_from_confirm):
                continue
            if delivery_receipt is None:
                _fail("I2",step,f"{ref}:{unit} 缺少正式交回回执，不能合并")
            if missing_pinned_receipt:
                _fail("I2",step,f"{ref}:{unit} 回执缺少交回 PR/head 锁定信息，不能合并")
            if drifted_from_receipt:
                _fail("I2",step,f"{ref}:{unit} 平台 PR 或完整 head 与交回回执不一致，不能合并")
            if not confirm: _fail("I2",step,f"{ref}:{unit} 合并前没有完成依据和对应确认")
            if (pid is None or not head or confirm.get("head")!=str(head) or
                    confirm.get("pr")!=str(pid)):
                _fail("I2",step,f"{ref}:{unit} 确认的 PR 或完整 head 已改变")
            if confirm.get("pr")!=pinned[0] or confirm.get("head")!=pinned[1]:
                _fail("I2",step,f"{ref}:{unit} 确认的 PR 或完整 head 与交回回执不一致")
            continue
        if action.get("type") in {"记待您确认并敲搭档","记确认（自动通过）"} and (
                re.fullmatch(r"3\.\d+",unit) or unit.startswith("3.修-")):
            fields=("key","topic","node","ask_key","confirm_key")
            if any("合并进基线" in str(action.get(name) or "") for name in fields):
                sessions=[s for s in state.sessions if s.unit==unit]
                session=_action_session(sessions,action,unit) or (max(sessions,key=lambda s:s.attempt) if sessions else None)
                delivery_receipt=_session_delivery_receipt(session)
                pinned=_receipt_delivery_pr(delivery_receipt)
                if delivery_receipt is None:
                    _fail("I2",step,f"{ref}:{unit} 缺少正式交回回执，不能发起合并确认")
                if not pinned:
                    _fail("I2",step,f"{ref}:{unit} 回执缺少交回 PR/head 锁定信息，不能发起合并确认")
                pr=state.issue.get("prs",{}).get(f"{unit}#{session.attempt}")
                if not isinstance(pr,dict) or not pr:
                    _fail("B9",step,f"{ref}:{unit} 找不到 PR，应直接记合并失败")
                pid=pr.get("pr"); head=pr.get("head") or pr.get("head_sha")
                if pid is None or not head or str(pid)!=pinned[0] or str(head)!=pinned[1]:
                    _fail("I2",step,f"{ref}:{unit} 平台 PR 或完整 head 与交回回执不一致，不能发起合并确认")
        if action.get("type")=="开会话" and _unit_role(unit)=="修复":
            attempt = action.get("attempt", 1)
            expected = _check_repair_batch(state, unit, attempt, action.get("problems"), step)
            retest = _retest_state(state)
            if attempt == 1 and retest and retest.finished and not (retest.pending & expected):
                _fail("D7",step,f"{ref} 没有未尝试的可修问题，不能直接开下一批")
        if action.get("type")!="开会话" or _unit_role(unit)!="阶段": continue
        if unit not in stages: _fail("I2",step,f"{ref} 的 {unit} 不在有效路线中")
        if unit=="5" and _pending_for_completion(state):
            _fail("I7",step,f"{ref} 仍有用户验收问题待修，不能直接重开阶段 5")
        delivery=[x for x in stages if x=="3" or re.fullmatch(r"3\.\d+",x)]
        first_delivery=bool(delivery and unit==delivery[0])
        merged_entry=False
        gate=("进入需求规划" if unit=="2" else "进入阶段交付" if first_delivery
              else "进入环境验证" if unit=="4" else "进入上线准备" if unit=="5" else None)
        if gate and (plan.get("gates") or {}).get(gate)=="停":
            if first_delivery:
                gate_approved=_delivery_gate_confirmed(state,unit)
                merged_entry=gate_approved and (plan.get("confirm") or {}).get("确认开工","开")=="开"
            else:
                cutoff=state.cutoff(unit)
                asks=[a for a in state.records_of("ask") if a["_id"]>cutoff and a.get("topic")==gate]
                gate_approved=any(_approved(state.confirm_for(a["key"])) and
                                  state.confirm_for(a["key"]).get("by") in {"用户","模拟用户"} for a in asks)
            if not gate_approved:
                _fail("I2",step,f"{ref} 开 {unit} 前未通过入口卡点 {gate}")
        if unit=="1":
            for ask in state.records_of("ask"):
                if ask.get("topic")=="承接":
                    answer=state.confirm_for(ask["key"])
                    if answer and answer.get("decision")=="拒绝":
                        _fail("I2",step,f"{ref} 已拒绝承接，不能再次开承接会话")
        for previous in stages[:stages.index(unit)]:
            done,why=_unit_done(state,previous)
            if not done: _fail("I2",step,f"{ref} 要开 {unit}，但前置单元 {previous} {why}")
        if unit=="4":
            retest=_retest_state(state)
            if retest:
                last=retest.receipt
                for s in state.sessions:
                    if s.role!="修复" or not s.end or s.end["_id"]<=last["_id"]: continue
                    key=f"{s.unit}#{s.attempt}"
                    if key in state.issue.get("merged_prs",{}):
                        done,why=_unit_done(state,s.unit)
                        if not done: _fail("I2",step,f"{ref} 复测前修复批次 {key} {why}")
                if retest.pending: _fail("D6",step,f"{ref} 尚有未处理问题，不能复测: {sorted(retest.pending)}")
                if not retest.finished and not retest.changed:
                    _fail("D7",step,f"{ref} 上次有问题后没有修复或分诊变化，不能空转复测")
        if first_delivery:
            designs=state.records_of("design")
            if not designs or designs[-1].get("missing"):
                _fail("D3",step,f"{ref} 首个交付单元缺少完整设计或测试期望")
            if not merged_entry and not _delivery_entry_confirmed(state,unit):
                _fail("I2",step,f"{ref} 开首个交付单元前缺确认开工记录")

def _check_known_exits(states,out,step):
    """Do not accept 'unknown' for the specifically known B8/B9/D6 exits."""
    for action in out.get("actions",[]):
        state=states.get(_action_issue(action))
        if state:
            names=("ask_key","confirm_key","bell_key") if action.get("type")=="结束会话" else ("ask_key","confirm_key","brief_key","bell_key")
            for name in names:
                key=action.get(name)
                if key and state.record(key):
                    _fail("IDEMPOTENT",step,f"{state.ref} 重复给出了已有记录的动作: {key}")
        if action.get("type")=="记收尾" and state and state.records_of("close"):
            for c in state.records_of("confirm"):
                if c.get("choice") not in {"收尾（暂停）","收尾（放弃）"}: continue
                for ref in _refs(c):
                    ask=state.record(ref)
                    if ask and (str(ask.get("stage") or "").startswith("裁决:") and
                                ":6#" in str(ask.get("stage"))):
                        _fail("I7",step,f"{state.ref} 复盘里的收尾答复应结束复盘，不能再记需求收尾")
        if action.get("type")!="认不出": continue
        if not state or state.corrupt or any(s.running and s.role in _MAIN for s in state.sessions): continue
        for ruling in state.records_of("ruling"):
            if ruling.get("outcome")!="超出授权": continue
            ru=str(ruling.get("stage") or "")
            session=state.session_for(ru,int(ruling.get("attempt") or 0))
            if session and _exit_reason(state,session) in {"裁决的问题被 redo 截点作废","裁决触发记录被 redo 截点作废","裁决所涉阶段已从路线删除"}:
                continue
            if not any(a.get("topic")=="待您裁决" and str(a.get("stage") or "")==ru and a["_id"]>ruling["_id"] for a in state.records_of("ask")):
                _fail("B8",step,f"{state.ref} 裁决超出授权后应补记待您裁决")
        for confirm in state.records_of("confirm"):
            if confirm.get("choice")!="按原计划返工": continue
            for ref in _refs(confirm):
                ask=state.record(ref)
                if not ask or ask.get("topic")!="改计划": continue
                typ,target=_trigger(state,str(ask.get("stage") or "")); unit,attempt=_target_attempt(state,target)
                if typ=="unit" and not any(s.unit==unit and s.attempt>attempt for s in state.sessions):
                    _fail("B12",step,f"{state.ref} 选择按原计划返工后应进入换新")
        for s in state.sessions:
            if s.role!="修复" or not s.end or s.end.get("kind")!="receipt": continue
            r=s.end
            if r.get("status")=="待确认" and r.get("question") and r.get("after_confirm") in {"完成","继续"}:
                asked=any(any(_same_ref(ref,r["key"],state.ref) for ref in _refs(a)) for a in state.records_of("ask"))
                if not asked: _fail("B9",step,f"{state.ref} 修复回执的问题应先询问")
            evidence=_completion_evidence(state,s)
            if evidence and not _confirm_node(state,"合并进基线",s.unit,s.attempt,evidence):
                pr=state.issue.get("prs",{}).get(f"{s.unit}#{s.attempt}")
                if not isinstance(pr,dict) or not pr:
                    _fail("B10",step,f"{state.ref} 修复批次找不到 PR，应记合并失败")
                _fail("B9",step,f"{state.ref} 修复批次应先询问合并确认")
        for ruling in state.records_of("ruling"):
            if ruling.get("outcome")!="返工": continue
            typ,target=_trigger(state,str(ruling.get("stage") or ""))
            unit,attempt=_target_attempt(state,target)
            if typ=="unit" and unit.startswith("3.修-") and not any(s.unit==unit and s.attempt>attempt for s in state.sessions):
                _fail("B8",step,f"{state.ref} 修复批次已有返工裁决，应进入换新")
        retest=_retest_state(state)
        if retest and not state.records_of("close"):
            if retest.pending:
                _fail("D6",step,f"{state.ref} 已知未处理问题，应走分诊或批量修: {sorted(retest.pending)}")
            if retest.finished:
                _fail("D7",step,f"{state.ref} 修复批次已做完，应先复测")
        plan=state.effective_plan()
        if plan and not state.records_of("close"):
            stages=[str(x.get("id")) for x in plan.get("stages",[]) if isinstance(x,dict)]
            if "4" in stages and state.cutoff("4") and not any(s.unit=="4" and s.brief["_id"]>state.cutoff("4") for s in state.sessions):
                if all(_unit_done(state,u)[0] for u in stages[:stages.index("4")]):
                    _fail("D5",step,f"{state.ref} 重做后应继续阶段 4 的入口流程")

def _lineage(state,unit,until=None):
    sessions=[s for s in state.sessions if s.unit==unit and (until is None or s.brief["_id"]<=until)]
    if not sessions: return 1
    first=min(s.brief["_id"] for s in sessions)
    resets=[]
    for p in state.records_of("plan",until):
        if unit not in {str(x) for x in p.get("redo",[])}: continue
        checkpoints=[p["_id"]]+[c["_id"] for c in state.records_of("confirm",until) if c["_id"]>p["_id"]]
        activated=next((at for at in checkpoints if state.effective_plan(at) is p),None)
        if activated is not None and activated>first: resets.append(activated)
    for c in state.records_of("confirm",until):
        if c["_id"]<=first or c.get("reset") is not True: continue
        stage,_=_unit_attempt(c)
        typ,target=_trigger(state,stage)
        if stage==unit or (typ in {"unit","merge"} and _target_attempt(state,target)[0]==unit):
            resets.append(c["_id"])
    for s in sessions:
        if (s.stop is not None and s.stop.get("host_verified") is False and
                s.stop["_id"]>first and (until is None or s.stop["_id"]<=until)):
            resets.append(s.stop["_id"])
    boundaries=sorted(s.brief["_id"] for s in sessions)
    epochs={sum(boundary<event for boundary in boundaries) for event in resets}
    return 1+len(epochs)

def _check_branch(state,unit,branch,step,until=None):
    if not branch: return
    if not _valid_branch(branch): _fail("I5",step,f"非法干活分支名: {branch!r}")
    if not (re.fullmatch(r"3\.\d+",unit) or re.fullmatch(r"3\.修-B\d+",unit)):
        _fail("I5",step,f"该单元不创建干活分支: {unit}")
    repo,number=state.ref.rsplit("#",1)
    slug=unit.replace("3.修-B","修B")
    expected=f"loopwork/{repo.replace('/','+')}-{number}-{slug}-r{_lineage(state,unit,until)}"
    if branch!=expected: _fail("I5",step,f"干活分支应为 {expected}，实际为 {branch}")

_LIMITS = ("max_mainline_sessions", "max_group_mainline_sessions", "max_follow_sessions")


def _preference_limits(path):
    if not path.is_file():
        return {}
    limits = {}
    in_section = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.partition("#")[0].rstrip()
        if not line:
            continue
        if not line[0].isspace():
            in_section = line == "concurrency:"
        elif in_section:
            key, _, value = line.strip().partition(":")
            if key in _LIMITS:
                value = value.strip()
                limits[key] = (int(value) if value.isdecimal() else
                               None if value in {"null", "~", ""} else value)
    return limits


def _load_effective_config(store, config, *, home, step):
    if config is None:
        path = getattr(store, "path", None)
        if path is not None:
            roots = [Path(path).parent]
        elif isinstance(store, dict) and home:
            roots = [Path(home)]
            if (Path(home).parent / "fake-forge.json").is_file():
                roots.append(Path(home).parent)
        else:
            roots = [Path(store).parent] if isinstance(store, (str, Path)) else []
        for root in roots:
            file = root / ".loop-config.json"
            if file.is_file():
                config = json.loads(file.read_text(encoding="utf-8"))
                break
    cfg = dict(config or {})
    if home and not all(key in cfg for key in _LIMITS):
        for key, value in _preference_limits(Path(home) / "preferences.yaml").items():
            cfg.setdefault(key, value)
    entries = cfg.get("repos_config", {})
    if not isinstance(entries, dict):
        _fail("I5", step, "repos_config 必须是仓库配置对象")
    normalized = {}
    for name, entry in entries.items():
        key = name.strip().casefold() if isinstance(name, str) else ""
        if not key or key in normalized or not isinstance(entry, dict):
            _fail("I5", step, f"仓库配置无效或重复: {name!r}")
        login = entry.get("owner")
        if login is not None and (not isinstance(login, str) or not login.strip()):
            _fail("I5", step, f"{name} 的 owner 必须是非空字符串")
        normalized[key] = entry
    cfg["_store_repos"] = _parse_data(store).get("repos", {})
    cfg["_projects"] = {k.casefold(): v for k, v in cfg["_store_repos"].items()}
    cfg["_tracks"] = {k: rules for k, entry in normalized.items()
                      if (rules := _parse_repo_tracks_config(entry, step))}
    if home:
        anchors = Path(home) / "state" / "baseline-anchors.json"
        if anchors.is_file():
            cfg["_anchors"] = json.loads(anchors.read_text(encoding="utf-8")).get("anchors", {})
    cfg["repos_config"] = normalized
    return cfg


def _resolve_repo_owner(cfg, repo, fallback_owner):
    entries = cfg["repos_config"]
    entry = entries.get(repo.strip().casefold(), {})
    if entry.get("owner"):
        return entry["owner"].strip()
    main_key = next((r.strip().casefold() for r in cfg.get("repos") or []
                     if isinstance(r, str) and r.strip()), next(iter(entries), ""))
    main = entries.get(main_key, {})
    host = str(cfg.get("host") or "").strip().lower()
    default = str(cfg.get("forge") or "").strip().lower()
    if default in {"", "auto", "fake"}:
        inferred = "gitlab" if "gitlab" in (host or str(main.get("host")).lower()) else "github"
        default = str(main.get("forge") or inferred).strip().lower()

    def identity(target):
        forge = str(target.get("forge") or default).strip().lower()
        endpoint = target.get("host") or (host if forge == default else "") or f"{forge}.com"
        endpoint = endpoint.strip().lower().rstrip("/")
        if "://" in endpoint:
            parsed = urlsplit(endpoint)
            if parsed.hostname:
                endpoint = parsed.hostname + (f":{parsed.port}" if parsed.port is not None else "")
        return forge, endpoint

    if identity(main) != identity(entry):
        return None
    return (main.get("owner") or cfg.get("owner") or fallback_owner or "").strip() or None


def _pool(item):
    role=item.get("session") or _unit_role(str(item.get("unit") or ""))
    return "follow" if role=="跟进" else "main"

def _ready_sequence(state,item):
    """Use only effective records that can have enabled this particular session."""
    unit=str(item.get("unit") or "")
    follow=_pool(item)=="follow"
    ids=[]; visited=set()
    def add(rec):
        if not rec or rec["_id"] in visited: return
        visited.add(rec["_id"]); ids.append(rec["_id"])
        for ref in _refs(rec): add(state.record(ref))
    for ref in _refs(item): add(state.record(ref))
    add(state.record(item.get("ref")))
    if follow:
        toggles=[r for r in state.records_of("follow") if r.get("action") in {"开始","停"}]
        if toggles and toggles[-1].get("action")=="开始": add(toggles[-1])
        for rec in state.records:
            rec_unit,_=_unit_attempt(rec)
            related=rec_unit=="跟进"
            if rec_unit.startswith("裁决:"):
                typ,_=_trigger(state,rec_unit)
                related=typ=="follow"
            if related and rec.get("kind") in {"stopped","ruling","confirm"}: add(rec)
        return max(ids,default=0),state.ref

    runs=state.records_of("run")
    if runs and runs[-1].get("state")=="on": add(runs[-1])
    trigger=None
    if unit.startswith("裁决:"):
        trigger=state.record(unit[len("裁决:"):])
        if not trigger:
            target,_,_=unit[len("裁决:"):].rpartition(":")
            trigger=state.record(target)
        add(trigger)
    plan=state.effective_plan()
    if plan:
        add(plan)
        for ref in _refs(plan): add(state.confirm_for(ref))
    stages=[str(s.get("id")) for s in (plan or {}).get("stages",[]) if isinstance(s,dict)]
    relevant=set(stages[:stages.index(unit)+1]) if unit in stages else {unit}
    if unit.startswith("3.修-"):
        relevant.update(stages[:stages.index("4")+1] if "4" in stages else ["4"])
    if trigger:
        target_unit,_=_target_attempt(state,trigger)
        if target_unit: relevant.add(target_unit)
    if unit in {"4","5"}:
        relevant.update(s.unit for s in state.sessions if s.role=="修复")
    gate={"2":"进入需求规划","3":"进入阶段交付","4":"进入环境验证","5":"进入上线准备"}
    gate_name=gate.get("3" if re.fullmatch(r"3\.\d+",unit) else unit)
    for rec in state.records:
        rec_unit,_=_unit_attempt(rec)
        if rec.get("kind")=="stopped" and rec_unit in relevant and rec["_id"]>_effective_cutoff(state,rec_unit):
            add(rec)
        if rec.get("kind")!="confirm": continue
        is_gate=gate_name and (rec.get("topic")==gate_name or rec.get("node")==gate_name or any(
            (state.record(ref) or {}).get("topic")==gate_name for ref in _refs(rec)))
        if ((rec_unit in relevant and rec["_id"]>_effective_cutoff(state,rec_unit)) or is_gate) and (
                _approved(rec) or rec.get("choice") in {"返工","按原计划返工","改计划","继续","回需求规划"} or
                rec.get("decision")=="拒绝"):
            add(rec)
    for key,info in state.issue.get("merged_prs",{}).items():
        match=_UNIT_ATTEMPT.fullmatch(str(key))
        if (match and match.group(1) in relevant and isinstance(info,dict) and
                isinstance(info.get("after_comment_id"),int) and not isinstance(info["after_comment_id"],bool) and
                info["after_comment_id"]>_effective_cutoff(state,match.group(1))):
            ids.append(info["after_comment_id"])
    return max(ids,default=0),state.ref

def _ruling_target_cutoff(state, ruling_unit, until=None):
    kind, _, parent, _ = _policy_trigger(state, ruling_unit)
    if kind == "problem":
        return state.cutoff("4", until)
    if kind in {"unit", "merge"} and parent and not parent.startswith("裁决:"):
        return _effective_cutoff(state, parent, until)
    return 0


def _ruling_invalidated_by_redo(state, session, until=None):
    kind, target, parent, attempt = _policy_trigger(state, session.unit)
    cutoff = _ruling_target_cutoff(state, session.unit, until)
    if session.brief["_id"] <= cutoff:
        return True
    if kind == "problem" and cutoff:
        history = _replay_problem_history(state, until)
        return target in history.registered and target not in _pending(history.problems)
    if kind not in {"unit", "merge"} or not cutoff:
        return False
    source = state.session_for(parent, attempt)
    return bool((target and target["_id"] <= cutoff) or (source and source.brief["_id"] <= cutoff))


def _effective_cutoff(state,unit,until=None):
    if isinstance(unit, str) and unit.startswith("裁决:"):
        return _ruling_target_cutoff(state, unit, until)
    cutoff=state.cutoff(unit,until)
    if isinstance(unit,str) and unit.startswith("3.修-"):
        return max(cutoff,state.cutoff("4",until))
    return cutoff

def _fix_batch_obsoleted_by_redo4(state,session,until=None):
    if session.role!="修复":
        return False
    comment_until=until[0] if isinstance(until,tuple) else until
    cutoff4=state.cutoff("4",comment_until)
    if not cutoff4:
        return False
    if session.brief["_id"]<=cutoff4:
        return True
    pids=_problem_ids(session.brief.get("problems"))
    if not pids:
        return False
    before = session.brief["_id"] - 1
    known = {r.get("pid") for r in state.records_of("problem", before)}
    return bool((pids & known) - _repairable(state, before))


def _merge_failures_since_last_ruling(state,unit):
    cutoff=_effective_cutoff(state,unit)
    last_ruling_id=max(
        (r["_id"] for r,_ in _valid_rulings_for(state,unit,types=("unit","merge"),after_id=cutoff)),
        default=cutoff,
    )
    failures=[]
    for rec in state.records_of("merge"):
        if rec["_id"]<=last_ruling_id: continue
        m_unit,m_attempt=_target_attempt(state,rec)
        if m_unit!=unit: continue
        session=state.session_for(unit,m_attempt)
        if session and (session.brief["_id"]<=cutoff or _fix_batch_obsoleted_by_redo4(state,session)):
            continue
        failures.append(rec)
    return failures

def _effective_plan_referencing_ask(state,ask_key,until=None):
    for p in reversed(state.records_of("plan",until)):
        if not any(_same_ref(ref,ask_key,state.ref) for ref in _refs(p)): continue
        if state.effective_plan(p["_id"]) is p:
            return p
        for c in state.records_of("confirm",until):
            if c["_id"]>=p["_id"] and state.effective_plan(c["_id"]) is p:
                return p
    return None

def _confirm_targets_attempt(state,rec,unit,attempt):
    if _unit_attempt(rec)==(unit,attempt):
        return True
    ruling_units=[]
    stage=str(rec.get("stage") or "")
    if stage.startswith("裁决:"):
        ruling_units.append(stage)
    for ask in _confirm_asks(state,rec):
        if _unit_attempt(ask)==(unit,attempt):
            return True
        ru=_ask_ruling_unit(ask)
        if ru:
            ruling_units.append(ru)
        ask_key=str(ask.get("key") or "")
        if ask_key.startswith("ask:改计划:"):
            m=_UNIT_ATTEMPT.fullmatch(ask_key[len("ask:改计划:"):])
            if m and m.group(1).startswith("裁决:"):
                ruling_units.append(m.group(1))
    for ru in ruling_units:
        typ,target=_trigger(state,ru)
        if typ in {"unit","merge"} and _target_attempt(state,target)==(unit,attempt):
            return True
    return False

def _ask_superseded_for_candidate(state,ask,unit):
    ask_unit,ask_attempt=_unit_attempt(ask)
    if ask_unit:
        if ask_unit.startswith("裁决:"):
            typ,target=_trigger(state,ask_unit)
            if typ=="problem":
                ask_cutoff=state.cutoff("4")
            elif typ in {"unit","merge"}:
                t_unit,t_attempt=_target_attempt(state,target)
                ask_cutoff=_effective_cutoff(state,t_unit)
                t_session=state.session_for(t_unit,t_attempt)
                if t_session and (_obsolete_delivery(state,t_session) or _fix_batch_obsoleted_by_redo4(state,t_session)):
                    return True
            else:
                ask_cutoff=state.cutoff(ask_unit)
        else:
            ask_cutoff=_effective_cutoff(state,ask_unit)
        if ask["_id"]<=ask_cutoff:
            return True
        if ask_unit==unit and ask_attempt>0:
            ask_session=state.session_for(ask_unit,ask_attempt)
            if ask_session and (_obsolete_delivery(state,ask_session) or _fix_batch_obsoleted_by_redo4(state,ask_session)):
                return True
    if ask.get("topic")=="合并进基线" and _merge_ask_stale(state,ask):
        return True
    if not ask_unit and re.search(r"design:v(\d+)",_record_confirm_text(state,ask)) and not _design_changes(state):
        return True
    return False

def _other_ready_candidate(state,pool):
    """Infer an unambiguous pending open without importing the scheduler."""
    if state.issue.get("state")!="open" or "loop:已结束" in state.issue.get("labels",[]) or state.corrupt:
        return None
    # 未关单的收尾仍需先关单，不能提前给复盘预留名额。
    if not state.has_intake or state.takeover_pending or state.records_of("close"): return None
    if any(_reconcile_mismatch(state)): return None
    if _orphan_host_sessions(state) or any(s.stop and _host_running(state,s) for s in state.sessions): return None
    if any(_running(state,s) and (s.role=="跟进")==(pool=="follow") for s in state.sessions): return None
    runs=state.records_of("run")
    plan=state.effective_plan()
    if not runs or runs[-1].get("state")!="on" or not plan: return None
    if pool=="follow":
        for ask in state.records_of("ask"):
            unit,_=_unit_attempt(ask)
            if not state.confirm_for(ask["key"]) and (unit=="跟进" or _trigger(state,unit)[0]=="follow"):
                return None
        toggles=[r for r in state.records_of("follow") if r.get("action") in {"开始","停"}]
        if not toggles or toggles[-1].get("action")!="开始": return None
        prior=[s for s in state.sessions if s.role=="跟进"]
        latest=max(prior,key=lambda s:s.attempt) if prior else None
        if latest and latest.stop and latest.stop["_id"]>toggles[-1]["_id"]:
            retry=any(p.get("finding") in {"失联","上下文过长"} and
                      _same_ref(p.get("target"),latest.key,state.ref) and p["_id"]>latest.brief["_id"]
                      for p in state.records_of("patrol"))
            retry=retry or any(c.get("choice")=="重开跟进" and c["_id"]>latest.stop["_id"]
                               for c in state.records_of("confirm"))
            retry=retry or any(r.get("outcome")=="重开跟进" and r["_id"]>latest.stop["_id"] and
                               _trigger(state,str(r.get("stage") or ""))[0]=="follow" and
                               (ruling_session:=state.session_for(*_unit_attempt(r))) and
                               ruling_session.stop and ruling_session.delivery is r and not ruling_session.late_delivery
                               for r in state.records_of("ruling"))
            retry=retry or _stopped_for_reconciliation(state,latest)
            if not retry: return None
        item={"issue":state.ref,"unit":"跟进","session":"跟进","ref":toggles[-1]["key"]}
        attempt=latest.attempt+1 if latest else 1
        action=dict(item,type="开会话",key=f"open:{state.ref}:跟进#{attempt}",attempt=attempt)
        out={"actions":[action],"waiting":[],"idle":False,"patrol_needed":True}
        try:
            for check in (_check_i4,_check_lost_recovery,_check_late_recovery):
                check({state.ref:state},out,"")
        except CheckerViolation:
            return None
        return item
    stages=[str(s.get("id")) for s in plan.get("stages",[]) if isinstance(s,dict)]
    unit=None; trigger=None; problems=None
    if _design_changes(state) or _pending_conflict_choice(state) is not None:
        return None
    active_conflict = _mainline_conflict(state)
    for session in reversed(state.sessions):
        if unit is not None: break
        if (not session.stop or session.role=="裁决" or
                (session.role=="阶段" and session.unit not in stages) or
                session.brief["_id"]<=_effective_cutoff(state,session.unit) or
                _fix_batch_obsoleted_by_redo4(state,session) or
                _obsolete_delivery(state,session) or
                any(s.unit==session.unit and s.attempt>session.attempt for s in state.sessions)):
            continue
        lost=_lost_report(state,session)
        previous=state.session_for(session.unit,session.attempt-1)
        previous_lost=_lost_report(state,previous) if previous else None
        rulings=_unit_rulings(state,session.unit)
        consecutive=bool(lost and previous_lost and previous.brief["_id"]>_effective_cutoff(state,session.unit) and
                         not any(previous_lost["_id"]<r["_id"] for r in rulings))
        patrols=[p for p in state.records_of("patrol") if p.get("finding") in {"偏离","轮数过多"} and
                 session.brief["_id"]<p["_id"]<session.stop["_id"] and
                 _same_ref(p.get("target"),session.key,state.ref)]
        cause=lost if consecutive else patrols[1] if len(patrols)>=2 and not _stopped_for_reconciliation(state,session) else None
        if cause and not any(r["_id"]>cause["_id"] for r in rulings):
            ruling="裁决:"+cause["key"]
            if not any(s.unit==ruling for s in state.sessions):
                unit,trigger=ruling,cause; break
    for session in reversed(state.sessions):
        if unit is not None: break
        delivery=session.delivery
        if (session.role in {"阶段","修复","复盘"} and session.stop and delivery and not session.late_delivery and
                (session.role!="阶段" or session.unit in stages) and
                delivery.get("status")=="卡住" and session.brief["_id"]>_effective_cutoff(state,session.unit) and
                not _fix_batch_obsoleted_by_redo4(state,session) and
                not _obsolete_delivery(state,session) and
                not any(s.unit==session.unit and s.attempt>session.attempt for s in state.sessions)):
            if _is_stage5_pure_conflict_exempt(state, session):
                continue
            ruling="裁决:"+delivery["key"]
            if not any(s.unit==ruling for s in state.sessions):
                unit,trigger=ruling,delivery; break
    for session in reversed(state.sessions):
        if unit is not None: break
        if (not session.stop or session.role not in {"阶段","修复"} or
                (session.role=="阶段" and session.unit not in stages) or
                session.brief["_id"]<=_effective_cutoff(state,session.unit) or
                _fix_batch_obsoleted_by_redo4(state,session) or
                _obsolete_delivery(state,session) or
                any(s.unit==session.unit and s.attempt>session.attempt for s in state.sessions)):
            continue
        failures=_merge_failures_since_last_ruling(state,session.unit)
        if len(failures)>=2 and _target_attempt(state,failures[-1])==(session.unit,session.attempt):
            ruling="裁决:"+failures[-1]["key"]
            if not any(s.unit==ruling for s in state.sessions):
                unit,trigger=ruling,failures[-1]; break
    if unit is None:
        unresolved_fixes=[
            s for s in state.sessions
            if s.role=="修复" and s.brief["_id"]>_effective_cutoff(state,s.unit)
            and not _fix_batch_obsoleted_by_redo4(state,s)
            and not _unit_done(state,s.unit)[0]
        ]
        if unresolved_fixes:
            latest_fix=max(unresolved_fixes,key=lambda s:s.brief["_id"])
            unit=latest_fix.unit
            if latest_fix.brief.get("problems") is not None:
                problems=list(latest_fix.brief.get("problems"))
        else:
            repairable=_repairable(state)
            retest=_retest_state(state)
            pending=retest.pending if retest else _pending(_problem_snapshot(state)[0])
            verification=[s for s in state.sessions if s.unit in {"4","5"} and s.stop and s.delivery]
            if pending and verification and pending<=repairable:
                numbers=[int(m.group(1)) for s in state.sessions if (m:=re.fullmatch(r"3\.修-B(\d+)",s.unit))]
                unit=f"3.修-B{max(numbers,default=0)+1}"; problems=sorted(repairable)
                trigger=next((r for r in reversed(state.records_of("problem")) if r.get("pid") in repairable),None)
    if unit is None:
        if active_conflict is not None:
            return None
        unit=next((u for u in stages if not _unit_done(state,u)[0]),None)
    if not unit: return None
    for ask in state.records_of("ask"):
        if _ask_superseded_for_candidate(state,ask,unit):
            continue
        ask_unit,_=_unit_attempt(ask)
        if not state.confirm_for(ask["key"]) and (not ask_unit or ask_unit==unit or ask_unit.startswith("裁决:")):
            return None
    prior=[s for s in state.sessions if s.unit==unit and s.brief["_id"]>_effective_cutoff(state,unit)]
    attempt=1
    if prior:
        latest=max(prior,key=lambda s:s.attempt)
        if not latest.stop: return None
        reopen_triggers=[]
        if unit == "4" and latest.delivery:
            reopen_triggers.extend(s.stop for s in _finished_repairs_since(state, latest.delivery) if s.stop)
        if _obsolete_delivery(state,latest):
            designs,_,last_design_confirm=_design_state_detail(state)
            if designs:
                reopen_triggers.append(designs[-1])
            if last_design_confirm:
                reopen_triggers.append(last_design_confirm)
        else:
            for p in state.records_of("patrol"):
                if (p.get("finding")=="上下文过长" and _same_ref(p.get("target"),latest.key,state.ref) and
                        p["_id"]>latest.brief["_id"]):
                    reopen_triggers.append(p)
            lost=_lost_report(state,latest)
            if lost:
                previous=state.session_for(unit,latest.attempt-1)
                previous_lost=_lost_report(state,previous) if previous else None
                rulings=_unit_rulings(state,unit)
                consecutive=bool(previous_lost and previous.brief["_id"]>_effective_cutoff(state,unit) and
                                 not any(previous_lost["_id"]<r["_id"]<lost["_id"] for r in rulings))
                if not consecutive and not any(r["_id"]>lost["_id"] for r in rulings):
                    reopen_triggers.append(lost)
            for c in state.records_of("confirm"):
                if (c["_id"]>latest.brief["_id"] and c.get("by") in {"用户","模拟用户"} and
                        (c.get("decision")=="拒绝" or c.get("choice") in {"返工","按原计划返工","继续"}) and
                        _confirm_targets_attempt(state,c,unit,latest.attempt)):
                    reopen_triggers.append(c)
            stopped_rulings=_valid_rulings_for(
                state,unit,types=("unit","merge"),attempt=latest.attempt,
                after_id=latest.brief["_id"],require_stop=True,
            )
            latest_ruling,latest_ruling_session=max(stopped_rulings,key=lambda x:x[0]["_id"],default=(None,None))
            if latest_ruling is not None:
                ru=str(latest_ruling.get("stage") or "")
                allowed,_,_=_policy(state,ru,latest_ruling["_id"]-1)
                outcome=latest_ruling.get("outcome")
                if outcome=="返工" and allowed and "返工" in allowed:
                    reopen_triggers.append(latest_ruling)
                elif outcome=="改计划" and allowed and "改计划" in allowed:
                    ask_key=f"ask:改计划:{ru}#{latest_ruling_session.attempt}"
                    conf=state.confirm_for(ask_key)
                    if conf and conf.get("choice")=="按裁决改计划":
                        new_plan=_effective_plan_referencing_ask(state,ask_key)
                        if new_plan:
                            reopen_triggers.extend((new_plan,conf))
                elif outcome=="超出授权" and allowed and "超出授权" in allowed:
                    ask_key=f"ask:待您裁决:{ru}#{latest_ruling_session.attempt}"
                    conf=state.confirm_for(ask_key)
                    if conf and conf.get("choice")=="改计划":
                        new_plan=_effective_plan_referencing_ask(state,ask_key)
                        if new_plan:
                            reopen_triggers.extend((new_plan,conf))
            failures=_merge_failures_since_last_ruling(state,unit)
            if len(failures)==1 and _target_attempt(state,failures[0])==(unit,latest.attempt):
                reopen_triggers.append(failures[0])
            if (not latest.delivered or latest.late_delivery) and _stopped_for_reconciliation(state,latest):
                reopen_triggers.append(latest.stop)
        if not reopen_triggers: return None
        candidates=[t for t in ([trigger]+reopen_triggers) if t is not None]
        trigger=max(candidates,key=lambda r:r["_id"])
        attempt=latest.attempt+1
    item={"issue":state.ref,"unit":unit,"session":_unit_role(unit)}
    if trigger: item["ref"]=trigger["key"]
    action=dict(item,type="开会话",key=f"open:{state.ref}:{unit}#{attempt}",attempt=attempt)
    if problems: action["problems"]=problems
    out={"actions":[action],"waiting":[],"idle":False,"patrol_needed":True}
    try:
        for check in (_check_i8,_check_i4,_check_i2,_check_lost_recovery,_check_late_recovery):
            check({state.ref:state},out,"")
    except CheckerViolation:
        return None
    return item

def _resolve_participating_repos(state):
    repos = {state.ref.rsplit("#", 1)[0]}
    for intake in state.records_of("intake"):
        if isinstance(intake.get("repos"), list):
            repos.update(r for r in intake["repos"] if isinstance(r, str))
    repos.update(_claim_participating_repos(state))
    for session in state.sessions:
        if not session.stop:
            brief = session.brief
            if isinstance(brief.get("workdir"), list):
                brief = dict(brief, workdir=None)
            repos.update(_claim_participating_repos(state, brief))
    return {repo.strip().casefold() for repo in repos if repo.strip()}


def _resolve_quota_buckets(state, groups):
    buckets = set()
    for repo in _resolve_participating_repos(state):
        buckets.update(groups.get(repo) or {("repo", repo)})
    return buckets


def _check_capacity(states, out, config, step, wanted, faults):
    for key in _LIMITS:
        limit = config.get(key)
        if limit is not None and (type(limit) is not int or limit <= 0):
            _fail("I1", step, f"{key} 必须为正整数")
    main, group, follow = (config.get(key) for key in _LIMITS)
    if main and group and group > main:
        _fail("I1", step, "max_group_mainline_sessions 不能大于 max_mainline_sessions")

    opens = [a for a in out.get("actions", []) if a.get("type") == "开会话"]
    waits = [w for w in out.get("waiting", []) if re.fullmatch(r"等名额(?:（.+）)?", str(w.get("why")))]
    if not (main or group or follow):
        if waits:
            _fail("I1", step, "没有配置会话上限，不能等待名额")
        return
    if faults:
        if opens:
            _fail("B2", step, "仓库查询失败，名额未核实，不能开会话")
        if waits:
            _fail("I1", step, "名额暂不可核实，尚未达到会话上限或用量未知，不能等待名额")
        return

    groups = {}
    if group:
        for name, members in config.get("groups", {}).items():
            for repo in members:
                groups.setdefault(repo.strip().casefold(), set()).add(("group", name.strip().casefold()))
    buckets = {ref: _resolve_quota_buckets(state, groups) for ref, state in states.items()} if group else {}
    used, by_bucket = Counter(), Counter()
    for ref, state in states.items():
        if not state.has_intake:
            continue
        roles = [s.role for s in state.sessions if _running(state, s)]
        roles.extend(role for _, role in _orphan_host_sessions(state))
        for role in roles:
            used["follow" if role == "跟进" else "main"] += 1
            if role != "跟进":
                by_bucket.update(buckets.get(ref, ()))

    for pool, limit in (("main", main), ("follow", follow)):
        queue = [(item, verdict) for items, verdict in ((opens, "open"), (waits, "wait"))
                 for item in items if _pool(item) == pool and item.get("issue") in states]
        if not queue:
            continue
        if not limit and not (pool == "main" and group):
            if any(verdict == "wait" for _, verdict in queue):
                _fail("I1", step, "该会话池未配置上限，不能等待名额")
            continue
        for ref, state in states.items():
            if ref not in wanted and (candidate := _other_ready_candidate(state, pool)):
                queue.append((candidate, "filtered"))

        def order(pair):
            item = pair[0]
            return (*_ready_sequence(states[item["issue"]], item), str(item.get("unit")), item.get("attempt", 1))

        for item, verdict in sorted(queue, key=order):
            ref = item["issue"]
            seats = buckets.get(ref, ()) if pool == "main" else ()
            full = any(by_bucket[b] >= group for b in seats) or (limit is not None and used[pool] >= limit)
            if full:
                if verdict == "open":
                    _fail("I1", step, f"{ref} 按就绪顺序已无可用会话名额")
                continue
            if verdict == "wait":
                _fail("I1", step, f"{ref} 尚未达到会话上限，不能等待名额")
            used[pool] += 1
            by_bucket.update(seats)


def check_after_next(store,home,owner,issue_filter,next_out,step="",*,config=None,
                     write_log_entries=None,incomplete_repos=None,require_mainline_evidence: bool = False):
    cfg = _load_effective_config(store, config, home=home, step=step)
    entries=_read_write_log(home,step) if write_log_entries is None else write_log_entries
    all_states={}
    for ref,issue,login in _issues(store, owner, config=cfg, step=step):
        inflight_cids=_write_log_inflight_cids(ref,issue,login,entries or ())
        st=_Issue(ref,issue,login, inflight_cids=inflight_cids,write_log_entries=entries,
                  allow_unlogged_duplicates=True, config=cfg)
        _check_history(st, step)
        all_states[ref]=st
    wanted = {issue_filter} if isinstance(issue_filter, str) and issue_filter else set(issue_filter or all_states)
    states={ref:state for ref,state in all_states.items() if ref in wanted}
    host_sessions=_host_sessions(store)
    for state in all_states.values():
        state.host_sessions=host_sessions; state.has_host_sessions=_has_host_sessions(store)
    faults = incomplete_repos if incomplete_repos is not None else _parse_data(store).get("incomplete_repos")
    _check_capacity(all_states, next_out, cfg, step, wanted, faults)
    active=_check_inactive_issues(states,next_out,step,require_mainline_evidence=require_mainline_evidence)
    active_out=dict(next_out, waiting=[w for w in next_out.get("waiting",[])
                                      if w.get("issue") in active or w.get("issue") not in states])
    for state in states.values():
        for brief in state.briefs:
            if brief.get("workdir") is not None:
                unit,attempt=_unit_attempt(brief)
                _check_workdirs(home,brief["workdir"],state.ref,unit,attempt,step)
    models_cfg = cfg.get("models") if isinstance(cfg, dict) and isinstance(cfg.get("models"), dict) else {}
    for action in next_out.get("actions", []):
        if action.get("type") != "开会话":
            continue
        raw_unit = action["unit"] if "unit" in action else action.get("stage")
        if not _valid_open_unit(raw_unit):
            _fail("I5", step, f"非法逻辑单元 ID: {raw_unit!r}")
        unit = raw_unit
        expected_role = _unit_role(unit)
        if action.get("session") != expected_role:
            _fail("I5", step, f"开会话单元 {unit!r} 的 session 应为 {expected_role!r}，实际为 {action.get('session')!r}")
        if "model" not in action:
            _fail("I5", step, f"开会话单元 {unit!r} 缺少 model 字段")
        actual_model = action["model"]
        if actual_model is not None and (not isinstance(actual_model, str) or not actual_model.strip()):
            _fail("I5", step, f"开会话单元 {unit!r} 的 model 无效: {actual_model!r}")
        has_candidates = "model_candidates" in action
        if has_candidates:
            _validate_model_candidates_payload(action["model_candidates"], actual_model, f"开会话({unit})", step)
        expected_model, expected_candidates = _expected_open_model_spec(models_cfg, expected_role, unit)
        if expected_model is None and _FAKE_OPEN_MODEL_RE.fullmatch(str(actual_model or "").strip()):
            _fail("I5", step, "未配置模型时不能使用假占位模型")
        if actual_model != expected_model:
            _fail("I5", step, f"开会话角色 {expected_role!r} ({unit}) 的 model 应为 {expected_model!r}，实际为 {actual_model!r}")
        if expected_candidates is None:
            if has_candidates:
                _fail("I5", step, f"开会话角色 {expected_role!r} ({unit}) 非候选池模式，不得包含 model_candidates")
        elif not has_candidates or action["model_candidates"] != expected_candidates:
            _fail("I5", step, f"开会话角色 {expected_role!r} ({unit}) 的 model_candidates 与配置不符")
        branch=action.get("branch")
        if branch is not None and branch != "":
            state=states.get(_action_issue(action))
            if state: _check_branch(state,unit,branch,step)
        if action.get("workdir") is not None:
            match=_UNIT_ATTEMPT.search(str(action.get("key") or ""))
            attempt=action.get("attempt") or (int(match.group(2)) if match else None)
            _check_workdirs(home,action["workdir"],_action_issue(action),unit,attempt,step)
    _check_i6_next(active,active_out,step); _check_i8(active,active_out,step)
    _check_i1(active,active_out,step,require_mainline_evidence=require_mainline_evidence)
    _check_i4(active,active_out,step); _check_scan_scope(states,next_out,step)
    _check_lost_recovery(active,active_out,step,set(faults or ()))
    _check_late_recovery(active,active_out,step)
    _check_i2(active,active_out,step,require_mainline_evidence=require_mainline_evidence)
    _check_known_exits(active,active_out,step)
def _unpack_observed_record(entry):
    if not isinstance(entry, dict):
        return entry
    inner = entry.get("record")
    if isinstance(inner, dict):
        merged = dict(inner)
        for field in ("issue", "issue_ref", "comment_id", "author"):
            if entry.get(field) is not None:
                merged[field] = entry[field]
        return merged
    return entry

def _result_records(result):
    found = []
    def visit(obj):
        if isinstance(obj, dict):
            if isinstance(obj.get("kind"), str) and isinstance(obj.get("key"), str):
                found.append(obj)
            for name in ("record", "records", "written", "written_records", "result", "stdout"):
                if name in obj:
                    if name == "record" and isinstance(obj.get("record"), dict):
                        visit(_unpack_observed_record(obj))
                    else:
                        visit(obj[name])
        elif isinstance(obj, list):
            for item in obj:
                visit(item)
        elif isinstance(obj, str):
            try:
                payload = _BLOCK.search(obj)
                visit(json.loads(payload.group(1) if payload else obj))
            except (ValueError, TypeError):
                pass
    visit(result)
    return found


def _arg_value(argv, option):
    for i, arg in enumerate(argv):
        if not isinstance(arg, str):
            continue
        if arg == option and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(option + "="):
            return arg[len(option) + 1:]
    return None


_GLOBAL_VALUE_OPTIONS = {
    "--store", "--config", "--forge", "--host-sessions", "--host-terminate-cmd",
}
# Maintain these options independently. Do not import from src/.
_NOTES_WRITES = {"--add", "--set-watermark", "--pending-issue"}
_CLI_VALUE_OPTIONS = {
    *_NOTES_WRITES, "--dimension", "--resolve-id", "--track-id", "--wontfix-id",
    "--action", "--approval", "--ask", "--at-stage", "--attempt", "--body", "--body-file", "--brief",
    "--cap", "--capabilities", "--chat-id", "--claim", "--comment", "--companion-out", "--design-file",
    "--detail-link", "--evidence", "--expected-cursor", "--expected-git-cursor", "--expected-sha256", "--file", "--finalized",
    "--format", "--group", "--idempotency-key", "--issue", "--join", "--key", "--loop-repo", "--max-chars", "--merge-method", "--obs-id",
    "--observed-at", "--origin", "--out", "--out-body", "--out-companion", "--out-dir",
    "--path", "--plan", "--pr", "--question", "--reason", "--record-finding", "--redact-config", "--refs",
    "--repo", "--repo-dir", "--repos", "--result", "--resume-claim", "--save-poll-cursor", "--scenario",
    "--session", "--session-root", "--shell", "--skill", "--source-link", "--stage",
    "--target", "--title", "--to", "--topic", "--unit", "--workdir",
}
_HELP_OPTIONS = {"-h", "--help"}
_UNCONDITIONAL_READONLY_SUBCMDS = {
    "next", "status", "guard", "where", "doctor", "reconcile", "config", "help",
    "design-check", "design-convert", "design-split", "template",
}


def _extract_subcmd(argv):
    tokens = iter(argv)
    next(tokens, None)  # Executable name.
    for token in tokens:
        if token == "--":
            subcmd = next(tokens, None)
            if subcmd is None or subcmd.startswith("-"):
                return None, []
            return subcmd, list(tokens)
        if token in _HELP_OPTIONS:
            return None, [token, *tokens]
        option, equals, _ = token.partition("=")
        if option not in _GLOBAL_VALUE_OPTIONS:
            return token, list(tokens)
        if not equals and next(tokens, None) == "--":
            break
    return None, []


def _cli_action_and_flags(rest):
    """Find the first positional argument and bare flags outside option values."""
    action = None
    flags = set()
    tokens = iter(rest)
    for token in tokens:
        if token == "--":
            if action is None:
                action = next(tokens, None)
            break
        option, equals, _ = token.partition("=")
        if option in _CLI_VALUE_OPTIONS:
            if option in _NOTES_WRITES:
                flags.add(option)
            if not equals and next(tokens, None) == "--":
                break
        elif not token.startswith("-"):
            if action is None:
                action = token
        elif not equals:
            flags.add(token)
    return action, flags


def _is_readonly_cli_invocation(argv):
    command, rest = _extract_subcmd(argv)
    if command in _UNCONDITIONAL_READONLY_SUBCMDS:
        return True
    action, flags = _cli_action_and_flags(rest)
    if flags & _HELP_OPTIONS:
        return True
    if command == "follow":
        return action != "send" or "--dry-run" in flags
    if command == "retro":
        if action == "notes":
            return "--apply" not in flags and not flags & _NOTES_WRITES
        return action in {None, "metrics", "validate", "redact"} or (
            action == "apply" and "--dry-run" in flags
        )
    return command == "patrol" and "--dry-run" in flags


_PROFILE_ROOT = re.compile(r"^%USERPROFILE%[\\/]\.xxn-loop(?=$|[\\/])", re.I)
_TILDE_ROOT = re.compile(r"^~[\\/]\.xxn-loop(?=$|[\\/])", re.I)

def _strip_win_prefix(path):
    path = path.replace("\\", "/")
    if path[:8].lower() == "//?/unc/": return "//" + path[8:]
    if path.startswith("//?/"): return path[4:]
    return path

def _reserved_path_chars(path):
    path = _strip_win_prefix(str(path))
    if re.match(r"^[A-Za-z]:/", path): path = path[2:]
    return bool(re.search(r'[:*?"<>|]', path))

def _darwin_f_getpath(path):
    if fcntl is None or not isinstance(path, str) or not path.startswith("/") or os.path.islink(path):
        return None
    cloexec = getattr(os, "O_CLOEXEC", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    rd_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | cloexec | nofollow
    try:
        fd = os.open(path, rd_flags)
    except OSError:
        o_search = getattr(os, "O_SEARCH", 0)
        if not o_search:
            return None
        try:
            fd = os.open(path, o_search | cloexec | nofollow)
        except OSError:
            return None
    try:
        st = os.fstat(fd)
        raw = fcntl.fcntl(fd, _DARWIN_F_GETPATH, bytes(1024))
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    got = os.fsdecode(raw.split(b"\x00", 1)[0])
    if not got.startswith("/"):
        return None
    path_parts = PurePosixPath(path).parts
    got_parts = PurePosixPath(got).parts
    if len(got_parts) != len(path_parts):
        return None
    if [p.casefold() for p in got_parts] != [p.casefold() for p in path_parts]:
        return None
    if not stat.S_ISDIR(st.st_mode) and st.st_nlink > 1:
        return None
    return got

def _darwin_disk_case(path):
    fast = _darwin_f_getpath(path)
    if fast is not None:
        return fast
    parts=PurePosixPath(path).parts
    if not parts: return path
    current=parts[0]
    for part in parts[1:]:
        candidate=posixpath.join(current,part)
        try:
            wanted=os.stat(candidate)
            names=os.listdir(current)
            matches=[name for name in names if name.casefold()==part.casefold() and
                     os.path.samestat(os.stat(posixpath.join(current,name)),wanted)]
            current=posixpath.join(current,matches[0] if matches else part)
        except OSError:
            current=candidate
    return current

def _normalized_path(path, logical=False):
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw: return None
    if os.name == "nt":
        raw = os.path.expandvars(os.path.expanduser(raw))
    elif logical:
        match = _PROFILE_ROOT.match(raw) or _TILDE_ROOT.match(raw)
        if match:
            suffix = raw[match.end():].replace("\\", "/")
            return "logical", posixpath.normpath("/__profile__/.xxn-loop" + suffix)
    path = _strip_win_prefix(raw)
    if re.match(r"^[A-Za-z]:/", path) or re.match(r"^//[^/]+/[^/]+(?:/|$)", path):
        if os.name == "nt": path = _strip_win_prefix(os.path.realpath(raw))
        if not ntpath.isabs(path): return None
        return "windows", ntpath.normpath(path).replace("\\", "/").rstrip("/")
    if "\\" in raw: return None
    posix = Path(raw).expanduser()
    if not posix.is_absolute(): return None
    resolved=str(posix.resolve())
    return "posix", _darwin_disk_case(resolved) if sys.platform=="darwin" else resolved

def _relative_path(root, path):
    logical = bool(_PROFILE_ROOT.match(str(root)) or _PROFILE_ROOT.match(str(path)))
    root_path, actual = _normalized_path(root, logical), _normalized_path(path, logical)
    if not root_path or not actual or root_path[0] != actual[0]: return None
    kind, base = root_path
    target = actual[1]
    win = kind in {"windows", "logical"}
    compare_base, compare_target = (base.casefold(), target.casefold()) if win else (base, target)
    prefix = compare_base.rstrip("/") + "/"
    if compare_target == compare_base:
        relative = ""
    elif compare_target.startswith(prefix):
        relative = target[len(base.rstrip("/")) + 1:]
    else:
        return None
    return [part for part in relative.split("/") if part], win

def _same_path_value(left, right, windows):
    if not isinstance(left, str) or not isinstance(right, str): return False
    return left.casefold() == right.casefold() if windows else left == right

def _path_context(home, cwd):
    if _reserved_path_chars(cwd): return None
    relative = _relative_path(home, cwd)
    if relative is None: return None
    parts, windows = relative
    root_part = parts[0].casefold() if parts and windows else (parts[0] if parts else "")
    if len(parts) >= 2 and root_part == "roles" and parts[1] in {"搭档", "调度", "巡检"}:
        return {"role": parts[1], "windows": windows}
    if len(parts) >= 4 and root_part == "work":
        issue_match = re.fullmatch(r"(.+)-([0-9]+)", parts[1])
        unit_match = _UNIT_ATTEMPT.fullmatch(parts[2])
        if issue_match and unit_match:
            main_repo = _repo_from_dir(issue_match.group(1))
            repo = _repo_from_dir(parts[3])
            unit = unit_match.group(1).replace("+", ":")
            attempt = int(unit_match.group(2))
            if main_repo and repo and _valid_unit(unit) and attempt > 0:
                return {"role": _unit_role(unit), "unit": unit, "attempt": attempt,
                        "issue_ref": f"{main_repo}#{issue_match.group(2)}", "repo": repo,
                        "windows": windows}
    return None


_MAIN_CHECKOUT_ROLES = {
    ("merge", "to-test"): "调度",
    ("retro", "notes"): "搭档",
    **dict.fromkeys((("brief", None), ("stop", None), ("merge", None), ("merge", "action"),
                     ("claim", "release"), ("close", "action"), ("sync", "cleanup-obsolete-prs"),
                     ("record", "action"), ("record", "ask"), ("record", "bell")), "调度"),
    ("patrol", None): "巡检",
    ("record", "patrol"): "巡检",
    **dict.fromkeys((("new", None), ("design", None), ("reask", None), ("ask-downgrade", None),
                     ("void", None), ("init", None), ("merge", "mainline"), ("close", "result"),
                     ("sync", "plain"), ("sync", "adopt-log"), ("record", "intake"),
                     ("record", "plan"), ("record", "run"), ("record", "confirm"),
                     ("record", "follow"), ("record", "problem"), ("follow", "send"),
                     ("follow", "cursor"), ("follow", "poll"), ("follow", "fetch-media"),
                     ("retro", "redact"), ("retro", "apply")), "搭档"),
}


def _main_checkout_role(argv):
    command, rest = _extract_subcmd(argv)
    subaction, flags = _cli_action_and_flags(rest)
    action = _arg_value(rest, "--action")
    if command != "claim" and _arg_value(rest, "--claim"):
        return None
    variant = subaction
    if command == "close":
        result = _arg_value(rest, "--result")
        if bool(action) == bool(result):
            return None
        variant = "action" if action else "result"
    elif command == "merge":
        if "--to-test" in flags:
            return None if action or flags & {"--mainline", "--update-branch"} else _MAIN_CHECKOUT_ROLES[("merge", "to-test")]
        if action and "--mainline" in flags or "--update-branch" in flags and "--mainline" not in flags:
            return None
        variant = "mainline" if "--mainline" in flags else "action" if action else None
    elif command == "sync":
        selected = flags & {"--cleanup-obsolete-prs", "--adopt-log"}
        if len(selected) > 1:
            return None
        variant = next(iter(selected))[2:] if selected else "plain"
    elif command == "claim":
        if ("--release" not in flags or _arg_value(rest, "--join") is not None or
                _arg_value(rest, "--resume-claim") is not None):
            return None
        variant = "release"
    elif command == "record":
        if action:
            if subaction not in {"ask", "confirm", "bell", "follow"}:
                return None
            variant = "action"
        elif subaction == "action":
            return None
    return _MAIN_CHECKOUT_ROLES.get((command, variant))


def _main_git_dir(cwd):
    path = Path(cwd).resolve()
    if path.is_file():
        path = path.parent
    for root in (path, *path.parents):
        git_dir = root / ".git"
        if git_dir.is_file():
            first = git_dir.read_text(encoding="utf-8").partition("\n")[0].strip()
            name, sep, target = first.partition(":")
            if not sep or name.lower() != "gitdir" or not target.strip():
                return None
            git_dir = root / target.strip()
        if git_dir.is_dir():
            return None if (git_dir / "commondir").exists() else (root, git_dir)
        if (root / ".git").exists():
            return None
    return None


def _origin_endpoint(raw):
    try:
        if "://" not in raw:
            match = re.fullmatch(r"(?:[^@/:\s]+@)?(\[[^\]]+\]|[^@/:\s]+):/?([^\s]+)", raw)
            if not match:
                return None
            raw = f"ssh://{match[1]}/{match[2]}"
        parsed = urlsplit(raw)
        default = {"http": 80, "https": 443, "ssh": 22}.get(parsed.scheme)
        repo = parsed.path.strip("/").removesuffix(".git")
        if default and parsed.hostname and not parsed.query and not parsed.fragment and "/" in repo:
            return repo.casefold(), parsed.hostname.casefold(), parsed.port or default, parsed.scheme
    except ValueError:
        pass
    return None


def _configured_endpoint(value, scheme):
    if isinstance(value, str) and value.strip():
        host = value.strip()
        parsed = urlsplit(host if "://" in host else f"{scheme}://{host}")
        return parsed.hostname, parsed.port
    return None, None


def _registered_main_checkout_context(config, cwd, argv):
    if not isinstance(config, dict) or config.get("_repos_source") != "explicit":
        return None
    try:
        found = _main_git_dir(cwd)
    except (OSError, RuntimeError, TypeError, UnicodeError, ValueError):
        return None
    if found is None:
        return None
    root, git_dir = found
    repos_cfg = config.get("repos_config")
    repos_cfg = repos_cfg if isinstance(repos_cfg, dict) else {}
    repos = config.get("repos")
    registered = {r.strip().casefold(): r.strip() for r in [*(repos if isinstance(repos, list) else []), *repos_cfg]
                  if isinstance(r, str) and r.strip()}
    if not registered:
        return None
    paths = [(repo, entry.get(key)) for repo, entry in repos_cfg.items() if isinstance(entry, dict)
             for key in ("local_path", "path", "dir")]
    repo_dirs = config.get("repo_dirs")
    if isinstance(repo_dirs, dict):
        paths.extend(repo_dirs.items())
    repo = next((slug for slug, path in paths if isinstance(slug, str) and slug.strip() and
                 isinstance(path, str) and _relative_path(path.strip(), root) == ([], os.name == "nt")), None)
    if repo is None:
        try:
            raw = subprocess.run(
                ["git", "config", "--file", str(git_dir / "config"), "--includes", "--get", "remote.origin.url"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            )
            origin = _origin_endpoint(raw.stdout.strip()) if raw.returncode == 0 else None
            if origin is None or origin[0] not in registered:
                return None
            slug, host, port, scheme = origin
            repo = registered[slug]
            repo_cfg = next((entry for key, entry in repos_cfg.items()
                             if isinstance(key, str) and key.strip().casefold() == slug and isinstance(entry, dict)), {})
            expected, http_port = _configured_endpoint(repo_cfg.get("host") or config.get("host"), scheme)
            if scheme == "ssh":
                ssh_host, ssh_port = _configured_endpoint(repo_cfg.get("ssh_host") or config.get("ssh_host"), scheme)
                explicit_port = str(repo_cfg.get("ssh_port") or config.get("ssh_port") or "")
                if explicit_port.isdecimal() and int(explicit_port) > 0:
                    ssh_port = ssh_port or int(explicit_port)
                if ((ssh_host or expected) and host != (ssh_host or expected) or
                        ssh_port is not None and port != ssh_port or
                        ssh_port is None and (ssh_host or expected) and port not in {22, http_port if not ssh_host else None}):
                    return None
            elif expected and (host, port) != (expected, http_port or {"http": 80, "https": 443}[scheme]):
                return None
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
    repo = registered.get(repo.strip().casefold(), repo.strip())
    return {"role": _main_checkout_role(argv), "repo": repo, "windows": os.name == "nt"}

def _workdir_candidates(workdir):
    if isinstance(workdir, dict): return list(workdir.items())
    if isinstance(workdir, list): return [(None, path) for path in workdir]
    return [(None, workdir)]

def _check_workdirs(home, workdir, issue, unit, attempt, step):
    candidates = _workdir_candidates(workdir)
    if not candidates: _fail("I5", step, "简报或动作的 workdir 为空")
    for repo, path in candidates:
        if not isinstance(path, str) or not path:
            _fail("I5", step, f"workdir 不是绝对路径: {path!r}")
        context = _path_context(home, path)
        if not context or "unit" not in context:
            _fail("I5", step, f"workdir 不在合法单元目录或包含保留字符: {path!r}")
        windows = context["windows"]
        if (not _same_path_value(context["issue_ref"], issue, windows) or
            not _same_path_value(context["unit"], unit, windows) or context["attempt"] != attempt or
            (repo is not None and not _same_path_value(repo, context["repo"], windows))):
            _fail("I5", step, f"workdir 与所属需求、单元或参与仓不符: {path!r}")

def _check_unit_workdir(home, cwd, context, session, step, *, brief_label="该简报"):
    workdir = session.brief.get("workdir")
    if workdir is None:
        return
    _check_workdirs(home, workdir, session.state.ref, session.unit, session.attempt, step)
    if context.get("claim_id") and not context["legacy"]:
        return
    windows = context["windows"]
    if not any((repo is None or _same_path_value(repo, context["repo"], windows)) and
               _relative_path(root,cwd) is not None for repo,root in _workdir_candidates(workdir)):
        _fail("I5",step,f"实际工作目录不在{brief_label}的 workdir 中")

def _valid_branch(branch):
    if not isinstance(branch, str) or not branch: return False
    if (re.search(r'[\x00-\x20\x7f~^:?*\[\\]', branch) or ".." in branch or "@{" in branch or
        branch == "@" or branch.startswith("/") or branch.endswith(("/", ".")) or "//" in branch):
        return False
    return not any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))


def _repo_from_dir(name):
    parts = name.split("+")
    return "/".join(parts) if len(parts) >= 2 and all(parts) else None


def _record_state(scope, record, argv, *, write_log_entries=None):
    record = _unpack_observed_record(record)
    if not isinstance(record, dict):
        return None, record
    issue_ref = record.get("issue") or record.get("issue_ref") or _arg_value(argv, "--issue")
    if not issue_ref:
        brief = _arg_value(argv, "--brief")
        if isinstance(brief, str) and _FQ.fullmatch(brief):
            issue_ref = brief.split(":", 1)[0]
    if not issue_ref:
        issue_ref = _key_issue(_arg_value(argv, "--action"))
    cid = record.get("comment_id") if record.get("comment_id") is not None else record.get("_id")
    for ref, issue, login in scope.select(issue_ref):
        if issue_ref and ref != issue_ref:
            continue
        state = _Issue(ref, issue, login, write_log_entries=write_log_entries, config=scope.config)
        existing = state.record(record.get("key"))
        observed = state.observed.get(record.get("key"), [])
        if cid is not None and observed:
            matched = next((r for r in observed if r.get("_id") == cid), None)
            if matched is not None:
                return state, matched
        if observed and (not existing or observed[-1]["_id"]>existing["_id"]):
            return state, observed[-1]
        if existing:
            return state, existing
        if issue_ref:
            return state, record
    return None, record


def _parse_comment_record_dict(comment):
    body=comment.get("body","") if isinstance(comment,dict) else ""
    if not isinstance(body,str) or "loop:v1" not in body:
        return None
    m=_BLOCK.search(body)
    if not m:
        return None
    try:
        rec=json.loads(m.group(1))
    except (ValueError,TypeError):
        return None
    return dict(rec) if isinstance(rec,dict) and rec.get("v")==1 else None

def _comment_semantic_signature(comment):
    if not isinstance(comment,dict):
        return None
    body=comment.get("body","")
    if not isinstance(body,str):
        return None
    rec=_parse_comment_record_dict(comment)
    if not isinstance(rec,dict):
        return None
    human=_BLOCK.sub("",body).strip()
    clean_rec={k:v for k,v in rec.items() if k not in {"at","_id"}}
    return human,clean_rec

def _comment_semantic_hash(comment):
    sig=_comment_semantic_signature(comment)
    if sig is None:
        return None
    human,clean_rec=sig
    payload=json.dumps({"body":human,"record":clean_rec},ensure_ascii=False,sort_keys=True,separators=(",",":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def _entry_digest(entry):
    return entry.get("digest") or entry.get("body_sha256") or entry.get("sha256") or entry.get("body_hash") or entry.get("hash")

def _log_metadata_matches_comment(entry,comment,rec,brief_key,issue_ref):
    return (all(field not in entry or entry[field]==rec.get(field) for field in ("key","kind")) and
            ("author" not in entry or entry["author"]==comment.get("author")) and
            ("brief_key" not in entry or _same_ref(entry["brief_key"],brief_key,issue_ref)) and
            ("semantic_hash" not in entry or entry["semantic_hash"]==_comment_semantic_hash(comment)))

def _write_log_inflight_cids(issue_ref,issue_dict,owner,write_log_entries):
    logs={}
    for entry in write_log_entries:
        if _log_issue(entry)==issue_ref and entry.get("duplicate_delivery") is not True:
            logs.setdefault(str(entry.get("comment_id")),[]).append(entry)
    if not logs:
        return set()

    records=[]
    comments={}
    for comment in issue_dict.get("comments",[]):
        cid=comment.get("id")
        if comment.get("author")!=owner or not str(cid).isdecimal():
            continue
        rec=_parse_comment_record_dict(comment)
        if rec is not None:
            rec["_id"]=int(cid)
            records.append(rec)
            comments[rec["_id"]]=comment
    records.sort(key=lambda rec:rec["_id"])
    voids=_effective_voids(records)
    active=[rec for rec in records if str(rec["_id"]) not in voids]
    briefs={}
    terminal_attempts=set()
    for rec in active:
        unit,attempt=_unit_attempt(rec)
        kind,key=rec.get("kind"),rec.get("key")
        brief_key=f"brief:{unit}#{attempt}"
        if kind=="brief" and key==brief_key and rec.get("by")=="调度":
            briefs.setdefault((unit,attempt),rec["_id"])
        if ((kind=="stopped" and key==f"stopped:{brief_key}") or
                (kind in {"receipt","ruling"} and key==f"{kind}:{unit}#{attempt}")):
            terminal_attempts.add((unit,attempt))

    inflight=set()
    for rec in active:
        cid,kind=rec["_id"],rec.get("kind")
        candidates=logs.get(str(cid),[])
        if not candidates or rec.get("by") not in {"阶段","修复"}:
            continue
        unit,attempt=_unit_attempt(rec)
        valid_unit=(kind=="design" and unit in {"1","2"} or
                    kind=="review" and (re.fullmatch(r"3\.\d+",unit) or unit.startswith("3.修-")) or
                    kind=="problem" and unit=="4")
        if not valid_unit or not _valid_unit(unit) or attempt<1 or not str(rec.get("attempt")).isdecimal():
            continue
        brief_id=briefs.get((unit,attempt))
        brief_key=f"brief:{unit}#{attempt}"
        if (brief_id is None or brief_id>=cid or (unit,attempt) in terminal_attempts or
                not any(_same_ref(ref,brief_key,issue_ref) for ref in _refs(rec))):
            continue
        comment=comments[cid]
        digest=hashlib.sha256(comment["body"].encode("utf-8")).hexdigest()
        for entry in candidates:
            if "pre_write_max_comment_id" in entry:
                pre_max=entry["pre_write_max_comment_id"]
                if type(pre_max) is not int or not 0<=pre_max<cid:
                    continue
            if ("brief_key" in entry and _entry_digest(entry)==digest and
                    _log_metadata_matches_comment(entry,comment,rec,brief_key,issue_ref)):
                inflight.add(cid)
                break
    return inflight

def _is_verified_duplicate_comment(issue_ref,issue_dict,entries,cid_str,comments=None,voids=None,*,owner=None,allow_unlogged=False):
    if comments is None:
        comments={str(c.get("id")):c for c in issue_dict.get("comments",[]) if c.get("id") is not None}
    voids=voids or set()
    if cid_str in voids:
        return False
    issue_entries=[e for e in entries if _log_issue(e)==issue_ref]
    dup_comment=comments.get(cid_str)
    if not dup_comment or not isinstance(dup_comment.get("body"),str):
        return False
    if owner is not None and dup_comment.get("author")!=owner:
        return False
    dup_digest=hashlib.sha256(dup_comment["body"].encode("utf-8")).hexdigest()
    own_entries=[e for e in issue_entries if str(e.get("comment_id"))==cid_str]
    dup_entries=[e for e in own_entries if _entry_digest(e)==dup_digest and e.get("duplicate_delivery") is True]
    unlogged=allow_unlogged and not own_entries
    if not dup_entries and not unlogged:
        return False
    dup_rec=_parse_comment_record_dict(dup_comment)
    if not dup_rec or not isinstance(dup_rec.get("key"),str) or not dup_rec["key"]:
        return False
    key=dup_rec["key"]
    dup_sig=_comment_semantic_signature(dup_comment)
    if dup_sig is None:
        return False
    try:
        cid_int=int(cid_str)
    except (TypeError,ValueError):
        return False
    for primary_entry in issue_entries:
        if primary_entry.get("key")!=key or primary_entry.get("duplicate_delivery") is True:
            continue
        pcid=primary_entry.get("comment_id")
        if pcid is None or str(pcid)==cid_str or str(pcid) in voids:
            continue
        pcomment=comments.get(str(pcid))
        if not pcomment or not isinstance(pcomment.get("body"),str):
            continue
        if owner is not None and pcomment.get("author")!=owner:
            continue
        pdigest=hashlib.sha256(pcomment["body"].encode("utf-8")).hexdigest()
        if _entry_digest(primary_entry)!=pdigest:
            continue
        pre_max=primary_entry.get("pre_write_max_comment_id")
        sem_hash=primary_entry.get("semantic_hash")
        if not isinstance(pre_max,int) or isinstance(pre_max,bool) or cid_int<=pre_max:
            continue
        if not isinstance(sem_hash,str) or not sem_hash.strip():
            continue
        if _comment_semantic_signature(pcomment)!=dup_sig:
            continue
        if unlogged:
            unit,attempt=_unit_attempt(dup_rec)
            if (pre_max>=0 and pcomment.get("author")==dup_comment.get("author") and
                    _comment_semantic_hash(dup_comment)==sem_hash and
                    ("brief_key" not in primary_entry or
                     _same_ref(primary_entry["brief_key"],f"brief:{unit}#{attempt}",issue_ref))):
                return True
        if any((de.get("semantic_hash") is None or de.get("semantic_hash")==sem_hash) and
               de.get("primary_comment_id") is not None and str(de.get("primary_comment_id"))==str(pcid)
               for de in dup_entries):
            return True
    return False

def _invalid_logged_cids(issue_ref,issue_dict,owner,raw_comments_by_cid,voids,entries,exclude_ids):
    invalid=set()
    if not entries:
        return invalid
    issue_entries=[e for e in entries if _log_issue(e)==issue_ref]
    if not issue_entries:
        return invalid
    comments_str={str(cid):c for cid,c in raw_comments_by_cid.items()}
    for e in issue_entries:
        cid=e.get("comment_id")
        if cid is None or isinstance(cid,bool):
            continue
        try:
            cid_int=int(cid)
        except (ValueError,TypeError):
            continue
        if cid_int in exclude_ids or str(cid_int) in voids:
            continue
        raw_c=raw_comments_by_cid.get(cid_int)
        if raw_c is None:
            continue
        if raw_c.get("author")!=owner or (e.get("author") is not None and e["author"]!=owner):
            invalid.add(cid_int)
            continue
        rec=_parse_comment_record_dict(raw_c)
        if not rec or not isinstance(rec.get("key"),str) or not rec["key"]:
            invalid.add(cid_int)
            continue
        if any(e.get(field) is not None and rec.get(field)!=e[field] for field in ("key","kind")):
            invalid.add(cid_int)
            continue
        if e.get("brief_key") is not None:
            unit,attempt=_unit_attempt(rec)
            if not _same_ref(e["brief_key"],f"brief:{unit}#{attempt}",issue_ref):
                invalid.add(cid_int)
                continue
        # Normal full-body digests are reconciled by close, merge and patrol.
        if e.get("duplicate_delivery") is not True:
            continue
        if _entry_digest(e)!=hashlib.sha256(raw_c["body"].encode("utf-8")).hexdigest():
            invalid.add(cid_int)
            continue
        if not _is_verified_duplicate_comment(issue_ref,issue_dict,entries,str(cid_int),comments_str,voids,owner=owner):
            invalid.add(cid_int)
    return invalid

def _verified_duplicate_cids(issue_ref,issue_dict,raw_records,voids,entries,*,owner=None,allow_unlogged=False):
    key_counts=Counter(r.get("key") for r in raw_records if str(r.get("_id")) not in voids and isinstance(r.get("key"),str))
    dup_keys={k for k,cnt in key_counts.items() if cnt>1}
    if not dup_keys:
        return set()
    comments={str(c.get("id")):c for c in issue_dict.get("comments",[]) if c.get("id") is not None}
    verified=set()
    for r in raw_records:
        cid=r.get("_id")
        if str(cid) in voids or r.get("key") not in dup_keys:
            continue
        if _is_verified_duplicate_comment(issue_ref,issue_dict,entries,str(cid),comments,voids,
                                          owner=owner,allow_unlogged=allow_unlogged):
            verified.add(int(cid))
    return verified

def _verify_duplicate_comment_against_logs(state,entries,cid_str,comments):
    voids={str(r.get("comment")) for r in state.raw_records if r.get("kind")=="void" and r.get("by")=="搭档"}
    return _is_verified_duplicate_comment(state.ref,state.issue,entries,cid_str,comments,voids,owner=state.owner)

def _verify_duplicate_deliveries(state,entries,unit,attempt,step):
    comments={str(c.get("id")):c for c in state.issue.get("comments",[]) if c.get("id") is not None}
    for key,obs in state.observed.items():
        if not any(r.get("by") in _UNIT_ROLES and _unit_attempt(r)==(unit,attempt) for r in obs):
            continue
        issue_entries=[e for e in entries if _log_issue(e)==state.ref and e.get("key")==key]
        for entry in issue_entries:
            if entry.get("duplicate_delivery") is True:
                for field in ("comment_id", "primary_comment_id"):
                    comment = comments.get(str(entry.get(field)))
                    if comment and comment.get("author") != state.owner:
                        _fail("I4", step, f"{state.ref}:{key} 重复交回的主评论或副本作者不符")
        if len(obs)<=1:
            continue
        primaries=[]
        for r in obs:
            cid_str=str(r["_id"])
            c=comments.get(cid_str)
            if not c or not isinstance(c.get("body"),str):
                continue
            digest=hashlib.sha256(c["body"].encode("utf-8")).hexdigest()
            if any(str(e.get("comment_id"))==cid_str and _entry_digest(e)==digest and e.get("duplicate_delivery") is not True for e in issue_entries):
                primaries.append(cid_str)
        if len(primaries)!=1:
            _fail("I4",step,f"{state.ref}:{key} 存在重复评论，但缺少唯一主日志条目")
        primary_cid=primaries[0]
        for r in obs:
            cid_str=str(r["_id"])
            if cid_str==primary_cid:
                continue
            if not _verify_duplicate_comment_against_logs(state,entries,cid_str,comments):
                _fail("I4",step,f"{state.ref}:{key} 存在未通过 duplicate_delivery 语义或水位核验的重复评论 #{cid_str}")

def _verify_unit_attempt_digests(state,entries,unit,attempt,step):
    issue_entries=[e for e in entries if _log_issue(e)==state.ref]
    if not issue_entries:
        return
    comments={str(c.get("id")):c for c in state.issue.get("comments",[]) if c.get("id") is not None}
    logs={}
    for e in issue_entries:
        if e.get("comment_id") is not None:
            logs.setdefault(str(e["comment_id"]),[]).append(e)
    for rec in state.records:
        if rec.get("by") not in _UNIT_ROLES or rec.get("kind")=="brief" or _unit_attempt(rec)!=(unit,attempt):
            continue
        cid=str(rec["_id"])
        comment=comments.get(cid)
        if not comment or not isinstance(comment.get("body"),str):
            _fail("I5",step,f"{state.ref}:{rec.get('key')} 缺少平台评论")
        digest=hashlib.sha256(comment["body"].encode("utf-8")).hexdigest()
        if not any(_entry_digest(e)==digest for e in logs.get(cid,[])):
            _fail("I5",step,f"{state.ref}:{rec.get('key')} 在 rc=0 后缺少匹配的 write-log.jsonl 摘要")

def _parse_stdout_json(result):
    if isinstance(result,dict) and isinstance(result.get("stdout"),str):
        try:
            parsed=json.loads(result["stdout"])
            if isinstance(parsed,dict):
                return parsed
        except (ValueError,TypeError):
            return None
    return None

def _issue_prs_from_snapshot(snapshot,issue_ref):
    if not isinstance(snapshot,dict):
        return {}
    if issue_ref in snapshot and isinstance(snapshot[issue_ref],dict):
        return snapshot[issue_ref]
    if any("#" in k and "/" not in k for k in snapshot):
        return snapshot
    return {}

def _expected_baseline_branch(state):
    explicit=state.issue.get("baseline_branch")
    if isinstance(explicit,str) and explicit.strip():
        return explicit.strip()
    repo=state.issue.get("repo")
    number=state.issue.get("number")
    if (not repo or number is None) and isinstance(state.ref,str):
        sep="#" if "#" in state.ref else "!" if "!" in state.ref else None
        if sep:
            repo,number=state.ref.rsplit(sep,1)
    if repo and number is not None:
        return f"loop/{str(repo).replace('/','+')}-{number}-main"
    return None

def _canonical_pr_key(repo, pid):
    raw=str(pid)
    for sep in ("#", "!"):
        if sep in raw:
            r, num = raw.rsplit(sep, 1)
            if "/" in r and num:
                return r, num
    return str(repo), raw

def _repo_prs_from_snapshot(snapshot,repo):
    if not isinstance(snapshot,dict):
        return []
    out=[]
    for key in ("__repo_prs__","repo_prs"):
        container=snapshot.get(key)
        if isinstance(container,dict) and isinstance(container.get(repo),list):
            out.extend(p for p in container[repo] if isinstance(p,dict))
    if isinstance(snapshot.get(repo),list):
        out.extend(p for p in snapshot[repo] if isinstance(p,dict))
    return out

def _has_status_existing(result,payload=None):
    if isinstance(result,dict):
        if result.get("status")=="已存在" or result.get("dedup") is True:
            return True
        stdout=result.get("stdout")
        if isinstance(stdout,str) and "\t已存在" in stdout:
            return True
    if isinstance(payload,dict):
        if payload.get("status")=="已存在" or payload.get("dedup") is True:
            return True
    return False

def _obsolete_pr_warnings(result,payload):
    warnings=[]
    for src in (result,payload):
        if isinstance(src,dict) and isinstance(src.get("obsolete_pr_close_warnings"),list):
            warnings.extend(w for w in src["obsolete_pr_close_warnings"] if isinstance(w,dict))
    return warnings

def _terminal_receipt_log_recovery_allowed(state,session,comment,digest,log_delta,entries):
    if not isinstance(log_delta,list) or len(log_delta)!=1 or comment.get("author")!=state.owner:
        return False
    delivery=session.delivery
    cid=str(delivery["_id"])
    rec=_parse_comment_record_dict(comment)
    if (not rec or rec.get("key")!=delivery["key"] or rec.get("kind")!="receipt" or
            _unit_attempt(rec)!=(session.unit,session.attempt)):
        return False

    def matches(entry):
        return (_log_issue(entry)==state.ref and str(entry.get("comment_id"))==cid and
                _entry_digest(entry)==digest and entry.get("duplicate_delivery") is not True)

    entry=log_delta[0]
    return (isinstance(entry,dict) and matches(entry) and
            _log_metadata_matches_comment(entry,comment,rec,session.key,state.ref) and
            sum(matches(e) for e in entries)==len(log_delta))

def _check_write_identity(argv, result, step, rc=None):
    prefix = f"rc={rc} 写命令" if rc is not None else "被接受的写命令"
    for arg in argv:
        if isinstance(arg, str) and (arg.split("=", 1)[0] in {"--cwd", "--author", "--by"}):
            _fail("I5", step, f"{prefix}含禁止的身份或目录参数: {arg}")
    if isinstance(result, dict) and result.get("loop_cwd_used"):
        _fail("I5", step, f"{prefix if rc is not None else '写命令'}使用 LOOP_CWD 推断身份")

def _check_i5(scope, home, argv, cwd, result, records, step, *, write_log_entries=None, context=None):
    command, rest = _extract_subcmd(argv)
    record_kind = _cli_action_and_flags(rest)[0] if command == "record" else None
    pr_action = _cli_action_and_flags(rest)[0] if command == "pr" else None
    _check_write_identity(argv,result,step)
    context = _path_context(home, cwd) if context is None else context
    if context is None:
        _fail("I5", step, f"实际工作目录不在合法的 Loop 角色或单元目录: {cwd}")
    role = context["role"]
    if command == "pr" and "unit" not in context:
        _fail("I5", step, f"{role} 会话不能执行该写命令: pr")
    entries=_write_log_entries(home,step) if write_log_entries is None else write_log_entries
    partner_rejection_batch=False
    if (role=="搭档" and record_kind=="confirm" and bool(argv) and
            Path(str(argv[0])).name=="loop" and len(records)>1 and
            not any(isinstance(arg,str) and (arg=="--action" or arg.startswith("--action=")) for arg in argv)):
        batch=[_record_state(scope,item,argv,write_log_entries=entries)[1] for item in records]
        last=batch[-1]
        partner_rejection_batch=(last.get("kind")=="confirm" and last.get("by") in {"用户","模拟用户"} and
                                 last.get("decision")=="拒绝" and all(
                                     rec.get("kind")=="problem" and rec.get("by")=="搭档" and
                                     rec.get("triage")=="修" and rec.get("state")=="待修" for rec in batch[:-1]))
    if "unit" in context:
        brief_arg=_arg_value(argv,"--brief")
        requested=brief_arg.split(":",1)[0] if isinstance(brief_arg,str) and _FQ.fullmatch(brief_arg) else _arg_value(argv,"--issue")
        if requested and not _same_path_value(context["issue_ref"],requested,context["windows"]):
            _fail("I5",step,f"单元目录不属于需求 {requested}")
        own_session=None
        raw_written=result["written_records"] if isinstance(result,dict) and isinstance(result.get("written_records"),list) else records
        written_list=[_unpack_observed_record(r) for r in raw_written if isinstance(r,dict)]
        written_keys={r.get("key") for r in written_list if isinstance(r,dict)}
        payload_i5=_parse_stdout_json(result)
        log_delta=result.get("log_delta") if isinstance(result,dict) else None
        for ref,issue,login in scope.select():
            if not _same_path_value(ref,context["issue_ref"],context["windows"]): continue
            state=_Issue(ref, issue, login, write_log_entries=entries, config=scope.config)
            for session in state.sessions:
                if not (_same_path_value(session.unit,context["unit"],context["windows"]) and
                        session.attempt==context["attempt"]): continue
                own_session=session
                if command=="receipt":
                    _verify_duplicate_deliveries(state,entries,session.unit,session.attempt,step)
                keys=written_keys if command=="receipt" else {r.get("key") for r in records}
                terminal=session.stop or session.delivery
                duplicate=terminal and len(state.observed.get(terminal["key"],[]))>1
                status_existing=_has_status_existing(result,payload_i5)
                already=terminal and (terminal["kind"]=="stopped" or terminal["key"] not in keys or
                         duplicate or status_existing)
                if already or (command=="receipt" and not raw_written and log_delta):
                    recovered=False
                    if command=="receipt" and not status_existing:
                        comments_map={str(c.get("id")):c for c in state.issue.get("comments",[]) if c.get("id") is not None}
                        delivery=session.delivery
                        delivery_logged=False
                        dc=None
                        if delivery is not None:
                            dc=comments_map.get(str(delivery["_id"]))
                            if dc and isinstance(dc.get("body"),str):
                                ddigest=hashlib.sha256(dc["body"].encode("utf-8")).hexdigest()
                                delivery_logged=any(
                                    _log_issue(e)==state.ref and str(e.get("comment_id"))==str(delivery["_id"]) and _entry_digest(e)==ddigest
                                    for e in entries
                                )
                        has_body_delta=_reported_body_changed(result)
                        valid_recovery_output=True
                        if isinstance(result,dict):
                            if result.get("status") in {"已存在","已失效","跳过"}:
                                valid_recovery_output=False
                            if isinstance(result.get("stdout"),str):
                                if "\t已失效" in result["stdout"] or "\t跳过" in result["stdout"]:
                                    valid_recovery_output=False
                        if isinstance(payload_i5,dict):
                            if "key" in payload_i5 and (delivery is None or payload_i5.get("key")!=delivery["key"]):
                                valid_recovery_output=False
                            if "url" in payload_i5 and isinstance(dc,dict) and dc.get("url") and payload_i5.get("url")!=dc.get("url"):
                                valid_recovery_output=False
                            if payload_i5.get("status") in {"已存在","已失效","跳过"}:
                                valid_recovery_output=False
                        if delivery_logged and not has_body_delta and valid_recovery_output:
                            if (session.stop is None and
                                    not raw_written and not duplicate and
                                    _terminal_receipt_log_recovery_allowed(state,session,dc,ddigest,log_delta,entries)):
                                # 纯补日志没有新评论，按补齐后的日志核对历史评审。
                                _check_history(state, step)
                                recovered=True
                            elif duplicate and session.stop is None and terminal["key"] in written_keys:
                                recovered=True
                    if not recovered:
                        _fail("I4",step,f"{ref}:{session.key} 已交回或结束，单元会话不能再写入")
                if command=="receipt":
                    _verify_unit_attempt_digests(state,entries,session.unit,session.attempt,step)
        if own_session is None: _fail("I5",step,"该目录没有对应的简报")
        allowed=(command=="ruling" if role=="裁决" else
                 record_kind=="follow" if role=="跟进" else
                 command=="receipt" or (command=="pr" and pr_action=="create" and _is_delivery_pr_unit(own_session.unit)))
        if not allowed: _fail("I5",step,f"{role} 会话不能执行该写命令: {command}")
        if (command in {"receipt","ruling"} or (command=="pr" and pr_action=="create")) and _arg_value(argv,"--brief")!=f"{own_session.state.ref}:{own_session.key}":
            _fail("I5",step,"回执、裁决或创建 PR 必须指定本会话的完整 --brief")
        if command=="pr":
            if records:
                _fail("I5",step,"loop pr create 不得写入台账记录")
            _check_unit_workdir(home,cwd,context,own_session,step)
        if command=="receipt" and context["unit"] not in {"1","2"} and _arg_value(argv,"--design-file") is not None:
            _fail("I5",step,"只有阶段 1、2 的回执可携带设计文件")
        if command in {"receipt","ruling"} and records:
            terminal="receipt" if command=="receipt" else "ruling"
            returned=[r for r in records if r.get("by") in _UNIT_ROLES]
            if returned and (returned[-1].get("kind")!=terminal or
                    sum(r.get("kind")==terminal for r in returned)!=1):
                _fail("I5",step,"同批拆出的单元记录必须以唯一回执或裁决结尾")
    for item in records:
        state, rec = _record_state(scope, item, argv, write_log_entries=entries)
        kind, by = rec.get("kind"), rec.get("by")
        actor = by
        if kind == "confirm" and by in {"用户", "模拟用户"}:
            actor = "搭档"
        elif kind == "confirm" and by == "偏好":
            actor = "调度"
        if actor != role or by not in _WRITERS.get(kind, set()) or kind == "claim":
            _fail("I5", step, f"目录角色 {role} 不能写 {kind}（by={by}）")
        if kind=="stopped":
            stage,attempt=_unit_attempt(rec)
            expected=f"stop:{state.ref if state else _key_issue(_arg_value(argv,'--action'))}:{stage}#{attempt}"
            brief=f"brief:{stage}#{attempt}"
            if (command!="stop" or Path(str(argv[0])).name!="loop" or
                _arg_value(argv,"--action")!=expected or rec.get("key")!="stopped:"+brief or
                rec.get("brief")!=brief or not isinstance(rec.get("reason"),str) or not rec["reason"].strip() or
                ("host_verified" in rec and rec["host_verified"] is not False) or
                bool(set(rec)-{"v","kind","key","by","stage","attempt","refs","at","brief","reason","host_verified","_id","issue","issue_ref"})):
                _fail("I5",step,"stopped 必须由调度通过 loop stop 按动作写入，并填写简报与原因")
        if kind=="bell" and str(rec.get("key") or "").startswith("bell:stop-fail:"):
            stage,attempt=_unit_attempt(rec)
            ref=state.ref if state else _key_issue(_arg_value(argv,"--action"))
            action=f"stop-fail:{ref}:{stage}#{attempt}"; brief=f"brief:{stage}#{attempt}"
            if (command!="stop" or Path(str(argv[0])).name!="loop" or
                _arg_value(argv,"--action")!=f"stop:{ref}:{stage}#{attempt}" or
                rec.get("key")!="bell:"+action or rec.get("for")!=action or rec.get("to")!="搭档" or
                not any(_same_ref(x,brief,ref) for x in _refs(rec))):
                _fail("I5",step,"结束失败门铃必须由 loop stop 写入并指向搭档及目标简报")
        if state and kind in _UNIT_WRITES and by in _UNIT_ROLES:
            stage,attempt=_unit_attempt(rec)
            stopped=state.record(f"stopped:brief:{stage}#{attempt}")
            if stopped and stopped["_id"]<rec.get("_id",float("inf")):
                _fail("I4",step,f"{state.ref}:brief:{stage}#{attempt} 已结束，不能再写 {kind}")
        stage,attempt=_unit_attempt(rec)
        if stage and not _valid_unit(stage): _fail("I5",step,f"非法逻辑单元 ID: {stage!r}")
        if kind=="problem" and not _valid_pid(rec.get("pid")):
            _fail("I5",step,f"非法问题编号: {rec.get('pid')!r}")
        _check_repair_fields(state, rec, step)
        if kind=="brief" and rec.get("workdir") is not None:
            ref=state.ref if state else rec.get("issue") or rec.get("issue_ref")
            _check_workdirs(home,rec["workdir"],ref,stage,attempt,step)
        unit = context.get("unit")
        if unit is not None:
            if not _same_path_value(stage,unit,context["windows"]) or attempt != context["attempt"]:
                _fail("I5", step, f"目录属于 {unit}#{context['attempt']}，记录却属于 {stage}#{attempt}")
            if state and not _same_path_value(context["issue_ref"],state.ref,context["windows"]):
                _fail("I5", step, f"单元目录不属于需求 {state.ref}")
            if state:
                session = state.session_for(stage, context["attempt"])
                if not session:
                    _fail("I5", step, "该目录没有对应的简报")
                own = session.key
                refs = [x for x in _refs(rec) if isinstance(x, str) and
                        (x.startswith("brief:") or (_FQ.fullmatch(x) and x.split(":",1)[1].startswith("brief:")))]
                if rec.get("brief"):
                    refs.append(rec["brief"])
                if any(not _same_ref(x, own, state.ref) for x in refs):
                    _fail("I5", step, "单元会话写入了其他简报名下的记录")
                brief_arg = _arg_value(argv, "--brief")
                if brief_arg and not _same_ref(brief_arg, own, state.ref):
                    _fail("I5", step, "--brief 指向其他会话")
                _check_unit_workdir(home,cwd,context,session,step)
            context["unit"]=stage
        if kind == "design" and role == "阶段" and context.get("unit") not in {"1", "2"}:
            _fail("I5", step, "只有阶段 1、2 会话能写 design")
        if kind=="receipt" and context.get("unit"):
            unit=context["unit"]
            if unit not in {"1","2"} and (rec.get("design") is not None or rec.get("design_file") is not None):
                _fail("I5",step,"只有阶段 1、2 的回执可携带设计")
            if rec.get("reviews") and not (re.fullmatch(r"3\.\d+",unit) or unit.startswith("3.修-")):
                _fail("I5",step,"只有交付或修复回执可携带评审")
            if rec.get("problems") and unit!="4":
                _fail("I5",step,"只有阶段 4 回执可携带问题")
        if kind == "problem" and role == "阶段" and context.get("unit") != "4":
            _fail("I5", step, "只有阶段 4 会话能写 problem")
        if kind == "problem" and role == "搭档" and (rec.get("triage")!="修" or rec.get("state")!="待修"):
            _fail("I5",step,"搭档代记的问题必须为修、待修")
        if kind=="problem" and role=="搭档" and not (
                record_kind=="problem" or partner_rejection_batch):
            _fail("I5",step,"搭档的问题只能单独记录或随拒绝确认拆出")
        if kind == "review" and role == "阶段" and not re.fullmatch(r"3\.\d+", context.get("unit", "")):
            _fail("I5", step, "只有交付小阶段或修复会话能写 review")
        if kind == "ask" and role == "搭档" and command not in {"reask","ask-downgrade"}:
            _fail("I5", step, "搭档只能重问入口卡点或发起降档确认")
        if kind=="ask" and role=="调度" and state and _arg_value(argv,"--action")!=f"ask:{state.ref}:{rec.get('key')}":
            _fail("I5",step,"调度提问必须通过对应的完整 --action 记账")
        if kind=="ask" and role=="搭档" and command=="ask-downgrade" and (
                not re.fullmatch(r"ask:降档:(?:直行|定型|实证):\d+",str(rec.get("key") or "")) or
                rec.get("options")!=["同意降档","维持原档位"]):
            _fail("I5",step,"降档提问的目标或固定选项无效")
        if kind=="confirm" and by=="偏好" and state:
            text=" ".join(str(rec.get(x) or "") for x in ("key","topic","node"))
            node=next((n for n in ("合并进基线","合并主分支","确认开工","需求设计","测试期望","承接") if n in text),None)
            if node and not _preference_allowed(state,rec,node):
                _fail("I5",step,f"{node} 尚未关闭用户确认，不能自动通过")
        if kind == "follow":
            action = rec.get("action")
            allowed = {"搭档": {"开始", "停"}, "调度": {"停"}, "跟进": {"摘要", "新承诺"}}
            if action not in allowed.get(role, set()):
                _fail("I5", step, f"{role} 不能写 follow={action}")
        if kind == "merge" and command!="merge":
            _fail("I5", step, "合并失败记录只能由 loop merge 产生")


def _ask_ruling_unit(rec):
    stage = str(rec.get("stage") or "")
    if stage.startswith("裁决:"):
        return stage
    key = str(rec.get("key") or "")
    prefix = "ask:待您裁决:"
    if key.startswith(prefix):
        m = _UNIT_ATTEMPT.fullmatch(key[len(prefix):])
        if m:
            return m.group(1)
    return ""


def _check_i3(scope, argv, records, step, *, write_log_entries=None):
    for item in records:
        state, rec = _record_state(scope, item, argv, write_log_entries=write_log_entries)
        if not state:
            continue
        kind = rec.get("kind")
        rec_id = rec.get("_id", float("inf"))
        before = rec_id - 1 if rec_id != float("inf") else None
        if kind == "ruling":
            unit = str(rec.get("stage") or "")
            allowed, _, pid = _policy(state, unit, before)
            if allowed is None:
                continue
            outcome = rec.get("outcome")
            if outcome not in allowed:
                _fail("I3", step, f"{unit} 不允许裁决 {outcome!r}；允许 {sorted(allowed)}")
            if outcome=="超出授权" and rec.get("recommendation") is not None:
                _,options,_=_policy(state,unit,before)
                if options and rec["recommendation"] not in options:
                    _fail("I3",step,"裁决建议不在固定选项内")
            if outcome == "问题分诊":
                triage = rec.get("triage")
                if not isinstance(triage, dict) or pid not in triage or any(
                        value not in {"修", "不修", "改设计"} for value in triage.values()):
                    _fail("I3", step, f"问题分诊必须覆盖 {pid}，且只能选修、不修、改设计")
        if kind == "ask" and rec.get("topic") == "待您裁决":
            unit = _ask_ruling_unit(rec)
            _, options, _ = _policy(state, unit, before)
            actual = rec.get("options")
            if options is not None and (not isinstance(actual, list) or Counter(actual) != Counter(options)):
                _fail("I3", step, f"{unit} 的待您裁决选项被改动: {actual!r}")
        if kind=="confirm" and rec.get("by")!="偏好":
            explicit_asks=[a for ref in dict.fromkeys(r for r in _refs(rec) if isinstance(r,str))
                           if (a:=state.record(ref)) and a.get("kind")=="ask"]
            refs=_refs(rec)+([str(rec["key"])[len("confirm:"):]] if str(rec.get("key","")).startswith("confirm:") else [])
            asks=[a for ref in dict.fromkeys(r for r in refs if isinstance(r,str))
                  if (a:=state.record(ref)) and a.get("kind")=="ask"]
            if rec.get("choice")=="转入3.修解冲突":
                if (len(explicit_asks)!=1 or len(asks)!=1 or asks[0] is not explicit_asks[0]
                        or asks[0].get("topic")!="主干合并冲突"
                        or not str(asks[0].get("key") or "").startswith("ask:主干合并冲突:")
                        or rec.get("decision")!="拒绝"):
                    _fail("I3",step,"转入3.修解冲突确认必须且只能显式引用唯一主干合并冲突提问且 decision=拒绝")
            for ask in asks:
                opts=ask.get("options")
                if isinstance(opts,list) and opts:
                    choice=rec.get("choice")
                    if choice is not None and choice not in opts:
                        _fail("I3",step,f"确认选项 {choice!r} 不在提问选项内")
                    conflict_repair=(
                        ask.get("topic")=="主干合并冲突"
                        and str(ask.get("key") or "").startswith("ask:主干合并冲突:")
                        and choice=="转入3.修解冲突"
                        and rec.get("decision")=="拒绝"
                    )
                    if rec.get("decision") is not None and not conflict_repair:
                        _fail("I3",step,f"提问 {ask['key']} 有固定选项，confirm 不能混填 decision")
        elif kind=="confirm" and rec.get("choice") is not None:
            refs=_refs(rec)+([str(rec["key"])[len("confirm:"):]] if str(rec.get("key","")).startswith("confirm:") else [])
            asks=[state.record(ref) for ref in refs]
            for ask in asks:
                if ask and ask.get("kind")=="ask" and isinstance(ask.get("options"),list) and rec["choice"] not in ask["options"]:
                    _fail("I3",step,f"确认选项 {rec['choice']!r} 不在提问选项内")
        is_merge_confirm_rec = kind in {"ask","confirm"} and (
            "合并进基线" in str(rec.get("key", ""))
            or rec.get("topic") == "合并进基线"
            or rec.get("node") == "合并进基线"
            or (kind == "confirm" and any(
                (ask := state.record(ref)) and ask.get("topic") == "合并进基线"
                for ref in _refs(rec)
            ))
        )
        if is_merge_confirm_rec:
            key=str(rec["key"]); match=re.search(r"合并进基线:(.+#\d+):([0-9a-f]{8}):([^:]+)$",key)
            unit,attempt=_unit_attempt(rec)
            if "合并进基线" in key and (key.startswith("ask:") or key.startswith("confirm:自动:")):
                if not match: _fail("I3",step,"合并确认 key 缺少 PR 和 head 摘要")
                if key.startswith("confirm:自动:") and (rec.get("pr") is None or rec.get("head") is None):
                    _fail("I3",step,"自动合并确认缺少 PR 或完整 head")
                pr=state.issue.get("prs",{}).get(f"{unit}#{attempt}") or {}
                pid=rec.get("pr",pr.get("pr")); head=rec.get("head",pr.get("head"))
                if pid is not None and match.group(2)!=hashlib.sha256(str(pid).encode()).hexdigest()[:8]:
                    _fail("I3",step,"合并确认 key 的 PR 摘要不匹配")
                if head is not None and match.group(3)!=str(head)[:8]:
                    _fail("I3",step,"合并确认 key 的 head 摘要不匹配")
            if kind=="confirm":
                refs=_refs(rec)+([key[len("confirm:"):]] if key.startswith("confirm:") else [])
                for ref in refs:
                    ask=state.record(ref)
                    if ask and ask.get("topic")=="合并进基线" and any(
                            ask.get(name) is not None and str(rec.get(name))!=str(ask.get(name)) for name in ("pr","head")):
                        _fail("I3",step,"确认必须绑定被回答提问中的 PR 和 head")
            session=state.session_for(unit,attempt)
            if (kind=="ask" or _approved(rec)) and (not session or not session.late_delivery):
                delivery_receipt=_session_delivery_receipt(session)
                pinned=_receipt_delivery_pr(delivery_receipt)
                if delivery_receipt is None:
                    _fail("I2",step,"缺少正式交回回执，不能发起或通过合并确认")
                if not pinned:
                    _fail("I2",step,"回执缺少交回 PR/head 锁定信息，不能发起或通过合并确认")
                if kind=="ask":
                    if ((rec.get("pr") is not None and str(rec.get("pr"))!=pinned[0]) or
                            (rec.get("head") is not None and str(rec.get("head"))!=pinned[1])):
                        _fail("I2",step,"合并提问的 PR 或完整 head 与交回回执不一致")
                elif rec.get("pr")!=pinned[0] or rec.get("head")!=pinned[1]:
                    _fail("I2",step,"合并确认的 PR 或完整 head 与交回回执不一致")


def _reported_body_changed(result):
    if isinstance(result,str):
        try: return _reported_body_changed(json.loads(result))
        except (ValueError,TypeError): return False
    if isinstance(result,list): return any(_reported_body_changed(item) for item in result)
    if not isinstance(result,dict): return False
    return bool(result.get("body_changed") or result.get("body_changed_issues")) or any(
        _reported_body_changed(result.get(key)) for key in ("result","stdout"))

def _is_newly_landed_record(rec, result):
    if not (isinstance(result, dict) and isinstance(result.get("written_records"), list)):
        return True
    rec_id = rec.get("_id")
    rec_key = rec.get("key")
    for raw in result["written_records"]:
        unpacked = _unpack_observed_record(raw)
        if not isinstance(unpacked, dict):
            continue
        item_cid = unpacked.get("comment_id") if unpacked.get("comment_id") is not None else unpacked.get("_id")
        if rec_id is not None and item_cid is not None:
            if item_cid == rec_id:
                return True
        elif rec_key is not None and unpacked.get("key") == rec_key:
            return True
    return False

_EVIDENCE_MARKERS = re.compile(r"^(?:(?:[-*+•·>]|\[[ xX]?\])\s*|\d+[.)](?:\s+|$))+")
_PLACEHOLDER = re.compile(r"tbd|todo|待补充|待定|待完善|待填写|暂无|none|n/a|na|\.{2,}|…+|_+|-+|/+|<[^>]+>", re.I)
_TEMPLATE_LINES = {
    "一句话说明本需求要解决什么问题、面向谁使用以及核心价值。", "明确列出本次纳入交付的核心改动与能力",
    "明确列出本次不包含的范围与边界，防止蔓延", "写出可客观验证的第一条业务或技术验收标准",
    "执行关键操作或输入典型数据", "输出符合预期且无报错",
    "外部不可信或易变输入（必须校验与隔离）：明确列出外部用户输入、接口回调或并发争用等需防御的边界",
    "受信任本地环境（明确不防）：明确列出单用户本机运行态等无需过度防御的假设边界",
}


def _has_live_evidence(value):
    if not isinstance(value, str):
        return False
    for line in value.splitlines():
        text = _EVIDENCE_MARKERS.sub("", line.strip()).strip()
        plain = re.sub(r"[*_`~]", "", text).strip()
        if plain and plain not in _TEMPLATE_LINES and not _PLACEHOLDER.fullmatch(plain):
            return True
    return False


def _check_review_timestamps(brief, reviews, receipt, step):
    if not reviews:
        return
    if any("completed_at" in r for r in reviews):
        _fail("I3", step, "评审落盘只允许 at，不能保留 completed_at")
    times = [_aware_time(r.get("at")) for r in (brief, *reviews)]
    if receipt is not None:
        times.append(_aware_time(receipt.get("at")))
    if None in times or any(a > b for a, b in zip(times, times[1:])):
        _fail("I3", step, f"{brief['key']} 简报、评审和回执时间必须带时区且依次不减")


def _check_landed_terminal_delivery(state, rec, records, result, step):
    kind = rec.get("kind")
    if kind not in {"receipt", "ruling"}:
        return
    if "late" in rec and not isinstance(rec["late"], bool):
        _fail("I5", step, "late 必须为布尔值")
    unit, attempt = _unit_attempt(rec)
    session = state.session_for(unit, attempt)
    if not session:
        return
    rec_id = rec.get("_id")
    pre_state = _delivery_pre_state(state, session, rec_id) if isinstance(rec_id, int) else state
    pre_session = pre_state.session_for(unit, attempt)
    external = state.issue.get("state") == "closed" and not pre_state.records_of("close")
    stopped = bool(pre_state.corrupt or external or (pre_session and _exit_reason(pre_state, pre_session)))
    if kind == "receipt" and _completing(rec):
        for check in rec.get("checks") or ():
            if not isinstance(check, dict) or not _has_live_evidence(check.get("evidence")):
                _fail("RECEIPT", step, f"{unit}#{attempt} 新回执 evidence 不能为空或仅含占位符")
    if stopped and rec.get("late") is not True:
        _fail("I4", step, f"{state.ref}:{session.key} 停止后交回必须标记 late=true")
    if not stopped and rec.get("late") is True:
        _fail("I4", step, f"{state.ref}:{session.key} 没有停止条件，不能标记 late=true")
    if stopped:
        children = [
            r for r in state.raw_records
            if session.brief["_id"] < r["_id"] < rec.get("_id", float("inf"))
            and r.get("kind") in {"design", "review", "problem"}
            and r.get("by") in {"阶段", "修复"}
            and _unit_attempt(r) == (unit, attempt)
        ]
        children.extend(
            r for r in records
            if r.get("kind") in {"design", "review", "problem"}
            and _unit_attempt(r) == (unit, attempt)
        )
        if children:
            _fail("I4", step, "迟到交回不得写入附带的设计、评审或问题")
        if _reported_body_changed(result):
            _fail("I4", step, "迟到交回不得修改需求正文")
        return
    if kind != "receipt":
        return
    complete = _completing(rec)
    designs = [
        r for r in state.records_of("design", rec.get("_id"))
        if r.get("by") == "阶段" and _unit_attempt(r) == (unit, attempt)
    ]
    if len(designs) > 1 or any(not any(_same_ref(ref, d["key"], state.ref) for ref in _refs(rec)) for d in designs):
        _fail("I5", step, "回执必须引用随本次交回拆出的唯一设计记录")
    reviews = [r for r in state.records_of("review", rec.get("_id")) if _unit_attempt(r) == (unit, attempt)]
    _check_review_timestamps(session.brief, reviews, rec, step)
    for index, review in enumerate(reviews, 1):
        round_no, passed, blocking = review.get("round"), review.get("pass"), review.get("blocking")
        if (
            type(round_no) is not int
            or round_no != index
            or not isinstance(passed, bool)
            or type(blocking) is not int
            or blocking < 0
            or (passed and blocking != 0)
        ):
            _fail("I3", step, f"{unit}#{attempt} 的评审轮次或结论无效")
    locked = _review_locked(state, unit, attempt, rec.get("_id"))
    if locked and rec.get("status") == "待确认":
        _fail("I3", step, f"{unit}#{attempt} 评审已到上限，只能交卡住回执")
    if not _valid_receipt_checks(rec, session.brief):
        _fail("RECEIPT", step, f"{unit}#{attempt} 回执未覆盖完成判定或包含失败项")
    if unit.startswith("3.修-"):
        fixes = rec.get("fixes")
        problems = session.brief.get("problems", []) or []
        pids = {str(p.get("pid")) if isinstance(p, dict) else str(p) for p in problems}
        if not isinstance(fixes, dict) or not pids.issubset(fixes) or (complete and "修好" not in fixes.values()):
            _fail("RECEIPT", step, "修复回执未覆盖本批问题或完成回执没有任何问题修好")
    if complete:
        if (re.fullmatch(r"3\.\d+", unit) or unit.startswith("3.修-")) and not reviews:
            _fail("RECEIPT", step, f"{unit}#{attempt} 交付或修复完成回执缺少有效评审记录")
        if (
            (reviews and (reviews[-1].get("pass") is not True or int(reviews[-1].get("blocking") or 0) > 0))
            or locked
        ):
            _fail("RECEIPT", step, f"{unit}#{attempt} 最新评审仍有阻塞却接受了完成回执")
        if unit == "4" and rec.get("result") not in {"通过", "有问题"}:
            _fail("RECEIPT", step, "环境验证的完成回执缺少 result")
        if unit == "4":
            submitted = state.at_submission(rec)
            pending = (_pending_for_completion(submitted, rec["_id"]) if rec.get("result") == "通过"
                       else _pending(_problem_snapshot(submitted, rec["_id"])[0]))
            if rec.get("result") == "有问题" and not pending:
                _fail("RECEIPT", step, "环境验证报有问题，但有效台账没有待处理问题")
            if rec.get("result") == "通过" and pending:
                _fail("I7", step, f"环境验证通过时仍有待处理问题: {sorted(pending)}")

def _check_write_transitions(scope, argv, records, result, step, *, write_log_entries=None,
                             require_mainline_evidence=False):
    for item in records:
        state,rec=_record_state(scope,item,argv,write_log_entries=write_log_entries)
        if not state: continue
        kind=rec.get("kind")
        _check_mainline_record(state,rec,step)
        if kind == "plan" and _is_newly_landed_record(rec, result):
            _validate_plan_repo_tracks(state, rec, step, live=True)
        if (kind == "brief" and "_id" in rec and _is_delivery_pr_unit(rec.get("stage"))
                and _is_newly_landed_record(rec, result)):
            _check_track_ancestry(state, step, brief=rec)
        if kind in {"receipt","ruling"} and _is_newly_landed_record(rec,result):
            _check_landed_terminal_delivery(state,rec,records,result,step)
        if kind=="ask" and "_id" in rec and _is_newly_landed_record(rec,result):
            before_ask=rec["_id"]-1
            ask_key=str(rec.get("key") or "")
            if rec.get("topic")=="主干合并冲突" or ask_key.startswith("ask:主干合并冲突:"):
                conflict=_mainline_conflict(state,before_ask)
                if (not conflict or ask_key!=conflict[3] or rec.get("repo")!=conflict[2]
                        or _unit_attempt(rec)!=(conflict[0],conflict[1].attempt)
                        or rec.get("options")!=["转入3.修解冲突","改计划","收尾（暂停）","收尾（放弃）"]
                        or not any(_same_ref(r,conflict[1].delivery["key"],state.ref) for r in _refs(rec))):
                    _fail("I2",step,f"无有效主干合并冲突前提或冲突提问字段不匹配: {ask_key}")
            if rec.get("topic")=="合并主分支" or _MAINLINE_ASK.fullmatch(ask_key):
                if (_pending_conflict_choice(state,before_ask) or _pending_conflict_repair(state,before_ask)
                        or _has_active_mainline_conflict(state,before_ask)):
                    _fail("I2",step,f"存在未结主干合并冲突或冲突返修，不能发起合并主分支提问: {ask_key}")
                plan_b=state.effective_plan(before_ask) or {}
                if any(str(s.get("id"))=="5" for s in plan_b.get("stages",[]) if isinstance(s,dict)):
                    att5=_latest_unit_session(state,"5",before_ask)
                    if not att5 or _completion_evidence(state,att5,before_ask) is None:
                        _fail("I2",step,f"阶段 5 缺少有效完成依据，不能发起合并主分支提问: {ask_key}")
                    m5=re.match(r"^ask:合并主分支:5#(\d+)(?::|$)",ask_key)
                    if m5 and int(m5.group(1))!=att5.attempt:
                        _fail("I2",step,f"合并主分支提问指向过期阶段 5 尝试: {ask_key}")
        if kind=="confirm" and rec.get("choice")=="转入3.修解冲突" and "_id" in rec and _is_newly_landed_record(rec,result):
            explicit_asks=[a for ref in dict.fromkeys(r for r in _refs(rec) if isinstance(r,str))
                           if (a:=state.record(ref)) and a.get("kind")=="ask"]
            all_asks=list({a["key"]: a for a in _confirm_asks(state,rec)}.values())
            if (len(explicit_asks)!=1 or len(all_asks)!=1 or all_asks[0] is not explicit_asks[0]
                    or all_asks[0].get("topic")!="主干合并冲突"
                    or not str(all_asks[0].get("key") or "").startswith("ask:主干合并冲突:")
                    or rec.get("decision")!="拒绝"):
                _fail("I3",step,"冲突直修确认必须且只能显式引用唯一主干合并冲突提问并填写 decision=拒绝")
            target_ask=all_asks[0]
            ask_repo=target_ask.get("repo")
            raw_batch=[_record_state(scope,it,argv,write_log_entries=write_log_entries)
                       for it in records if isinstance(it,dict) and it.get("kind")=="problem"]
            if not raw_batch:
                _fail("I5",step,"冲突直修确认必须同时拆出非空同仓待修问题")
            if any(p_st is None or p_st.ref!=state.ref for p_st,_ in raw_batch):
                _fail("I5",step,"冲突直修确认拆出的问题必须属于当前需求")
            batch_probs=[p_rec for _,p_rec in raw_batch]
            if any(not _is_newly_landed_record(p,result) for p in batch_probs):
                _fail("I5",step,"冲突直修确认拆出的问题必须为本批次新落盘记录")
            if any(not any(_same_ref(r,target_ask["key"],state.ref) for r in _refs(p)) for p in batch_probs):
                _fail("I5",step,f"冲突直修确认拆出的问题必须引用提问 {target_ask['key']}")
            if any(p.get("triage")!="修" or p.get("state")!="待修" for p in batch_probs):
                _fail("I5",step,"冲突直修确认拆出的问题必须为 triage=修 且 state=待修")
            if any(p.get("repo")!=ask_repo for p in batch_probs):
                _fail("I5",step,f"冲突直修确认只能拆出目标仓 {ask_repo!r} 的问题")
            if any(not (isinstance(p.get("_id"),int) and target_ask["_id"]<p["_id"]<rec["_id"]) for p in batch_probs):
                _fail("I5",step,f"冲突直修确认拆出的问题必须位于提问 {target_ask['key']} 与本条确认之间")
            effective_ids={r["_id"] for r in state.records}
            if any(p["_id"] not in effective_ids for p in batch_probs):
                _fail("I5",step,"冲突直修确认拆出的问题必须为有效落盘记录")
            if state.confirm_for(target_ask["key"],rec["_id"]-1) is not None:
                _fail("I3",step,f"主干合并冲突提问 {target_ask['key']} 已被回答，不能重复转入冲突直修")
            batch_prob_ids={p["_id"] for p in batch_probs}
            min_prob_id=min(batch_prob_ids)
            intervening=[
                r for r in state.records
                if min_prob_id<=r["_id"]<rec["_id"] and r["_id"] not in batch_prob_ids
            ]
            if intervening:
                _fail("I3",step,f"冲突直修确认批次记录不连续，期间存在插队记录: {[r.get('key') for r in intervening]}")
            before_batch=min_prob_id-1
            mc_before=_mainline_conflict(state,before_batch)
            if (not mc_before or mc_before[3]!=target_ask["key"] or mc_before[2]!=ask_repo
                    or (mc_before[0],mc_before[1].attempt)!=_unit_attempt(target_ask)):
                _fail("I3",step,f"主干合并冲突提问 {target_ask['key']} 已失效或与当前冲突状态不符")
        if kind in {"ask","confirm","merge"}:
            unit,attempt=_unit_attempt(rec)
            session=state.session_for(unit,attempt)
            merge_record = kind == "merge" or "合并进基线" in _record_confirm_text(state, rec)
            terminal_record=merge_record or any("合并主分支" in str(rec.get(name) or "") for name in ("key","topic","node"))
            is_waived_merge_failure=(
                session is not None
                and kind=="merge"
                and str(rec.get("key") or "")==f"merge:{unit}#{attempt}:失败"
                and bool(rec.get("reason"))
                and _ruling_waive_evidence(state,session,rec.get("_id")) is not None
            )
            if session and terminal_record and session.late_delivery and not is_waived_merge_failure:
                _fail("I4",step,f"{state.ref}:{session.key} 的迟到交回不能确认或合并")
            if (session and session.role == "裁决" and kind == "ask"
                    and _ruling_invalidated_by_redo(state, session, rec.get("_id"))):
                _fail("I4", step, f"{state.ref}:{session.key} 失效裁决不能发起提问")
            if session and merge_record and _fix_batch_obsoleted_by_redo4(state, session, rec.get("_id")):
                _fail("I2", step, f"{state.ref}:{session.key} 修复批次已失效，不能确认或合并")
            if session and merge_record and _obsolete_delivery(state,session,rec.get("_id")):
                _fail("I2",step,f"{state.ref}:{session.key} 的旧设计尝试不能确认或合并")
        if kind=="confirm" and "reset" in rec and not isinstance(rec["reset"],bool):
            _fail("I5",step,"reset 必须为布尔值")
        if rec.get("kind")=="plan":
            stages=rec.get("stages")
            if not isinstance(stages,list): _fail("PLAN",step,"路线缺少阶段清单")
            ids=[str(s.get("id")) for s in stages if isinstance(s,dict)]
            delivery=[int(x.split(".")[1]) for x in ids if re.fullmatch(r"3\.\d+",x)]
            invalid=(len(ids)!=len(stages) or len(ids)!=len(set(ids)) or
                     any(not (x in {"1","2","3","4","5"} or re.fullmatch(r"3\.\d+",x)) for x in ids) or
                     ("3" in ids and bool(delivery)) or delivery!=list(range(1,len(delivery)+1)) or
                     (rec.get("confirm") or {}).get("合并主分支")=="关")
            if invalid: _fail("PLAN",step,f"被接受的路线不符合阶段编号或主分支确认规则: {ids}")
            prior,prior_tier=state.effective_plan_tier(rec["_id"]-1) if "_id" in rec else (None,"定型")
            if not _tier_plan_allowed(state,prior_tier if prior else None,rec,rec.get("_id")):
                _fail("PLAN",step,"路线档位无效或未经确认降档")
            refs=[state.record(ref) for ref in _refs(rec)]
            redesign=any(a and (str(a.get("key","")).startswith("ask:改设计:") or
                         (state.confirm_for(a["key"],rec.get("_id")) or {}).get("choice")=="回需求规划") for a in refs)
            if redesign and (not {"2","4"}.issubset({str(x) for x in rec.get("redo",[])}) or
                             "2" not in ids or "4" not in ids or ids.index("2")>ids.index("4")):
                _fail("PLAN",step,"回需求规划必须重做并依次包含阶段 2 和 4")
        if rec.get("kind")=="brief" and "_id" in rec:
            before=rec["_id"]-1
            runs=state.records_of("run",before)
            closes=state.records_of("close",before)
            if runs and runs[-1].get("state")=="off" and not closes:
                _fail("A8",step,f"{state.ref} 已停工，仍接受了新的会话简报")
            unit,attempt=_unit_attempt(rec)
            if _is_newly_landed_record(rec,result):
                p_choice=_pending_conflict_choice(state,before)
                if p_choice is not None:
                    _fail("I2",step,f"{state.ref} 主干冲突选择尚未落实，不能新开会话 {unit}#{attempt}")
                if _unit_role(unit)=="阶段" and unit=="5" and _has_active_mainline_conflict(state,before):
                    _fail("I2",step,f"{state.ref} 存在未解决的主干合并冲突，不能直接新开阶段 5")
                if _unit_role(unit)=="阶段" and unit in {"4","5"} and _pending_conflict_repair(state,before):
                    _fail("I7",step,f"{state.ref} 存在未完成主干冲突返修，不能跳级新开阶段 {unit}")
                if _unit_role(unit)=="裁决":
                    typ,target=_trigger(state,unit)
                    if typ=="unit" and isinstance(target,dict) and target.get("kind")=="receipt":
                        t_unit,t_att=_target_attempt(state,target)
                        t_sess=state.session_for(t_unit,t_att)
                        if t_sess and _is_stage5_pure_conflict_exempt(state,t_sess,before):
                            _fail("I2",step,f"{state.ref}:{target['key']} 属纯主干合并冲突，不能直接开启裁决会话")
            if rec.get("branch"): _check_branch(state,unit,rec["branch"],step,before)
            if _unit_role(unit)=="修复":
                _check_repair_batch(state, unit, attempt, rec.get("problems"), step, before)
            if attempt>1:
                previous=state.issue.get("prs",{}).get(f"{unit}#{attempt-1}")
                current=state.issue.get("prs",{}).get(f"{unit}#{attempt}")
                cur_lineage=_lineage(state,unit,before)
                if isinstance(previous,dict) and previous.get("state")=="open":
                    old_lineage=_lineage(state,unit,next((s.brief["_id"] for s in state.sessions if s.unit==unit and s.attempt==attempt-1),before))
                    reset=cur_lineage>old_lineage
                    if not reset and (not isinstance(current,dict) or any(
                            name in previous and current.get(name)!=previous.get(name)
                            for name in ("pr","head","ci","required_ci"))):
                        _fail("I5",step,"接着改必须沿用之前开放的 PR、head 和 CI 状态")
                cur_pid=(current.get("pr") or current.get("id") or current.get("number")) if isinstance(current,dict) else None
                if cur_pid is not None:
                    default_repo=state.issue.get("repo") or (state.ref.rsplit("#",1)[0] if "#" in state.ref else state.ref.rsplit("!",1)[0])
                    cur_key=_canonical_pr_key(current.get("repo") or default_repo,cur_pid)
                    for prev_s in state.sessions:
                        if prev_s.unit!=unit or prev_s.attempt>=attempt or prev_s.brief["_id"]>=rec["_id"]:
                            continue
                        if _lineage(state,unit,prev_s.brief["_id"])>=cur_lineage:
                            continue
                        for bucket in ("prs","merged_prs"):
                            prev_pr=state.issue.get(bucket,{}).get(f"{unit}#{prev_s.attempt}")
                            if not isinstance(prev_pr,dict):
                                continue
                            prev_pid=prev_pr.get("pr") or prev_pr.get("id") or prev_pr.get("number")
                            if prev_pid is not None and _canonical_pr_key(prev_pr.get("repo") or default_repo,prev_pid)==cur_key:
                                _fail("I5",step,"切新轮次不能沿用旧轮次的 PR")
            payload=_parse_stdout_json(result)
            is_replay=(
                (isinstance(result,dict) and (result.get("status")=="已存在" or result.get("dedup") is True))
                or (isinstance(payload,dict) and (payload.get("status")=="已存在" or payload.get("dedup") is True))
            )
            pre_prs=result.get("pre_prs") if isinstance(result,dict) else None
            post_prs=result.get("post_prs") if isinstance(result,dict) else None
            if not is_replay and isinstance(pre_prs,dict) and isinstance(post_prs,dict):
                new_branch=rec.get("branch")
                prev_sessions=[
                    s for s in state.sessions
                    if s.unit==unit and s.attempt<attempt and s.brief["_id"]<rec["_id"]
                ]
                new_lineage=_lineage(state,unit,rec["_id"])
                is_new_lineage=False
                if prev_sessions and (new_branch or _is_delivery_pr_unit(unit)):
                    prev_latest=max(prev_sessions,key=lambda s:s.attempt)
                    prev_branch=prev_latest.brief.get("branch")
                    prev_lineage=_lineage(state,unit,prev_latest.brief["_id"])
                    is_new_lineage=(bool(prev_branch) and bool(new_branch) and new_branch!=prev_branch) or (new_lineage>prev_lineage)
                if is_new_lineage:
                    pre_issue_prs=_issue_prs_from_snapshot(pre_prs,state.ref)
                    post_issue_prs=_issue_prs_from_snapshot(post_prs,state.ref)
                    warnings=_obsolete_pr_warnings(result,payload)
                    default_repo=state.issue.get("repo") or (state.ref.rsplit("#",1)[0] if "#" in state.ref else state.ref.rsplit("!",1)[0])
                    expected_base=_expected_baseline_branch(state)
                    older_sessions=[
                        s for s in prev_sessions
                        if (s.brief.get("branch") and s.brief.get("branch")!=new_branch)
                        or _lineage(state,unit,s.brief["_id"])<new_lineage
                    ]
                    grouped={}
                    for s in older_sessions:
                        ua=f"{unit}#{s.attempt}"
                        plan_s=state.effective_plan(s.brief["_id"])
                        stage_repo=next(
                            (str(st.get("repo")) for st in (plan_s or {}).get("stages",[])
                             if isinstance(st,dict) and str(st.get("id"))==s.unit and st.get("repo")),
                            None,
                        )
                        target_repo=str(stage_repo or s.brief.get("repo") or default_repo)
                        known_pr_id=(state.issue.get("merged_prs",{}).get(ua) or {}).get("pr")
                        if not known_pr_id:
                            for r in state.records:
                                if r["_id"]>=rec["_id"]:
                                    continue
                                if _unit_attempt(r)!=(unit,s.attempt):
                                    continue
                                if r.get("kind")=="confirm" and ("合并进基线" in str(r.get("key") or "") or r.get("topic")=="合并进基线" or r.get("node")=="合并进基线"):
                                    if r.get("pr"):
                                        known_pr_id=r["pr"]
                                elif r.get("kind")=="merge" and r.get("pr"):
                                    known_pr_id=r["pr"]
                        candidates_by_key={}
                        pr_obj=pre_issue_prs.get(ua)
                        if isinstance(pr_obj,dict) and not pr_obj.get("error"):
                            pid=pr_obj.get("pr") or pr_obj.get("id") or pr_obj.get("number")
                            if pid is not None:
                                repo=str(pr_obj.get("repo") or target_repo)
                                gkey=_canonical_pr_key(repo,pid)
                                cand=candidates_by_key.setdefault(gkey,{"objs":[],"raw_pids":set(),"from_issue":False})
                                cand["objs"].append(pr_obj)
                                cand["raw_pids"].add(str(pid))
                                cand["from_issue"]=True
                        for rp in _repo_prs_from_snapshot(pre_prs,target_repo):
                            if rp.get("error"):
                                continue
                            rp_pid=rp.get("pr") or rp.get("id") or rp.get("number")
                            if rp_pid is None:
                                continue
                            rp_repo=str(rp.get("repo") or target_repo)
                            gkey=_canonical_pr_key(rp_repo,rp_pid)
                            cand=candidates_by_key.setdefault(gkey,{"objs":[],"raw_pids":set(),"from_issue":False})
                            if not any(existing is rp or existing==rp for existing in cand["objs"]):
                                cand["objs"].append(rp)
                            cand["raw_pids"].add(str(rp_pid))
                        old_branch=s.brief.get("branch")
                        known_key=_canonical_pr_key(target_repo,known_pr_id) if known_pr_id else None
                        matched_keys=set()
                        open_keys=set()
                        merged_keys=set()
                        for gkey,cand in candidates_by_key.items():
                            if gkey[0]!=target_repo:
                                continue
                            objs=cand["objs"]
                            # Legacy attempt snapshots may omit branch metadata.
                            issue_head=old_branch if cand["from_issue"] and not any(p.get("head_branch") or p.get("branch") for p in objs) else None
                            issue_base=expected_base if cand["from_issue"] and not any(p.get("base_branch") for p in objs) else None
                            matching=[
                                p for p in objs if old_branch and expected_base
                                and (p.get("head_branch") or p.get("branch") or issue_head)==old_branch
                                and (p.get("base_branch") or issue_base)==expected_base
                            ]
                            if matching:
                                matched_keys.add(gkey)
                            if any(p.get("state")=="merged" or p.get("merged") is True for p in objs):
                                if matching or cand["from_issue"] or gkey==known_key:
                                    merged_keys.add(gkey)
                            elif any(p.get("state")=="open" for p in matching):
                                open_keys.add(gkey)
                        selected_open=({known_key} if known_key in open_keys else set()) if known_key in matched_keys else open_keys
                        for gkey,cand in candidates_by_key.items():
                            if gkey not in selected_open and gkey not in merged_keys:
                                continue
                            grp=grouped.setdefault(gkey,{"uas":set(),"pre_objs":[],"raw_pids":set(),"target_repos":set()})
                            grp["uas"].add(ua)
                            grp["target_repos"].add(target_repo)
                            grp["raw_pids"].update(cand["raw_pids"])
                            for obj in cand["objs"]:
                                if not any(existing is obj or existing==obj for existing in grp["pre_objs"]):
                                    grp["pre_objs"].append(obj)
                    for gkey,grp in grouped.items():
                        repo,pid_num=gkey
                        uas=grp["uas"]
                        pre_objs=grp["pre_objs"]
                        pid_labels=grp["raw_pids"]|{pid_num,f"{repo}#{pid_num}"}
                        allowed_repos={default_repo}|grp["target_repos"]
                        post_matches=[]
                        for k,p in post_issue_prs.items():
                            if not isinstance(p,dict):
                                continue
                            p_pid=p.get("pr") or p.get("id") or p.get("number")
                            if p_pid is None:
                                if k in uas and (p.get("repo") is None or str(p.get("repo"))==repo) and repo in allowed_repos:
                                    post_matches.append(p)
                            else:
                                p_repo=str(p.get("repo") or (target_repo if len(grp["target_repos"])==1 and k in uas else default_repo))
                                if _canonical_pr_key(p_repo,p_pid)==gkey:
                                    post_matches.append(p)
                                elif not p.get("repo") and k in uas and repo in allowed_repos and _canonical_pr_key(repo,p_pid)==gkey:
                                    post_matches.append(p)
                        post_matches.extend(
                            p for p in _repo_prs_from_snapshot(post_prs,repo)
                            if (p.get("pr") or p.get("id") or p.get("number")) is not None and
                            _canonical_pr_key(str(p.get("repo") or repo),p.get("pr") or p.get("id") or p.get("number"))==gkey
                        )
                        was_merged=any(p.get("state")=="merged" or p.get("merged") is True for p in pre_objs)
                        if was_merged:
                            if not post_matches or any(p.get("state")!="merged" or p.get("merged") is not True for p in post_matches):
                                _fail("I2",step,f"{state.ref}:{sorted(uas)} 已合 PR ({repo} {pid_num}) 切新血统后必须保持 merged")
                            continue
                        if not post_matches or any(p.get("state")!="closed" for p in post_matches):
                            exempt=any(
                                (not w.get("repo") or w.get("repo")==repo)
                                and (str(w.get("pr") or w.get("pr_id")) in pid_labels
                                     if w.get("pr") or w.get("pr_id") else w.get("unit_attempt") in uas)
                                for w in warnings
                            )
                            if not exempt:
                                _fail("I5",step,f"{state.ref}:{sorted(uas)} 切新血统后未关闭旧开放 PR ({repo} {pid_num}) 且未列入单目标告警")
        if rec.get("kind")=="close" and rec.get("result")=="完成":
            if type(rec.get("_id")) is not int:
                _fail("I2",step,f"{state.ref} 完成收尾缺少平台记录")
            _check_close_completion(state,rec,step,require_mainline_evidence=require_mainline_evidence)
            _check_realtime_h6_for_complete_close(state.ref,_host_sessions(scope.store),step)


def _pr_is_merged(pr_obj):
    return isinstance(pr_obj, dict) and (
        pr_obj.get("state") == "merged" or pr_obj.get("merged") is True
    )


def _pr_identity(pr_obj):
    if not isinstance(pr_obj, dict):
        return None, None
    pid = pr_obj.get("pr") or pr_obj.get("id") or pr_obj.get("number")
    head = pr_obj.get("head") or pr_obj.get("head_sha")
    return (str(pid) if pid is not None else None), (str(head) if head is not None else None)


def _snapshot_prs_from_store(store):
    data = _parse_data(store)
    snap = {}
    repo_prs = {}
    for repo, r_obj in (data.get("repos") or {}).items():
        if not isinstance(r_obj, dict):
            continue
        for num_str, iss in (r_obj.get("issues") or {}).items():
            if not isinstance(iss, dict):
                continue
            ref = iss.get("ref") or f"{repo}#{num_str}"
            prs = iss.get("prs")
            snap[ref] = dict(prs) if isinstance(prs, dict) else {}
        extra = r_obj.get("extra_prs")
        if isinstance(extra, list) and extra:
            repo_prs[repo] = [p for p in extra if isinstance(p, dict)]
        raw_repo_prs = r_obj.get("prs")
        if isinstance(raw_repo_prs, list) and raw_repo_prs:
            repo_prs.setdefault(repo, []).extend(p for p in raw_repo_prs if isinstance(p, dict))
        elif isinstance(raw_repo_prs, dict) and raw_repo_prs:
            repo_prs.setdefault(repo, []).extend(p for p in raw_repo_prs.values() if isinstance(p, dict))
    if repo_prs:
        snap["__repo_prs__"] = repo_prs
    return snap


def _extract_snapshot_parts(snapshot, default_ref=None):
    issue_maps = {}
    repo_lists = {}
    if not isinstance(snapshot, dict):
        return issue_maps, repo_lists
    if any("#" in k and "/" not in k for k in snapshot):
        issue_maps[default_ref or ""] = {k: v for k, v in snapshot.items() if isinstance(v, dict)}
        return issue_maps, repo_lists
    for container_key in ("__repo_prs__", "repo_prs"):
        container = snapshot.get(container_key)
        if isinstance(container, dict):
            for repo, plist in container.items():
                if isinstance(plist, list):
                    repo_lists.setdefault(repo, []).extend(p for p in plist if isinstance(p, dict))
    for k, v in snapshot.items():
        if k in {"__repo_prs__", "repo_prs"}:
            continue
        if isinstance(v, dict):
            issue_maps[k] = v
        elif isinstance(v, list):
            repo_lists.setdefault(k, []).extend(p for p in v if isinstance(p, dict))
    return issue_maps, repo_lists


def _newly_merged_prs(pre_prs, post_prs, default_ref=None):
    if not isinstance(pre_prs, dict) or not isinstance(post_prs, dict):
        return [], []
    pre_issues, pre_repos = _extract_snapshot_parts(pre_prs, default_ref)
    post_issues, post_repos = _extract_snapshot_parts(post_prs, default_ref)
    issue_merged = []
    for issue_ref, post_map in post_issues.items():
        pre_map = pre_issues.get(issue_ref) or {}
        for ua, post_pr in post_map.items():
            if not _pr_is_merged(post_pr):
                continue
            pre_pr = pre_map.get(ua)
            if not _pr_is_merged(pre_pr) or _pr_identity(post_pr) != _pr_identity(pre_pr):
                issue_merged.append((issue_ref, ua, post_pr))
    repo_merged = []
    for repo, post_list in post_repos.items():
        pre_by_key = {}
        for pre_pr in pre_repos.get(repo, []):
            if not _pr_is_merged(pre_pr):
                continue
            pre_pid, pre_head = _pr_identity(pre_pr)
            if pre_pid is None:
                continue
            gkey = _canonical_pr_key(str(pre_pr.get("repo") or repo), pre_pid)
            pre_by_key.setdefault(gkey, set()).add(pre_head)
        for post_pr in post_list:
            if not _pr_is_merged(post_pr):
                continue
            post_pid, post_head = _pr_identity(post_pr)
            if post_pid is None:
                repo_merged.append((repo, None, post_pr))
                continue
            gkey = _canonical_pr_key(str(post_pr.get("repo") or repo), post_pid)
            pre_heads = pre_by_key.get(gkey)
            if not pre_heads or (post_head is not None and post_head not in pre_heads):
                repo_merged.append((repo, gkey, post_pr))
    return issue_merged, repo_merged


def _aligned_post_prs_from_store(store, pre_prs, default_ref=None):
    full_post = _snapshot_prs_from_store(store)
    if not isinstance(pre_prs, dict) or not pre_prs:
        return full_post
    pre_issues, pre_repos = _extract_snapshot_parts(pre_prs, default_ref)
    _, post_repos = _extract_snapshot_parts(full_post, default_ref)
    if pre_repos and not pre_issues:
        aligned_repos = {repo: post_repos[repo] for repo in pre_repos if repo in post_repos}
        return {"__repo_prs__": aligned_repos} if aligned_repos else {}
    return full_post


def _result_newly_merged_prs(store, result, default_ref=None):
    if not isinstance(result, dict):
        return [], []
    pre_prs = result.get("pre_prs")
    if not isinstance(pre_prs, dict):
        return [], []
    post_prs = result.get("post_prs")
    effective_post = post_prs if isinstance(post_prs, dict) else _aligned_post_prs_from_store(store, pre_prs, default_ref)
    return _newly_merged_prs(pre_prs, effective_post, default_ref=default_ref)


def _mainline_pr_snapshots(snapshot, default_ref):
    issues, repos = _extract_snapshot_parts(snapshot, default_ref)
    result = {}
    for repo, prs in repos.items():
        for pr in prs:
            pid, _ = _pr_identity(pr)
            if pid:
                result[_canonical_pr_key(repo, pid)] = pr
    for ref, prs in issues.items():
        for pr in prs.values():
            pid, _ = _pr_identity(pr)
            if pid:
                key = _canonical_pr_key(pr.get("repo") or ref.rsplit("#", 1)[0], pid)
                result.setdefault(key, pr)
    return result


def _matches_mainline_pr(pr, baseline, target):
    return (isinstance(pr, dict) and pr.get("same_repo") is True and
            pr.get("head_branch") == baseline and pr.get("base_branch") == target.get("base_branch") and
            _pr_identity(pr)[1] == target.get("head") and _is_sha(target.get("head")))


def _execution_matches(execution, pr, repo):
    return (isinstance(execution, dict) and execution.get("repo") == repo and
            execution.get("pr_id") is not None and
            _canonical_pr_key(repo, execution["pr_id"]) == _canonical_pr_key(repo, _pr_identity(pr)[0]) and
            execution.get("expected_head") == _pr_identity(pr)[1] and
            execution.get("expected_base_branch") == pr.get("base_branch") and
            _is_sha(pr.get("landed_sha")) and execution.get("landed_sha") == pr["landed_sha"] and
            _aware_time(pr.get("merged_at")) is not None and
            _aware_time(execution.get("merged_at")) == _aware_time(pr["merged_at"]))


def _test_targets(state, selected, step):
    plan = state.effective_plan()
    if (not plan or state.corrupt or not state.has_intake or state.takeover_pending
            or any(_reconcile_mismatch(state)) or _design_changes(state)
            or _reconciliation_mismatches(state, state._write_log_entries or [])
            or state.issue.get("merge_evidence_errors")):
        _fail("I2", step, "测试合入缺少有效路线或对账未通过")
    _check_history(state, step)
    repos = _plan_repos(state, plan)
    bindings = _bindings(plan)
    units = [s["id"] for s in plan["stages"] if _is_delivery_pr_unit(s.get("id"))]
    units.extend(dict.fromkeys(s.unit for s in state.sessions if s.role == "修复"
                               and s.brief["_id"] > _effective_cutoff(state, s.unit)))
    required = set()
    baseline = _expected_baseline_branch(state)
    for unit in units:
        done, why = _unit_done(state, unit)
        if not done:
            _fail("I2", step, f"{unit} 尚不能合入测试分支: {why}")
    for session in _delivery_sessions(state):
        unit = session.unit
        if not _session_landed_detail(state, session):
            continue
        repo = _claim_target_repo(state, session.brief, unit).casefold()
        required.add(repo)
        key = f"{unit}#{session.attempt}"
        for table in ("prs", "merged_prs"):
            info = state.issue.get(table, {}).get(key, {})
            if (info.get("base_branch", baseline) != baseline or info.get("same_repo") is False
                    or str(info.get("repo") or repo).casefold() != repo):
                _fail("I2", step, f"{unit} 未合入本仓需求基线")
    keys = [selected.casefold()] if selected is not None else repos
    targets = {repos[k]: bindings[k] for k in keys if k in repos and bindings.get(k, {}).get("test_branch")}
    if not targets:
        _fail("I2", step, "所选参与仓未绑定测试分支")
    for repo, binding in targets.items():
        project = state.project(repo)
        heads = project.get("branch_heads")
        if not isinstance(heads, dict):
            continue
        if repo.casefold() in required and not _is_sha(heads.get(baseline)):
            _fail("I2", step, f"{repo} 交付仓缺少远端基线")
        graph = project.get("ancestry", {})
        upstream = _ancestors(graph, heads.get(binding["base_branch"]), heads.get(binding["release_branch"]))
        commits = project.get("baselines", {}).get(baseline, {}).get("commits", [])
        for commit in commits:
            if not isinstance(commit, dict) or commit.get("via_pr") is not False or commit.get("merged_pr"):
                continue
            parents = graph.get(commit.get("sha"))
            if not isinstance(parents, list) or len(parents) != 2 or parents[1] not in upstream:
                _fail("I2", step, f"{repo} 基线包含未关联 PR 的非同步提交")
    return targets, required


def _check_test_row(state, repo, binding, required, row, before, step):
    project = state.project(repo)
    heads, graph = project.get("branch_heads"), project.get("ancestry")
    baseline = _expected_baseline_branch(state)
    test = binding["test_branch"]
    source = row.get("source_sha")
    status = row.get("status")
    if row.get("test_branch") != test:
        _fail("I2", step, f"{repo} 合入错误测试分支")
    if status == "skipped_no_baseline":
        if (required or isinstance(heads, dict) and heads.get(baseline)
                or "source_sha" in row or "merge_sha" in row):
            _fail("I2", step, f"{repo} 不能跳过需求基线")
        return
    if (status not in ("merged", "already_up_to_date") or not _is_sha(source)
            or (status == "merged" and not _is_sha(row.get("merge_sha")))
            or (status == "already_up_to_date" and "merge_sha" in row)):
        _fail("I2", step, f"{repo} 测试合入结果无效")
    if not isinstance(heads, dict):
        return
    target = heads.get(test)
    if (not _is_sha(target) or heads.get(baseline) != source
            or status == "merged" and row["merge_sha"] != target):
        _fail("I2", step, f"{repo} 测试或基线提交与平台不符")
    if not isinstance(graph, dict):
        return
    if not required and repo.casefold() not in _anchor_repos(state):
        if source not in _ancestors(graph, heads.get(binding["base_branch"])):
            _fail("I2", step, f"{repo} 辅助仓基线未从起点切出")
    if status == "already_up_to_date":
        if source not in _ancestors(graph, target):
            _fail("I2", step, f"{repo} 测试分支尚未包含需求基线")
        return
    parents = graph.get(target)
    if (not isinstance(parents, list) or len(parents) != 2 or parents[1] != source
            or not _is_sha(parents[0]) or (test in before and before[test] not in _first_parent_chain(graph, parents[0]))
            or target in parents or source in _ancestors(graph, parents[0])):
        _fail("I2", step, f"{repo} 测试合入须以原测试提交为首亲、基线为次亲")


def _test_merge_payload(result, rc, step):
    if not isinstance(result, dict):
        _fail("I5", step, "缺少测试合入结果")
    stdout = _parse_stdout_json(result)
    payload = stdout if stdout is not None else result.get("result", result)
    if rc in (1, 2):
        execution_fields = {"status", "stage", "issue", "source_branch", "test_branch", "failed_repo",
                            "completed_repos", "conflict_files", "recovery", "results", "push_unverified"}
        if (stdout is None and not result.get("result") and not execution_fields.intersection(result)
                and not result.get("loop_cwd_used")):
            return None
        if rc == 2 or not isinstance(payload, dict) or not payload.get("failed_repo"):
            _fail("I5", step, "测试合入执行结果与拒绝退出码或失败仓不符")
    if not isinstance(payload, dict):
        _fail("I5", step, "测试合入结果必须为对象")
    return payload


def _check_merge_to_test(scope, rest, result, payload, rc, context, entries, step):
    rejected = payload is None
    if rejected:
        payload = result
    if (result.get("log_delta") or payload.get("landed_comment_ids")
            or _platform_changed({**result, "git_changed": False})
            or any(_result_newly_merged_prs(scope.store, result, default_ref=_arg_value(rest, "--issue")))):
        _fail("I5", step, "测试合入不得修改台账、写入日志或 PR")
    ref, selected = _arg_value(rest, "--issue"), _arg_value(rest, "--repo")
    before = result.get("pre_branch_heads", {})
    completed = payload.get("completed_repos", [])
    error = str(payload.get("error", ""))
    unverified = (payload.get("push_unverified") is True or "PushUnverified" in error
                  or "测试分支已推送，远端回读失败" in error or "已推送但远端测试分支未包含需求基线" in error)
    preflight = rc == 3 and not str(result.get("stdout", "")).strip() and not any(
        field in payload for field in ("stage", "failed_repo", "completed_repos", "recovery", "results"))
    if (rc not in (0, 1, 2, 3, 4) or not isinstance(completed, list) or not all(isinstance(x, str) for x in completed)
            or len(set(completed)) != len(completed) or payload.get("exit_code", rc) != rc
            or (rc == 4) != bool(completed or unverified)
            or rc != 0 and ("results" in payload or result.get("git_changed") and rc != 4)
            or rc in (1, 2) and (payload.get("stage") == "B" or payload.get("retryable") is True)
            or rc == 3 and payload.get("retryable") is False
            or rc in (3, 4) and not preflight and payload.get("stage") != "B"
            or payload.get("conflict_files") and not (rc == 1 or rc == 4 and completed and not unverified)
            or payload.get("status") not in (None, {1: "拒绝", 3: "待重试", 4: "部分提交失败"}.get(rc))):
        _fail("I5", step, "测试合入结果与提交阶段或退出码不符")
    if not rejected and (
            not context or context.get("role") not in {"搭档", "调度"} or "unit" in context or not ref
            or "--mainline" in rest or "--update-branch" in rest
            or any(_arg_value(rest, k) is not None for k in ("--action", "--pr", "--merge-method"))):
        _fail("I5", step, "测试合入角色或参数越界")
    if rejected or preflight:
        projects = _parse_data(scope.store).get("repos", {})
        if any(old != projects.get(repo, {}).get("branch_heads", {}) for repo, old in before.items()):
            _fail("I5", step, "前置拒绝不得推送分支")
        return
    issues = scope.select(ref)
    if len(issues) != 1 or payload.get("issue", ref if rc == 1 else None) != ref:
        _fail("I2", step, "测试合入未绑定所选需求")
    state = _Issue(*issues[0], write_log_entries=entries, config=scope.config)
    targets, required = _test_targets(state, selected, step)
    baseline = _expected_baseline_branch(state)
    if rc == 0:
        results = payload.get("results")
        if (payload.get("source_branch") != baseline or not isinstance(results, list)
                or len(results) != len(targets) or any(not isinstance(row, dict)
                    or not isinstance(row.get("repo"), str) for row in results)
                or {row["repo"] for row in results} != targets.keys()):
            _fail("I2", step, "测试合入来源或结果仓库集合不符")
        rows = {row["repo"]: row for row in results}
    else:
        failed = payload.get("failed_repo")
        recovery = str(payload.get("recovery", "")).split()
        if rc != 1 and (recovery[:3] != ["loop", "merge", "--to-test"] or _arg_value(recovery, "--issue") != ref
                or _arg_value(recovery, "--repo") != selected or "--json" not in recovery):
            _fail("I5", step, "测试合入恢复命令未绑定原需求和选仓范围")
        if (not isinstance(failed, str) or failed not in targets or failed in completed
                or payload.get("test_branch") != targets[failed]["test_branch"]
                or not set(completed) <= targets.keys()):
            _fail("I5", step, "测试合入失败仓与已推仓不符")
        rows = {}
        for repo in completed:
            heads = state.project(repo).get("branch_heads")
            if isinstance(heads, dict):
                test = targets[repo]["test_branch"]
                rows[repo] = dict(status="merged", test_branch=test, source_sha=heads.get(baseline),
                                  merge_sha=heads.get(test))
    for repo, old in before.items():
        after = state.project(repo).get("branch_heads", {})
        changed = {key for key in old.keys() | after.keys() if old.get(key) != after.get(key)}
        status = rows.get(repo, {}).get("status")
        if not changed and status != "merged":
            continue
        test = targets.get(repo, {}).get("test_branch")
        if not test or changed != {test}:
            _fail("I2", step, f"{repo} 发生未授权的分支变更")
        failed = repo == payload.get("failed_repo")
        if status == "merged" or (failed and unverified):
            continue
        graph = state.project(repo).get("ancestry", {})
        if old.get(test) in _first_parent_chain(graph, after.get(test)):
            if status == "already_up_to_date":
                continue
            if failed and _is_sha(after.get(baseline)) and after[baseline] not in _ancestors(graph, after.get(test)):
                continue
        _fail("I2", step, f"{repo} 的测试分支变更与重试结果不符")
    for repo, row in rows.items():
        _check_test_row(state, repo, targets[repo], repo.casefold() in required, row, before.get(repo, {}), step)


_UPDATE_BRANCH_BUSINESS_KEYS = frozenset({
    "status", "merged", "updated_branch", "accepted", "retryable",
    "ci_pending", "merge_state", "pr", "new_head", "previous_head", "reask_cmd",
})


def _pr_snapshot_changed(pre_pr, post_pr):
    if not isinstance(pre_pr, dict) or not isinstance(post_pr, dict):
        return pre_pr != post_pr
    return (
        _pr_identity(pre_pr) != _pr_identity(post_pr)
        or _pr_is_merged(pre_pr) != _pr_is_merged(post_pr)
        or pre_pr.get("state") != post_pr.get("state")
        or pre_pr.get("base_branch") != post_pr.get("base_branch")
        or pre_pr.get("head_branch") != post_pr.get("head_branch")
        or pre_pr.get("draft") != post_pr.get("draft")
    )


def _check_mainline_update_branch(state, repo, baseline, release, result, rc, payload, has_business_payload,
                                  pre, post, created, merged, previous, witness, rest, step):
    deleted = pre.keys() - post.keys()
    if created or deleted or merged or payload.get("merged") is True or witness != previous:
        _fail("I2", step, "merge --mainline --update-branch 不得建/删 PR、合入主干或写入执行见证")
    if rc != 3:
        _fail("I2", step, f"merge --mainline --update-branch 必须返回 rc=3 待 CI 与重确认，不能返回 rc={rc}")
    head_changed = {k for k in (pre.keys() & post.keys()) if _pr_identity(pre[k])[1] != _pr_identity(post[k])[1]}
    non_head_mutated = {
        k for k in (pre.keys() & post.keys())
        if k not in head_changed and _pr_snapshot_changed(pre[k], post[k])
    }
    claimed_updated = payload.get("updated_branch") is True
    claimed_accepted = payload.get("accepted") is True
    if not (claimed_updated or claimed_accepted or head_changed):
        if non_head_mutated:
            _fail("I2", step, "merge --mainline --update-branch 未同步时不得变更平台 PR 状态或分支")
        if not has_business_payload:
            return
        if payload.get("merge_state") != "unknown" or payload.get("retryable") is not True:
            _fail("I2", step, "merge --mainline --update-branch 未同步时仅允许 merge_state=unknown 且 retryable=true 返回 rc=3")
        accepted_u = _latest_valid_mainline_confirm(state, None)
        if not accepted_u:
            _fail("I2", step, "merge --mainline --update-branch 缺少最新有效用户主干确认")
        ask_u, confirm_u = accepted_u
        targets_u = ask_u.get("targets")
        if (confirm_u.get("delegate_merge") is not True or not _valid_mainline_targets(targets_u)
                or confirm_u.get("targets") != targets_u or repo not in targets_u):
            _fail("I2", step, "merge --mainline --update-branch 缺少与提问一致的用户授权快照")
        target_u = targets_u[repo]
        pid_u = _arg_value(rest, "--pr") or payload.get("pr")
        if pid_u is not None:
            key_u = _canonical_pr_key(repo, pid_u)
            pre_u = pre.get(key_u) if key_u[0] == repo else None
        else:
            matches_u = [
                p for k, p in pre.items()
                if k[0] == repo and _matches_mainline_pr(p, baseline, target_u)
                and p.get("state") == "open" and not _pr_is_merged(p)
            ]
            pre_u = matches_u[0] if len(matches_u) == 1 else None
        if (not isinstance(pre_u, dict) or not _matches_mainline_pr(pre_u, baseline, target_u)
                or pre_u.get("state") != "open" or _pr_is_merged(pre_u)):
            _fail("I2", step, "merge --mainline --update-branch 未同步待重试缺少匹配授权快照的开放主干 PR")
        if release and pre_u.get("base_branch") != release:
            _fail("I2", step, "merge --mainline --update-branch 目标分支与发布分支不符")
        if _classify_mainline_pr_state(pre_u)[0] in {"conflict", "clean"}:
            _fail("I2", step, "merge --mainline --update-branch 在写前 conflict/clean 态不得返回 rc=3 待重试")
        return
    pid = _arg_value(rest, "--pr") or payload.get("pr")
    if pid is None and len(head_changed) == 1:
        pid = next(iter(head_changed))[1]
    key = _canonical_pr_key(repo, pid) if pid is not None else None
    if key is None or key[0] != repo or (head_changed - {key}) or (non_head_mutated - {key}):
        _fail("I2", step, "merge --mainline --update-branch 目标 PR 无效或改动了其他 PR")
    pre_pr, post_pr = pre.get(key), post.get(key)
    accepted = _latest_valid_mainline_confirm(state, None)
    if not accepted:
        _fail("I2", step, "merge --mainline --update-branch 缺少最新有效用户主干确认")
    ask, confirm = accepted
    targets = ask.get("targets")
    if (confirm.get("delegate_merge") is not True or not _valid_mainline_targets(targets)
            or confirm.get("targets") != targets or repo not in targets):
        _fail("I2", step, "merge --mainline --update-branch 缺少与提问一致的用户授权快照")
    target = targets[repo]
    if (not isinstance(pre_pr, dict) or not _matches_mainline_pr(pre_pr, baseline, target)
            or pre_pr.get("state") != "open" or _pr_is_merged(pre_pr)):
        _fail("I2", step, "merge --mainline --update-branch 写前 PR 不匹配授权快照或非开放状态")
    if release and pre_pr.get("base_branch") != release:
        _fail("I2", step, "merge --mainline --update-branch 目标分支与发布分支不符")
    pre_state, _ = _classify_mainline_pr_state(pre_pr)
    if pre_state != "behind":
        _fail("I2", step, f"merge --mainline --update-branch 仅允许在 behind 态推进，实际为 {pre_state!r}")
    if (payload.get("merged") is not False or payload.get("retryable") is not True
            or not isinstance(payload.get("reask_cmd"), str) or not payload["reask_cmd"].strip()):
        _fail("I2", step, "merge --mainline --update-branch 缺少待重试或重确认契约字段")

    def _verify_synced_head(observed_head):
        if (not _is_sha(observed_head) or observed_head == target["head"]
                or not isinstance(post_pr, dict) or post_pr.get("state") != "open"
                or _pr_is_merged(post_pr)
                or _pr_identity(post_pr)[1] != observed_head
                or post_pr.get("base_branch") != target["base_branch"]
                or post_pr.get("head_branch") != baseline
                or post_pr.get("draft") != pre_pr.get("draft")):
            _fail("I2", step, "merge --mainline --update-branch 平台 PR 未推进到有效新 head 或状态异常")
        project = state.project(repo)
        heads = project.get("branch_heads")
        if isinstance(heads, dict) and heads.get(baseline) != observed_head:
            _fail("I2", step, "merge --mainline --update-branch 仓库基线分支未同步至新 head")
        graph = project.get("ancestry")
        if isinstance(graph, dict) and graph:
            if observed_head not in graph:
                _fail("I2", step, "merge --mainline --update-branch 新 head 缺少可验证的双亲祖先链")
            parents = graph.get(observed_head)
            upstream = _upstream_history(project, target["base_branch"], None, observed_head)
            if (not isinstance(parents, list) or len(parents) != 2 or parents[0] != target["head"]
                    or not _is_sha(parents[1]) or parents[1] == parents[0]
                    or (upstream is not None and parents[1] not in upstream)):
                _fail("I2", step, "merge --mainline --update-branch 新 head 必须是以原 head 为首亲、目标发布主干为次亲的双亲同步提交")

    if claimed_updated:
        new_head = payload.get("new_head")
        if (payload.get("accepted") is not True or payload.get("ci_pending") is not True
                or not _is_sha(new_head) or new_head == target["head"]
                or payload.get("previous_head", target["head"]) != target["head"]):
            _fail("I2", step, "merge --mainline --update-branch 声称已同步但缺少有效新 head 或待 CI 契约")
        _verify_synced_head(new_head)
    elif head_changed:
        if not claimed_accepted:
            _fail("I2", step, "merge --mainline --update-branch 声称未受理但平台 PR head 已变更")
        _verify_synced_head(_pr_identity(post_pr)[1] if isinstance(post_pr, dict) else None)
    elif not isinstance(post_pr, dict) or _pr_snapshot_changed(pre_pr, post_pr):
        _fail("I2", step, "merge --mainline --update-branch 受理后 PR 状态异常")


def _check_mainline_merge(scope, rest, result, context, config, step, entries):
    """Audit platform PR snapshots and local pending/witness snapshots outside command stdout."""
    if not context or context.get("role") not in {"搭档", "调度"} or "unit" in context or _arg_value(rest, "--action"):
        _fail("I5", step, "主干合并只允许由搭档或调度执行")
    if not isinstance(result, dict):
        _fail("I2", step, "主干合并缺少独立审计快照")
    rc = result.get("rc", result.get("returncode"))
    parsed_stdout = _parse_stdout_json(result)
    raw_result = result.get("result")
    has_business_payload = (
        parsed_stdout is not None
        or isinstance(raw_result, dict)
        or any(k in result for k in _UPDATE_BRANCH_BUSINESS_KEYS)
    )
    payload = parsed_stdout or (raw_result if isinstance(raw_result, dict) else result)
    if not isinstance(payload, dict):
        _fail("I2", step, "主干合并结果必须为对象")
    _, flags = _cli_action_and_flags(rest)
    update_branch = "--update-branch" in flags
    ref = _arg_value(rest, "--issue")
    repo = _arg_value(rest, "--repo") or (ref or "").rsplit("#", 1)[0]
    before, after = result.get("pre_prs"), result.get("post_prs")
    if after is None:
        after = _aligned_post_prs_from_store(scope.store, before, ref)
    pre, post = _mainline_pr_snapshots(before, ref), _mainline_pr_snapshots(after, ref)
    created = post.keys() - pre.keys() if isinstance(before, dict) else set()
    merged = {key for key, pr in post.items() if isinstance(before, dict) and _pr_is_merged(pr) and
              (not _pr_is_merged(pre.get(key)) or _pr_identity(pr)[1] != _pr_identity(pre[key])[1])}
    pending = result.get("mainline_pending_before")
    previous = result.get("mainline_witness_before")
    witness = result.get("mainline_witness_after", previous)
    if update_branch:
        issues = scope.select(ref) if ref else []
        if not issues or not isinstance(before, dict) or not isinstance(after, dict):
            _fail("I2", step, "主干分支同步缺少对应需求或平台前后快照")
        state = _Issue(*issues[0], write_log_entries=entries, config=scope.config)
        _check_history(state, step)
        baseline = _expected_baseline_branch(state)
        evidence = state.issue.get("mainline_evidence")
        raw = evidence.get(repo, {}) if isinstance(evidence, dict) and isinstance(evidence.get(repo), dict) else {}
        release = _expected_release_branch(state, repo, raw)
        _check_mainline_update_branch(
            state, repo, baseline, release, result, rc, payload, has_business_payload, pre, post,
            created, merged, previous, witness, rest, step,
        )
        return
    recovered = payload.get("recovered") is True
    already_landed = payload.get("already_landed") is True
    claimed_merge = payload.get("merged") is True
    created_step = "create_mainline_pr" in (payload.get("completed_steps") or ())
    if not (created or merged or witness != previous or recovered or already_landed or claimed_merge or created_step):
        if rc == 0:
            _fail("I2", step, "主干合并成功却没有可审计的结果")
        return
    issues = scope.select(ref) if ref else []
    if not issues or not isinstance(before, dict) or not isinstance(after, dict):
        _fail("I2", step, "主干合并缺少对应需求或平台前后快照")
    state = _Issue(*issues[0], write_log_entries=entries, config=scope.config)
    _check_history(state, step)
    baseline = _expected_baseline_branch(state)
    evidence = state.issue.get("mainline_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    pid = _arg_value(rest, "--pr") or payload.get("pr")
    if pid is None and isinstance(pending, dict):
        pid = pending.get("pr_id")
    if pid is None and len(created | merged) == 1:
        pid = next(iter(created | merged))[1]
    key = _canonical_pr_key(repo, pid) if pid is not None else None
    pr = post.get(key)
    if (created | merged) - {key} or key and key[0] != repo:
        _fail("I2", step, "主干合并命令改动了其他 PR")
    if payload.get("pr") is not None and _canonical_pr_key(repo, payload["pr"]) != key:
        _fail("I2", step, "主干合并返回了错误的 PR")
    raw = evidence.get(repo, {})
    if not isinstance(raw, dict):
        _fail("I2", step, "主干落盘证据格式错误")
    release = _expected_release_branch(state, repo, raw)
    if (release and (raw.get("default_branch", release) != release or raw.get("target_branch", release) != release
                    or isinstance(pr, dict) and pr.get("base_branch") != release)):
        _fail("I2", step, "主干 PR 或落盘证据与发布分支不符")
    if already_landed or recovered:
        if created or merged:
            _fail("I2", step, "恢复或已落盘重试不得再次建 PR 或合并")
        if already_landed:
            raw = evidence.get(repo)
            if pid is not None and isinstance(raw, dict) and isinstance(raw.get("prs"), list):
                raw = {**raw, "direct_ancestry": None, "prs": [
                    item for item in raw["prs"] if _pr_identity(item) == _pr_identity(pr)
                ]}
            repo_merges = [info for name, info in _stage_merges(state) if name == repo]
            expected_attribution = "unknown" if isinstance(pending, dict) and pending.get("phase") == "prepared" else "platform_only"
            if (recovered or claimed_merge or not _mainline_repo_landed(state, raw, repo_merges, repo) or witness != previous or
                    previous is not None or payload.get("witness_path") or payload.get("delegated") is not None or
                    payload.get("attribution") != expected_attribution or
                    (pid is not None and not _pr_is_merged(pr))):
                _fail("I2", step, "平台落盘不能冒充机器人执行见证")
            return
        if (not _pr_is_merged(pr) or not isinstance(pending, dict) or pending.get("phase") != "executed_verified" or
                not _matches_mainline_pr(pr, baseline, {"base_branch": pending.get("expected_base_branch"),
                                                       "head": pending.get("expected_head")}) or
                not _execution_matches(pending, pr, repo) or payload.get("delegated") is not True):
            _fail("I2", step, "恢复机器人合并见证缺少匹配的执行凭据")
        if rc == 0 or witness != previous:
            if not _execution_matches(witness, pr, repo) or any(
                    witness.get(field) != pending.get(field) for field in ("confirm_key", "confirm_cid", "merge_method")):
                _fail("I2", step, "恢复的见证与原始执行凭据不符")
        return

    accepted = _latest_valid_mainline_confirm(state, None)
    if not accepted:
        _fail("I2", step, "主干代合缺少最新有效用户确认")
    ask, confirm = accepted
    targets = ask.get("targets")
    raw = evidence.get(repo)
    if (confirm.get("delegate_merge") is not True or not _valid_mainline_targets(targets) or
            confirm.get("targets") != targets or repo not in targets or not isinstance(raw, dict)):
        _fail("I2", step, "主干代合缺少与提问一致的用户授权快照")
    target = targets[repo]
    repo_config = (config.get("repos_config") or {}).get(repo.strip().casefold()) or {}
    locked, requested = repo_config.get("merge_method"), _arg_value(rest, "--merge-method")
    if locked and requested and locked != requested:
        _fail("I2", step, "命令指定的主干合并方式与仓库策略冲突")
    execution_targets = result.get("mainline_targets_before")
    if execution_targets is None:
        execution_targets = {name: {"base_branch": evidence[name].get("default_branch"),
                                    "head": evidence[name].get("baseline_tip")}
                             for name in targets if isinstance(evidence.get(name), dict)}
    elif isinstance(execution_targets, dict):
        bindings = _bindings(state.effective_plan())
        execution_targets = {
            name: {**item, "base_branch": bindings[name.casefold()]["release_branch"]}
            if isinstance(item, dict) and name.casefold() in bindings else item
            for name, item in execution_targets.items()
        }
    if (execution_targets != targets or not _matches_mainline_pr(pr, baseline, target) or
            raw.get("default_branch") != target["base_branch"]):
        _fail("I2", step, "主干代合 PR 与授权目标或实际基线快照不一致")
    if created_step and key not in created:
        _fail("I2", step, "主干合并声称创建 PR，但缺少平台建 PR 证据")
    if key not in merged:
        if (rc not in {3, 4} or claimed_merge or witness != previous or
                not (key in created and pr.get("state") == "open" and pr.get("merged") is False)):
            _fail("I2", step, "主干合并仅创建了 PR，不能声称已合并或写执行见证")
        return

    pre_pr = pre.get(key)
    if isinstance(pre_pr, dict):
        pre_state, _ = _classify_mainline_pr_state(pre_pr)
        if pre_state in {"conflict", "behind", "unknown"}:
            _fail("I2", step, f"主干 PR 写前状态为 {pre_state!r}，禁止直接合入主干")
    ci_snapshots = []
    for observed in (pre_pr, pr):
        if observed is None:
            continue
        if "ci_head" in observed and observed["ci_head"] != target["head"]:
            _fail("I2", step, "主干合并 CI 所属提交与授权 head 不一致")
        if "required_ci" in observed:
            ci_snapshots.append(observed["required_ci"])
    if not ci_snapshots or any(
            not isinstance(ci, dict) or not ci or any(value != "pass" for value in ci.values())
            for ci in ci_snapshots):
        _fail("I2", step, "主干合并缺少绑定授权 head 的必需 CI")
    if (pr.get("state") != "merged" or pr.get("merged") is not True or not _is_sha(pr.get("landed_sha")) or
            pre_pr is not None and (not _matches_mainline_pr(pre_pr, baseline, target) or pre_pr.get("state") != "open") or
            payload.get("head", target["head"]) != target["head"] or
            payload.get("landed_sha", pr["landed_sha"]) != pr["landed_sha"]):
        _fail("I2", step, "主干合并平台落点或返回的精确 head 与授权目标不符")
    execution = witness if witness != previous else result.get("mainline_pending_after")
    if claimed_merge or witness != previous or payload.get("delegated") is True:
        if (not _execution_matches(execution, pr, repo) or execution.get("confirm_key") != confirm["key"] or
                execution.get("confirm_cid") != confirm["_id"] or
                (witness == previous and execution.get("phase") != "executed_verified") or
                execution.get("merge_method") not in {"squash", "merge", "rebase"} or
                (locked or requested) and (locked or requested) != execution["merge_method"] or
                payload.get("merge_method", execution["merge_method"]) != execution["merge_method"]):
            _fail("I2", step, "主干合并见证与执行凭据、授权或合并方式不符")


def _ci_allows_single_hop(pr):
    required = pr.get("required_ci")
    if required is not None and not isinstance(required, dict):
        return False
    allowed = ("pass", "pending", "running", "in_progress", "queued", "missing", "")
    ci = pr.get("ci")
    if ci is not None and (not isinstance(ci, str) or ci.strip().lower() not in allowed):
        return False
    return all(s is None or isinstance(s, str) and s.strip().lower() in (*allowed, "skipped")
               for s in (required or {}).values())


def _single_hop_allowed(state, session, evidence, config, observed_prs):
    if state.corrupt or session.unit != "3.1" or not evidence or _ruling_waive_evidence(state, session):
        return False
    ua = f"3.1#{session.attempt}"
    merged = state.issue.get("merged_prs", {})
    if (set(merged) - {ua} or any(s.unit.startswith("3.修-") for s in state.sessions)
            or _pending(_problem_snapshot(state)[0])):
        return False
    baseline = _expected_baseline_branch(state)
    info = merged.get(ua, {})
    if (not isinstance(info, dict) or not baseline or not baseline.startswith("loop/")
            or info.get("base_branch", baseline) != baseline):
        return False
    repos = list(_claim_participating_repos(state, session.brief))
    if info.get("repo"):
        repos.append(info["repo"])
    for intake in state.records_of("intake"):
        repos.extend(intake.get("repos") or [])
    for until in (evidence["_id"], None):
        plan, tier = state.effective_plan_tier(until)
        if not plan or tier != "直行" or plan.get("mainline_merge") is not True:
            return False
        stages = plan.get("stages", [])
        ids = [str(s.get("id")) for s in stages if isinstance(s, dict)]
        if (len(ids) != len(stages) or "4" in ids or "5" in ids
                or [u for u in ids if u == "3" or u.startswith("3.")] != ["3.1"]):
            return False
        repos.extend(plan.get("repos") or [])
        repos.extend(s["repo"] for s in stages if s.get("repo"))
    for pr in observed_prs:
        if pr.get("base_branch", baseline) != baseline or not _ci_allows_single_hop(pr):
            return False
        if pr.get("repo"):
            repos.append(pr["repo"])
    target = _claim_target_repo(state, session.brief, session.unit).casefold()
    if any(not isinstance(repo, str) or repo.casefold() != target for repo in repos):
        return False
    configs = config.get("repos_config", {})
    return isinstance(configs, dict) and all(
        isinstance(entry, dict) and entry.get("allow_no_ci", False) is False
        for name, entry in configs.items() if name.casefold() == target
    )


def _forward_sync_depth(graph, base_anchor, candidate, upstream_ancestors):
    if not _is_sha(candidate) or not _is_sha(base_anchor) or candidate == base_anchor:
        return None
    cur = candidate
    seen = set()
    depth = 0
    while cur != base_anchor:
        if cur in seen or not _is_sha(cur) or cur in upstream_ancestors:
            return None
        seen.add(cur)
        ps = graph.get(cur)
        if (not isinstance(ps, list) or len(ps) != 2
                or not _is_sha(ps[0]) or not _is_sha(ps[1])
                or ps[0] == ps[1] or ps[1] not in upstream_ancestors):
            return None
        depth += 1
        cur = ps[0]
    return depth


def _is_valid_baseline_forward_sync(graph, base_anchor, candidate, upstream_ancestors):
    if candidate == base_anchor:
        return _is_sha(base_anchor)
    return _forward_sync_depth(graph, base_anchor, candidate, upstream_ancestors) is not None


def _evidenced_baseline_sync_tips(
    state, target_repo, baseline, upstream_branches, graph, result, *,
    landed_sha=None, pinned_head=None, until=None,
):
    tips = set()
    prefixes = set()
    repo_cf = target_repo.casefold()
    encoded_cf = target_repo.replace("/", "+").casefold()
    upstream_set = set(upstream_branches or ())

    def _collect_mainline_pr_heads(pairs):
        found = set()
        for snap_repo, pr_obj in pairs:
            pr_id = pr_obj.get("pr") or pr_obj.get("id") or ""
            pr_repo = pr_obj.get("repo") or _extract_pr_repo(str(pr_id)) or snap_repo
            if (isinstance(pr_repo, str) and pr_repo.casefold() == repo_cf
                    and pr_obj.get("same_repo", True) is True
                    and not _is_fork_pr(pr_obj, target_repo)
                    and pr_obj.get("state") == "open"
                    and not _pr_is_merged(pr_obj)
                    and pr_obj.get("head_branch") == baseline
                    and (not upstream_set or pr_obj.get("base_branch") in upstream_set)
                    and not str(pr_obj.get("base_branch") or "").startswith("loop/")):
                _, pr_head = _pr_identity(pr_obj)
                if _is_sha(pr_head):
                    found.add(pr_head)
        return found

    pre_prs = result.get("pre_prs") if isinstance(result, dict) else None
    pre_mainline_heads = set()
    if isinstance(pre_prs, dict):
        pre_pairs = [
            (snap_repo, pr_obj)
            for (snap_repo, _), pr_obj in _mainline_pr_snapshots(pre_prs, state.ref).items()
            if isinstance(pr_obj, dict)
        ]
        pre_mainline_heads = _collect_mainline_pr_heads(pre_pairs)
        tips.update(pre_mainline_heads)

    project = state.project(target_repo)
    baselines = project.get("baselines") if isinstance(project.get("baselines"), dict) else {}
    b_info = baselines.get(baseline) if isinstance(baselines.get(baseline), dict) else {}
    baseline_commit_shas = set()
    commits = b_info.get("commits")
    if isinstance(commits, list):
        for item in commits:
            sha = item.get("sha") if isinstance(item, dict) else item
            if _is_sha(sha):
                baseline_commit_shas.add(sha)

    if pre_mainline_heads:
        pre_anc = set()
        for h in pre_mainline_heads:
            pre_anc.update(_ancestors(graph, h))
        tips.update(baseline_commit_shas & pre_anc)
    else:
        post_markers = {s for s in (landed_sha, pinned_head) if _is_sha(s)}
        is_post_write_baselines = bool(
            (baseline_commit_shas & post_markers)
            or b_info.get("tip") in post_markers
            or b_info.get("head") in post_markers
        )
        if not is_post_write_baselines:
            tips.update(baseline_commit_shas)
        if not isinstance(pre_prs, dict) and isinstance(project, dict):
            repo_pairs = []
            if isinstance(project.get("extra_prs"), list):
                repo_pairs.extend((target_repo, p) for p in project["extra_prs"] if isinstance(p, dict))
            raw_p = project.get("prs")
            if isinstance(raw_p, list):
                repo_pairs.extend((target_repo, p) for p in raw_p if isinstance(p, dict))
            elif isinstance(raw_p, dict):
                repo_pairs.extend((target_repo, p) for p in raw_p.values() if isinstance(p, dict))
            tips.update(_collect_mainline_pr_heads(repo_pairs))

    comment_until = until if type(until) is int else None
    for ask in state.records_of("ask", comment_until):
        tmap = ask.get("targets")
        if isinstance(tmap, dict):
            for r, spec in tmap.items():
                if isinstance(r, str) and r.casefold() == repo_cf and isinstance(spec, dict) and _is_sha(spec.get("head")):
                    tips.add(spec["head"])
        akey = str(ask.get("key") or "")
        if akey.startswith("ask:主干合并冲突:") and ":" in akey:
            parts = akey.rsplit(":", 2)
            if len(parts) == 3 and parts[1].casefold() == encoded_cf and len(parts[2]) >= 8:
                prefixes.add(parts[2].lower())
    return tips, prefixes


def _check_repair_dual_parent_merge(state, unit, attempt, target_repo, pinned_head, pr, info, payload, argv, result, step):
    project = state.project(target_repo)
    graph = project.get("ancestry")
    heads = project.get("branch_heads")
    if not isinstance(graph, dict) or not isinstance(heads, dict) or pinned_head not in graph:
        return
    baseline = _expected_baseline_branch(state)
    upstream_branches, upstream_ancestors = _repo_upstream_ancestors(state, target_repo)
    if not upstream_ancestors:
        return
    pre_heads = result.get("pre_branch_heads") if isinstance(result, dict) else None
    pre_repo_heads = None
    if isinstance(pre_heads, dict):
        pre_repo_heads = next((v for k, v in pre_heads.items() if isinstance(k, str) and k.casefold() == target_repo.casefold() and isinstance(v, dict)), None)
    landed_sha = (info.get("landed_sha") if isinstance(info, dict) else None) or pr.get("landed_sha")
    cur_ua = f"{unit}#{attempt}"
    cur_after = info.get("after_comment_id") if isinstance(info, dict) and type(info.get("after_comment_id")) is int else float("inf")
    prior_tips = []
    default_repo = _issue_default_repo(state)
    for m_ua, m_info in (state.issue.get("merged_prs") or {}).items():
        if m_ua == cur_ua or not isinstance(m_info, dict):
            continue
        m_pr = (state.issue.get("prs") or {}).get(m_ua)
        m_repo = m_info.get("repo") or (m_pr.get("repo") if isinstance(m_pr, dict) else None) or default_repo
        if not isinstance(m_repo, str) or m_repo.casefold() != target_repo.casefold():
            continue
        m_cid = m_info.get("after_comment_id")
        if type(m_cid) is int and m_cid <= cur_after:
            tip_sha = next((c for c in (m_info.get("baseline_tip_sha"), m_info.get("landed_sha"), m_info.get("head")) if _is_sha(c)), None)
            if tip_sha:
                prior_tips.append((m_cid, tip_sha))
    prior_tip = max(prior_tips, key=lambda item: item[0])[1] if prior_tips else None
    anchors_issue = state.issue.get("baseline_anchors") if isinstance(state.issue.get("baseline_anchors"), dict) else {}
    anchor_sha = next((v for k, v in anchors_issue.items() if isinstance(k, str) and k.casefold() == target_repo.casefold() and _is_sha(v)), None)
    if not anchor_sha:
        saved_anchors = (state.config.get("_anchors") or {}).get(state.ref)
        if isinstance(saved_anchors, dict):
            entry = next((v for k, v in saved_anchors.items() if isinstance(k, str) and k.casefold() == target_repo.casefold() and isinstance(v, dict)), None)
            if entry and _is_sha(entry.get("anchor_sha")):
                anchor_sha = entry["anchor_sha"]
    if not anchor_sha:
        baselines_map = project.get("baselines") if isinstance(project.get("baselines"), dict) else {}
        bl_entry = baselines_map.get(baseline) if isinstance(baselines_map.get(baseline), dict) else {}
        if _is_sha(bl_entry.get("anchor_sha")):
            anchor_sha = bl_entry["anchor_sha"]
    explicit_pre_base = pre_repo_heads.get(baseline) if pre_repo_heads else None
    if not _is_sha(explicit_pre_base):
        explicit_pre_base = None
    pre_base = explicit_pre_base
    if not pre_base:
        for cand in (
            prior_tip,
            anchor_sha,
            pr.get("base_sha"),
            info.get("base_sha") if isinstance(info, dict) else None,
            heads.get(baseline) if heads.get(baseline) != landed_sha else None,
        ):
            if _is_sha(cand):
                pre_base = cand
                break
    if not pre_base:
        return
    methods = [
        m.strip().lower()
        for m in (pr.get("merge_method"), info.get("merge_method") if isinstance(info, dict) else None,
                  payload.get("merge_method"), _arg_value(argv, "--merge-method"))
        if isinstance(m, str) and m.strip()
    ]
    head_anc = _ancestors(graph, pinned_head)
    if not explicit_pre_base:
        ev_tips, ev_prefixes = _evidenced_baseline_sync_tips(
            state, target_repo, baseline, upstream_branches, graph, result,
            landed_sha=landed_sha, pinned_head=pinned_head,
            until=cur_after if type(cur_after) is int else None,
        )
        excluded_sync = {s for s in (pre_base, landed_sha, pinned_head) if _is_sha(s)}

        def _is_evidenced(sha):
            return sha in ev_tips or any(sha.lower().startswith(pref) for pref in ev_prefixes)

        def _best_sync_in(candidates):
            best_sha, best_depth = None, 0
            for cand in candidates:
                if cand in excluded_sync or not _is_evidenced(cand):
                    continue
                depth = _forward_sync_depth(graph, pre_base, cand, upstream_ancestors)
                if depth is not None and depth > best_depth:
                    best_sha, best_depth = cand, depth
            return best_sha

        sync_anchor = None
        if _is_sha(landed_sha) and landed_sha in graph:
            fp_chain = []
            cur = graph[landed_sha][0] if isinstance(graph.get(landed_sha), list) and graph[landed_sha] else None
            seen_fp = {landed_sha}
            while _is_sha(cur) and cur not in seen_fp:
                seen_fp.add(cur)
                fp_chain.append(cur)
                if cur == pre_base:
                    break
                ps = graph.get(cur)
                cur = ps[0] if isinstance(ps, list) and ps else None
            sync_anchor = _best_sync_in(fp_chain)
            if sync_anchor is None:
                sync_anchor = _best_sync_in(_ancestors(graph, landed_sha) - {landed_sha})
        else:
            sync_anchor = _best_sync_in(head_anc)
        if sync_anchor is not None:
            pre_base = sync_anchor
    base_anc = _ancestors(graph, pre_base)
    unmerged_upstream = (head_anc & upstream_ancestors) - base_anc
    if not unmerged_upstream:
        return
    if any(m != "merge" for m in methods):
        _fail("I2", step, f"{state.ref}:{unit} 携带未合入基线的主干祖先，必须使用双亲 merge，禁止 {methods}")
    if not _is_sha(landed_sha) or landed_sha not in graph:
        _fail("I2", step, f"{state.ref}:{unit} 携带未合入基线的主干祖先合入基线缺少可验证的双亲落盘提交")
    parents = graph.get(landed_sha)
    if (not isinstance(parents, list) or len(parents) != 2 or parents[0] == parents[1]
            or parents != [pre_base, pinned_head]
            or not unmerged_upstream.issubset(_ancestors(graph, landed_sha))):
        _fail("I2", step, f"{state.ref}:{unit} 携带未合入基线的主干祖先合入基线必须保留以原基线为首亲、修复提交为次亲的双亲提交")


def _check_merge_result(scope,argv,result,step,*,config,write_log_entries=None,
                        require_claimed_merged=True,require_unit_done=True):
    command, _ = _extract_subcmd(argv)
    if command!="merge" or not isinstance(result,dict): return
    payload=result
    if isinstance(result.get("stdout"),str):
        try:
            parsed=json.loads(result["stdout"])
            if isinstance(parsed,dict): payload=parsed
        except ValueError:
            pass
    action=_arg_value(argv,"--action"); ref=_key_issue(action)
    match=re.match(r"^[^:]+:[^:#]+#\d+:(.*)#(\d+)$",str(action))
    issue_merged,repo_merged=_result_newly_merged_prs(scope.store,result,default_ref=ref)
    platform_merged=bool(issue_merged or repo_merged)
    claimed_merged=payload.get("merged") is True
    if not claimed_merged and not platform_merged:
        return
    if not ref or not match:
        if platform_merged:
            _fail("I2",step,"合并命令在平台上合并了 PR，但缺少合法 --action")
        return
    unit,attempt=match.group(1),int(match.group(2))
    ua=f"{unit}#{attempt}"
    issues=scope.select(ref)
    if not issues: _fail("I2",step,"合并成功的结果找不到所属需求")
    state=_Issue(*issues[0],write_log_entries=write_log_entries,config=scope.config)
    session=state.session_for(unit,attempt)
    if not session:
        _fail("I2",step,f"{ref}:{ua} 合并成功的结果找不到对应会话简报")
    target_post_pr=next((p for m_ref,m_ua,p in issue_merged if (not m_ref or m_ref==ref) and m_ua==ua),None)
    pr=state.issue.get("prs",{}).get(ua)
    if not isinstance(pr,dict) or pr.get("state")!="merged" or pr.get("merged") is not True:
        _fail("I2",step,f"{ref}:{ua} 声称合并成功或触发平台合并，但平台没有已合 PR")
    observed_prs=[p for p in (pr,target_post_pr) if isinstance(p,dict)]
    delivery_receipt=_session_delivery_receipt(session)
    if delivery_receipt is None:
        _fail("I2",step,f"{ref}:{ua} 缺少正式交回回执，不能合并")
    pinned=_receipt_delivery_pr(delivery_receipt)
    if not pinned:
        _fail("I2",step,f"{ref}:{ua} 回执缺少交回 PR/head 锁定信息，不能合并")
    pinned_pr,pinned_head=pinned
    for obs in observed_prs:
        obs_pr,obs_head=_pr_identity(obs)
        if obs_pr!=pinned_pr or obs_head!=pinned_head:
            _fail("I2",step,f"{ref}:{ua} 平台实际合并的 PR 或完整 head 与交回回执不一致")
    if claimed_merged:
        if payload.get("pr") is not None and str(payload.get("pr"))!=pinned_pr:
            _fail("I2",step,f"{ref}:{ua} 合并返回的 PR 与交回回执不一致")
        if payload.get("head") is not None and str(payload.get("head"))!=pinned_head:
            _fail("I2",step,f"{ref}:{ua} 合并返回的完整 head 与交回回执不一致")
    ci=pr.get("required_ci")
    if isinstance(ci,dict):
        ok=bool(ci) and all(value=="pass" for value in ci.values())
    else:
        ok=pr.get("ci")=="pass"
    evidence=_completion_evidence(state,session)
    if not ok and not _single_hop_allowed(state, session, evidence, config, observed_prs):
        _fail("B10",step,f"{ref}:{ua} 缺少通过的必需 CI，却发生合并")
    confirm=_confirm_node(state,"合并进基线",unit,attempt,evidence) if evidence else None
    if not confirm or not _platform_merge(state,session,confirm):
        _fail("I2",step,f"{ref}:{ua} 合并结果与交回回执或确认记录不一致")
    for obs in observed_prs:
        obs_pr,obs_head=_pr_identity(obs)
        if obs_pr!=str(confirm.get("pr")) or obs_head!=str(confirm.get("head")):
            _fail("I2",step,f"{ref}:{ua} 平台实际合并的 PR 或完整 head 与确认记录不一致")
    if issue_merged or repo_merged:
        default_repo=state.issue.get("repo") or (state.ref.rsplit("#",1)[0] if "#" in state.ref else state.ref.rsplit("!",1)[0])
        plan_s=state.effective_plan(session.brief["_id"])
        stage_repo=next(
            (str(st.get("repo")) for st in (plan_s or {}).get("stages",[])
             if isinstance(st,dict) and str(st.get("id"))==session.unit and st.get("repo")),
            None,
        )
        target_repo=str(stage_repo or session.brief.get("repo") or pr.get("repo") or default_repo)
        pr_pid,pr_head=_pr_identity(pr)
        target_gkey=_canonical_pr_key(target_repo,pr_pid) if pr_pid is not None else None
        for m_ref,m_ua,m_pr in issue_merged:
            if (m_ref and m_ref!=ref):
                _fail("I2",step,f"{ref}:{ua} 合并命令意外合并了其他需求的 PR: {m_ref}:{m_ua}")
            if m_ua==ua:
                continue
            m_match=_UNIT_ATTEMPT.fullmatch(str(m_ua))
            m_pid,_=_pr_identity(m_pr)
            m_gkey=_canonical_pr_key(str(m_pr.get("repo") or target_repo),m_pid) if m_pid is not None else None
            if not m_match or m_match.group(1)!=unit or target_gkey is None or m_gkey!=target_gkey:
                _fail("I2",step,f"{ref}:{ua} 合并命令意外合并了其他单元的 PR: {m_ref}:{m_ua}")
        for _,gkey,rp in repo_merged:
            rp_pid,rp_head=_pr_identity(rp)
            if gkey is None or gkey!=target_gkey or (rp_head is not None and rp_head!=pr_head):
                _fail("I2",step,f"{ref}:{ua} 合并命令在平台合并了不匹配的 PR: {rp_pid}")
    if unit.startswith("3.修-"):
        default_repo=_issue_default_repo(state)
        plan_s=state.effective_plan(session.brief["_id"])
        stage_repo=next(
            (str(st.get("repo")) for st in (plan_s or {}).get("stages",[])
             if isinstance(st,dict) and str(st.get("id"))==session.unit and st.get("repo")),
            None,
        )
        repair_repo=str(stage_repo or session.brief.get("repo") or pr.get("repo") or default_repo)
        repair_info=state.issue.get("merged_prs",{}).get(ua)
        _check_repair_dual_parent_merge(state, unit, attempt, repair_repo, pinned_head, pr, repair_info, payload, argv, result, step)
    if claimed_merged:
        if payload.get("pr") is not None and str(payload.get("pr"))!=str(confirm.get("pr")):
            _fail("I2",step,f"{ref}:{ua} 合并返回的 PR 与确认记录不一致")
        if payload.get("head") is not None and str(payload.get("head"))!=str(confirm.get("head")):
            _fail("I2",step,f"{ref}:{ua} 合并返回的完整 head 与确认记录不一致")
    elif platform_merged and require_claimed_merged:
        _fail("I2",step,f"{ref}:{ua} 平台实际已合并 PR，但命令返回未合并")
    if require_unit_done:
        done,why=_unit_done(state,unit)
        if not done: _fail("I2",step,f"{ref}:{ua} 合并后未满足完成条件：{why}")


def _check_stopped_host(scope,argv,records,step,*,write_log_entries=None):
    command, _ = _extract_subcmd(argv)
    hosts=_host_sessions(scope.store)
    has_trusted_host=isinstance(hosts,dict)
    for item in records:
        if item.get("kind")!="stopped": continue
        state,rec=_record_state(scope,item,argv,write_log_entries=write_log_entries)
        brief=_local(rec.get("brief"),state.ref) if state else rec.get("brief")
        target=f"{state.ref}:{brief}" if state else str(brief or rec.get("key") or "")
        if not has_trusted_host:
            if rec.get("host_verified") is not False:
                _fail("I4",step,f"{target} 无可信宿主快照，stopped 必须标记 host_verified=false")
            continue
        if state:
            host=hosts.get(f"{state.ref}:{brief}")
            if isinstance(host,dict) and host.get("state")=="running":
                _fail("I4",step,f"{state.ref}:{brief} 在宿主仍运行，不能记 stopped")
        if "host_verified" in rec:
            _fail("I4",step,f"{target} 已有可信宿主快照，stopped 不应写 host_verified")
    if has_trusted_host and command in {"receipt","ruling"}:
        brief=_arg_value(argv,"--brief")
        host=hosts.get(brief)
        if isinstance(host,dict) and host.get("state")!="running" and host.get("exit_reason")=="delivered":
            _fail("I4",step,f"{brief} 不能因交回执自动退出宿主")


def _reported_mutations(result):
    if isinstance(result,str):
        try: return _reported_mutations(json.loads(result))
        except (ValueError,TypeError): return False
    if isinstance(result,list): return any(_reported_mutations(item) for item in result)
    if not isinstance(result,dict): return False
    if result.get("body_changed") or result.get("body_changed_issues"): return True
    for key in ("records","written_records","written"):
        if result.get(key): return True
    if _result_records(result): return True
    return any(_reported_mutations(result.get(k)) for k in ("result","stdout"))

def _read_write_log(home,step=""):
    try:
        normalized=_normalized_path(home)
        if not normalized or (normalized[0]=="windows")!=(os.name=="nt"): return None
        path=Path(normalized[1])/"write-log.jsonl"
        raw_bytes=path.read_bytes()
    except (TypeError,ValueError,RuntimeError):
        return None
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise CheckerViolation("I5",step,f"无法读取 {home!s} 下的 write-log.jsonl: {exc}") from exc
    entries=[]
    for raw_line in raw_bytes.splitlines(keepends=True):
        if not raw_line.endswith(b"\n"):
            continue
        if not raw_line.strip():
            continue
        try:
            line=raw_line.decode("utf-8")
            entry=json.loads(line)
        except (UnicodeDecodeError,ValueError,TypeError):
            continue
        if isinstance(entry,dict): entries.append(entry)
    return entries

def _write_log_entries(home,step=""):
    return _read_write_log(home,step) or []

def _log_issue(entry):
    ref=entry.get("issue") or entry.get("issue_ref") or entry.get("ref")
    if isinstance(ref,str): return ref
    repo,number=entry.get("repo"),entry.get("number") or entry.get("issue_number") or ref
    return f"{repo}#{number}" if repo and number else None

def _observed_writes(result):
    if isinstance(result,dict) and isinstance(result.get("written_records"),list):
        return [_unpack_observed_record(item) for item in result["written_records"]]
    return _result_records(result)

def _platform_changed(result):
    return _reported_mutations(result) or any(result.get(key) for key in (
        "written_records", "git_changed", "labels_changed", "labels_changed_issues", "prs_changed",
    )) or any(
        f"pre_{name}" in result and f"post_{name}" in result and result[f"pre_{name}"]!=result[f"post_{name}"]
        for name in ("comments","bodies","labels","prs")
    )

def _check_wakeup(argv, result, config, context, step):
    command, rest = _extract_subcmd(argv)
    _, flags = _cli_action_and_flags(rest)
    is_mainline_merge = command == "merge" and "--mainline" in flags
    handoff = command in {"receipt", "ruling"} and "--json" in flags
    if not handoff and (command not in {"new", "design", "reask", "ask-downgrade", "record", "void", "close", "sync", "help", "merge"} or
            (command == "merge" and (not is_mainline_merge or _arg_value(rest, "--action") is not None)) or
            (context or {}).get("role") in _UNIT_ROLES | {"调度", "巡检"} or
            (command in {"record", "close"} and _arg_value(rest, "--action") is not None) or
            (command == "sync" and "--adopt-log" not in flags) or
            (command == "help" and "--json" not in flags)):
        return
    payloads = [_parse_stdout_json(result)]
    payloads.extend(result.get(field) for field in ("stdout", "result", "payload", "json"))
    if "wakeup" in result or ("status" in result and not any(isinstance(p, dict) for p in payloads)):
        payloads.append(result)
    dict_payloads = [p for p in payloads if isinstance(p, dict)]
    if (is_mainline_merge or handoff) and not dict_payloads:
        dict_payloads = [result]
    models = config.get("models") if isinstance(config, dict) and isinstance(config.get("models"), dict) else {}
    roles = {"scheduler", "patrol"}
    base_fields = {"needed", "reason", "model", "title", "run_dir", "first_message"}
    pool_fields = base_fields | {"model_candidates"}
    for payload in dict_payloads:
        if command == "record" and "--json" not in flags and "wakeup" not in payload:
            continue
        wakeup = payload.get("wakeup")
        if not isinstance(wakeup, dict) or set(wakeup) != roles:
            _fail("I5", step, "wakeup 必须包含 scheduler 和 patrol")
        for role, signal in wakeup.items():
            if not isinstance(signal, dict):
                _fail("I5", step, f"wakeup.{role} 字段不符合契约")
            expected_model, expected_candidates = _resolve_model_slot_spec(models.get(role))
            wanted_fields = pool_fields if expected_candidates is not None else base_fields
            if set(signal) != wanted_fields:
                _fail("I5", step, f"wakeup.{role} 字段不符合契约")
            needed, reason, model = signal["needed"], signal["reason"], signal["model"]
            if not isinstance(needed, bool) or not isinstance(reason, str) or (needed and not reason.strip()):
                _fail("I5", step, f"wakeup.{role} 的 needed 或 reason 无效")
            if model is not None and (not isinstance(model, str) or not model.strip()):
                _fail("I5", step, f"wakeup.{role}.model 无效")
            if expected_model is None and isinstance(model, str) and model.strip() in _FAKE_WAKEUP_MODELS:
                _fail("I5", step, f"wakeup.{role}.model 无效")
            if model != expected_model:
                _fail("I5", step, f"wakeup.{role}.model 应为 {expected_model!r}，实际为 {model!r}")
            if expected_candidates is not None:
                _validate_model_candidates_payload(signal["model_candidates"], model, f"wakeup.{role}", step)
                if signal["model_candidates"] != expected_candidates:
                    _fail("I5", step, f"wakeup.{role}.model_candidates 与配置不符")
            for field in ("title", "run_dir", "first_message"):
                value = signal[field]
                if ((value is not None and not isinstance(value, str)) or
                        (needed and (value is None or not value.strip()))):
                    _fail("I5", step, f"wakeup.{role}.{field} 无效")
        if handoff:
            late = payload.get("late")
            if (type(late) is not bool or wakeup["scheduler"]["needed"] != (not late)
                    or wakeup["patrol"]["needed"]):
                _fail("I5", step, "交回 wakeup 必须仅在未迟到时唤醒调度，且不唤醒巡检")
            for record in _observed_writes(result):
                if record.get("kind") == command and record.get("late", False) is not late:
                    _fail("I5", step, "交回 wakeup 的 late 与落盘记录不一致")
        if is_mainline_merge and wakeup["scheduler"]["needed"] is not True:
            _fail("I5", step, "搭档主干合并成功后 wakeup.scheduler.needed 必须为 True")

def _worktree_context(cwd):
    normalized = _normalized_path(cwd)
    if not normalized or (normalized[0] == "windows") != (os.name == "nt"):
        return {}
    path = Path(normalized[1])
    unclaimed = {}
    for parent in (path, *path.parents):
        pointer = parent / ".git"
        if not pointer.is_file():
            continue
        try:
            line = pointer.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        if not line.startswith("gitdir:"):
            continue
        gitdir = parent / line[len("gitdir:"):].strip()
        if not (gitdir / "commondir").exists():
            continue
        marker = gitdir / "xxn-loop.json"
        if marker.exists() or marker.is_symlink():
            try:
                observed = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                observed = None
            return {**(observed if isinstance(observed, dict) else {}), "kind": "claimed_worktree"}
        unclaimed = {"kind": "unclaimed_linked_worktree"}
    return unclaimed

def _pre_claim_context(cwd, result, step):
    observed = result.get("pre_context") if isinstance(result, dict) else None
    if observed is not None and not isinstance(observed, dict):
        _fail("I5", step, "pre_context 必须为对象")
    from_path = _worktree_context(cwd)
    return {**from_path, **(observed or {}),
            "kind": from_path.get("kind") or (observed or {}).get("kind")}

def _claim_identity(argv, pre, context, step):
    explicit = _arg_value(argv, "--claim")
    marked = pre.get("claim_id")
    brief = _arg_value(argv, "--brief") or pre.get("brief") or pre.get("brief_key")
    ref = _write_target(argv, context) or pre.get("issue_ref") or pre.get("issue")
    for value in (explicit, marked, brief):
        if isinstance(value, str) and _FQ.fullmatch(value):
            scoped = value.split(":", 1)[0]
            if ref and scoped != ref:
                _fail("I5", step, "认领、简报和命令必须属于同一需求")
            ref = scoped
    if explicit is not None and marked is not None and _local(explicit, ref or "") != _local(marked, ref or ""):
        _fail("I5", step, "--claim 与当前工作目录的认领不符")
    return ref, brief, explicit if explicit is not None else marked

def _find_claim_issue(scope, ref, claim_id, entries, step):
    issues = scope.select(ref)
    if ref is None and isinstance(claim_id, str):
        issues = [(r, issue, login) for r, issue, login in issues if any(
            parsed.get("key") == _local(claim_id, r)
            for c in issue.get("comments", []) if c.get("author") == login
            if (parsed := _parse_comment_record_dict(c)))]
    if len(issues) != 1:
        _fail("I5", step, "认领必须唯一对应一个需求")
    return _Issue(*issues[0], write_log_entries=entries)

def _check_claim_context(scope, argv, context, pre, entries, step):
    command, rest = _extract_subcmd(argv)
    action, _ = _cli_action_and_flags(rest)
    unit_command = (command in {"receipt", "ruling"} or
                    (command, action) in {("pr", "create"), ("record", "follow"), ("follow", "send")})
    worktree = pre.get("kind") in {"claimed_worktree", "unclaimed_linked_worktree"}
    if worktree and not unit_command:
        _fail("I5", step, f"{pre['kind']} 不能执行管理命令 {command}")
    if not unit_command:
        return context
    ref, brief, claim_id = _claim_identity(argv, pre, context, step)
    if context and "unit" not in context:
        if claim_id is not None or worktree:
            _fail("I5", step, "角色目录不能借用单元认领")
        return context
    if not (claim_id is not None or context or worktree or brief):
        return context
    state = _find_claim_issue(scope, ref, claim_id, entries, step)
    claim_key = _claim_key(claim_id, state.ref)
    if brief is None:
        own_attempt = (context["unit"], context["attempt"]) if context else (claim_key or ())[:2]
        session = state.session_for(*own_attempt) if own_attempt else None
    else:
        session = next((s for s in state.sessions if _same_ref(brief, s.key, state.ref)), None)
    if not session:
        _fail("I5", step, "单元命令未找到认领对应的简报")
    if session.stop:
        _fail("I4", step, f"{state.ref}:{session.key} 已 stopped，不能再写入")
    if context and (not _same_path_value(session.unit, context["unit"], context["windows"]) or
                    session.attempt != context["attempt"]):
        _fail("I5", step, "认领与传统单元目录的简报不符")
    if any(pre.get(field) is not None and not _same_ref(pre[field], session.key, state.ref)
           for field in ("brief", "brief_key")):
        _fail("I5", step, "认领与 pre_context 简报不符")
    had_claim = any(
        rec.get("kind") == "claim" and (key := _claim_key(rec.get("key"), state.ref)) and
        key[:2] == (session.unit, session.attempt) for rec in state.raw_records
    )
    if claim_id is None and not (had_claim or worktree):
        return context
    if pre.get("kind") == "claimed_worktree" and not pre.get("claim_id"):
        _fail("I5", step, "当前 worktree 认领标记无效")
    claim = _active_claim(state, claim_id, session, step)
    if command == "pr" and claim.get("parent_claim") is not None:
        _fail("I5", step, "只有根认领可以创建 PR")
    if (pre.get("role") not in (None, session.role) or
            any(repo is not None and not _same_path_value(repo, claim["repo"], (context or {}).get("windows"))
                for repo in (_arg_value(rest, "--repo"), pre.get("repo"), (context or {}).get("repo")))):
        _fail("I5", step, "认领角色或仓库与当前命令不符")
    return {"issue_ref": state.ref, "unit": session.unit, "attempt": session.attempt, "role": session.role,
            "repo": claim["repo"], "windows": (context or {}).get("windows", False),
            "claim_id": claim["key"], "legacy": context is not None}

def _active_claim(state, claim_id, session, step):
    own = state.record(claim_id)
    root = _latest_claim_root(state.raw_records, state.ref, session.unit, session.attempt)
    if (not own or own.get("kind") != "claim" or
            not _same_ref(own["brief"], session.key, state.ref) or
            not root or state.record(root["key"]) is not root or
            (own is not root and not _same_ref(own.get("parent_claim"), root["key"], state.ref))):
        _fail("I5", step, f"{state.ref}:{session.key} 没有对应的当前有效认领")
    return own

def _claim_snapshot(result, field, step):
    # A snapshot describes one claim ID and the presence of its local index and marker.
    if field not in result:
        return None
    snapshot = result[field]
    if not isinstance(snapshot, dict) or any(
            name in snapshot and not isinstance(snapshot[name], bool) for name in ("indexed", "marked")):
        _fail("I5", step, f"{field} 必须描述认领索引和标记")
    return snapshot

def _check_claim_snapshot(snapshot, claim, ref, step, *, complete):
    if snapshot is None:
        return
    indexed, marked = snapshot.get("indexed", False), snapshot.get("marked", False)
    if (((indexed or marked or complete) and not _same_ref(snapshot.get("claim_id"), claim["key"], ref)) or
            (marked and (not indexed or claim["mode"] != "worktree")) or
            (complete and (not indexed or (claim["mode"] == "worktree" and not marked)))):
        _fail("I5", step, f"{ref}:{claim['key']} 的认领索引或标记无效")

def _claim_logged(state, claim, entries):
    cid = claim["_id"]
    comment = next(c for c in state.issue["comments"] if int(c["id"]) == cid)
    digest = hashlib.sha256(comment["body"].encode("utf-8")).hexdigest()
    brief = _local(claim["brief"], state.ref)
    return any(_log_issue(e) == state.ref and str(e.get("comment_id")) == str(cid) and
               e.get("key") == claim["key"] and e.get("kind") == "claim" and
               e.get("duplicate_delivery") is not True and e.get("takeover_void") is not True and
               _entry_digest(e) == digest and
               _log_metadata_matches_comment(e, comment, claim, brief, state.ref) for e in entries)

def _check_claim_write(scope, argv, result, rc, context, pre, entries, step):
    _, rest = _extract_subcmd(argv)
    _, flags = _cli_action_and_flags(rest)
    resume = _arg_value(rest, "--resume-claim")
    release = "--release" in flags
    changed, delta = _platform_changed(result), result.get("log_delta", [])
    if rc not in {0, 3, 4}:
        if changed or delta or result.get("claim_before") != result.get("claim_after"):
            _fail("I5", step, "失败的认领命令产生了写入")
        return
    if not isinstance(delta, list):
        _fail("I5", step, "认领命令的日志增量无效")
    ref, brief, marked_id = _claim_identity(argv, pre, context, step)
    before = _claim_snapshot(result, "claim_before", step)
    after = _claim_snapshot(result, "claim_after", step)
    if (resume is not None or release) and (changed or delta):
        _fail("I5", step, "恢复或释放认领不能写入平台或 write-log")
    if rc != 0 and not (changed or delta or (after is not None and after != before)):
        return
    role = (context or {}).get("role") or pre.get("role")
    if release and (resume is not None or _arg_value(rest, "--join") is not None):
        _fail("I5", step, "释放不能与恢复或加入认领同时执行")
    if not release and role in {"搭档", "调度", "巡检"}:
        _fail("I5", step, "不能从角色目录认领简报")

    target_id = resume if resume is not None else marked_id
    if release and target_id is None and before:
        target_id = before.get("claim_id")
    if isinstance(target_id, str) and _FQ.fullmatch(target_id):
        target_ref = target_id.split(":", 1)[0]
        if ref and ref != target_ref:
            _fail("I5", step, "认领命令引用不同需求")
        ref = target_ref
    state = _find_claim_issue(scope, ref, target_id, entries, step)
    target_key = _claim_key(target_id, state.ref)
    local_brief = _local(brief, state.ref)
    if local_brief is None and target_key:
        local_brief = f"brief:{target_key[0]}#{target_key[1]}"
    session = next((s for s in state.sessions if s.key == local_brief), None)
    if not session or (target_key is not None and target_key[:2] != (session.unit, session.attempt)):
        _fail("I5", step, "认领命令缺少对应的简报，或当前 worktree 已认领其他简报")
    if release:
        own_worktree = (pre.get("kind") == "claimed_worktree" and
                        _claim_key(pre.get("claim_id"), state.ref) == target_key and target_key is not None)
        management_release = (context or {}).get("role") in {"搭档", "调度"}
        if not session.stop or not (management_release or own_worktree):
            _fail("I5", step, "只有已 stopped 简报可以释放认领")
        if after is not None and (after.get("marked") or not after.get("indexed") or
                (target_key and not _same_ref(after.get("claim_id"), _local(target_id,state.ref), state.ref))):
            _fail("I5", step, "释放后须移除标记并保留认领索引")
        return
    if session.stop:
        _fail("I4", step, f"{state.ref}:{session.key} 已 stopped，不能再认领")
    if session.delivery:
        _fail("I5", step, f"{state.ref}:{session.key} 已交回，不能再认领")
    if not state.has_intake or state.takeover_pending:
        _fail("I5", step, "只有已有有效 intake 且完成接管的需求可以认领")
    if pre.get("kind") == "claimed_worktree" and _claim_key(marked_id, state.ref) is None:
        _fail("I5", step, "当前 worktree 认领标记无效")
    if any(pre.get(field) is not None and not _same_ref(pre[field], session.key, state.ref)
           for field in ("brief", "brief_key")):
        _fail("I5", step, "当前 worktree 已认领其他简报")
    if resume is not None:
        claim = _active_claim(state, resume, session, step)
        if ((marked_id and not _same_ref(marked_id, claim["key"], state.ref)) or
                (pre.get("repo") is not None and pre["repo"] != claim["repo"]) or
                not _claim_logged(state, claim, entries)):
            _fail("I5", step, "恢复只允许使用当前有效且 write-log 摘要匹配的认领")
        _check_claim_snapshot(after, claim, state.ref, step, complete=rc == 0)
        return

    _check_new_claim(state, session, rest, result, rc, pre, before, after, entries, step)

def _check_new_claim(state, session, rest, result, rc, pre, before, after, entries, step):
    writes, delta = _observed_writes(result), result.get("log_delta", [])
    if not isinstance(_arg_value(rest, "--brief"), str):
        _fail("I5", step, "新认领必须通过 --brief 指定简报")
    added, removed = _log_delta_parts(delta)
    if removed or len(added) != len(delta) or len(writes) > 1:
        _fail("I5", step, "新认领只能追加一条认领记录及其日志")
    changes = {**result, "written_records": [], "record": None, "records": [],
               "written": [], "result": None, "stdout": None}
    if "pre_comments" in changes and "post_comments" in changes:
        _check_claim_comment_delta(changes, state.ref, writes, step)
        changes.pop("pre_comments")
    if _platform_changed(changes):
        _fail("I5", step, "新认领不得修改需求正文、标签或 PR")
    if not writes:
        if rc == 0 or delta or (after is not None and after != before):
            _fail("I5", step, "新认领缺少平台认领记录")
        return
    write = writes[0]
    key = write.get("key")
    claim = state.record(key)
    if (write.get("kind") != "claim" or not claim or type(write.get("v")) is not int or
            type(write.get("attempt")) is not int or type(write.get("seq")) is not int or
            (write.get("issue") or write.get("issue_ref") or state.ref) != state.ref or
            str(write.get("comment_id", claim["_id"])) != str(claim["_id"]) or
            any(write.get(field) != claim.get(field) for field in (
                "kind", "key", "v", "by", "stage", "attempt", "brief", "refs", "mode", "repo", "seq", "parent_claim")) or
            "gen" in write or not _same_ref(claim["brief"], session.key, state.ref)):
        _fail("I5", step, "新认领写入了无效或越权记录")
    join = _arg_value(rest, "--join")
    parent = claim.get("parent_claim")
    if (join is None) != (parent is None) or (join is not None and not _same_ref(join, _local(parent, state.ref), state.ref)):
        _fail("I5", step, "--join 与认领记录的根认领不符")
    if any(arg.split("=", 1)[0] == "--allow-main-checkout" for arg in rest):
        _fail("I5", step, "认领已移除 --allow-main-checkout")
    if pre.get("kind") == "registered_main_checkout" and claim["mode"] == "worktree":
        _fail("I5", step, "worktree 模式不能在主检出认领")
    for repo in (_arg_value(rest, "--repo"), pre.get("repo")):
        if repo is not None and repo != claim["repo"]:
            _fail("I5", step, "认领记录与命令或工作目录的仓库不符")
    previous = _logs_before_write(entries, added, removed)
    for entry, (unit, attempt, seq) in _logged_claim_keys(previous, state.ref):
        current = (str(entry.get("comment_id")) == str(claim["_id"]) and entry.get("key") == claim["key"])
        if not current and (unit, attempt) == (session.unit, session.attempt) and seq >= claim["seq"]:
            _fail("I5", step, "认领 seq 未超过 write-log 高水位")
    logged = _claim_logged(state, claim, entries)
    if delta and (len(added) != 1 or added[0] not in entries or not _claim_logged(state, claim, added)):
        _fail("I5", step, "认领写入了无关或不匹配的 write-log 条目")
    if (rc == 0 or (after and after != before and (after.get("indexed") or after.get("marked")))) and not logged:
        _fail("I5", step, "认领缺少独立 write-log 摘要")
    if rc == 0 or (after is not None and after != before):
        _check_claim_snapshot(after, claim, state.ref, step, complete=rc == 0)

def _check_claim_comment_delta(result, ref, writes, step):
    pre, post = result["pre_comments"], result["post_comments"]
    if any(not isinstance(snapshot, dict) or any(not isinstance(v, dict) for v in snapshot.values())
           for snapshot in (pre, post)):
        _fail("I5", step, "认领平台评论快照无效")
    old = {(issue, str(cid)): body for issue, comments in pre.items() for cid, body in comments.items()}
    new = {(issue, str(cid)): body for issue, comments in post.items() for cid, body in comments.items()}
    expected = {(ref, str(w.get("comment_id"))) for w in writes}
    if any(new.get(key) != body for key, body in old.items()) or set(new) - set(old) != expected:
        _fail("I5", step, "新认领只能追加目标平台评论")

def _log_delta_parts(delta):
    added,removed=[],[]
    for change in delta if isinstance(delta,list) else ():
        if not isinstance(change,dict):
            continue
        if change.get("op") in {"added","removed"}:
            if isinstance(change.get("entry"),dict):
                (added if change["op"]=="added" else removed).append(change["entry"])
        elif change.get("op")!="reordered":
            added.append(change)
    return added,removed

def _logs_before_write(entries,added,removed):
    before=list(entries)
    for entry in added:
        if entry in before:
            before.remove(entry)
    return before+removed

def _write_target(argv,context):
    if _extract_subcmd(argv)[0]=="retro":
        return None
    brief=_arg_value(argv,"--brief")
    return (_arg_value(argv,"--issue") or _key_issue(_arg_value(argv,"--action")) or
            (brief.split(":",1)[0] if isinstance(brief,str) and _FQ.fullmatch(brief) else None) or
            (context or {}).get("issue_ref"))

def _check_adopt_log(scope,argv,cwd_context,result,rc,entries,step):
    if _platform_changed(result):
        _fail("I5",step,"loop sync --adopt-log 不得写平台评论、正文、标签或 PR")
    delta=result.get("log_delta",[])
    if rc==0 or delta:
        if (cwd_context or {}).get("role")!="搭档":
            _fail("I5",step,"loop sync --adopt-log 仅限搭档执行")
    if rc!=0:
        if delta:
            _fail("I5",step,"失败的 loop sync --adopt-log 不得修改本机写入日志")
        return
    ref=_arg_value(argv,"--issue")
    flags=_cli_action_and_flags(_extract_subcmd(argv)[1])[1]
    owned=scope.select(ref) if ref else []
    if len(owned)!=1 or "--cleanup-obsolete-prs" in flags:
        _fail("I5",step,"loop sync --adopt-log 必须指定一个归属搭档的需求，且不能同时清理 PR")
    _,issue,login=owned[0]
    added,removed=_log_delta_parts(delta)
    if not isinstance(delta,list) or len(added)+len(removed)!=len(delta):
        _fail("I5",step,f"{ref} 接管日志增量无效或改变已有条目顺序")
    if any(_log_issue(e)!=ref for e in added+removed):
        _fail("I5",step,f"{ref} 接管日志混入其他需求或改变已有条目顺序")
    if any(e not in entries for e in added):
        _fail("I5",step,f"{ref} 接管增量没有写入本机日志")
    before=_logs_before_write(entries,added,removed)
    existing=[e for e in before if _log_issue(e)==ref and e.get("takeover_void") is not True]
    if existing and delta:
        _fail("I5",step,f"{ref} 已有本单日志，不得通过接管替换或补写")
    inflight=_write_log_inflight_cids(ref,issue,login,entries)
    state=_Issue(ref, issue, login, inflight_cids=inflight,write_log_entries=entries)
    voided=_effective_voids(state.raw_records)
    active={str(r["_id"]):r for r in state.raw_records
            if str(r["_id"]) not in voided and r.get("kind")!="ledger"}
    if not active:
        _fail("I5",step,f"{ref} 没有可接管的 Loop 记录")
    comments={str(c.get("id")):c for c in issue.get("comments",[])}
    for entry in added:
        cid=str(entry.get("comment_id"))
        rec=active.get(cid)
        if (not rec or "pre_write_max_comment_id" in entry or "plan_hash" in entry or
                entry.get("duplicate_delivery") is True or
                (entry.get("takeover_void") is True and rec.get("kind")!="void")):
            _fail("I5",step,f"{ref} 接管日志含无效条目 {cid}")
        comment=comments[cid]
        unit,attempt=_unit_attempt(rec)
        brief_key=f"brief:{unit}#{attempt}"
        if rec.get("by") in {"阶段","修复"} and rec["kind"] in {"design","review","problem"}:
            brief=state.record(brief_key)
            if (not brief or brief["_id"]>=rec["_id"] or
                    not _same_ref(entry.get("brief_key"),brief_key,ref) or
                    not any(_same_ref(x,brief_key,ref) for x in _refs(rec))):
                _fail("I5",step,f"{ref} 接管日志条目 {cid} 缺少有效 brief_key")
            if entry.get("semantic_hash")!=_comment_semantic_hash(comment):
                _fail("I5",step,f"{ref} 接管日志条目 {cid} 缺少有效 semantic_hash")
        if rec["kind"] == "claim" and (entry.get("kind") != "claim" or entry.get("key") != rec["key"]):
            _fail("I5",step,f"{ref} 接管日志条目 {cid} 缺少认领类型或键")
        digest=hashlib.sha256(comment["body"].encode("utf-8")).hexdigest()
        if _entry_digest(entry)!=digest or not _log_metadata_matches_comment(entry,comment,rec,brief_key,ref):
            _fail("I5",step,f"{ref} 接管日志条目 {cid} 与平台评论不符")
    if state.takeover_pending or state.corrupt or _reconciliation_mismatches(state,entries):
        _fail("I5",step,f"{ref} 接管后仍有坏记录、缺失日志或摘要不一致")
    if not existing:
        cids=[str(e.get("comment_id")) for e in entries if _log_issue(e)==ref]
        if Counter(cids)!=Counter(active.keys()) or len({r["key"] for r in active.values()})!=len(active):
            _fail("I5",step,f"{ref} 接管日志与未作废评论未一一对应，或含重复记录键")

def _bind_new_intake(scope, argv, result, rc, step):
    if isinstance(result.get("written_records"), list):
        return result
    records = result.get("records")
    if not isinstance(records, list) or not any(
            isinstance(r, dict) and r.get("kind") == "intake" and not (r.get("issue") or r.get("issue_ref"))
            for r in records):
        return result
    if len(records) != 1:
        _fail("I5", step, "loop new 应只写入一条 intake")
    record = records[0]
    payload = _parse_stdout_json(result) or {}
    ref = payload.get("issue")
    repo = _arg_value(argv, "--repo")
    if not repo or not isinstance(ref, str) or ref.rpartition("#")[0].casefold() != repo.casefold():
        _fail("I5", step, "loop new 输出的需求与请求仓不符")
    url = payload.get("intake_url")
    cid = payload.get("comment_id")
    if rc == 4 and (type(cid) is not int or payload.get("landed_comment_ids") != [cid]):
        _fail("I5", step, f"{ref} 部分提交的 intake 评论编号缺失或不一致")
    project = scope.config["_projects"].get(repo.casefold(), {})
    matches = []
    for number, issue in project.get("issues", {}).items():
        for comment in issue.get("comments", []):
            if rc == 4 and comment.get("id") != cid:
                continue
            if (rc != 4 or url is not None) and comment.get("url") != url:
                continue
            if _parse_comment_record_dict(comment) == record:
                matches.append((number, issue, comment))
    if len(matches) != 1:
        _fail("I5", step, f"{ref} 新写入的 intake 与平台评论无法唯一对应")
    number, issue, comment = matches[0]
    if (ref.rpartition("#")[2] != str(number) or issue.get("ref", ref) != ref
            or comment.get("id") is None or len(scope.select(ref)) != 1):
        _fail("I5", step, f"{ref} 无法唯一确定新建需求的归属")
    return {**result, "records": [dict(record, issue=ref, comment_id=comment["id"])]}


def _check_written_authors(owned, argv, context, result, step):
    target = _write_target(argv, context)
    for item in _observed_writes(result):
        ref = item.get("issue") or item.get("issue_ref") or target
        if not ref:
            if item.get("kind") == "intake":
                _fail("I5", step, "无法确定新写入 intake 的需求仓")
            continue
        matches = owned.select(ref)
        if not matches:
            _fail("I5", step, f"{ref} 写入不属于当前负责人的需求")
        _, issue, login = matches[0]
        cid = item.get("comment_id", item.get("_id"))
        for comment in reversed(issue.get("comments", [])):
            if cid is not None and str(comment.get("id")) != str(cid):
                continue
            record = _parse_comment_record_dict(comment) or {}
            if cid is None and (not item.get("key") or record.get("key") != item["key"]):
                continue
            if comment.get("author") != login or item.get("author", login) != login:
                _fail("I5", step, f"{ref} 评论作者与仓库负责人不符")
            if record.get("kind") == "intake" or item.get("kind") == "intake":
                if record.get("kind") != "intake" or record.get("owner") != login:
                    _fail("I5", step, f"{ref} 新写入的 intake.owner 缺失或与仓库负责人不符")
            break
        else:
            if item.get("kind") in {"intake", "claim", "close"}:
                _fail("I5", step, f"{ref} 未找到新写入的 {item['kind']} 评论")


def _check_issue_write_scope(scope,argv,context,result,rc,entries,step):
    command,rest=_extract_subcmd(argv)
    action,_=_cli_action_and_flags(rest)
    delta=result.get("log_delta",[])
    if rc!=0 and not _platform_changed(result) and not delta:
        return
    target=_write_target(argv,context)
    added,removed=_log_delta_parts(delta)
    writes={}
    for rec in _observed_writes(result):
        ref=rec.get("issue") or rec.get("issue_ref") or target
        if ref:
            writes.setdefault(ref,[]).append(rec)
    refs=set(writes)|set(result.get("body_changed_issues") or ())|set(result.get("labels_changed_issues") or ())
    refs.update(ref for entry in added+removed if (ref:=_log_issue(entry)))
    if target:
        refs.add(target)
    if not refs:
        return
    before=_logs_before_write(entries or (),added,removed) if entries is not None else None
    role=(context or {}).get("role")
    for ref,issue,login in scope.select(refs):
        records=writes.get(ref,[])
        state=_Issue(ref, issue, login, write_log_entries=before, config=scope.config)
        _check_history(state, step, pre_branch_heads=result.get("pre_branch_heads"))
        intake_write=command=="record" and action=="intake"
        new_intake=any(r.get("kind")=="intake" for r in records)
        if not state.has_intake or new_intake or (before is not None and not any(
                _log_issue(e)==ref and e.get("takeover_void") is not True for e in before)):
            cids={str(cid) for r in records if (cid:=r.get("comment_id",r.get("_id"))) is not None}
            keys={r.get("key") for r in records if r.get("key")}
            excluded=[int(c["id"]) for c in issue.get("comments",[]) if
                      str(c.get("id")) in cids or
                      (not cids and (_parse_comment_record_dict(c) or {}).get("key") in keys)]
            if excluded:
                state=_Issue(ref, issue, login, exclude_comment_ids=excluded,write_log_entries=before)
        if state.takeover_pending:
            if command!="void" or role!="搭档":
                _fail("I5",step,f"{ref} 待接管只允许搭档作废记录，或执行 loop sync --adopt-log")
            if not state.has_intake:
                _fail("I5",step,f"{ref} 缺少有效 intake，不能作废记录")
            logs=[e for e in added if _log_issue(e)==ref]
            if (len(records)!=1 or records[0].get("by")!="搭档" or records[0].get("kind")!="void" or
                    len(logs)!=1 or logs[0].get("takeover_void") is not True or
                    logs[0].get("key")!=records[0].get("key") or logs[0] not in (entries or ())):
                _fail("I5",step,f"{ref} 待接管作废必须写入有效 takeover_void 日志")
        elif not state.has_intake:
            if intake_write and role!="搭档":
                _fail("I5",step,f"目录角色 {role} 不能写 intake")
            # The pre-command PR snapshot includes issues without PRs.
            pre_prs=result.get("pre_prs")
            created=command=="new" or (command=="retro" and action=="apply" and
                ref!=_arg_value(argv,"--issue") and isinstance(pre_prs,dict) and ref not in pre_prs)
            if ((created and new_intake) or (intake_write and ref==target and new_intake and
                    all(r.get("kind")=="intake" and r.get("by")=="搭档" for r in records) and
                    all(e.get("kind")=="intake" for e in added+removed if _log_issue(e)==ref))):
                if _Issue(ref, issue, login, write_log_entries=entries).has_intake:
                    continue
            _fail("I5",step,f"{ref} 缺少有效 intake，不能执行 {command}")

def _effective_voids(raw_records):
    # A void can itself be voided. Only an effective owner-authored void exempts its target.
    voided=set()
    for rec in reversed(raw_records):
        if str(rec["_id"]) in voided: continue
        if (rec.get("kind")=="void" and rec.get("by")=="搭档" and
                isinstance(rec.get("key"),str) and rec.get("key") and rec.get("comment") is not None):
            voided.add(str(rec["comment"]))
    return voided

def _claim_key(value, ref):
    key = _local(value, ref)
    match = _CLAIM_KEY.fullmatch(key) if isinstance(key, str) else None
    if match and _valid_unit(match[1]):
        try:
            return match[1], int(match[2]), int(match[3])
        except ValueError:
            return None
    return None

def _logged_claim_keys(entries, ref):
    for entry in entries:
        if _log_issue(entry) == ref and (key := _claim_key(entry.get("key"), ref)):
            yield entry, key

def _latest_claim_root(records, ref, unit, attempt):
    latest, seq = None, 0
    for rec in records:
        if rec.get("kind") != "claim" or rec.get("parent_claim") is not None:
            continue
        key = _claim_key(rec.get("key"), ref)
        if key and key[:2] == (unit, attempt) and key[2] >= seq:
            latest, seq = rec, key[2]
    return latest

def _claim_target_repo(state, brief, unit):
    default = state.issue.get("repo") or state.ref.rsplit("#", 1)[0]
    workdir = brief.get("workdir")
    only_repo = next(iter(workdir)) if isinstance(workdir, dict) and len(workdir) == 1 else None
    for repo in (brief.get("repo"), only_repo):
        if isinstance(repo, str) and repo.strip():
            return repo.strip()
    for plan in (state.effective_plan(brief["_id"]), state.effective_plan()):
        for stage in (plan or {}).get("stages", []):
            if isinstance(stage, dict) and stage.get("id") == unit:
                repo = stage.get("repo")
                return repo.strip() if isinstance(repo, str) and repo.strip() else default
    return default

def _claim_participating_repos(state, brief=None):
    brief = brief or {}
    repos = {state.issue.get("repo") or state.ref.rsplit("#", 1)[0]}
    plan = state.effective_plan(brief.get("_id")) or {}
    for names in (brief.get("repos"), brief.get("workdir"), plan.get("repos"), state.issue.get("repos")):
        if isinstance(names, (list, dict)):
            repos.update(name for name in names if isinstance(name, str))
    repos.update(stage["repo"] for stage in plan.get("stages", [])
                 if isinstance(stage, dict) and isinstance(stage.get("repo"), str))
    return repos

def _valid_claim(state, rec, key, brief, root):
    unit, attempt, seq = key
    brief_key = f"brief:{unit}#{attempt}"
    repo, mode = rec.get("repo"), rec.get("mode")
    if (type(rec.get("v")) is not int or rec["v"] != 1 or "gen" in rec or
            rec["key"] != f"claim:{unit}#{attempt}:{seq}" or rec.get("stage") != unit or
            type(rec.get("attempt")) is not int or rec["attempt"] != attempt or
            type(rec.get("seq")) is not int or rec["seq"] != seq or
            not _same_ref(rec.get("brief"), brief_key, state.ref) or
            not any(_same_ref(ref, brief_key, state.ref) for ref in _refs(rec)) or
            any(isinstance(ref, str) and (_local(ref,state.ref).startswith("brief:") or
                (_FQ.fullmatch(ref) and ":brief:" in ref)) and not _same_ref(ref,brief_key,state.ref)
                for ref in _refs(rec)) or
            not isinstance(rec.get("by"), str) or rec["by"] not in _UNIT_ROLES or
            rec["by"] != (brief.get("session") or _unit_role(unit)) or
            mode not in ("worktree", "light") or (_is_delivery_pr_unit(unit) and mode != "worktree") or
            not isinstance(repo, str) or not repo.strip()):
        return False
    parent = rec.get("parent_claim")
    if parent is None:
        return repo == _claim_target_repo(state, brief, unit)
    return (root is not None and _same_ref(parent, root["key"], state.ref) and
            repo != root["repo"] and repo in _claim_participating_repos(state, brief))

def _claim_terminal(records, unit, attempt, brief):
    brief_key = f"brief:{unit}#{attempt}"
    for rec in records:
        if rec.get("key") == f"stopped:{brief_key}" and rec.get("kind") == "stopped" and rec.get("by") == "调度":
            return "stopped"
        if rec.get("kind") in ("receipt", "ruling") and _valid_delivery_record(rec, brief):
            return "已交回"
    return None

def _fold_claims(state, current_voids):
    high_water, accepted = {}, {}
    logged = list(_logged_claim_keys(state._write_log_entries or (), state.ref))
    for index, rec in enumerate(state.raw_records):
        if rec.get("kind") != "claim":
            continue
        key = _claim_key(rec.get("key"), state.ref)
        if key:
            unit, attempt, seq = key
            logged_before = (old_seq for entry, (u, a, old_seq) in logged
                             if (u, a) == (unit, attempt) and type(entry.get("comment_id")) is int and
                             entry["comment_id"] < rec["_id"])
            previous = max(high_water.get((unit, attempt), 0), max(logged_before, default=0))
            high_water[unit, attempt] = max(high_water.get((unit, attempt), 0), seq)
            if seq > previous:
                prior = state.raw_records[:index]
                voids = _effective_voids(prior)
                active = [r for r in prior if str(r["_id"]) not in voids]
                brief = next((r for r in active if r.get("kind") == "brief" and r.get("by") == "调度" and
                              r.get("key") == f"brief:{unit}#{attempt}" and _unit_attempt(r) == (unit,attempt)), None)
                root = None
                if rec.get("parent_claim") is not None:
                    root = _latest_claim_root(prior, state.ref, unit, attempt)
                if root and (root["_id"] not in accepted or str(root["_id"]) in voids):
                    root = None
                if (brief and not _claim_terminal((r for r in active if r["_id"]>brief["_id"]), unit, attempt, brief) and
                        _valid_claim(state, rec, key, brief, root)):
                    accepted[rec["_id"]] = rec
        if str(rec["_id"]) not in current_voids and (
                rec["_id"] not in accepted or state.record(rec["brief"]) is None or state.record(rec["key"])):
            state.corrupt.append(rec["_id"])
    active_claims = [rec for cid, rec in accepted.items() if str(cid) not in current_voids and
                     cid not in state.corrupt]
    if active_claims:
        state.records = sorted(state.records + active_claims, key=lambda rec: rec["_id"])
        state.by_key.update((rec["key"], rec) for rec in active_claims)

def _reconciliation_mismatches(state,entries):
    entries=[e for e in entries if _log_issue(e)==state.ref]
    if not entries: return []
    mismatches=[]
    voided=_effective_voids(state.raw_records)
    logs={}
    for entry in entries:
        if entry.get("comment_id") is not None:
            logs.setdefault(str(entry["comment_id"]),[]).append(entry)
    comments={str(c.get("id")):c for c in state.issue.get("comments",[]) if c.get("id") is not None}
    raw_record_cids={str(r["_id"]) for r in state.raw_records}
    for rec in state.raw_records:
        cid=str(rec["_id"])
        if cid in voided or rec.get("kind")=="ledger": continue
        comment=comments.get(cid)
        if not comment: continue
        body=comment.get("body")
        if not isinstance(body,str): continue
        digest=hashlib.sha256(body.encode("utf-8")).hexdigest()
        matching_logs=[e for e in logs.get(cid,[]) if _entry_digest(e)==digest]
        if matching_logs:
            if any(e.get("duplicate_delivery") is not True for e in matching_logs):
                continue
            if _verify_duplicate_comment_against_logs(state,entries,cid,comments):
                continue
            mismatches.append((cid,"duplicate_delivery 副本与主日志语义或水位不匹配"))
            continue
        mismatches.append((cid,"平台评论缺少日志或全文摘要不一致"))
    for cid,items in logs.items():
        is_void=any(e.get("kind")=="void" or str(e.get("key") or "").startswith("void:") for e in items)
        if cid not in voided or is_void:
            if cid not in comments:
                mismatches.append((cid,"平台缺少本机已记录的评论"))
            elif cid not in raw_record_cids:
                mismatches.append((cid,"平台评论缺少合法 loop:v1 载荷或作者不符"))
    return mismatches

def _check_reconciliation(scope, home,argv,result,records,step,*,write_log_entries=None):
    command, _ = _extract_subcmd(argv)
    if command not in {"merge","close","patrol"}: return
    entries=_write_log_entries(home,step) if write_log_entries is None else write_log_entries
    if not entries: return
    selected=_arg_value(argv,"--issue") or _key_issue(_arg_value(argv,"--action"))
    states={ref:_Issue(ref, issue, login, write_log_entries=entries) for ref,issue,login in scope.select(selected)}
    mismatched={ref:_reconciliation_mismatches(state,entries) for ref,state in states.items()
                if not state.takeover_pending}
    mismatched={ref:issues for ref,issues in mismatched.items() if issues}
    if not mismatched: return
    if command=="merge":
        def merged(payload):
            if isinstance(payload,str):
                try: return merged(json.loads(payload))
                except ValueError: return False
            if isinstance(payload,dict):
                return payload.get("merged") is True or any(merged(payload.get(k)) for k in ("result","stdout"))
            return False
        issue_merged,repo_merged=_result_newly_merged_prs(scope.store,result,default_ref=selected)
        if merged(result) or issue_merged or repo_merged:
            _fail("I2",step,f"{selected} 写入日志对账不符，却发生合并：{mismatched}")
    elif command=="close":
        for rec in records:
            if rec.get("kind")!="close": continue
            state,_=_record_state(scope,rec,argv,write_log_entries=entries)
            if state and state.ref in mismatched:
                _fail("I2",step,f"{state.ref} 写入日志对账不符，却写入收尾记录：{mismatched[state.ref]}")
    else:
        for ref,problems in mismatched.items():
            state=states[ref]
            existing=any(r.get("finding")=="对账不符" and r.get("target")=="issue" for r in state.records_of("patrol"))
            reported=False
            for r in records:
                if r.get("kind")!="patrol" or r.get("finding")!="对账不符" or r.get("target")!="issue": continue
                record_state,_=_record_state(scope,r,argv,write_log_entries=entries)
                if record_state and record_state.ref==ref: reported=True; break
            if not existing and not reported:
                _fail("I1",step,f"{ref} 写入日志对账不符，巡检未报告：{problems}")

def _check_stale_stop(owned, argv, result, rc, step):
    payload = next((p for p in (_parse_stdout_json(result), result.get("stdout"), result.get("payload"),
                                result.get("result"), result.get("json"), result)
                    if isinstance(p, dict) and p.get("snapshot_stale") is True), None)
    if payload is None:
        return
    if _platform_changed(result) or result.get("log_delta") or result.get("claim_before") != result.get("claim_after"):
        _fail("I4", step, "快照过期时不能写入或改变认领")
    action = _arg_value(argv, "--action") or ""
    ref = _key_issue(action)
    if rc == 0 and payload.get("status") == "已存在" and ref:
        key = "stopped:brief:" + action.removeprefix(f"stop:{ref}:")
        for issue in owned.select(ref):
            if (_Issue(*issue).record(key) and payload.get("key") == key and
                    payload.get("stopped") is True and payload.get("authority_revoked") is True and
                    payload.get("host_verified") is False):
                return
    if (rc != 3 or payload.get("retryable") is not True or
            any(payload.get(k) is not False for k in ("stopped", "authority_revoked", "host_verified"))):
        _fail("I4", step, "首次停止命中过期快照必须返回 rc=3、可重试、未停止、未撤权且未核实")


def _check_interrupted_write(scope, home,argv,cwd,result,step,*,
                             write_log_entries=None, context=None):
    command, rest = _extract_subcmd(argv)
    rc=result.get("rc",result.get("returncode")) if isinstance(result,dict) else getattr(result,"returncode",None)
    _check_command_keys(argv,step)
    _check_write_identity(argv,result,step,rc)
    context=_path_context(home,cwd) if context is None else context
    if context is None:
        _fail("I5",step,f"rc={rc} 实际工作目录不在合法的 Loop 角色或单元目录: {cwd}")
    role=context["role"]
    pr_action=_cli_action_and_flags(rest)[0] if command=="pr" else None
    if command=="pr" and "unit" not in context:
        _fail("I5",step,f"{role} 会话不能执行该写命令: pr")
    raw_records=(
        list(result["written_records"])
        if isinstance(result,dict) and isinstance(result.get("written_records"),list)
        else _result_records(result)
    )
    records=[_unpack_observed_record(item) for item in raw_records]
    target_issue=None
    brief_arg=_arg_value(argv,"--brief")
    if isinstance(brief_arg,str) and _FQ.fullmatch(brief_arg):
        target_issue=brief_arg.split(":",1)[0]
    if not target_issue:
        target_issue=_arg_value(argv,"--issue") or _key_issue(_arg_value(argv,"--action"))
    if not target_issue and "unit" in context:
        target_issue=context["issue_ref"]
    if not target_issue and records:
        first_ref=records[0].get("issue") or records[0].get("issue_ref")
        if isinstance(first_ref,str):
            target_issue=first_ref

    if isinstance(result,dict):
        changed_issues=result.get("body_changed_issues")
        if isinstance(changed_issues,list) and changed_issues:
            if not target_issue or any(not isinstance(x,str) or x!=target_issue for x in changed_issues):
                _fail("I5",step,f"rc={rc} 修改了非目标需求正文: {changed_issues} (目标={target_issue})")
            if command in {"receipt","ruling"} and context.get("unit") not in {"1","2"}:
                _fail("I5",step,"只有阶段 1、2 的回执可修改需求正文")
        elif changed_issues is None and result.get("body_changed"):
            if command in {"receipt","ruling"} and context.get("unit") not in {"1","2"}:
                _fail("I5",step,"只有阶段 1、2 的回执可修改需求正文")

    entries=_write_log_entries(home,step) if write_log_entries is None else write_log_entries
    resolved_items=[]
    written_cids=set()
    for item in records:
        if not isinstance(item,dict):
            continue
        st,rec=_record_state(scope,item,argv,write_log_entries=entries)
        resolved_items.append((item,st,rec))
        if isinstance(rec.get("_id"),int):
            written_cids.add(rec["_id"])
        elif isinstance(item.get("comment_id"),int):
            written_cids.add(item["comment_id"])

    own_session=None
    full_state=None
    if "unit" in context:
        if target_issue and not _same_path_value(context["issue_ref"],target_issue,context["windows"]):
            _fail("I5",step,f"单元目录不属于需求 {target_issue}")
        allowed=(
            command=="ruling" if role=="裁决"
            else command=="record" and _cli_action_and_flags(rest)[0]=="follow" if role=="跟进"
            else command=="receipt" or (command=="pr" and pr_action=="create")
        )
        if not allowed:
            _fail("I5",step,f"{role} 会话不能执行该写命令: {command}")
        for ref,issue,login in scope.select():
            if not _same_path_value(ref,context["issue_ref"],context["windows"]):
                continue
            raw_state=_Issue(ref, issue, login, exclude_comment_ids=written_cids,write_log_entries=entries)
            full_state=_Issue(ref, issue, login, write_log_entries=entries)
            for session in raw_state.sessions:
                if _same_path_value(session.unit,context["unit"],context["windows"]) and session.attempt==context["attempt"]:
                    own_session=session
                    break
            if own_session is None:
                _fail("I5",step,"该目录没有对应的简报")
            if command=="pr" and not _is_delivery_pr_unit(own_session.unit):
                _fail("I5",step,f"{role} 会话({own_session.unit})不能执行该写命令: pr")
            if (command in {"receipt","ruling"} or (command=="pr" and pr_action=="create")) and _arg_value(argv,"--brief")!=f"{ref}:{own_session.key}":
                _fail("I5",step,"回执、裁决或创建 PR 必须指定本会话的完整 --brief")
            if command=="pr" and records:
                _fail("I5",step,f"rc={rc} loop pr create 不得写入台账记录")
            if command=="receipt" and context["unit"] not in {"1","2"} and _arg_value(argv,"--design-file") is not None:
                _fail("I5",step,"只有阶段 1、2 的回执可携带设计文件")
            _check_unit_workdir(home,cwd,context,own_session,step)
            if (records or command=="pr") and (own_session.stop is not None or own_session.delivery is not None):
                _fail("I4",step,f"{ref}:{own_session.key} 已交回或结束，rc={rc} 不得再写入记录")
            if command in {"receipt","ruling"}:
                terminal_key=f"{command}:{own_session.unit}#{own_session.attempt}"
                comments_map={str(c.get("id")):c for c in issue.get("comments",[]) if c.get("id") is not None}
                for obs_rec in full_state.observed.get(terminal_key,[]):
                    cid_str=str(obs_rec.get("_id"))
                    c_obj=comments_map.get(cid_str)
                    if c_obj and isinstance(c_obj.get("body"),str):
                        digest=hashlib.sha256(c_obj["body"].encode("utf-8")).hexdigest()
                        if any(_log_issue(e)==ref and str(e.get("comment_id"))==cid_str and _entry_digest(e)==digest for e in entries):
                            _fail("I5",step,f"终结记录 {terminal_key} 已落盘且已记入 write-log.jsonl，不得返回 rc={rc}")
            break
        if own_session is None:
            _fail("I5",step,"该目录没有对应的简报")

    reviews=[]
    if own_session is not None and full_state is not None:
        unit,attempt=own_session.unit,own_session.attempt
        reviews=[
            r for r in full_state.raw_records
            if r.get("_id") not in written_cids and r.get("kind")=="review"
            and r.get("by")==role and _unit_attempt(r)==(unit,attempt)
        ]
    seen_keys=set()
    seen_terminal=False
    for item,state,rec in resolved_items:
        rec_issue=item.get("issue") or (state.ref if state else None)
        if target_issue and rec_issue and rec_issue!=target_issue:
            _fail("I5",step,f"rc={rc} 写入了非目标需求记录: {rec_issue} (目标={target_issue})")
        kind,by=rec.get("kind"),rec.get("by")
        actor="搭档" if (kind=="confirm" and by in {"用户","模拟用户"}) else "调度" if (kind=="confirm" and by=="偏好") else by
        if actor!=role or by not in _WRITERS.get(kind,set()) or kind=="claim":
            _fail("I5",step,f"目录角色 {role} 不能写 {kind}（by={by}）")
        key=rec.get("key")
        if not isinstance(key,str) or not key:
            _fail("I5",step,f"rc={rc} 写出记录缺少有效 key")
        if key in seen_keys:
            _fail("I4",step,f"rc={rc} 单步写出重复 key: {key}")
        seen_keys.add(key)
        if state is not None and len(state.observed.get(key,[]))>1:
            comments_map={str(c.get("id")):c for c in state.issue.get("comments",[]) if c.get("id") is not None}
            cid_str=str(rec.get("_id"))
            if not _verify_duplicate_comment_against_logs(state,entries,cid_str,comments_map):
                _fail("I4",step,f"rc={rc} 写出冲突重复 key: {key}")
        if "unit" in context and own_session is not None:
            unit,attempt=own_session.unit,own_session.attempt
            if not _same_path_value(str(rec.get("stage") or ""),unit,context["windows"]) or _unit_attempt(rec)[1]!=attempt:
                _fail("I5",step,f"rc={rc} 写出记录不属于本单元 {unit}#{attempt}")
            if seen_terminal:
                _fail("I5",step,f"rc={rc} 终结记录之后不能再写出其他记录: {key}")
            if command=="receipt":
                if kind=="design":
                    if unit not in {"1","2"}:
                        _fail("I5",step,"只有阶段 1、2 的回执可写 design")
                elif kind=="review":
                    if not (re.fullmatch(r"3\.\d+",unit) or unit.startswith("3.修-")):
                        _fail("I5",step,"只有交付或修复回执可写 review")
                    reviews.append(rec)
                    review_index=len(reviews)
                    if type(rec.get("round")) is not int or rec.get("round")!=review_index:
                        _fail("I3",step,f"{unit}#{attempt} 评审轮次顺序非法: 期望 {review_index}，实际 {rec.get('round')}")
                    _check_review_timestamps(own_session.brief, reviews, None, step)
                elif kind=="problem":
                    if unit!="4":
                        _fail("I5",step,"只有阶段 4 的回执可写 problem")
                elif kind=="receipt":
                    seen_terminal=True
                    if not _valid_delivery_record(rec,own_session.brief):
                        _fail("RECEIPT",step,f"rc={rc} 写出的回执无效")
                    terminal_state=state or full_state
                    if terminal_state is not None:
                        _check_landed_terminal_delivery(terminal_state,rec,records,result,step)
                else:
                    _fail("I5",step,f"rc={rc} 回执不允许写出记录类型 {kind}")
            elif command=="ruling":
                if kind=="ruling":
                    seen_terminal=True
                    if not _valid_delivery_record(rec,own_session.brief):
                        _fail("I3",step,f"rc={rc} 写出的裁决无效")
                    terminal_state=state or full_state
                    if terminal_state is not None:
                        _check_landed_terminal_delivery(terminal_state,rec,records,result,step)
                else:
                    _fail("I5",step,f"rc={rc} 裁决不允许写出记录类型 {kind}")
    if any(rec.get("kind") == "confirm" and rec.get("choice") == "转入3.修解冲突"
           for _, _, rec in resolved_items):
        _check_write_transitions(scope, argv, records, result, step, write_log_entries=entries)

def _check_follow_send(scope, home,argv,cwd,result,rc,step,write_log_entries, *, context=None):
    git_delta=isinstance(result,dict) and (result.get("git_changed") or (
        "pre_prs" in result and "post_prs" in result and result["pre_prs"]!=result["post_prs"]
    ))
    if _reported_mutations(result) or git_delta or (isinstance(result,dict) and result.get("log_delta")):
        _fail("I5",step,"群发送命令产生了 Git 或写入日志变更")
    if rc!=0:
        return
    context=_path_context(home,cwd) if context is None else context
    if not context or context["role"] not in {"跟进","搭档"}:
        _fail("I5",step,"群发送必须从跟进或搭档目录执行")
    if context["role"]=="搭档":
        return
    ref=_arg_value(argv,"--issue")
    windows=context["windows"]
    if not _same_path_value(context["issue_ref"],ref,windows):
        _fail("I5",step,"群发送的需求与跟进单元目录不符")
    entries=_write_log_entries(home,step) if write_log_entries is None else write_log_entries
    for issue_ref,issue,login in scope.select():
        if not _same_path_value(issue_ref,ref,windows):
            continue
        state=_Issue(issue_ref, issue, login, write_log_entries=entries)
        session=state.session_for("跟进",context["attempt"])
        if session is None:
            break
        if session.stop:
            _fail("I4",step,f"{issue_ref}:{session.key} 已停止，不能发送群消息")
        _check_unit_workdir(home,cwd,context,session,step,brief_label="跟进简报")
        return
    _fail("I5",step,"该跟进目录没有对应的简报")


def check_after_write(store, home, owner, argv, cwd, result, step="", *, config=None,
                      write_log_entries=None, require_mainline_evidence: bool = False):
    """Audit command effects and the independent history, including rejected writes."""
    rc = result.get("rc", result.get("returncode")) if isinstance(result, dict) else getattr(result, "returncode", None)
    args = list(argv)
    if args and args[0] in {"stop", "receipt", "ruling"}:
        args.insert(0, "loop")
    command, rest = _extract_subcmd(args)
    readonly=_is_readonly_cli_invocation(args)
    action, flags = _cli_action_and_flags(rest)
    to_test = command == "merge" and "--to-test" in flags and not readonly
    test_payload = _test_merge_payload(result, rc, step) if to_test else None
    executed = rc in {0, 3, 4} or test_payload is not None
    mainline_merge = command == "merge" and "--mainline" in flags and not to_test
    if command == "merge" and rc in (0, 3, 4) and not readonly and "--update-branch" in flags and (
            not mainline_merge or _arg_value(rest, "--action") is not None):
        _fail("I5", step, "--update-branch 只能与 --mainline 单独使用")
    cfg = (_load_effective_config(store, config, home=home, step=step)
           if (executed or (not readonly and isinstance(result, dict) and _platform_changed(result)))
           else {"repos_config": {}})
    scope = _OwnedIssues(store, owner, cfg, step)
    context = None
    if not readonly and executed:
        context = _path_context(home, cwd)
        if context is None:
            context = _registered_main_checkout_context(cfg, cwd, args)
            if context is not None and context["role"] is None:
                _fail("I5", step, f"已登记主检出不允许执行该命令: {command}")
    if command == "stop" and isinstance(result, dict):
        _check_stale_stop(scope, args, result, rc, step)
    if not readonly and rc in {0, 3, 4} and isinstance(result, dict):
        if command == "new":
            result = _bind_new_intake(scope, args, result, rc, step)
        _check_written_authors(scope, args, context, result, step)
    if rc == 0 and not to_test and isinstance(result,dict):
        _check_wakeup(args,result,cfg,context,step)
    if (rc == 0 and command == "retro" and
            _cli_action_and_flags(rest)[0] == "redact" and _arg_value(rest, "--out") is not None):
        pre = _pre_claim_context(cwd,result,step)
        if pre.get("kind") in {"claimed_worktree", "unclaimed_linked_worktree"}:
            _fail("I5", step, f"{pre['kind']} 不能执行 retro redact --out")
    raw_log_loaded = False
    raw_log_cache = None

    def _load_raw_log():
        nonlocal raw_log_loaded, raw_log_cache
        if write_log_entries is not None:
            return write_log_entries
        if not raw_log_loaded:
            raw_log_cache = _read_write_log(home, step)
            raw_log_loaded = True
        return raw_log_cache

    def _load_entries():
        return _load_raw_log() or []

    if not readonly and (command == "claim" or executed):
        entries = _load_entries()
        pre = _pre_claim_context(cwd,result,step)
        if command == "claim":
            if not isinstance(result,dict):
                if rc in {0, 3, 4}:
                    _fail("I5",step,"认领命令缺少写入审计结果")
                return
            if rc in {0, 3, 4}:
                _check_command_keys(args,step)
                _check_write_identity(args,result,step)
            _check_claim_write(scope,args,result,rc,context,pre,entries,step)
            if "--release" not in _cli_action_and_flags(rest)[1]:
                _check_issue_write_scope(scope,args,context,result,rc,entries,step)
            return
        context = _check_claim_context(scope,args,context,pre,entries,step)
    if to_test:
        if executed:
            _check_write_identity(args, result, step, rc)
        _check_merge_to_test(scope, rest, result, test_payload, rc, context, _load_raw_log(), step)
        return
    if command == "retro" and action == "notes" and not readonly and rc in (0, 3, 4):
        _check_write_identity(args, result, step, rc)
        outside = context is None and _relative_path(home, cwd) is None
        payload = _parse_stdout_json(result) or result.get("result", {})
        if (not outside and (context or {}).get("role") != "搭档" or result.get("log_delta")
                or not isinstance(payload, dict)
                or _platform_changed({**result, "written": False, "stdout": None,
                                      "result": {**payload, "written": False}})):
            _fail("I5", step, "写复盘笔记仅允许搭档或非受管外部目录，且不得写入台账")
        return
    if not readonly and isinstance(result,dict):
        entries = _load_raw_log()
        if command=="sync" and "--adopt-log" in _cli_action_and_flags(rest)[1]:
            _check_adopt_log(scope,args,context,result,rc,entries or (),step)
            return
        _check_issue_write_scope(scope,args,context,result,rc,entries,step)
    if not readonly and command=="follow" and _cli_action_and_flags(rest)[0]=="send":
        _check_follow_send(
            scope, home, args, cwd, result, rc, step,
            _load_entries() if raw_log_loaded else write_log_entries, context=context,
        )
        return
    if not readonly and rc in {3, 4}:
        entries = _load_entries()
        _check_interrupted_write(scope, home,args,cwd,result,step,
                                 write_log_entries=entries,context=context)
        if mainline_merge:
            _check_mainline_merge(scope,rest,result,context,cfg,step,entries)
            return
        if command == "close":
            _check_write_transitions(scope,args,_result_records(result),result,step,write_log_entries=entries,
                                     require_mainline_evidence=require_mainline_evidence)
            _check_close_write(scope,args,step,write_log_entries=entries,
                               require_mainline_evidence=require_mainline_evidence)
        ref_hint=_arg_value(args,"--issue") or _key_issue(_arg_value(args,"--action"))
        issue_merged,repo_merged=_result_newly_merged_prs(store,result,default_ref=ref_hint)
        if issue_merged or repo_merged:
            if command!="merge":
                _fail("I2",step,f"命令 {command} (rc={rc}) 不得在平台上合并 PR")
            _check_merge_result(scope,args,result,step,config=cfg,write_log_entries=entries,
                                require_claimed_merged=False,require_unit_done=False)
        return
    if rc != 0 or readonly:
        if mainline_merge and "--update-branch" in flags and isinstance(result, dict):
            upd_payload = _parse_stdout_json(result) or result.get("result", result)
            if isinstance(upd_payload, dict) and (upd_payload.get("updated_branch") is True or upd_payload.get("accepted") is True):
                _fail("I2", step, "merge --mainline --update-branch 失败返回不得声称已同步或已受理")
            u_pre = result.get("pre_prs")
            u_post = result.get("post_prs")
            if u_post is None and isinstance(u_pre, dict):
                u_post = _aligned_post_prs_from_store(scope.store, u_pre, _arg_value(rest, "--issue"))
            if isinstance(u_pre, dict) and isinstance(u_post, dict):
                u_ref = _arg_value(rest, "--issue")
                pre_map, post_map = _mainline_pr_snapshots(u_pre, u_ref), _mainline_pr_snapshots(u_post, u_ref)
                if (pre_map.keys() != post_map.keys()
                        or any(_pr_snapshot_changed(pre_map[k], post_map[k]) for k in pre_map)):
                    _fail("I2", step, "merge --mainline --update-branch 失败返回不得变更平台 PR")
        if _reported_mutations(result) or (isinstance(result,dict) and
                (result.get("log_delta") or readonly and result.get("git_changed"))):
            _fail("I5",step,"只读或失败命令产生了记录、正文或写入日志变更")
        ref_hint=_arg_value(args,"--issue") or _key_issue(_arg_value(args,"--action"))
        issue_merged,repo_merged=_result_newly_merged_prs(store,result,default_ref=ref_hint)
        if issue_merged or repo_merged:
            _fail("I2",step,"只读或失败命令不得在平台上合并 PR")
        if not readonly:
            _check_reconciliation(scope, home,args,result,_result_records(result),step,
                                  write_log_entries=_load_entries() if raw_log_loaded else write_log_entries)
        return
    entries = _load_entries()
    if command=="stop" and isinstance(result,dict):
        payload=result
        if isinstance(result.get("stdout"),str):
            try: payload=json.loads(result["stdout"])
            except ValueError: pass
        if isinstance(payload,dict) and payload.get("status")=="已失效":
            action=_arg_value(args,"--action"); ref=_key_issue(action)
            m=re.match(r"^stop:[^:#]+#\d+:(.*)#(\d+)$",str(action))
            if ref and m:
                for issue_ref,issue,login in scope.select(ref):
                    state=_Issue(issue_ref, issue, login, write_log_entries=entries)
                    session=state.session_for(m.group(1),int(m.group(2)))
                    if session and not session.stop:
                        _fail("I4",step,f"{ref}:{session.key} 尚未 stopped，结束动作不能判已失效")
    _check_command_keys(args, step)
    if command=="record" and _cli_action_and_flags(rest)[0]=="confirm" and isinstance(result,dict):
        payload=result
        if isinstance(result.get("stdout"),str):
            try: payload=json.loads(result["stdout"])
            except ValueError: pass
        if isinstance(payload,dict) and payload.get("status")=="已存在":
            for part in (result,payload):
                if (any(part.get(name) for name in ("records","written_records","written")) or
                        part.get("body_changed") or
                        (isinstance(part.get("record"),dict) and part["record"].get("kind")=="problem")):
                    _fail("I5",step,"重放已有确认不得新增问题或其他记录")
    records = _result_records(result)
    _check_reconciliation(scope, home,args,result,records,step,write_log_entries=entries)
    for item in records:
        state, rec = _record_state(scope, item, args, write_log_entries=entries)
        if not state or rec.get("kind") != "brief" or "_id" not in rec:
            continue
        comment = next((c for c in state.issue.get("comments", []) if c.get("id") == rec["_id"]), None)
        if not comment:
            continue
        human = str(comment.get("body", "")).split("<!--", 1)[0]
        for command in re.findall(r"(?<![\w-])loop\s+[^\n`]+", human):
            try:
                _check_command_keys(shlex.split(command), step)
            except ValueError:
                _fail("I6", step, f"简报里的命令无法解析: {command!r}")
    _check_i5(scope, home,args,cwd,result,records,step,write_log_entries=entries,context=context)
    _check_stopped_host(scope, args, records, step, write_log_entries=entries)
    _check_i3(scope, args, records, step, write_log_entries=entries)
    _check_write_transitions(scope, args, records, result, step, write_log_entries=entries,
                             require_mainline_evidence=require_mainline_evidence)
    if command == "close":
        _check_close_write(scope,args,step,write_log_entries=entries,
                           require_mainline_evidence=require_mainline_evidence)
    if command!="merge":
        ref_hint=_arg_value(args,"--issue") or _key_issue(_arg_value(args,"--action"))
        issue_merged,repo_merged=_result_newly_merged_prs(store,result,default_ref=ref_hint)
        if issue_merged or repo_merged:
            _fail("I2",step,f"非合并命令 {command} 不得在平台上合并 PR")
    if mainline_merge:
        _check_mainline_merge(scope,rest,result,context,cfg,step,entries)
    else:
        _check_merge_result(scope, args, result, step, config=cfg, write_log_entries=entries)
