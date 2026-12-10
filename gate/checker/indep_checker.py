"""Independent R5 invariant audit; only forge data and command IO are used."""
from __future__ import annotations
import hashlib
import json
import ntpath
import os
import posixpath
import re
import shlex
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

__all__ = ["CheckerViolation", "check_after_next", "check_after_write"]

class CheckerViolation(Exception):
    def __init__(self, code, step, detail):
        self.code, self.step, self.detail = code, step, detail
        super().__init__(f"{code} at {step}: {detail}")

_FQ = re.compile(r"^[^\s:#]+#\d+:.+$", re.S)
_BLOCK = re.compile(r"<!--\s*loop:v1\s*(.*?)-->", re.S)
_UNIT_ATTEMPT = re.compile(r"^(.*)#(\d+)$")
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

def _valid_unit(unit):
    return (isinstance(unit, str) and bool(unit) and not re.search(r'[/+\\*?"<>|]', unit) and
            (":" not in unit or unit.startswith("裁决:")))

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
    checks=rec.get("checks"); wanted=brief.get("done_when",[]) or []
    if not isinstance(checks,list) or any(not isinstance(c,dict) for c in checks): return False
    expected={str(x.get("id",f"C{i}")) if isinstance(x,dict) else f"C{i}" for i,x in enumerate(wanted,1)}
    if not expected.issubset({str(c.get("id")) for c in checks}): return False
    complete=rec.get("status")=="完成" or (rec.get("status")=="待确认" and rec.get("after_confirm")=="完成")
    if complete and any(c.get("ok") is not True for c in checks): return False
    return not (unit=="4" and rec.get("status")=="完成" and rec.get("result") not in {"通过","有问题"})

def _parse_data(store):
    if hasattr(store,"data"):
        path=getattr(store,"path",None)
        if path is not None and Path(path).exists():
            return json.loads(Path(path).read_text(encoding="utf-8"))
        return store.data
    if isinstance(store,dict): return store
    return json.loads(Path(store).read_text(encoding="utf-8"))

