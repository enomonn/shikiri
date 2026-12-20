"""GitHub automation for Shikiri: a scorecard of AI code reviewers that
fills itself in.

How it works
------------
1. **Claim.** An AI reviewer ends its PR review (or a PR comment) with
   one line::

       shikiri: bug_free=0.8

2. **Register at merge.** When the PR is merged, `register` reads every
   review and comment made *before the merge* and registers each
   reviewer's last claim in the ledger. Reviewers listed in the config
   who made no claim get a `no_claim` entry, so skipping hard PRs shows
   up on the scorecard instead of quietly improving it.

3. **Judge later.** Once a day, `judge` looks at PRs whose waiting
   window (default 7 days) has ended and records what happened, from
   signals GitHub already has: the merge was reverted, or an issue
   labelled `bug` references the PR. The judge is a program with its
   own actor name; a reviewer can never record the outcome of its own
   claim.

4. **Report.** `report` writes a Markdown scorecard: Brier score, skill
   against simply predicting the base rate, calibration, and coverage.

Honest limits
-------------
* "No revert and no bug issue within the window" is not proof that a PR
  was bug-free. It is a cheap, automatic, consistent signal.
* Issue comments edited after the merge are refused. GitHub's REST API
  does not expose edit times for review bodies, so an edit to a review
  after merge is not detected here (GitHub's UI does show it as edited).

Standard library only. Uses the GitHub REST API with $GITHUB_TOKEN.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from shikiri import Ledger

DEFAULT_CONFIG = {
    "reviewers": [],          # logins expected to claim on every merged PR
    "prediction": "bug_free",  # the one prediction name that is read
    "window_days": 7,
    "bug_label": "bug",
    "judge": "shikiri-judge",
}

MIN_OUTCOMES = 20  # below this, the report warns that it is too early


# ---------------------------------------------------------------------------
# Config, time, claim parsing
# ---------------------------------------------------------------------------

def load_config(path: str | Path | None) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if path and Path(path).exists():
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("config must be a JSON object")
        unknown = set(data) - set(DEFAULT_CONFIG)
        if unknown:
            raise ValueError(f"unknown config keys: {sorted(unknown)}")
        cfg.update(data)
    if not (isinstance(cfg["reviewers"], list)
            and all(isinstance(r, str) and r for r in cfg["reviewers"])):
        raise ValueError("reviewers must be a list of GitHub logins")
    if not re.fullmatch(r"[A-Za-z_][\w-]{0,99}", str(cfg["prediction"])):
        raise ValueError("prediction must be a simple name like bug_free")
    if (isinstance(cfg["window_days"], bool)
            or not isinstance(cfg["window_days"], (int, float))
            or not 0 < cfg["window_days"] <= 365):
        raise ValueError("window_days must be between 0 and 365")
    if cfg["judge"] in cfg["reviewers"]:
        raise ValueError("the judge cannot also be a reviewer")
    return cfg


def parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_CLAIM = re.compile(
    r"^\s*shikiri:\s*([A-Za-z_][\w-]*)\s*=\s*([0-9]*\.?[0-9]+)\s*(%?)\s*$",
    re.IGNORECASE)


def parse_claim(text: str, name: str) -> float | None:
    """The last `shikiri: <name>=<p>` line outside code fences, as a
    probability, or None. Accepts 0.8 or 80%. Other names are ignored,
    so a reviewer cannot invent an easier question."""
    value = None
    fenced = False
    for line in (text or "").splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        m = _CLAIM.match(line)
        if not m or m.group(1).lower() != name.lower():
            continue
        p = float(m.group(2))
        if m.group(3):
            p /= 100.0
        if 0.0 <= p <= 1.0:
            value = p
    return value


# ---------------------------------------------------------------------------
# GitHub REST client (tiny, injectable for tests)
# ---------------------------------------------------------------------------

class GitHub:
    def __init__(self, token: str | None = None,
                 api: str = "https://api.github.com"):
        self.token = token or os.environ.get("GITHUB_TOKEN", "")
        self.api = os.environ.get("GITHUB_API_URL", api).rstrip("/")

    def get(self, path: str, params: dict | None = None):
        url = f"{self.api}/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "shikiri",
            **({"Authorization": f"Bearer {self.token}"} if self.token else {}),
        })
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))

    def paginate(self, path: str, params: dict | None = None, limit: int = 3000):
        params = dict(params or {}, per_page=100)
        page, seen = 1, 0
        while seen < limit:
            items = self.get(path, dict(params, page=page))
            if not items:
                return
            for it in items:
                yield it
                seen += 1
            if len(items) < 100:
                return
            page += 1


# ---------------------------------------------------------------------------
# 1. Register claims when a PR is merged
# ---------------------------------------------------------------------------

def _claims_before_merge(gh, repo, number, merged_at, head_sha, cfg):
    """Return ({login: claim}, refused) using only text that existed
    before the merge and was about the code that was merged.

    A review must be on the PR's final head commit. A comment (which
    names no commit) must come after the last commit was made. A claim
    about code that later changed is refused, so the reviewer counts as
    missing unless it claimed again on the final code."""
    claims, refused = {}, []
    sources = []
    last_commit_at = None
    for c in gh.paginate(f"repos/{repo}/pulls/{number}/commits"):
        d = ((c.get("commit") or {}).get("committer") or {}).get("date")
        if d and (last_commit_at is None or parse_time(d) > last_commit_at):
            last_commit_at = parse_time(d)
    for r in gh.paginate(f"repos/{repo}/pulls/{number}/reviews"):
        login = (r.get("user") or {}).get("login")
        if r.get("submitted_at") and login:
            sources.append(("review", r["id"], login, r["submitted_at"], None,
                            r.get("body") or "", r.get("commit_id")))
    for c in gh.paginate(f"repos/{repo}/issues/{number}/comments"):
        login = (c.get("user") or {}).get("login")
        if login:
            sources.append(("comment", c["id"], login, c["created_at"],
                            c.get("updated_at"), c.get("body") or "", None))
    for kind, sid, login, at, updated, body, commit in sorted(
            sources, key=lambda s: s[3]):
        p = parse_claim(body, cfg["prediction"])
        if p is None:
            continue
        if parse_time(at) > merged_at:
            refused.append({"login": login, "id": sid, "reason": "after merge"})
            continue
        if updated and parse_time(updated) > merged_at:
            refused.append({"login": login, "id": sid,
                            "reason": "edited after merge"})
            continue
        if kind == "review" and commit and head_sha and commit != head_sha:
            refused.append({"login": login, "id": sid,
                            "reason": "reviewed an older commit"})
            continue
        if ((kind == "comment" or not commit) and last_commit_at
                and parse_time(at) < last_commit_at):
            refused.append({"login": login, "id": sid,
                            "reason": "made before the last commit"})
            continue
        if login == cfg["judge"]:
            refused.append({"login": login, "id": sid,
                            "reason": "the judge cannot make claims"})
            continue
        claims[login] = {"p": p, "source": {
            "type": kind, "id": sid, "at": at, "commit": commit,
            "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}}
    return claims, refused


def _same_pr(e, repo, number) -> bool:
    s = e["payload"].get("subject") or {}
    return s.get("repo") == repo and s.get("pr") == number


def _pr_entries(entries, repo, number):
    return [e for e in entries if e["kind"] in ("register", "no_claim")
            and _same_pr(e, repo, number)]


def register_merged_pr(gh, ledger: Ledger, cfg: dict, repo: str,
                       number: int) -> dict:
    """Register a merged PR's claims and missing marks.

    The judging terms and the list of expected reviewers are fixed per
    PR by the first run that records anything for it. Every later run
    for the same PR (a re-run, the daily sweep, a run that resumes after
    a crash) reuses them, even if the config has changed since, so all
    reviewers of one PR are judged under the same terms."""
    for _ in range(3):
        try:
            return _register_once(gh, ledger, cfg, repo, number)
        except _TermsMoved:
            continue   # another run fixed this PR first; retry with its terms
    raise RuntimeError(f"terms for {repo}#{number} keep changing; retry later")


class _TermsMoved(Exception):
    pass


def _fixed(entry, cfg):
    """(terms, reviewers) fixed by a PR's first record."""
    subj = entry["payload"]["subject"]
    terms = {k: _terms(subj, cfg)[k] for k in _TERM_KEYS}
    return terms, sorted(subj.get("reviewers", cfg["reviewers"]))


