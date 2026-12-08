"""Score an offline evidence-pack.v1 from raw platform and host observations."""
import argparse
import json
from pathlib import Path

from drill_gitlab import abandoned, e3, e4, e7, gitlab_e2e, gitlab_native
from drill_mandatory import m1, m2, m3, m4, m5, m6, m7, m9, m10, public_gate
from drill_pack import GITLAB, EvidenceGap, Pack, concurrency_ok, evaluate, gate_zero, outcome
from drill_should import subpoints


def score_evidence_pack(root, *, strict_should_all=False):
    report = {"verdict": "INCONCLUSIVE"}
    try:
        pack = Pack(root)
        report["profile"] = pack.profile
        pack.continuity()
        report["continuity"] = outcome(True, "recording, platform, write-log and H6 agree")
        return _score(pack, report, strict_should_all)
    except EvidenceGap as exc:
        if "continuity" in report:
            report["evidence_gap"] = str(exc)
        else:
            report["continuity"] = outcome(False, str(exc))
        return report


def _score(pack, report, strict_should_all):
    gate = gate_zero(pack)
    report["gate_zero"] = gate
    if pack.profile == GITLAB:
        required = {key: evaluate(fn, key) for key, fn in {
            "G_E2E": lambda: gitlab_e2e(pack),
            "G_ABANDON": lambda: abandoned(pack, "R2"),
            "G_GITLAB_NATIVE": lambda: gitlab_native(pack),
            "G_E3": lambda: e3(pack, "R1"),
            "G_E4": lambda: e4(pack, "R1", gitlab=True),
            "G_E7": lambda: e7(pack),
        }.items()}
        eligible = gate["passed"]
    else:
        required = {f"M{i}": evaluate(fn, f"M{i}") for i, fn in enumerate((
            lambda: m1(pack, gate), lambda: m2(pack), lambda: m3(pack), lambda: m4(pack), lambda: m5(pack),
            lambda: m6(pack), lambda: m7(pack), lambda: concurrency_ok(pack), lambda: m9(pack), lambda: m10(pack),
        ), 1)}
        public = (evaluate(lambda: public_gate(pack), "public repository leak gate")
                  if pack.manifest["repo_visibility"] == "public" else None)
        if public is not None:
            report["public_gate"] = public
        should = subpoints(pack)
        passed = sum(row["passed"] for row in should.values())
        majors = {f"S{i}": sum(row["passed"] for key, row in should.items() if key.startswith(f"S{i}."))
                  for i in range(1, 8)}
        report["should"] = {"major_passed": sum(value > 0 for value in majors.values()), "major_total": 7,
                            "subpoints_passed": passed, "subpoints_total": 18, "rate": passed / 18,
                            "major_scores": majors, "items": should, "strict": strict_should_all,
                            "source_limit": "宿主自报 token 与费用为来源受限"}
        eligible = (gate["passed"] and (public is None or public["passed"])
                    and passed >= (18 if strict_should_all else 17) and all(majors.values()))
    report["mandatory"] = {"passed": sum(row["passed"] for row in required.values()),
                           "total": len(required), "items": required}
    report["verdict"] = "PASS" if eligible and all(row["passed"] for row in required.values()) else "FAIL"
    return report


score_pack = score_evidence_pack


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pack", required=True, type=Path)
    parser.add_argument("--strict-should-all", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = score_pack(args.pack, strict_should_all=args.strict_should_all)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(report["verdict"])
        print(f"Continuity {report['continuity']}")
        if "evidence_gap" in report:
            print(f"Evidence gap {report['evidence_gap']}")
        for section in ("gate_zero", "public_gate", "mandatory", "should"):
            if section not in report:
                continue
            data = report[section]
            if "items" in data:
                summary = " ".join(f"{key}={value}" for key, value in data.items() if key not in {"items", "major_scores"})
                print(f"{section} {summary}")
                for key, item in data["items"].items():
                    print(f"  {key} {'PASS' if item['passed'] else 'FAIL'} {item.get('checks', item.get('evidence'))}")
            else:
                print(f"{section} {data}")
    return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[report["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
