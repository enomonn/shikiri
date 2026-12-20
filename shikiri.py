"""Shikiri — separation-of-duties infrastructure for multi-agent work.

Existing agent frameworks help AIs cooperate. Shikiri helps them *not*
trust each other: information barriers between roles, pre-registration
of hypotheses and predictions, secret evaluation conditions, and a
local recorder that no AI can rewrite.

Standard library only. MIT licensed.
"""
from __future__ import annotations

import hashlib
import os
import json
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path


def _hash(obj) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


def hash_path(path: str | Path) -> str:
    """SHA-256 over a file's bytes, or over every file in a directory
    (sorted relative paths + contents). .git and __pycache__ are skipped.
    Use this to fix what a candidate actually *is*, not just its name."""
    p = Path(path)
    if p.is_file():
        return hashlib.sha256(p.read_bytes()).hexdigest()
    if not p.is_dir():
        raise FileNotFoundError(f"no such file or directory: {p}")
    h = hashlib.sha256()
    root = p.resolve()
    for x in p.rglob("*"):
        if x.is_symlink():
            raise ValueError(f"symlink in candidate tree: {x}")
    for f in sorted(x for x in p.rglob("*") if x.is_file()):
        rel = f.relative_to(p)
        if any(part in (".git", "__pycache__") for part in rel.parts):
            continue
        h.update(rel.as_posix().encode("utf-8") + b"\0")
        h.update(hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()


class BarrierViolation(PermissionError):
    """A role tried to read information outside its compartment."""


class TornLedger(ValueError):
    """The last line was cut off mid-write (a crash). Nothing before it
    is touched; run `Ledger.repair()` / `shikiri repair` to set the
    fragment aside and record that it was removed."""


def _fsync_dir(d: Path) -> None:
    """Make a rename/link inside `d` durable (POSIX). No-op on Windows."""
    if os.name == "nt":
        return
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    written = 0
    while written < len(data):
        written += os.write(fd, data[written:])
    os.fsync(fd)


def _atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Write to a temporary file, fsync, then rename over `path`.
    A crash leaves either the old file, or the complete new one —
    never a half-written file at `path`."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                 | getattr(os, "O_BINARY", 0), mode)
    try:
        _write_all(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _refuse_hardlinked(path: Path, fd: int | None = None) -> None:
    """Locks are per directory, so two hard links to one ledger in
    different directories would not exclude each other and concurrent
    appends could interleave. Refuse such ledgers outright."""
    st = os.fstat(fd) if fd is not None else os.stat(path)
    if st.st_nlink > 1:
        raise ValueError(
            f"ledger has {st.st_nlink} hard links; refusing to use it "
            f"(writers through different links cannot share a lock). "
            f"Remove the extra links, or copy the file instead: {path}")


MAX_HYPOTHESIS = 10_000
MAX_PREDICTIONS = 100
MAX_PREDICTION_NAME = 200


def _read_entries(path: Path) -> list[dict]:
    data = path.read_bytes()
    if not data:
        return []
    if not data.endswith(b"\n"):
        cut = data.rfind(b"\n") + 1
        raise TornLedger(
            f"ledger ends with an incomplete line ({len(data) - cut} bytes "
            f"at offset {cut}); likely a crash during a write. Run "
            f"`shikiri repair` to set it aside: {path}")
    entries = []
    for n, line in enumerate(data.decode("utf-8").split("\n")[:-1], 1):
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            raise ValueError(f"ledger line {n} is not valid JSON "
                             f"(not a torn write; treat as tampering): {path}")
    return entries


_RESTART = object()


def _marker_path(path: Path) -> Path:
    return path.with_name(path.name + ".repair-pending")


class RedrawForbidden(RuntimeError):
    """Secret evaluation randomness may be drawn exactly once."""


# ---------------------------------------------------------------------------
# 1. Information barriers: capability grants per role
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Role:
    """A role sees only the compartments it was granted.

    Grants are capabilities, not prompts: information outside a role's
    compartments is not delivered to it at all.
    """
    name: str
    compartments: frozenset


    def can_read(self, compartment: str) -> bool:
        return compartment in self.compartments


class Store:
    """Compartmented information store. Reads are checked, never trusted."""

    def __init__(self):
        self._data: dict[str, dict[str, object]] = {}
        self._roles: dict[str, Role] = {}

    def add_role(self, role: Role) -> Role:
        self._roles[role.name] = role
        return role

    def put(self, compartment: str, key: str, value) -> None:
        self._data.setdefault(compartment, {})[key] = value

    def get(self, role: Role, compartment: str, key: str):
        if self._roles.get(role.name) is not role:
            raise BarrierViolation(f"unknown role: {role.name}")
        if not role.can_read(compartment):
            raise BarrierViolation(
                f"role '{role.name}' may not read compartment '{compartment}'"
            )
        return self._data.get(compartment, {})[key]

    def visible_keys(self, role: Role) -> dict[str, list[str]]:
        if self._roles.get(role.name) is not role:
            raise BarrierViolation(f"unknown role: {role.name}")
        return {
            c: sorted(self._data.get(c, {}))
            for c in sorted(role.compartments)
        }


# ---------------------------------------------------------------------------
# 2. Pre-registration ledger with hash chain + prediction scoring
# ---------------------------------------------------------------------------

class _FileLock:
    """Exclusive lock using the OS (fcntl / msvcrt).

    The OS releases it when the holding process dies, so a crash in the
    middle of a write never leaves the ledger locked forever. The lock
    file itself is kept; only the lock on it matters."""

    def __init__(self, path: Path, timeout: float = 10.0):
        self.path = Path(path)
        self.timeout = timeout
        self.fd = None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        deadline = time.time() + self.timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(self.fd, 0, os.SEEK_SET)
                    msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > deadline:
                    os.close(self.fd)
                    self.fd = None
                    raise TimeoutError(f"ledger lock held too long: {self.path}")
                time.sleep(0.01)

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None
        return False


def _ledger_locks(path: Path):
    """Locks for a ledger: by resolved path, and by inode when the file
    exists, so hardlink aliases share a lock too."""
    import contextlib
    locks = [_FileLock(path.with_suffix(path.suffix + ".lock"))]
    try:
        ino = path.stat().st_ino
    except OSError:
        ino = None
    if ino is not None:
        locks.append(_FileLock(path.with_name(f".shikiri-ino-{ino}.lock")))
    return contextlib.ExitStack(), locks


class Ledger:
    """Append-only, hash-chained record. The recorder is a program, not an AI.

    Entries are fixed before outcomes are known; the chain makes later
    edits detectable. Predictions carry probabilities and are scored
    with the Brier score once outcomes arrive.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path).resolve() if path else None
        self.entries: list[dict] = []
        if self.path and self.path.exists():
            _refuse_hardlinked(self.path)
            self.entries = _read_entries(self.path)
            if not self.verify_chain():
                raise ValueError(f"ledger chain verification failed: {self.path}")

    def _append(self, kind: str, actor: str, payload: dict,
                check=None) -> dict:
        """Append one entry. `check(entries)` runs on the freshest
        entries *inside* the lock and may raise to refuse the append, so
        rules like "one outcome per registration" or "draw once" hold
        even when several processes write at the same time."""
        if not self.path:
            if check:
                check(self.entries)
            return self._append_locked(kind, actor, payload)
        stack, locks = _ledger_locks(self.path)
        with stack:
            for lk in locks:
                stack.enter_context(lk)
            # Checked only while holding the lock: a repair that starts
            # (or crashes) between a check and the lock can no longer
            # let an append slip in ahead of the repair record.
            if self.repair_pending():
                raise TornLedger(
                    f"repair is pending for {self.path}; run `shikiri repair` first")
            if self.path.exists():
                _refuse_hardlinked(self.path)
            self.entries = _read_entries(self.path) if self.path.exists() else []
            if not self.verify_chain():
                raise ValueError(f"ledger chain verification failed: {self.path}")
            if check:
                check(self.entries)
            return self._append_locked(kind, actor, payload)

    def _append_locked(self, kind: str, actor: str, payload: dict) -> dict:
        prev = self.entries[-1]["hash"] if self.entries else "0" * 64
        entry = {
            "seq": len(self.entries),
            "ts": time.time(),
            "kind": kind,
            "actor": actor,
            "payload": payload,
            "prev": prev,
        }
        entry["hash"] = _hash({k: entry[k] for k in
                                ("seq", "ts", "kind", "actor", "payload", "prev")})
        if self.path:
            # One write call for the whole line, then fsync before the
            # lock is released, so a crash leaves at most a torn tail.
            line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT
                         | getattr(os, "O_BINARY", 0), 0o644)
            try:
                _refuse_hardlinked(self.path, fd)
                _write_all(fd, line)
            finally:
                os.close(fd)
        self.entries.append(entry)
        return entry

    def repair_pending(self) -> bool:
        """True if a repair started but its record is not written yet.
        Until `repair()` finishes, the ledger is not in a final state."""
        return bool(self.path) and _marker_path(self.path).exists()

    @classmethod
    def repair(cls, path: str | Path) -> dict | None:
        """Set aside a torn final line left by a crash.

        Only an incomplete *last* line (no trailing newline) is
        repairable. The fragment is saved next to the ledger, removed
        from it, and a `repair` entry records its size and hash, so the
        removal itself is part of the tamper-evident history. Anything
        else that is broken is refused: that looks like tampering.

        Crash-safe at every step: the side file and the pending marker
        are written atomically (temp file + rename) *before* the ledger
        is truncated, so rerunning `repair` after a crash at any point
        finishes the job. Returns the repair entry, or None if nothing
        needed repair."""
        path = Path(path).resolve()
        marker = _marker_path(path)
        stack, locks = _ledger_locks(path)
        with stack:
            for lk in locks:
                stack.enter_context(lk)
            if path.exists():
                _refuse_hardlinked(path)
            if marker.exists():
                entry = cls._finish_pending_repair(path, marker)
                if entry is not _RESTART:
                    return entry
            data = path.read_bytes() if path.exists() else b""
            if not data or data.endswith(b"\n"):
                return None
            cut = data.rfind(b"\n") + 1
            head, tail = data[:cut], data[cut:]
            tmp = cls()
            for n, line in enumerate(head.decode("utf-8").split("\n")[:-1], 1):
                if line.strip():
                    try:
                        tmp.entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        raise ValueError(
                            f"line {n} is broken too; not a torn write, refusing to repair")
            if not tmp.verify_chain():
                raise ValueError("chain does not verify before the torn line; "
                                 "refusing to repair")
            digest = hashlib.sha256(tail).hexdigest()
            side = path.with_name(f"{path.name}.torn-{digest[:12]}")
            if not side.exists() or side.read_bytes() != tail:
                _atomic_write(side, tail)
            info = {"removed_bytes": len(tail), "removed_sha256": digest,
                    "saved_to": side.name,
                    "repair_id": hashlib.sha256(
                        tail + str(time.time_ns()).encode()).hexdigest()[:16]}
            # 1) marker, complete or absent  2) truncate  3) record  4) unmark
            _atomic_write(marker, json.dumps(info).encode("utf-8"))
            with open(path, "r+b") as f:
                f.truncate(cut)
                f.flush()
                os.fsync(f.fileno())
            led = cls()
            led.path = path
            led.entries = tmp.entries
            entry = led._append_locked("repair", "shikiri", info)
            marker.unlink()
            _fsync_dir(marker.parent)
            return entry

    @classmethod
    def _finish_pending_repair(cls, path: Path, marker: Path):
        """A previous repair crashed. Finish it, or start over if the
        marker shows it never got as far as truncating."""
        raw = marker.read_bytes()
        try:
            info = json.loads(raw.decode("utf-8"))
            if not isinstance(info, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            info = None
        data = path.read_bytes() if path.exists() else b""
        torn = bool(data) and not data.endswith(b"\n")
        if info is None:
            if torn:
                # The marker is always written before truncation, so an
                # unreadable marker plus a still-torn tail means nothing
                # was removed yet: discard it and repair from scratch.
                marker.unlink()
                _fsync_dir(marker.parent)
                return _RESTART
            # Unreadable marker on an already-clean ledger: we cannot
            # know what was removed. Record that fact, with the marker's
            # own bytes hashed, rather than stay stuck or stay silent.
            info = {"marker_unreadable": True,
                    "marker_bytes": len(raw),
                    "marker_sha256": hashlib.sha256(raw).hexdigest(),
                    "repair_id": hashlib.sha256(
                        raw + str(time.time_ns()).encode()).hexdigest()[:16]}
        elif torn:
            cut = data.rfind(b"\n") + 1
            with open(path, "r+b") as f:
                f.truncate(cut)
                f.flush()
                os.fsync(f.fileno())
        entries = _read_entries(path) if path.exists() else []
        led = cls()
        led.path = path
        led.entries = entries
        if not led.verify_chain():
            raise ValueError("chain does not verify; refusing to finish repair")
        rid = info.get("repair_id")
        if rid is not None and any(
                e["kind"] == "repair" and e["payload"].get("repair_id") == rid
                for e in entries):
            entry = None  # already recorded; only the marker was left
        else:
            entry = led._append_locked("repair", "shikiri", info)
        marker.unlink()
        _fsync_dir(marker.parent)
        return entry

    def register(self, actor: str, hypothesis: str,
                 predictions: dict[str, float] | None = None,
                 subject: dict | None = None, check=None) -> dict:
        """Fix a hypothesis and probabilistic predictions before the fact.

        `subject` optionally says what the claim is about in machine-
        readable form (e.g. a PR number and merge commit), so outcomes
        can be found and recorded automatically. `check(entries)` runs
        inside the lock, e.g. to refuse a duplicate claim."""
        if not isinstance(hypothesis, str) or not hypothesis.strip():
            raise ValueError("hypothesis must be a non-empty string")
        if len(hypothesis) > MAX_HYPOTHESIS:
            raise ValueError(f"hypothesis too long (max {MAX_HYPOTHESIS} characters)")
        predictions = predictions or {}
        if not isinstance(predictions, dict):
            raise ValueError("predictions must be a mapping")
        if len(predictions) > MAX_PREDICTIONS:
            raise ValueError(f"too many predictions (max {MAX_PREDICTIONS})")
        for name, p in predictions.items():
            if not isinstance(name, str) or not 1 <= len(name) <= MAX_PREDICTION_NAME:
                raise ValueError(
                    f"prediction names must be 1-{MAX_PREDICTION_NAME} characters")
            if (isinstance(p, bool) or not isinstance(p, (int, float))
                    or not 0.0 <= p <= 1.0):
                raise ValueError(f"prediction '{name}' not a probability: {p}")
        payload = {"hypothesis": hypothesis, "predictions": predictions}
        if subject is not None:
            if not isinstance(subject, dict):
                raise ValueError("subject must be a mapping")
            payload["subject"] = subject
        return self._append("register", actor, payload, check=check)

    def record_outcome(self, actor: str, registration_seq: int,
                       outcomes: dict[str, bool],
                       authorized: set[str] | None = None,
                       evidence: dict | None = None) -> dict:
        """Record an outcome once. Duplicate outcomes for the same
        registration are refused, and if `authorized` is given only
        those actors (e.g. the judge role) may record outcomes."""
        if authorized is not None and actor not in authorized:
            raise BarrierViolation(f"'{actor}' may not record outcomes")
        def check(entries):
            if not (0 <= registration_seq < len(entries)
                    and entries[registration_seq]["kind"] == "register"):
                raise ValueError(
                    f"entry {registration_seq} is not a registration")
            reg = entries[registration_seq]
            if reg["actor"] == actor:
                raise BarrierViolation(
                    f"'{actor}' may not record the outcome of its own claims")
            predicted = set(reg["payload"]["predictions"])
            if not isinstance(outcomes, dict) or set(outcomes) != predicted:
                raise ValueError(
                    "outcomes must cover exactly the predicted names: "
                    f"{sorted(predicted)}")
            if any(not isinstance(v, bool) for v in outcomes.values()):
                raise ValueError("outcome values must be true or false")
            for e in entries:
                if (e["kind"] == "outcome"
                        and e["payload"]["registration"] == registration_seq):
                    raise ValueError(
                        f"outcome already recorded for registration {registration_seq}")
        payload = {"registration": registration_seq, "outcomes": outcomes}
        if evidence is not None:
            if not isinstance(evidence, dict):
                raise ValueError("evidence must be a mapping")
            payload["evidence"] = evidence
        return self._append("outcome", actor, payload, check=check)

    def head(self) -> str:
        """Latest entry hash. Anchor this externally (git push,
        OpenTimestamps, another machine): the chain alone detects
        partial edits, but only an external anchor detects a wholesale
        rewrite of the file, and only an external timestamp proves a
        registration really predates its outcome."""
        return self.entries[-1]["hash"] if self.entries else "0" * 64

    def anchor(self) -> dict:
        return {"entries": len(self.entries), "head": self.head(),
                "anchored_at": time.time()}

    def verify_anchor(self, anchor: dict) -> bool:
        n = anchor["entries"]
        if len(self.entries) < n:
            return False
        head_at_anchor = self.entries[n - 1]["hash"] if n else "0" * 64
        return head_at_anchor == anchor["head"] and self.verify_chain()

    def verify_chain(self) -> bool:
        prev = "0" * 64
        for i, e in enumerate(self.entries):
            if e["seq"] != i or e["prev"] != prev:
                return False
            expect = _hash({k: e[k] for k in
                            ("seq", "ts", "kind", "actor", "payload", "prev")})
            if expect != e["hash"]:
                return False
            prev = e["hash"]
        return True

    def scorecard(self) -> dict[str, dict]:
        """Brier scores per actor. Lower is better; 0 is perfect.

        Rounded to 4 decimal places so output stays readable.
        """
        regs = {e["seq"]: e for e in self.entries if e["kind"] == "register"}
        totals: dict[str, list[float]] = {}
        for e in self.entries:
            if e["kind"] != "outcome":
                continue
            reg = regs.get(e["payload"]["registration"])
            if not reg:
                continue
            actor = reg["actor"]
            for name, happened in e["payload"]["outcomes"].items():
                p = reg["payload"]["predictions"].get(name)
                if p is None:
                    continue
                totals.setdefault(actor, []).append((p - (1.0 if happened else 0.0)) ** 2)
        return {
            actor: {"n": len(v), "brier": round(sum(v) / len(v), 4)}
            for actor, v in totals.items()
        }


# ---------------------------------------------------------------------------
# 3. Secret evaluation vault: randomness drawn once, after fixing the candidate
# ---------------------------------------------------------------------------

class Vault:
    """Secret evaluation conditions, isolated from the builders.

    The candidate must be fixed (by hash) before randomness is drawn,
    and the draw happens exactly once. Redrawing is refused by the
    mechanism, not by a promise.
    """

    def __init__(self, ledger: Ledger | None = None):
        self.ledger = ledger
        self._candidate_hash: str | None = None
        self._seed: bytes | None = None
        # Reconstruct state from the ledger, so recreating the Vault
        # (or restarting the process) does not reset the one-draw rule.
        # The seed itself is never written to the ledger; only its
        # commitment is. A restarted vault can refuse redraws but
        # cannot reveal — keep the original process alive until reveal,
        # or store the seed in the isolated evaluation environment.
        if ledger is not None:
            for e in ledger.entries:
                if e["kind"] == "fix_candidate":
                    self._candidate_hash = e["payload"]["candidate_hash"]
                elif e["kind"] == "draw_seed":
                    self._seed = b""  # drawn; value held by original vault

    def fix_candidate(self, candidate, info: dict | None = None) -> str:
        if self._candidate_hash is not None:
            raise RedrawForbidden("candidate already fixed")
        candidate_hash = _hash(candidate)
        if self.ledger:
            def check(entries):
                if any(e["kind"] == "fix_candidate" for e in entries):
                    raise RedrawForbidden("candidate already fixed")
            payload = {"candidate_hash": candidate_hash}
            if info:
                payload.update(info)
            self.ledger._append("fix_candidate", "vault", payload, check=check)
        self._candidate_hash = candidate_hash
        return candidate_hash

    def draw_seed(self, bits: int = 256, seed: bytes | None = None,
                  info: dict | None = None) -> str:
        """Draw secret randomness once. Returns only a commitment hash;
        the seed itself stays in the vault until reveal()."""
        if self._candidate_hash is None:
            raise RuntimeError("fix the candidate before drawing randomness")
        if self._seed is not None:
            raise RedrawForbidden("seed already drawn; redrawing is forbidden")
        if bits < 128:
            raise ValueError("secret randomness must be at least 128 bits")
        if seed is None:
            seed = secrets.token_bytes(bits // 8)
        elif len(seed) * 8 < 128:
            raise ValueError("secret randomness must be at least 128 bits")
        bits = len(seed) * 8
        commitment = hashlib.sha256(seed).hexdigest()
        if self.ledger:
            def check(entries):
                if not any(e["kind"] == "fix_candidate" for e in entries):
                    raise RuntimeError("fix the candidate before drawing randomness")
                if any(e["kind"] == "draw_seed" for e in entries):
                    raise RedrawForbidden("seed already drawn; redrawing is forbidden")
            payload = dict(info or {})
            payload.update({"commitment": commitment, "bits": bits})
            self.ledger._append("draw_seed", "vault", payload, check=check)
        self._seed = seed  # kept only after the ledger accepted the draw
        return commitment

    def reveal(self) -> str:
        """Reveal the seed after evaluation, so anyone can verify the
        commitment matched what was drawn before the run."""
        if self._seed is None:
            raise RuntimeError("no seed drawn yet")
        if self._seed == b"":
            raise RuntimeError(
                "seed was drawn by a previous vault process and is not "
                "held here; reveal must happen in the original isolated "
                "environment")
        return self._seed.hex()

    @staticmethod
    def check_commitment(seed_hex: str, commitment: str) -> bool:
        return hashlib.sha256(bytes.fromhex(seed_hex)).hexdigest() == commitment


# ---------------------------------------------------------------------------
# 4. Process isolation: compartments as directories, roles as subprocesses
# ---------------------------------------------------------------------------

import os
import subprocess
import sys


class FileStore:
    """Compartments as directories on disk.

    Honest trust boundary: an in-process Store cannot stop code in the
    same Python process from touching private attributes. Real
    separation needs separate processes (and ideally separate OS
    users / machines). FileStore + run_role() provide that: each role
    runs as a subprocess whose working view contains only the
    compartments it was granted, passed as read-only paths.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, compartment: str, key: str, value) -> None:
        d = self.root / compartment
        d.mkdir(exist_ok=True)
        (d / f"{key}.json").write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def compartment_path(self, role: Role, compartment: str) -> Path:
        if not role.can_read(compartment):
            raise BarrierViolation(
                f"role '{role.name}' may not read compartment '{compartment}'")
        return self.root / compartment


def run_role(role: Role, store: FileStore, script: str,
             timeout: float = 60.0) -> subprocess.CompletedProcess:
    """Run a role's code in a subprocess.

    Only the granted compartments are copied into a fresh temporary
    directory, and the environment is built from scratch (PATH and
    SHIKIRI_* only). The script is never told where the original store
    lives, so ../criteria has nothing to find.

    Honest limit: this runs as the same OS user, so a determined
    script can search the filesystem. A real wall needs a separate
    OS user, a container, or a separate machine. This function is a
    convenience boundary, not a security boundary against hostile code.
    """
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory(prefix="shikiri-role-") as td:
        granted = {}
        for c in sorted(role.compartments):
            src = store.compartment_path(role, c)
            if src.is_symlink():
                raise BarrierViolation(
                    f"compartment '{c}' is a symlink; refusing to copy")
            dst = Path(td) / c
            if src.exists():
                root = src.resolve()
                for f in src.rglob("*"):
                    if f.is_symlink() and root not in f.resolve().parents \
                            and f.resolve() != root:
                        raise BarrierViolation(
                            f"symlink escapes compartment '{c}': {f}")
                shutil.copytree(src, dst, symlinks=False)
            else:
                dst.mkdir()
            granted[c] = str(dst)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SHIKIRI_ROLE": role.name,
            "SHIKIRI_COMPARTMENTS": json.dumps(granted),
            "PYTHONIOENCODING": "utf-8",
        }
        if os.name == "nt":
            # Windows Python needs SYSTEMROOT to start (random, sockets).
            for k in ("SYSTEMROOT", "SystemRoot"):
                if k in os.environ:
                    env["SYSTEMROOT"] = os.environ[k]
                    break
        return subprocess.run([sys.executable, "-c", script],
                              capture_output=True, text=True, encoding="utf-8",
                              env=env, cwd=td, timeout=timeout)
