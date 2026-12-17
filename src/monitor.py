"""Single-conversation quota monitor. All mutable state belongs to one worker."""
from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import sqlite3
import time
import uuid

from bridge import (Attention, Bridge, Cancelled, ConnectionLost, LoginUnavailable,
                    OwnedByDesktop, choices, identity, latest)


LOG = logging.getLogger("auto_resume")


PROMPT = ("上次任务因用量限制中断。请先核对原始要求、当前文件和仍在运行的操作，"
          "从未完成处继续，不要重复已完成的步骤。保留原有权限和确认要求，"
          "遇到需要我决定的事项请停下询问。完成后验证结果并汇报。")


def limited(turn):
    return (turn.get("status") == "failed" and bool(turn.get("id"))
            and (turn.get("error") or {}).get("codexErrorInfo") == "usageLimitExceeded")


@dataclass(frozen=True)
class Quota:
    account: str
    five: dict
    week: dict
    permitted: bool
    held: bool

    @classmethod
    def read(cls, bridge, *, expect_five=False):
        r = bridge.call("account/rateLimits/read") or {}
        limits = (r.get("rateLimitsByLimitId") or {}).get("codex") or r.get("rateLimits") or {}
        if not r.get("accountId"):
            raise LoginUnavailable()
        if "ordinaryUsageAllowed" not in r or not limits:
            raise ConnectionLost("quota_incomplete")
        if limits.get("limitId") not in (None, "codex"):
            raise Attention("没有找到 Codex 主额度，请检查工作区。")
        windows = {w.get("windowDurationMins"): w for w in
                   (limits.get("primary"), limits.get("secondary")) if w}
        if not windows or any(w.get("usedPercent") is None for w in windows.values()):
            raise ConnectionLost("quota_incomplete")
        if 300 not in windows:
            if expect_five:
                raise ConnectionLost("quota_incomplete")
            raise Attention("当前账户没有返回 5 小时额度窗口，请检查工作区。")
        return cls(r["accountId"], windows[300], windows.get(10080, {}),
                   r["ordinaryUsageAllowed"] is True,
                   bool(limits.get("spendControlReached") or limits.get("rateLimitReachedType")))

    @property
    def available(self):
        return (self.permitted and not self.held
                and all(w.get("usedPercent", 100) < 100 for w in (self.five, self.week) if w))

    def deadline(self, now):
        timers = [w.get("resetsAt") or 0 for w in (self.five, self.week)
                  if w and w.get("usedPercent", 0) >= 100]
        stamp = max(timers, default=0)
        return stamp if stamp > now else 0


class State:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=2)
        self.db.execute("CREATE TABLE IF NOT EXISTS attempts "
                        "(thread TEXT, turn TEXT, sent INTEGER, PRIMARY KEY(thread, turn))")
        self.db.execute("CREATE TABLE IF NOT EXISTS selection (slot INTEGER PRIMARY KEY, thread TEXT)")
        self.db.commit()

    def previous(self):
        row = self.db.execute("SELECT thread FROM selection WHERE slot=1").fetchone()
        return row[0] if row else None

    def select(self, tid):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO selection VALUES(1,?)", (tid,))

    def sent(self, tid, turn):
        return self.db.execute("SELECT 1 FROM attempts WHERE thread=? AND turn=?",
                               (tid, turn)).fetchone() is not None

    def claim(self, tid, turn):
        with self.db:
            return self.db.execute("INSERT OR IGNORE INTO attempts VALUES(?,?,?)",
                                   (tid, turn, int(time.time()))).rowcount == 1

    def close(self):
        self.db.close()


def stamp(path):
    try:
        st = Path(path).stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        raise Attention("本地会话已移动或归档。请刷新列表。") from None