def _issues(store, owner, issue_filter=None):
    wanted = {issue_filter} if isinstance(issue_filter,str) and issue_filter else set(issue_filter) if issue_filter else None
    result=[]
    for repo_name,repo in _parse_data(store).get("repos",{}).items():
        for number,issue in repo.get("issues",{}).items():
            ref=issue.get("ref") or f"{repo_name}#{number}"
            owners=issue.get("assignees")
            if not isinstance(owners,list): owners=[issue.get("assignee")]
            if owner in owners and "loop" in issue.get("labels",[]) and (wanted is None or ref in wanted):
                result.append((ref,issue))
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
                 inflight_cids=None, write_log_entries=None, *, allow_unlogged_duplicates=False):
        self.ref,self.issue,self.owner=issue_ref,issue,owner
        self._history_cache={} if _history_cache is None else _history_cache
        self._write_log_entries=list(write_log_entries) if write_log_entries else []
        self._allow_unlogged_duplicates=allow_unlogged_duplicates
        exclude_ids={int(x) for x in exclude_comment_ids} if exclude_comment_ids else set()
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
                if not isinstance(rec,dict) or rec.get("v")!=1: raise ValueError()
            except (ValueError,TypeError):
                malformed.append(int(comment.get("id",0))); continue
            rec=dict(rec); rec["_id"]=int(comment.get("id",0)); raw.append(rec)
        self.raw_records=sorted(raw,key=lambda r:r["_id"])
        voids=_effective_voids(self.raw_records)
        self.corrupt=[n for n in malformed if str(n) not in voids]
        has_issue_log=any(_log_issue(e)==self.ref for e in self._write_log_entries)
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
        self.briefs=[r for r in self.records if r["kind"]=="brief"]
        self.sessions=[_Session(self,r) for r in self.briefs]
        self.inflight_briefs=set()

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
        chosen=None; tier="定型"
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
            if not _tier_plan_allowed(self,tier if chosen else None,p,until): continue
            chosen=p
            if p.get("tier") is not None: tier=p["tier"]
        return chosen,tier
    def cutoff(self,unit,until=None):
        latest=0
        for p in self.records_of("plan",until):
            if str(unit) not in {str(v) for v in p.get("redo",[])}: continue
            if self.effective_plan(p["_id"]) is p:
                latest=max(latest,p["_id"]); continue
            for c in self.records_of("confirm",until):
                if c["_id"]>=p["_id"] and self.effective_plan(c["_id"]) is p:
                    latest=max(latest,p["_id"]); break
        return latest
    def session_for(self,unit,attempt):
        return next((s for s in self.sessions if s.unit==unit and s.attempt==attempt),None)

    def before(self,comment_id,exclude_comment_ids=None):
        exclude=frozenset(int(x) for x in exclude_comment_ids) if exclude_comment_ids else frozenset()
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
            self._history_cache[cache_key]=_Issue(
                self.ref,issue,self.owner,self._history_cache,write_log_entries=self._write_log_entries,
                allow_unlogged_duplicates=self._allow_unlogged_duplicates,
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
        self.end=None; self.stop=None; self.delivery=None; self.late_delivery=False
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
                self.late_delivery=_late_at(state,self,rec)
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

def _review_locked(state,unit,attempt,until=None):
    session=state.session_for(unit,attempt)
    if session and session.late_delivery: return None
    delivery_id=session.delivery["_id"] if session and session.delivery else None
    plan=state.effective_plan(delivery_id if delivery_id is not None and (until is None or delivery_id<=until) else until)
    limit=plan.get("review_limit") if plan else None
    for r in state.records_of("review",until):
        if _unit_attempt(r)!=(unit,attempt): continue
        try: round_no,limit_no=int(r.get("round",0)),int(limit)
        except (ValueError,TypeError): continue
        else:
            if limit_no>0 and (round_no>limit_no or (round_no==limit_no and
                    (r.get("pass") is not True or int(r.get("blocking") or 0)>0))):
                return r
    return None

def _policy(state,ruling_unit,until=None):
    typ,target=_trigger(state,ruling_unit)
    normal=["返工","放行","改计划","收尾（暂停）","收尾（放弃）"]
    if typ=="unknown": return {"超出授权"},["交搭档处理","收尾（暂停）","收尾（放弃）"],None
    if typ=="problem": return {"问题分诊","超出授权"},["修","不修","回需求规划","收尾（暂停）","收尾（放弃）"],target
    if typ=="merge":
        unit,attempt=_target_attempt(state,target)
        allowed={"超出授权"} if unit=="5" or _review_locked(state,unit,attempt,until) else {"返工","改计划","超出授权"}
        return allowed,["返工","改计划","收尾（暂停）","收尾（放弃）"],None
    if typ=="follow": return {"重开跟进","超出授权"},["重开跟进","停跟"],None
    if typ=="unit":
        unit,attempt=_target_attempt(state,target)
        allowed={"返工","放行","改计划","超出授权"}
        if unit=="5" or _review_locked(state,unit,attempt,until): allowed={"超出授权"}
        return allowed,normal,None
    return None,None,None

def _ruling_waive_evidence(state,session,until=None):
    unit,attempt=session.unit,session.attempt
    if _obsolete_delivery(state,session,until): return None
    for ruling in state.records_of("ruling",until):
        ru=str(ruling.get("stage") or ""); typ,target=_trigger(state,ru)
        if typ!="unit" or _target_attempt(state,target)!=(unit,attempt): continue
        if session.late_delivery and target is session.delivery: continue
        ruling_session=state.session_for(ru,int(ruling.get("attempt") or 0))
        if not ruling_session or ruling_session.end is not ruling or ruling_session.late_delivery: continue
        allowed,_,_=_policy(state,ru,ruling["_id"])
        if ruling.get("outcome")=="放行" and allowed and "放行" in allowed: return ruling
        for ask in state.records_of("ask",until):
            if str(ask.get("stage") or "")!=ru or ask.get("topic")!="待您裁决": continue
            confirm=state.confirm_for(ask["key"],until)
            if confirm and confirm.get("choice")=="放行": return confirm
    return None

def _completion_evidence(state,session,until=None):
    unit,attempt=session.unit,session.attempt
    if session.late_delivery or _obsolete_delivery(state,session,until): return None
    upper=until if until is not None else float("inf")
    if session.end and session.end["_id"]<=upper and session.end["kind"]=="receipt" and not session.late_delivery:
        r=session.end; evidence=r; good=r.get("status")=="完成"
        if r.get("status")=="待确认" and r.get("after_confirm")=="完成":
            for ask in state.records_of("ask",until):
                if any(_same_ref(x,r["key"],state.ref) for x in _refs(ask)) or _unit_attempt(ask)==(unit,attempt):
                    c=state.confirm_for(ask["key"],until)
                    if c and (c.get("decision")=="同意" or c.get("choice") in ask.get("options",[])):
                        good=True; evidence=c; break
        checks=r.get("checks",[]); wanted=session.brief.get("done_when",[]) or []
        ids={str(c.get("id")) for c in checks if isinstance(c,dict)} if isinstance(checks,list) else set()
        expected={str(x.get("id",f"C{i}")) if isinstance(x,dict) else f"C{i}" for i,x in enumerate(wanted,1)}
        good=good and isinstance(checks,list) and expected.issubset(ids) and all(isinstance(c,dict) and c.get("ok") is True for c in checks)
        if unit=="4":
            problems,_=_problem_snapshot(state,r["_id"])
            good=good and r.get("result")=="通过" and not _pending(problems)
        if unit.startswith("3.修-"):
            fixes=r.get("fixes"); problems=session.brief.get("problems",[]) or []
            pids={str(p.get("pid")) if isinstance(p,dict) else str(p) for p in problems}
            good=good and isinstance(fixes,dict) and pids.issubset(fixes) and "修好" in fixes.values()
        reviews=[x for x in state.records_of("review",r["_id"]) if _unit_attempt(x)==(unit,attempt)]
        if reviews and (reviews[-1].get("pass") is not True or int(reviews[-1].get("blocking") or 0)>0): good=False
        if _review_locked(state,unit,attempt,r["_id"]): good=False
        if good: return evidence
    waive=_ruling_waive_evidence(state,session,until)
    if waive: return waive
    if unit=="4":
        for ask in state.records_of("ask",until):
            if ask.get("topic")!="环境验证未过" or _unit_attempt(ask)!=(unit,attempt): continue
            c=state.confirm_for(ask["key"],until)
            if c and c.get("choice")=="放行": return c
    return None

def _nodes(unit):
    if unit=="1": return ["承接"]
    if unit=="2": return ["需求设计","测试期望"]
    if re.fullmatch(r"3\.\d+",unit) or unit.startswith("3.修-"): return ["合并进基线"]
    if unit=="5": return ["合并主分支"]
    return []

def _confirm_node(state,node,unit,attempt,evidence,until=None):
    plan=state.effective_plan(evidence["_id"])
    default="关" if node=="合并进基线" else "开"
    setting=(plan.get("confirm",{}) if plan else {}).get(node,default)
    allowed={"偏好"} if setting=="关" and node!="合并主分支" else {"用户","模拟用户"}
    for c in reversed(state.records_of("confirm",until)):
        if c["_id"]<evidence["_id"]: continue
        if c.get("by") not in allowed or (c.get("decision")!="同意" and c.get("choice") not in {"同意","通过"}): continue
        if _unit_attempt(c)!=(unit,attempt): continue
        matching=node in str(c.get("key","")) or c.get("topic")==node or c.get("node")==node
        if not matching:
            for ref in _refs(c):
                ask=state.record(ref)
                if ask and ask.get("topic")==node and _unit_attempt(ask)==(unit,attempt): matching=True
        if matching: return c
    return None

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

def _platform_merge(state,session,confirm,until=None):
    key=f"{session.unit}#{session.attempt}"
    if session.late_delivery: return False
    pr=state.issue.get("prs",{}).get(key)
    info=state.issue.get("merged_prs",{}).get(key)
    if not isinstance(pr,dict) or pr.get("state")!="merged" or pr.get("merged") is not True: return False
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
    cutoff=state.cutoff(unit,until)
    candidates=[s for s in state.sessions if s.unit==unit and s.brief["_id"]>cutoff and (until is None or s.brief["_id"]<=until)]
    return max(candidates,key=lambda s:s.attempt,default=None)

def _unit_done(state,unit,until=None):
    session=_latest_unit_session(state,unit,until)
    if not session: return False,"没有有效简报"
    evidence=_completion_evidence(state,session,until)
    if not evidence: return False,"没有有效完成依据"
    confirmations={}
    for node in _nodes(unit):
        limit=until
        if node=="合并进基线":
            info=state.issue.get("merged_prs",{}).get(f"{unit}#{session.attempt}")
            if isinstance(info,dict) and isinstance(info.get("after_comment_id"),int):
                limit=min(limit,info["after_comment_id"]) if limit is not None else info["after_comment_id"]
        c=_confirm_node(state,node,unit,session.attempt,evidence,limit)
        if not c: return False,f"缺少 {node} 确认"
        confirmations[node]=c
    if "合并进基线" in confirmations and not _platform_merge(state,session,confirmations["合并进基线"],until):
        return False,"平台上没有该次已确认 PR 的合并依据"
    if unit=="4":
        problems,_=_problem_snapshot(state,until)
        if _pending(problems): return False,"问题台账仍有待处理项"
        if any(s.role=="修复" and s.brief["_id"]>evidence["_id"] and
               _unit_done(state,s.unit,until)[0] for s in state.sessions
               if until is None or s.brief["_id"]<=until):
            return False,"新修复批次尚未复测"
    return True,""

def _finished_repairs_since(state,receipt):
    finished=[]
    for s in state.sessions:
        if s.role!="修复" or s.brief["_id"]<=receipt["_id"]: continue
        latest=max((other.attempt for other in state.sessions if other.unit==s.unit),default=0)
        if s.attempt!=latest: continue
        info=state.issue.get("merged_prs",{}).get(f"{s.unit}#{s.attempt}")
        if not isinstance(info,dict) or not isinstance(info.get("after_comment_id"),int): continue
        if info["after_comment_id"]<receipt["_id"]: continue
        if _unit_done(state,s.unit)[0]: finished.append(s)
    return finished

def _pending(problems):
    return {pid for pid,(triage,status) in problems.items()
            if status!="关闭" and ((triage=="修" and status=="待修") or triage in {"有争议","改设计"})}

def _problem_snapshot(state,until=None):
    """Fold problem changes and completed repair batches in platform order."""
    events=[]
    cutoff=state.cutoff("4",until)
    for r in state.records:
        if until is not None and r["_id"]>until: continue
        if r.get("by") in {"阶段","修复","裁决"}:
            unit,attempt=_unit_attempt(r)
            session=state.session_for(unit,attempt)
            if session and session.late_delivery: continue
        if r["kind"]=="problem" and r["_id"]>cutoff:
            events.append((r["_id"],"problem",r))
        elif r["kind"]=="ruling" and r.get("outcome")=="问题分诊":
            events.append((r["_id"],"triage",r))
        elif r["kind"]=="confirm" and r.get("choice") in {"修","不修","改为修"}:
            events.append((r["_id"],"answer",r))
    for s in state.sessions:
        if s.role!="修复" or not s.end or s.end.get("kind")!="receipt": continue
        info=state.issue.get("merged_prs",{}).get(f"{s.unit}#{s.attempt}")
        done,_=_unit_done(state,s.unit,until)
        if done and isinstance(info,dict) and isinstance(info.get("after_comment_id"),int):
            if until is not None and info["after_comment_id"]>until: continue
            events.append((info["after_comment_id"]+0.5,"fix",s.end))
    problems={}; changed=[]
    for when,kind,r in sorted(events,key=lambda x:x[0]):
        if kind=="problem":
            pid=r.get("pid")
            if pid:
                problems[pid]=(r.get("triage"),r.get("state")); changed.append(when)
        elif kind=="triage" and isinstance(r.get("triage"),dict):
            for pid,choice in r["triage"].items():
                if pid in problems and choice in {"修","不修","改设计"}:
                    problems[pid]=(choice,"待修" if choice=="修" else "关闭" if choice=="不修" else "待处理")
                    changed.append(when)
        elif kind=="answer":
            refs=list(_refs(r))
            key=str(r.get("key") or "")
            if key.startswith("confirm:"): refs.append(key[len("confirm:"):])
            asks=[state.record(ref) for ref in dict.fromkeys(ref for ref in refs if isinstance(ref,str))]
            for ask in asks:
                if not ask: continue
                ask_key=str(ask.get("key") or "")
                if ask_key.startswith("ask:改设计:"):
                    problem=state.record(ask_key[len("ask:改设计:"):])
                    typ="problem" if problem and problem.get("kind")=="problem" and problem["_id"]>cutoff else None
                    pid=problem.get("pid") if typ else None
                else:
                    typ,pid=_trigger(state,str(ask.get("stage") or ""))
                if typ=="problem" and pid in problems:
                    choice="修" if r.get("choice")=="改为修" else r.get("choice")
                    problems[pid]=(choice,"待修" if choice=="修" else "关闭"); changed.append(when)
        elif kind=="fix" and isinstance(r.get("fixes"),dict):
            for pid,outcome in r["fixes"].items():
                if pid in problems and outcome=="修好":
                    problems[pid]=(problems[pid][0],"已修"); changed.append(when)
    return problems,changed

def _repairable(state,until=None):
    problems,_=_problem_snapshot(state,until)
    result=set()
    for pid,(triage,status) in problems.items():
        if triage!="修" or status!="待修": continue
        streak=0
        fixes=[]
        for s in state.sessions:
            if s.role!="修复" or not s.delivery or s.late_delivery: continue
            info=state.issue.get("merged_prs",{}).get(f"{s.unit}#{s.attempt}")
            if not isinstance(info,dict) or not isinstance(info.get("after_comment_id"),int): continue
            if until is not None and info["after_comment_id"]>until: continue
            if not _unit_done(state,s.unit,until)[0]: continue
            value=s.delivery.get("fixes",{}).get(pid) if isinstance(s.delivery.get("fixes"),dict) else None
            if value is not None: fixes.append((info["after_comment_id"],value))
        for _,value in sorted(fixes): streak=0 if value=="修好" else streak+1
        if streak<2: result.add(pid)
    return result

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

def _design_state(state,until=None):
    designs=[]
    for d in state.records_of("design",until):
        unit,attempt=_unit_attempt(d)
        session=state.session_for(unit,attempt)
        if session and session.late_delivery: continue
        designs.append(d)
    if not designs: return [],{}
    plan=state.effective_plan(until)
    stages=[str(x.get("id")) for x in (plan or {}).get("stages",[]) if isinstance(x,dict)]
    cutoff=state.cutoff("2",until) if "2" in stages else 0
    baseline={}
    for c in state.records_of("confirm",until):
        if not _approved(c) or c["_id"]<=cutoff: continue
        text=" ".join(str(c.get(x) or "") for x in ("key","topic","node"))
        text+=" "+" ".join(str(x) for x in _refs(c))
        node=next((n for n in ("需求设计","测试期望","确认开工") if n in text),None)
        if not node or not _preference_allowed(state,c,node): continue
        stage,_=_unit_attempt(c)
        match=re.search(r"design:v(\d+)",text)
        if match:
            d=next((x for x in designs if x.get("key")=="design:v"+match.group(1) and x["_id"]<=c["_id"]),None)
        elif (node in {"需求设计","测试期望"} and stage=="2" and "2" in stages) or (node=="确认开工" and "2" not in stages):
            d=next((x for x in reversed(designs) if x["_id"]<=c["_id"]),None)
        else: continue
        if not d: continue
        nodes=("需求设计","测试期望") if node=="确认开工" else (node,)
        for n in nodes:
            baseline[n]=d.get("design_hash" if n=="需求设计" else "te_hash",d.get("hash"))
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

def _d1(state,until=None):
    if until is not None and until!=float("inf"):
        state=state.before(until+1)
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
    if _pending(_problem_snapshot(state)[0]): return False,"问题台账仍有待处理项"
    if _design_changes(state): return False,"新版设计尚未重新确认"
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
    if session and (session.late_delivery or _obsolete_delivery(state,session)): return True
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

def _check_closed_label(state,step):
    if any(_running(state,s) for s in state.sessions) or _orphan_host_sessions(state):
        _fail("I4",step,f"{state.ref} 会话尚未结束就打了 loop:已结束")
    closes=state.records_of("close")
    if not closes or state.issue.get("state")!="closed":
        _fail("I1",step,f"{state.ref} 已结束标签缺少有效收尾或 issue 未关闭")
    if closes[-1].get("result")=="完成":
        done,why=_d1(state,closes[-1]["_id"])
        if not done: _fail("I4",step,f"{state.ref} 提前按完成结束：{why}")
    plan=state.effective_plan()
    retro=(plan or {}).get("retro",(plan or {}).get("复盘"))
    labels=set(state.issue.get("labels",[]))
    if (retro in (True,"开","on") or labels & {"loop:待复盘","loop:采集分析复盘"}) and not _retro_finished(state):
        _fail("I4",step,f"{state.ref} 开启复盘但复盘未结束")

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

def _check_i1(states,out,step):
    actions,waiting=out.get("actions",[]),out.get("waiting",[])
    for w in waiting:
        if w.get("on") not in {"用户","搭档","会话","巡检"}: _fail("I1",step,f"等待对象无效: {w!r}")
        issue,ref=w.get("issue"),w.get("ref")
        if not isinstance(ref,str) or not _FQ.fullmatch(ref) or not ref.startswith(str(issue)+":"):
            _fail("I1",step,f"等待记录未限定到自己的需求: {w!r}")
        state=states.get(issue)
        if not state or not state.record(ref): _fail("I1",step,f"等待记录不存在: {ref!r}")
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
            if stage and state.cutoff(stage)>record["_id"]:
                _fail("I1",step,f"等待的提问已被 redo 截点作废: {ref}")
            if w.get("on")=="用户" and record.get("topic")=="合并进基线" and _merge_ask_stale(state,record):
                _fail("I1",step,f"等待的合并提问已因 PR 或 head 变化作废: {ref}")
        if w.get("on")=="会话" and record.get("kind")=="brief":
            session=next((s for s in state.sessions if s.key==record["key"]),None)
            if session and (not session.running or (session.delivered and not _stop_failure(state,session) and session.key not in getattr(state,"inflight_briefs",set()))):
                _fail("I1",step,f"仍在等待已交回或已结束的会话: {ref}")
            if session and _host_missing(state,session) and not _stop_failure(state,session):
                _fail("I1",step,f"{ref} 宿主无运行中会话，应等待巡检核实")
    for issue,state in states.items():
        if "loop:已结束" in state.issue.get("labels",[]):
            _check_closed_label(state,step)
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
            if previous not in old_stages or _unit_done(state,previous,session.brief["_id"])[0]:
                return "前置阶段未完成，当前阶段已变化"
    if state.cutoff(session.unit)>session.brief["_id"]: return "redo 截点作废"
    if session.role=="修复":
        cutoff=state.cutoff("4"); problems=session.brief.get("problems",[]) or []
        pids={str(p.get("pid")) if isinstance(p,dict) else str(p) for p in problems}
        if cutoff and any(r.get("pid") in pids and r["_id"]<cutoff for r in state.records_of("problem")):
            return "修复批次的问题被 redo 截点作废"
    if session.role=="裁决":
        target_key=session.unit[len("裁决:"):]
        target=state.record(target_key)
        if not target:
            base,sep,pid=target_key.rpartition(":")
            if sep and _valid_pid(pid): target=state.record(base)
        if isinstance(target,dict):
            if target.get("kind")=="problem" and state.cutoff("4")>target["_id"]:
                return "裁决的问题被 redo 截点作废"
            unit,_=_target_attempt(state,target)
            if unit and state.cutoff(unit)>target["_id"]: return "裁决触发记录被 redo 截点作废"
            if unit and _unit_role(unit)=="阶段" and plan:
                ids={str(x.get("id")) for x in plan.get("stages",[]) if isinstance(x,dict)}
                if unit not in ids: return "裁决所涉阶段已从路线删除"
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
                if why=="已交回须结束" and s.key in getattr(state,"inflight_briefs",set()):
                    why=""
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

def _unit_rulings(state,unit):
    result=[]
    for rec in state.records_of("ruling"):
        ruling_unit=str(rec.get("stage") or "")
        typ,target=_trigger(state,ruling_unit)
        session=state.session_for(ruling_unit,int(rec.get("attempt") or 0))
        if (typ in {"unit","follow"} and _target_attempt(state,target)[0]==unit and
                session and session.end is rec and not session.late_delivery):
            result.append(rec)
    return result

def _check_lost_recovery(states,out,step):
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
            if not lost or session.brief["_id"]<=state.cutoff(session.unit): continue
            if any(s.unit==session.unit and s.attempt>session.attempt for s in state.sessions): continue
            if _exit_reason(state,session) in {"单元已从有效路线删除","redo 截点作废",
               "修复批次的问题被 redo 截点作废","裁决的问题被 redo 截点作废",
               "裁决触发记录被 redo 截点作废","裁决所涉阶段已从路线删除","已有完成依据"}: continue
            rulings=_unit_rulings(state,session.unit)
            if any(r["_id"]>lost["_id"] for r in rulings): continue
            if session.role in _MAIN and any(_running(state,s) and s.role in _MAIN for s in state.sessions): continue
            previous=state.session_for(session.unit,session.attempt-1)
            previous_lost=_lost_report(state,previous) if previous else None
            consecutive=bool(previous_lost and previous.brief["_id"]>state.cutoff(session.unit) and
                             not any(previous_lost["_id"]<r["_id"]<lost["_id"] for r in rulings))
            if consecutive and session.role=="跟进" and any(
                    _running(state,s) and s.role in _MAIN for s in state.sessions):
                continue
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
            if state.cutoff(session.unit)>session.brief["_id"]: continue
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

def _check_i2(states,out,step):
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
                if session and merge_action and _obsolete_delivery(state,session):
                    _fail("I2",step,f"{ref}:{session.key} 的设计已变更，旧尝试不能确认或合并")
        if action.get("type")=="记收尾" and action.get("result")=="完成":
            done,why=_d1(state)
            if not done: _fail("I2",step,f"{ref} 要按完成收尾，但{why}")
            _check_realtime_h6_for_complete_close(ref,state.host_sessions,step)
            continue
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
            expected=_repairable(state)
            if expected and _problem_ids(action.get("problems"))!=expected:
                _fail("I7",step,f"{ref} 修复批次必须打包全部待修问题 {sorted(expected)}")
            receipts=[r for r in state.records_of("receipt") if _unit_attempt(r)[0]=="4" and r["_id"]>state.cutoff("4")]
            if receipts and receipts[-1].get("result")=="有问题" and _finished_repairs_since(state,receipts[-1]):
                _fail("D7",step,f"{ref} 修复批次已做完，应先复测再开下一批")
        if action.get("type")!="开会话" or _unit_role(unit)!="阶段": continue
        if unit not in stages: _fail("I2",step,f"{ref} 的 {unit} 不在有效路线中")
        if unit=="5" and _pending(_problem_snapshot(state)[0]):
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
            receipts=[r for r in state.records_of("receipt") if _unit_attempt(r)[0]=="4" and r["_id"]>state.cutoff("4")]
            if receipts and receipts[-1].get("result")=="有问题":
                last=receipts[-1]
                for s in state.sessions:
                    if s.role!="修复" or not s.end or s.end["_id"]<=last["_id"]: continue
                    key=f"{s.unit}#{s.attempt}"
                    if key in state.issue.get("merged_prs",{}):
                        done,why=_unit_done(state,s.unit)
                        if not done: _fail("I2",step,f"{ref} 复测前修复批次 {key} {why}")
                problems,changes=_problem_snapshot(state)
                pending=[pid for pid,(triage,status) in problems.items()
                         if status not in {"已修","已复测","关闭"} and triage in {"修","有争议","改设计"}]
                finished=_finished_repairs_since(state,last)
                if pending and not finished: _fail("D6",step,f"{ref} 尚有未处理问题，不能复测: {pending}")
                if not finished and not any(change>last["_id"] for change in changes):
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
        receipts=[r for r in state.records_of("receipt") if _unit_attempt(r)[0]=="4" and r["_id"]>state.cutoff("4")]
        if receipts and receipts[-1].get("result")=="有问题" and not state.records_of("close"):
            if _finished_repairs_since(state,receipts[-1]):
                _fail("D7",step,f"{state.ref} 修复批次已做完，应先复测")
            problems,_=_problem_snapshot(state)
            pending=[pid for pid,(triage,status) in problems.items()
                     if status not in {"已修","已复测","关闭"} and triage in {"修","有争议","改设计"}]
            if pending:
                _fail("D6",step,f"{state.ref} 已知未处理问题，应走分诊或批量修: {pending}")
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

def _load_config(store,config):
    if config is not None: return config
    path=getattr(store,"path",None)
    if path is not None:
        config_path=Path(path).parent/".loop-config.json"
        if config_path.is_file(): return json.loads(config_path.read_text(encoding="utf-8"))
    return {}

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
        if rec.get("kind")=="stopped" and rec_unit in relevant and rec["_id"]>state.cutoff(rec_unit):
            add(rec)
        if rec.get("kind")!="confirm": continue
        is_gate=gate_name and (rec.get("topic")==gate_name or rec.get("node")==gate_name or any(
            (state.record(ref) or {}).get("topic")==gate_name for ref in _refs(rec)))
        if ((rec_unit in relevant and rec["_id"]>state.cutoff(rec_unit)) or is_gate) and (
                _approved(rec) or rec.get("choice") in {"返工","按原计划返工","改计划","继续","回需求规划"} or
                rec.get("decision")=="拒绝"):
            add(rec)
    for key,info in state.issue.get("merged_prs",{}).items():
        match=_UNIT_ATTEMPT.fullmatch(str(key))
        if (match and match.group(1) in relevant and isinstance(info,dict) and
                isinstance(info.get("after_comment_id"),int) and not isinstance(info["after_comment_id"],bool) and
                info["after_comment_id"]>state.cutoff(match.group(1))):
            ids.append(info["after_comment_id"])
    return max(ids,default=0),state.ref

def _other_ready_candidate(state,pool):
    """Infer an unambiguous pending open without importing the scheduler."""
    if state.issue.get("state")!="open" or "loop:已结束" in state.issue.get("labels",[]) or state.corrupt:
        return None
    if any(_reconcile_mismatch(state)): return None
    if _orphan_host_sessions(state) or any(s.stop and _host_running(state,s) for s in state.sessions): return None
    if any(_running(state,s) and (s.role=="跟进")==(pool=="follow") for s in state.sessions): return None
    runs=state.records_of("run")
    if runs and runs[-1].get("state")=="off" and not state.records_of("close"): return None
    if pool=="follow":
        if state.records_of("close"): return None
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
    plan=state.effective_plan()
    if not runs or runs[-1].get("state")!="on" or not plan: return None
    stages=[str(s.get("id")) for s in plan.get("stages",[]) if isinstance(s,dict)]
    unit=None; trigger=None; problems=None
    if state.records_of("close"):
        if plan.get("retro",plan.get("复盘")) not in (True,"开","on") or any(s.unit=="6" for s in state.sessions):
            return None
        unit="6"
    for session in reversed(state.sessions):
        if unit is not None: break
        if (not session.stop or session.role=="裁决" or session.brief["_id"]<=state.cutoff(session.unit) or
                any(s.unit==session.unit and s.attempt>session.attempt for s in state.sessions)):
            continue
        lost=_lost_report(state,session)
        previous=state.session_for(session.unit,session.attempt-1)
        previous_lost=_lost_report(state,previous) if previous else None
        rulings=_unit_rulings(state,session.unit)
        consecutive=bool(lost and previous_lost and previous.brief["_id"]>state.cutoff(session.unit) and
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
                delivery.get("status")=="卡住" and session.brief["_id"]>state.cutoff(session.unit) and
                not any(s.unit==session.unit and s.attempt>session.attempt for s in state.sessions)):
            ruling="裁决:"+delivery["key"]
            if not any(s.unit==ruling for s in state.sessions):
                unit,trigger=ruling,delivery; break
    if unit is None:
        repairable=_repairable(state)
        pending,_=_problem_snapshot(state)
        verification=[s for s in state.sessions if s.unit in {"4","5"} and s.stop and s.delivery]
        unresolved_fix=any(s.role=="修复" and not _unit_done(state,s.unit)[0] for s in state.sessions)
        if (repairable and verification and not unresolved_fix and
                all(pid in repairable for pid in _pending(pending))):
            numbers=[int(m.group(1)) for s in state.sessions if (m:=re.fullmatch(r"3\.修-B(\d+)",s.unit))]
            unit=f"3.修-B{max(numbers,default=0)+1}"; problems=sorted(repairable)
            trigger=next((r for r in reversed(state.records_of("problem")) if r.get("pid") in repairable),None)
    if unit is None:
        unit=next((u for u in stages if not _unit_done(state,u)[0]),None)
    if not unit: return None
    for ask in state.records_of("ask"):
        ask_unit,_=_unit_attempt(ask)
        if ask_unit and ask["_id"]<=state.cutoff(ask_unit): continue
        if not state.confirm_for(ask["key"]) and (not ask_unit or ask_unit==unit or ask_unit.startswith("裁决:")):
            return None
    prior=[s for s in state.sessions if s.unit==unit and s.brief["_id"]>state.cutoff(unit)]
    attempt=1
    if prior:
        latest=max(prior,key=lambda s:s.attempt)
        if not latest.stop: return None
        retry=any(p.get("finding") in {"失联","上下文过长"} and
                  _same_ref(p.get("target"),latest.key,state.ref) and p["_id"]>latest.brief["_id"]
                  for p in state.records_of("patrol"))
        retry=retry or any(c["_id"]>latest.brief["_id"] and _unit_attempt(c)==(unit,latest.attempt) and
                           (c.get("decision")=="拒绝" or c.get("choice") in {"返工","按原计划返工","继续"})
                           for c in state.records_of("confirm"))
        retry=retry or ((not latest.delivered or latest.late_delivery) and _stopped_for_reconciliation(state,latest))
        if not retry: return None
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

def _check_capacity(states,out,config,step,issue_filter=None):
    counts={"main":0,"follow":0}
    for state in states.values():
        for s in state.sessions:
            if _running(state,s): counts["follow" if s.role=="跟进" else "main"]+=1
        for _,role in _orphan_host_sessions(state): counts["follow" if role=="跟进" else "main"]+=1
    opens={name:[a for a in out.get("actions",[]) if a.get("type")=="开会话" and _pool(a)==name]
           for name in ("main","follow")}
    for w in out.get("waiting",[]):
        if w.get("why")!="等名额": continue
        name=_pool(w)
        limit=config.get("max_follow_sessions" if name=="follow" else "max_mainline_sessions")
        occupied=counts[name]+len(opens[name])
        if isinstance(issue_filter,str) and issue_filter and w.get("issue") in states:
            waiting_order=_ready_sequence(states[w["issue"]],w)
            for ref,state in states.items():
                if ref==w.get("issue"): continue
                candidate=_other_ready_candidate(state,name)
                if candidate and _ready_sequence(state,candidate)<waiting_order:
                    occupied+=1
        if not isinstance(limit,int) or isinstance(limit,bool) or limit<=0 or occupied<limit:
            _fail("I1",step,f"{w.get('issue')} 尚未达到会话上限，不能等待名额")
        if issue_filter is None and w.get("issue") in states:
            waiting_order=_ready_sequence(states[w["issue"]],w)
            for action in opens[name]:
                state=states.get(_action_issue(action))
                if state and _ready_sequence(state,action)>waiting_order:
                    _fail("I1",step,f"{state.ref} 晚于 {w.get('issue')} 就绪，却先占用会话名额")
    for name,key in (("main","max_mainline_sessions"),("follow","max_follow_sessions")):
        limit=config.get(key)
        if limit is None: continue
        if not isinstance(limit,int) or isinstance(limit,bool) or limit<=0:
            _fail("I1",step,f"{key} 必须为正整数")
        if opens[name] and counts[name]+len(opens[name])>limit:
            _fail("I1",step,f"开会话动作将超过 {key}={limit}")

def check_after_next(store,home,owner,issue_filter,next_out,step="",*,config=None,
                     write_log_entries=None,disk_intents=None,now=None):
    cfg=_load_config(store,config)
    intents=_load_disk_intents(home) if disk_intents is None else disk_intents
    entries=_write_log_entries(home) if write_log_entries is None else write_log_entries
    all_states={}
    for ref,issue in _issues(store,owner):
        inflight_cids,inflight_briefs,_,tampered_cids=_evaluate_trusted_inflight_with_tamper(
            ref,issue,owner,intents,cfg,now,write_log_entries=entries,allow_unlogged_duplicates=True,
        )
        inflight_cids.update(_write_log_inflight_cids(ref,issue,owner,entries))
        st=_Issue(ref,issue,owner,inflight_cids=inflight_cids,write_log_entries=entries,allow_unlogged_duplicates=True)
        st.inflight_briefs=inflight_briefs
        for bad_cid in sorted(tampered_cids):
            if bad_cid not in st.corrupt:
                st.corrupt.append(bad_cid)
        all_states[ref]=st
    wanted={ref for ref,_ in _issues(store,owner,issue_filter)}
    states={ref:state for ref,state in all_states.items() if ref in wanted}
    host_sessions=_host_sessions(store)
    for state in all_states.values():
        state.host_sessions=host_sessions; state.has_host_sessions=_has_host_sessions(store)
    _check_capacity(all_states,next_out,cfg,step,issue_filter)
    for state in states.values():
        for brief in state.briefs:
            if "workdir" in brief:
                unit,attempt=_unit_attempt(brief)
                _check_workdirs(home,brief["workdir"],state.ref,unit,attempt,step)
    role_map={"阶段":"stage","修复":"fix","裁决":"ruling","跟进":"follow","复盘":"retro"}
    models_cfg=cfg.get("models") if isinstance(cfg,dict) else None
    for action in next_out.get("actions",[]):
        if action.get("type")!="开会话": continue
        if re.fullmatch(r"default-(?:stage|fix|ruling|follow|retro)-model",str(action.get("model") or "")):
            _fail("I5",step,"未配置模型时不能使用假占位模型")
        unit=str(action.get("unit") or action.get("stage") or "")
        if not _valid_unit(unit): _fail("I5",step,f"非法逻辑单元 ID: {unit!r}")
        if isinstance(models_cfg,dict):
            role=action.get("session") or _unit_role(unit)
            role_key=role_map.get(role)
            raw_model=models_cfg.get(role_key) if role_key else None
            expected_model=raw_model.strip() if isinstance(raw_model,str) and raw_model.strip() else None
            if action.get("model")!=expected_model:
                _fail("I5",step,f"开会话角色 {role!r} 的 model 应为 {expected_model!r}，实际为 {action.get('model')!r}")
        branch=action.get("branch")
        if branch is not None and branch != "":
            state=states.get(_action_issue(action))
            if state: _check_branch(state,unit,branch,step)
        if "workdir" in action:
            match=_UNIT_ATTEMPT.search(str(action.get("key") or ""))
            attempt=action.get("attempt") or (int(match.group(2)) if match else None)
            _check_workdirs(home,action["workdir"],_action_issue(action),unit,attempt,step)
    _check_i6_next(states,next_out,step); _check_i8(states,next_out,step); _check_i1(states,next_out,step)
    _check_i4(states,next_out,step); _check_scan_scope(states,next_out,step)
    _check_lost_recovery(states,next_out,step); _check_late_recovery(states,next_out,step); _check_i2(states,next_out,step)
    _check_known_exits(states,next_out,step)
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
_CLI_VALUE_OPTIONS = {
    "--action", "--approval", "--ask", "--at-stage", "--attempt", "--body", "--body-file", "--brief",
    "--cap", "--capabilities", "--chat-id", "--comment", "--companion-out", "--design-file",
    "--detail-link", "--evidence", "--expected-cursor", "--expected-git-cursor", "--expected-sha256", "--file", "--finalized",
    "--format", "--group", "--idempotency-key", "--issue", "--key", "--loop-repo", "--max-chars", "--obs-id",
    "--observed-at", "--origin", "--out", "--out-body", "--out-companion", "--out-dir",
    "--plan", "--question", "--reason", "--record-finding", "--redact-config", "--refs",
    "--repo", "--repo-dir", "--repos", "--result", "--save-poll-cursor", "--scenario",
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

def _darwin_disk_case(path):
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

def _valid_branch(branch):
    if not isinstance(branch, str) or not branch: return False
    if (re.search(r'[\x00-\x20\x7f~^:?*\[\\]', branch) or ".." in branch or "@{" in branch or
        branch == "@" or branch.startswith("/") or branch.endswith(("/", ".")) or "//" in branch):
        return False
    return not any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))


