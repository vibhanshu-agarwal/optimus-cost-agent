"""Agent-run ACP scenario suite (#748): a sequenced, scripted OpenAI-compatible provider that stands in for the Gateway's
upstream. Zero paid: it never forwards, proxies or falls back; usage is synthetic. Standard library only.

Usage: python -I stub_provider.py <evidence-dir> <scenario.json|--reject-all> [port=18839] [lifetime_seconds=3600]

The scenario's "stub" object scripts every reply: per case, an ordered list of System One decisions ("systemone") and chat
replies ("chat"). Each request takes the next reply of its kind for its case, so a turn can plan in several calls, fail, or
escalate. A reply is {"content": text} (chat) or {"tier": easy|medium|complex} (systemone), with optional "status" (an HTTP
error status: the error body carries no usage) and "delay" (seconds to hold the reply; the request's row, marked "held", is
written before the hold, so a scenario can cancel while the call is in flight). A chat reply may also say what its request
"holds": {regex: [least, most]}, how often each matches in the user messages, with ^ and $ at line ends. A request that holds
something else still gets its reply, so the rest of the scenario runs, but is logged as "not_as_scripted" with the counts found.
Each request logs its admission row when it takes its reply (in script order, under one lock), then a settlement row: "sent"
once the reply was written in full, or "client_gone" when the caller hung up first. A reply with neither was never delivered.
A settlement row brackets the write: it began at "writing_at" and ended before "at", so the reply reached the caller
somewhere in that window, never outside it.
The case is the last [s:<case>] tag in the request: in the user messages for chat, in the classifier state for System One.
A single agent extraction can instead use an "extract_agent" reply. The extractor's frame carries no user tag. Its
reply waits for the runner's release file and can bind {{verification}} to the one verification id in the evidence.
A chat reply with "citation_for" binds {{lesson}} to the one served memory citation for that exact statement.
An untagged request, an unscripted case or a used-up script gets HTTP 500 and is logged as "unexpected_case" or "exhausted",
so a scenario never passes on a reply nobody scripted. The "start" row is written only after the port is bound: it is the
readiness signal. A malformed script exits before that row.
It records each request's time, path, kind, case, position in the script, model, status and body hash; never a header or a body.
"""

import hashlib
import json
import re
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PATHS = {"/api/v1/chat/completions": "chat", "/api/v1/systemone": "systemone"}
AGENT_FRAME = "You extract at most a few optional lessons from completed work:"
VERIFICATION = re.compile(r"(?m)^- ([A-Za-z0-9._:@/-]{1,128}) \(verification\)$")
LESSON = re.compile(r"(?m)^- (\[memory:m-[0-9a-f]{16}@[1-9][0-9]{0,9}\]) \(agent lesson lesson\) (.+)$")
TAG = re.compile(r"\[s:([A-Za-z0-9-]{1,16})\]")
TIERS = {"easy", "medium", "complex"}
PROVIDERS = {"anthropic": "Anthropic", "google": "Google", "openai": "OpenAI"}
USAGE = {
    "prompt_tokens": 300,
    "completion_tokens": 40,
    "total_tokens": 340,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 0},
    "cost": 0.00001,
}


def need(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"stub: {message}")


def counted(holds: object) -> bool:
    try:
        return (
            isinstance(holds, dict)
            and bool(holds)
            and all(
                re.compile(pattern) and isinstance(counts, list) and [type(n) for n in counts] == [int, int] and 0 <= counts[0] <= counts[1]
                for pattern, counts in holds.items()
            )
        )
    except re.error:
        return False


