#!/usr/bin/env python3
"""Gate edited issue bodies, then apply the ones that pass.

This is the ONLY sanctioned mass-write path to the issue corpus. Nothing else
may call `gh issue edit` / `gh issue comment` in bulk.

Gates — ALL must pass, or the body is held back and NOT posted:
  1. size gate      — body <= 65536 chars, GitHub's hard limit
  2. citation gate  — every file:line resolves at the pinned commit, compared
                      as a DELTA against the pre-edit body: only citations this
                      edit INTRODUCES can hold it
  3. vacuous-evidence gate — zero citations only if the body proves absence
  4. scratchpad-leak gate  — no pipeline cache paths in a public body
  5. template gate  — validate-issue-template.py PASSes for the tier and the
                      labels the issue will carry AFTER this edit
  6. comment gate   — the protocol comment's prefix matches the tier, and a
                      Dropped/Retired ledger is present whenever the edit
                      removes a claim
  7. graph gate     — (with --snapshot) the edited bodies, merged into the
                      snapshot graph, introduce NO NEW error-severity graph
                      findings. Pre-existing errors are someone else's fix.

Applying sets the body AND the tier/kind labels, REMOVING stale tier labels
rather than only adding (two tier:* labels is itself a template error). With a
companion comment file (<bodies>/<n>.comment.md), the comment posts right after
the body edit — the templates' amendment protocol (AMENDED:/REPLAN:) rides in
that file. A failed comment post is reported as loudly as a failed edit: a body
change without its protocol comment is itself a protocol breach.

With --mirror, each protocol comment is also mirrored onto every parent that
task rule 9 / feature rule D requires (a task's owning features, a feature's
served capstones). Without it, a bulk run manufactures H07 findings at scale.

Drift guard (with --snapshot): before every write the LIVE body is fetched and
its sha256 compared to the snapshot's. Three outcomes:
    live == snapshot        -> apply
    live == the new body    -> WE already applied it; skip the body, and let
                               the journal decide about the comment
    otherwise               -> genuine third-party drift; hold, never merge
                               blind

Every write is journalled to an append-only, fsync'd JSONL file BEFORE and
AFTER it happens, so a killed process leaves a complete record and a resume
knows exactly where it stopped.

Usage:
  gate_and_apply.py <scratchpad> <repoRoot> <commit> <results.json>
                    [--apply] [--snapshot DIR] [--bodies-dir DIR]
                    [--comment-dir DIR] [--mirror] [--pace SECONDS]
                    [--journal PATH] [--repo OWNER/NAME]
Without --apply it reports only (dry run). results.json is a JSON LIST of
  {"number": int, "tier": t, "kind_label": k, "evidence_commit": sha?}
Exit: 0 all gated bodies passed and (with --apply) applied; 1 otherwise.
"""
import argparse
import collections
import hashlib
import json
import os
import re
import subprocess
import sys
import time

GH_LIMIT = 65536
DEFAULT_REPO = "anadon/JLS"

# Marker embedded in every comment this pipeline posts. Makes our own comments
# identifiable for idempotency on resume, and auditable afterwards.
MARKER = "<!-- jls-repair:{n} -->"
LEDGER_RE = re.compile(r"dropped\s*/\s*retired", re.I)


def run(cmd, **kw):
    """Text-mode run. NEVER use this for anything that gets hashed."""
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def run_bytes(cmd, **kw):
    """Byte-mode run. Required wherever the output is hashed: text=True
    translates CRLF to LF, so a body with CRLF would hash differently from the
    snapshot's raw-byte hash and be held as DRIFT forever."""
    return subprocess.run(cmd, capture_output=True, **kw)


