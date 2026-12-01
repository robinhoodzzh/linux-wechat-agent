#!/usr/bin/env python3
"""Shared LLM profiles — read/write the existing agent-console config.json."""

from __future__ import annotations

import json
import threading
import time
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from urllib.parse import urlparse


_lock = threading.RLock()


def read_shared_config(path: Path) -> dict:
    with _lock:
        if not path.exists():
            return {
                "llm_profiles": [],
                "active_llm_profile_id": "",
            }
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"llm_profiles": [], "active_llm_profile_id": ""}
        return data


def write_shared_config(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with _lock:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)


def public_profiles(config: dict) -> list[dict]:
    out = []
    for p in config.get("llm_profiles") or []:
        if not isinstance(p, dict):
            continue
        key = str(p.get("api_key") or "")
        item = {
            "id": p.get("id") or "",
            "name": p.get("name") or "",
            "base_url": p.get("base_url") or "",
            "model": p.get("model") or "",
            "timeout_seconds": p.get("timeout_seconds") or 30,
            "temperature": p.get("temperature"),
            "max_tokens": p.get("max_tokens"),
            "allow_empty_api_key": bool(p.get("allow_empty_api_key")),
            "api_key_configured": bool(key),
            "api_key_tail": key[-6:] if key else "",
        }
        out.append(item)
    return out


def get_active_profile(config: dict) -> dict | None:
    active = str(config.get("active_llm_profile_id") or "")
    profiles = [p for p in (config.get("llm_profiles") or []) if isinstance(p, dict)]
    for p in profiles:
        if p.get("id") == active:
            return p
    return profiles[0] if profiles else None


def upsert_profile(config: dict, payload: dict) -> dict:
    profiles = [p for p in (config.get("llm_profiles") or []) if isinstance(p, dict)]
    pid = str(payload.get("id") or "").strip()
    if not pid:
        raise ValueError("缺少 profile id")
    existing = next((p for p in profiles if p.get("id") == pid), None)
    api_key = payload.get("api_key")
    if api_key is None or api_key == "":
        # keep existing when blank submitted with configured flag
        api_key = (existing or {}).get("api_key") or ""
    profile = {
        "id": pid,
        "name": str(payload.get("name") or (existing or {}).get("name") or pid),
        "base_url": str(payload.get("base_url") or (existing or {}).get("base_url") or "").rstrip("/"),
        "model": str(payload.get("model") or (existing or {}).get("model") or ""),
        "api_key": str(api_key or ""),
        "timeout_seconds": int(payload.get("timeout_seconds") or (existing or {}).get("timeout_seconds") or 30),
        "temperature": payload.get("temperature", (existing or {}).get("temperature")),
        "max_tokens": payload.get("max_tokens", (existing or {}).get("max_tokens")),
        "allow_empty_api_key": bool(
            payload.get("allow_empty_api_key", (existing or {}).get("allow_empty_api_key", False))
        ),
    }
    if existing:
        profiles = [profile if p.get("id") == pid else p for p in profiles]
    else:
        profiles.append(profile)
    config["llm_profiles"] = profiles
    if payload.get("set_active") or not config.get("active_llm_profile_id"):
        config["active_llm_profile_id"] = pid
    return profile


def set_active_profile(config: dict, profile_id: str) -> None:
    ids = {p.get("id") for p in (config.get("llm_profiles") or []) if isinstance(p, dict)}
    if profile_id not in ids:
        raise ValueError("profile 不存在")
    config["active_llm_profile_id"] = profile_id


def llm_request(profile: dict, payload: dict, endpoint: str = "/chat/completions"):
    base_url = (profile.get("base_url") or "").rstrip("/")
    api_key = profile.get("api_key") or ""
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return 0, {"error": "invalid base_url"}, 0
    if not api_key and not profile.get("allow_empty_api_key"):
        return 0, {"error": "api_key is required"}, 0
    conn_cls = HTTPSConnection if parsed.scheme == "https" else HTTPConnection
    prefix = parsed.path.rstrip("/")
    path = f"{prefix}{endpoint}" if prefix else endpoint
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    timeout = max(3, min(120, int(profile.get("timeout_seconds") or 30)))
    started = time.time()
    conn = conn_cls(parsed.netloc, timeout=timeout)
    try:
        conn.request("POST", path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read(3_000_000)
    except Exception as exc:
        return 0, {"error": str(exc)}, round((time.time() - started) * 1000)
    finally:
        conn.close()
    elapsed = round((time.time() - started) * 1000)
    try:
        return response.status, json.loads(raw.decode("utf-8") or "{}"), elapsed
    except json.JSONDecodeError:
        return response.status, raw.decode("utf-8", errors="replace")[:1000], elapsed


def extract_content(data: dict) -> str:
    try:
        choice = (data.get("choices") or [])[0]
    except (AttributeError, IndexError, TypeError):
        return ""
    if not isinstance(choice, dict):
        return ""
    message = choice.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = [
                item.get("text")
                for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
            return "\n".join(parts).strip()
    text = choice.get("text")
    return text.strip() if isinstance(text, str) else ""


def build_object_system_prompt(obj: dict) -> str:
    name = obj.get("persona_name") or obj.get("display_name") or "私聊助手"
    parts = [
        f"你正在与微信好友「{obj.get('display_name') or obj.get('username')}」私聊。",
        f"你的身份/人格：{name}。",
        str(obj.get("persona_prompt") or "").strip(),
        str(obj.get("safety_policy") or "").strip(),
    ]
    tasks = obj.get("tasks") or []
    if tasks:
        lines = []
        for t in tasks:
            if isinstance(t, dict):
                title = t.get("title") or t.get("name") or ""
                detail = t.get("detail") or t.get("prompt") or ""
                if title or detail:
                    lines.append(f"- {title}: {detail}".strip(": "))
            elif isinstance(t, str) and t.strip():
                lines.append(f"- {t.strip()}")
        if lines:
            parts.append("当前任务：\n" + "\n".join(lines))
    parts.append("请用简洁自然的中文回复，不要输出角色说明或元信息。")
    return "\n\n".join(p for p in parts if p)


def chat_completion(profile: dict, system: str, messages: list[dict]) -> tuple[str, dict]:
    payload = {
        "model": profile.get("model"),
        "messages": [{"role": "system", "content": system}, *messages],
    }
    if profile.get("temperature") is not None:
        payload["temperature"] = profile["temperature"]
    if profile.get("max_tokens") is not None:
        payload["max_tokens"] = profile["max_tokens"]
    status, data, elapsed = llm_request(profile, payload)
    meta = {"status": status, "elapsed_ms": elapsed}
    if status != 200 or not isinstance(data, dict):
        meta["error"] = data if isinstance(data, str) else (data.get("error") if isinstance(data, dict) else "llm failed")
        return "", meta
    text = extract_content(data)
    if not text:
        meta["error"] = "empty content"
        meta["raw"] = data
        return "", meta
    return text, meta