class Monitor:
    def __init__(self, exe, db, stop, report, factory=Bridge, delay=10):
        self.exe, self.db, self.stop, self.report = exe, db, stop, report
        self.factory, self.delay = factory, delay
        self.b = self.user = self.quota = self.expected = None
        self.inflight = False
        self.queued = False
        self.last_claim = 0
        self.saw_block = False
        self.retries = 0
        self.last_status = None

    def status(self, key, title, text, deadline=0):
        if self.last_status != (key, title):
            LOG.info("%s %s", key, title)
            self.last_status = key, title
        self.report("status", (key, title, text, deadline))

    def sleep(self, seconds):
        if self.stop.wait(seconds):
            raise Cancelled()

    def close(self):
        if self.b:
            self.b.close()
            self.b = None

    def connect(self):
        self.b = self.factory(self.exe, self.stop)
        user = identity(self.b)
        if self.user is not None:
            if any(old and new and old != new for old, new in zip(self.user, user)):
                raise Attention("登录账户或工作区已变化，请重新选择会话。")
            if any(old and not new for old, new in zip(self.user, user)):
                raise LoginUnavailable()
        self.user = user

    def read_quota(self):
        q = Quota.read(self.b, expect_five=self.quota is not None)
        if self.quota and self.quota.account != q.account:
            raise Attention("使用额度所属的账户已变化，已停止监控。")
        self.quota = q
        self.report("quota", q)
        return q

    def verify(self, tid):
        rows = choices(self.b, tid)
        if not rows:
            if self.expected and Path(self.expected["path"]).is_file():
                # Auth refresh may temporarily hide the thread from the account filter.
                raise ConnectionLost("session_not_visible")
            raise Attention("该会话已归档、不可用或不属于当前账户。")
        row = rows[0]
        if self.expected and (self.expected["id"] != tid or row["path"] != self.expected["path"]
                              or row["cwd"] != self.expected["cwd"]):
            raise Attention("会话位置发生变化，请刷新列表后重新选择。")
        return row

    def load(self):
        self.connect()
        rows = choices(self.b)
        self.report("choices", (rows, self.db.previous()))
        if not rows:
            raise Attention("没有可监控的本地会话，请在 Codex 中发起一次任务后刷新。")
        self.read_quota()
        self.status("ready", "准备就绪", "选中要接续的会话，然后开始监控。")

    def run(self, selection):
        self.expected = selection
        self.db.select(selection["id"])
        while not self.stop.is_set():
            try:
                self.connect()
                self.watch(selection["id"])
                return
            except (ConnectionLost, OSError) as e:
                if self.stop.is_set():
                    raise Cancelled() from e
                if self.inflight:
                    # The SQLite claim survives a lost acknowledgment. Observe only.
                    self.inflight = False
                    self.queued = True
                    LOG.info("submission_unconfirmed")
                delay = (15, 30, 60)[min(self.retries, 2)]
                self.retries += 1
                reason = type(e).__name__
                if isinstance(e, LoginUnavailable):
                    note = "暂时无法确认登录状态，请保持原账户登录。"
                elif e.args == ("session_not_visible",):
                    note = "暂时找不到原会话，正在重新核对。"
                else:
                    note = "暂时无法读取 Codex，保留当前监控。"
                LOG.info("retry %d %s delay=%ds", self.retries, reason, delay)
                self.close()
                self.status("waiting", "正在重新连接", note + f"{delay} 秒后自动重试。",
                            time.time() + delay)
                self.sleep(delay)

    def watch(self, tid):
        row = self.verify(tid)
        path = row["path"]
        next_quota = next_scan = 0
        prev = pending = None
        while not self.stop.is_set():
            now = time.time()
            current = stamp(path)
            turn = latest(self.b, tid) if current != prev or now >= next_scan else None
            if now >= next_quota or (turn and limited(turn) and turn["id"] != pending):
                self.read_quota()
                next_quota = time.time() + 120
            if turn is not None:
                prev, next_scan = current, time.time() + 60
                if self.retries:
                    LOG.info("reconnected after %d retries", self.retries)
                    self.retries = 0
                if not limited(turn):
                    pending = None
                    if self.queued and turn.get("status") == "completed":
                        self.status("done", "续跑已结束", "请回到原会话查看本轮结果。")
                        return
                    if self.queued and turn.get("status") == "failed":
                        raise Attention("续跑时出现其他错误，请回到原会话检查。")
                    if self.queued:
                        self.status("watch", "已交回 Codex", "原会话已收到指令，继续监听是否再次限额。")
                    else:
                        self.status("watch", "监控中", "仅在本会话明确因额度耗尽而失败时自动继续。")
                elif self.db.sent(tid, turn["id"]):
                    pending = None
                    self.status("watch", "等待会话更新", "已尝试提交，仍在监控。不会重复发送同一轮指令。")
                elif turn["id"] != pending:
                    self.queued = False
                    pending = turn["id"]
            if pending:
                if not self.quota.available:
                    self.saw_block = True
                    until = self.quota.deadline(time.time())
                    if until:
                        next_quota = min(next_quota, until + 5)
                    self.status("waiting", "等待额度恢复",
                                "已确认限额中断，恢复后会先核对原会话。", until)
                else:
                    if time.monotonic() - self.last_claim < 300 and self.last_claim and not self.saw_block:
                        raise Attention("刚续跑就再次触发限额，已停止，避免反复发送。")
                    self.status("waiting", "额度可用，即将继续", "正在复核会话。此时可以停止监控。",
                                time.time() + self.delay)
                    self.sleep(self.delay)
                    result = self.resume(tid, pending)
                    if result:
                        if limited(result):
                            self.status("waiting", "再次遇到限额", "等待下一次额度恢复。")
                            self.close()
                            self.sleep(3)
                            self.connect()
                            self.verify(tid)
                        elif result.get("status") == "completed":
                            self.status("done", "续跑已结束", "请回到原会话查看本轮结果。")
                            return
                        else:
                            raise Attention("续跑已中断或出现其他错误，请回到原会话检查。")
                    next_quota = next_scan = 0
                    prev = pending = None
                    continue
            self.sleep(max(0.5, min(6, next_quota - time.time())))

    def resume(self, tid, turn_id):
        # Reopen with the currently signed-in account. No stale cached identity.
        self.close()
        self.connect()
        row = self.verify(tid)
        if not self.read_quota().available:
            return None
        if (row.get("status") or {}).get("type") == "active":
            return None
        turn = latest(self.b, tid)
        if not limited(turn) or turn.get("id") != turn_id:
            return None
        before = stamp(row["path"])
        if self.b.call("thread/queue/list", {"threadId": tid, "limit": 1})["data"]:
            raise Attention("原会话已有排队消息，为避免干扰，未追加继续指令。")
        params = {"threadId": tid, "excludeTurns": True}
        if row["model"]:
            params["model"] = row["model"]
        # Retain the native Codex permission configuration. Never grant approvals.
        try:
            response = self.b.call("thread/resume", params, timeout=60)
        except OwnedByDesktop:
            return self.hand_back(tid, turn_id, row["path"], before)
        thread = response["thread"]
        if (thread["id"] != tid or response.get("modelProvider") != "openai"
                or (thread.get("status") or {}).get("type") == "active"):
            raise Attention("会话忙碌或模型服务已改变，请回到 Codex 检查。")
        if row["model"] and row["model"] != response.get("model"):
            raise Attention("原模型当前不可用，已取消本次续跑。")
        self.verify(tid)
        current = latest(self.b, tid)
        if not limited(current) or current["id"] != turn_id or stamp(row["path"]) != before:
            self.close()
            self.connect()
            return None
        if self.stop.is_set():
            raise Cancelled()
        if not self.db.claim(tid, turn_id):
            raise Attention("这轮中断已处理，不会重复发送。")
        self.last_claim, self.saw_block = time.monotonic(), False
        self.inflight = True
        self.report("running", True)
        self.status("run", "正在续跑", "本窗口正在运行原会话，请保持打开，避免同时发消息。")
        start = {"threadId": tid, "input": [{"type": "text", "text": PROMPT}]}
        if row["reasoningEffort"]:
            start["effort"] = row["reasoningEffort"]
        try:
            turn = self.b.call("turn/start", start, timeout=60)["turn"]
            result = self.b.wait_turn(tid, turn["id"])
            self.inflight = False
            return result
        finally:
            self.report("running", False)

    def hand_back(self, tid, turn_id, path, before):
        # The desktop owns this thread. Queue on that writer, never break its lock.
        self.verify(tid)
        last = latest(self.b, tid)
        if not limited(last) or last["id"] != turn_id or stamp(path) != before:
            return None
        if self.stop.is_set():
            raise Cancelled()
        if not self.db.claim(tid, turn_id):
            raise Attention("这轮中断已处理，不会重复发送。")
        self.last_claim, self.saw_block = time.monotonic(), False
        self.inflight = True
        self.status("run", "正在交回 Codex", "指令已提交，正在等待原会话接收。")
        queued = self.b.call("thread/queue/add", {"threadId": tid,
            "clientUserMessageId": str(uuid.uuid4()), "input": [{"type": "text", "text": PROMPT}]})
        qid = queued["queuedSubmission"]["id"]
        until = time.monotonic() + 60
        while time.monotonic() < until:
            self.sleep(2)
            next_turn = latest(self.b, tid)
            if next_turn.get("id") and next_turn["id"] != turn_id:
                data = self.b.call("thread/queue/list", {"threadId": tid})["data"]
                if any(q["id"] == qid for q in data):
                    break
                self.queued = True
                self.inflight = False
                return None
        deleted = self.b.call("thread/queue/delete", {"threadId": tid, "queuedSubmissionId": qid})
        if deleted.get("deleted"):
            raise Attention("原会话未接收或已变化。已撤回本工具的排队指令，请检查 Codex。")
        raise Attention("无法确认桌面端是否接收，请检查原会话。本轮不会重发。")