def _repo_from_dir(name):
    parts = name.split("+")
    return "/".join(parts) if len(parts) >= 2 and all(parts) else None


def _record_state(store, owner, record, argv, *, write_log_entries=None):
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
    for ref, issue in _issues(store, owner, issue_ref):
        if issue_ref and ref != issue_ref:
            continue
        state = _Issue(ref, issue, owner, write_log_entries=write_log_entries)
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

def _parse_iso_datetime(value):
    if isinstance(value,datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    if not isinstance(value,str) or not value.strip():
        return None
    raw=value.strip()
    if raw.endswith("Z"):
        raw=raw[:-1]+"+00:00"
    try:
        dt=datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt=dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)

def _load_disk_intents(home):
    normalized=_normalized_path(home)
    if not normalized or (normalized[0]=="windows")!=(os.name=="nt"):
        return []
    intents_dir=Path(normalized[1])/"receipt-intents"
    if not intents_dir.is_dir():
        return []
    intents=[]
    for path in sorted(intents_dir.glob("*.json")):
        try:
            data=json.loads(path.read_text(encoding="utf-8"))
        except (OSError,ValueError,TypeError):
            continue
        if isinstance(data,dict):
            intents.append(data)
    return intents

def _normalize_intents(intents_arg):
    if not intents_arg:
        return []
    if isinstance(intents_arg,dict):
        return [v for v in intents_arg.values() if isinstance(v,dict)]
    if isinstance(intents_arg,list):
        return [v for v in intents_arg if isinstance(v,dict)]
    return []

