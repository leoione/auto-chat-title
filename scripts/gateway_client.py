"""直接调用本地 Codex Unified Gateway 的 /v1/responses 接口，不启动 codex 子进程。"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path


class GatewayError(RuntimeError):
    pass


SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": ["keep", "rename"]},
        "title": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["action", "title", "reason"],
}


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))


def resolve_settings(config: dict) -> dict:
    """优先用 config.json 显式配置；缺省从 config.toml 读当前会话同款服务商与模型。"""
    try:
        import tomllib
    except ModuleNotFoundError as exc:
        raise GatewayError("读取 config.toml 需要 Python 3.11+") from exc
    toml_path = codex_home() / "config.toml"
    try:
        with toml_path.open("rb") as stream:
            settings = tomllib.load(stream)
    except (OSError, ValueError) as exc:
        raise GatewayError(f"无法读取 {toml_path}：{exc}") from exc
    provider_name = settings.get("model_provider")
    providers = settings.get("model_providers") or {}
    provider = providers.get(provider_name) if isinstance(provider_name, str) else None
    if not isinstance(provider, dict):
        raise GatewayError("config.toml 中未找到 model_provider 对应的服务商配置")
    base_url = config.get("base_url") or provider.get("base_url")
    token = config.get("token") or provider.get("experimental_bearer_token")
    model = config.get("model") or settings.get("model")
    if not base_url or not model:
        raise GatewayError("缺少 base_url 或 model 配置")
    return {"base_url": base_url.rstrip("/"), "token": token, "model": model}


def _extract_text(response: dict) -> str:
    parts = []
    for item in response.get("output", []):
        if item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if content.get("type") in ("output_text", "text"):
                parts.append(content.get("text", ""))
    return "".join(parts)


def generate(prompt: str, context: dict, config: dict, timeout_seconds: float) -> tuple[dict, dict]:
    """调用本地模型；返回 (候选 JSON, usage)。失败抛 GatewayError，由上层决定保留原标题。"""
    settings = resolve_settings(config)
    body = {
        "model": settings["model"],
        "instructions": prompt,
        "input": json.dumps(context, ensure_ascii=False),
        "text": {"format": {"type": "json_schema", "name": "title_decision",
                            "strict": True, "schema": SCHEMA}},
        "reasoning": {"effort": "low"},
        "max_output_tokens": 4000,
        "store": False,
    }
    headers = {"Content-Type": "application/json"}
    if settings["token"]:
        headers["Authorization"] = "Bearer " + settings["token"]
    request = urllib.request.Request(
        settings["base_url"] + "/v1/responses",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as stream:
            response = json.load(stream)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise GatewayError(f"网关返回 HTTP {exc.code}：{detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GatewayError(f"网关连接失败：{exc}") from exc
    if response.get("status") not in (None, "completed"):
        raise GatewayError(f"网关响应状态异常：{response.get('status')}")
    text = _extract_text(response).strip()
    if not text:
        raise GatewayError("网关响应为空")
    try:
        candidate = json.loads(text)
    except ValueError:
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            raise GatewayError("模型输出不是 JSON") from None
        try:
            candidate = json.loads(match.group(0))
        except ValueError:
            raise GatewayError("模型输出 JSON 不完整") from None
    if not isinstance(candidate, dict):
        raise GatewayError("模型输出不是 JSON 对象")
    usage = response.get("usage") or {}
    return candidate, {"input_tokens": usage.get("input_tokens", 0),
                       "output_tokens": usage.get("output_tokens", 0),
                       "model": settings["model"]}
