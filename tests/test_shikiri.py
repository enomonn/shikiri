import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from shikiri import BarrierViolation, Ledger, RedrawForbidden, Role, Store, Vault


def test_barrier_blocks_builder_from_judgment_criteria():
    store = Store()
    builder = store.add_role(Role("builder", frozenset({"design"})))
    judge = store.add_role(Role("judge", frozenset({"criteria"})))
    store.put("criteria", "pass_threshold", 0.8)
    store.put("design", "candidate", "v1")
    assert store.get(builder, "design", "candidate") == "v1"
    assert store.get(judge, "criteria", "pass_threshold") == 0.8
    try:
        store.get(builder, "criteria", "pass_threshold")
        assert False, "builder read judgment criteria"
    except BarrierViolation:
        pass


def test_ledger_chain_and_tamper_detection():
    led = Ledger()
    led.register("strategy", "approach A works", {"pass": 0.7})
    led.record_outcome("judge", 0, {"pass": True})
    assert led.verify_chain()
    led.entries[0]["payload"]["predictions"]["pass"] = 0.99  # rewrite history
    assert not led.verify_chain()


def test_brier_scorecard():
    led = Ledger()
    led.register("strategy", "h", {"a": 0.9, "b": 0.5})
    led.record_outcome("judge", 0, {"a": True, "b": False})
    card = led.scorecard()["strategy"]
    assert card["n"] == 2
    assert abs(card["brier"] - ((0.1 ** 2) + (0.5 ** 2)) / 2) < 1e-9


def test_brier_is_rounded_for_display():
    led = Ledger()
    led.register("reviewer", "PR #42 is bug-free", {"bug_free": 0.8})
    led.record_outcome("judge", 0, {"bug_free": False})
    # 0.8 ** 2 is 0.6400000000000001 in floating point
    assert led.scorecard() == {"reviewer": {"n": 1, "brier": 0.64}}


def test_vault_draws_once_after_fixing():
    led = Ledger()
    vault = Vault(led)
    try:
        vault.draw_seed()
        assert False, "drew before fixing candidate"
    except RuntimeError:
        pass
    vault.fix_candidate({"candidate": "v1"})
    commitment = vault.draw_seed()
    try:
        vault.draw_seed()
        assert False, "redraw allowed"
    except RedrawForbidden:
        pass
    seed = vault.reveal()
    assert Vault.check_commitment(seed, commitment)
    assert led.verify_chain()




def test_duplicate_outcome_and_authorization():
    led = Ledger()
    led.register("strategy", "h", {"a": 0.5})
    try:
        led.record_outcome("builder", 0, {"a": True}, authorized={"judge"})
        assert False, "unauthorized outcome accepted"
    except BarrierViolation:
        pass
    led.record_outcome("judge", 0, {"a": True}, authorized={"judge"})
    try:
        led.record_outcome("judge", 0, {"a": False}, authorized={"judge"})
        assert False, "duplicate outcome accepted"
    except ValueError:
        pass


def test_anchor_detects_wholesale_rewrite():
    led = Ledger()
    led.register("strategy", "h", {"a": 0.5})
    anchor = led.anchor()
    led.record_outcome("judge", 0, {"a": True})
    assert led.verify_anchor(anchor)
    forged = Ledger()
    forged.register("strategy", "h", {"a": 0.99})  # rewritten from scratch
    assert forged.verify_chain()          # chain alone looks fine
    assert not forged.verify_anchor(anchor)  # anchor catches it


def test_vault_survives_recreation():
    led = Ledger()
    v1 = Vault(led)
    v1.fix_candidate("v1")
    v1.draw_seed()
    v2 = Vault(led)  # recreated / restarted
    try:
        v2.draw_seed()
        assert False, "redraw after recreation allowed"
    except RedrawForbidden:
        pass


def test_process_isolation():
    import tempfile
    from shikiri import FileStore, run_role
    with tempfile.TemporaryDirectory() as td:
        fs = FileStore(td)
        fs.put("design", "candidate", "v1")
        fs.put("criteria", "threshold", 0.8)
        builder = Role("builder", frozenset({"design"}))
        script = ("import json,os;"
                  "print(os.environ['SHIKIRI_COMPARTMENTS'])")
        out = run_role(builder, fs, script)
        assert "design" in out.stdout
        assert "criteria" not in out.stdout




