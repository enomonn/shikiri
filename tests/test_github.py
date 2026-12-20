"""Tests for the GitHub automation, against a fake GitHub API.

Covers the ways a scorecard could be made to lie: claims made or edited
after the merge, a reviewer grading itself, cherry-picking easy PRs,
inventing an easier question, look-alike PR numbers, late bug reports,
and duplicate records from re-runs. The last test runs the real Action
script end to end against a local HTTP fake and a local git remote."""
import json
import os
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import shikiri_github as sg  # noqa: E402
from shikiri import BarrierViolation, Ledger  # noqa: E402

REPO = "acme/app"
T0 = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)


def ts(hours):
    return sg.iso(T0 + timedelta(hours=hours))


class FakeGitHub:
    """Serves the few REST endpoints shikiri_github uses."""

    def __init__(self):
        self.pulls, self.reviews, self.comments = {}, {}, {}
        self.commits, self.issues = [], []

    def add_pr(self, n, merged_h=0, base="main", reviews=(), comments=(),
               pushes=((f"head", -100),)):
        """pushes: (sha, hour) of each commit; the last one is the head.
        reviews: (login, hour, body) or (login, hour, body, commit_sha)."""
        head = pushes[-1][0] if pushes else None
        self.pulls[n] = {"number": n, "merged_at": None if merged_h is None else ts(merged_h),
                         "updated_at": ts(merged_h or 0),
                         "merge_commit_sha": f"{n:04d}abcdef0123456789abcdef0123456789abcd",
                         "head": {"sha": head}, "base": {"ref": base}}
        self.pr_commits = getattr(self, "pr_commits", {})
        self.pr_commits[n] = [{"sha": sha, "commit": {"committer": {"date": ts(h)}}}
                              for sha, h in pushes]
        self.reviews[n] = [{"id": 1000 * n + i, "user": {"login": r[0]},
                            "submitted_at": ts(r[1]), "body": r[2],
                            "commit_id": r[3] if len(r) > 3 else head}
                           for i, r in enumerate(reviews)]
        self.comments[n] = [{"id": 2000 * n + i, "user": {"login": u},
                             "created_at": ts(h), "updated_at": ts(e if e is not None else h),
                             "body": b}
                            for i, (u, h, b, e) in enumerate(comments)]

    def get(self, path, params=None):
        rest = path.strip("/").split("/")[3:]       # after repos/<owner>/<name>
        if rest[0] == "pulls" and len(rest) == 2:
            return self.pulls[int(rest[1])]
        raise KeyError(path)

    def paginate(self, path, params=None):
        params = params or {}
        rest = path.strip("/").split("/")[3:]
        if rest == ["pulls"]:
            return sorted(self.pulls.values(), key=lambda p: p["updated_at"], reverse=True)
        if rest[0] == "pulls" and rest[2:] == ["commits"]:
            return self.pr_commits.get(int(rest[1]), [])
        if rest[0] == "pulls" and rest[2:] == ["reviews"]:
            return self.reviews.get(int(rest[1]), [])
        if rest[0] == "issues" and rest[2:] == ["comments"]:
            return self.comments.get(int(rest[1]), [])
        if rest == ["commits"]:
            return [c for c in self.commits
                    if params["since"] <= c["date"] <= params["until"]
                    and c.get("branch", "main") == params.get("sha", "main")]
        if rest == ["issues"]:
            return [i for i in self.issues
                    if params["labels"] in i["labels"] and i["updated_at"] >= params["since"]]
        raise KeyError(path)


def cfg(**kw):
    c = dict(sg.DEFAULT_CONFIG)
    c.update(kw)
    return c


def ledger():
    return Ledger(Path(tempfile.mkdtemp()) / "l.jsonl")