class Journal:
    """Append-only, fsync'd record of every write attempt and outcome.

    Written BEFORE and AFTER each write. Without this, a process killed at
    issue 400 of 676 leaves no record of what landed, and a re-run cannot tell
    'we already applied this' from 'someone else edited it'.
    """

    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".",
                    exist_ok=True)

    def record(self, **kw):
        kw["t"] = time.time()
        with open(self.path, "a") as fh:
            fh.write(json.dumps(kw, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def replay(self):
        """{issue: {"body_applied": bool, "comment_applied": bool,
                    "mirrored": set(), "failed": str|None}}"""
        state = {}
        if not os.path.exists(self.path):
            return state
        with open(self.path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue        # torn final line from a kill; ignore it
                n = r.get("issue")
                if n is None or r.get("phase") != "done":
                    continue
                s = state.setdefault(n, {"body_applied": False,
                                         "comment_applied": False,
                                         "mirrored": set(), "failed": None})
                ev = r.get("event")
                if ev == "body" and r.get("ok"):
                    s["body_applied"] = True
                elif ev == "comment" and r.get("ok"):
                    s["comment_applied"] = True
                elif ev == "mirror" and r.get("ok"):
                    s["mirrored"].add(r.get("parent"))
                if not r.get("ok"):
                    s["failed"] = r.get("error")

        # A 'start' with no matching 'done' means the process died between the
        # GitHub write and the fsync -- the write may well have landed. Treat
        # that as UNKNOWN, never as not-done: #290 collected nine identical
        # AMENDED comments because a dangling body-start made every later wave
        # re-post its comment. Callers must resolve unknown against live state.
        for line in open(self.path):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            n, ev = r.get("issue"), r.get("event")
            if n is None or r.get("phase") != "start":
                continue
            s = state.setdefault(n, {"body_applied": False,
                                     "comment_applied": False,
                                     "mirrored": set(), "failed": None})
            key = {"body": "body_applied", "comment": "comment_applied"}.get(ev)
            if key and not s[key]:
                s.setdefault("unknown", set()).add(ev)
        return state


class ApplyLock:
    """Exclusive lock for the duration of an --apply run.

    The journal makes a run RESUMABLE, but each process reads it once at
    startup, so two concurrent applies cannot see each other's writes: both
    read the same 'not yet commented' state and both post. That happened --
    #405 received two byte-identical AMENDED comments two seconds apart --
    and a duplicated protocol comment corrupts the H07 mirror evidence the
    templates rely on. Resumability was never the same property as mutual
    exclusion; this supplies the missing one.
    """

    def __init__(self, path):
        self.path = path
        self.fh = None

    def __enter__(self):
        import fcntl
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            raise SystemExit(
                f"another --apply run holds {self.path}. Concurrent applies "
                "double-post protocol comments; wait for it, or kill it and "
                "resume (the journal makes that safe).")
        self.fh.write(str(os.getpid()))
        self.fh.flush()
        return self

    def __exit__(self, *exc):
        import fcntl
        try:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        finally:
            self.fh.close()
            try:
                os.unlink(self.path)
            except OSError:
                pass


class Pacer:
    """Proactive token bucket for GitHub's secondary content-creation limits.

    GitHub allows ~80 content-generating requests per minute and ~500 per hour;
    this file's history records the empirical trip at ~430 in a run. The old
    design paced with a fixed sleep and reacted to blocks with a 60/180/600
    backoff — which covers the per-MINUTE bucket but never the hourly one. Once
    hourly-blocked, every remaining issue burned the full backoff and still
    failed: ~158 hours of a process that looks like it is working.
    """

    def __init__(self, per_hour=450, per_min=60, floor=0.0):
        self.per_hour, self.per_min, self.floor = per_hour, per_min, floor
        self.stamps = collections.deque()
        self.penalty_until = 0.0

    def acquire(self):
        while True:
            now = time.time()
            if now < self.penalty_until:
                time.sleep(min(30.0, self.penalty_until - now))
                continue
            while self.stamps and now - self.stamps[0] > 3600:
                self.stamps.popleft()
            minute = [s for s in self.stamps if now - s < 60]
            waits = []
            if len(self.stamps) >= self.per_hour:
                waits.append(3600 - (now - self.stamps[0]))
            if len(minute) >= self.per_min:
                waits.append(60 - (now - minute[0]))
            if self.floor and self.stamps:
                gap = self.floor - (now - self.stamps[-1])
                if gap > 0:
                    waits.append(gap)
            if not waits:
                self.stamps.append(now)
                return
            time.sleep(max(0.5, min(waits)))

    def penalize(self, seconds):
        self.penalty_until = max(self.penalty_until, time.time() + seconds)


RETRY_AFTER = re.compile(r"retry[- ]after[:\s]+(\d+)", re.I)
RESET_AT = re.compile(r"x-ratelimit-reset[:\s]+(\d+)", re.I)


def retry_delay(stderr):
    """Seconds GitHub asked us to wait, from Retry-After or the reset epoch."""
    m = RETRY_AFTER.search(stderr or "")
    if m:
        return min(3600, int(m.group(1)))
    m = RESET_AT.search(stderr or "")
    if m:
        return max(0, min(3600, int(m.group(1)) - int(time.time())))
    return None


# --- results.json contract --------------------------------------------------

def load_results(path, corpus):
    """Parse and HARD-VALIDATE results.json.

    The old loader accepted anything. Two silent disasters followed from that:
    a number typed as a string is absent from corpus.issues (int keys) AND from
    meta.index (str keys), so it skipped BOTH the graph gate and the drift
    guard — a blind overwrite of a 39KB body. And a duplicated entry posted two
    edits and two comments.
    """
    with open(path) as fh:
        results = json.load(fh)
    if isinstance(results, dict):
        raise SystemExit(
            f"{path}: expected a JSON list of repair records, got an object "
            f"with keys {sorted(results)[:6]}. The old '{{\"migrated\": [...]}}'"
            " fallback silently gated ZERO issues and exited 0; it is gone.")
    if not isinstance(results, list):
        raise SystemExit(f"{path}: expected a JSON list, got {type(results).__name__}")

    seen, out, problems = set(), [], []
    for i, r in enumerate(results):
        if not isinstance(r, dict) or "number" not in r:
            problems.append(f"entry {i}: not an object with a 'number'")
            continue
        n = r["number"]
        if not isinstance(n, int) or isinstance(n, bool):
            problems.append(f"entry {i}: number {n!r} is {type(n).__name__}, "
                            "not int — a string number bypasses both the "
                            "graph gate and the drift guard")
            continue
        if n in seen:
            problems.append(f"#{n}: duplicated — would post two edits and two "
                            "comments")
            continue
        if corpus is not None and n not in corpus.issues:
            problems.append(f"#{n}: not an open issue in the snapshot — "
                            "unguardable, refusing")
            continue
        tier = r.get("tier")
        if tier not in ("task", "feature", "capstone"):
            problems.append(f"#{n}: tier {tier!r} missing or invalid; it must "
                            "be explicit (the old default of 'task' silently "
                            "mis-gated every feature)")
            continue
        seen.add(n)
        out.append(r)
    if problems:
        raise SystemExit(f"{path}: {len(problems)} invalid record(s):\n  "
                         + "\n  ".join(problems))
    return out


# --- citation checking, in process ------------------------------------------

class Citations:
    """In-process citation checking with one shared Tree per commit.

    Replaces up to three `verify_citations.py` subprocesses per issue. Two
    reasons, and the second is a correctness bug, not a speed one:
      * the old code scraped stdout, which truncates the BAD list at 12
        (verify_citations.py:234). With up to 84 citations in one body, a
        pre-existing BAD could re-rank into the top 12 and read as INTRODUCED
        (false hold), and an introduced BAD at rank 13+ read as clean — a leak
        in the one gate that exists to stop fabrication.
      * Tree caches blobs per commit, and 561 issues share one evidence_commit.
    """

    def __init__(self, repo_root, vc):
        self.repo_root, self.vc = repo_root, vc
        self._trees = {}

    def tree(self, commit):
        if commit not in self._trees:
            self._trees[commit] = self.vc.Tree(self.repo_root, commit)
        return self._trees[commit]

    def check(self, commit, text):
        """(n_citations, bad_keys) where bad_keys is a multiset-safe list of
        stable identities for every BAD citation — complete, never truncated."""
        results = self.vc.check_body(self.repo_root, commit, text,
                                     self.tree(commit))
        bad = [f"{r[1]}:{','.join(map(str, r[2]))} — {r[3]}"
               for r in results if r[0] == "BAD"]
        return len(results), bad


# --- graph gate -------------------------------------------------------------

def error_objects(findings):
    """{(check, issue): set(str(object))} over error-severity findings.

    The gate must NOT compare raw fingerprints. fingerprint() hashes the
    object LIST (issue_corpus.py), and several checks put variable-length lists
    there — G04 puts the whole SCC. Breaking one edge of a 5-cycle leaves a
    4-cycle: different objects, different fingerprint, counted as a brand-new
    error. A strict improvement would be rejected as a regression. Comparing
    object MEMBERS per (check, issue) makes a shrinking list an improvement,
    which is what it is.
    """
    out = {}
    for f in findings:
        if f["severity"] != "error":
            continue
        out.setdefault((f["check"], f["issue"]), set()).update(
            str(o) for o in (f.get("objects") or []))
    return out


def new_errors(baseline, after):
    """Findings in `after` that are genuinely new: an unseen (check, issue), or
    new object members on a seen one."""
    out = []
    for key, objs in after.items():
        base = baseline.get(key)
        if base is None:
            out.append((key, objs))
        else:
            fresh = objs - base
            if fresh:
                out.append((key, fresh))
    return out


def referenced(corpus, n):
    """Every issue number n's machine block names, whatever the edge field."""
    iss = corpus.issues.get(n)
    if iss is None or not iss.machine:
        return set()
    from issue_corpus import edge_fields, parse_edge_field
    out = set()
    for field in edge_fields(iss.tier) or []:
        out.update(parse_edge_field(iss.machine, field)["numbers"])
    return out


def components(numbers, corpus):
    """Connected components of the edit graph, so one bad edit cannot hold
    unrelated repairs. Reciprocity repairs (a roster move and its mirror) stay
    in the same component, which is exactly the batch semantics the graph gate
    needs; everything else is isolated."""
    nums = set(numbers)
    adj = {n: set() for n in nums}
    for n in nums:
        for m in referenced(corpus, n) & nums:
            adj[n].add(m)
            adj[m].add(n)
    seen, out = set(), []
    for n in sorted(nums):
        if n in seen:
            continue
        stack, comp = [n], set()
        while stack:
            cur = stack.pop()
            if cur in comp:
                continue
            comp.add(cur)
            stack.extend(adj[cur] - comp)
        seen |= comp
        out.append(comp)
    return out


def overlay(corpus, bodies, vig, repo_root):
    """Run the graph validator with `bodies` ({n: text}) swapped in."""
    saved = {}
    for n, text in bodies.items():
        if n in corpus.issues:
            saved[n] = corpus.issues[n].body
            corpus.issues[n].body = text
    try:
        return vig.run(corpus, repo_root)
    finally:
        for n, b in saved.items():
            corpus.issues[n].body = b


def graph_gate(corpus, passed, vig, repo_root, baseline_findings=None):
    """(still_passing, holds, unattributed).

    Fast path: overlay everything at once; if nothing new appears, all pass in
    a single validator run. Only when something new DOES appear do we isolate
    per component to attribute it — so the expensive path is the rare one.
    """
    base = error_objects(baseline_findings if baseline_findings is not None
                         else vig.run(corpus, repo_root))
    all_bodies = {p["number"]: open(p["path"]).read() for p in passed}
    fresh = new_errors(base, error_objects(overlay(corpus, all_bodies, vig,
                                                   repo_root)))
    if not fresh:
        return passed, {}, []

    holds, unattributed = {}, []
    for comp in components(all_bodies, corpus):
        sub = {n: all_bodies[n] for n in comp}
        for (check, issue), objs in new_errors(
                base, error_objects(overlay(corpus, sub, vig, repo_root))):
            # Blame only issues in THIS component. The old code fell back to
            # blaming the entire batch when the finding's objects did not
            # intersect it — so one unattributable G10 re-fingerprint held all
            # 676 candidates with an unrelated message. An unattributable
            # finding must now hold NOTHING and be raised for a human.
            involved = ({issue} | {int(o) for o in objs if str(o).isdigit()}
                        ) & comp
            if not involved:
                unattributed.append(
                    f"{check} on #{issue} (objects {sorted(objs)[:4]}) appeared "
                    f"when overlaying component {sorted(comp)} but names none "
                    "of them — NOT attributed, nothing held")
                continue
            for n in involved:
                holds.setdefault(n, []).append(
                    f"graph gate: overlay introduces {check} on #{issue}"
                    + (f" (new: {sorted(objs)[:4]})" if objs else ""))
    still = [p for p in passed if p["number"] not in holds]
    return still, holds, unattributed


# --- mirror obligation ------------------------------------------------------

def parents_of(corpus, n):
    """Every issue a protocol comment on `n` must be mirrored onto.

    TRANSITIVE, and that is not an embellishment: task rule 9 mirrors a task's
    comment onto each feature whose requires_tasks lists it, and feature rule D
    extends the same chain up to serves_capstones. A one-level mirror posts an
    AMENDED:/REPLAN: comment on the feature, which H07 then reads as that
    feature's OWN protocol comment and demands be mirrored to its capstone --
    so mirroring one level manufactures the very finding it exists to prevent.
    Observed live: #264 gained an H07 after receiving a mirror from #416.
    """
    from issue_corpus import parse_edge_field

    def direct(m):
        iss = corpus.issues.get(m)
        if iss is None or not iss.machine:
            return []
        if iss.tier == "task":
            return [fn for fn, fi in corpus.issues.items()
                    if fi.tier == "feature" and fi.machine
                    and m in parse_edge_field(fi.machine,
                                              "requires_tasks")["numbers"]]
        if iss.tier == "feature":
            return [p for p in parse_edge_field(
                iss.machine, "serves_capstones")["numbers"]
                if p in corpus.issues]
        return []

    seen, stack = set(), list(direct(n))
    while stack:                      # capstones may nest, so guard the walk
        cur = stack.pop()
        if cur in seen or cur == n:
            continue
        seen.add(cur)
        stack.extend(direct(cur))
    return sorted(seen)


def mirror_body(child, prefix, comment_text):
    """The mirror comment posted on a parent. H07 matches on the prefix plus a
    #child mention, so keep it a pointer rather than a duplicate wall of text."""
    first = next((l.strip() for l in comment_text.split("\n")
                  if l.strip() and not l.strip().startswith("<!--")), "")
    first = first[len(prefix):].strip() if first.startswith(prefix) else first
    return (f"{prefix} mirrored from #{child}, whose roster entry this issue "
            f"carries (task rule 9 / feature rule D).\n\n"
            f"> {first[:400]}\n\n"
            f"The full amendment and its ledger live on #{child}.\n"
            + MARKER.format(n=child))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("scratchpad")
    ap.add_argument("repo_root")
    ap.add_argument("commit")
    ap.add_argument("results")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--snapshot", help="snapshot dir: enables the graph gate "
                    "and the live-drift guard")
    ap.add_argument("--bodies-dir", help="default <scratchpad>/migrated")
    ap.add_argument("--comment-dir", help="default = bodies dir")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--mirror", action="store_true",
                    help="also post rule-9/rule-D mirror comments on parents")
    ap.add_argument("--journal", help="default <scratchpad>/apply-journal.jsonl")
    ap.add_argument("--baseline-findings",
                    help="graph findings json from Phase A, reused as the "
                         "gate's baseline instead of re-running the validator")
    ap.add_argument("--pace", type=float, default=0.0,
                    help="minimum seconds between issues during --apply; the "
                         "token bucket already enforces 450/hr and 60/min")
    ap.add_argument("--max-consecutive-failures", type=int, default=8,
                    help="circuit breaker: abort the run after this many "
                         "consecutive write failures")
    ap.add_argument("--retry-backoff", default="60,180,600",
                    help="comma-separated seconds between write retries when "
                         "GitHub gives no Retry-After. Tests pass 0,0,0")
    args = ap.parse_args()

    SP, REPO, COMMIT = args.scratchpad, args.repo_root, args.commit
    bodies_dir = args.bodies_dir or f"{SP}/migrated"
    comment_dir = args.comment_dir or bodies_dir
    os.makedirs(SP, exist_ok=True)

    sys.path.insert(0, f"{REPO}/scripts")
    import verify_citations as vc
    from issue_corpus import BODY_EDIT_PREFIX, proves_absence

    corpus = vig = None
    if args.snapshot:
        import validate_issue_graph as vig_mod
        from issue_corpus import load_corpus
        vig = vig_mod
        corpus = load_corpus(args.snapshot)

    results = load_results(args.results, corpus)
    cites = Citations(REPO, vc)
    journal = Journal(args.journal or f"{SP}/apply-journal.jsonl")
    done = journal.replay()

    snap_bodies = ({n: i.body for n, i in corpus.issues.items()}
                   if corpus else None)
    pre_existing, pre_existing_vacuous = {}, []
    passed, held = [], []

    for r in results:
        n = r["number"]
        path = f"{bodies_dir}/{n}.md"
        reasons = []

        if not os.path.exists(path):
            held.append((n, ["no body written"]))
            continue
        body = open(path).read()
        commit = r.get("evidence_commit", COMMIT)

        # --- gate 1: size
        if len(body) > GH_LIMIT:
            reasons.append(f"body {len(body)} > GitHub limit {GH_LIMIT}")

        # --- gate 2: citations, as a DELTA against the pre-edit body
        # A body may cite a dead path deliberately, to record that it is
        # unrecoverable; and a one-line machine-block repair is not to blame
        # for a bad citation the body already carried. Hold only on what THIS
        # edit introduces.
        n_cites, bad = cites.check(commit, body)
        if bad:
            old = (snap_bodies or {}).get(n)
            base_bad = collections.Counter(
                cites.check(commit, old)[1]) if old is not None else \
                collections.Counter()
            introduced = list((collections.Counter(bad) - base_bad).elements())
            if introduced:
                reasons.append("fabricated/unresolvable citations INTRODUCED "
                               f"by this edit: {len(introduced)}")
                reasons += [f"  {b}" for b in introduced[:5]]
            else:
                pre_existing[n] = len(bad)

        # --- gate 3: vacuous evidence
        if n_cites == 0 and not proves_absence(body):
            old = (snap_bodies or {}).get(n)
            had = cites.check(commit, old)[0] > 0 if old is not None else None
            if had is None or had:
                reasons.append(
                    "zero file:line citations and no absence-proving search — "
                    "rule 1 requires evidence; body carries none")
            else:
                pre_existing_vacuous.append(n)

        # --- gate 4: scratchpad leaks
        leaks = re.findall(
            r"(?:^|[^\w/])((?:issues/\d+\.md)|(?:issue_\d+\.json)"
            r"|(?:body_\d+\.txt)|(?:/tmp/claude-\d+/[^\s`)\"']*))", body)
        if leaks:
            def committed(p):
                return p.startswith("/tmp/claude-") and run(
                    ["git", "-C", REPO, "grep", "-qF", p, commit]).returncode == 0
            real = [l for l in leaks if not committed(l)]
            if real:
                reasons.append(
                    f"leaks pipeline scratchpad paths into a public issue "
                    f"({len(real)} refs, e.g. {', '.join(sorted(set(real))[:5])})"
                    " — cite the issue (#584), not the cache file")

        # --- gate 5: template, against the POST-EDIT label set
        tier, kind = r["tier"], r.get("kind_label", "enhancement")
        live_labels = list(corpus.issues[n].labels) if corpus else []
        post = sorted(({l for l in live_labels if not l.startswith("tier:")}
                       | {f"tier:{tier}", kind}) - {"needs-template-fix"})
        cmd = ["python3", f"{REPO}/scripts/validate-issue-template.py",
               "--body-file", path, "--tier", tier]
        for l in post:
            cmd += ["--label", l]
        tg = run(cmd)
        if tg.returncode != 0:
            errs = [l.strip() for l in tg.stdout.split("\n")
                    if l.strip().startswith("-")]
            reasons.append("template validator FAILED")
            reasons += [f"  {e}" for e in errs[:5]]

        # --- gate 6: protocol comment
        comment_path = f"{comment_dir}/{n}.comment.md"
        comment_text = (open(comment_path).read()
                        if os.path.exists(comment_path) else None)
        if comment_text is not None:
            want = BODY_EDIT_PREFIX.get(tier)
            head = comment_text.lstrip()
            if want and not head.startswith(want):
                reasons.append(
                    f"protocol comment must start with {want} for a {tier} "
                    f"body edit (got {head[:24]!r})")
            if r.get("removes_claim") and not LEDGER_RE.search(comment_text):
                reasons.append(
                    "edit removes a claim but the comment carries no "
                    "Dropped/Retired ledger (task rule 9)")
        elif r.get("removes_claim"):
            reasons.append("edit removes a claim but no protocol comment was "
                           "written")

        if reasons:
            held.append((n, reasons))
            continue
        passed.append({"number": n, "path": path, "tier": tier, "kind": kind,
                       "comment": comment_path if comment_text else None,
                       "chars": len(body), "cites": n_cites,
                       "stale_tier_labels": [l for l in live_labels
                                             if l.startswith("tier:")
                                             and l != f"tier:{tier}"],
                       "drop_labels": ([l for l in live_labels
                                        if l.startswith("tier:")
                                        and l != f"tier:{tier}"]
                                       + (["needs-template-fix"]
                                          if "needs-template-fix" in live_labels
                                          else []))})

    # --- gate 7: graph, sharded by connected component
    unattributed = []
    if corpus is not None and passed:
        baseline = None
        if args.baseline_findings:
            with open(args.baseline_findings) as fh:
                baseline = json.load(fh)["findings"]
        passed, gholds, unattributed = graph_gate(corpus, passed, vig, REPO,
                                                  baseline)
        for n, why in gholds.items():
            held.append((n, why))

    print(f"gated {len(results)}  ->  PASS {len(passed)}   HELD {len(held)}\n")
    if unattributed:
        print("  !! UNATTRIBUTED graph findings — nothing held for these, but "
              "a human must look:")
        for u in unattributed:
            print(f"     {u}")
        print()
    if pre_existing_vacuous:
        print(f"  note: {len(pre_existing_vacuous)} issue(s) carry ZERO "
              "citations and no absence proof — pre-existing, needing their "
              "own repair: " + ", ".join(f"#{n}" for n in
                                         sorted(pre_existing_vacuous)))
        print()
    if pre_existing:
        print(f"  note: {len(pre_existing)} issue(s) carry "
              f"{sum(pre_existing.values())} PRE-EXISTING bad citation(s), not "
              "introduced by this edit:")
        for k in sorted(pre_existing)[:10]:
            print(f"    #{k}: {pre_existing[k]}")
        print()
    for n, why in held:
        print(f"  HELD #{n}")
        for w in why:
            print(f"        {w}")

    if not args.apply:
        print("\n(dry run — pass --apply to post)")

    applied, failed, drifted, skipped, mirrored = [], [], [], [], 0
    lock = None
    if args.apply:
        lock = ApplyLock(f"{SP}/.apply.lock")
        lock.__enter__()
        print()
        snap_index = corpus.meta.get("index", {}) if corpus else {}
        pacer = Pacer(floor=args.pace)
        backoff = [float(x) for x in args.retry_backoff.split(",") if x != ""]
        consecutive = 0

        def write(kind, n, cmd, **extra):
            """One paced, journalled, retrying content-creating request."""
            nonlocal consecutive
            journal.record(issue=n, event=kind, phase="start", **extra)
            for attempt in range(len(backoff) + 1):
                pacer.acquire()
                res = run(cmd, cwd=REPO)
                if res.returncode == 0:
                    journal.record(issue=n, event=kind, phase="done", ok=True,
                                   **extra)
                    consecutive = 0
                    return res
                delay = retry_delay(res.stderr)
                if delay:
                    pacer.penalize(delay)
                elif attempt < len(backoff):
                    time.sleep(backoff[attempt])
            journal.record(issue=n, event=kind, phase="done", ok=False,
                           error=res.stderr.strip()[:200], **extra)
            consecutive += 1
            return res

        for p in passed:
            n = p["number"]
            if consecutive >= args.max_consecutive_failures:
                print(f"  CIRCUIT BREAKER: {consecutive} consecutive write "
                      "failures — aborting rather than burning the backlog")
                break

            state = done.get(n, {})
            body_text = open(p["path"]).read()

            # --- drift guard, three-way
            need_body = True
            if snap_index:
                live = run_bytes(["gh", "api",
                                  f"repos/{args.repo}/issues/{n}",
                                  "--jq", ".body"], cwd=REPO)
                if live.returncode != 0:
                    failed.append((n, "drift check fetch failed: "
                                   + live.stderr.decode("utf-8", "replace")
                                   .strip()[:150]))
                    continue
                # jq appends exactly ONE newline; the body's own trailing
                # newlines are real content, so strip only jq's.
                raw = live.stdout
                if raw.endswith(b"\n"):
                    raw = raw[:-1]
                live_sha = hashlib.sha256(raw).hexdigest()
                snap_sha = snap_index.get(str(n), {}).get("body_sha256")
                new_sha = hashlib.sha256(body_text.encode()).hexdigest()
                if live_sha == new_sha:
                    need_body = False       # we already applied it
                    print(f"  resume  #{n}: body already applied")
                elif snap_sha and live_sha != snap_sha:
                    drifted.append(n)
                    print(f"  DRIFT   #{n}: live body matches neither the "
                          "snapshot nor our edit — held, re-audit")
                    continue
                elif not snap_sha:
                    failed.append((n, "no snapshot hash — refusing an "
                                      "unguarded write"))
                    continue

            if need_body and not state.get("body_applied"):
                cmd = ["gh", "issue", "edit", str(n),
                       "--body-file", p["path"],
                       "--add-label", f"tier:{p['tier']}",
                       "--add-label", p["kind"]]
                for l in p["drop_labels"]:
                    cmd += ["--remove-label", l]
                res = write("body", n, cmd)
                if res.returncode != 0:
                    failed.append((n, res.stderr.strip()[:200]))
                    print(f"  FAILED  #{n}: {res.stderr.strip()[:200]}")
                    continue
                applied.append(n)
                print(f"  applied #{n}  ({p['chars']} chars, "
                      f"{p['cites']} citations"
                      + (f", -{len(p['drop_labels'])} stale labels"
                         if p["drop_labels"] else "") + ")")
            else:
                skipped.append(n)

            comment_done = state.get("comment_applied")
            if (p["comment"] and not comment_done
                    and "comment" in (state.get("unknown") or set())):
                # journal is ambiguous for this issue -- ask GitHub instead of
                # guessing. The marker is in every comment we post.
                chk = run(["gh", "api",
                           f"repos/{args.repo}/issues/{n}/comments",
                           "--paginate", "--jq",
                           f'[.[]|select(.body|contains("{MARKER.format(n=n)}"))]'
                           "|length"], cwd=REPO)
                if chk.returncode == 0 and chk.stdout.strip().isdigit() \
                        and int(chk.stdout.strip()) > 0:
                    comment_done = True
                    print(f"  resume  #{n}: comment already posted")

            if p["comment"] and not comment_done:
                text = open(p["comment"]).read()
                if MARKER.format(n=n) not in text:
                    text += "\n" + MARKER.format(n=n)
                    with open(p["comment"], "w") as fh:
                        fh.write(text)
                cres = write("comment", n,
                             ["gh", "issue", "comment", str(n),
                              "--body-file", p["comment"]])
                if cres.returncode != 0:
                    failed.append((n, "PROTOCOL COMMENT FAILED after body "
                                   "edit: " + cres.stderr.strip()[:150]))
                    print(f"  COMMENT-FAILED #{n} — body edited but its "
                          "AMENDED/REPLAN comment did not post; fix by hand")
                    continue
                print(f"  commented #{n}")

                if args.mirror and corpus is not None:
                    prefix = BODY_EDIT_PREFIX.get(p["tier"], "AMENDED:")
                    for par in parents_of(corpus, n):
                        if par in state.get("mirrored", set()):
                            continue
                        mp = f"{SP}/.mirror-{n}-{par}.md"
                        with open(mp, "w") as fh:
                            fh.write(mirror_body(n, prefix, text))
                        mres = write("mirror", n,
                                     ["gh", "issue", "comment", str(par),
                                      "--body-file", mp], parent=par)
                        os.unlink(mp)
                        if mres.returncode == 0:
                            mirrored += 1
                        else:
                            failed.append((n, f"mirror to #{par} failed: "
                                           + mres.stderr.strip()[:120]))

    if lock is not None:
        lock.__exit__(None, None, None)

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    report = {"passed": [p["number"] for p in passed],
              "held": {str(n): w for n, w in held},
              "unattributed": unattributed,
              "applied": applied, "resumed_skipped": skipped,
              "drifted": drifted, "mirrors_posted": mirrored,
              "apply_failed": {str(n): e for n, e in failed},
              "journal": journal.path}
    out = f"{SP}/gate-report-{stamp}-{os.path.basename(args.results)}"
    with open(out, "w") as fh:
        json.dump(report, fh, indent=1)
    print(f"\nwrote {out}")
    if args.apply:
        print(f"applied {len(applied)}   resumed-skipped {len(skipped)}   "
              f"apply-failed {len(failed)}   held {len(held)}   "
              f"drifted {len(drifted)}   mirrors {mirrored}")
    return 1 if (held or failed or drifted) else 0


if __name__ == "__main__":
    sys.exit(main())