def _register_once(gh, ledger, cfg, repo, number):
    pr = gh.get(f"repos/{repo}/pulls/{number}")
    if not pr.get("merged_at"):
        return {"pr": number, "skipped": "not merged"}
    fresh = Ledger(ledger.path).entries if ledger.path else ledger.entries
    earlier = _pr_entries(fresh, repo, number)
    if earlier:
        terms, reviewers = _fixed(earlier[0], cfg)
    else:
        terms = {k: cfg[k] for k in _TERM_KEYS}
        reviewers = sorted(cfg["reviewers"])
    eff = {**cfg, **terms}
    merged_at = parse_time(pr["merged_at"])
    head_sha = (pr.get("head") or {}).get("sha")
    claims, refused = _claims_before_merge(gh, repo, number, merged_at,
                                           head_sha, eff)
    subject_base = {"kind": "pr", "repo": repo, "pr": number,
                    "merge_sha": pr.get("merge_commit_sha"),
                    "head_sha": head_sha,
                    "base": (pr.get("base") or {}).get("ref"),
                    "merged_at": iso(merged_at),
                    "terms": terms, "reviewers": sorted(reviewers)}

    def same_terms(entries):
        # Inside the ledger lock: the PR's *first* record is the
        # reference. If another run made it meanwhile with other terms or
        # another reviewer list, start over with those. Later records are
        # not compared, so a ledger an older version left mixed does not
        # block new runs.
        mine = _pr_entries(entries, repo, number)
        if mine and _fixed(mine[0], cfg) != (terms, reviewers):
            raise _TermsMoved()

    result = {"pr": number, "registered": [], "already": [],
              "no_claim": [], "refused": refused}
    for login, c in sorted(claims.items()):
        def check(entries, login=login):
            same_terms(entries)
            # One decision per reviewer per PR: a claim, or a "missing"
            # mark. Whichever was recorded first stands.
            if any((e["kind"] == "register" and e["actor"] == login)
                   or (e["kind"] == "no_claim"
                       and e["payload"].get("reviewer") == login)
                   for e in _pr_entries(entries, repo, number)):
                raise _Duplicate()
        try:
            e = ledger.register(
                login, f"{repo}#{number} is bug-free",
                {terms["prediction"]: c["p"]},
                subject={**subject_base, "source": c["source"]}, check=check)
            result["registered"].append({"actor": login, "seq": e["seq"],
                                         terms["prediction"]: c["p"]})
        except _Duplicate:
            result["already"].append(login)
    for login in sorted(set(reviewers) - set(claims)):
        def check(entries, login=login):
            same_terms(entries)
            if any(e["actor"] == login or e["payload"].get("reviewer") == login
                   for e in _pr_entries(entries, repo, number)):
                raise _Duplicate()
        try:
            ledger._append("no_claim", "shikiri-github",
                           {"reviewer": login, "subject": subject_base},
                           check=check)
            result["no_claim"].append(login)
        except _Duplicate:
            pass
    return result


