# auto-chat-title

English: A Codex plugin that auto-renames chat threads after each turn by calling a
local gateway model (no OpenAI quota used), following the
`category-emoji MMDD | category | topic` naming convention.

Codex 会话自动命名插件：每轮对话结束（Stop hook）后，在后台调用**本地网关模型**，按
「类别emoji MMDD | 分类 | 主题」规则更新会话标题。不消耗 OpenAI 额度。

## 与 oil-codex-title 的区别

| | oil-codex-title | auto-chat-title |
| --- | --- | --- |
| 命名模型 | GPT-6 Luna Fast（消耗账号额度） | 本地网关 `qwen4-35b-a3b-ud-iq4_xs`（config.toml 当前服务商） |
| 调用方式 | 起一个 `codex exec` 子进程 | 直接 HTTP 调 `/v1/responses` |
| 标题格式 | emoji 对象｜目标 | emoji MMDD \| 分类 \| 主题 |

MMDD 取会话 `createdAt` 按 Asia/Shanghai 换算，由脚本预计算传给模型，并在写回前强制校验纠正。

## 保留的安全机制

- 手动改名保护：检测到外部改名自动锁定该话题（`unlock` 解除）。
- 内容指纹去重：对话没实质变化不重复调模型。
- 纯确认轮（“好的”“收到”）跳过模型，省 token。
- 归档话题、暂停状态、锁定状态都会跳过。
- 写入前复核会话未过期、未改名、未暂停；写入后读回核验。
- 全程审计日志：`%CODEX_HOME%\auto-chat-title\logs\<thread>.jsonl`。

## 命令

```
py -3 -X utf8 scripts\auto_chat_title.py status            # 查看配置与记录数
py -3 -X utf8 scripts\auto_chat_title.py doctor            # 环境自检（codex、网关、模型）
py -3 -X utf8 scripts\auto_chat_title.py preview <话题ID>  # 只预览命名结果
py -3 -X utf8 scripts\auto_chat_title.py rename <话题ID> --apply   # 写入标题
py -3 -X utf8 scripts\auto_chat_title.py lock/unlock <话题ID>      # 锁定/解锁
py -3 -X utf8 scripts\auto_chat_title.py pause / resume           # 全局暂停/恢复
```

## 配置

数据与配置目录：`%CODEX_HOME%\auto-chat-title\config.json`（首次运行自动创建默认值）。
`model` / `base_url` / `token` 为 null 时，自动跟随 `config.toml` 当前的 `model_provider`
与顶层 `model`，网关迁移后无需改插件配置。

## 改代码后如何生效

`codex plugin add` 会把插件复制到 `~\.codex\plugins\cache\auto-chat-title\<版本>\`，
工作区改动不会自动同步。修改代码后：把 `.codex-plugin\plugin.json` 的 version 加一点，
再执行 `codex plugin add auto-chat-title@auto-chat-title` 重装，然后重启 Codex 桌面端。