def test_parse_claim():
    P = sg.parse_claim
    assert P("Looks fine.\nshikiri: bug_free=0.8", "bug_free") == 0.8
    assert P("SHIKIRI: Bug_Free = 85%", "bug_free") == 0.85
    assert P("shikiri: bug_free=.9", "bug_free") == 0.9
    assert P("shikiri: bug_free=0.3\nshikiri: bug_free=0.6", "bug_free") == 0.6  # last wins
    assert P("shikiri: bug_free=1.4", "bug_free") is None                        # not a probability
    assert P("shikiri: compiles=0.99", "bug_free") is None                       # no easier question
    assert P("say `shikiri: bug_free=0.8` at the end", "bug_free") is None       # not its own line
    assert P("```\nshikiri: bug_free=0.99\n```", "bug_free") is None             # quoted example
    assert P("```\nx\n```\nshikiri: bug_free=0.7", "bug_free") == 0.7
    assert P(None, "bug_free") is None


def test_register_uses_only_text_from_before_the_merge():
    gh = FakeGitHub()
    gh.add_pr(7, merged_h=10,
              reviews=[("coderabbitai[bot]", 2, "LGTM\nshikiri: bug_free=0.9"),
                       ("late-bot", 11, "shikiri: bug_free=0.99")],
              comments=[("copilot", 3, "shikiri: bug_free=70%", None),
                        ("editor-bot", 4, "shikiri: bug_free=0.95", 12),  # edited later
                        ("shikiri-judge", 5, "shikiri: bug_free=0.5", None),
                        ("human", 6, "nice work", None)])
    led = ledger()
    r = sg.register_merged_pr(gh, led, cfg(), REPO, 7)
    got = {x["actor"]: x["bug_free"] for x in r["registered"]}
    assert got == {"coderabbitai[bot]": 0.9, "copilot": 0.7}, got
    reasons = {x["login"]: x["reason"] for x in r["refused"]}
    assert reasons == {"late-bot": "after merge", "editor-bot": "edited after merge",
                       "shikiri-judge": "the judge cannot make claims"}
    e = led.entries[0]
    assert e["payload"]["subject"]["pr"] == 7 and e["payload"]["subject"]["source"]["body_sha256"]


def test_reviewer_updates_before_merge_last_claim_counts():
    gh = FakeGitHub()
    gh.add_pr(3, merged_h=10, reviews=[("bot", 1, "shikiri: bug_free=0.4"),
                                       ("bot", 5, "shikiri: bug_free=0.8")])
    led = ledger()
    sg.register_merged_pr(gh, led, cfg(), REPO, 3)
    assert [e["payload"]["predictions"] for e in led.entries] == [{"bug_free": 0.8}]


def test_unmerged_pr_is_skipped():
    gh = FakeGitHub()
    gh.add_pr(4, merged_h=None, reviews=[("bot", 1, "shikiri: bug_free=0.8")])
    led = ledger()
    assert sg.register_merged_pr(gh, led, cfg(), REPO, 4)["skipped"]
    assert led.entries == []


def test_missing_claims_are_recorded_and_reruns_add_nothing():
    gh = FakeGitHub()
    gh.add_pr(5, merged_h=10, reviews=[("bot-a", 1, "shikiri: bug_free=0.8")])
    led = ledger()
    c = cfg(reviewers=["bot-a", "bot-b"])
    r = sg.register_merged_pr(gh, led, c, REPO, 5)
    assert r["no_claim"] == ["bot-b"]
    n = len(led.entries)
    r = sg.register_merged_pr(gh, led, c, REPO, 5)   # re-run, e.g. a retried job
    assert len(led.entries) == n and r["already"] == ["bot-a"] and r["no_claim"] == []
    assert led.verify_chain()