def check_script(script: object) -> None:
    """Refuse a script the stub would misread: every reply carries exactly its kind's payload and known options."""
    need(isinstance(script, dict) and bool(script), "the script must map cases to replies")
    for case, kinds in script.items():
        need(TAG.fullmatch(f"[s:{case}]") is not None, f"case {case!r} is not a valid tag")
        need(
            isinstance(kinds, dict) and bool(kinds) and set(kinds) <= {"chat", "systemone", "extract_agent"}, f"{case}: unknown reply kind"
        )
        for kind, replies in kinds.items():
            payload = "tier" if kind == "systemone" else "content"
            need(isinstance(replies, list) and bool(replies), f"{case}.{kind} must be a non-empty list")
            for reply in replies:
                known = {payload, "status", "delay"} | ({"holds", "citation_for"} if kind == "chat" else set())
                need(isinstance(reply, dict) and set(reply) <= known, f"{case}.{kind}: unknown key in {reply}")
                need("holds" not in reply or counted(reply["holds"]), f"{case}.{kind}: holds maps each regex to [least, most]")
                status = reply.get("status", 200)
                need(type(status) is int and (status == 200 or 400 <= status <= 599), f"{case}.{kind}: bad status {status!r}")
                need((payload in reply) == (status == 200), f"{case}.{kind}: a 200 reply needs {payload!r}, an error reply none")
                need(
                    kind != "systemone" or status != 200 or (isinstance(reply["tier"], str) and reply["tier"] in TIERS),
                    f"{case}: tier must be one of {sorted(TIERS)}",
                )
                need(kind == "systemone" or status != 200 or isinstance(reply["content"], str), f"{case}: content must be text")
                if "citation_for" in reply:
                    need(
                        kind == "chat"
                        and status == 200
                        and isinstance(reply["citation_for"], str)
                        and bool(reply["citation_for"])
                        and "{{lesson}}" in reply["content"],
                        f"{case}: citation_for needs a statement and a chat reply with {{{{lesson}}}}",
                    )
                if kind == "extract_agent":
                    need(
                        len(replies) == 1 and status == 200 and "delay" not in reply,
                        f"{case}: extract_agent needs one successful reply, released by the runner",
                    )
                delay = reply.get("delay", 0)
                need(type(delay) in (int, float) and 0 <= delay <= 600, f"{case}.{kind}: bad delay {delay!r}")


REJECT_ALL = False
SCRIPT: dict = {}
LOG = Path()
lock = threading.RLock()  # guards the log and the script positions: a reply is taken and logged in one step
taken: dict[tuple[str, str], int] = {}  # (case, kind) -> replies taken so far


def record(entry: dict) -> None:
    with lock, LOG.open("a", encoding="utf-8") as handle:
        entry["at"] = datetime.now(UTC).isoformat()
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def user_text(payload: dict) -> str:
    """The text of a chat request's user messages."""
    parts = []
    for message in payload.get("messages", []):
        if message.get("role") == "user":
            content = message.get("content")
            parts.append(
                content if isinstance(content, str) else "\n".join(p.get("text", "") for p in content or [] if isinstance(p, dict))
            )
    return "\n".join(parts)


def bound_content(kind: str, text: str, reply: dict) -> str:
    content = reply["content"]
    if kind == "extract_agent" and "{{verification}}" in content:
        evidence = text.partition("\nEvidence:\n")[2].partition("\nCompleted work:\n")[0]
        refs = VERIFICATION.findall(evidence)
        if len(refs) != 1:
            raise ValueError("scripted extraction needs exactly one verification id")
        content = content.replace("{{verification}}", refs[0])
    if "citation_for" in reply:
        refs = [reference for reference, statement in LESSON.findall(text) if statement == reply["citation_for"]]
        if len(refs) != 1:
            raise ValueError("scripted citation needs exactly one served lesson")
        content = content.replace("{{lesson}}", refs[0])
    return content


def miscounted(reply: dict, payload: dict) -> dict[str, int]:
    """What the request does not hold as its reply says: each such pattern and how often it matched. Never the text itself."""
    text = user_text(payload)
    found = {pattern: len(re.findall(pattern, text, re.MULTILINE)) for pattern in reply.get("holds", {})}
    return {pattern: n for pattern, n in found.items() if not reply["holds"][pattern][0] <= n <= reply["holds"][pattern][1]}


