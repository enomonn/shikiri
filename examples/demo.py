"""Demo: a builder that cannot see the judgment criteria, a strategy
role whose predictions are scored, and a vault that refuses redraws."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from shikiri import BarrierViolation, Ledger, RedrawForbidden, Role, Store, Vault

store = Store()
builder = store.add_role(Role("builder", frozenset({"design", "results"})))
strategy = store.add_role(Role("strategy", frozenset({"design"})))
judge = store.add_role(Role("judge", frozenset({"criteria", "results"})))

store.put("criteria", "pass_threshold", 0.8)
store.put("design", "candidate", "candidate-v1")

print("builder sees:", store.visible_keys(builder))
try:
    store.get(builder, "criteria", "pass_threshold")
except BarrierViolation as e:
    print("barrier:", e)

ledger = Ledger()
reg = ledger.register(
    "strategy",
    "candidate v1 passes the stage test",
    {"pass": 0.7, "no_shortcut_found": 0.6},
)
print("pre-registered at seq", reg["seq"], "hash", reg["hash"][:12])

vault = Vault(ledger)
vault.fix_candidate(store.get(builder, "design", "candidate"))
commitment = vault.draw_seed()
print("seed commitment:", commitment[:12])
try:
    vault.draw_seed()
except RedrawForbidden as e:
    print("vault:", e)

# ... evaluation runs in the isolated environment with the secret seed ...
ledger.record_outcome("judge", reg["seq"],
                      {"pass": True, "no_shortcut_found": True})
print("seed revealed:", vault.reveal()[:16], "...")
print("commitment checks out:",
      Vault.check_commitment(vault.reveal(), commitment))
print("chain valid:", ledger.verify_chain())
print("scorecard:", ledger.scorecard())
