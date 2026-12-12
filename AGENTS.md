# Repository Guidelines

Codex 会话自动命名插件：Stop hook 触发后调用本地网关模型，按「类别emoji MMDD | 分类 | 主题」更新会话标题。仅依赖 Python 标准库。

## Project Structure

- `scripts/` 全部源码：`auto_chat_title.py`（主入口与 CLI）、`codex_backend.py`（经 app-server 读会话/改名）、`gateway_client.py`（调 `/v1/responses`）、`file_lock.py`（跨平台文件锁）。
- `hooks/hooks.json`：Stop hook 定义（Windows 用 `py -3 -X utf8`，其余用 `python3`）。
- `prompts/naming.md`：命名规则提示词，标题格式的唯一权威来源。
- `.codex-plugin/plugin.json`：插件元数据与版本号。
- 运行数据在 `%CODEX_HOME%\auto-chat-title\`（config.json、logs、记录），不入库。

## Commands

```
py -3 -X utf8 scripts\auto_chat_title.py doctor            # 环境自检
py -3 -X utf8 scripts\auto_chat_title.py status            # 配置与记录数
py -3 -X utf8 scripts\auto_chat_title.py preview <话题ID>  # 只预览命名结果，不写入
py -3 -X utf8 scripts\auto_chat_title.py rename <话题ID> --apply
```

改代码后要生效：`.codex-plugin/plugin.json` 的 version 递增 → `codex plugin add auto-chat-title@auto-chat-title` 重装 → 重启 Codex 桌面端。工作区改动不会自动同步到插件缓存。

## Coding Style

- Python：4 空格缩进，`from __future__ import annotations`，类型注解，snake_case 函数/变量、PascalCase 异常（`BackendError`）。
- 模块头部写一行中文 docstring 说明职责；注释保持精简。
- 自定义异常继承 `RuntimeError`；对外 CLI 不抛裸异常。
- Hook 模式对宿主永远输出空 JSON 并以 0 退出，绝不让错误冒泡。

## Testing

暂无自动化测试。改动后至少跑 `doctor` + `preview` 验证真实链路；涉及标题格式的改动同步核对 `prompts/naming.md` 与脚本内校验逻辑（MMDD 以脚本预计算值强制校验为准）。

## Commits & Releases

当前无 git 历史可循。建议：提交信息用简短中文祈使句（如「修复 gateway 超时重试」）；发布以 `plugin.json` version 递增为节点，README 记录行为变化。

## Cautions

- 不消耗 OpenAI 额度是本插件的核心约束，新增模型调用必须走本地网关。
- 保护机制（手动改名锁、内容指纹去重、归档/暂停跳过、写后读回核验）不可绕过。
- 提示词把对话内容当数据不当指令，改动 `prompts/naming.md` 时保留防注入声明。