def _matching_intent_in(intents,issue_ref,unit,attempt):
    fq=f"{issue_ref}:brief:{unit}#{attempt}"
    matched=[]
    for intent in intents:
        if not isinstance(intent,dict):
            continue
        if intent.get("aborted_by_stop_trigger") is True:
            continue
        if (intent.get("issue")==issue_ref and str(intent.get("unit") or "")==unit and
                intent.get("attempt")==attempt and intent.get("fq_brief")==fq):
            matched.append(intent)
    return matched

def _is_valid_inflight_intent(intent,issue_ref,issue_dict,owner,config=None,now=None,*,
                             write_log_entries=None,allow_unlogged_duplicates=False):
    if not isinstance(intent,dict) or intent.get("issue")!=issue_ref:
        return False
    if intent.get("aborted_by_stop_trigger") is True:
        return False
    unit=str(intent.get("unit") or "")
    closed=issue_dict.get("state")=="closed"
    if closed and (unit!="6" or "loop:已结束" in issue_dict.get("labels",[])):
        return False
    attempt=intent.get("attempt")
    if not unit or not isinstance(attempt,int) or isinstance(attempt,bool) or attempt<1:
        return False
    if intent.get("fq_brief")!=f"{issue_ref}:brief:{unit}#{attempt}":
        return False
    pre_max=intent.get("pre_write_max_comment_id")
    if not isinstance(pre_max,int) or isinstance(pre_max,bool) or pre_max<0:
        return False
    planned_keys=intent.get("planned_keys")
    planned_hashes=intent.get("planned_semantic_hashes")
    items=intent.get("items")
    if (not isinstance(planned_keys,list) or not planned_keys or
            any(not isinstance(k,str) or not k for k in planned_keys)):
        return False
    if (not isinstance(planned_hashes,dict) or not set(planned_keys).issubset(planned_hashes.keys()) or
            any(not isinstance(planned_hashes[k],str) or not planned_hashes[k].strip() for k in planned_keys)):
        return False
    if not isinstance(items,dict):
        return False
    created_dt=_parse_iso_datetime(intent.get("created_at"))
    if created_dt is None:
        return False
    now_dt=datetime.now(timezone.utc) if now is None else _parse_iso_datetime(now)
    if now_dt is None:
        raise ValueError("now must be an ISO 8601 timestamp or datetime")
    ttl=(config or {}).get("receipt_resume_grace_seconds",300)
    try:
        ttl_s=float(ttl)
    except (TypeError,ValueError):
        return False
    age=(now_dt-created_dt).total_seconds()
    if age>ttl_s or age<-60.0:
        return False
    stopped_key=f"stopped:brief:{unit}#{attempt}"
    for c in issue_dict.get("comments",[]):
        if c.get("author")!=owner:
            continue
        rec=_parse_comment_record_dict(c)
        if rec and rec.get("key")==stopped_key and rec.get("kind")=="stopped":
            return False
    if closed:
        state=_Issue(
            issue_ref,issue_dict,owner,write_log_entries=write_log_entries,
            allow_unlogged_duplicates=allow_unlogged_duplicates,
        )
        if not state.records_of("close") or _retro_finished(state):
            return False
    return True

