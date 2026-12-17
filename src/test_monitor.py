"""State-machine checks, no Codex or network access."""
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock
from pathlib import Path
from bridge import Attention, Bridge, Cancelled, ConnectionLost, LoginUnavailable, OwnedByDesktop
from monitor import Monitor, State, Quota, limited


FAILED = {"id": "t1", "status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}


class SessionStub:
    def __init__(self):
        self.turn = FAILED
        self.allowed = True
        self.quota_id = "a"
        self.spent = 0
        self.week = 0
        self.queued = []
        self.calls = []
        self.changed = False

    def close(self):
        pass

    def call(self, method, *args, **kwargs):
        self.calls.append(method)
        if method == "account/read":
            return {"account": {"type": "chatgpt", "email": "test@example.invalid"}}
        if method == "account/rateLimits/read":
            return {"accountId": self.quota_id, "ordinaryUsageAllowed": self.allowed, "rateLimits": {
                "primary": {"usedPercent": self.spent, "resetsAt": 100, "windowDurationMins": 300},
                "secondary": {"usedPercent": self.week, "resetsAt": 200, "windowDurationMins": 10080}}}
        if method == "thread/list":
            return {"data": [self.row.copy()]}
        if method == "thread/turns/list":
            return {"data": [self.turn]}
        if method == "thread/queue/list":
            return {"data": self.queued}
        raise AssertionError("Unexpected call " + method)


class TestMonitor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.stub = SessionStub()
        self.stub.home = Path(self.tmp.name)
        path = self.stub.home / "sessions" / "test.jsonl"
        path.parent.mkdir()
        path.touch()
        self.stub.row = dict(id="session", source="vscode", modelProvider="openai", cwd=str(path.parent),
                             path=str(path), name="Session", model="test")
        self.db = State(self.stub.home / "local.sqlite")
        self.addCleanup(self.db.close)
        self.stop = threading.Event()
        self.m = Monitor(None, self.db, self.stop, lambda *a: None, lambda *a: self.stub, 0)
        self.m.expected = self.stub.row
        self.m.connect()
        self.m.read_quota()

    def test_non_quota_failure_and_normal_stop(self):
        for status in ["interrupted", "inProgress", "completed"]:
            self.assertFalse(limited(dict(FAILED, status=status)))
        self.assertFalse(limited(dict(FAILED, error={"message": "usageLimitExceeded"})))
        self.assertFalse(limited(dict(FAILED, error={"codexErrorInfo": "unauthorized"})))
        self.assertTrue(limited(FAILED))

    def test_blocked_even_when_timer_reaches_zero(self):
        for allowed in (False, None):
            self.stub.allowed = allowed
            self.assertFalse(Quota.read(self.stub).available)
            self.assertIsNone(self.m.resume("session", "t1"))

    def test_both_limits(self):
        self.stub.spent = 100
        self.stub.week = 100
        q = Quota.read(self.stub)
        self.assertEqual(q.deadline(0), 200)
        self.assertFalse(q.available)
        self.stub.spent = 0
        self.assertFalse(Quota.read(self.stub).available)
        self.stub.week = 95
        self.assertTrue(Quota.read(self.stub).available)

    def test_manual_continue(self):
        self.stub.turn = {"id": "new", "status": "interrupted"}
        self.assertIsNone(self.m.resume("session", "t1"))
        self.assertFalse(self.db.sent("session", "t1"))

    def test_new_failure_replaces_old(self):
        self.stub.turn = dict(FAILED, id="later")
        self.assertIsNone(self.m.resume("session", "t1"))

    def test_user_has_queued_message(self):
        self.stub.queued = [{"id": "human"}]
        with self.assertRaises(Attention):
            self.m.resume("session", "t1")

    def test_account_changed(self):
        self.stub.quota_id = "new"
        with self.assertRaises(Attention):
            self.m.resume("session", "t1")

    def test_claim_persists(self):
        self.assertTrue(self.db.claim("session", "t1"))
        second = State(self.stub.home / "local.sqlite")
        try:
            self.assertFalse(second.claim("session", "t1"))
            self.assertTrue(second.claim("session", "t2"))
        finally:
            second.close()

    def test_no_sending_if_cancelled_during_grace_period(self):
        self.m.report = lambda k, v: self.stop.set() if k == "status" else None
        with self.assertRaises(Cancelled):
            self.m.watch("session")
        self.assertFalse(self.db.sent("session", "t1"))

    def test_repeated_failure_throttled(self):
        self.m.last_claim = time.monotonic()
        with self.assertRaises(Attention):
            self.m.watch("session")

    def test_waits_for_confirmation(self):
        self.stub.allowed = False
        self.stub.spent = 100
        signals = []
        def report(kind, data):
            if kind == "status":
                signals.append(data[0])
                self.stop.set()
        self.m.report = report
        with self.assertRaises(Cancelled):
            self.m.watch("session")
        self.assertEqual(signals, ["waiting"])

    def test_login_and_status_read_errors_are_recoverable(self):
        for method in ["account/read", "account/rateLimits/read", "thread/list",
                       "thread/turns/list", "thread/queue/list"]:
            client = Mock(seq=0)
            client._next.return_value = {"id": 1, "error": {"code": -32000, "message": "offline"}}
            with self.subTest(method=method), self.assertRaises(ConnectionLost):
                Bridge.call(client, method)
        for method in ["turn/start", "thread/queue/add"]:
            client = Mock(seq=0)
            client._next.return_value = {"id": 1, "error": {"code": -32000, "message": "offline"}}
            with self.subTest(method=method), self.assertRaises(Attention):
                Bridge.call(client, method)

    def test_missing_login_and_quota_recover_without_restart(self):
        call = self.stub.call
        accounts = iter([None, {}, {"type": "chatgpt"}])
        reads = iter([ConnectionLost(), {}, {"accountId": "a", "ordinaryUsageAllowed": True}])
        def flaky(method, *args, **kw):
            if method == "account/read":
                a = next(accounts, "online")
                if a != "online":
                    return {"account": a}
            if method == "account/rateLimits/read":
                response = next(reads, "online")
                if isinstance(response, Exception):
                    raise response
                if response != "online":
                    return response
            if method == "thread/resume":
                return {"thread": self.stub.row, "modelProvider": "openai", "model": "test"}
            if method == "turn/start":
                return {"turn": {"id": "t2"}}
            return call(method, *args, **kw)
        self.stub.call = flaky
        self.stub.wait_turn = Mock(return_value={"id": "t2", "status": "completed"})
        waits = []
        def wait(seconds):
            waits.append(seconds)
            self.assertLess(len(waits), 10)
        self.m.sleep = wait
        self.m.run(self.stub.row)
        self.assertEqual(waits, [15, 30, 60, 60, 60, 60, 0])
        self.stub.wait_turn.assert_called_once_with("session", "t2")
        self.assertTrue(self.db.sent("session", "t1"))

    def test_reconnect_does_not_allow_account_switch(self):
        call = self.stub.call
        accounts = iter([None, {"type": "chatgpt", "email": "other@example.invalid"}])
        def switched(method, *args, **kw):
            if method == "account/read":
                return {"account": next(accounts)}
            return call(method, *args, **kw)
        self.stub.call = switched
        self.m.sleep = Mock()
        with self.assertRaises(Attention):
            self.m.run(self.stub.row)
        self.m.sleep.assert_called_once_with(15)
        self.assertFalse(self.db.sent("session", "t1"))

    def test_partial_quota_during_monitoring_is_retryable(self):
        self.stub.call = Mock(return_value={"accountId": "a", "ordinaryUsageAllowed": True,
                              "rateLimits": {"secondary": {"windowDurationMins": 10080,
                                                           "usedPercent": 5}}})
        with self.assertRaises(ConnectionLost):
            self.m.read_quota()

    def test_session_temporarily_hidden_vs_archived(self):
        self.stub.call = Mock(return_value={"data": []})
        with self.assertRaises(ConnectionLost):
            self.m.verify("session")
        Path(self.stub.row["path"]).unlink()
        with self.assertRaises(Attention):
            self.m.verify("session")

    def test_non_chatgpt_login_still_stops(self):
        self.stub.call = Mock(return_value={"account": {"type": "apiKey"}})
        with self.assertRaises(Attention):
            self.m.run(self.stub.row)

    def test_cancel_during_backoff(self):
        self.stub.call = Mock(side_effect=LoginUnavailable())
        self.m.report = lambda k, v: self.stop.set() if k == "status" else None
        with self.assertRaises(Cancelled):
            self.m.run(self.stub.row)
        self.assertEqual(self.stub.call.call_count, 1)
        self.assertFalse(self.db.sent("session", "t1"))

    def test_lost_ack_observes_new_turn_without_replaying(self):
        call = self.stub.call
        submits = []
        def flaky(method, *args, **kw):
            if method == "thread/resume":
                raise OwnedByDesktop()
            if method == "thread/queue/add":
                submits.append(method)
                raise ConnectionLost()
            return call(method, *args, **kw)
        self.stub.call = flaky
        states = []
        def report(key, data):
            if key == "status":
                states.append(data[1])
                if data[1] == "等待会话更新":
                    self.stub.turn = {"id": "t2", "status": "completed"}
                    Path(self.stub.row["path"]).write_bytes(b"new")
        self.m.report = report
        self.m.sleep = lambda _: self.assertLess(len(states), 8)
        self.m.run(self.stub.row)
        self.assertEqual(submits, ["thread/queue/add"])
        self.assertIn("等待会话更新", states)
        self.assertEqual(states[-1], "续跑已结束")


if __name__ == "__main__":
    unittest.main()
