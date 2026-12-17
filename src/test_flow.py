"""Integration test: isolated CODEX_HOME, local provider, no real account or requests."""
from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

from bridge import Bridge, ConnectionLost, choices, client_env, find_server, latest
from monitor import Monitor, State, limited, PROMPT


class FakeModel(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append(payload)
        if len(self.server.requests) <= self.server.limits:
            data = json.dumps({"error": {"type": "usage_limit_reached", "plan_type": "team",
                               "message": "You've hit your usage limit.",
                               "resets_at": int(time.time()) + 3, "resets_in_seconds": 3}}).encode()
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("x-codex-primary-used-percent", "100")
            self.send_header("x-codex-primary-window-minutes", "300")
            self.send_header("x-codex-primary-reset-at", str(int(time.time()) + 3))
        else:
            msg = {"id": "msg_local", "type": "message", "role": "assistant",
                   "content": [{"type": "output_text", "text": "Mock complete."}]}
            events = [
                {"type": "response.created", "response": {"id": "resp_1"}},
                {"type": "response.output_item.done", "output_index": 0, "item": msg},
                {"type": "response.completed", "response": {"id": "resp_1", "status": "completed",
                  "output": [msg], "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}
            ]
            data = "".join("event: " + x["type"] + "\ndata: " + json.dumps(x) + "\n\n"
                           for x in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def local_run(tmp, base_url, exe, keep_open, server):
    env = client_env()
    env.update(CODEX_HOME=str(tmp), NO_PROXY="127.0.0.1,localhost")
    (tmp / "config.toml").write_text(
        'model="gpt-5.4"\nmodel_provider="fixture"\n[model_providers.fixture]\n'
        'name="Fixture"\nbase_url="' + base_url + '"\nwire_api="responses"\n'
        'request_max_retries=0\nstream_max_retries=0\nsupports_websockets=false\n', encoding="utf-8")
    stop = threading.Event()
    events = []
    class LocalBridge(Bridge):
        unlocked = 0
        outage = 0
        def __init__(self, exe, stop):
            super().__init__(exe, stop, env=env, cwd=tmp)

        def call(self, method, params=None, timeout=30):
            if method == "account/read":
                if LocalBridge.outage == 2:
                    LocalBridge.outage = 3
                    return {"account": None}
                return {"account": {"type": "chatgpt", "email": "test.invalid"}}
            if method == "account/rateLimits/read":
                if LocalBridge.outage == 1:
                    LocalBridge.outage = 2
                    raise ConnectionLost()
                available = self.unlocked >= min(len(server.requests), server.limits)
                return {"accountId": "local", "ordinaryUsageAllowed": available,
                        "rateLimits": {"primary": {"usedPercent": 0 if available else 100,
                        "windowDurationMins": 300, "resetsAt": int(time.time())+1}}}
            result = super().call(method, params, timeout)
            if method == "thread/list":
                for row in result["data"]:
                    assert row["modelProvider"] == "fixture"
                    row["modelProvider"] = "openai"
            if method == "thread/resume":
                assert result["modelProvider"] == "fixture"
                result["modelProvider"] = "openai"
            return result

    def report(key, value):
        if key == "status":
            events.append(value[0])
            print(value[0], value[1], flush=True)
            if value[1] == "等待额度恢复":
                LocalBridge.unlocked = len(server.requests)
                if LocalBridge.unlocked == 2 and not LocalBridge.outage:
                    LocalBridge.outage = 1

    b = LocalBridge(exe, stop)
    try:
        r = b.call("thread/start", {"cwd": str(tmp), "modelProvider": "fixture", "sandbox": "read-only"})
        assert r["modelProvider"] == "fixture"
        tid = r["thread"]["id"]
        result = b.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": "mock"}]})
        turn = b.wait_turn(tid, result["turn"]["id"])
        assert limited(turn), turn.get("error")
        time.sleep(0.6)
        db = State(tmp / "state.sqlite")
        m = Monitor(exe, db, stop, report, LocalBridge, delay=0.2)
        # Keep real App Server queue timing, accelerate only the retry countdowns.
        sleep = m.sleep
        m.sleep = lambda seconds: sleep(0.05 if m.retries else seconds)
        timer = threading.Timer(70, stop.set)
        timer.start()
        try:
            selected = choices(b, tid)[0]
            if not keep_open:
                b.close()
            m.run(selected)
            assert db.sent(tid, turn["id"])
            assert not db.claim(tid, turn["id"])
            assert "waiting" in events and "done" in events and events.count("run") == server.limits
            if server.limits == 2:
                assert LocalBridge.outage == 3
                assert db.db.execute("select count(*) from attempts").fetchone()[0] == 2
        finally:
            timer.cancel()
            m.close()
            db.close()
    finally:
        b.close()

    check = LocalBridge(exe, stop)
    try:
        last = latest(check, tid)
        assert last["status"] == "completed" and last["id"] != turn["id"], last
    finally:
        check.close()


class TestFlow(unittest.TestCase):
    def test_two_servers(self):
        self.exercise(True)

    def test_closed_writer(self):
        self.exercise(False)

    def test_second_limit_with_network_and_login_outage(self):
        self.exercise(True, limits=2)

    def exercise(self, keep_open, limits=1):
        s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        s.requests = []
        s.limits = limits
        threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                local_run(Path(folder), "http://127.0.0.1:%d/v1" % s.server_port, find_server(), keep_open, s)
                self.assertEqual(len(s.requests), limits + 1)
                self.assertIn(PROMPT, str(json.loads(s.requests[1])))
        finally:
            s.shutdown()
            s.server_close()


if __name__ == "__main__":
    unittest.main()
