#!/usr/bin/env python3
"""Send private replies via wechat_controller inside wechat-selkies (with flock)."""

from __future__ import annotations

import base64
import fcntl
import json
import os
import time
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import quote


WECHAT_CONTAINER = "wechat-selkies"
WECHAT_CONTROLLER = "/opt/wechat-controller/wechat_controller.py"
DOCKER_SOCKET = Path("/var/run/docker.sock")
WECHAT_DISPLAY = os.environ.get("WECHAT_DISPLAY", ":20")


class SendLock:
    """Serialize GUI send operations. Original 8078 console does not share this lock,
    so keep auto-reply off there while DM agent is actively sending."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = None

    def __enter__(self):
        self._fh = open(self.path, "a+", encoding="utf-8")
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(str(time.time()))
        self._fh.flush()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fh:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


def _docker_api(method: str, path: str, payload=None, timeout: int = 30):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    conn = HTTPConnection("localhost", timeout=timeout)
    # unix socket hack via http.client isn't native; use requests-less approach:
    # open AF_UNIX manually
    import http.client
    import socket

    class UnixHTTPConnection(http.client.HTTPConnection):
        def __init__(self, sock_path: str, timeout: int = 30):
            super().__init__("localhost", timeout=timeout)
            self.sock_path = sock_path

        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(self.sock_path)

    conn = UnixHTTPConnection(str(DOCKER_SOCKET), timeout=timeout)
    headers = {"Content-Type": "application/json"} if body else {}
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        data = json.loads(raw.decode("utf-8") or "null")
    except json.JSONDecodeError:
        data = raw.decode("utf-8", errors="replace")
    return resp.status, data


def _exec_start(exec_id: str, timeout: int = 40) -> str:
    import http.client
    import socket

    class UnixHTTPConnection(http.client.HTTPConnection):
        def __init__(self, sock_path: str, timeout: int = 40):
            super().__init__("localhost", timeout=timeout)
            self.sock_path = sock_path

        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(self.sock_path)

    conn = UnixHTTPConnection(str(DOCKER_SOCKET), timeout=timeout)
    body = json.dumps({"Detach": False, "Tty": False}).encode("utf-8")
    conn.request(
        "POST",
        f"/exec/{quote(exec_id, safe='')}/start",
        body=body,
        headers={"Content-Type": "application/json"},
    )
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    # Docker multiplexed stream: skip 8-byte headers when present
    if len(raw) >= 8 and raw[0] in (0, 1, 2):
        chunks = []
        i = 0
        while i + 8 <= len(raw):
            size = int.from_bytes(raw[i + 4 : i + 8], "big")
            chunks.append(raw[i + 8 : i + 8 + size])
            i += 8 + size
            if size == 0:
                break
        return b"".join(chunks).decode("utf-8", errors="replace")
    return raw.decode("utf-8", errors="replace")


def run_wechat_controller(args: list[str], timeout: int = 35) -> dict:
    command = " ".join(["python3", WECHAT_CONTROLLER, *args])
    status, data = _docker_api(
        "POST",
        f"/containers/{quote(WECHAT_CONTAINER, safe='')}/exec",
        {
            "AttachStdout": True,
            "AttachStderr": True,
            "Tty": False,
            "Env": [f"DISPLAY={WECHAT_DISPLAY}", f"WECHAT_DISPLAY={WECHAT_DISPLAY}"],
            "Cmd": ["sh", "-lc", command],
        },
        timeout=timeout,
    )
    if not (200 <= status < 300) or not isinstance(data, dict) or not data.get("Id"):
        return {"ok": False, "error": f"docker exec create failed: {data}", "command": command}
    exec_id = data["Id"]
    output = _exec_start(exec_id, timeout=timeout).strip()
    inspect_status, inspect = _docker_api(
        "GET", f"/exec/{quote(exec_id, safe='')}/json", timeout=timeout
    )
    exit_code = inspect.get("ExitCode") if isinstance(inspect, dict) else None
    payload = {}
    for line in reversed(output.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                payload = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    ok = inspect_status == 200 and exit_code == 0 and payload.get("ok", True)
    if not payload and output:
        return {"ok": False, "error": output[:500], "exit_code": exit_code, "command": command}
    return {
        "ok": bool(ok and payload.get("ok", True)),
        "controller": payload,
        "exit_code": exit_code,
        "output": output[:1000],
        "command": command,
        "error": None if ok else (payload.get("error") or output[:300] or "controller failed"),
    }


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def open_private_chat(
    chat_name: str,
    lock_path: Path,
    switch_delay: float = 0.5,
) -> dict:
    chat_name = (chat_name or "").strip()
    if not chat_name:
        return {"ok": False, "error": "缺少聊天对象名称", "stage": "open"}
    with SendLock(lock_path):
        opened = run_wechat_controller(
            [
                "open",
                f"--chat-name-b64={b64(chat_name)}",
                f"--switch-delay={switch_delay}",
            ],
            timeout=30,
        )
    if not opened.get("ok"):
        return {"ok": False, "stage": "open", **opened}
    return {"ok": True, "stage": "open", **opened}


def paste_private_text(
    chat_name: str,
    text: str,
    lock_path: Path,
    send_delay: float = 0.6,
    open_result: dict | None = None,
) -> dict:
    chat_name = (chat_name or "").strip()
    text = (text or "").strip()
    if not chat_name:
        return {"ok": False, "error": "缺少聊天对象名称", "stage": "paste"}
    if not text:
        return {"ok": False, "error": "回复内容为空", "stage": "paste"}
    with SendLock(lock_path):
        pasted = run_wechat_controller(
            [
                "paste",
                f"--chat-name-b64={b64(chat_name)}",
                f"--text-b64={b64(text)}",
                "--send",
                f"--send-delay={send_delay}",
            ],
            timeout=40,
        )
    if not pasted.get("ok"):
        return {"ok": False, "stage": "paste", "open": open_result, **pasted}
    return {"ok": True, "open": open_result, "paste": pasted}


def send_private_text(
    chat_name: str,
    text: str,
    lock_path: Path,
    switch_delay: float = 0.5,
    send_delay: float = 0.6,
) -> dict:
    chat_name = (chat_name or "").strip()
    text = (text or "").strip()
    if not chat_name:
        return {"ok": False, "error": "缺少聊天对象名称"}
    if not text:
        return {"ok": False, "error": "回复内容为空"}
    with SendLock(lock_path):
        opened = run_wechat_controller(
            [
                "open",
                f"--chat-name-b64={b64(chat_name)}",
                f"--switch-delay={switch_delay}",
            ],
            timeout=30,
        )
        if not opened.get("ok"):
            return {"ok": False, "stage": "open", **opened}
        pasted = run_wechat_controller(
            [
                "paste",
                f"--chat-name-b64={b64(chat_name)}",
                f"--text-b64={b64(text)}",
                "--send",
                f"--send-delay={send_delay}",
            ],
            timeout=40,
        )
        if not pasted.get("ok"):
            return {"ok": False, "stage": "paste", "open": opened, **pasted}
        return {"ok": True, "open": opened, "paste": pasted}
