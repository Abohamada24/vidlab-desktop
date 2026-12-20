#!/usr/bin/env python3
"""Controlled tests for the watch-sync write paths.

No real account is touched. AniList and Simkl are served by a local mock that
records every request, and the confirmation gates are exercised against real
(read-only) AniList search results.

Run from the repo root:  python test_sync.py
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sync_providers as S

FAILURES = []


def check(name, condition, detail=""):
    print(("PASS  " if condition else "FAIL  ") + name + (f"   [{detail}]" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name)


# --------------------------------------------------------------- mock server


STATE = {
    "entries": {
        16498: {"id": 900, "progress": 12, "status": "CURRENT"},
        21: {"id": 901, "progress": 5, "status": "COMPLETED"},
    },
    "writes": [],
    "simkl": [],
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path.startswith("/graphql"):
            query = body.get("query", "")
            if "mediaListEntry" in query and "SaveMediaListEntry" not in query:
                media_id = body["variables"]["id"]
                payload = {"data": {"Media": {"mediaListEntry": STATE["entries"].get(media_id)}}}
            else:
                variables = body["variables"]
                STATE["writes"].append(variables)
                payload = {"data": {"SaveMediaListEntry": {"id": 1,
                                                           "progress": variables.get("progress"),
                                                           "status": variables.get("status")}}}
        else:
            STATE["simkl"].append((self.path, body))
            payload = {"id": 1, "action": "scrobble"}
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start_server():
    server = HTTPServer(("127.0.0.1", 8765), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --------------------------------------------------------------------- tests


def test_anilist_merge(base):
    client = S.AniListClient(token="test-token", dry_run=False, base_url=base + "/graphql")
    result = client.apply_progress(16498, 5, 25)
    check("AniList never lowers progress", result.get("skipped") is True, result)

    result = client.apply_progress(16498, 20, 25)
    check("AniList writes forward progress", result.get("status") == 200, result)

    result = client.apply_progress(21, 9, 26)
    check("AniList leaves a COMPLETED entry alone", result.get("skipped") is True, result)

    result = client.apply_progress(16498, 25, 25)
    check("AniList completes on the last episode", result.get("status") == 200, result)

    sent = STATE["writes"]
    check("only two writes reached the server", len(sent) == 2, sent)
    check("first write is progress 20 CURRENT",
          sent and sent[0]["progress"] == 20 and sent[0]["status"] == "CURRENT", sent)
    check("second write completes at 25",
          len(sent) > 1 and sent[1]["progress"] == 25 and sent[1]["status"] == "COMPLETED", sent)


def test_simkl(base):
    client = S.SimklClient(client_id="client", token="test-token", dry_run=False, base_url=base)
    guess = S.parse_filename("Attack on Titan S04E05.mkv")
    result = client.scrobble("stop", guess, 84.0, {"anilist": 16498})
    check("Simkl stop accepted", result.get("status") == 200, result)
    result = client.add_to_history(guess, {"anilist": 16498})
    check("Simkl history accepted", result.get("status") == 200, result)

    paths = [path.split("?")[0] for path, _body in STATE["simkl"]]
    check("Simkl stop carried progress 84",
          any("/scrobble/stop" in p and b.get("progress") == 84.0 for p, b in STATE["simkl"]),
          STATE["simkl"])
    check("Simkl history marked one episode",
          any("/sync/history" in p and b.get("shows") for p, b in STATE["simkl"]),
          STATE["simkl"])
    check("Simkl used both endpoints", len(paths) == 2, paths)


def test_confirmation_gate():
    path = "/media/Attack on Titan S04E05 1080p.mkv"
    manager = S.SyncManager(dry_run=True)
    manager.match(path)
    check("ambiguous match asks for confirmation",
          manager.confirmation_needed(path) is not None, manager.confirmation_needed(path))
    events = manager.mark_watched(path)
    check("nothing is written before confirmation",
          events and events[0].action == "needs confirmation", [(e.provider, e.action) for e in events])

    manager.confirm(path, 16498, 5, 4, "Shingeki no Kyojin")
    check("confirmation clears the gate", manager.confirmation_needed(path) is None)
    events = manager.mark_watched(path)
    payload = events[0].payload if events else {}
    check("after confirmation the write is prepared",
          payload.get("dry_run") is True and payload.get("variables", {}).get("mediaId") == 16498,
          payload)

    film = "/media/Oppenheimer (2023) 2160p.mkv"
    manager.match(film)
    events = manager.mark_watched(film)
    check("a file with no episode number is never written",
          events and events[0].action == "needs confirmation", [(e.provider, e.action) for e in events])


def test_live_writes_disabled():
    check("public build has live writes off", S.LIVE_SYNC is False, S.LIVE_SYNC)
    client = S.AniListClient(token="real", dry_run=False)
    check("AniList client is forced into dry run", client.dry_run is True, client.dry_run)
    result = client.set_progress(16498, 5)
    check("forced dry run returns no write", result.get("dry_run") is True, result)


def main():
    server = start_server()
    base = "http://127.0.0.1:8765"
    try:
        S.LIVE_SYNC = True          # only inside the test process
        test_anilist_merge(base)
        test_simkl(base)
    finally:
        S.LIVE_SYNC = False
        server.shutdown()
    test_confirmation_gate()
    test_live_writes_disabled()

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed: {', '.join(FAILURES)}")
        return 1
    print("all sync checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