def test_builder_cannot_reach_criteria_by_relative_path():
    import tempfile
    from shikiri import FileStore, run_role
    with tempfile.TemporaryDirectory() as td:
        fs = FileStore(td)
        fs.put("design", "candidate", "v1")
        fs.put("criteria", "threshold", 0.8)
        builder = Role("builder", frozenset({"design"}))
        script = (
            "import json,os,pathlib;"
            "design=pathlib.Path(json.loads(os.environ['SHIKIRI_COMPARTMENTS'])['design']);"
            "print((design/'candidate.json').read_text(encoding='utf-8'));"
            "print((design.parent/'criteria'/'threshold.json').read_text())"
        )
        out = run_role(builder, fs, script)
        assert "v1" in out.stdout
        assert out.returncode != 0  # ../criteria does not exist in the copy
        assert "0.8" not in out.stdout


def test_reveal_after_restart_errors():
    led = Ledger()
    v1 = Vault(led)
    v1.fix_candidate("v1")
    v1.draw_seed()
    v2 = Vault(led)
    try:
        v2.reveal()
        assert False, "reveal after restart returned something"
    except RuntimeError:
        pass


def test_ledger_load_verifies_chain():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/ledger.jsonl"
        led = Ledger(path)
        led.register("strategy", "h", {"a": 0.5})
        assert Ledger(path).verify_chain()
        lines = open(path, encoding="utf-8").read().replace("0.5", "0.99")
        open(path, "w", encoding="utf-8").write(lines)
        try:
            Ledger(path)
            assert False, "tampered ledger loaded without error"
        except ValueError:
            pass


def test_japanese_text_roundtrip():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/ledger.jsonl"
        led = Ledger(path)
        led.register("戦略", "候補v1は段階試験に合格する", {"合格": 0.7})
        again = Ledger(path)
        assert again.entries[0]["payload"]["hypothesis"] == "候補v1は段階試験に合格する"
        assert again.verify_chain()

def test_cli_end_to_end():
    import os, subprocess, sys, tempfile
    with tempfile.TemporaryDirectory() as td:
        base = [sys.executable, "-m", "shikiri_cli",
                "--ledger", f"{td}/ledger.jsonl",
                "--vault-dir", f"{td}/vault"]
        env = dict(os.environ)  # keeps SYSTEMROOT etc. on Windows
        env["PYTHONPATH"] = str(Path(__file__).parent.parent)
        env["PYTHONIOENCODING"] = "utf-8"
        def run(*a):
            return subprocess.run(base + list(a), capture_output=True,
                                  text=True, env=env)
        r = run("register", "--actor", "strategy", "--hypothesis", "h",
                "--predict", "pass=0.7")
        assert r.returncode == 0, r.stderr
        r = run("outcome", "--actor", "builder", "--seq", "0",
                "--result", "pass=true", "--authorized", "judge")
        assert r.returncode == 1  # builder may not record outcomes
        r = run("outcome", "--actor", "judge", "--seq", "0",
                "--result", "pass=true", "--authorized", "judge")
        assert r.returncode == 0, r.stderr
        r = run("outcome", "--actor", "judge", "--seq", "0",
                "--result", "pass=yes", "--authorized", "judge")
        assert r.returncode == 1  # only true/false accepted
        cand = Path(td) / "cand"
        cand.mkdir()
        (cand / "model.py").write_text("x = 1", encoding="utf-8")
        r = run("fix", "--candidate", str(cand))
        assert r.returncode == 0, r.stderr
        assert run("draw").returncode == 1  # re-verify is mandatory
        r = run("draw", "--candidate", str(cand))
        assert r.returncode == 0, r.stderr
        r = run("draw", "--candidate", str(cand))
        assert r.returncode == 1  # redraw refused, even across processes
        r = run("reveal", "--candidate", str(cand))
        assert r.returncode == 0, r.stderr
        r = run("verify")
        assert r.returncode == 0, r.stderr
        r = run("scorecard")
        assert "strategy" in r.stdout
        assert len(r.stdout.strip().splitlines()) == 1  # one line, as in the demo


def test_outcome_needs_a_registration():
    led = Ledger()
    led.register("strategy", "h", {"a": 0.5})
    vault = Vault(led)
    vault.fix_candidate("v1")  # entry 1 is not a registration
    try:
        led.record_outcome("judge", 1, {"a": True})
        assert False, "outcome attached to a non-registration"
    except ValueError:
        pass
    try:
        led.record_outcome("judge", 99, {"a": True})
        assert False, "outcome attached to a missing entry"
    except ValueError:
        pass


