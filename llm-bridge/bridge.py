#!/usr/bin/env python3
"""Minimal OpenAI-compatible /v1/chat/completions -> headless Claude Code bridge.

OpenShorts' moment picker (llm_backend.py) speaks the OpenAI chat API. This
turns each request into one locked-down `claude -p` call (no tools, no MCP, no
settings, no saved session, empty working dir) and returns the JSON answer in
OpenAI shape. The prompt carries stream transcripts, i.e. untrusted text, which
is why Claude gets no tools at all.

Env:
  BRIDGE_HOST / BRIDGE_PORT   where to listen (default 10.231.0.1:8790)
  BRIDGE_TOKEN                required Bearer token (shared with LLM_API_KEY)
  BRIDGE_DEFAULT_MODEL        used when the request names no claude-* model
  BRIDGE_CONCURRENCY          parallel claude calls (default 1)
  BRIDGE_TIMEOUT              seconds per call (default 300)
  BRIDGE_MAX_BUDGET_USD       per-call cost guard passed to claude (default 0.50)
"""
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("BRIDGE_HOST", "10.231.0.1")
PORT = int(os.environ.get("BRIDGE_PORT", "8790"))
TOKEN = os.environ.get("BRIDGE_TOKEN", "")
DEFAULT_MODEL = os.environ.get("BRIDGE_DEFAULT_MODEL", "claude-haiku-5-5")
TIMEOUT = int(os.environ.get("BRIDGE_TIMEOUT", "300"))
BUDGET = os.environ.get("BRIDGE_MAX_BUDGET_USD", "0.50")
SLOTS = threading.BoundedSemaphore(int(os.environ.get("BRIDGE_CONCURRENCY", "1")))
CLAUDE = shutil.which("claude") or "claude"
MAX_BODY = 12 * 1024 * 1024   # a few base64 JPEG frames


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def flatten(content):
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return str(content or "")


def image_blocks(msgs):
    """OpenAI image_url parts (data: URLs only) -> Anthropic image blocks."""
    blocks = []
    for m in msgs:
        c = m.get("content")
        if m.get("role") == "system" or not isinstance(c, list):
            continue
        for p in c:
            if not isinstance(p, dict):
                continue
            if p.get("type") == "image_url":
                url = (p.get("image_url") or {}).get("url", "")
                if not url.startswith("data:image/") or ";base64," not in url:
                    raise ValueError("only data: image URLs are accepted")
                media, data = url[5:].split(";base64,", 1)
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})
            elif p.get("type") == "text":
                blocks.append({"type": "text", "text": p.get("text", "")})
    return blocks if any(b["type"] == "image" for b in blocks) else None


def run_claude(body):
    msgs = body.get("messages") or []
    system = "\n\n".join(flatten(m.get("content")) for m in msgs if m.get("role") == "system")
    user = "\n\n".join(flatten(m.get("content")) for m in msgs if m.get("role") != "system")
    images = image_blocks(msgs)
    if not user.strip() and not images:
        raise ValueError("no user content")
    model = str(body.get("model") or "")
    if not model.startswith("claude-"):
        model = DEFAULT_MODEL
    cmd = [CLAUDE, "-p", "--output-format", "json", "--model", model,
           "--tools", "", "--strict-mcp-config", "--setting-sources", "",
           "--no-session-persistence", "--max-budget-usd", BUDGET,
           "--system-prompt", system or "You answer with a single JSON object and nothing else."]
    fmt = body.get("response_format") or {}
    schema = (fmt.get("json_schema") or {}).get("schema") if fmt.get("type") == "json_schema" else None
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]
    stdin = user
    if images:
        # Images need the stream-json protocol on both sides.
        i = cmd.index("--output-format")
        cmd[i + 1] = "stream-json"
        cmd += ["--input-format", "stream-json", "--verbose"]
        stdin = json.dumps({"type": "user", "message": {"role": "user", "content": images}}) + "\n"
    with tempfile.TemporaryDirectory(prefix="bridge-") as cwd:
        # Prompt goes via stdin: transcripts can be far longer than argv allows.
        proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True,
                              timeout=TIMEOUT, cwd=cwd)
    try:
        if images:
            out = next(json.loads(l) for l in reversed(proc.stdout.splitlines())
                       if l.startswith("{") and json.loads(l).get("type") == "result")
        else:
            out = json.loads(proc.stdout)
    except (json.JSONDecodeError, StopIteration):
        raise RuntimeError(f"claude exit {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}")
    if out.get("is_error"):
        raise RuntimeError(f"claude error: {str(out.get('result'))[:300]}")
    so = out.get("structured_output")
    text = json.dumps(so) if so is not None else (out.get("result") or "")
    u = out.get("usage") or {}
    prompt_tokens = sum(int(u.get(k) or 0) for k in
                        ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return model, text, prompt_tokens, int(u.get("output_tokens") or 0), out.get("total_cost_usd")


class Handler(BaseHTTPRequestHandler):
    server_version = "claude-bridge/1"

    def log_message(self, *a):
        pass

    def send_json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        got = self.headers.get("Authorization", "")
        return bool(TOKEN) and hmac.compare_digest(got.encode(), f"Bearer {TOKEN}".encode())

    def do_GET(self):
        if self.path.rstrip("/") == "/v1/models" and self.authed():
            return self.send_json(200, {"object": "list", "data": [{"id": DEFAULT_MODEL, "object": "model"}]})
        if self.path == "/health":
            return self.send_json(200, {"ok": True})
        self.send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        if self.path.rstrip("/") != "/v1/chat/completions":
            return self.send_json(404, {"error": {"message": "not found"}})
        if not self.authed():
            return self.send_json(401, {"error": {"message": "bad token"}})
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self.send_json(413, {"error": {"message": "bad body size"}})
        try:
            body = json.loads(self.rfile.read(n))
        except json.JSONDecodeError:
            return self.send_json(400, {"error": {"message": "invalid json"}})
        if body.get("stream"):
            return self.send_json(400, {"error": {"message": "stream not supported"}})
        t0 = time.time()
        try:
            with SLOTS:
                model, text, pin, pout, cost = run_claude(body)
        except subprocess.TimeoutExpired:
            log("timeout")
            return self.send_json(504, {"error": {"message": "claude timed out"}})
        except Exception as e:  # noqa: BLE001 - report every failure as a 502 the caller retries
            log(f"error: {e}")
            return self.send_json(502, {"error": {"message": str(e)}})
        log(f"ok model={model} in={pin} out={pout} cost_usd={cost} secs={time.time()-t0:.1f}")
        self.send_json(200, {
            "id": f"chatcmpl-{uuid.uuid4().hex}", "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": pin, "completion_tokens": pout,
                      "total_tokens": pin + pout},
        })


if __name__ == "__main__":
    if not TOKEN:
        sys.exit("BRIDGE_TOKEN must be set")
    log(f"listening on {HOST}:{PORT}, default model {DEFAULT_MODEL}, claude={CLAUDE}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