def test_judge_waits_then_detects_revert_and_bug_issues():
    gh = FakeGitHub()
    for n in (1, 2, 12, 20):
        gh.add_pr(n, merged_h=0, reviews=[("bot", -1, "shikiri: bug_free=0.9")])
    sha1 = gh.pulls[1]["merge_commit_sha"]
    gh.commits = [{"sha": "r1", "date": ts(30), "commit": {"message":
                   f'Revert "x"\n\nThis reverts commit {sha1}.'}}]
    gh.issues = [
        {"number": 90, "labels": "bug", "created_at": ts(40), "updated_at": ts(40),
         "title": "crash", "body": "broken since #2"},
        {"number": 91, "labels": "bug", "created_at": ts(40), "updated_at": ts(40),
         "title": "x", "body": "see #120 and acme/app#1200"},       # look-alikes of #12
        {"number": 92, "labels": "bug", "created_at": ts(24 * 9), "updated_at": ts(24 * 9),
         "title": "late", "body": "regression from #20"},           # after the window
        {"number": 93, "labels": "bug", "created_at": ts(40), "updated_at": ts(40),
         "title": "pr", "body": "#20", "pull_request": {}},         # a PR, not an issue
    ]
    led = ledger()
    for n in (1, 2, 12, 20):
        sg.register_merged_pr(gh, led, cfg(), REPO, n)
    early = sg.judge(gh, led, cfg(), REPO, now=T0 + timedelta(days=3))
    assert early["judged"] == [] and len(early["waiting"]) == 4
    r = sg.judge(gh, led, cfg(), REPO, now=T0 + timedelta(days=10))
    got = {x["pr"]: x["bug_free"] for x in r["judged"]}
    assert got == {1: False, 2: False, 12: True, 20: True}, got
    outs = [e for e in led.entries if e["kind"] == "outcome"]
    assert all(e["actor"] == "shikiri-judge" for e in outs)
    ev = {e["payload"]["registration"]: e["payload"]["evidence"] for e in outs}
    assert any(v["reverted_by"] == ["r1"] for v in ev.values())
    assert any(v["bug_issues"] == [90] for v in ev.values())
    again = sg.judge(gh, led, cfg(), REPO, now=T0 + timedelta(days=11))
    assert again["judged"] == [] and led.verify_chain()


def test_revert_is_looked_for_on_the_branch_the_pr_merged_into():
    gh = FakeGitHub()
    for n, base in ((8, "release"), (9, "main")):
        gh.add_pr(n, merged_h=0, base=base,
                  reviews=[("bot", -1, "shikiri: bug_free=0.9")])
    sha8, sha9 = gh.pulls[8]["merge_commit_sha"], gh.pulls[9]["merge_commit_sha"]
    gh.commits = [
        {"sha": "a", "date": ts(5), "branch": "release",      # real revert of #8
         "commit": {"message": f"This reverts commit {sha8}."}},
        {"sha": "b", "date": ts(5), "branch": "experiment",   # not on main: ignore
         "commit": {"message": f"This reverts commit {sha9}."}}]
    led = ledger()
    for n in (8, 9):
        sg.register_merged_pr(gh, led, cfg(), REPO, n)
    r = sg.judge(gh, led, cfg(), REPO, now=T0 + timedelta(days=8))
    assert {x["pr"]: x["bug_free"] for x in r["judged"]} == {8: False, 9: True}


def test_reviewer_cannot_grade_itself_or_be_the_judge():
    led = ledger()
    e = led.register("bot", "x", {"bug_free": 0.9},
                     subject={"kind": "pr", "repo": REPO, "pr": 1})
    try:
        led.record_outcome("bot", e["seq"], {"bug_free": True}, authorized={"bot"})
        assert False, "self-grading allowed"
    except BarrierViolation:
        pass
    try:
        sg.load_config(_write_cfg({"reviewers": ["shikiri-judge"]}))
        assert False, "judge allowed as reviewer"
    except ValueError:
        pass


def _write_cfg(data):
    p = Path(tempfile.mkdtemp()) / "c.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def test_config_validation():
    for bad in ({"reviewers": "bot"}, {"window_days": 0}, {"window_days": True},
                {"prediction": "bug free"}, {"typo_key": 1}):
        try:
            sg.load_config(_write_cfg(bad))
            assert False, f"accepted {bad}"
        except ValueError:
            pass
    assert sg.load_config(None)["window_days"] == 7


