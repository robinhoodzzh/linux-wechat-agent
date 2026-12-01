#!/usr/bin/env python3
"""DM Persona Agent — object-first private-chat agent beside the group console."""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import llm
import messages
import send
from store import Store

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"

# Paths — overridden by env for docker mounts
SHARED_CONSOLE_CONFIG = Path(
    os.environ.get(
        "SHARED_CONSOLE_CONFIG",
        "/opt/linux-wechat-agent/runtime/agent-console/config.json",
    )
)
DECRYPTED_DIR = Path(
    os.environ.get(
        "WECHAT_DECRYPTED_DIR",
        "/opt/linux-wechat-agent/runtime/wechat-decrypt/decrypted",
    )
)
CONTACT_DB = DECRYPTED_DIR / "contact" / "contact.db"
RUNTIME_DIR = Path(os.environ.get("DM_AGENT_RUNTIME", "/opt/dm-agent/runtime"))
STORE_DB = RUNTIME_DIR / "dm_agent.sqlite"
SEND_LOCK = Path(
    os.environ.get(
        "WECHAT_SEND_LOCK",
        "/opt/linux-wechat-agent/runtime/wechat-send.lock",
    )
)
SELF_WXID = os.environ.get("WECHAT_SELF_WXID", "wxid_6nod59npw1px12")

store = Store(STORE_DB)
router_state = {
    "running": False,
    "last_cycle_at": 0,
    "last_error": "",
    "last_result": None,
    "cycles": 0,
}
_router_stop = threading.Event()
_router_thread: threading.Thread | None = None
_send_mutex = threading.Lock()  # process-local send serialization


def dm_settings() -> dict:
    defaults = {
        "router_enabled": False,
        "poll_interval_seconds": 3,
        "max_replies_per_cycle": 2,
        "history_turns": 4,
        "switch_delay_seconds": 0.5,
        "send_delay_seconds": 0.6,
        "skip_if_group_console_busy": True,
    }
    saved = store.get_kv("settings", {}) or {}
    defaults.update({k: saved[k] for k in defaults if k in saved})
    return defaults


def save_dm_settings(payload: dict) -> dict:
    cur = dm_settings()
    for key in cur:
        if key in payload:
            cur[key] = payload[key]
    cur["poll_interval_seconds"] = max(2, min(120, int(cur["poll_interval_seconds"])))
    cur["max_replies_per_cycle"] = max(1, min(10, int(cur["max_replies_per_cycle"])))
    cur["history_turns"] = max(0, min(30, int(cur["history_turns"])))
    cur["switch_delay_seconds"] = max(0.2, min(5.0, float(cur["switch_delay_seconds"])))
    cur["send_delay_seconds"] = max(0.2, min(5.0, float(cur["send_delay_seconds"])))
    cur["router_enabled"] = bool(cur["router_enabled"])
    store.set_kv("settings", cur)
    return cur


