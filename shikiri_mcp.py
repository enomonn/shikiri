"""Minimal MCP server for Shikiri (stdio, JSON-RPC 2.0, standard library only).

Lets an AI (Claude Code, Cursor, ...) pre-register its own claims, while
keeping the separation of duties intact:

* The actor is fixed when the server starts (``--actor``). Tools take no
  actor argument, and any unexpected argument is refused, so the AI
  cannot register as someone else.
* Only two tools are exposed: ``register`` and ``scorecard``. There is no
  ``outcome`` tool: an AI must never grade its own claims. Outcomes are
  recorded by another role (a human or an automated judge) through the CLI.

Example (Claude Code)::

    claude mcp add shikiri-reviewer -- \
        python -m shikiri_mcp --ledger shikiri-ledger.jsonl --actor reviewer
"""
from __future__ import annotations

import argparse
import json
import sys

from shikiri import Ledger

SERVER_NAME = "shikiri"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

TOOLS = [
    {
        "name": "register",
        "description": (
            "Pre-register a claim BEFORE its outcome is known, with "
            "probabilities. Example: hypothesis='PR #123 is bug-free', "
            "predictions={'bug_free': 0.8}. The actor is fixed by the "
            "server; you cannot choose it. You cannot record outcomes."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "hypothesis": {"type": "string", "minLength": 1},
                "predictions": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "number", "minimum": 0, "maximum": 1},
                },
            },
            "required": ["hypothesis", "predictions"],
            "additionalProperties": False,
        },
    },
    {
        "name": "scorecard",
        "description": "Brier scores per actor (lower is better, 0 is perfect).",
        "inputSchema": {"type": "object", "properties": {},
                        "additionalProperties": False},
    },
]


class ToolError(Exception):
    pass


class Server:
    def __init__(self, ledger_path: str, actor: str):
        if not actor.strip():
            raise ValueError("actor must not be empty")
        self.ledger_path = ledger_path
        self.actor = actor  # fixed for the life of the server

    # --- tools -----------------------------------------------------------
    def _register(self, args: dict) -> dict:
        extra = set(args) - {"hypothesis", "predictions"}
        if extra:
            raise ToolError(f"unexpected arguments: {sorted(extra)} "
                            "(the actor is fixed by the server)")
        hyp = args.get("hypothesis")
        preds = args.get("predictions")
        if not isinstance(hyp, str) or not hyp.strip():
            raise ToolError("hypothesis must be a non-empty string")
        if len(hyp) > 10000:
            raise ToolError("hypothesis too long (max 10000 characters)")
        if not isinstance(preds, dict) or not preds:
            raise ToolError("predictions must be a non-empty object")
        if len(preds) > 100:
            raise ToolError("too many predictions (max 100)")
        for name in preds:
            if not name or len(name) > 200:
                raise ToolError("prediction names must be 1-200 characters")
        for name, p in preds.items():
            if (isinstance(p, bool) or not isinstance(p, (int, float))
                    or not 0.0 <= p <= 1.0):
                raise ToolError(f"prediction '{name}' must be a number in [0, 1]")
        ledger = Ledger(self.ledger_path)  # re-read: other roles append too
        entry = ledger.register(self.actor, hyp,
                                {k: float(v) for k, v in preds.items()})
        return {"seq": entry["seq"], "hash": entry["hash"], "actor": self.actor}

    def _scorecard(self, args: dict) -> dict:
        if args:
            raise ToolError(f"unexpected arguments: {sorted(args)}")
        return Ledger(self.ledger_path).scorecard()

    # --- JSON-RPC --------------------------------------------------------
    def handle(self, msg):
        """Return a response dict, or None for notifications."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" \
                or not isinstance(msg.get("method"), str):
            return _error(msg.get("id") if isinstance(msg, dict) else None,
                          -32600, "invalid request")
        mid = msg.get("id")
        is_notification = "id" not in msg
        method = msg["method"]
        params = msg.get("params") or {}
        if is_notification:
            return None
        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            return _result(mid, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (f"Claims are recorded as actor '{self.actor}'. "
                                 "Register before outcomes are known. "
                                 "You cannot record outcomes."),
            })
        if method == "ping":
            return _result(mid, {})
        if method == "tools/list":
            return _result(mid, {"tools": TOOLS})
        if method == "tools/call":
            if not isinstance(params, dict):
                return _error(mid, -32602, "params must be an object")
            name = params.get("name")
            if not isinstance(name, str):
                return _error(mid, -32602, "tool name must be a string")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return _error(mid, -32602, "arguments must be an object")
            tool = {"register": self._register,
                    "scorecard": self._scorecard}.get(name)
            if tool is None:
                return _error(mid, -32602, f"unknown tool: {name}")
            try:
                data = tool(args)
            except (ToolError, ValueError) as e:
                return _result(mid, {"content": [{"type": "text",
                                                  "text": f"error: {e}"}],
                                     "isError": True})
            except Exception as e:  # never let one call kill the server
                return _result(mid, {"content": [{"type": "text",
                                                  "text": f"error: {type(e).__name__}: {e}"}],
                                     "isError": True})
            return _result(mid, {"content": [{"type": "text",
                                              "text": json.dumps(data, ensure_ascii=False)}],
                                 "structuredContent": data,
                                 "isError": False})
        return _error(mid, -32601, f"method not found: {method}")


def _result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def serve(server: Server, stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            resp = _error(None, -32700, "parse error")
        else:
            if isinstance(msg, list):  # batches are not supported
                resp = _error(None, -32600, "batch requests are not supported")
            else:
                resp = server.handle(msg)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="shikiri-mcp", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ledger", default="shikiri-ledger.jsonl")
    ap.add_argument("--actor", required=True,
                    help="role this server registers as (fixed; the AI cannot change it)")
    args = ap.parse_args(argv)
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    serve(Server(args.ledger, args.actor))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