def test_scorecard_skill_calibration_and_coverage():
    led = ledger()
    c = cfg()
    outcomes = [True] * 8 + [False] * 2          # base rate 80%
    for i, y in enumerate(outcomes):
        subj = {"kind": "pr", "repo": REPO, "pr": i}
        regs = {"base-rate-bot": 0.8,            # always says the base rate
                "oracle": 1.0 if y else 0.0,      # always right
                "yes-man": 0.99}                  # always confident
        for actor, p in regs.items():
            e = led.register(actor, "x", {"bug_free": p}, subject=subj)
            led.record_outcome("shikiri-judge", e["seq"], {"bug_free": y},
                               authorized={"shikiri-judge"})
        led._append("no_claim", "shikiri-github", {"reviewer": "shy-bot", "subject": subj})
    card = sg.scorecard(led, c, REPO)["groups"][0]
    r = card["reviewers"]
    assert card["base_rate"] == 0.8
    assert abs(r["base-rate-bot"]["skill"]) < 1e-9
    assert r["oracle"]["skill"] == 1.0
    assert r["yes-man"]["skill"] < 0          # confident but adds nothing
    assert r["shy-bot"]["missing"] == 10 and r["shy-bot"]["coverage"] == 0.0
    assert r["oracle"]["coverage"] == 1.0
    md = sg.report_markdown({"groups": [card]}, c)
    assert "Too few to judge" in md and "`yes-man`" in md and "shy-bot" in md


def test_sweep_registers_missed_merges_once():
    gh = FakeGitHub()
    gh.add_pr(30, merged_h=0, reviews=[("bot", -1, "shikiri: bug_free=0.7")])
    gh.add_pr(31, merged_h=None)
    led = ledger()
    done = sg.sweep(gh, led, cfg(), REPO, now=T0 + timedelta(days=1))
    assert [d["pr"] for d in done] == [30]
    assert sg.sweep(gh, led, cfg(), REPO, now=T0 + timedelta(days=1)) == []
    assert len(led.entries) == 1          # re-running adds nothing


def test_claims_must_be_about_the_code_that_was_merged():
    gh = FakeGitHub()
    gh.add_pr(40, merged_h=10, pushes=(("c1", 0), ("c2", 5)),   # c2 pushed at 5h
              reviews=[("stale-review", 2, "shikiri: bug_free=0.9", "c1"),
                       ("fresh-review", 6, "shikiri: bug_free=0.7", "c2"),
                       ("updated", 2, "shikiri: bug_free=0.2", "c1"),
                       ("updated", 7, "shikiri: bug_free=0.6", "c2")],
              comments=[("stale-comment", 3, "shikiri: bug_free=0.9", None),
                        ("fresh-comment", 8, "shikiri: bug_free=0.8", None)])
    led = ledger()
    c = cfg(reviewers=["stale-review", "fresh-review", "stale-comment"])
    r = sg.register_merged_pr(gh, led, c, REPO, 40)
    got = {x["actor"]: x["bug_free"] for x in r["registered"]}
    assert got == {"fresh-review": 0.7, "updated": 0.6, "fresh-comment": 0.8}, got
    reasons = {(x["login"], x["reason"]) for x in r["refused"]}
    assert ("stale-review", "reviewed an older commit") in reasons
    assert ("stale-comment", "made before the last commit") in reasons
    assert set(r["no_claim"]) == {"stale-review", "stale-comment"}   # counted missing
    e = [e for e in led.entries if e["actor"] == "fresh-review"][0]
    assert e["payload"]["subject"]["head_sha"] == "c2"
    assert e["payload"]["subject"]["source"]["commit"] == "c2"


def test_judging_terms_are_fixed_when_claims_are_registered():
    gh = FakeGitHub()
    gh.add_pr(41, merged_h=0, reviews=[("bot", -1, "shikiri: bug_free=0.9")])
    gh.issues = [{"number": 95, "labels": "bug", "created_at": ts(24 * 5),
                  "updated_at": ts(24 * 5), "title": "x", "body": "since #41"}]
    led = ledger()
    sg.register_merged_pr(gh, led, cfg(window_days=7), REPO, 41)
    later = cfg(window_days=2, bug_label="regression", judge="other-judge")
    early = sg.judge(gh, led, later, REPO, now=T0 + timedelta(days=3))
    assert early["judged"] == [], "judged with a window changed after the claim"
    r = sg.judge(gh, led, later, REPO, now=T0 + timedelta(days=8))
    assert r["judged"] == [{"pr": 41, "actor": "bot", "bug_free": False}]
    out = [e for e in led.entries if e["kind"] == "outcome"][0]
    assert out["actor"] == "shikiri-judge" and out["payload"]["evidence"]["bug_issues"] == [95]