class _Duplicate(Exception):
    pass


def sweep(gh, ledger: Ledger, cfg: dict, repo: str, days: float = 14,
          now: datetime | None = None) -> list:
    """Register recently merged PRs that the on-merge run missed (GitHub
    drops queued runs when several merges land at once). Only text from
    before each merge is used, so registering late changes nothing."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    # Every recent merge is re-run, not only ones never seen: a run that
    # stopped half way (some claims recorded, others not) gets completed.
    # Re-running is safe: each reviewer gets at most one record per PR.
    done = []
    for pr in gh.paginate(f"repos/{repo}/pulls",
                          {"state": "closed", "sort": "updated",
                           "direction": "desc"}):
        if parse_time(pr["updated_at"]) < cutoff:
            break
        if pr.get("merged_at") and parse_time(pr["merged_at"]) >= cutoff:
            try:
                r = register_merged_pr(gh, ledger, cfg, repo, pr["number"])
            except RuntimeError as err:     # reported, never blocks the rest
                done.append({"pr": pr["number"], "error": str(err)})
                continue
            if r.get("registered") or r.get("no_claim"):
                done.append(r)
    return done


# ---------------------------------------------------------------------------
# 2. Judge outcomes once the window has passed
# ---------------------------------------------------------------------------

def _ref_pattern(repo: str, number: int, sha: str | None):
    alts = [rf"(?<![\w/#])#{number}(?!\d)",
            re.escape(f"{repo}#{number}") + r"(?!\d)",
            re.escape(f"github.com/{repo}/pull/{number}") + r"(?!\d)"]
    if sha:
        alts.append(re.escape(sha[:7]) + r"[0-9a-f]*")
    return re.compile("|".join(alts), re.IGNORECASE)


def find_signals(gh, repo: str, subject: dict, window_end: datetime,
                 cfg: dict) -> dict:
    number, sha = subject["pr"], subject.get("merge_sha")
    merged_at = parse_time(subject["merged_at"])
    reverted_by = []
    if sha:
        params = {"since": iso(merged_at), "until": iso(window_end)}
        if subject.get("base"):
            params["sha"] = subject["base"]
        needles = (f"This reverts commit {sha}", f"Reverts {repo}#{number}")
        for c in gh.paginate(f"repos/{repo}/commits", params):
            msg = (c.get("commit") or {}).get("message") or ""
            if any(n in msg for n in needles):
                reverted_by.append(c["sha"])
    ref = _ref_pattern(repo, number, sha)
    bug_issues = []
    for it in gh.paginate(f"repos/{repo}/issues",
                          {"labels": cfg["bug_label"], "state": "all",
                           "since": iso(merged_at)}):
        if "pull_request" in it:
            continue
        created = parse_time(it["created_at"])
        if not merged_at <= created <= window_end:
            continue
        if ref.search(f"{it.get('title') or ''}\n{it.get('body') or ''}"):
            bug_issues.append(it["number"])
    return {"window_end": iso(window_end),
            "checked": ["revert", f"issue labelled {cfg['bug_label']}"],
            "reverted_by": sorted(reverted_by),
            "bug_issues": sorted(bug_issues)}


def _terms(subject: dict, cfg: dict) -> dict:
    """Judging terms recorded with the claim; config only for old entries."""
    t = dict(subject.get("terms") or {})
    for k in ("prediction", "window_days", "bug_label", "judge"):
        t.setdefault(k, cfg[k])
    return t


def judge(gh, ledger: Ledger, cfg: dict, repo: str,
          now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    judged = {e["payload"]["registration"] for e in ledger.entries
              if e["kind"] == "outcome"}
    by_pr: dict[tuple, list] = {}
    for e in ledger.entries:
        s = e["payload"].get("subject") or {}
        if (e["kind"] == "register" and s.get("kind") == "pr"
                and s.get("repo") == repo and e["seq"] not in judged
                and _terms(s, cfg)["prediction"] in e["payload"]["predictions"]):
            # Grouped by PR *and* terms: claims recorded under different
            # terms (e.g. by an older version) are judged separately.
            by_pr.setdefault((s["pr"], _terms_key(_terms(s, cfg))), []).append(e)
    result = {"judged": [], "waiting": []}
    for (number, _), regs in sorted(by_pr.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
        subject = regs[0]["payload"]["subject"]
        terms = _terms(subject, cfg)       # as fixed when the claims were made
        window_end = (parse_time(subject["merged_at"])
                      + timedelta(days=terms["window_days"]))
        if window_end > now:
            result["waiting"].append({"pr": number, "due": iso(window_end)})
            continue
        ev = find_signals(gh, repo, subject, window_end, terms)
        ok = not (ev["reverted_by"] or ev["bug_issues"])
        name = terms["prediction"]
        for e in regs:
            try:
                ledger.record_outcome(terms["judge"], e["seq"], {name: ok},
                                      authorized={terms["judge"]}, evidence=ev)
                result["judged"].append({"pr": number, "actor": e["actor"],
                                         name: ok})
            except ValueError as err:
                if "already recorded" not in str(err):
                    raise
    return result


# ---------------------------------------------------------------------------
# 3. Report
# ---------------------------------------------------------------------------

_BINS = [(0.0, 0.5), (0.5, 0.7), (0.7, 0.9), (0.9, 1.0001)]


_TERM_KEYS = ("prediction", "window_days", "bug_label", "judge")


def _terms_key(t: dict) -> tuple:
    return tuple(t[k] for k in _TERM_KEYS)


def scorecard(ledger: Ledger, cfg: dict, repo: str | None = None) -> dict:
    """Scores grouped by judging terms. Claims judged under different
    terms (another window, label or prediction) are never mixed into
    one score: each set of terms gets its own table and base rate.
    The group matching the current config comes first."""
    outcomes = {e["payload"]["registration"]: e for e in ledger.entries
                if e["kind"] == "outcome"}
    groups: dict[tuple, dict] = {}

    def group(subject):
        t = _terms(subject, cfg)
        return groups.setdefault(_terms_key(t), {"terms": t, "rows": {},
                                                 "pr_results": {}})

    for e in ledger.entries:
        subj = e["payload"].get("subject") or {}
        if subj.get("kind") != "pr" or (repo is not None and subj.get("repo") != repo):
            continue
        if e["kind"] == "register":
            g = group(subj)
            n = g["terms"]["prediction"]
            if n not in e["payload"]["predictions"]:
                continue
            r = g["rows"].setdefault(e["actor"], {"claims": 0, "missing": 0, "pairs": []})
            r["claims"] += 1
            o = outcomes.get(e["seq"])
            if o is not None:
                y = o["payload"]["outcomes"][n]
                r["pairs"].append((e["payload"]["predictions"][n], y))
                g["pr_results"][subj["pr"]] = y
        elif e["kind"] == "no_claim":
            g = group(subj)
            g["rows"].setdefault(e["payload"]["reviewer"],
                                 {"claims": 0, "missing": 0, "pairs": []})["missing"] += 1
    current = _terms_key(_terms({}, cfg))
    out = []
    for key in sorted(groups, key=lambda k: (k != current, str(k))):
        g = groups[key]
        res = g["pr_results"]
        # Reference forecast: always predict this group's base rate.
        base = (sum(res.values()) / len(res)) if res else None
        reviewers = {}
        for actor, r in sorted(g["rows"].items()):
            pairs = r["pairs"]
            row = {"claims": r["claims"], "missing": r["missing"],
                   "judged": len(pairs),
                   "coverage": round(r["claims"] / (r["claims"] + r["missing"]), 3)
                   if r["claims"] + r["missing"] else None}
            if pairs:
                bs = sum((p - y) ** 2 for p, y in pairs) / len(pairs)
                ref = sum((base - y) ** 2 for _, y in pairs) / len(pairs)
                row["brier"] = round(bs, 4)
                row["skill"] = round(1 - bs / ref, 3) if ref > 0 else None
                cal = []
                for lo, hi in _BINS:
                    bn = [(p, y) for p, y in pairs if lo <= p < hi]
                    if bn:
                        cal.append({"range": f"{lo:.1f}-{min(hi, 1.0):.1f}",
                                    "n": len(bn),
                                    "said": round(sum(p for p, _ in bn) / len(bn), 3),
                                    "was": round(sum(y for _, y in bn) / len(bn), 3)})
                row["calibration"] = cal
            reviewers[actor] = row
        out.append({"terms": g["terms"], "current": key == current,
                    "base_rate": None if base is None else round(base, 3),
                    "judged_prs": len(res), "reviewers": reviewers})
    return {"groups": out}


def _group_markdown(g: dict) -> list:
    t = g["terms"]
    lines = []
    if g["base_rate"] is not None:
        lines.append(f"Judged PRs: {g['judged_prs']}. Base rate of "
                     f"`{t['prediction']}`: {g['base_rate']:.0%}.")
    else:
        lines.append("No outcomes yet.")
    lines += ["",
              "| Reviewer | Claims | Missing | Judged | Brier (lower is better) "
              "| Skill vs base rate |",
              "|---|---|---|---|---|---|"]
    for actor, r in g["reviewers"].items():
        skill = r.get("skill")
        lines.append(
            f"| `{actor}` | {r['claims']} | {r['missing']} | {r['judged']} | "
            f"{r.get('brier', '–')} | "
            f"{'–' if skill is None else f'{skill:+.3f}'} |")
    lines.append("")
    for actor, r in g["reviewers"].items():
        if r["judged"] and r["judged"] < MIN_OUTCOMES:
            lines.append(f"- ⚠️ `{actor}`: only {r['judged']} judged claims. "
                         f"Too few to judge (wait for {MIN_OUTCOMES}+).")
        for c in r.get("calibration", []):
            lines.append(f"- `{actor}` said {c['said']:.0%} → was right "
                         f"{c['was']:.0%} of the time (n={c['n']}, "
                         f"range {c['range']})")
    return lines


def report_markdown(card: dict, cfg: dict) -> str:
    lines = ["# Shikiri scorecard: AI code reviewers", ""]
    if not card["groups"]:
        lines.append("No claims yet.")
    for g in card["groups"]:
        t = g["terms"]
        if g["current"]:
            head = "Current terms"
        elif len(card["groups"]) > 1:
            head = "Earlier terms (scored separately, not comparable with other tables)"
        else:
            head = "Earlier terms (the config has changed since)"
        lines += [f"## {head}: `{t['prediction']}`, {t['window_days']}-day window, "
                  f"label `{t['bug_label']}`", ""]
        lines += _group_markdown(g)
        lines.append("")
    lines += ["Skill > 0: better than always predicting the base rate. "
              "Skill ≤ 0: no better than not reviewing at all. "
              "Missing: merged PRs where a listed reviewer made no claim on "
              "the final code.",
              "",
              "Outcome = no revert and no issue with the label referencing the "
              "PR within the window. That is a signal, not proof."]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI (used by the GitHub Action)
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="shikiri-github",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("--ledger", default="shikiri-ledger.jsonl")
    ap.add_argument("--config", default=".github/shikiri.json")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("register", help="register claims of merged PRs")
    p.add_argument("--pr", type=int,
                   help="PR number (default: the PR in the GitHub event, or, "
                        "on a push event, every PR merged recently)")
    p.add_argument("--days", type=float, default=2,
                   help="look-back for the push-event case (default: %(default)s)")
    p = sub.add_parser("judge", help="record outcomes whose window has passed "
                       "(first registers any merged PRs that were missed)")
    p.add_argument("--no-sweep", action="store_true")
    p = sub.add_parser("report", help="write the Markdown scorecard")
    p.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    try:
        if not args.repo or "/" not in args.repo:
            raise ValueError("--repo owner/name is required")
        cfg = load_config(args.config)
        ledger = Ledger(args.ledger)
        gh = GitHub()
        if args.cmd == "register":
            number = args.pr
            if number is None and os.environ.get("GITHUB_EVENT_PATH"):
                ev = json.loads(Path(os.environ["GITHUB_EVENT_PATH"])
                                .read_text(encoding="utf-8"))
                number = (ev.get("pull_request") or {}).get("number")
            if number is not None:
                print(json.dumps(register_merged_pr(gh, ledger, cfg, args.repo, number)))
            else:
                # Push to the base branch (the recommended trigger): register
                # every recently merged PR. Idempotent, so overlapping runs
                # and re-runs add nothing twice.
                print(json.dumps({"swept": sweep(gh, ledger, cfg, args.repo,
                                                 days=args.days)}))
        elif args.cmd == "judge":
            swept = [] if args.no_sweep else sweep(gh, ledger, cfg, args.repo)
            print(json.dumps({"swept": swept,
                              **judge(gh, ledger, cfg, args.repo)}))
        else:
            md = report_markdown(scorecard(ledger, cfg, args.repo), cfg)
            if args.out:
                Path(args.out).write_text(md, encoding="utf-8")
            print(md)
    except (ValueError, KeyError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