def test_hash_path_pins_contents():
    import tempfile
    from shikiri import hash_path
    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / "cand"
        d.mkdir()
        (d / "a.py").write_text("x = 1", encoding="utf-8")
        h1 = hash_path(d)
        assert hash_path(d) == h1
        (d / "a.py").write_text("x = 2", encoding="utf-8")
        assert hash_path(d) != h1          # content change detected
        (d / "__pycache__").mkdir()
        (d / "__pycache__" / "a.pyc").write_bytes(b"junk")
        h2 = hash_path(d)
        (d / "__pycache__" / "a.pyc").write_bytes(b"other")
        assert hash_path(d) == h2          # caches ignored


def test_cli_default_vault_outside_workdir():
    import os, subprocess, sys, tempfile
    with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as home:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).parent.parent)
        env["HOME"] = home
        env["USERPROFILE"] = home
        base = [sys.executable, "-m", "shikiri_cli", "--ledger", "ledger.jsonl"]
        for a in (["fix", "--label", "v1"], ["draw"]):
            r = subprocess.run(base + a, capture_output=True, text=True,
                               env=env, cwd=td)
            assert r.returncode == 0, r.stderr
        assert not any(Path(td).glob("**/seed.hex"))   # not in the work dir
        assert list(Path(home).glob(".shikiri-vault/*/seed.hex"))


def test_cli_init():
    import os, subprocess, sys, tempfile
    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ)  # keeps SYSTEMROOT etc. on Windows
        env["PYTHONPATH"] = str(Path(__file__).parent.parent)
        r = subprocess.run(
            [sys.executable, "-m", "shikiri_cli",
             "--ledger", f"{td}/ledger.jsonl", "init"],
            capture_output=True, text=True, env=env, cwd=td)
        assert r.returncode == 0, r.stderr
        assert (Path(td) / "SHIKIRI.md").exists()
        led = Ledger(f"{td}/ledger.jsonl")
        assert led.verify_chain()
        # the init entry is not a registration: outcomes can't attach to it
        try:
            led.record_outcome("judge", 0, {"x": True})
            assert False, "outcome attached to init entry"
        except ValueError:
            pass
        reg = led.register("reviewer", "PR #1 is bug-free", {"bug_free": 0.8})
        led.record_outcome("judge", reg["seq"], {"bug_free": True},
                           authorized={"judge"})
        assert led.scorecard()["reviewer"]["n"] == 1




# Workers live at module level so Windows/macOS (spawn) can pickle them.
def _register_worker(path, n):
    for i in range(20):
        Ledger(path).register(f"actor{n}", f"h{i}", {"a": 0.5})


def _outcome_worker(path, n, results):
    try:
        Ledger(path).record_outcome("judge", 0, {"a": n % 2 == 0},
                                    authorized={"judge"})
        results.put("ok")
    except ValueError:
        results.put("refused")


def _draw_worker(path, results):
    try:
        Vault(Ledger(path)).draw_seed()
        results.put("ok")
    except RedrawForbidden:
        results.put("refused")


def _hold_lock_and_die(path):
    from shikiri import _FileLock
    lock = _FileLock(Path(path + ".lock"))
    lock.__enter__()
    os._exit(1)  # crash while holding the lock


def _run_all(procs):
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)


def test_concurrent_appends_keep_chain():
    import multiprocessing as mp, tempfile
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/ledger.jsonl"
        _run_all([mp.Process(target=_register_worker, args=(path, n))
                  for n in range(4)])
        led = Ledger(path)
        assert len(led.entries) == 80
        assert led.verify_chain()


def test_concurrent_outcomes_only_one_wins():
    import multiprocessing as mp, tempfile
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/ledger.jsonl"
        Ledger(path).register("reviewer", "h", {"a": 0.5})
        results = mp.Queue()
        _run_all([mp.Process(target=_outcome_worker, args=(path, n, results))
                  for n in range(6)])
        got = sorted(results.get(timeout=10) for _ in range(6))
        assert got.count("ok") == 1, got
        kinds = [e["kind"] for e in Ledger(path).entries]
        assert kinds.count("outcome") == 1