def test_missing_mark_stands_against_a_later_claim():
    gh = FakeGitHub()
    gh.add_pr(42, merged_h=10)
    led = ledger()
    c = cfg(reviewers=["bot"])
    assert sg.register_merged_pr(gh, led, c, REPO, 42)["no_claim"] == ["bot"]
    gh.reviews[42] = [{"id": 1, "user": {"login": "bot"}, "submitted_at": ts(9),
                       "body": "shikiri: bug_free=0.95", "commit_id": "head"}]
    r = sg.register_merged_pr(gh, led, c, REPO, 42)   # e.g. API lag, or a re-run
    assert r["registered"] == [] and r["already"] == ["bot"]
    card = sg.scorecard(led, c, REPO)["groups"][0]["reviewers"]["bot"]
    assert card["claims"] == 0 and card["missing"] == 1


def test_claims_under_different_terms_are_never_mixed():
    gh = FakeGitHub()
    for n in (50, 51):
        gh.add_pr(n, merged_h=0, reviews=[("bot", -1, "shikiri: bug_free=0.9")])
    led = ledger()
    sg.register_merged_pr(gh, led, cfg(window_days=7), REPO, 50)
    sg.register_merged_pr(gh, led, cfg(window_days=30), REPO, 51)  # config changed
    sg.judge(gh, led, cfg(window_days=30), REPO, now=T0 + timedelta(days=40))
    groups = sg.scorecard(led, cfg(window_days=30), REPO)["groups"]
    assert [g["terms"]["window_days"] for g in groups] == [30, 7]   # current first
    assert [g["reviewers"]["bot"]["judged"] for g in groups] == [1, 1]
    md = sg.report_markdown({"groups": groups}, cfg(window_days=30))
    assert "Current terms" in md and "not comparable" in md
    only_old = sg.report_markdown({"groups": groups[1:]}, cfg(window_days=30))
    assert "not comparable" not in only_old and "config has changed" in only_old


def test_sweep_completes_a_run_that_stopped_half_way():
    gh = FakeGitHub()
    gh.add_pr(43, merged_h=0, reviews=[("bot-a", -1, "shikiri: bug_free=0.8"),
                                       ("bot-b", -1, "shikiri: bug_free=0.6")])
    led = ledger()
    c = cfg(reviewers=["bot-a", "bot-b", "bot-c"])
    # A crashed CLI run got as far as bot-a only.
    led.register("bot-a", f"{REPO}#43 is bug-free", {"bug_free": 0.8},
                 subject={"kind": "pr", "repo": REPO, "pr": 43,
                          "merged_at": ts(0), "terms": {}})
    sg.sweep(gh, led, c, REPO, now=T0 + timedelta(days=1))
    regs = sorted(e["actor"] for e in led.entries if e["kind"] == "register")
    miss = [e["payload"]["reviewer"] for e in led.entries if e["kind"] == "no_claim"]
    assert regs == ["bot-a", "bot-b"] and miss == ["bot-c"]
    sg.sweep(gh, led, c, REPO, now=T0 + timedelta(days=1))
    assert len(led.entries) == 3 and led.verify_chain()


def test_terms_are_fixed_per_pr_even_across_interrupted_runs():
    # Review scenario: a run registers A under 7-day terms and stops; the
    # config is changed to 2 days; the next run registers B. B must be
    # judged under the PR's 7-day terms, like A.
    gh = FakeGitHub()
    gh.add_pr(60, merged_h=0, reviews=[("bot-a", -1, "shikiri: bug_free=0.9")])
    gh.issues = [{"number": 96, "labels": "bug", "created_at": ts(24 * 3),
                  "updated_at": ts(24 * 3), "title": "x", "body": "from #60"}]
    led = ledger()
    c7 = cfg(window_days=7, reviewers=["bot-a"])
    sg.register_merged_pr(gh, led, c7, REPO, 60)
    gh.reviews[60].append({"id": 2, "user": {"login": "bot-b"}, "submitted_at": ts(-1),
                           "body": "shikiri: bug_free=0.8", "commit_id": "head"})
    c2 = cfg(window_days=2, reviewers=["bot-a", "bot-b", "bot-c"])
    r = sg.register_merged_pr(gh, led, c2, REPO, 60)
    assert [x["actor"] for x in r["registered"]] == ["bot-b"]
    assert r["no_claim"] == []                    # bot-c was not expected for this PR
    terms = {e["actor"]: e["payload"]["subject"]["terms"]["window_days"]
             for e in led.entries if e["kind"] == "register"}
    assert terms == {"bot-a": 7, "bot-b": 7}
    j = sg.judge(gh, led, c2, REPO, now=T0 + timedelta(days=8))
    assert {x["actor"]: x["bug_free"] for x in j["judged"]} == {"bot-a": False, "bot-b": False}
    groups = sg.scorecard(led, c2, REPO)["groups"]
    assert len(groups) == 1 and groups[0]["terms"]["window_days"] == 7


