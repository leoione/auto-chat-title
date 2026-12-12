"""通过 Codex app-server 协议读取会话与改名；不 resume 原会话、不注入消息。"""
from __future__ import annotations

import json
import os
import platform
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path


class BackendError(RuntimeError):
    pass


def process_options():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def _npm_native_binary(path: str) -> str:
    """把 npm 的 .cmd/.ps1 入口解析为原生 codex.exe，避免经 shell 转义。"""
    entry = Path(path)
    if entry.suffix.lower() == ".exe":
        return str(entry)
    if entry.suffix.lower() not in (".cmd", ".bat", ".ps1"):
        raise BackendError("Windows 需要原生 codex.exe")
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    target = "aarch64-pc-windows-msvc" if arch == "arm64" else "x86_64-pc-windows-msvc"
    package = (entry.parent / "node_modules/@openai/codex").resolve()
    roots = [package, package / "node_modules/@openai" / ("codex-win32-" + arch),
             entry.parent / "node_modules/@openai" / ("codex-win32-" + arch)]
    roots.extend(parent / ("codex-win32-" + arch) for parent in package.parents)
    for root in roots:
        candidate = root / "vendor" / target / "bin" / "codex.exe"
        if candidate.is_file():
            return str(candidate)
    raise BackendError("未找到 npm 入口对应的 codex.exe；请在 config.json 指定 codex_bin")


def _responds(binary: str) -> bool:
    try:
        result = subprocess.run([binary, "--version"], capture_output=True,
                                encoding="utf-8", timeout=10, **process_options())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def find_codex(explicit: str | None = None) -> str:
    if explicit:
        resolved = shutil.which(explicit)
        if not resolved:
            raise BackendError("配置的 codex_bin 不存在")
        binary = _npm_native_binary(resolved) if sys.platform == "win32" else resolved
        if sys.platform == "win32" and not _responds(binary):
            raise BackendError("配置的 codex_bin 无法执行 --version")
        return binary
    if sys.platform == "win32":
        for name in ("codex", "codex.cmd", "codex.exe"):
            path = shutil.which(name)
            if not path:
                continue
            try:
                binary = _npm_native_binary(path)
            except BackendError:
                continue
            if _responds(binary):
                return binary
        raise BackendError("未找到可用的 Codex CLI；请在 config.json 指定 codex_bin")
    path = shutil.which("codex")
    if not path:
        raise BackendError("未找到 codex；请安装或配置 codex_bin")
    return path


def worker_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_APP_TOOLS_PIPE_PATH"):
        env.pop(key, None)
    env["AUTO_CHAT_TITLE_WORKER"] = "1"
    return env


class CodexBackend:
    """独立 stdio 连接；只读会话与改名，不向原会话发送任何内容。"""

    def __init__(self, binary: str, timeout: float = 15, *, disable_hooks: bool = True):
        self.binary = binary
        self.timeout = timeout
        self.proc = None
        self.messages: queue.Queue = queue.Queue()
        self.counter = 0
        self.disable_hooks = disable_hooks

    def __enter__(self):
        args = [self.binary, "app-server"] + (["--disable", "hooks"] if self.disable_hooks else [])
        self.proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding="utf-8",
            env=worker_env(), **process_options(),
        )
        threading.Thread(target=self._reader, daemon=True).start()
        try:
            self.call("initialize", {
                "clientInfo": {"name": "auto-chat-title", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self._send({"method": "initialized"})
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def _reader(self):
        try:
            for line in self.proc.stdout:
                self.messages.put(json.loads(line))
        except (ValueError, OSError):
            pass
        finally:
            self.messages.put(None)

    def _send(self, value):
        self.proc.stdin.write(json.dumps(value, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def call(self, method, params):
        self.counter += 1
        request_id = self.counter
        self._send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                message = self.messages.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty as exc:
                raise BackendError("App Server 请求超时：" + method) from exc
            if message is None:
                raise BackendError("App Server 连接已关闭")
            if message.get("id") != request_id:
                continue
            if "error" in message:
                code = message["error"].get("code")
                raise BackendError(f"App Server {method} 失败（{code}）")
            return message["result"]

    def read(self, thread_id):
        return self.call("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]

    def rename(self, thread_id, title):
        return self.call("thread/name/set", {"threadId": thread_id, "name": title})

    def is_archived(self, thread_id):
        params = {"archived": True, "limit": 100,
                  "sourceKinds": ["cli", "vscode", "appServer", "exec", "unknown", "subAgent",
                                  "subAgentReview", "subAgentCompact", "subAgentThreadSpawn",
                                  "subAgentOther"],
                  "modelProviders": []}
        while True:
            page = self.call("thread/list", params)
            for thread in page["data"]:
                if thread["id"] == thread_id:
                    return True
            cursor = page.get("nextCursor")
            if not cursor:
                return False
            params["cursor"] = cursor

    def __exit__(self, *_):
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=3)
        for stream in (self.proc.stdin, self.proc.stdout):
            if stream:
                stream.close()
