"""Regression tests for the v17 review findings (crash safety, races,
vault pinning, hard links, verify while a repair is pending, README).

Crashes are real: a child process is killed with os._exit() at the k-th
write or fsync, for every k, and the next run must recover."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from shikiri import Ledger, TornLedger, _ledger_locks  # noqa: E402

ENV = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")

# Patch os.write / os.fsync / os.replace / os.link in a child so that the
# k-th call crashes the process (a half write for os.write).
CRASH = r'''
import os, sys
K = int(sys.argv[1]); WHAT = sys.argv[2]; n = [0]
real = {"write": os.write, "fsync": os.fsync,
        "replace": os.replace, "link": getattr(os, "link", None)}
def hit():
    n[0] += 1
    return n[0] == K
def w(fd, data):
    if WHAT == "write" and hit():
        real["write"](fd, bytes(data)[: max(1, len(data) // 2)])
        os._exit(77)
    return real["write"](fd, data)
def f(fd):
    if WHAT == "fsync" and hit():
        os._exit(77)
    return real["fsync"](fd)
def r(a, b):
    if WHAT == "rename" and hit():
        os._exit(77)
    return real["replace"](a, b)
def l(a, b):
    if WHAT == "rename" and hit():
        os._exit(77)
    return real["link"](a, b)
os.write, os.fsync, os.replace = w, f, r
if real["link"]:
    os.link = l
sys.argv = sys.argv[2:]
'''


def crash_run(k, what, body):
    return subprocess.run([sys.executable, "-c", CRASH + body, str(k), what],
                          capture_output=True, text=True, env=ENV).returncode


def cli(ledger, vault, *a):
    base = [sys.executable, "-m", "shikiri_cli", "--ledger", str(ledger)]
    if vault is not None:
        base += ["--vault-dir", str(vault)]
    return subprocess.run(base + list(a), capture_output=True, text=True, env=ENV)


def torn_ledger(path):
    led = Ledger(path)
    led.register("a", "h1", {"x": 0.5})
    led.register("a", "h2", {"x": 0.5})
    with open(path, "ab") as f:
        f.write(b'{"seq": 2, "half')


def test_repair_survives_a_crash_at_every_step():
    for what in ("write", "fsync", "rename"):
        for k in range(1, 12):
            with tempfile.TemporaryDirectory() as td:
                p = f"{td}/l.jsonl"
                torn_ledger(p)
                code = crash_run(k, what,
                                 f"from shikiri import Ledger; Ledger.repair({p!r})")
                Ledger.repair(p)                       # recover
                assert Ledger.repair(p) is None        # nothing left
                led = Ledger(p)                        # loads, chain verifies
                kinds = [e["kind"] for e in led.entries]
                assert kinds[:2] == ["register", "register"], (what, k, kinds)
                assert kinds.count("repair") == 1, (what, k, kinds)
                assert not led.repair_pending()
                led.register("a", "after", {"x": 0.1})  # usable again
                if code == 0:
                    break                              # k past the last step


def test_half_written_marker_from_older_version_is_recoverable():
    with tempfile.TemporaryDirectory() as td:
        p = f"{td}/l.jsonl"
        torn_ledger(p)
        Path(p + ".repair-pending").write_bytes(b'{"removed_by')  # v17 crash
        e = Ledger.repair(p)
        assert e["kind"] == "repair" and e["payload"]["removed_bytes"] == 16
        assert not Path(p + ".repair-pending").exists()
    with tempfile.TemporaryDirectory() as td:
        p = f"{td}/l.jsonl"
        Ledger(p).register("a", "h", {"x": 0.5})          # already clean
        Path(p + ".repair-pending").write_bytes(b"")
        e = Ledger.repair(p)
        assert e["payload"]["marker_unreadable"] is True  # recorded, not stuck
        assert Ledger(p).verify_chain()


def _append_after_lock(path, q):
    try:
        Ledger(path).register("late", "h", {"x": 0.5})
        q.put("appended")
    except TornLedger:
        q.put("refused")


def test_pending_marker_is_checked_inside_the_lock():
    import multiprocessing as mp
    with tempfile.TemporaryDirectory() as td:
        p = Path(td, "l.jsonl").resolve()
        Ledger(p).register("a", "h", {"x": 0.5})
        q = mp.Queue()
        stack, locks = _ledger_locks(p)
        with stack:
            for lk in locks:
                stack.enter_context(lk)
            child = mp.Process(target=_append_after_lock, args=(str(p), q))
            child.start()                 # passes any pre-lock check now...
            import time; time.sleep(0.5)
            Path(str(p) + ".repair-pending").write_text("{}")  # ...then this
        child.join(10)
        assert q.get(timeout=5) == "refused"
        assert len(Ledger(p).entries) == 1


def test_seed_write_crash_recovers_automatically():
    for what in ("write", "fsync", "rename"):
        for k in range(1, 14):
            with tempfile.TemporaryDirectory() as td:
                led, vault = Path(td, "l.jsonl"), Path(td, "vault")
                assert cli(led, vault, "fix", "--label", "v1").returncode == 0
                body = ("import shikiri_cli; raise SystemExit(shikiri_cli.main("
                        f"['--ledger', {str(led)!r}, '--vault-dir', {str(vault)!r}, 'draw']))")
                code = crash_run(k, what, body)
                r = cli(led, vault, "draw")
                if r.returncode == 1 and "shikiri repair" in r.stderr:
                    # crash tore the ledger's own append: documented path
                    assert cli(led, vault, "repair").returncode == 0
                    r = cli(led, vault, "draw")
                    assert r.returncode == 0, (what, k, r.stderr)
                draws = [e for e in Ledger(led).entries if e["kind"] == "draw_seed"]
                assert len(draws) == 1, (what, k, r.stderr)
                if code == 0:
                    assert r.returncode == 1   # first run finished: redraw refused
                r = cli(led, vault, "reveal")
                assert r.returncode == 0, (what, k, r.stderr)
                import hashlib
                seed = json.loads(r.stdout)["seed"]
                assert hashlib.sha256(bytes.fromhex(seed)).hexdigest() == \
                    draws[0]["payload"]["commitment"]
                if code == 0:
                    break


def test_half_written_seed_file_is_set_aside_not_fatal():
    # What a crash between create and write leaves (as v17 could).
    for junk in (b"", b'{"seed": "ab', b'{"seed": "abab", "candidate_hash": "x"}'):
        with tempfile.TemporaryDirectory() as td:
            led, vault = Path(td, "l.jsonl"), Path(td, "vault")
            assert cli(led, vault, "fix", "--label", "v1").returncode == 0
            vault.mkdir(exist_ok=True)
            (vault / "seed.hex").write_bytes(junk)
            r = cli(led, vault, "draw")
            assert r.returncode == 0, (junk, r.stderr)
            assert json.loads(r.stdout)["set_aside_incomplete"]
            d = [e for e in Ledger(led).entries if e["kind"] == "draw_seed"][0]
            assert d["payload"]["set_aside_incomplete"]   # visible in history
            assert list(vault.glob("seed.hex.incomplete-*"))  # kept, not deleted
            assert cli(led, vault, "reveal").returncode == 0


def test_complete_pending_seed_is_never_replaced():
    # Crash after the seed is fully on disk but before the ledger commit:
    # the same seed must be committed, whatever the crash point.
    with tempfile.TemporaryDirectory() as td:
        led, vault = Path(td, "l.jsonl"), Path(td, "vault")
        cli(led, vault, "fix", "--label", "v1")
        body = ("import shikiri_cli, shikiri\n"
                "orig = shikiri.Vault.draw_seed\n"
                "def boom(self, *a, **k): os._exit(77)\n"
                "shikiri.Vault.draw_seed = boom\n"
                f"shikiri_cli.main(['--ledger', {str(led)!r}, '--vault-dir', {str(vault)!r}, 'draw'])")
        assert crash_run(10**6, "write", body) == 77
        on_disk = json.loads((vault / "seed.hex").read_text())["seed"]
        r = cli(led, vault, "draw")
        assert r.returncode == 0, r.stderr
        assert json.loads(cli(led, vault, "reveal").stdout)["seed"] == on_disk


def test_vault_dir_cannot_change_after_fix():
    with tempfile.TemporaryDirectory() as td:
        led = Path(td, "l.jsonl")
        a, b = Path(td, "vault-a"), Path(td, "vault-b")
        assert cli(led, a, "fix", "--label", "v1").returncode == 0
        r = cli(led, b, "draw")                   # empty dir -> fresh seed?
        assert r.returncode == 1 and "pinned" in r.stderr
        assert cli(led, a, "draw").returncode == 0
        assert cli(led, b, "reveal").returncode == 1
        assert cli(led, a, "reveal").returncode == 0


def test_vault_dir_pinned_on_first_draw_for_older_ledgers():
    with tempfile.TemporaryDirectory() as td:
        led = Path(td, "l.jsonl")
        a, b = Path(td, "vault-a"), Path(td, "vault-b")
        from shikiri import Vault
        Vault(Ledger(led)).fix_candidate({"label": "v1"},
                                         info={"label": "v1"})  # no vault_id
        # first draw attempt pins, even if it then crashes
        body = ("import shikiri_cli, shikiri\n"
                "shikiri.Vault.draw_seed = lambda *a, **k: os._exit(77)\n"
                f"shikiri_cli.main(['--ledger', {str(led)!r}, '--vault-dir', {str(a)!r}, 'draw'])")
        assert crash_run(10**6, "write", body) == 77
        r = cli(led, b, "draw")
        assert r.returncode == 1 and "pinned" in r.stderr
        assert cli(led, a, "draw").returncode == 0


def test_hardlinked_ledger_is_refused():
    with tempfile.TemporaryDirectory() as td:
        d1, d2 = Path(td, "one"), Path(td, "two")
        d1.mkdir(); d2.mkdir()
        p1 = d1 / "l.jsonl"
        Ledger(p1).register("a", "h", {"x": 0.5})
        os.link(p1, d2 / "l.jsonl")
        for p in (p1, d2 / "l.jsonl"):
            for act in (lambda: Ledger(p),
                        lambda: Ledger.repair(p)):
                try:
                    act()
                    assert False, "hard-linked ledger accepted"
                except ValueError as e:
                    assert "hard link" in str(e)
        r = cli(p1, None, "register", "--actor", "a", "--hypothesis", "h")
        assert r.returncode == 1 and "hard link" in r.stderr
        os.unlink(d2 / "l.jsonl")
        Ledger(p1).register("a", "h2", {"x": 0.5})   # fine once unlinked


def test_hardlink_created_after_open_is_caught_at_write():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td, "l.jsonl")
        led = Ledger(p)
        led.register("a", "h", {"x": 0.5})
        other = Path(td, "sub"); other.mkdir()
        os.link(p, other / "l.jsonl")
        try:
            led.register("a", "h2", {"x": 0.5})
            assert False, "append through a hard-linked ledger"
        except ValueError:
            pass


def test_verify_reports_pending_repair():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td, "l.jsonl")
        Ledger(p).register("a", "h", {"x": 0.5})
        Path(str(p) + ".repair-pending").write_text(
            json.dumps({"removed_bytes": 3, "repair_id": "r1"}))
        r = cli(p, None, "verify")
        assert r.returncode != 0 and "PENDING" in r.stdout
        assert cli(p, None, "anchor").returncode == 1
        assert cli(p, None, "repair").returncode == 0
        assert cli(p, None, "verify").returncode == 0


def test_readme_uses_one_candidate_path():
    import re
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    paths = re.findall(r"shikiri (?:fix|draw|reveal) --candidate (\S+)", text)
    assert len(paths) >= 3 and len(set(paths)) == 1, paths


def _draw_child(led, vault, q):
    import shikiri_cli, io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        code = shikiri_cli.main(["--ledger", led, "--vault-dir", vault, "draw"])
    q.put((code, buf.getvalue()))


def test_draw_waits_for_a_seed_being_written():
    # Exact interleaving from the v18 review: A is still writing its
    # pending seed when B arrives. B must not set A's file aside and draw
    # its own seed; ledger commitment and vault file must agree.
    import multiprocessing as mp, hashlib
    from shikiri import _FileLock
    with tempfile.TemporaryDirectory() as td:
        led, vault = Path(td, "l.jsonl"), Path(td, "vault")
        assert cli(led, vault, "fix", "--label", "v1").returncode == 0
        cand = [e for e in Ledger(led).entries
                if e["kind"] == "fix_candidate"][0]["payload"]["candidate_hash"]
        vault.mkdir(exist_ok=True)
        pending = vault / "seed.hex.pending"
        seed_a = "ab" * 32
        q = mp.Queue()
        with _FileLock(vault / ".draw.lock"):          # A holds the vault
            pending.write_text('{"seed": "ab')          # A: half written
            b = mp.Process(target=_draw_child, args=(str(led), str(vault), q))
            b.start()
            import time; time.sleep(0.7)               # B arrives meanwhile
            pending.write_text(json.dumps({"seed": seed_a,
                                           "candidate_hash": cand}))
        b.join(20)
        code, out = q.get(timeout=5)
        assert code == 0
        d = [e for e in Ledger(led).entries if e["kind"] == "draw_seed"]
        assert len(d) == 1
        r = cli(led, vault, "reveal")
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["seed"] == seed_a


def test_parallel_draws_always_reveal():
    import hashlib
    for _ in range(15):
        with tempfile.TemporaryDirectory() as td:
            led, vault = Path(td, "l.jsonl"), Path(td, "vault")
            cli(led, vault, "fix", "--label", "v1")
            base = [sys.executable, "-m", "shikiri_cli", "--ledger", str(led),
                    "--vault-dir", str(vault), "draw"]
            ps = [subprocess.Popen(base, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=ENV)
                  for _ in range(5)]
            codes = [p.wait() for p in ps]
            assert codes.count(0) == 1, codes
            r = cli(led, vault, "reveal")
            assert r.returncode == 0, r.stderr


def test_set_aside_is_recorded_even_after_a_crash():
    with tempfile.TemporaryDirectory() as td:
        led, vault = Path(td, "l.jsonl"), Path(td, "vault")
        cli(led, vault, "fix", "--label", "v1")
        vault.mkdir(exist_ok=True)
        (vault / "seed.hex").write_bytes(b'{"seed": "ab')
        body = ("import shikiri_cli, shikiri\n"
                "shikiri.Vault.draw_seed = lambda *a, **k: os._exit(77)\n"
                f"shikiri_cli.main(['--ledger', {str(led)!r}, '--vault-dir', {str(vault)!r}, 'draw'])")
        assert crash_run(10**6, "write", body) == 77   # set aside, then died
        assert list(vault.glob("seed.hex.incomplete-*"))
        r = cli(led, vault, "draw")
        assert r.returncode == 0, r.stderr
        d = [e for e in Ledger(led).entries if e["kind"] == "draw_seed"][0]
        assert d["payload"].get("set_aside_incomplete"), d["payload"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok {name}")
    print("all tests passed")