def test_mixed_terms_already_in_a_ledger_are_judged_separately():
    # Entries written by an older version, with different terms for one PR.
    gh = FakeGitHub()
    gh.add_pr(61, merged_h=0)
    gh.issues = [{"number": 97, "labels": "bug", "created_at": ts(24 * 3),
                  "updated_at": ts(24 * 3), "title": "x", "body": "from #61"}]
    led = ledger()
    base = {"kind": "pr", "repo": REPO, "pr": 61, "merged_at": ts(0), "base": "main",
            "merge_sha": gh.pulls[61]["merge_commit_sha"]}
    for actor, days in (("bot-a", 7), ("bot-b", 2)):
        led.register(actor, "x", {"bug_free": 0.9},
                     subject={**base, "terms": {**{k: sg.DEFAULT_CONFIG[k] for k in
                              sg._TERM_KEYS}, "window_days": days}})
    j = sg.judge(gh, led, cfg(), REPO, now=T0 + timedelta(days=8))
    assert {x["actor"]: x["bug_free"] for x in j["judged"]} == {"bot-a": False, "bot-b": True}


def test_concurrent_run_with_other_terms_is_followed():
    # Another run fixes the PR under 7-day terms between our read and our
    # write: our write must notice inside the lock and adopt those terms.
    gh = FakeGitHub()
    gh.add_pr(62, merged_h=0, reviews=[("bot-a", -1, "shikiri: bug_free=0.9"),
                                       ("bot-b", -1, "shikiri: bug_free=0.8")])
    led = ledger()
    real_register = led.register
    def racing_register(*a, **kw):
        if not any(e["kind"] == "register" for e in Ledger(led.path).entries):
            other = Ledger(led.path)
            other.register("bot-a", "x", {"bug_free": 0.9},
                           subject={"kind": "pr", "repo": REPO, "pr": 62,
                                    "merged_at": ts(0), "reviewers": ["bot-a", "bot-b"],
                                    "terms": {**{k: sg.DEFAULT_CONFIG[k] for k in
                                              sg._TERM_KEYS}, "window_days": 7}})
        return real_register(*a, **kw)
    led.register = racing_register
    sg.register_merged_pr(gh, led, cfg(window_days=2), REPO, 62)
    days = {e["actor"]: e["payload"]["subject"]["terms"]["window_days"]
            for e in Ledger(led.path).entries if e["kind"] == "register"}
    assert days == {"bot-a": 7, "bot-b": 7}, days


def test_concurrent_run_with_another_reviewer_list_is_followed():
    gh = FakeGitHub()
    gh.add_pr(63, merged_h=0, reviews=[("bot-a", -1, "shikiri: bug_free=0.9")])
    led = ledger()
    real_append = led._append
    def racing_append(kind, actor, payload, check=None):
        if not any(e["kind"] != "init" for e in Ledger(led.path).entries):
            other = Ledger(led.path)                     # same terms, other list
            other._append("no_claim", "shikiri-github", {"reviewer": "bot-x", "subject": {
                "kind": "pr", "repo": REPO, "pr": 63, "merged_at": ts(0),
                "reviewers": ["bot-a", "bot-x"],
                "terms": {k: sg.DEFAULT_CONFIG[k] for k in sg._TERM_KEYS}}})
        return real_append(kind, actor, payload, check=check)
    led._append = racing_append
    sg.register_merged_pr(gh, led, cfg(reviewers=["bot-a", "bot-y"]), REPO, 63)
    entries = Ledger(led.path).entries
    lists = {tuple(e["payload"]["subject"]["reviewers"]) for e in entries}
    assert lists == {("bot-a", "bot-x")}, lists                  # one list per PR
    assert [e["payload"]["reviewer"] for e in entries if e["kind"] == "no_claim"] == ["bot-x"]


