#!/usr/bin/env python3
"""auto-chat-title 主入口：Stop Hook 用本地模型按「emoji MMDD | 分类 | 主题」更新会话标题。
Hook 模式对宿主永远只输出空 JSON 并以 0 退出。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unicodedata
import uuid

import codex_backend
import file_lock
import gateway_client
from codex_backend import BackendError, CodexBackend, find_codex

ROOT = Path(__file__).resolve().parents[1]
POLICY_VERSION = 1
TZ_SHANGHAI = timezone(timedelta(hours=8))
EMOJI = ("🎬", "🧩", "🔎", "📝", "📅", "🎨", "⚙️", "💬")
CONFIRM_WORDS = {"好", "好的", "可以", "收到", "谢谢", "继续", "嗯", "行", "ok", "okay",
                 "thanks", "thank you", "continue", "yes", "no", "不", "对", "是的"}
TRIVIAL = {"", "你好", "您好", "hi", "hello", "嗨", "谢谢", "好的", "好", "ok", "收到", "继续", "嗯"}

DEFAULTS = {
    "enabled": True,
    "model": None,          # null = config.toml 顶层 model
    "base_url": None,       # null = config.toml 当前服务商 base_url
    "token": None,          # null = config.toml 服务商 token
    "codex_bin": None,
    "recent_turns": 5,
    "max_context_chars": 12000,
    "model_timeout_seconds": 60,
}

# emoji 可能是多码点序列（如 ⚙️），必须用分支而不是字符类。
TITLE_RE = re.compile(r"^(" + "|".join(re.escape(e) for e in EMOJI) + r") (\d{4}) \| ([^|]{1,8}) \| ([^|]{1,40})$")


def data_dir() -> Path:
    override = os.environ.get("AUTO_CHAT_TITLE_DATA")
    return Path(override).expanduser() if override else gateway_client.codex_home() / "auto-chat-title"


def read_json(path, default=None):
    if not path.exists():
        return {} if default is None else default
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("JSON 文件必须是对象")
    return value


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(filename, path)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def load_config(root):
    config = DEFAULTS | read_json(root / "config.json")
    if not isinstance(config["enabled"], bool):
        raise ValueError("enabled 必须是布尔值")
    if type(config["recent_turns"]) is not int or not 3 <= config["recent_turns"] <= 5:
        raise ValueError("recent_turns 必须在 3～5 之间")
    if type(config["model_timeout_seconds"]) is not int or not 10 <= config["model_timeout_seconds"] <= 110:
        raise ValueError("model_timeout_seconds 必须在 10～110 之间")
    return config


@contextmanager
def thread_lock(root, thread_id, wait_seconds=0):
    path = root / "locks" / (thread_id + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                file_lock.acquire(stream)
                break
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        try:
            yield True
        finally:
            file_lock.release(stream)


def state_path(root, thread_id):
    return root / "threads" / (thread_id + ".json")


def audit(root, thread_id, result):
    path = root / "logs" / (thread_id + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 256 * 1024:
        os.replace(path, path.with_suffix(".previous.jsonl"))
    entry = {"time": int(time.time()), **result}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def expected_mmdd(thread):
    created = thread.get("createdAt")
    if not created:
        return ""
    return datetime.fromtimestamp(int(created), TZ_SHANGHAI).strftime("%m%d")


def clean_text(text):
    text = re.sub(r"<in-app-browser-context\b[^>]*>[\s\S]*?</in-app-browser-context>", "", text)
    text = re.sub(r"<environment_context>[\s\S]*?</environment_context>", "", text)
    for tag in ("recommended_plugins", "skills_instructions", "app-context", "skill"):
        text = re.sub(r"<" + tag + r"\b[^>]*>[\s\S]*?</" + tag + r">", "", text)
    request = re.search(r"(?m)^#{1,3} My request:\s*\n", text)
    if request:
        text = text[request.end():]
    return text.strip()


def project_hint(thread):
    cwd = thread.get("cwd")
    if not cwd:
        return ""
    path = Path(cwd)
    if path == Path.home() or path.parent.name.lower() in ("users", "home"):
        return ""
    name = path.name
    if name.lower() in ("desktop", "documents", "downloads", "tmp", "project", "projects"):
        return ""
    return name[:64] if re.fullmatch(r"[\w .-]{1,64}", name) else ""


def item_text(item):
    if item.get("type") == "userMessage":
        return clean_text("\n".join(
            part.get("text", "") for part in item.get("content", []) if part.get("type") == "text"
        ))
    return clean_text(item.get("text", ""))


def snapshot(thread, config):
    turns = thread.get("turns", [])
    effective = []
    for turn in turns:
        messages = []
        for item in turn.get("items", []):
            kind = item.get("type")
            if kind != "userMessage" and not (
                kind == "agentMessage" and item.get("phase") in (None, "final_answer")
            ):
                continue
            text = item_text(item)
            if text:
                messages.append({"role": "user" if kind == "userMessage" else "assistant", "text": text})
        if any(m["role"] == "user" for m in messages):
            effective.append({"id": turn["id"], "messages": messages})
    title = thread.get("name") or ""
    selected = effective[-config["recent_turns"]:]
    budget = config["max_context_chars"]
    per_message = max(200, (budget - 2000) // max(1, sum(len(t["messages"]) for t in selected)))
    recent = [{"id": t["id"], "messages": [
        {"role": m["role"], "text": m["text"][:min(per_message, 1200 if m["role"] == "user" else 500)]}
        for m in t["messages"]
    ]} for t in selected]
    original = ""
    if effective:
        original = next(m["text"] for m in effective[0]["messages"] if m["role"] == "user")[:800]
    latest_id = turns[-1]["id"] if turns else None
    mmdd = expected_mmdd(thread)
    context = {"current_title": title, "expected_mmdd": mmdd, "project_hint": project_hint(thread),
               "original_goal": original, "recent_turns": recent}
    signature = json.dumps({"policy_version": POLICY_VERSION, "latest_id": latest_id,
                           "effective": effective[-config["recent_turns"]:]},
                           ensure_ascii=False, sort_keys=True)
    fingerprint = hashlib.sha256(signature.encode()).hexdigest()
    return {"title": title, "latest_id": latest_id, "fingerprint": fingerprint,
            "context": context, "has_messages": bool(effective)}


def validate_candidate(candidate, current_title, mmdd):
    if not isinstance(candidate, dict) or set(candidate) != {"action", "title", "reason"}:
        raise ValueError("模型输出字段无效")
    if candidate["action"] not in ("rename", "keep") or not all(
        isinstance(candidate[k], str) for k in ("title", "reason")
    ):
        raise ValueError("模型输出类型无效")
    if candidate["action"] == "keep":
        candidate = {**candidate, "title": current_title}
    else:
        title = candidate["title"]
        if title != title.strip() or not 8 <= len(title) <= 48:
            raise ValueError("标题长度或空白无效")
        match = TITLE_RE.match(title)
        if not match:
            raise ValueError("标题不符合「emoji MMDD | 分类 | 主题」格式")
        # 小模型偶发日期笔误：格式正确时按 createdAt 确定性纠正，不整条丢弃。
        if mmdd and match.group(2) != mmdd:
            title = f"{match.group(1)} {mmdd} | {match.group(3)} | {match.group(4)}"
            candidate = {**candidate, "title": title, "reason": (candidate["reason"] + "（MMDD 已按会话创建日期纠正）")[:300]}
            match = TITLE_RE.match(title)
        if any(not part.strip() for part in title.split(" | ")[1:]):
            raise ValueError("标题字段不能为空")
        if any(x in title for x in ("\n", "\r", "`", "https://", "http://", "@", "sk-", "\\")) or re.search(r"[A-Za-z]:/", title):
            raise ValueError("标题含不允许的格式或私人信息")
        if any(unicodedata.category(c).startswith("C") for c in title):
            raise ValueError("标题含控制字符")
    return {**candidate, "reason": candidate["reason"][:300]}


def confirmation_only(thread, state, config):
    """标题已合规且新增轮次只是确认时跳过模型，省 token。"""
    if not state.get("last_fingerprint"):
        return 0
    current = thread.get("name") or ""
    mmdd = expected_mmdd(thread)
    try:
        validate_candidate({"action": "rename", "title": current, "reason": ""}, current, mmdd)
    except ValueError:
        return 0
    turns = thread.get("turns", [])
    index = next((i for i, t in enumerate(turns) if t["id"] == state.get("last_turn_id")), None)
    if index is None:
        return 0
    pending = turns[index + 1:]
    if not pending:
        return 0
    for turn in pending:
        if turn.get("status") != "completed":
            return 0
        users = [m for m in turn.get("items", []) if m.get("type") == "userMessage"]
        if not users:
            return 0
        for message in users:
            raw = "\n".join(p.get("text", "") for p in message.get("content", []))
            if raw.strip(" \t\r\n.!。！").casefold() not in CONFIRM_WORDS:
                return 0
    return len(pending)


def read_settled_thread(backend, thread_id, event_turn, timeout=5):
    deadline = time.monotonic() + timeout
    while True:
        thread = backend.read(thread_id)
        turns = thread.get("turns", [])
        if not turns or turns[-1]["id"] != event_turn:
            return thread, "outdated_event"
        status = turns[-1].get("status")
        if status == "completed":
            return thread, None
        if status in ("failed", "interrupted"):
            return thread, "unfinished_turn"
        if time.monotonic() >= deadline:
            return thread, "turn_not_settled"
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def process_thread(backend, thread_id, root, config, *, apply=False, event_turn=None):
    thread_id = valid_id(thread_id)
    if not config["enabled"]:
        return {"status": "disabled"}
    with thread_lock(root, thread_id, config["model_timeout_seconds"] + 20 if event_turn else 0) as acquired:
        if not acquired:
            return {"status": "busy"}
        path = state_path(root, thread_id)
        state = read_json(path)
        if backend.is_archived(thread_id):
            return {"status": "archived"}
        if event_turn:
            thread, pending = read_settled_thread(backend, thread_id, event_turn)
            if pending:
                return {"status": pending}
        else:
            thread = backend.read(thread_id)
        before = snapshot(thread, config)
        if not before["has_messages"]:
            return {"status": "empty"}
        # 上次写入后进程中断：先核对待确认结果，避免误判为手动改名。
        if state.get("pending_title") == before["title"]:
            state.update(last_seen_title=before["title"], last_generated_title=before["title"])
            state.pop("pending_title", None)
            if apply:
                atomic_json(path, state)
        established = bool(state.get("last_fingerprint") or state.get("last_generated_title"))
        if state.get("locked"):
            return {"status": "locked", "title": before["title"]}
        if established and "last_seen_title" in state and state["last_seen_title"] != before["title"]:
            if apply:
                state.update(locked=True, lock_reason="检测到外部改名", last_seen_title=before["title"])
                atomic_json(path, state)
            return {"status": "manual_title", "title": before["title"]}
        if state.get("last_fingerprint") == before["fingerprint"]:
            return {"status": "unchanged", "title": before["title"]}
        skipped = confirmation_only(thread, state, config)
        mmdd = before["context"]["expected_mmdd"]
        if skipped:
            candidate = {"action": "keep", "title": before["title"], "reason": "新增内容仅为确认，保留稳定标题"}
        else:
            user_texts = [before["context"].get("original_goal", "")] + [
                m.get("text", "") for t in before["context"].get("recent_turns", [])
                for m in t["messages"] if m["role"] == "user"
            ]
            if all(re.sub(r"[\W_]+", "", text).casefold() in TRIVIAL for text in user_texts):
                candidate = {"action": "keep", "title": before["title"], "reason": "只有问候或确认，缺少命名依据"}
            else:
                prompt = (ROOT / "prompts" / "naming.md").read_text(encoding="utf-8")
                candidate, usage = gateway_client.generate(prompt, before["context"], config,
                                                           config["model_timeout_seconds"])
        candidate = validate_candidate(candidate, before["title"], mmdd)
        result = {"status": "preview", **candidate}
        if skipped:
            result["skip_reason"] = "confirmation_only"
        if not apply:
            return result
        # 模型运行期间用户可能发起下一轮、改名、暂停或锁定；写入前全部复核。
        fresh_config = load_config(root)
        if not fresh_config["enabled"]:
            return {"status": "disabled"}
        latest_state = read_json(path)
        if latest_state.get("locked"):
            return {"status": "locked"}
        if backend.is_archived(thread_id):
            return {"status": "archived"}
        after = snapshot(backend.read(thread_id), config)
        if after["title"] != before["title"] or after["fingerprint"] != before["fingerprint"]:
            return {"status": "stale_result"}
        state.update(last_seen_title=before["title"], last_turn_id=before["latest_id"],
                     updated_at=int(time.time()), policy_version=POLICY_VERSION)
        if candidate["action"] == "rename" and candidate["title"] != before["title"]:
            state["pending_title"] = candidate["title"]
            atomic_json(path, state)
            try:
                backend.rename(thread_id, candidate["title"])
            except BackendError:
                if snapshot(backend.read(thread_id), config)["title"] != candidate["title"]:
                    raise
            if snapshot(backend.read(thread_id), config)["title"] != candidate["title"]:
                raise BackendError("标题写入后核验不一致")
            state.update(last_seen_title=candidate["title"], last_generated_title=candidate["title"])
            state.pop("pending_title", None)
            result["status"] = "renamed"
        else:
            result["status"] = "kept"
        state["last_fingerprint"] = before["fingerprint"]
        atomic_json(path, state)
        audit(root, thread_id, result)
        return result


def valid_id(value):
    return str(uuid.UUID(value))


def doctor(binary, root, config):
    import subprocess as sp
    version = sp.run([binary, "--version"], capture_output=True, encoding="utf-8",
                     timeout=10, **codex_backend.process_options())
    settings = gateway_client.resolve_settings(config)
    return {"codex_bin": binary, "version": version.stdout.strip(), "config": config,
            "data_dir": str(root), "gateway": {k: settings[k] for k in ("base_url", "model")}}


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="本地模型驱动的 Codex 会话自动命名")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("hook", help="读取 Stop Hook stdin；输出恒为空 JSON")
    sub.add_parser("doctor", help="只读检查运行环境")
    sub.add_parser("status", help="显示配置与本地记录数量")
    sub.add_parser("pause", help="暂停自动命名")
    sub.add_parser("resume", help="恢复自动命名")
    p = sub.add_parser("preview", help="只预览命名结果，不写入")
    p.add_argument("thread_id")
    p = sub.add_parser("rename", help="预览或写入指定话题标题")
    p.add_argument("thread_id")
    p.add_argument("--apply", action="store_true")
    for name in ("lock", "unlock"):
        p = sub.add_parser(name)
        p.add_argument("thread_id")
    args = parser.parse_args()
    root = data_dir()
    is_hook = args.command == "hook"
    thread_id = None
    try:
        if sys.version_info < (3, 10):
            raise BackendError("需要 Python 3.10+")
        config = load_config(root)
        if is_hook:
            if os.environ.get("AUTO_CHAT_TITLE_WORKER") == "1" or not config["enabled"]:
                return 0
            event = json.loads(sys.stdin.read(1024 * 1024))
            if event.get("hook_event_name") != "Stop" or event.get("stop_hook_active"):
                return 0
            thread_id = valid_id(event["session_id"])
            turn_id = valid_id(event["turn_id"])
        if args.command in ("pause", "resume"):
            config_path = root / "config.json"
            changes = read_json(config_path)
            changes["enabled"] = args.command == "resume"
            atomic_json(config_path, changes)
            print(json.dumps(load_config(root), ensure_ascii=False))
            return 0
        if args.command == "status":
            print(json.dumps({"config": config, "data_dir": str(root),
                              "tracked_threads": len(list((root / "threads").glob("*.json"))),
                              "policy_version": POLICY_VERSION}, ensure_ascii=False))
            return 0
        binary = find_codex(config["codex_bin"])
        if args.command == "doctor":
            result = doctor(binary, root, config)
        else:
            thread_id = thread_id or valid_id(args.thread_id)
            with CodexBackend(binary) as backend:
                if args.command in ("lock", "unlock"):
                    with thread_lock(root, thread_id) as acquired:
                        if not acquired:
                            raise BackendError("该话题正在命名，稍后再试")
                        path = state_path(root, thread_id)
                        state = read_json(path)
                        state.update(locked=args.command == "lock",
                                     lock_reason="用户设置" if args.command == "lock" else "",
                                     last_seen_title=backend.read(thread_id).get("name") or "")
                        state.pop("last_fingerprint", None)
                        state.pop("pending_title", None)
                        atomic_json(path, state)
                        result = {"status": args.command, "title": state["last_seen_title"]}
                else:
                    result = process_thread(
                        backend, thread_id, root, config,
                        apply=is_hook or getattr(args, "apply", False),
                        event_turn=turn_id if is_hook else None,
                    )
                    if is_hook and result.get("status") not in ("renamed", "kept"):
                        audit(root, thread_id, result)
        if not is_hook:
            print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        error = {"status": "error", "error_type": type(exc).__name__}
        if is_hook:
            try:
                audit(root, thread_id or "hook", {**error, "error": str(exc)[:200]})
            except Exception:
                pass
            return 0
        message = str(exc) if isinstance(exc, (BackendError, ValueError, gateway_client.GatewayError)) \
            else "操作失败；检查输入及本地配置"
        print(json.dumps({**error, "message": message}, ensure_ascii=False))
        return 1
    finally:
        if is_hook:
            print("{}")


if __name__ == "__main__":
    raise SystemExit(main())