def test_concurrent_draws_only_one_wins():
    import multiprocessing as mp, tempfile
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/ledger.jsonl"
        Vault(Ledger(path)).fix_candidate("v1")
        results = mp.Queue()
        _run_all([mp.Process(target=_draw_worker, args=(path, results))
                  for _ in range(6)])
        got = sorted(results.get(timeout=10) for _ in range(6))
        assert got.count("ok") == 1, got
        kinds = [e["kind"] for e in Ledger(path).entries]
        assert kinds.count("draw_seed") == 1


def test_crash_while_locked_does_not_block_forever():
    import multiprocessing as mp, tempfile
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/ledger.jsonl"
        p = mp.Process(target=_hold_lock_and_die, args=(path,))
        _run_all([p])
        assert p.exitcode == 1
        start = time.time()
        Ledger(path).register("reviewer", "h", {"a": 0.5})
        assert time.time() - start < 5  # the OS released the dead lock


def test_stale_in_memory_ledger_cannot_double_record():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/ledger.jsonl"
        Ledger(path).register("reviewer", "h", {"a": 0.5})
        a, b = Ledger(path), Ledger(path)   # both loaded before any outcome
        a.record_outcome("judge", 0, {"a": True})
        try:
            b.record_outcome("judge", 0, {"a": False})
            assert False, "stale copy recorded a second outcome"
        except ValueError:
            pass


def test_torn_last_line_is_detected_and_repairable():
    import tempfile
    from shikiri import TornLedger
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/ledger.jsonl"
        Ledger(path).register("reviewer", "h1", {"a": 0.5})
        Ledger(path).register("reviewer", "h2", {"a": 0.6})
        with open(path, "ab") as f:          # crash mid-write
            f.write(b'{"seq": 2, "ts": 1.0, "kind": "regi')
        try:
            Ledger(path)
            assert False, "torn ledger loaded silently"
        except TornLedger:
            pass
        try:
            Ledger(path).register("reviewer", "h3", {"a": 0.5})
            assert False, "appended after a torn line"
        except TornLedger:
            pass
        entry = Ledger.repair(path)
        assert entry["kind"] == "repair"
        assert entry["payload"]["removed_bytes"] == 35
        side = Path(td) / entry["payload"]["saved_to"]
        assert side.read_bytes().startswith(b'{"seq": 2')
        led = Ledger(path)
        assert led.verify_chain()
        assert [e["kind"] for e in led.entries] == ["register", "register", "repair"]
        led.register("reviewer", "h3", {"a": 0.5})   # usable again
        assert Ledger.repair(path) is None            # nothing left to repair


def test_corruption_in_the_middle_is_not_repairable():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/ledger.jsonl"
        Ledger(path).register("reviewer", "h1", {"a": 0.5})
        Ledger(path).register("reviewer", "h2", {"a": 0.6})
        lines = Path(path).read_text(encoding="utf-8").splitlines(True)
        Path(path).write_text("garbage\n" + lines[1] + "{tail",
                              encoding="utf-8")
        try:
            Ledger.repair(path)
            assert False, "repaired a ledger broken in the middle"
        except ValueError:
            pass
        Path(path).write_text("garbage\n" + lines[1], encoding="utf-8")
        try:
            Ledger(path)
            assert False, "broken complete line loaded"
        except ValueError as e:
            assert "tampering" in str(e)


def test_register_limits_live_in_the_ledger():
    led = Ledger()
    bad = [
        ("x" * 10_001, {"a": 0.5}),
        ("", {"a": 0.5}),
        ("h", {f"p{i}": 0.5 for i in range(101)}),
        ("h", {"x" * 201: 0.5}),
        ("h", {"": 0.5}),
        ("h", {"a": True}),
        ("h", {"a": float("nan")}),
        ("h", {"a": "0.5"}),
    ]
    for hyp, preds in bad:
        try:
            led.register("reviewer", hyp, preds)
            assert False, f"accepted {hyp[:10]!r} {list(preds)[:2]}"
        except ValueError:
            pass
    assert led.entries == []
    led.register("reviewer", "x" * 10_000, {"y" * 200: 1})  # limits inclusive


