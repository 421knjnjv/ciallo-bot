# 配置

[示例配置](../examples/config.example.json) 保留空身份和凭据。相对 `app.data_dir` 由启动进程的工作目录解析。人格卡目录和现代直连卡路径相对于配置文件目录。

| 配置 | 作用 |
| --- | --- |
| `plugins.enabled`、`plugins.disabled` | 选择插件。空的启用列表会进入自动发现。 |
| `persona.card` | 显式指定单卡。 |
| `persona.cards_dir`、`persona.active` | 按 ID 从目录选择卡。 |
| `persona.owner`、`onebot.self_id` | 管理者与机器人自身的可信账号 ID。 |
| `persona.groups`、`persona.other_bot_uids`、`persona.other_names` | 允许回复的群与本地识别的其他机器人。 |
| `persona.behavior` | 运维显式覆盖卡片的行为枚举。 |
| `persona.allow_high_tools`、`websearch.hourly_cap`、`websearch.daily_cap` | 独立运行策略。 |
| `console.enabled`、`console.auth` | 控制台开关与认证模式。 |
| `bili.enabled`、`bili.default_groups`、`bili.proxy`、`bili.credentials_file` | B 站链接解析的启用开关、默认群、代理与可选登录凭据文件，见 [B 站视频自动摘要](bili.md)。默认关闭且默认群为空。 |
| `memory.v2_learning` | 启用 v2 学习调度（仅 SQLite 后端），默认关闭，见 [记忆、词库与学习 v2 实现说明](cognition-v2-implementation.md)。 |

## 截断续写与分段投递

- `persona.continuation_max_segments`：额外续写次数，默认 4，设为 0 禁止自动续写。仅 `finish_reason=length` 的文本触发；工具调用被截断不自动执行或重放。
- `persona.continuation_max_chars`：自动续写目标总字符上限，默认 12000；不会截掉初始已生成内容。发生输出预算或工具证据不足时停止，保留已完成内容。
- `persona.send_segment_chars`：截断续写回复的单条字符上限，默认 0（使用 `persona.message_chars`）。完整非截断回复保持原发送方式。分段最多 32 条，超过上限整轮不发送，避免极小分段刷屏。
- 每段发送前重新核验群聊开关；遇拒绝、未知状态或关闭即停止，不自动重发。已确认部分以 `partial` 状态记录消息 ID、记忆和待人工审核的确认前缀；未确认内容不作为已投递记忆或完整回复反馈。

## 凭据

模型使用 `llm.key_env` 或 `llm.key_file`。视觉可单独配置 `vision.key_env` 或 `vision.key_file`。视觉调用仅在端点完全一致时可复用聊天凭据。搜索使用 `websearch.key_env` 或 `websearch.key_file`。余额服务配置 `morning.balance_url` 和 `morning.balance_key_env` 或 `morning.balance_key_file`。

OneBot API 使用 `onebot.token_env` 或 `onebot.token_file`。HTTP 上报使用 `onebot.receive_token_env` 或 `onebot.receive_token_file`。已显式启用上报且缺少令牌时，监听不可用。对独立受信环境中的无认证 API，操作者可显式配置 `onebot.allow_unauthenticated_api`。模型和视觉端点的相应配置为 `llm.allow_unauthenticated` 和 `vision.allow_unauthenticated`。

口令模式使用 `console.password_env` 或 `console.password_file`。链接模式和 TOTP 模式读取 `console.key_file` 或 `console.totp_file`，可在首次启用相应模式时于数据目录创建私有文件。通过私有终端运行 `tools/console-link.py --config data/config.json` 或 `tools/console-totp.py show --config data/config.json`。链接和绑定材料仅供获授权操作者保存。

`*_env` 存放环境变量名称。配置了环境来源时，其缺失或为空会报错。未指定环境来源时读取 `*_file`，其次兼容旧明文字段。使用普通 UTF-8 文件保存单行凭据。

## 回放与评测

`tools/replay.py --config data/config.json --group 20001 --dry` 从该人格的日志读取指定会话。可用 `--private` 指定私聊账号，或用 `--logs` 指定日志目录。回放使用独立的临时状态。去掉 `--dry` 后会向已配置的模型服务发送所选日志内容。

`tools/evaluate_*.py` 默认读取 `examples/` 中的离线合成数据。可用 `--cases` 指定其他合成用例集。
