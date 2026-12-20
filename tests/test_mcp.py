import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from shikiri import Ledger  # noqa: E402


def _session(ledger, actor, messages):
    """Run the server as a real subprocess, send messages, return responses."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    lines = "".join((m if isinstance(m, str) else json.dumps(m, ensure_ascii=False)) + "\n"
                    for m in messages)
    r = subprocess.run([sys.executable, "-m", "shikiri_mcp",
                        "--ledger", ledger, "--actor", actor],
                       input=lines, capture_output=True, text=True,
                       encoding="utf-8", env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    return [json.loads(l) for l in r.stdout.splitlines() if l.strip()]


def _init(i=0):
    return {"jsonrpc": "2.0", "id": i, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "0"}}}


def _call(i, name, arguments):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


def test_only_register_and_scorecard_are_exposed():
    with tempfile.TemporaryDirectory() as td:
        out = _session(f"{td}/l.jsonl", "reviewer", [
            _init(),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        ])
        assert len(out) == 2  # the notification gets no response
        assert out[0]["result"]["protocolVersion"] == "2025-06-18"
        names = sorted(t["name"] for t in out[1]["result"]["tools"])
        assert names == ["register", "scorecard"]


def test_register_uses_the_fixed_actor():
    with tempfile.TemporaryDirectory() as td:
        led = f"{td}/l.jsonl"
        out = _session(led, "reviewer", [
            _init(),
            _call(1, "register", {"hypothesis": "PR #1 にバグはない",
                                  "predictions": {"bug_free": 0.8}}),
        ])
        assert out[1]["result"]["isError"] is False
        entries = Ledger(led).entries
        assert entries[0]["actor"] == "reviewer"
        assert entries[0]["payload"]["hypothesis"] == "PR #1 にバグはない"


def test_ai_cannot_change_actor():
    with tempfile.TemporaryDirectory() as td:
        led = f"{td}/l.jsonl"
        out = _session(led, "reviewer", [
            _init(),
            _call(1, "register", {"hypothesis": "h", "actor": "judge",
                                  "predictions": {"a": 0.5}}),
            _call(2, "scorecard", {"actor": "judge"}),
        ])
        assert out[1]["result"]["isError"] is True
        assert out[2]["result"]["isError"] is True
        assert not Path(led).exists() or Ledger(led).entries == []


def test_no_outcome_tool_and_ledger_untouched():
    with tempfile.TemporaryDirectory() as td:
        led = f"{td}/l.jsonl"
        Ledger(led).register("reviewer", "h", {"a": 0.9})
        out = _session(led, "reviewer", [
            _init(),
            _call(1, "outcome", {"registration_seq": 0, "outcomes": {"a": True}}),
            _call(2, "record_outcome", {"registration_seq": 0,
                                        "outcomes": {"a": True}}),
            {"jsonrpc": "2.0", "id": 3, "method": "outcome",
             "params": {"seq": 0}},
        ])
        assert out[1]["error"]["code"] == -32602
        assert out[2]["error"]["code"] == -32602
        assert out[3]["error"]["code"] == -32601
        entries = Ledger(led).entries
        assert [e["kind"] for e in entries] == ["register"]


def test_bad_predictions_are_refused():
    with tempfile.TemporaryDirectory() as td:
        led = f"{td}/l.jsonl"
        bad = [
            {"hypothesis": "h", "predictions": {"a": 1.5}},
            {"hypothesis": "h", "predictions": {"a": -0.1}},
            {"hypothesis": "h", "predictions": {"a": True}},
            {"hypothesis": "h", "predictions": {"a": "0.5"}},
            {"hypothesis": "h", "predictions": {}},
            {"hypothesis": "", "predictions": {"a": 0.5}},
            {"predictions": {"a": 0.5}},
        ]
        out = _session(led, "reviewer",
                       [_init()] + [_call(i + 1, "register", a)
                                    for i, a in enumerate(bad)])
        assert all(r["result"]["isError"] for r in out[1:])
        assert not Path(led).exists() or Ledger(led).entries == []


def test_scorecard_reflects_outcomes_recorded_elsewhere():
    with tempfile.TemporaryDirectory() as td:
        led = f"{td}/l.jsonl"
        out = _session(led, "reviewer", [
            _init(),
            _call(1, "register", {"hypothesis": "h", "predictions": {"a": 0.9}}),
        ])
        seq = out[1]["result"]["structuredContent"]["seq"]
        Ledger(led).record_outcome("judge", seq, {"a": True},
                                   authorized={"judge"})
        out = _session(led, "reviewer", [_init(), _call(1, "scorecard", {})])
        card = out[1]["result"]["structuredContent"]
        assert card["reviewer"]["n"] == 1
        assert abs(card["reviewer"]["brier"] - 0.01) < 1e-9


def test_malformed_input_does_not_crash():
    with tempfile.TemporaryDirectory() as td:
        out = _session(f"{td}/l.jsonl", "reviewer", [
            "{not json",
            "[1, 2]",
            {"jsonrpc": "1.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "nope"},
            _call(3, "register", "not an object"),
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
        ])
        assert out[0]["error"]["code"] == -32700
        assert out[1]["error"]["code"] == -32600
        assert out[2]["error"]["code"] == -32600
        assert out[3]["error"]["code"] == -32601
        assert out[4]["error"]["code"] == -32602
        assert out[5]["result"] == {}




def test_unhashable_tool_name_does_not_crash():
    import subprocess, sys, tempfile
    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ)  # keeps SYSTEMROOT etc. on Windows
        env["PYTHONPATH"] = str(Path(__file__).parent.parent)
        msg = ('{"jsonrpc":"2.0","id":1,"method":"tools/call",'
               '"params":{"name":["register"],"arguments":{}}}\n'
               '{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
        r = subprocess.run(
            [sys.executable, "-m", "shikiri_mcp",
             "--ledger", f"{td}/l.jsonl", "--actor", "reviewer"],
            input=msg, capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        assert '"id": 2' in r.stdout  # server survived and answered ping


def test_prediction_names_are_bounded():
    with tempfile.TemporaryDirectory() as td:
        led = f"{td}/l.jsonl"
        out = _session(led, "reviewer", [
            _init(),
            _call(1, "register", {"hypothesis": "h",
                                  "predictions": {"x" * 201: 0.5}}),
            _call(2, "register", {"hypothesis": "h",
                                  "predictions": {"": 0.5}}),
        ])
        assert out[1]["result"]["isError"] and out[2]["result"]["isError"]
        assert not Path(led).exists() or Ledger(led).entries == []


def test_broken_ledger_returns_error_and_server_survives():
    with tempfile.TemporaryDirectory() as td:
        led = f"{td}/l.jsonl"
        Path(led).write_text("{not json\n", encoding="utf-8")
        out = _session(led, "reviewer", [
            _init(),
            _call(1, "register", {"hypothesis": "h", "predictions": {"a": 0.5}}),
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ])
        assert out[1]["result"]["isError"] is True
        assert out[2]["result"] == {}


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok {name}")
    print("all tests passed")