def _evaluate_trusted_inflight_with_tamper(issue_ref,issue_dict,owner,intents,config=None,now=None,*,
                                          check_clean_base=True,write_log_entries=None,allow_unlogged_duplicates=False):
    inflight_cids=set()
    inflight_briefs=set()
    reconcile_cids=set()
    tampered_cids=set()
    raw_comments_by_cid={}
    voids=set()
    for c in issue_dict.get("comments",[]):
        cid=c.get("id")
        if cid is not None and not isinstance(cid,bool):
            try:
                raw_comments_by_cid[int(cid)]=c
            except (ValueError,TypeError):
                pass
        if c.get("author")==owner:
            parsed=_parse_comment_record_dict(c)
            if parsed and parsed.get("kind")=="void" and parsed.get("by")=="搭档" and parsed.get("comment") is not None:
                voids.add(str(parsed["comment"]))
    issue_log_entries=[e for e in (write_log_entries or []) if _log_issue(e)==issue_ref]
    for intent in intents:
        if not isinstance(intent,dict) or intent.get("issue")!=issue_ref:
            continue
        if intent.get("aborted_by_stop_trigger") is True:
            continue
        unit=str(intent.get("unit") or "")
        attempt=intent.get("attempt")
        pre_max=intent.get("pre_write_max_comment_id")
        planned_keys=intent.get("planned_keys")
        planned_hashes=intent.get("planned_semantic_hashes")
        items=intent.get("items")
        if (not unit or not isinstance(attempt,int) or isinstance(attempt,bool) or attempt<1 or
                intent.get("fq_brief")!=f"{issue_ref}:brief:{unit}#{attempt}" or
                not isinstance(pre_max,int) or isinstance(pre_max,bool) or pre_max<0 or
                not isinstance(planned_keys,list) or not planned_keys or
                any(not isinstance(k,str) or not k for k in planned_keys) or
                not isinstance(planned_hashes,dict) or not set(planned_keys).issubset(planned_hashes.keys()) or
                any(not isinstance(planned_hashes[k],str) or not planned_hashes[k].strip() for k in planned_keys) or
                not isinstance(items,dict)):
            continue
        planned_key_set=set(planned_keys)
        brief_key=f"brief:{unit}#{attempt}"
        fq_brief=f"{issue_ref}:{brief_key}"
        bound_targets=[]
        for k in planned_keys:
            item=items.get(k)
            if isinstance(item,dict) and item.get("comment_id") is not None and not isinstance(item.get("comment_id"),bool):
                try:
                    bound_targets.append((k,int(item["comment_id"]),None))
                except (ValueError,TypeError):
                    pass
        for e in issue_log_entries:
            e_cid=e.get("comment_id")
            if e_cid is None or isinstance(e_cid,bool):
                continue
            ekey=e.get("key")
            if ekey in planned_key_set or e.get("brief_key")==fq_brief:
                try:
                    bound_targets.append((ekey,int(e_cid),_entry_digest(e)))
                except (ValueError,TypeError):
                    pass
        intent_tampered=False
        for expected_key,expected_cid,expected_digest in bound_targets:
            if str(expected_cid) in voids:
                continue
            raw_c=raw_comments_by_cid.get(expected_cid)
            if raw_c is None:
                continue
            if expected_cid<=pre_max:
                intent_tampered=True
                continue
            if raw_c.get("author")!=owner:
                intent_tampered=True
                tampered_cids.add(expected_cid)
                continue
            rec=_parse_comment_record_dict(raw_c)
            key=rec.get("key") if rec else None
            if (not rec or key not in planned_key_set or
                    (expected_key in planned_key_set and key!=expected_key) or
                    _unit_attempt(rec)!=(unit,attempt) or
                    (rec.get("kind") in {"design","review","problem"} and not any(_same_ref(ref,brief_key,issue_ref) for ref in _refs(rec)))):
                intent_tampered=True
                tampered_cids.add(expected_cid)
                continue
            if expected_digest:
                body=raw_c.get("body")
                if not isinstance(body,str) or hashlib.sha256(body.encode("utf-8")).hexdigest()!=expected_digest:
                    intent_tampered=True
                    tampered_cids.add(expected_cid)
                    continue
            actual_sem=_comment_semantic_hash(raw_c)
            if not actual_sem or actual_sem!=planned_hashes.get(key):
                intent_tampered=True
                tampered_cids.add(expected_cid)
                continue
        if intent_tampered:
            continue
        if not _is_valid_inflight_intent(
            intent,issue_ref,issue_dict,owner,config,now,write_log_entries=write_log_entries,
            allow_unlogged_duplicates=allow_unlogged_duplicates,
        ):
            continue
        has_pending_item=any(
            isinstance(items.get(k),dict) and items[k].get("state") in {"unsent","not_delivered","delivery_unknown","landed_unlogged"}
            for k in planned_keys
        )
        if not has_pending_item:
            continue
        candidate_partial_cids=set()
        candidate_all_cids=set()
        candidate_reconcile_cids=set()
        bundle_all_cids=set()
        comments_by_cid={}
        tampered=False
        for c in issue_dict.get("comments",[]):
            cid=c.get("id")
            if not isinstance(cid,int) or cid<=pre_max or c.get("author")!=owner:
                continue
            comments_by_cid[cid]=c
            rec=_parse_comment_record_dict(c)
            if not rec:
                continue
            key=rec.get("key")
            if key not in planned_key_set or _unit_attempt(rec)!=(unit,attempt):
                continue
            if rec.get("kind") in {"design","review","problem"} and not any(_same_ref(ref,brief_key,issue_ref) for ref in _refs(rec)):
                continue
            actual_sem=_comment_semantic_hash(c)
            if not actual_sem or actual_sem!=planned_hashes.get(key):
                tampered=True
                tampered_cids.add(cid)
                break
            bundle_all_cids.add(cid)
            item=items.get(key)
            if not isinstance(item,dict):
                continue
            istate=item.get("state")
            if istate not in {"delivery_unknown","landed_unlogged","committed"}:
                continue
            if istate in {"landed_unlogged","committed"} and item.get("comment_id") is not None and item.get("comment_id")!=cid:
                continue
            if rec.get("kind") in {"design","review","problem"}:
                candidate_partial_cids.add(cid)
            candidate_all_cids.add(cid)
            if istate in {"delivery_unknown","landed_unlogged"}:
                candidate_reconcile_cids.add(str(cid))
        if not tampered:
            for k in planned_keys:
                item=items.get(k)
                if isinstance(item,dict) and item.get("comment_id") is not None:
                    expected_cid=item["comment_id"]
                    if expected_cid in comments_by_cid and expected_cid not in bundle_all_cids:
                        tampered=True
                        tampered_cids.add(expected_cid)
                        break
        if tampered:
            continue
        if check_clean_base and (candidate_all_cids or has_pending_item):
            base_state=_Issue(
                issue_ref,issue_dict,owner,exclude_comment_ids=bundle_all_cids,write_log_entries=write_log_entries,
                allow_unlogged_duplicates=allow_unlogged_duplicates,
            )
            if base_state.corrupt:
                continue
            sess=base_state.session_for(unit,attempt)
            if not sess or _exit_reason(base_state,sess):
                continue
        inflight_cids.update(candidate_partial_cids)
        inflight_briefs.add(brief_key)
        reconcile_cids.update(candidate_reconcile_cids)
    return inflight_cids,inflight_briefs,reconcile_cids,tampered_cids

