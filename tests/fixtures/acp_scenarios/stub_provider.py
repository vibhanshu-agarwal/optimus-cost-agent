"""Agent-run ACP scenario suite (#748): a scripted OpenAI-compatible provider that stands in for the Gateway's upstream. Zero
paid: it never forwards, proxies or falls back; usage is synthetic. Standard library only.

Usage: python -I stub_provider.py <evidence-dir> [port=18839] [lifetime_seconds=3600]

POST /api/v1/chat/completions: the last [s:<case>-<a|c>] tag in the last user message picks the reply; "-c" (Chat mode) gets a
plain answer, "-a" (Agent mode) gets that case's plan. An untagged request gets a one-line refusal.
POST /api/v1/systemone: one synthetic System One decision, tier "easy", in the shape the Gateway's parse_decision_response accepts.
It records each request's time, path, model, case and body hash; never a header or a body.
"""

import hashlib
import json
import re
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OUT = Path(sys.argv[1]).resolve()
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 18839
LIFETIME = float(sys.argv[3]) if len(sys.argv) > 3 else 3600.0
CHAT = "/api/v1/chat/completions"
SYSTEMONE = "/api/v1/systemone"
TAG = re.compile(r"\[s:([A-Za-z0-9]{1,8})-([ac])\]")
PROVIDERS = {"anthropic": "Anthropic", "google": "Google", "openai": "OpenAI"}
CLASSIFIER_MARK = "Which tier of coding model does this request to a coding agent need?"
REFUSAL = "REFUSE: Synthetic stub refusal, no model was called."
NL = chr(10)
PLAN_X = "WRITE out.py" + NL + "x" + NL
PLAN_Y = "WRITE out.py" + NL + "y" + NL
AGENT = {"S1": PLAN_X, "S2": PLAN_X, "S4": PLAN_Y, "S5": PLAN_Y}  # S1 rejected, S2 approved, S4 cancelled, S5 unknown option
USAGE = {"prompt_tokens": 300, "completion_tokens": 40, "total_tokens": 340, "prompt_tokens_details": {"cached_tokens": 0},
         "completion_tokens_details": {"reasoning_tokens": 0}, "cost": 0.00001}

OUT.mkdir(parents=True, exist_ok=True)
LOG = OUT / "stub-requests.ndjson"
lock = threading.Lock()


def record(entry: dict) -> None:
    entry["at"] = datetime.now(UTC).isoformat()
    with lock, LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def last_user_text(payload: dict) -> str:
    for message in reversed(payload.get("messages", [])):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
            return "\n".join(part.get("text", "") for part in content or [] if isinstance(part, dict))
    return ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # never print request lines or headers
        return

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        record({"path": self.path, "method": "GET", "outcome": "unexpected_method"})
        self._send(404, {"error": {"message": "stub: unexpected method", "code": 404}})

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        entry: dict = {"path": self.path, "input_bytes": len(raw), "input_sha256": hashlib.sha256(raw).hexdigest()}
        text = raw.decode("utf-8", errors="replace")
        try:
            payload = json.loads(text)
        except ValueError:
            entry["outcome"] = "invalid_json"
            record(entry)
            return self._send(400, {"error": {"message": "stub: invalid json", "code": 400}})
        model = payload.get("model")
        entry["model"] = model
        if self.path == SYSTEMONE:
            entry.update(case="systemone", outcome="served", tier="easy")
            record(entry)
            return self._send(200, {"id": f"dec-stub-s-{entry['input_sha256'][:8]}", "model": model, "provider": "TypeSafe",
                                    "answers": {"tier": {"type": "choice", "choice": "easy", "confidence": 0.95}},
                                    "usage": {"input_tokens": 10, "output_tokens": 0, "cost": 0.00001}})
        if self.path != CHAT:
            entry["outcome"] = "unexpected_path"
            record(entry)
            return self._send(404, {"error": {"message": "stub: unexpected path", "code": 404}})
        if CLASSIFIER_MARK in text:
            case, reply = "classifier", "easy"
        else:
            tags = TAG.findall(last_user_text(payload))
            if tags:
                case, mode = tags[-1]
                reply = f"Stub answer for {case}. No model was called." if mode == "c" else AGENT.get(case, PLAN_X)
                case = f"{case}-{mode}"
            else:
                case, reply = "default", REFUSAL
        entry.update(case=case, outcome="served")
        record(entry)
        provider = PROVIDERS.get(str(model).split("/")[0], "Stub")
        self._send(200, {"id": f"gen-stub-s-{entry['input_sha256'][:8]}", "model": model, "usage": dict(USAGE),
                         "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
                         "openrouter_metadata": {"attempt": 1, "pipeline": [],
                                                 "endpoints": {"available": [{"provider": provider, "model": model,
                                                                                "selected": True}]}}})


server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
record({"event": "start", "port": PORT, "lifetime_seconds": LIFETIME, "agent_cases": sorted(AGENT)})
timer = threading.Timer(LIFETIME, server.shutdown)
timer.daemon = True
timer.start()
try:
    server.serve_forever(poll_interval=0.2)
finally:
    record({"event": "stop"})
    server.server_close()