def test_cli_draw_commits_a_pending_seed_after_crash():
    import os, subprocess, sys, tempfile, hashlib
    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).parent.parent)
        base = [sys.executable, "-m", "shikiri_cli",
                "--ledger", f"{td}/ledger.jsonl", "--vault-dir", f"{td}/vault"]
        def run(*a):
            return subprocess.run(base + list(a), capture_output=True,
                                  text=True, env=env)
        assert run("fix", "--label", "v1").returncode == 0
        # Simulate: seed written, then crash before the ledger recorded it.
        (Path(td) / "vault").mkdir()
        pending = "ab" * 32
        fixed = [e for e in Ledger(f"{td}/ledger.jsonl").entries
                 if e["kind"] == "fix_candidate"][0]["payload"]["candidate_hash"]
        (Path(td) / "vault" / "seed.hex").write_text(
            json.dumps({"seed": pending, "candidate_hash": fixed}), encoding="utf-8")
        r = run("draw")
        assert r.returncode == 0, r.stderr
        commitment = json.loads(r.stdout)["commitment"]
        assert commitment == hashlib.sha256(bytes.fromhex(pending)).hexdigest()
        r = run("reveal")
        assert json.loads(r.stdout)["seed"] == pending
        assert run("draw").returncode == 1   # still only one draw


def test_cli_draw_refuses_planted_seed():
    import os, subprocess, sys, tempfile
    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).parent.parent)
        base = [sys.executable, "-m", "shikiri_cli",
                "--ledger", f"{td}/ledger.jsonl", "--vault-dir", f"{td}/vault"]
        def run(*a):
            return subprocess.run(base + list(a), capture_output=True,
                                  text=True, env=env)
        (Path(td) / "vault").mkdir()
        seed_file = Path(td) / "vault" / "seed.hex"
        # Planted before the candidate existed: plain hex, no binding.
        seed_file.write_text("cd" * 32, encoding="utf-8")
        assert run("fix", "--label", "v1").returncode == 0
        r = run("draw")
        assert r.returncode == 1 and "planted" in r.stderr
        # Bound to a different candidate: also refused.
        seed_file.write_text(json.dumps({"seed": "cd" * 32,
                                         "candidate_hash": "0" * 64}),
                             encoding="utf-8")
        r = run("draw")
        assert r.returncode == 1 and "not bound" in r.stderr
        kinds = [e["kind"] for e in Ledger(f"{td}/ledger.jsonl").entries]
        assert "draw_seed" not in kinds


def test_cli_repair():
    import os, subprocess, sys, tempfile
    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).parent.parent)
        path = f"{td}/ledger.jsonl"
        Ledger(path).register("reviewer", "h", {"a": 0.5})
        with open(path, "ab") as f:
            f.write(b'{"half')
        base = [sys.executable, "-m", "shikiri_cli", "--ledger", path]
        r = subprocess.run(base + ["verify"], capture_output=True, text=True, env=env)
        assert r.returncode == 1 and "repair" in r.stderr
        r = subprocess.run(base + ["repair"], capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["removed_bytes"] == 6
        r = subprocess.run(base + ["verify"], capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr




def test_no_self_scoring_and_outcome_validation():
    import tempfile
    td = tempfile.mkdtemp()
    led = Ledger(f"{td}/l.jsonl")
    led.register("reviewer", "bug-free", {"bug_free": 0.8})
    for actor, outcomes in [("reviewer", {"bug_free": True}),
                            ("judge", {}),
                            ("judge", {"bug_free": "yes"}),
                            ("judge", {"bug_free": True, "extra": True})]:
        try:
            led.record_outcome(actor, 0, outcomes, authorized={"judge", "reviewer"})
            assert False, f"accepted {actor} {outcomes}"
        except (BarrierViolation, ValueError):
            pass
    led.record_outcome("judge", 0, {"bug_free": False}, authorized={"judge"})


def test_repair_pending_marker_completes_recording():
    import json as _json, tempfile
    td = tempfile.mkdtemp()
    p = f"{td}/l.jsonl"
    led = Ledger(p)
    led.register("a", "h", {"x": 0.5})
    # Simulate crash after truncate, before repair entry: marker only.
    info = {"removed_bytes": 10, "removed_sha256": "ab" * 32,
            "saved_to": "l.jsonl.torn-x"}
    with open(p + ".repair-pending", "w") as f:
        f.write(_json.dumps(info))
    entry = Ledger.repair(p)
    assert entry["kind"] == "repair"
    assert Ledger(p).verify_chain()


def test_symlink_ledger_shares_lock_path():
    import os, tempfile
    td = tempfile.mkdtemp()
    real = f"{td}/real.jsonl"
    Ledger(real).register("a", "h", {"x": 0.5})
    link = f"{td}/link.jsonl"
    os.symlink(real, link)
    assert Ledger(link).path == Ledger(real).path


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok {name}")
    print("all tests passed")