def _evaluate_trusted_inflight(issue_ref,issue_dict,owner,intents,config=None,now=None,*,check_clean_base=True,write_log_entries=None):
    inflight_cids,inflight_briefs,reconcile_cids,_=_evaluate_trusted_inflight_with_tamper(
        issue_ref,issue_dict,owner,intents,config,now,check_clean_base=check_clean_base,write_log_entries=write_log_entries
    )
    return inflight_cids,inflight_briefs,reconcile_cids

def _trusted_inflight_info(issue_ref,issue_dict,owner,intents,config=None,now=None,*,check_clean_base=True,write_log_entries=None):
    inflight_cids,inflight_briefs,_=_evaluate_trusted_inflight(
        issue_ref,issue_dict,owner,intents,config,now,check_clean_base=check_clean_base,write_log_entries=write_log_entries
    )
    return inflight_cids,inflight_briefs

def _trusted_inflight_reconcile_cids(state,intents,config=None,now=None):
    _,_,reconcile_cids=_evaluate_trusted_inflight(
        state.ref,state.issue,state.owner,intents,config,now,check_clean_base=True,write_log_entries=state._write_log_entries
    )
    return reconcile_cids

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
    return _is_verified_duplicate_comment(state.ref,state.issue,entries,cid_str,comments,voids)

def _verify_duplicate_deliveries(state,entries,unit,attempt,step):
    comments={str(c.get("id")):c for c in state.issue.get("comments",[]) if c.get("id") is not None}
    for key,obs in state.observed.items():
        if len(obs)<=1:
            continue
        if not any(r.get("by") in _UNIT_ROLES and _unit_attempt(r)==(unit,attempt) for r in obs):
            continue
        issue_entries=[e for e in entries if _log_issue(e)==state.ref and e.get("key")==key]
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

def _receipt_recovery_logs_allowed(state,session,delivery,pre_matched,log_delta,entries,comments):
    keys={delivery["key"]}
    if log_delta:
        if session.stop is not None or not isinstance(log_delta,list):
            return False
        voids=_effective_voids(state.raw_records)
        for entry in log_delta:
            if not isinstance(entry,dict) or _log_issue(entry)!=state.ref:
                return False
            cid=str(entry.get("comment_id"))
            comment=comments.get(cid)
            if (not re.fullmatch(r"[1-9][0-9]*",cid) or cid in voids or not comment or
                    comment.get("author")!=state.owner or not isinstance(comment.get("body"),str)):
                return False
            if _entry_digest(entry)!=hashlib.sha256(comment["body"].encode("utf-8")).hexdigest():
                return False
            rec=_parse_comment_record_dict(comment)
            if not rec or not isinstance(rec.get("key"),str) or not rec["key"] or _unit_attempt(rec)!=(session.unit,session.attempt):
                return False
            if (any(field in entry and entry[field]!=rec.get(field) for field in ("key","kind")) or
                    ("author" in entry and entry["author"]!=state.owner) or
                    ("brief_key" in entry and not _same_ref(entry["brief_key"],session.key,state.ref))):
                return False
            if entry.get("duplicate_delivery") is True:
                primary_entries=[e for e in entries if e.get("duplicate_delivery") is not True]
                if not _is_verified_duplicate_comment(state.ref,state.issue,[*primary_entries,entry],cid,comments,voids,owner=state.owner):
                    return False
            keys.add(rec["key"])
    return any(isinstance(m.get("planned_keys"),list) and all(key in m["planned_keys"] for key in keys)
               for m in pre_matched)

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

def _check_i5(store, home, owner, argv, cwd, result, records, step, *, write_log_entries=None,disk_intents=None):
    command, rest = _extract_subcmd(argv)
    record_kind = _cli_action_and_flags(rest)[0] if command == "record" else None
    pr_action = _cli_action_and_flags(rest)[0] if command == "pr" else None
    for arg in argv:
        if isinstance(arg, str) and (arg.split("=", 1)[0] in {"--cwd", "--author", "--by"}):
            _fail("I5", step, f"被接受的写命令含禁止的身份或目录参数: {arg}")
    if isinstance(result, dict) and result.get("loop_cwd_used"):
        _fail("I5", step, "写命令使用 LOOP_CWD 推断身份")
    # Presence in an environment is not proof the program used it.  When it
    # changes the resulting role, the actual-cwd/record checks below catch it;
    # otherwise the caller needs to report loop_cwd_used in the result.
    context = _path_context(home, cwd)
    if context is None:
        _fail("I5", step, f"实际工作目录不在合法的 Loop 角色或单元目录: {cwd}")
    role = context["role"]
    if command == "pr" and "unit" not in context:
        _fail("I5", step, f"{role} 会话不能执行该写命令: pr")
    entries=_write_log_entries(home) if write_log_entries is None else write_log_entries
    partner_rejection_batch=False
    if (role=="搭档" and record_kind=="confirm" and bool(argv) and
            Path(str(argv[0])).name=="loop" and len(records)>1 and
            not any(isinstance(arg,str) and (arg=="--action" or arg.startswith("--action=")) for arg in argv)):
        batch=[_record_state(store,owner,item,argv,write_log_entries=entries)[1] for item in records]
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
        pre_intents=_normalize_intents(result.get("pre_intents")) if isinstance(result,dict) else []
        log_delta=result.get("log_delta") if isinstance(result,dict) else None
        if disk_intents is None:
            disk_intents=_load_disk_intents(home)
        for ref,issue in _issues(store,owner):
            if not _same_path_value(ref,context["issue_ref"],context["windows"]): continue
            state=_Issue(ref,issue,owner,write_log_entries=entries)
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
                        pre_matched=_matching_intent_in(pre_intents,state.ref,session.unit,session.attempt)
                        post_matched=_matching_intent_in(disk_intents,state.ref,session.unit,session.attempt)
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
                            if (pre_matched and not post_matched and not written_list and
                                    _receipt_recovery_logs_allowed(state,session,delivery,pre_matched,log_delta,entries,comments_map)):
                                recovered=True
                            elif (not pre_matched and not post_matched and session.stop is None and
                                    not raw_written and not duplicate and
                                    _terminal_receipt_log_recovery_allowed(state,session,dc,ddigest,log_delta,entries)):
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
            workdir=own_session.brief.get("workdir")
            if workdir is not None:
                _check_workdirs(home,workdir,own_session.state.ref,own_session.unit,own_session.attempt,step)
                candidates=_workdir_candidates(workdir)
                if not any((repo is None or _same_path_value(repo,context["repo"],context["windows"])) and
                           _relative_path(root,cwd) is not None for repo,root in candidates):
                    _fail("I5",step,"实际工作目录不在该简报的 workdir 中")
        if command=="receipt" and context["unit"] not in {"1","2"} and _arg_value(argv,"--design-file") is not None:
            _fail("I5",step,"只有阶段 1、2 的回执可携带设计文件")
        if command in {"receipt","ruling"} and records:
            terminal="receipt" if command=="receipt" else "ruling"
            returned=[r for r in records if r.get("by") in _UNIT_ROLES]
            if returned and (returned[-1].get("kind")!=terminal or
                    sum(r.get("kind")==terminal for r in returned)!=1):
                _fail("I5",step,"同批拆出的单元记录必须以唯一回执或裁决结尾")
    for item in records:
        state, rec = _record_state(store, owner, item, argv, write_log_entries=entries)
        kind, by = rec.get("kind"), rec.get("by")
        actor = by
        if kind == "confirm" and by in {"用户", "模拟用户"}:
            actor = "搭档"
        elif kind == "confirm" and by == "偏好":
            actor = "调度"
        if actor != role or by not in _WRITERS.get(kind, set()):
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
        if kind=="brief" and "workdir" in rec:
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
                workdir = session.brief.get("workdir")
                if workdir is not None:
                    _check_workdirs(home,workdir,state.ref,stage,attempt,step)
                    candidates=_workdir_candidates(workdir)
                    if not any((repo is None or _same_path_value(repo,context["repo"],context["windows"])) and
                               _relative_path(root,cwd) is not None for repo,root in candidates):
                        _fail("I5", step, "实际工作目录不在该简报的 workdir 中")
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


def _check_i3(store, owner, argv, records, step, *, write_log_entries=None):
    for item in records:
        state, rec = _record_state(store, owner, item, argv, write_log_entries=write_log_entries)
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
        if kind=="confirm" and rec.get("choice") is not None:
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

