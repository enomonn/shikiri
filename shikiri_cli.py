"""Command-line interface for Shikiri.

Examples:
    shikiri --ledger ledger.jsonl register --actor strategy \
        --hypothesis "candidate v3 passes" --predict pass=0.7
    shikiri --ledger ledger.jsonl outcome --actor judge --seq 0 \
        --result pass=true --authorized judge
    shikiri --ledger ledger.jsonl scorecard
    shikiri --ledger ledger.jsonl verify
    shikiri --ledger ledger.jsonl anchor
    shikiri --ledger ledger.jsonl --vault-dir ./vault fix --candidate ./candidate-v3/
    shikiri --ledger ledger.jsonl --vault-dir ./vault draw --candidate ./candidate-v3/
    shikiri --ledger ledger.jsonl --vault-dir ./vault reveal --candidate ./candidate-v3/
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import hashlib
import secrets
import time

from shikiri import (BarrierViolation, Ledger, RedrawForbidden, TornLedger,
                     Vault, _FileLock, _fsync_dir, _write_all, hash_path)


def _parse_kv(items, cast):
    out = {}
    for item in items or []:
        key, _, value = item.partition("=")
        out[key] = cast(value)
    return out


def _bool(value: str) -> bool:
    v = value.strip().lower()
    if v == "true":
        return True
    if v == "false":
        return False
    raise ValueError(f"result must be true or false, got {value!r}")


def _vault_dir(args) -> Path:
    """Default: outside the working directory, in the user's home,
    one folder per ledger, so builders working in the project folder
    do not find the seed next to their files."""
    if args.vault_dir:
        return Path(args.vault_dir)
    key = hashlib.sha256(
        str(Path(args.ledger).resolve()).encode("utf-8")).hexdigest()[:16]
    return Path.home() / ".shikiri-vault" / key


def _vault(args, ledger) -> Vault:
    vault = Vault(ledger)
    seed_file = _vault_dir(args) / "seed.hex"
    if seed_file.exists() and vault._seed == b"":
        # The isolated evaluation environment holds the seed; the
        # ledger only ever saw its commitment.
        try:
            seed, _ = _read_seed_file(seed_file)
        except _IncompleteSeed as e:
            raise ValueError(f"{e}; it does not match the ledger's commitment")
        commitments = [e["payload"]["commitment"] for e in ledger.entries
                       if e["kind"] == "draw_seed"]
        if commitments and not Vault.check_commitment(seed.hex(), commitments[-1]):
            raise ValueError(f"seed file does not match the ledger's commitment: {seed_file}")
        vault._seed = seed
    return vault


def _vault_id(vault_dir: Path) -> str:
    """Identify a vault directory without writing its path to the ledger."""
    canon = os.path.normcase(str(Path(vault_dir).resolve()))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]


def _pinned_vault_id(entries) -> str | None:
    """The vault location fixed in the ledger: recorded by `fix` (v18+),
    or by a `vault_pin` entry for ledgers fixed by older versions."""
    for e in entries:
        if e["kind"] == "fix_candidate" and "vault_id" in e["payload"]:
            return e["payload"]["vault_id"]
        if e["kind"] == "vault_pin":
            return e["payload"]["vault_id"]
    return None


def _check_vault_pin(args, ledger, create: bool) -> None:
    """Refuse to use a vault directory other than the pinned one, so a
    crashed draw cannot be "retried" against an empty directory to get a
    fresh seed. Older ledgers without a pin are pinned on first draw."""
    here = _vault_id(_vault_dir(args))
    pinned = _pinned_vault_id(ledger.entries)
    if pinned is None and create:
        def check(entries):
            if _pinned_vault_id(entries) is not None:
                raise ValueError("vault location was pinned concurrently; retry")
        ledger._append("vault_pin", "shikiri", {"vault_id": here}, check=check)
        pinned = here
    if pinned is not None and pinned != here:
        raise ValueError(
            "this vault directory is not the one pinned when the candidate "
            f"was fixed (pinned id {pinned}, this one {here}). Use the same "
            "--vault-dir (or the same default) as at `fix`; the vault "
            "location cannot change between fix and reveal.")


class _IncompleteSeed(ValueError):
    pass


def _read_seed_file(seed_file: Path):
    """Return (seed, candidate_hash). Older files hold only the hex seed
    (candidate_hash None). A file that does not hold a full >=128-bit
    seed raises _IncompleteSeed."""
    try:
        text = seed_file.read_text(encoding="utf-8").strip()
        if text.startswith("{"):
            data = json.loads(text)
            seed, bound = bytes.fromhex(data["seed"]), data.get("candidate_hash")
        else:
            seed, bound = bytes.fromhex(text), None
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise _IncompleteSeed(f"unreadable seed file {seed_file}: {e}")
    if len(seed) * 8 < 128 or not (bound is None or isinstance(bound, str)):
        raise _IncompleteSeed(f"seed file holds no complete seed: {seed_file}")
    return seed, bound


def _link_no_overwrite(src: Path, dst: Path) -> None:
    """Put `src` at `dst` atomically, failing if `dst` exists."""
    if os.name == "nt":
        os.rename(src, dst)          # refuses to overwrite on Windows
        return
    try:
        os.link(src, dst)            # refuses to overwrite on POSIX
    except FileExistsError:
        raise
    except OSError:
        if dst.exists():             # filesystem without hard links
            raise FileExistsError(dst)
        os.rename(src, dst)
        return
    os.unlink(src)


def _prepare_vault_dir(vault_dir: Path) -> None:
    vault_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(vault_dir, 0o700)


def _set_aside_names(vault_dir: Path) -> list[str]:
    """Incomplete seed files moved aside, read back from disk. The files
    are kept, so this record survives a crash between moving one aside
    and the ledger commit: the next draw lists it again."""
    return sorted(f.name for f in vault_dir.glob("seed.hex*.incomplete-*"))


def _pending_or_new_seed(seed_file: Path, candidate_hash: str):
    """Make sure a seed bound to the fixed candidate is on disk BEFORE
    the ledger records its commitment. Returns the seed.

    Must be called while holding the vault's draw lock (see `_draw`), so
    no other draw is writing in this directory at the same time.

    * Writing is crash-safe: the seed goes to `seed.hex.pending`
      (fsynced), then is linked into place as `seed.hex`. `seed.hex`
      therefore only ever appears complete.
    * If a previous draw crashed before the ledger accepted it, the
      complete pending seed is committed now instead of a new one, so
      crashing on purpose never buys a redraw.
    * A file that never held a complete seed (a crash mid-write) was
      never committed and never usable. It is moved aside, not deleted,
      a fresh seed is drawn, and the ledger entry lists it.
    * A complete seed for another candidate, or with no candidate (e.g.
      planted before the candidate was fixed), is refused."""
    pending = seed_file.with_name(seed_file.name + ".pending")
    for f in (seed_file, pending):
        if not f.exists():
            continue
        try:
            seed, bound = _read_seed_file(f)
        except _IncompleteSeed:
            os.replace(f, f.with_name(f"{f.name}.incomplete-{time.time_ns()}"))
            _fsync_dir(f.parent)
            continue
        if bound != candidate_hash:
            raise ValueError(
                f"pending seed file is not bound to the fixed candidate "
                f"(file: {bound}, ledger: {candidate_hash}); refusing to use it. "
                f"Inspect {f}: someone may have planted it.")
        if f == pending:
            _link_no_overwrite(pending, seed_file)
            _fsync_dir(seed_file.parent)
        return seed
    seed = secrets.token_bytes(32)
    body = json.dumps({"seed": seed.hex(),
                       "candidate_hash": candidate_hash}).encode("utf-8")
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | getattr(os, "O_BINARY", 0), 0o600)
    try:
        _write_all(fd, body)
    finally:
        os.close(fd)
    _link_no_overwrite(pending, seed_file)
    _fsync_dir(seed_file.parent)
    return seed


def _draw(args) -> dict:
    """The whole draw as one critical section under the vault lock:
    read the freshest ledger -> settle the seed on disk -> commit it.
    A second draw waits, then sees the commitment and is refused, so the
    ledger's commitment and the vault's seed can never diverge. The OS
    drops the lock if the process dies."""
    vault_dir = _vault_dir(args)
    _prepare_vault_dir(vault_dir)
    with _FileLock(vault_dir / ".draw.lock", timeout=60.0):
        ledger = Ledger(args.ledger)                  # fresh, inside the lock
        if any(e["kind"] == "draw_seed" for e in ledger.entries):
            raise RedrawForbidden("seed already drawn; redrawing is forbidden")
        vault = Vault(ledger)
        if vault._candidate_hash is None:
            raise RuntimeError("fix the candidate before drawing randomness")
        seed = _pending_or_new_seed(vault_dir / "seed.hex", vault._candidate_hash)
        aside = _set_aside_names(vault_dir)
        notes = {"set_aside_incomplete": aside} if aside else {}
        commitment = vault.draw_seed(seed=seed, info=notes)
        return {"commitment": commitment, **notes}


_CODE_REVIEW_GUIDE = """# Shikiri: code-review workflow