def test_sweep_and_judge_survive_a_ledger_with_mixed_terms():
    gh = FakeGitHub()
    gh.add_pr(64, merged_h=0, reviews=[("bot-c", -1, "shikiri: bug_free=0.7")])
    gh.issues = [{"number": 98, "labels": "bug", "created_at": ts(24 * 3),
                  "updated_at": ts(24 * 3), "title": "x", "body": "from #64"}]
    led = ledger()
    base = {"kind": "pr", "repo": REPO, "pr": 64, "merged_at": ts(0), "base": "main",
            "merge_sha": gh.pulls[64]["merge_commit_sha"]}
    for actor, days in (("bot-a", 7), ("bot-b", 2)):       # left by an older version
        led.register(actor, "x", {"bug_free": 0.9},
                     subject={**base, "terms": {**{k: sg.DEFAULT_CONFIG[k] for k in
                              sg._TERM_KEYS}, "window_days": days}})
    swept = sg.sweep(gh, led, cfg(), REPO, now=T0 + timedelta(days=8))
    assert not any("error" in d for d in swept), swept
    j = sg.judge(gh, led, cfg(), REPO, now=T0 + timedelta(days=8))
    got = {x["actor"]: x["bug_free"] for x in j["judged"]}
    assert got == {"bot-a": False, "bot-b": True, "bot-c": False}, got   # c follows a (first)


# ---------------------------------------------------------------------------
# End to end: the real Action script, a local fake API, a local git remote
# ---------------------------------------------------------------------------

