"""
A small notes service, to show how to review an app that is not the orders desk.

It has nothing in common with it: numbers instead of UUIDs, bearer tokens instead of cookies, teams instead of
companies, no database, and only Python's standard library. The review speaks to it over HTTP and nothing else.

    python examples/notes-app/app.py
"""

from __future__ import annotations

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

# Made-up people with made-up tokens. The service only listens on this computer.
PEOPLE = {"token-of-ana": ("red", "editor"), "token-of-ben": ("red", "reader"), "token-of-eva": ("blue", "editor")}
START = {
    1: {"id": 1, "team": "red", "text": "Red plan 7f3a"},
    2: {"id": 2, "team": "blue", "text": "Blue plan c91e"},
}


class Notes(BaseHTTPRequestHandler):
    notes: ClassVar[dict[int, dict[str, Any]]] = {key: dict(note) for key, note in START.items()}
    lock = threading.Lock()

    def answer(self, status: int, data: object) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_request(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        if (self.command, self.path) == ("POST", "/start-again"):
            with self.lock:
                Notes.notes = {key: dict(note) for key, note in START.items()}
            return self.answer(200, {"started": True})
        person = PEOPLE.get((self.headers.get("Authorization") or "").removeprefix("Bearer "))
        if person is None:
            return self.answer(401, {"code": "no_token"})
        team, role = person
        if (self.command, self.path) == ("GET", "/notes"):
            return self.answer(200, [note for note in self.notes.values() if note["team"] == team])
        number = re.fullmatch(r"/notes/(\d+)", self.path)
        note = self.notes.get(int(number.group(1))) if number else None
        if note is None or note["team"] != team:
            return self.answer(404, {"code": "not_found"})
        if self.command == "GET":
            return self.answer(200, note)
        if role != "editor":
            return self.answer(403, {"code": "editors_only"})
        if not isinstance(body, dict) or set(body) != {"text"} or not isinstance(body["text"], str):
            return self.answer(400, {"code": "text_only"})
        with self.lock:
            note["text"] = body["text"]
        return self.answer(200, note)

    do_GET = do_PUT = do_POST = handle_request

    def log_message(self, format: str, *args: Any) -> None:
        pass


def serve(port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), Notes)


if __name__ == "__main__":
    server = serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8010)
    print(f"Notes service: http://127.0.0.1:{server.server_port}  (stop with Ctrl+C)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
