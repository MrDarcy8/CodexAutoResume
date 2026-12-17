"""Local Codex App Server transport. No access tokens, shell commands or shared ports."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

VERSION = "1.0.3"


class Attention(Exception):
    """Stop and return control to the user."""


class ConnectionLost(Exception):
    """Temporary failure. Only retry reads or re-check a previous submission."""


class LoginUnavailable(ConnectionLost):
    """The server cannot currently confirm a ChatGPT sign-in."""


class OwnedByDesktop(Exception):
    pass


class Cancelled(Exception):
    pass


def find_server() -> Path:
    # Prefer the desktop release: the npm CLI may have an older storage format.
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        output = subprocess.check_output(
            [str(ps), "-NoProfile", "-NonInteractive", "-Command",
             "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation"],
            creationflags=subprocess.CREATE_NO_WINDOW, stderr=subprocess.DEVNULL, timeout=12,
        )
        folder = output.strip().decode("utf-8", errors="replace")
        exe = Path(folder) / "app/resources/codex.exe"
        if folder and exe.is_absolute() and exe.is_file():
            return exe
    except (OSError, subprocess.SubprocessError):
        pass
    exe = Path(os.getenv("CODEX_APP_RUNTIME_CLI_PATH", ""))
    if exe.is_absolute() and exe.name == "codex.exe" and exe.is_file():
        return exe
    raise Attention("找不到桌面版 Codex。请先安装或打开 Windows 版 Codex，再刷新。")


def client_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("CODEX_", "OPENAI_", "QT_", "QML_", "_PYI_", "PYTHONPATH")) or k == "CODEX_HOME"}
    return env


class Bridge:
    def __init__(self, exe: Path, stop: threading.Event, *, env=None, cwd=None):
        self.stop = stop
        self.home = None
        self.seq = 0
        self.inbox = queue.Queue()
        self.completed = {}
        self.process = subprocess.Popen(
            [str(exe), "app-server", "--stdio"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, env=client_env() if env is None else env,
            cwd=cwd or Path.home(), bufsize=-1,
        )
        threading.Thread(target=self._reader, daemon=True).start()
        try:
            r = self.call("initialize", {"capabilities": {"experimentalApi": True}, "clientInfo": {
                "name": "codex_auto_resume", "title": "Codex Auto Resume", "version": VERSION}})
            self.home = Path(r["codexHome"])
            self._write({"method": "initialized", "params": {}})
        except Exception:
            self.close()
            raise

    def _reader(self):
        try:
            for raw in self.process.stdout:
                m = json.loads(raw)
                if "id" in m or m.get("method") == "turn/completed":
                    self.inbox.put(m)
        except (ValueError, OSError):
            pass
        finally:
            self.inbox.put(None)

    def _write(self, m):
        if self.stop.is_set():
            raise Cancelled()
        line = json.dumps({"jsonrpc": "2.0", **m}, ensure_ascii=False) + "\n"
        try:
            self.process.stdin.write(line.encode("utf-8"))
            self.process.stdin.flush()
        except (OSError, ValueError) as e:
            raise ConnectionLost() from e

    def _next(self, until):
        while not self.stop.is_set():
            if time.monotonic() > until:
                raise ConnectionLost()
            try:
                obj = self.inbox.get(timeout=0.25)
            except queue.Empty:
                continue
            if obj is None:
                raise ConnectionLost()
            if "method" not in obj:
                return obj
            if "id" in obj:
                # No automatic grants, user impersonation or blind answers.
                raise Attention("本轮需要工具、授权或人工输入。请回到原会话检查后继续。")
            if obj.get("method") == "turn/completed":
                p = obj["params"]
                self.completed[(p["threadId"], p["turn"]["id"])] = p["turn"]
                return {}
        raise Cancelled()

    def call(self, method, params=None, timeout=30):
        self.seq += 1
        self._write({"id": self.seq, "method": method, "params": params or {}})
        until = time.monotonic() + timeout
        while True:
            msg = self._next(until)
            if msg.get("id") != self.seq:
                continue
            if "error" in msg:
                if (method == "thread/resume" and msg["error"].get("code") == -32600
                        and "already has an active writer" in msg["error"].get("message", "")):
                    raise OwnedByDesktop()
                err = msg["error"]
                if err.get("code") not in (-32601, -32602):
                    if method == "account/read":
                        raise LoginUnavailable()
                    if method in {"account/rateLimits/read", "thread/list",
                                  "thread/turns/list", "thread/queue/list"}:
                        raise ConnectionLost(method)
                    if method in {"initialize", "thread/resume"} and any(
                        s in str(err.get("message", "")).lower() for s in
                        ("timed out", "timeout", "connection", "network", "unauthorized",
                         "not logged in", "not authenticated", "sign in", "error sending request")
                    ):
                        raise ConnectionLost(method)
                raise Attention(f"Codex 未能执行 {method}，请检查登录状态、会话及桌面版版本。")
            return msg["result"]

    def wait_turn(self, tid, turn_id):
        key = (tid, turn_id)
        try:
            while key not in self.completed:
                self._next(float("inf"))
        except (Cancelled, Attention):
            # This is our own direct turn, never one running in the desktop.
            try:
                self.seq += 1
                command = {"jsonrpc": "2.0", "id": self.seq, "method": "turn/interrupt",
                           "params": {"threadId": tid, "turnId": turn_id}}
                self.process.stdin.write((json.dumps(command) + "\n").encode())
                self.process.stdin.flush()
            except (ValueError, OSError):
                pass
            raise
        return self.completed.pop(key)

    def close(self):
        # A separate stdio child is owned by this window alone.
        p = self.process
        try:
            p.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                p.terminate()
                p.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                # Don't block the retry loop on a reader held by a stalled child.
                return
        if not p.stdout.closed:
            p.stdout.close()


def choices(bridge, tid=None):
    params = {"limit": 1 if tid else 100, "sortKey": "updated_at", "currentAccountOnly": True}
    if tid:
        params["includedThreadIds"] = [tid]
    rows = bridge.call("thread/list", params)["data"]
    local = []
    for row in rows:
        if (row.get("ephemeral") or not row.get("path") or row.get("modelProvider") != "openai"
                or row.get("parentThreadId") or row.get("canAcceptDirectInput") is False
                or row.get("threadSource") not in (None, "user")
                or (tid and row["id"] != tid)):
            continue
        if row.get("source") not in ("cli", "vscode", "appServer", "exec"):
            continue
        path = Path(row["path"].removeprefix("\\\\?\\"))
        if not path.is_absolute() or not path.is_file():
            continue
        if not path.resolve().is_relative_to((bridge.home / "sessions").resolve()):
            continue
        row["path"] = str(path)
        row["cwd"] = (row.get("cwd") or "").removeprefix("\\\\?\\")
        local.append({k: row.get(k) for k in (
            "id", "name", "cwd", "updatedAt", "path", "model", "reasoningEffort", "status")})
    return local


def latest(bridge, tid):
    data = bridge.call("thread/turns/list", {"threadId": tid, "limit": 1,
                       "itemsView": "notLoaded", "sortDirection": "desc"})["data"]
    return data[0] if data else {}


def identity(bridge):
    a = (bridge.call("account/read") or {}).get("account") or {}
    if not a.get("type"):
        raise LoginUnavailable()
    if a.get("type") != "chatgpt":
        raise Attention("请用 ChatGPT 账户登录 Codex。本工具不使用 API 密钥。")
    return a.get("email"), a.get("workspaceName")