def take(case: str | None, kind: str) -> tuple[int, dict | None, str]:
    """The next scripted reply for this case and kind, its position, and the outcome when there is none."""
    if case is None or kind not in SCRIPT.get(case, {}):
        return -1, None, "unexpected_case"
    index = taken.get((case, kind), 0)  # the caller holds the lock
    taken[(case, kind)] = index + 1
    replies = SCRIPT[case][kind]
    return (index, replies[index], "served") if index < len(replies) else (index, None, "exhausted")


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

    def _reject(self) -> None:
        self.close_connection = True
        try:
            self._send(500, {"error": {"message": "stub: conformance fixture rejects every call", "code": 500}})
        except OSError:
            record({"status": 500, "outcome": "delivery_failed"})
            raise
        record({"status": 500, "outcome": "unexpected_case"})

    def do_GET(self) -> None:
        if REJECT_ALL:
            return self._reject()
        record({"path": self.path, "method": "GET", "outcome": "unexpected_method"})
        self._send(404, {"error": {"message": "stub: unexpected method", "code": 404}})

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        if REJECT_ALL:
            return self._reject()
        entry: dict = {"path": self.path, "input_bytes": len(raw), "input_sha256": hashlib.sha256(raw).hexdigest()}
        kind = PATHS.get(self.path)
        if kind is None:
            entry["outcome"] = "unexpected_path"
            record(entry)
            return self._send(404, {"error": {"message": "stub: unexpected path", "code": 404}})
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            entry["outcome"] = "invalid_json"
            record(entry)
            return self._send(400, {"error": {"message": "stub: invalid json", "code": 400}})
        model = payload.get("model")
        text = json.dumps(payload.get("state")) if kind == "systemone" else user_text(payload)
        if kind == "chat" and text.startswith(AGENT_FRAME):
            kind = "extract_agent"
            cases = [name for name, kinds in SCRIPT.items() if kind in kinds]
            case = cases[0] if len(cases) == 1 else None
        else:
            tags = TAG.findall(text)
            case = tags[-1] if tags else None
        content = None
        with lock:  # take the next reply and log its admission together, so the log order is the script order
            index, reply, outcome = take(case, kind)
            entry.update(kind=kind, case=case or "untagged", index=index, model=model, outcome=outcome)
            if reply is None:
                entry["status"] = 500
            else:
                entry.update(status=reply.get("status", 200), tier=reply.get("tier"))
                if "holds" in reply and (wrong := miscounted(reply, payload)):
                    entry.update(outcome="not_as_scripted", found=wrong)
                if entry["status"] == 200 and kind != "systemone":
                    try:
                        content = bound_content(kind, text, reply)
                    except ValueError:
                        entry.update(status=422, outcome="reply_binding_failed")
                if reply.get("delay"):
                    entry["held"] = reply["delay"]  # logged before the hold: the runner's cue to cancel in flight
            record(entry)
        if reply is None:
            return self._send(500, {"error": {"message": "stub: no scripted reply for this request", "code": 500}})
        status = entry["status"]
        if kind == "extract_agent" and status == 200:
            release = LOG.with_name(f"release-extract_agent-{case}")
            deadline = time.monotonic() + 30
            while not release.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not release.is_file():
                status = 504
        time.sleep(reply.get("delay", 0))
        # the write happens between "writing_at" and the settlement row's "at": a reader may assume nothing in between
        settled = {"kind": kind, "case": case, "index": index, "writing_at": datetime.now(UTC).isoformat()}
        try:
            if status != 200:
                self._send(status, {"error": {"message": f"stub: scripted status {status}", "code": status}})
            elif kind == "systemone":
                self._send(
                    200,
                    {
                        "id": f"dec-stub-s-{entry['input_sha256'][:8]}",
                        "model": model,
                        "provider": "TypeSafe",
                        "answers": {"tier": {"type": "choice", "choice": reply["tier"], "confidence": 0.95}},
                        "usage": {"input_tokens": 10, "output_tokens": 0, "cost": 0.00001},
                    },
                )
            else:
                provider = PROVIDERS.get(str(model).split("/")[0], "Stub")
                self._send(
                    200,
                    {
                        "id": f"gen-stub-s-{entry['input_sha256'][:8]}",
                        "model": model,
                        "usage": dict(USAGE),
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                        "openrouter_metadata": {
                            "attempt": 1,
                            "pipeline": [],
                            "endpoints": {"available": [{"provider": provider, "model": model, "selected": True}]},
                        },
                    },
                )
        except OSError as exc:  # the caller hung up while the reply was held: abandoned, not answered
            record(settled | {"event": "client_gone", "error": type(exc).__name__})
        else:
            record(settled | {"event": "sent", "status": status})  # the reply was written in full: it was delivered


def main() -> None:
    global SCRIPT, LOG, REJECT_ALL
    out = Path(sys.argv[1]).resolve()
    REJECT_ALL = sys.argv[2] == "--reject-all"
    SCRIPT = {} if REJECT_ALL else json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))["stub"]
    port = int(sys.argv[3]) if len(sys.argv) > 3 else 18839
    lifetime = float(sys.argv[4]) if len(sys.argv) > 4 else 3600.0
    if not REJECT_ALL:
        check_script(SCRIPT)
    out.mkdir(parents=True, exist_ok=True)
    LOG = out / "stub-requests.ndjson"
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True  # a held reply never keeps the stub alive past shutdown
    record({"event": "start", "port": port, "lifetime_seconds": lifetime, "cases": sorted(SCRIPT)})
    timer = threading.Timer(lifetime, server.shutdown)
    timer.daemon = True
    timer.start()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        record({"event": "stop"})
        server.server_close()


if __name__ == "__main__":
    main()