def group_console_busy() -> bool:
    """Best-effort: if original console auto-reply is actively running, pause DM send."""
    status_path = SHARED_CONSOLE_CONFIG.parent / "status.json"
    auto_path = SHARED_CONSOLE_CONFIG.parent / "auto_reply_state.json"
    try:
        if auto_path.exists():
            data = json.loads(auto_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("running"):
                return True
            if isinstance(data, dict) and data.get("enabled") and data.get("busy"):
                return True
        if status_path.exists():
            data = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                ar = data.get("auto_reply") or {}
                if ar.get("running") or ar.get("busy"):
                    return True
    except Exception:
        return False
    return False


def build_history_messages(obj: dict, limit: int) -> list[dict]:
    logs = store.list_chat_logs(obj["username"], limit=max(limit * 2, 20))
    # Prefer agent chat logs; fall back to decrypted recent messages
    msgs = []
    for item in logs[-limit:]:
        role = "assistant" if item["role"] in ("assistant", "agent", "self") else "user"
        if item["text"].strip():
            msgs.append({"role": role, "content": item["text"].strip()})
    if msgs:
        return msgs[-limit:]
    # seed from decrypted DB
    watermark = max(0, int(obj.get("watermark_local_id") or 0) - 50)
    raw = messages.fetch_messages_for_user(
        DECRYPTED_DIR, obj["username"], SELF_WXID, after_local_id=watermark, limit=40
    )
    for m in raw:
        if not m.get("text"):
            continue
        role = "assistant" if m.get("is_self") else "user"
        msgs.append({"role": role, "content": m["text"]})
    return msgs[-limit:]


def process_object(obj: dict, settings: dict, profile: dict) -> dict | None:
    username = obj["username"]
    after = int(obj.get("watermark_local_id") or 0)
    if after <= 0:
        # First enable: set watermark to latest so we don't reply to history
        latest = messages.latest_local_id(DECRYPTED_DIR, username)
        store.set_watermark(username, latest)
        return {"username": username, "action": "seed_watermark", "watermark": latest}

    incoming = messages.fetch_messages_for_user(
        DECRYPTED_DIR, username, SELF_WXID, after_local_id=after, limit=30
    )
    if not incoming:
        return None

    max_local = after
    pending_user_texts: list[str] = []
    for m in incoming:
        max_local = max(max_local, int(m["local_id"]))
        if m.get("is_self"):
            continue
        if not m.get("text"):
            continue
        pending_user_texts.append(m["text"])
        store.add_chat_log(
            username,
            "user",
            m["text"],
            meta={"local_id": m["local_id"], "create_time": m["create_time"]},
        )

    store.set_watermark(username, max_local)
    if not pending_user_texts:
        return {"username": username, "action": "advance_watermark", "watermark": max_local}

    user_blob = "\n".join(pending_user_texts[-5:])
    history = build_history_messages(store.get_object(username) or obj, settings["history_turns"])
    # Ensure latest user text is last
    if not history or history[-1].get("content") != pending_user_texts[-1]:
        history = history + [{"role": "user", "content": user_blob}]
    system = llm.build_object_system_prompt(store.get_object(username) or obj)
    display = obj.get("display_name") or messages.contact_display(CONTACT_DB, username)
    switch_delay = float(settings["switch_delay_seconds"])
    send_delay = float(settings["send_delay_seconds"])

    # Overlap GUI open with LLM so wall-clock ≈ max(open, llm) + paste.
    open_holder: dict = {}

    def _open_chat_job() -> None:
        try:
            with _send_mutex:
                open_holder["result"] = send.open_private_chat(
                    display, SEND_LOCK, switch_delay=switch_delay
                )
        except Exception as exc:  # noqa: BLE001
            open_holder["result"] = {"ok": False, "error": str(exc), "stage": "open"}

    open_thread = threading.Thread(target=_open_chat_job, name=f"open-{username}", daemon=True)
    open_thread.start()
    reply, meta = llm.chat_completion(profile, system, history)
    open_thread.join(timeout=40)

    if not reply:
        store.add_chat_log(username, "system", f"LLM 失败: {meta.get('error')}", meta=meta)
        return {"username": username, "action": "llm_error", "meta": meta}

    if settings.get("skip_if_group_console_busy") and group_console_busy():
        store.add_chat_log(
            username,
            "system",
            "跳过发送：群控台忙碌",
            meta={"reply": reply},
        )
        return {"username": username, "action": "skipped_busy", "reply": reply}

    opened = open_holder.get("result") or {"ok": False, "error": "打开会话超时"}
    with _send_mutex:
        if opened.get("ok"):
            send_result = send.paste_private_text(
                display,
                reply,
                SEND_LOCK,
                send_delay=send_delay,
                open_result=opened,
            )
        else:
            # Fallback: full open+paste path if prefetch failed.
            send_result = send.send_private_text(
                display,
                reply,
                SEND_LOCK,
                switch_delay=switch_delay,
                send_delay=send_delay,
            )
            send_result = {"ok": send_result.get("ok"), **send_result, "prefetch_open": opened}
    store.add_chat_log(
        username,
        "assistant",
        reply,
        meta={"llm": meta, "send": {"ok": send_result.get("ok"), "error": send_result.get("error")}},
    )
    return {
        "username": username,
        "action": "replied" if send_result.get("ok") else "send_failed",
        "reply": reply,
        "send": send_result,
        "llm": meta,
    }


def router_cycle() -> dict:
    settings = dm_settings()
    if not settings.get("router_enabled"):
        return {"ok": True, "skipped": True, "reason": "router disabled"}
    shared = llm.read_shared_config(SHARED_CONSOLE_CONFIG)
    profile = llm.get_active_profile(shared)
    if not profile:
        return {"ok": False, "error": "未配置 LLM profile"}
    enabled = [o for o in store.list_objects() if o.get("enabled")]
    results = []
    replies = 0
    for obj in enabled:
        if replies >= int(settings["max_replies_per_cycle"]):
            break
        try:
            result = process_object(obj, settings, profile)
        except Exception as exc:
            result = {"username": obj["username"], "action": "error", "error": str(exc)}
        if result:
            results.append(result)
            if result.get("action") == "replied":
                replies += 1
    out = {"ok": True, "processed": len(results), "replies": replies, "results": results}
    router_state["last_cycle_at"] = time.time()
    router_state["last_result"] = out
    router_state["cycles"] += 1
    router_state["last_error"] = ""
    return out


def router_loop() -> None:
    router_state["running"] = True
    while not _router_stop.is_set():
        settings = dm_settings()
        interval = float(settings.get("poll_interval_seconds") or 3)
        try:
            if settings.get("router_enabled"):
                router_cycle()
        except Exception as exc:
            router_state["last_error"] = str(exc)
            router_state["last_cycle_at"] = time.time()
        _router_stop.wait(interval)
    router_state["running"] = False


def ensure_router_thread() -> None:
    global _router_thread
    if _router_thread and _router_thread.is_alive():
        return
    _router_stop.clear()
    _router_thread = threading.Thread(target=router_loop, name="dm-router", daemon=True)
    _router_thread.start()


def json_response(handler: BaseHTTPRequestHandler, payload, status: int = 200) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def read_json(handler: BaseHTTPRequestHandler) -> dict:
    length = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(length) if length else b"{}"
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def serve_static(handler: BaseHTTPRequestHandler, rel: str) -> None:
    path = STATIC_DIR / (rel or "index.html")
    if rel in ("", "/"):
        path = STATIC_DIR / "index.html"
    path = path.resolve()
    if not str(path).startswith(str(STATIC_DIR.resolve())) or not path.is_file():
        handler.send_error(404)
        return
    data = path.read_bytes()
    ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        print(f"[dm-agent] {self.address_string()} {fmt % args}")

    def do_GET(self) -> None:
        try:
            self._dispatch_get()
        except Exception as exc:
            json_response(self, {"ok": False, "error": str(exc), "trace": traceback.format_exc()}, 500)

    def do_POST(self) -> None:
        try:
            self._dispatch_post()
        except Exception as exc:
            json_response(self, {"ok": False, "error": str(exc), "trace": traceback.format_exc()}, 500)

    def do_DELETE(self) -> None:
        try:
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/objects/"):
                username = parsed.path[len("/api/objects/") :]
                ok = store.delete_object(username)
                json_response(self, {"ok": ok})
                return
            json_response(self, {"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            json_response(self, {"ok": False, "error": str(exc)}, 500)

    def _dispatch_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            serve_static(self, "index.html")
            return
        if path.startswith("/static/"):
            serve_static(self, path[len("/static/") :])
            return

        if path == "/api/health":
            json_response(
                self,
                {
                    "ok": True,
                    "service": "dm-agent",
                    "self_wxid": SELF_WXID,
                    "decrypted_dir": str(DECRYPTED_DIR),
                    "contact_db": CONTACT_DB.exists(),
                    "shared_config": SHARED_CONSOLE_CONFIG.exists(),
                    "router": router_state,
                    "settings": dm_settings(),
                },
            )
            return

        if path == "/api/settings":
            json_response(self, {"ok": True, "settings": dm_settings()})
            return

        if path == "/api/llm/profiles":
            cfg = llm.read_shared_config(SHARED_CONSOLE_CONFIG)
            json_response(
                self,
                {
                    "ok": True,
                    "active_llm_profile_id": cfg.get("active_llm_profile_id") or "",
                    "profiles": llm.public_profiles(cfg),
                    "shared_config_path": str(SHARED_CONSOLE_CONFIG),
                },
            )
            return

        if path == "/api/contacts":
            q = (qs.get("q") or [""])[0]
            limit = int((qs.get("limit") or ["200"])[0])
            items = messages.list_private_contacts(CONTACT_DB, limit=limit, q=q)
            for item in items:
                item["has_messages"] = messages.has_message_table(DECRYPTED_DIR, item["username"])
            json_response(self, {"ok": True, "contacts": items, "count": len(items)})
            return

        if path == "/api/objects":
            objs = store.list_objects()
            for o in objs:
                o["has_messages"] = messages.has_message_table(DECRYPTED_DIR, o["username"])
            json_response(self, {"ok": True, "objects": objs})
            return

        if path.startswith("/api/objects/"):
            rest = path[len("/api/objects/") :]
            if rest.endswith("/messages"):
                username = rest[: -len("/messages")]
                after = int((qs.get("after") or ["0"])[0])
                limit = int((qs.get("limit") or ["50"])[0])
                items = messages.fetch_messages_for_user(
                    DECRYPTED_DIR, username, SELF_WXID, after_local_id=after, limit=limit
                )
                json_response(self, {"ok": True, "messages": items})
                return
            if rest.endswith("/logs"):
                username = rest[: -len("/logs")]
                limit = int((qs.get("limit") or ["100"])[0])
                json_response(self, {"ok": True, "logs": store.list_chat_logs(username, limit=limit)})
                return
            obj = store.get_object(rest)
            if not obj:
                json_response(self, {"ok": False, "error": "not found"}, 404)
                return
            obj["has_messages"] = messages.has_message_table(DECRYPTED_DIR, obj["username"])
            json_response(self, {"ok": True, "object": obj})
            return

        if path == "/api/router/status":
            json_response(self, {"ok": True, "router": router_state, "settings": dm_settings()})
            return

        json_response(self, {"ok": False, "error": "not found"}, 404)

    def _dispatch_post(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        payload = read_json(self)

        if path == "/api/settings":
            json_response(self, {"ok": True, "settings": save_dm_settings(payload)})
            return

        if path == "/api/llm/profiles":
            cfg = llm.read_shared_config(SHARED_CONSOLE_CONFIG)
            profile = llm.upsert_profile(cfg, payload)
            if payload.get("set_active"):
                llm.set_active_profile(cfg, profile["id"])
            llm.write_shared_config(SHARED_CONSOLE_CONFIG, cfg)
            json_response(
                self,
                {
                    "ok": True,
                    "active_llm_profile_id": cfg.get("active_llm_profile_id"),
                    "profiles": llm.public_profiles(cfg),
                },
            )
            return

        if path == "/api/llm/active":
            cfg = llm.read_shared_config(SHARED_CONSOLE_CONFIG)
            llm.set_active_profile(cfg, str(payload.get("id") or ""))
            llm.write_shared_config(SHARED_CONSOLE_CONFIG, cfg)
            json_response(self, {"ok": True, "active_llm_profile_id": cfg.get("active_llm_profile_id")})
            return

        if path == "/api/llm/test":
            cfg = llm.read_shared_config(SHARED_CONSOLE_CONFIG)
            profile = llm.get_active_profile(cfg)
            if payload.get("profile_id"):
                profile = next(
                    (p for p in cfg.get("llm_profiles") or [] if p.get("id") == payload["profile_id"]),
                    profile,
                )
            if not profile:
                json_response(self, {"ok": False, "error": "无可用模型"}, 400)
                return
            prompt = str(payload.get("prompt") or "请用一句话介绍你自己")
            text, meta = llm.chat_completion(
                profile,
                "你是一个简洁的测试助手。",
                [{"role": "user", "content": prompt}],
            )
            json_response(self, {"ok": bool(text), "reply": text, "meta": meta, "model": profile.get("model")})
            return

        if path == "/api/objects":
            username = str(payload.get("username") or "").strip()
            if not username:
                json_response(self, {"ok": False, "error": "缺少 username"}, 400)
                return
            if not payload.get("display_name"):
                payload["display_name"] = messages.contact_display(CONTACT_DB, username)
            # seed watermark on first create/enable
            existing = store.get_object(username)
            obj = store.upsert_object(payload)
            if payload.get("enabled") and (not existing or not existing.get("enabled")):
                if int(obj.get("watermark_local_id") or 0) <= 0:
                    latest = messages.latest_local_id(DECRYPTED_DIR, username)
                    store.set_watermark(username, latest)
                    obj = store.get_object(username)
            json_response(self, {"ok": True, "object": obj})
            return

        if path.startswith("/api/objects/") and path.endswith("/send"):
            username = path[len("/api/objects/") : -len("/send")]
            obj = store.get_object(username)
            if not obj:
                json_response(self, {"ok": False, "error": "对象未注册"}, 404)
                return
            text = str(payload.get("text") or "").strip()
            display = obj.get("display_name") or messages.contact_display(CONTACT_DB, username)
            settings = dm_settings()
            with _send_mutex:
                result = send.send_private_text(
                    display,
                    text,
                    SEND_LOCK,
                    switch_delay=float(settings["switch_delay_seconds"]),
                    send_delay=float(settings["send_delay_seconds"]),
                )
            if result.get("ok"):
                store.add_chat_log(username, "assistant", text, meta={"manual": True, "send": result})
            json_response(self, {"ok": result.get("ok"), "result": result})
            return

        if path.startswith("/api/objects/") and path.endswith("/reset-watermark"):
            username = path[len("/api/objects/") : -len("/reset-watermark")]
            latest = messages.latest_local_id(DECRYPTED_DIR, username)
            store.set_watermark(username, latest)
            json_response(self, {"ok": True, "watermark_local_id": latest})
            return

        if path == "/api/router/cycle":
            result = router_cycle()
            json_response(self, result)
            return

        json_response(self, {"ok": False, "error": "not found"}, 404)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DM Persona Agent")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8091)
    args = parser.parse_args(argv)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    ensure_router_thread()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[dm-agent] listening on http://{args.host}:{args.port}")
    print(f"[dm-agent] shared LLM config: {SHARED_CONSOLE_CONFIG}")
    print(f"[dm-agent] decrypted: {DECRYPTED_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _router_stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
