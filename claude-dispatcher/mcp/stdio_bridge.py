"""Serve a stdio MCP server over plain HTTP, for the brokers to relay
(app/dispatcher/brokers/upstream.py).

Many MCP servers only speak stdio: the client starts them and talks
JSON-RPC over their stdin and stdout. The brokers don't start programs, so a
server like that runs in its own container behind this bridge:

    python stdio_bridge.py --port 8000 -- some-mcp-server

It starts the command once, keeps it running, and answers ``POST /mcp`` with
one JSON-RPC message in and its answer out, as JSON (MCP's streamable HTTP
transport, without sessions or event streams). Ids are its own on the way
in and the caller's on the way out, so callers can't confuse each other's
answers. ``initialize`` reaches the server once; later ones get the first
answer again. If the server exits, so does the bridge, and Docker restarts
the container.

Only the Python standard library: the container's image is the server's own
package and this file. It listens on the network only the brokers share
with it (../compose.yaml), and answers only calls with the shared token
(MCP_BRIDGE_TOKEN, sent as "Authorization: Bearer"), so a network mistake
doesn't open the server to every container that can reach it. It won't
start without one.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 1024 * 1024
TIMEOUT = 120


class Bridge:
    def __init__(self, command: list[str]):
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        self.write_lock = threading.Lock()
        self.lock = threading.Lock()
        self.waiting: dict[int, tuple[threading.Event, list]] = {}
        self.next_id = 0
        self.init_result: dict | None = None
        self.init_lock = threading.Lock()
        self.initialized_sent = False
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict) or "id" not in msg or "method" in msg:
                continue  # notifications and the server's own requests: nothing to answer
            with self.lock:
                found = self.waiting.pop(msg["id"], None)
            if found:
                found[1].append(msg)
                found[0].set()
        print("the MCP server exited; stopping", file=sys.stderr, flush=True)
        os._exit(1)

    def _send(self, msg: dict) -> None:
        with self.write_lock:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())
            self.proc.stdin.flush()

    def call(self, msg: dict) -> dict | None:
        if "id" not in msg:
            if msg.get("method") == "notifications/initialized":
                with self.init_lock:
                    if self.initialized_sent:
                        return None
                    self.initialized_sent = True
            self._send(msg)
            return None
        theirs = msg["id"]
        if msg.get("method") == "initialize":
            with self.init_lock:
                if self.init_result is None:
                    answer = self._round_trip(msg)
                    if "result" in answer:
                        self.init_result = answer["result"]
                    return {**answer, "id": theirs}
            return {"jsonrpc": "2.0", "id": theirs, "result": self.init_result}
        return {**self._round_trip(msg), "id": theirs}

    def _round_trip(self, msg: dict) -> dict:
        event, box = threading.Event(), []
        with self.lock:
            self.next_id += 1
            ours = self.next_id
            self.waiting[ours] = (event, box)
        self._send({**msg, "id": ours})
        if not event.wait(TIMEOUT):
            with self.lock:
                self.waiting.pop(ours, None)
            return {"jsonrpc": "2.0", "error": {"code": -32000, "message": "the server didn't answer in time"}}
        return box[0]


def serve(bridge: Bridge, port: int, token: str) -> None:
    expected = f"Bearer {token}".encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            if self.path.split("?")[0] != "/mcp":
                return self._send(404, b"")
            if not hmac.compare_digest((self.headers.get("authorization") or "").encode(), expected):
                return self._send(401, b"")
            size = int(self.headers.get("content-length") or 0)
            if size > MAX_BODY:
                return self._send(413, b"")
            try:
                msg = json.loads(self.rfile.read(size))
            except ValueError:
                return self._send(400, b"expected one JSON-RPC message")
            if not isinstance(msg, dict):
                return self._send(400, b"one JSON-RPC message per request")
            answer = bridge.call(msg)
            if answer is None:
                return self._send(202, b"")
            self._send(200, json.dumps(answer).encode(), "application/json")

        def do_GET(self):  # noqa: N802
            if self.path == "/healthz":
                return self._send(200, b"ok")
            self._send(405, b"")

        def _send(self, code: int, body: bytes, kind: str = "text/plain"):
            self.send_response(code)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass  # the brokers log each call; bodies can hold secrets

    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        ap.error("give the MCP server's command after --")
    token = os.environ.pop("MCP_BRIDGE_TOKEN", "")
    if len(token) < 16:
        ap.error("set MCP_BRIDGE_TOKEN (at least 16 characters) to the token the brokers send")
    serve(Bridge(command), args.port, token)


if __name__ == "__main__":
    main()
