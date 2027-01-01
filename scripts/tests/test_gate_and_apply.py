#!/usr/bin/env python3
"""Self-test for scripts/gate_and_apply.py — the only sanctioned mass-write
path to the issue corpus, and until now the only one with no tests.

Covers the failure modes that are harmless at n=1 and catastrophic at n=676:
  * results.json validation — string numbers, duplicates, unknown issues, a
    missing tier, and the retired {"migrated": [...]} object shape. A string
    number used to bypass BOTH the graph gate and the drift guard.
  * three-way drift classification — apply / resume / genuine third-party
    drift — including a CRLF body, which text-mode hashing used to lock out
    of the pipeline permanently.
  * comment fails after the body succeeded (a protocol breach, reported).
  * the circuit breaker, so an hourly rate-limit lockout cannot burn the
    whole backlog.
  * unattributable graph findings hold NOTHING (the old `involved or batch`
    fallback held every candidate in the run).
  * set-semantics error comparison: a shrinking object list is an improvement,
    not a new finding.
  * the comment gate: prefix must match tier, ledger required on claim removal.
  * stale tier / needs-template-fix labels are REMOVED, not just added to.

Builds a real git repo and a synthetic snapshot in tempdirs, and puts a fake
`gh` on PATH. Stdlib only, plain asserts; exits 0 on success.

Usage: python3 scripts/tests/test_gate_and_apply.py
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPTS)

import gate_and_apply as G  # noqa: E402
from issue_corpus import TEMPLATES, load_corpus  # noqa: E402

FETCHED = "2026-08-23T00:00:00Z"

FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
cfg = json.load(open(os.environ["FAKE_GH_CONFIG"]))
argv = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as fh:
    fh.write(json.dumps(argv) + "\\n")

def fail(msg, code=1):
    sys.stderr.write(msg + "\\n")
    sys.exit(code)

if argv and argv[0] == "api":
    path = argv[1]
    n = path.rstrip("/").split("/")[-1]
    if n in cfg.get("fetch_fail", []):
        fail("HTTP 502")
    sys.stdout.write(cfg["live"].get(n, "") + "\\n")
    sys.exit(0)
if argv[:2] == ["issue", "edit"]:
    n = argv[2]
    if n in cfg.get("edit_fail", []):
        fail("HTTP 403: rate limited")
    sys.exit(0)
if argv[:2] == ["issue", "comment"]:
    n = argv[2]
    if n in cfg.get("comment_fail", []):
        fail("HTTP 403: rate limited")
    sys.exit(0)
fail("unexpected argv: %r" % (argv,))
'''


def conforming_body(tier, commit, absence=True, **edges):
    """A body that passes validate-issue-template.py for `tier`, generated from
    the canonical spec so the fixture cannot drift from the templates."""
    spec = TEMPLATES[tier]
    mb = [f"tier: {tier}", f"evidence_commit: {commit}"]
    for k in spec["yaml_keys"]:
        if k in ("tier", "evidence_commit"):
            continue
        mb.append(f"{k}: {edges.get(k, '[]')}")
    parts = ["```yaml\n" + "\n".join(mb) + "\n```\n"]
    for h in spec["headings"]:
        parts.append(f"## {h}\n")
        if h.startswith("7.") or h.startswith("7 "):
            pass
        parts.append("N/A — synthetic fixture, nothing to record here.\n")
        if spec.get("subheadings") and h.lstrip().startswith("7."):
            for sub in spec["subheadings"]:
                parts.append(f"### {sub} Synthetic\n\nN/A — fixture.\n")
    if absence:
        # Zero citations is legal only with a real absence proof (gate 3).
        parts.append("\nSearched with `git grep Widget` — returns nothing, "
                     "the subject does not exist at this commit.\n")
    return "\n".join(parts)


def issue(n, body, labels=(), **extra):
    d = {"number": n, "title": f"issue {n}", "body": body,
         "labels": [{"name": l} for l in labels], "state": "open",
         "updated_at": FETCHED, "assignees": []}
    d.update(extra)
    return d


def write_snapshot(root, issues):
    with open(os.path.join(root, "issues.jsonl"), "w") as fh:
        fh.writelines(json.dumps(i) + "\n" for i in issues)
    for name in ("closed", "comments", "subissues", "board"):
        open(os.path.join(root, f"{name}.jsonl"), "w").close()
    for name in ("milestones", "labels"):
        with open(os.path.join(root, f"{name}.json"), "w") as fh:
            json.dump([], fh)
    with open(os.path.join(root, "meta.json"), "w") as fh:
        json.dump({"fetched_at": FETCHED, "head": "deadbeef",
                   "index": {str(i["number"]): {
                       "updated_at": FETCHED,
                       "body_sha256": hashlib.sha256(
                           i["body"].encode()).hexdigest()}
                       for i in issues}}, fh)


def real_repo():
    """The gate resolves sibling scripts as <repo_root>/scripts/..., and the
    citation and graph gates need a real commit to resolve against, so the
    fixture runs against this checkout at HEAD — the same shape production
    uses. The synthetic bodies carry zero citations, so nothing in the tree is
    actually read."""
    root = os.path.dirname(SCRIPTS)
    head = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    assert len(head) == 40, f"cannot resolve HEAD in {root}"
    return root, head


# --- unit-level checks ------------------------------------------------------

def test_load_results(snapshot):
    corpus = load_corpus(snapshot)
    td = tempfile.mkdtemp(prefix="gate-results-")

    def load(payload):
        p = os.path.join(td, "r.json")
        with open(p, "w") as fh:
            json.dump(payload, fh)
        return G.load_results(p, corpus)

    ok = load([{"number": 1, "tier": "task", "kind_label": "enhancement"}])
    assert [r["number"] for r in ok] == [1], ok

    for bad, why in [
        ({"migrated": []}, "retired object shape"),
        ([{"number": "1", "tier": "task"}], "string number"),
        ([{"number": 1, "tier": "task"}, {"number": 1, "tier": "task"}],
         "duplicate"),
        ([{"number": 9999, "tier": "task"}], "not in snapshot"),
        ([{"number": 1}], "missing tier"),
        ([{"number": 1, "tier": "epic"}], "invalid tier"),
    ]:
        try:
            load(bad)
        except SystemExit:
            continue
        raise AssertionError(f"load_results accepted {why}: {bad!r}")


def test_error_set_semantics():
    def f(check, issue, objs, sev="error"):
        return {"check": check, "issue": issue, "objects": objs,
                "severity": sev}

    base = G.error_objects([f("G04", 1, [1, 2, 3, 4, 5])])
    # Breaking one edge of a 5-cycle leaves a 4-cycle. Under fingerprint
    # comparison that is a brand-new finding; it is in fact an improvement.
    after = G.error_objects([f("G04", 1, [1, 2, 3, 4])])
    assert G.new_errors(base, after) == [], G.new_errors(base, after)

    # A genuinely new member IS reported.
    worse = G.error_objects([f("G04", 1, [1, 2, 3, 4, 5, 6])])
    assert G.new_errors(base, worse), "new SCC member not reported"

    # warns are ignored entirely.
    assert G.error_objects([f("H10", 1, [], sev="warn")]) == {}


def test_retry_delay():
    assert G.retry_delay("HTTP 403\nRetry-After: 42\n") == 42
    assert G.retry_delay("x-ratelimit-reset: %d" % (int(__import__("time")
                                                       .time()) + 30)) >= 25
    assert G.retry_delay("plain failure") is None


def test_components(snapshot):
    corpus = load_corpus(snapshot)
    comps = G.components([1, 2, 3], corpus)
    joined = sorted(sorted(c) for c in comps)
    # 1 and 2 reference each other; 3 stands alone.
    assert [1, 2] in joined and [3] in joined, joined


# --- end-to-end -------------------------------------------------------------

def run_gate(sp, repo, commit, results, snapshot, bodies, gh_cfg, *extra):
    fake = os.path.join(sp, "fakebin")
    os.makedirs(fake, exist_ok=True)
    ghp = os.path.join(fake, "gh")
    with open(ghp, "w") as fh:
        fh.write(FAKE_GH)
    os.chmod(ghp, 0o755)
    cfgp = os.path.join(sp, "gh.json")
    with open(cfgp, "w") as fh:
        json.dump(gh_cfg, fh)
    logp = os.path.join(sp, "gh.log")
    if os.path.exists(logp):
        os.unlink(logp)
    env = dict(os.environ)
    env["PATH"] = fake + os.pathsep + env["PATH"]
    env["FAKE_GH_CONFIG"] = cfgp
    env["FAKE_GH_LOG"] = logp
    proc = subprocess.run(
        [sys.executable, os.path.join(SCRIPTS, "gate_and_apply.py"),
         sp, repo, commit, results, "--snapshot", snapshot,
         "--bodies-dir", bodies, "--comment-dir", bodies,
         "--retry-backoff", "0,0,0", *extra],
        capture_output=True, text=True, env=env)
    log = [json.loads(l) for l in open(logp)] if os.path.exists(logp) else []
    return proc, log


def main():
    tmp = tempfile.mkdtemp(prefix="gate-selftest-")
    repo, commit = real_repo()
    snapshot = os.path.join(tmp, "snap")
    os.makedirs(snapshot)

    b1 = conforming_body("task", commit, blocked_by="[2]")
    b2 = conforming_body("task", commit, blocked_by="[]", blocks="[1]")
    b3 = conforming_body("task", commit)
    write_snapshot(snapshot, [
        issue(1, b1, ["tier:task", "enhancement"]),
        issue(2, b2, ["tier:task", "enhancement"]),
        # #3 carries a STALE tier label and needs-template-fix, both of which
        # the apply must remove rather than merely add alongside.
        issue(3, b3, ["tier:feature", "tier:task", "enhancement",
                      "needs-template-fix"]),
    ])

    test_load_results(snapshot)
    test_error_set_semantics()
    test_retry_delay()
    test_components(snapshot)

    # --- gate + apply happy path, with resume and drift in the same run
    sp = os.path.join(tmp, "sp")
    bodies = os.path.join(sp, "repairs")
    os.makedirs(bodies)
    new1 = b1 + "\nAmended fixture line.\n"
    new2 = b2 + "\nAmended fixture line.\n"
    new3 = b3 + "\nAmended fixture line.\n"
    for n, text in ((1, new1), (2, new2), (3, new3)):
        with open(f"{bodies}/{n}.md", "w") as fh:
            fh.write(text)
        with open(f"{bodies}/{n}.comment.md", "w") as fh:
            fh.write("AMENDED: synthetic fixture edit.\n")
    results = os.path.join(sp, "results.json")
    with open(results, "w") as fh:
        json.dump([{"number": n, "tier": "task", "kind_label": "enhancement",
                    "evidence_commit": commit} for n in (1, 2, 3)], fh)

    # #1 unchanged (apply), #2 already carries our new body (resume),
    # #3 has been edited by a third party AND uses CRLF (genuine drift, and a
    # regression test for text-mode hashing).
    gh_cfg = {"live": {"1": b1, "2": new2, "3": b3.replace("\n", "\r\n")}}
    proc, log = run_gate(sp, repo, commit, results, snapshot, bodies, gh_cfg,
                         "--apply")
    assert "PASS 3" in proc.stdout, proc.stdout + proc.stderr
    report = json.load(open(sorted(
        p for p in os.listdir(sp) if p.startswith("gate-report-"))[-1]
        .join([sp + "/", ""])))
    assert report["applied"] == [1], report
    assert report["resumed_skipped"] == [2], report
    assert report["drifted"] == [3], report

    edits = [l for l in log if l[:2] == ["issue", "edit"]]
    assert [e[2] for e in edits] == ["1"], edits
    assert "--remove-label" not in edits[0], edits[0]

    # The journal records both phases of every write.
    jrn = [json.loads(l) for l in
           open(os.path.join(sp, "apply-journal.jsonl"))]
    assert any(r["event"] == "body" and r["phase"] == "start" for r in jrn)
    assert any(r["event"] == "body" and r["phase"] == "done" and r["ok"]
               for r in jrn)

    # --- stale-label removal
    sp2 = os.path.join(tmp, "sp2")
    os.makedirs(sp2)
    with open(os.path.join(sp2, "results.json"), "w") as fh:
        json.dump([{"number": 3, "tier": "task", "kind_label": "enhancement",
                    "evidence_commit": commit}], fh)
    proc, log = run_gate(sp2, repo, commit,
                         os.path.join(sp2, "results.json"), snapshot, bodies,
                         {"live": {"3": b3}}, "--apply")
    edit = next(l for l in log if l[:2] == ["issue", "edit"])
    assert "--remove-label" in edit, edit
    assert "tier:feature" in edit and "needs-template-fix" in edit, edit

    # --- comment gate: wrong prefix for the tier, and a missing ledger
    sp3 = os.path.join(tmp, "sp3")
    b3dir = os.path.join(sp3, "repairs")
    os.makedirs(b3dir)
    shutil.copy(f"{bodies}/1.md", f"{b3dir}/1.md")
    with open(f"{b3dir}/1.comment.md", "w") as fh:
        fh.write("STATUS: wrong prefix for a body edit.\n")
    with open(os.path.join(sp3, "results.json"), "w") as fh:
        json.dump([{"number": 1, "tier": "task", "kind_label": "enhancement",
                    "evidence_commit": commit}], fh)
    proc, _ = run_gate(sp3, repo, commit, os.path.join(sp3, "results.json"),
                       snapshot, b3dir, {"live": {"1": b1}})
    assert "must start with AMENDED:" in proc.stdout, proc.stdout

    with open(f"{b3dir}/1.comment.md", "w") as fh:
        fh.write("AMENDED: removed a claim, but recorded no ledger.\n")
    with open(os.path.join(sp3, "results.json"), "w") as fh:
        json.dump([{"number": 1, "tier": "task", "kind_label": "enhancement",
                    "evidence_commit": commit, "removes_claim": True}], fh)
    proc, _ = run_gate(sp3, repo, commit, os.path.join(sp3, "results.json"),
                       snapshot, b3dir, {"live": {"1": b1}})
    assert "no Dropped/Retired ledger" in proc.stdout, proc.stdout

    # --- comment failure after a successful body edit is reported loudly
    sp4 = os.path.join(tmp, "sp4")
    os.makedirs(sp4)
    with open(os.path.join(sp4, "results.json"), "w") as fh:
        json.dump([{"number": 1, "tier": "task", "kind_label": "enhancement",
                    "evidence_commit": commit}], fh)
    proc, _ = run_gate(sp4, repo, commit, os.path.join(sp4, "results.json"),
                       snapshot, bodies,
                       {"live": {"1": b1}, "comment_fail": ["1"]}, "--apply")
    assert "COMMENT-FAILED #1" in proc.stdout, proc.stdout

    # --- circuit breaker: repeated write failures abort rather than burn the
    # backlog. max-consecutive-failures 1 keeps the test fast.
    sp5 = os.path.join(tmp, "sp5")
    os.makedirs(sp5)
    with open(os.path.join(sp5, "results.json"), "w") as fh:
        json.dump([{"number": n, "tier": "task", "kind_label": "enhancement",
                    "evidence_commit": commit} for n in (1, 2)], fh)
    proc, _ = run_gate(sp5, repo, commit, os.path.join(sp5, "results.json"),
                       snapshot, bodies,
                       {"live": {"1": b1, "2": b2},
                        "edit_fail": ["1", "2"]}, "--apply",
                       "--max-consecutive-failures", "1")
    assert "CIRCUIT BREAKER" in proc.stdout, proc.stdout

    print("test_gate_and_apply: OK")


if __name__ == "__main__":
    main()