def _serve(fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            page = int(q.pop("page", "1"))
            q.pop("per_page", None)
            try:
                rest = u.path.strip("/").split("/")[3:]
                data = (fake.get(u.path) if rest[0] == "pulls" and len(rest) == 2
                        else list(fake.paginate(u.path, q)))
            except KeyError:
                self.send_response(404); self.end_headers(); return
            if isinstance(data, list) and page > 1:
                data = []
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_action_script_end_to_end():
    if os.name == "nt":
        return  # the Action runs on Linux runners
    now = datetime.now(timezone.utc)
    gh = FakeGitHub()
    global T0
    saved, T0 = T0, now - timedelta(hours=2)
    try:
        gh.add_pr(1, merged_h=0, reviews=[("coderabbitai[bot]", -1, "shikiri: bug_free=0.9")])
        gh.add_pr(2, merged_h=0, reviews=[("coderabbitai[bot]", -1, "shikiri: bug_free=0.8")])
        sha2 = gh.pulls[2]["merge_commit_sha"]
        gh.commits = [{"sha": "rv", "date": ts(0.05),       # 3 min after merge
                       "commit": {"message": f"This reverts commit {sha2}."}}]
    finally:
        T0 = saved
    srv = _serve(gh)
    td = Path(tempfile.mkdtemp())
    remote = td / "remote" / "acme" / "app.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    ws = td / "ws" / ".github"
    ws.mkdir(parents=True)
    (ws / "shikiri.json").write_text(json.dumps(
        {"reviewers": ["coderabbitai[bot]", "copilot"], "window_days": 0.01}),
        encoding="utf-8")
    summary = td / "summary.md"
    env = dict(os.environ, GITHUB_TOKEN="t", GITHUB_REPOSITORY=REPO,
               GITHUB_SERVER_URL=f"file://{td / 'remote'}",
               GITHUB_API_URL=f"http://127.0.0.1:{srv.server_port}",
               GITHUB_WORKSPACE=str(td / "ws"), RUNNER_TEMP=str(td / "tmp"),
               GITHUB_STEP_SUMMARY=str(summary), GITHUB_RUN_ID="1",
               SHIKIRI_CONFIG=".github/shikiri.json", SHIKIRI_BRANCH="shikiri-ledger",
               SHIKIRI_HOME=str(ROOT))
    (td / "tmp").mkdir()
    script = str(ROOT / "scripts" / "github-action.sh")
    ev = td / "push.json"                       # the recommended trigger
    ev.write_text(json.dumps({"ref": "refs/heads/main"}))
    for _ in range(2):                          # second run: a re-run, adds nothing
        r = subprocess.run(["bash", script], env=dict(env, SHIKIRI_COMMAND="register",
                           GITHUB_EVENT_PATH=str(ev)), capture_output=True, text=True)
        assert r.returncode == 0, r.stderr + r.stdout
    r = subprocess.run(["bash", script], env=dict(env, SHIKIRI_COMMAND="judge"),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout
    srv.shutdown()
    out = td / "out"
    subprocess.run(["git", "clone", "-q", "-b", "shikiri-ledger", str(remote), str(out)],
                   check=True)
    led = Ledger(out / "ledger.jsonl")
    kinds = [e["kind"] for e in led.entries]
    assert kinds.count("register") == 2 and kinds.count("no_claim") == 2
    assert kinds.count("outcome") == 2 and led.verify_chain()
    got = {led.entries[e["payload"]["registration"]]["payload"]["subject"]["pr"]:
           e["payload"]["outcomes"]["bug_free"] for e in led.entries if e["kind"] == "outcome"}
    assert got == {1: True, 2: False}, got
    tracked = subprocess.run(["git", "-C", str(out), "ls-files"],
                             capture_output=True, text=True).stdout.split()
    assert sorted(tracked) == ["SCORECARD.md", "ledger.jsonl"], tracked   # no lock files
    card = (out / "SCORECARD.md").read_text(encoding="utf-8")
    assert "coderabbitai[bot]" in card and "copilot" in card
    assert "Shikiri scorecard" in summary.read_text(encoding="utf-8")
    log = subprocess.run(["git", "-C", str(out), "log", "--format=%an %s"],
                         capture_output=True, text=True).stdout.splitlines()
    assert len(log) == 2 and all(l.startswith("shikiri-judge shikiri:") for l in log), log


def test_action_script_first_run_with_no_prs():
    # Right after installing: no merged PRs, no ledger branch yet.
    if os.name == "nt":
        return
    srv = _serve(FakeGitHub())
    td = Path(tempfile.mkdtemp())
    remote = td / "remote" / "acme" / "app.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    (td / "ws" / ".github").mkdir(parents=True)
    (td / "ws" / ".github" / "shikiri.json").write_text(
        json.dumps({"reviewers": ["bot"]}), encoding="utf-8")
    (td / "tmp").mkdir()
    ev = td / "push.json"
    ev.write_text(json.dumps({"ref": "refs/heads/main"}))
    env = dict(os.environ, GITHUB_TOKEN="t", GITHUB_REPOSITORY=REPO,
               GITHUB_SERVER_URL=f"file://{td / 'remote'}",
               GITHUB_API_URL=f"http://127.0.0.1:{srv.server_port}",
               GITHUB_WORKSPACE=str(td / "ws"), RUNNER_TEMP=str(td / "tmp"),
               GITHUB_STEP_SUMMARY=str(td / "summary.md"), GITHUB_RUN_ID="1",
               GITHUB_EVENT_PATH=str(ev), SHIKIRI_CONFIG=".github/shikiri.json",
               SHIKIRI_BRANCH="shikiri-ledger", SHIKIRI_HOME=str(ROOT))
    script = str(ROOT / "scripts" / "github-action.sh")
    for cmd in ("register", "judge"):
        r = subprocess.run(["bash", script], env=dict(env, SHIKIRI_COMMAND=cmd),
                           capture_output=True, text=True)
        assert r.returncode == 0, cmd + ": " + r.stderr + r.stdout
    srv.shutdown()
    branches = subprocess.run(["git", "-C", str(remote), "branch", "--list"],
                              capture_output=True, text=True).stdout
    # judge wrote a "no claims yet" scorecard; register had nothing to record
    assert "shikiri-ledger" in branches


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok {name}")
    print("all tests passed")