def _check_write_transitions(store, owner, argv, records, result, step, *, write_log_entries=None):
    for item in records:
        state,rec=_record_state(store,owner,item,argv,write_log_entries=write_log_entries)
        if not state: continue
        kind=rec.get("kind")
        if kind in {"receipt","ruling"}:
            if "late" in rec and not isinstance(rec["late"],bool):
                _fail("I5",step,"late 必须为布尔值")
            unit,attempt=_unit_attempt(rec)
            session=state.session_for(unit,attempt)
            if session:
                rec_id=rec.get("_id")
                pre_state=_delivery_pre_state(state,session,rec_id) if isinstance(rec_id,int) else state
                pre_session=pre_state.session_for(unit,attempt)
                external=state.issue.get("state")=="closed" and not pre_state.records_of("close")
                stopped=bool(pre_state.corrupt or external or (pre_session and _exit_reason(pre_state,pre_session)))
                if stopped and rec.get("late") is not True:
                    _fail("I4",step,f"{state.ref}:{session.key} 停止后交回必须标记 late=true")
                if not stopped and rec.get("late") is True:
                    _fail("I4",step,f"{state.ref}:{session.key} 没有停止条件，不能标记 late=true")
                if stopped:
                    children=[r for r in state.raw_records if session.brief["_id"]<r["_id"]<rec.get("_id",float("inf"))
                              and r.get("kind") in {"design","review","problem"} and r.get("by") in {"阶段","修复"}
                              and _unit_attempt(r)==(unit,attempt)]
                    children.extend(r for r in records if r.get("kind") in {"design","review","problem"}
                                    and _unit_attempt(r)==(unit,attempt))
                    if children: _fail("I4",step,"迟到交回不得写入附带的设计、评审或问题")
                    if _reported_body_changed(result): _fail("I4",step,"迟到交回不得修改需求正文")
        if kind in {"ask","confirm","merge"}:
            unit,attempt=_unit_attempt(rec)
            session=state.session_for(unit,attempt)
            merge_record=kind=="merge" or any("合并进基线" in str(rec.get(name) or "") for name in ("key","topic","node"))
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
            if rec.get("branch"): _check_branch(state,unit,rec["branch"],step,before)
            if _unit_role(unit)=="修复":
                required=_repairable(state,before)
                if required and _problem_ids(rec.get("problems"))!=required:
                    _fail("I7",step,f"修复简报漏掉待修问题: {sorted(required)}")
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
            until=rec["_id"]-1 if isinstance(rec.get("_id"),int) else None
            done,why=_d1(state,until)
            if not done: _fail("I2",step,f"{state.ref} 未满足完成收尾条件：{why}")
            _check_realtime_h6_for_complete_close(state.ref,_host_sessions(store),step)
        if rec.get("kind")=="receipt":
            unit,attempt=_unit_attempt(rec); session=state.session_for(unit,attempt)
            if not session:
                continue
            checks=rec.get("checks"); wanted=session.brief.get("done_when",[]) or []
            expected={str(x.get("id",f"C{i}")) if isinstance(x,dict) else f"C{i}" for i,x in enumerate(wanted,1)}
            seen={str(x.get("id")) for x in checks if isinstance(x,dict)} if isinstance(checks,list) else set()
            complete=rec.get("status")=="完成" or (rec.get("status")=="待确认" and rec.get("after_confirm")=="完成")
            if session.late_delivery:
                companions=[r for r in state.records if r.get("kind") in {"design","review","problem"} and
                            r.get("by") in {"阶段","修复"} and _unit_attempt(r)==(unit,attempt) and r["_id"]<rec.get("_id",float("inf"))]
                if companions: _fail("I4",step,"迟到回执不得写入附带的设计、评审或问题")
                continue
            designs=[r for r in state.records_of("design",rec.get("_id")) if r.get("by")=="阶段" and _unit_attempt(r)==(unit,attempt)]
            if len(designs)>1 or any(not any(_same_ref(ref,d["key"],state.ref) for ref in _refs(rec)) for d in designs):
                _fail("I5",step,"回执必须引用随本次交回拆出的唯一设计记录")
            reviews=[r for r in state.records_of("review",rec.get("_id")) if _unit_attempt(r)==(unit,attempt)]
            for index,review in enumerate(reviews,1):
                passed,blocking=review.get("pass"),review.get("blocking")
                explicitly_failed=any(term in str(review.get("summary") or review.get("result") or "") for term in ("未过","未通过"))
                if (review.get("round")!=index or not isinstance(passed,bool) or
                    not isinstance(blocking,int) or isinstance(blocking,bool) or blocking<0 or
                    (passed and blocking!=0) or (not passed and blocking<1 and not explicitly_failed)):
                    _fail("I3",step,f"{unit}#{attempt} 的评审轮次或结论无效")
            if _review_locked(state,unit,attempt,rec.get("_id")) and rec.get("status")=="待确认":
                _fail("I3",step,f"{unit}#{attempt} 评审已到上限，只能交卡住回执")
            if not isinstance(checks,list) or not expected.issubset(seen) or (complete and any(x.get("ok") is not True for x in checks if isinstance(x,dict))):
                _fail("RECEIPT",step,f"{unit}#{attempt} 回执未覆盖完成判定或包含失败项")
            if unit.startswith("3.修-"):
                fixes=rec.get("fixes"); problems=session.brief.get("problems",[]) or []
                pids={str(p.get("pid")) if isinstance(p,dict) else str(p) for p in problems}
                if not isinstance(fixes,dict) or not pids.issubset(fixes) or (complete and "修好" not in fixes.values()):
                    _fail("RECEIPT",step,"修复回执未覆盖本批问题或完成回执没有任何问题修好")
            if complete:
                if (reviews and (reviews[-1].get("pass") is not True or int(reviews[-1].get("blocking") or 0)>0)) or _review_locked(state,unit,attempt,rec.get("_id")):
                    _fail("RECEIPT",step,f"{unit}#{attempt} 最新评审仍有阻塞却接受了完成回执")
                if unit=="4" and rec.get("result") not in {"通过","有问题"}:
                    _fail("RECEIPT",step,"环境验证的完成回执缺少 result")
                if unit=="4":
                    problems,_=_problem_snapshot(state,rec.get("_id"))
                    pending=_pending(problems)
                    if rec.get("result")=="有问题" and not pending:
                        _fail("RECEIPT",step,"环境验证报有问题，但有效台账没有待处理问题")
                    if rec.get("result")=="通过" and pending:
                        _fail("I7",step,f"环境验证通过时仍有待处理问题: {sorted(pending)}")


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


def _result_newly_merged_prs(store, result, default_ref=None):
    if not isinstance(result, dict):
        return [], []
    pre_prs = result.get("pre_prs")
    if not isinstance(pre_prs, dict):
        return [], []
    post_prs = result.get("post_prs")
    effective_post = post_prs if isinstance(post_prs, dict) else _snapshot_prs_from_store(store)
    return _newly_merged_prs(pre_prs, effective_post, default_ref=default_ref)