Two AIs, separated duties. The builder writes code; the reviewer
registers a probabilistic claim *before* merge; later, someone else
records what actually happened. The scorecard shows whose claims
hold up.

## Roles

- **builder** — writes the change. May not record outcomes.
- **reviewer** — reviews and pre-registers a claim, e.g.
  "this PR is bug-free" with a probability.
- **judge** — after a set period (e.g. one week), records whether a
  bug actually appeared. Only the judge records outcomes.

## Flow

```bash
# Reviewer, before merge:
shikiri register --actor reviewer \
    --hypothesis "PR #123 is bug-free" --predict bug_free=0.8

# Judge, one week later:
shikiri outcome --actor judge --seq <seq> \
    --result bug_free=true --authorized judge

# Any time:
shikiri scorecard
shikiri verify
shikiri anchor   # push this hash to git so history cannot be rewritten
```

## Rules that make it mean something

- Predictions are registered before outcomes are known. No exceptions.
- The builder never records outcomes. The reviewer never judges
  their own claim.
- Anchor the ledger head externally (git push, timestamp) on a
  schedule, or the whole file could be rewritten.
"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="shikiri", description=__doc__)
    ap.add_argument("--ledger", default="shikiri-ledger.jsonl",
                    help="path to the ledger file (default: %(default)s)")
    ap.add_argument("--vault-dir", default=None,
                    help="isolated directory holding the vault seed "
                         "(default: ~/.shikiri-vault/<ledger id>, outside "
                         "the working directory)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("register", help="pre-register a hypothesis + predictions")
    p.add_argument("--actor", required=True)
    p.add_argument("--hypothesis", required=True)
    p.add_argument("--predict", action="append", metavar="NAME=PROB",
                   help="probabilistic prediction, repeatable")

    p = sub.add_parser("outcome", help="record an outcome (once, authorized actors only)")
    p.add_argument("--actor", required=True)
    p.add_argument("--seq", type=int, required=True)
    p.add_argument("--result", action="append", metavar="NAME=true|false",
                   required=True)
    p.add_argument("--authorized", action="append",
                   help="actors allowed to record outcomes, repeatable")

    sub.add_parser("scorecard", help="Brier scores per actor")
    sub.add_parser("verify", help="verify the ledger hash chain")
    sub.add_parser("anchor", help="print the head hash to anchor externally")
    sub.add_parser("repair", help="set aside a torn last line left by a crash")

    p = sub.add_parser("init", help="set up a ledger and role template")
    p.add_argument("--template", default="code-review",
                   choices=["code-review"],
                   help="workflow template (default: %(default)s)")

    p = sub.add_parser("fix", help="fix a candidate in the vault")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--candidate", metavar="PATH",
                   help="file or directory; its contents are hashed")
    g.add_argument("--label", metavar="TEXT",
                   help="fix only a text label (does NOT pin the contents)")
    for name, helptext in (("draw", "draw secret randomness (once)"),
                           ("reveal", "reveal the seed after evaluation")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--candidate", metavar="PATH",
                       help="re-verify the candidate contents still match "
                            "what was fixed; refused if they changed")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "init":
            ledger = Ledger(args.ledger)
            if not ledger.entries:
                ledger._append("init", "shikiri",
                               {"template": args.template})
            guide = Path("SHIKIRI.md")
            if not guide.exists():
                guide.write_text(_CODE_REVIEW_GUIDE, encoding="utf-8")
            print(json.dumps({"ledger": args.ledger,
                              "guide": str(guide),
                              "template": args.template}))
            return 0
        if args.cmd == "repair":
            entry = Ledger.repair(args.ledger)
            print(json.dumps(entry["payload"] if entry else {"repaired": False},
                             ensure_ascii=False))
            return 0
        ledger = Ledger(args.ledger)
        if args.cmd == "register":
            entry = ledger.register(
                args.actor, args.hypothesis,
                _parse_kv(args.predict, float))
            print(json.dumps({"seq": entry["seq"], "hash": entry["hash"]}))
        elif args.cmd == "outcome":
            entry = ledger.record_outcome(
                args.actor, args.seq,
                _parse_kv(args.result, _bool),
                authorized=set(args.authorized) if args.authorized else None)
            print(json.dumps({"seq": entry["seq"], "hash": entry["hash"]}))
        elif args.cmd == "scorecard":
            print(json.dumps(ledger.scorecard()))
        elif args.cmd == "verify":
            ok = ledger.verify_chain()
            if ok and ledger.repair_pending():
                print("chain valid so far, but a REPAIR IS PENDING "
                      "(not final): run `shikiri repair`")
                return 1
            print("chain valid" if ok else "chain INVALID")
            return 0 if ok else 1
        elif args.cmd == "anchor":
            if ledger.repair_pending():
                raise TornLedger("a repair is pending; run `shikiri repair` "
                                 "before anchoring")
            print(json.dumps(ledger.anchor(), indent=2))
        elif args.cmd == "fix":
            vault = _vault(args, ledger)
            if args.candidate is not None:
                fixed = {"path": Path(args.candidate).name,
                         "content_sha256": hash_path(args.candidate)}
            else:
                print("warning: --label pins only the text, not the "
                      "candidate's contents", file=sys.stderr)
                fixed = {"label": args.label}
            # The vault location is pinned here, next to the candidate.
            info = {**fixed, "vault_id": _vault_id(_vault_dir(args))}
            print(json.dumps(
                {"candidate_hash": vault.fix_candidate(fixed, info=info),
                 **fixed}, ensure_ascii=False))
        elif args.cmd in ("draw", "reveal"):
            fixed_info = next((e["payload"] for e in ledger.entries
                               if e["kind"] == "fix_candidate"), None)
            if fixed_info is None:
                raise RuntimeError("fix the candidate before drawing randomness")
            expect = fixed_info.get("content_sha256")
            if expect is not None:
                if args.candidate is None:
                    raise ValueError(
                        "candidate was fixed by contents; --candidate PATH "
                        "is required to re-verify it has not changed")
                if hash_path(args.candidate) != expect:
                    raise ValueError(
                        "candidate contents changed since fixing; refusing")
            elif args.candidate is not None:
                raise ValueError(
                    "candidate was fixed by label, not contents; "
                    "nothing to re-verify")
            drawn = any(e["kind"] == "draw_seed" for e in ledger.entries)
            if args.cmd == "draw" and drawn:
                raise RedrawForbidden("seed already drawn; redrawing is forbidden")
            _check_vault_pin(args, ledger, create=(args.cmd == "draw"))
            if args.cmd == "draw":
                # Owner-only from creation. On Windows the mode is mostly
                # ignored, so keep the vault dir on a separate account/machine.
                print(json.dumps(_draw(args)))
            else:
                print(json.dumps({"seed": _vault(args, ledger).reveal()}))
    except (BarrierViolation, RedrawForbidden, ValueError, RuntimeError,
            TimeoutError,
            FileNotFoundError, FileExistsError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