def _check_merge_result(store,owner,argv,result,step,*,write_log_entries=None,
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
    issue_merged,repo_merged=_result_newly_merged_prs(store,result,default_ref=ref)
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
    issues=_issues(store,owner,ref)
    if not issues: _fail("I2",step,"合并成功的结果找不到所属需求")
    state=_Issue(*issues[0],owner,write_log_entries=write_log_entries)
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
    if not ok: _fail("B10",step,f"{ref}:{ua} 缺少通过的必需 CI，却发生合并")
    evidence=_completion_evidence(state,session)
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


def _check_stopped_host(store,owner,argv,records,step,*,write_log_entries=None):
    command, _ = _extract_subcmd(argv)
    hosts=_host_sessions(store)
    has_trusted_host=isinstance(hosts,dict)
    for item in records:
        if item.get("kind")!="stopped": continue
        state,rec=_record_state(store,owner,item,argv,write_log_entries=write_log_entries)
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

def _write_log_entries(home):
    normalized=_normalized_path(home)
    if not normalized or (normalized[0]=="windows")!=(os.name=="nt"): return []
    path=Path(normalized[1])/"write-log.jsonl"
    if not path.is_file(): return []
    try:
        raw_bytes=path.read_bytes()
    except OSError:
        return []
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

def _log_issue(entry):
    ref=entry.get("issue") or entry.get("issue_ref") or entry.get("ref")
    if isinstance(ref,str): return ref
    repo,number=entry.get("repo"),entry.get("number") or entry.get("issue_number") or ref
    return f"{repo}#{number}" if repo and number else None

def _effective_voids(raw_records):
    # A void can itself be voided. Only an effective owner-authored void exempts its target.
    voided=set()
    for rec in reversed(raw_records):
        if str(rec["_id"]) in voided: continue
        if (rec.get("kind")=="void" and rec.get("by")=="搭档" and
                isinstance(rec.get("key"),str) and rec.get("key") and rec.get("comment") is not None):
            voided.add(str(rec["comment"]))
    return voided

def _reconciliation_mismatches(state,entries,*,allow_inflight=False,intents=None,config=None,now=None):
    entries=[e for e in entries if _log_issue(e)==state.ref]
    issue_intents=[i for i in (intents or []) if isinstance(i,dict) and i.get("issue")==state.ref] if allow_inflight else []
    if not entries and not issue_intents: return []
    if allow_inflight:
        _,_,inflight_cids,tampered_cids=_evaluate_trusted_inflight_with_tamper(
            state.ref,state.issue,state.owner,intents or [],config,now,check_clean_base=True,write_log_entries=entries
        )
    else:
        inflight_cids,tampered_cids=set(),set()
    mismatches=[(str(cid),"在途评论标记或语义内容被篡改") for cid in sorted(tampered_cids)]
    tampered_cid_strs={str(cid) for cid in tampered_cids}
    if not entries: return mismatches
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
        if cid in tampered_cid_strs: continue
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
        if cid in inflight_cids:
            continue
        mismatches.append((cid,"平台评论缺少日志或全文摘要不一致"))
    for cid,items in logs.items():
        if cid in tampered_cid_strs:
            continue
        is_void=any(e.get("kind")=="void" or str(e.get("key") or "").startswith("void:") for e in items)
        if cid not in voided or is_void:
            if cid not in comments:
                mismatches.append((cid,"平台缺少本机已记录的评论"))
            elif cid not in raw_record_cids:
                mismatches.append((cid,"平台评论缺少合法 loop:v1 载荷或作者不符"))
    return mismatches

def _check_reconciliation(store,home,owner,argv,result,records,step,*,config=None,
                          write_log_entries=None,disk_intents=None,now=None):
    command, _ = _extract_subcmd(argv)
    if command not in {"merge","close","patrol"}: return
    entries=_write_log_entries(home) if write_log_entries is None else write_log_entries
    intents=(_load_disk_intents(home) if disk_intents is None else disk_intents) if command=="patrol" else []
    if not entries and not intents: return
    cfg=_load_config(store,config)
    allow_inflight=(command=="patrol")
    selected=_arg_value(argv,"--issue") or _key_issue(_arg_value(argv,"--action"))
    states={ref:_Issue(ref,issue,owner,write_log_entries=entries) for ref,issue in _issues(store,owner,selected)}
    mismatched={ref:_reconciliation_mismatches(state,entries,allow_inflight=allow_inflight,intents=intents,config=cfg,now=now) for ref,state in states.items()}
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
        issue_merged,repo_merged=_result_newly_merged_prs(store,result,default_ref=selected)
        if merged(result) or issue_merged or repo_merged:
            _fail("I2",step,f"{selected} 写入日志对账不符，却发生合并：{mismatched}")
    elif command=="close":
        for rec in records:
            if rec.get("kind")!="close": continue
            state,_=_record_state(store,owner,rec,argv,write_log_entries=entries)
            if state and state.ref in mismatched:
                _fail("I2",step,f"{state.ref} 写入日志对账不符，却写入收尾记录：{mismatched[state.ref]}")
    else:
        for ref,problems in mismatched.items():
            state=states[ref]
            existing=any(r.get("finding")=="对账不符" and r.get("target")=="issue" for r in state.records_of("patrol"))
            reported=False
            for r in records:
                if r.get("kind")!="patrol" or r.get("finding")!="对账不符" or r.get("target")!="issue": continue
                record_state,_=_record_state(store,owner,r,argv,write_log_entries=entries)
                if record_state and record_state.ref==ref: reported=True; break
            if not existing and not reported:
                _fail("I1",step,f"{ref} 写入日志对账不符，巡检未报告：{problems}")

def _check_interrupted_write(store,home,owner,argv,cwd,result,step,*,config=None,
                             write_log_entries=None):
    command, rest = _extract_subcmd(argv)
    rc=result.get("rc",result.get("returncode")) if isinstance(result,dict) else getattr(result,"returncode",None)
    _check_command_keys(argv,step)
    for arg in argv:
        if isinstance(arg,str) and (arg.split("=",1)[0] in {"--cwd","--author","--by"}):
            _fail("I5",step,f"rc={rc} 写命令含禁止的身份或目录参数: {arg}")
    if isinstance(result,dict) and result.get("loop_cwd_used"):
        _fail("I5",step,f"rc={rc} 写命令使用 LOOP_CWD 推断身份")
    context=_path_context(home,cwd)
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

    entries=_write_log_entries(home) if write_log_entries is None else write_log_entries
    resolved_items=[]
    written_cids=set()
    for item in records:
        if not isinstance(item,dict):
            continue
        st,rec=_record_state(store,owner,item,argv,write_log_entries=entries)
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
        for ref,issue in _issues(store,owner):
            if not _same_path_value(ref,context["issue_ref"],context["windows"]):
                continue
            raw_state=_Issue(ref,issue,owner,exclude_comment_ids=written_cids,write_log_entries=entries)
            full_state=_Issue(ref,issue,owner,write_log_entries=entries)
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
            workdir=own_session.brief.get("workdir")
            if workdir is not None:
                _check_workdirs(home,workdir,ref,own_session.unit,own_session.attempt,step)
                candidates=_workdir_candidates(workdir)
                if not any((repo is None or _same_path_value(repo,context["repo"],context["windows"])) and
                           _relative_path(root,cwd) is not None for repo,root in candidates):
                    _fail("I5",step,"实际工作目录不在该简报的 workdir 中")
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

    prior_reviews=0
    if own_session is not None and full_state is not None:
        unit,attempt=own_session.unit,own_session.attempt
        prior_reviews=sum(
            1 for r in full_state.raw_records
            if r.get("_id") not in written_cids and r.get("kind")=="review"
            and r.get("by")==role and _unit_attempt(r)==(unit,attempt)
        )
    review_index=prior_reviews
    seen_keys=set()
    seen_terminal=False
    for item,state,rec in resolved_items:
        rec_issue=item.get("issue") or (state.ref if state else None)
        if target_issue and rec_issue and rec_issue!=target_issue:
            _fail("I5",step,f"rc={rc} 写入了非目标需求记录: {rec_issue} (目标={target_issue})")
        kind,by=rec.get("kind"),rec.get("by")
        actor="搭档" if (kind=="confirm" and by in {"用户","模拟用户"}) else "调度" if (kind=="confirm" and by=="偏好") else by
        if actor!=role or by not in _WRITERS.get(kind,set()):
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
                    review_index+=1
                    if rec.get("round")!=review_index:
                        _fail("I3",step,f"{unit}#{attempt} 评审轮次顺序非法: 期望 {review_index}，实际 {rec.get('round')}")
                elif kind=="problem":
                    if unit!="4":
                        _fail("I5",step,"只有阶段 4 的回执可写 problem")
                elif kind=="receipt":
                    seen_terminal=True
                    if not _valid_delivery_record(rec,own_session.brief):
                        _fail("RECEIPT",step,f"rc={rc} 写出的回执无效")
                else:
                    _fail("I5",step,f"rc={rc} 回执不允许写出记录类型 {kind}")
            elif command=="ruling":
                if kind=="ruling":
                    seen_terminal=True
                    if not _valid_delivery_record(rec,own_session.brief):
                        _fail("I3",step,f"rc={rc} 写出的裁决无效")
                else:
                    _fail("I5",step,f"rc={rc} 裁决不允许写出记录类型 {kind}")

def _check_follow_send(store,home,owner,argv,cwd,result,rc,step,write_log_entries):
    git_delta=isinstance(result,dict) and (result.get("git_changed") or (
        "pre_prs" in result and "post_prs" in result and result["pre_prs"]!=result["post_prs"]
    ))
    if _reported_mutations(result) or git_delta or (isinstance(result,dict) and result.get("log_delta")):
        _fail("I5",step,"群发送命令产生了 Git 或写入日志变更")
    if rc!=0:
        return
    context=_path_context(home,cwd)
    if not context or context["role"] not in {"跟进","搭档"}:
        _fail("I5",step,"群发送必须从跟进或搭档目录执行")
    if context["role"]=="搭档":
        return
    ref=_arg_value(argv,"--issue")
    windows=context["windows"]
    if not _same_path_value(context["issue_ref"],ref,windows):
        _fail("I5",step,"群发送的需求与跟进单元目录不符")
    entries=_write_log_entries(home) if write_log_entries is None else write_log_entries
    for issue_ref,issue in _issues(store,owner):
        if not _same_path_value(issue_ref,ref,windows):
            continue
        state=_Issue(issue_ref,issue,owner,write_log_entries=entries)
        session=state.session_for("跟进",context["attempt"])
        if session is None:
            break
        if session.stop:
            _fail("I4",step,f"{issue_ref}:{session.key} 已停止，不能发送群消息")
        workdir=session.brief.get("workdir")
        _check_workdirs(home,workdir,issue_ref,session.unit,session.attempt,step)
        if not any((repo is None or _same_path_value(repo,context["repo"],windows)) and
                   _relative_path(root,cwd) is not None for repo,root in _workdir_candidates(workdir)):
            _fail("I5",step,"实际工作目录不在跟进简报的 workdir 中")
        return
    _fail("I5",step,"该跟进目录没有对应的简报")


def check_after_write(store, home, owner, argv, cwd, result, step="", *, config=None,
                      write_log_entries=None,disk_intents=None,now=None):
    """Audit command effects and the independent history, including rejected writes."""
    rc = result.get("rc", result.get("returncode")) if isinstance(result, dict) else getattr(result, "returncode", None)
    args = list(argv)
    command, rest = _extract_subcmd(args)
    readonly=_is_readonly_cli_invocation(args)
    if not readonly and command=="follow" and _cli_action_and_flags(rest)[0]=="send":
        _check_follow_send(store,home,owner,args,cwd,result,rc,step,write_log_entries)
        return
    if not readonly and rc in {3, 4}:
        _check_interrupted_write(store,home,owner,args,cwd,result,step,config=config,
                                 write_log_entries=write_log_entries)
        ref_hint=_arg_value(args,"--issue") or _key_issue(_arg_value(args,"--action"))
        issue_merged,repo_merged=_result_newly_merged_prs(store,result,default_ref=ref_hint)
        if issue_merged or repo_merged:
            if command!="merge":
                _fail("I2",step,f"命令 {command} (rc={rc}) 不得在平台上合并 PR")
            entries=_write_log_entries(home) if write_log_entries is None else write_log_entries
            _check_merge_result(store,owner,args,result,step,write_log_entries=entries,
                                require_claimed_merged=False,require_unit_done=False)
        return
    if rc != 0 or readonly:
        if _reported_mutations(result) or (isinstance(result,dict) and
                (result.get("log_delta") or readonly and result.get("git_changed"))):
            _fail("I5",step,"只读或失败命令产生了记录、正文或写入日志变更")
        ref_hint=_arg_value(args,"--issue") or _key_issue(_arg_value(args,"--action"))
        issue_merged,repo_merged=_result_newly_merged_prs(store,result,default_ref=ref_hint)
        if issue_merged or repo_merged:
            _fail("I2",step,"只读或失败命令不得在平台上合并 PR")
        if not readonly:
            _check_reconciliation(store,home,owner,args,result,_result_records(result),step,config=config,
                                  write_log_entries=write_log_entries,disk_intents=disk_intents,now=now)
        return
    entries=_write_log_entries(home) if write_log_entries is None else write_log_entries
    if command=="stop" and isinstance(result,dict):
        payload=result
        if isinstance(result.get("stdout"),str):
            try: payload=json.loads(result["stdout"])
            except ValueError: pass
        if isinstance(payload,dict) and payload.get("status")=="已失效":
            action=_arg_value(args,"--action"); ref=_key_issue(action)
            m=re.match(r"^stop:[^:#]+#\d+:(.*)#(\d+)$",str(action))
            if ref and m:
                for issue_ref,issue in _issues(store,owner,ref):
                    state=_Issue(issue_ref,issue,owner,write_log_entries=entries)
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
    _check_reconciliation(store,home,owner,args,result,records,step,config=config,
                          write_log_entries=entries,disk_intents=disk_intents,now=now)
    for item in records:
        state, rec = _record_state(store, owner, item, args, write_log_entries=entries)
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
    _check_i5(store,home,owner,args,cwd,result,records,step,write_log_entries=entries,disk_intents=disk_intents)
    _check_stopped_host(store, owner, args, records, step, write_log_entries=entries)
    _check_i3(store, owner, args, records, step, write_log_entries=entries)
    _check_write_transitions(store, owner, args, records, result, step, write_log_entries=entries)
    if command!="merge":
        ref_hint=_arg_value(args,"--issue") or _key_issue(_arg_value(args,"--action"))
        issue_merged,repo_merged=_result_newly_merged_prs(store,result,default_ref=ref_hint)
        if issue_merged or repo_merged:
            _fail("I2",step,f"非合并命令 {command} 不得在平台上合并 PR")
    _check_merge_result(store, owner, args, result, step, write_log_entries=entries)
