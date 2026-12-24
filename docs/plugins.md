# 插件清单（自动生成）

> 由 `tools/plugin_manifest.py` 生成，请勿手工修改；改插件声明或配置段后用 `python3 tools/plugin_manifest.py --write --config examples/config.example.json` 重新生成。

## 概览

- 插件发现数：39
- 清单格式版本：1

## 插件清单

| 插件 | 版本 | 说明 | 依赖插件 (requires) | 依赖服务 (needs) | 提供 | 配置面板 |
|---|---|---|---|---|---|---|
| agent | 0.1 | 轻量执行体 | — | llm:tools, sender | — | — |
| autoreview | 0.1 | 定时小结 + 自动初判 + 大问题提醒 | — | llm, reviews, sender | — | — |
| bili | 0.1 | 按群解析 B 站视频链接，基于公开元信息与字幕生成文本摘要 | onebot, groupctl, persona | — | bili | — |
| blacklist | 0.1 | 黑名单：多次注入的人直接不处理 | — | — | blacklist | — |
| chatlog | 0.1 | 聊天全量日志（兼容格式） | — | — | — | — |
| commands | 0.1 | 文本命令集 | — | sender | — | — |
| console | 0.4 | 控制台 v2：工作台布局 + JSON API | — | — | — | — |
| demo | 0.1 | 框架自检用的示例插件 | — | — | — | — |
| diary | 0.1 | 第一人称日记 | — | llm | diary | — |
| dsh | 0.3 | 服务器任务执行（DSH headless） | — | sender | — | — |
| emotion | 1.0 | Emotion Core v1.0 宿主适配器 | — | — | emotion | — |
| expressions | 0.1 | 学习群里的说话方式 | — | llm | expressions | — |
| forward | 0.3 | 合并转发解析 | — | onebot | forward | — |
| groupctl | 0.1 | 群聊开关与接话频率 | — | — | groupctl | — |
| growth | 0.1 | 纠错复盘与人设补丁 | — | llm | growth | — |
| guard | 0.1 | 提示词注入防护 | — | — | guard | — |
| hotreload | 0.1 | 新增插件热加载 | — | — | hotreload | — |
| jargon | 0.1 | 黑话词库：从群聊里学、按群注入 | — | llm:raw | jargon | — |
| kb | 0.1 | 知识库检索 | — | — | kb | — |
| llm | 0.1 | DeepSeek / OpenAI 兼容接口 | — | — | llm, llm:complete, llm:raw, llm:semantic, llm:tools, llm:vision | — |
| meme | 0.3 | 表情库 | — | onebot | meme | — |
| memewiki | 0.1 | 梗百科：问梗时查词库再答 | — | — | memewiki | — |
| memory | 0.2 | 分层记忆：窗口 + 衰减 + 摘要 + 检索 | — | — | memory | — |
| mood | 0.1 | 全局心情状态机 | — | — | mood | — |
| morning | 0.1 | 每日早报 | — | sender | morning | — |
| names | 0.2 | 称呼表（QQ→叫法，可按群覆盖） | — | — | names | — |
| observer | 0.1 | 注入消息观察者：识别到就直接无视 | — | — | — | （panel.json） |
| onebot | 0.1 | OneBot v11 收发明通道 | — | — | onebot, sender | — |
| persona | 0.1 | 人格与回复生成 | memory, quality | llm, memory, sender, quality | persona | — |
| proactive | 0.1 | 冷场时主动说话 | persona | sender, llm | — | — |
| quality | 0.1 | 接话闸门 + 发送前守卫 | — | — | quality | — |
| reviews | 0.1 | 回复记录与修正 | — | — | reviews | — |
| safety | 0.1 | 敏感词过滤（带语境豁免） | — | — | safety | — |
| shadow | 0.1 | 只听不说的影子运行 | — | — | sender, shadow | — |
| summary | — | （未声明） | — | memory | — | — |
| usage | 0.1 | token 用量与花费 | — | — | usage | — |
| vision | 0.2 | 图片理解 | — | llm:raw | vision | — |
| webread | 0.1 | 网页阅读 | — | — | webread | — |
| websearch | 0.2 | 联网搜索 | — | — | websearch | — |

## 依赖图

```mermaid
graph LR
  bili -->|requires| onebot
  bili -->|requires| groupctl
  bili -->|requires| persona
  persona -->|requires| memory
  persona -->|requires| quality
  proactive -->|requires| persona
```

服务提供方：

- `bili` ← bili
- `blacklist` ← blacklist
- `diary` ← diary
- `emotion` ← emotion
- `expressions` ← expressions
- `forward` ← forward
- `groupctl` ← groupctl
- `growth` ← growth
- `guard` ← guard
- `hotreload` ← hotreload
- `jargon` ← jargon
- `kb` ← kb
- `llm` ← llm
- `llm:complete` ← llm
- `llm:raw` ← llm
- `llm:semantic` ← llm
- `llm:tools` ← llm
- `llm:vision` ← llm
- `meme` ← meme
- `memewiki` ← memewiki
- `memory` ← memory
- `mood` ← mood
- `morning` ← morning
- `names` ← names
- `onebot` ← onebot
- `persona` ← persona
- `quality` ← quality
- `reviews` ← reviews
- `safety` ← safety
- `sender` ← onebot, shadow
- `shadow` ← shadow
- `usage` ← usage
- `vision` ← vision
- `webread` ← webread
- `websearch` ← websearch

## 配置说明

配置说明只列出每个插件对应的配置段键名与 schema（不含任何配置值）；源码引用的配置路径来自 `cfg('…')` 字面量。

### agent

轻量执行体

配置段键名：`max_steps`

源码引用的配置路径：`agent.max_steps`

### autoreview

定时小结 + 自动初判 + 大问题提醒

配置段键名：`confidence`, `enabled`, `groups`, `hours`, `max_msgs`, `state_file`

源码引用的配置路径：`autoreview`, `autoreview.judge_concurrency`, `chatlog.dir`, `llm.model`, `persona.owner`

### bili

按群解析 B 站视频链接，基于公开元信息与字幕生成文本摘要

配置段键名：`credentials_file`, `default_groups`, `enabled`, `include_comments`, `inspect_timeout`, `proxy`, `reply_chars`, `summary_timeout`

源码引用的配置路径：`app.data_dir`, `bili.credentials_file`, `bili.enabled`, `bili.include_comments`, `bili.inspect_timeout`, `bili.proxy`, `bili.reply_chars`, `bili.summary_timeout`, `llm.max_tokens`, `llm.model`, `onebot.self_id`, `persona.owner`

### blacklist

黑名单：多次注入的人直接不处理

配置段键名：`file`, `qq_block`

源码引用的配置路径：`blacklist`, `persona.owner`

### chatlog

聊天全量日志（兼容格式）

配置段键名：`dir`

源码引用的配置路径：`app.name`, `chatlog`, `onebot.self_id`

### commands

文本命令集

配置段键名：`group_file`, `owner`, `reminder_file`

源码引用的配置路径：`app.data_dir`, `commands`, `persona.groups_file`, `persona.owner`

### console

控制台 v2：工作台布局 + JSON API

配置段键名：`auth`, `enabled`, `host`, `keep_alive`, `password_env`, `password_file`, `port`

源码引用的配置路径：`app.data_dir`, `app.log_file`, `app.name`, `asker.owner`, `chatlog.dir`, `console`, `diary.dir`, `diary.logs`, `dsh.enabled`, `persona.owner`, `safety.file`, `webui`

### diary

第一人称日记

配置段键名：`dir`, `groups`, `logs`, `read_only`

源码引用的配置路径：`chatlog.dir`, `diary.dir`, `diary.groups`, `diary.logs`, `diary.read_only`, `diary.state`, `persona.owner`

### dsh

服务器任务执行（DSH headless）

配置段键名：`bin`, `enabled`, `pending_file`, `timeout`, `token_file`, `user`, `workspace`

源码引用的配置路径：`app.data_dir`, `dsh`, `llm.key_file`

### emotion

Emotion Core v1.0 宿主适配器

配置段键名：`enabled`, `file`, `p`

源码引用的配置路径：`emotion`, `onebot.self_id`

### expressions

学习群里的说话方式

配置段键名：`every`, `file`

源码引用的配置路径：`expressions`, `memory.v2_learning`

### forward

合并转发解析

配置段键名：`max_calls`, `max_chars`, `max_depth`, `max_nodes`

源码引用的配置路径：`forward.max_calls`, `forward.max_chars`, `forward.max_depth`, `forward.max_node_chars`, `forward.max_nodes`, `forward.total_chars`

### groupctl

群聊开关与接话频率

源码引用的配置路径：`app.data_dir`, `bili`, `bili.default_groups`, `groupctl.file`

### growth

纠错复盘与人设补丁

配置段键名：`diary_dir`, `feedback`, `patch`, `versions`

源码引用的配置路径：`app.data_dir`, `commands.owner`, `diary.dir`, `growth`, `persona.owner`

### guard

提示词注入防护

配置段键名：`enabled`, `log`

源码引用的配置路径：`app.data_dir`, `guard`

### hotreload

新增插件热加载

配置段键名：`flag`, `interval`, `settle`

源码引用的配置路径：`hotreload.flag`, `hotreload.interval`, `hotreload.settle`, `plugins.disabled`, `plugins.enabled`

### jargon

黑话词库：从群聊里学、按群注入

配置段键名：`enabled`, `file`, `learn_every`, `limit`, `max_items`

源码引用的配置路径：`jargon`, `llm.model`, `memory.v2_learning`

### kb

知识库检索

配置段键名：`file`, `sources`

源码引用的配置路径：`app.data_dir`, `kb`

### llm

DeepSeek / OpenAI 兼容接口

配置段键名：`api`, `key_env`, `key_file`, `max_tokens`, `model`, `semantic_model`, `temperature`, `timeout`

源码引用的配置路径：`llm`, `llm.allow_unauthenticated`, `vision`, `vision.allow_unauthenticated`

### meme

表情库

配置段键名：`dir`, `group_after_reply_chance`, `group_after_reply_cooldown`, `group_cooldown`, `group_emotion_chance`, `group_sticker_chance`

源码引用的配置路径：`commands.owner`, `llm.model`, `meme`, `persona.owner`

### memewiki

梗百科：问梗时查词库再答

配置段键名：`auto`, `chars`, `db`, `enabled`

源码引用的配置路径：`memewiki`, `persona.names`

### memory

分层记忆：窗口 + 衰减 + 摘要 + 检索

配置段键名：`backend`, `db`, `digest_backlog`, `journal_dir`, `live_max`, `migrate`, `write_mode`

源码引用的配置路径：`app.data_dir`, `chatlog.dir`, `memory`, `memory.digest_backlog`, `memory.digest_min_batch`, `memory.quiet_sec`, `memory.v2_batch_size`, `memory.v2_learning`, `memory.v2_max_sessions`

### mood

全局心情状态机

配置段键名：`enabled`, `file`, `group_damping`

源码引用的配置路径：`mood`

### morning

每日早报

配置段键名：`enabled`, `end`, `owner`, `time`

源码引用的配置路径：`app.data_dir`, `morning`, `persona.owner`

### names

称呼表（QQ→叫法，可按群覆盖）

配置段键名：`file`, `scoped_groups`

源码引用的配置路径：`names`, `persona.owner`

### observer

注入消息观察者：识别到就直接无视

配置面板 schema（生效方式：immediate，实现 on_settings）：

| 字段 | 类型 | 约束 |
|---|---|---|
| ban_seconds | int | min=0 |
| block_forward_injection | bool | — |
| enabled | bool | — |
| punish | choice | choices=["none", "ban", "kick", "qqblock"] |
| threshold | int | min=1 |
| whitelist_groups | list | item="str" |
| window_hours | number | min=0.5 |

配置段键名：`block_forward_injection`, `enabled`, `log`, `punish`, `threshold`, `whitelist_groups`, `window_hours`

源码引用的配置路径：`observer`, `onebot.self_id`, `persona.owner`

### onebot

OneBot v11 收发明通道

配置段键名：`api`, `dedup_seconds`, `listen_host`, `listen_port`, `max_body_bytes`, `receive`, `receive_token_env`, `receive_token_file`, `self_id`, `token_env`, `token_file`

源码引用的配置路径：`onebot`

### persona

人格与回复生成

配置段键名：`active`, `allow_high_tools`, `batch_limit`, `card`, `cards_dir`, `cognition_max_sessions`, `cognition_ttl`, `context_chars`, `continuation_max_chars`, `continuation_max_segments`, `editor`, `followup_window`, `groups`, `groups_file`, `max_delay`, `max_steps`, `mention_delay`, `message_chars`, `names`, `other_names`, `owner`, `owner_name`, `quote_reply`, `reply_cooldown`, `reply_delay`, `semantic_routing`, `send_segment_chars`

源码引用的配置路径：`llm.generation_reserve_tokens`, `llm.max_context_tokens`, `llm.max_tokens`, `onebot.self_id`, `persona`, `persona.continuation_max_chars`, `persona.continuation_max_segments`, `persona.max_steps`, `persona.send_segment_chars`, `reviews.cross_group`, `reviews.cross_group_mode`, `reviews.fewshot`

### proactive

冷场时主动说话

源码引用的配置路径：`onebot.self_id`, `proactive`

### quality

接话闸门 + 发送前守卫

配置段键名：`enforce`, `groups`, `state_file`

源码引用的配置路径：`app.data_dir`, `quality`

### reviews

回复记录与修正

配置段键名：`db`, `fewshot`

源码引用的配置路径：`app.data_dir`, `reviews`

### safety

敏感词过滤（带语境豁免）

配置段键名：`enabled`, `file`

源码引用的配置路径：`app.data_dir`, `safety`

### shadow

只听不说的影子运行

源码引用的配置路径：`app.data_dir`, `shadow`

### summary

源码引用的配置路径：`summary.every`

### usage

token 用量与花费

配置面板 schema（生效方式：immediate，实现 on_settings）：

| 字段 | 类型 | 约束 |
|---|---|---|
| retention_days | int | min=0, max=3650 |
| search_price | number | min=0 |

配置段键名：`file`, `holidays`, `search_price`

源码引用的配置路径：`app.data_dir`, `usage`

### vision

图片理解

配置段键名：`api`, `concurrency`, `key_file`, `max_images`, `max_side`, `max_tokens`, `model`, `timeout`

源码引用的配置路径：`llm.model`, `vision`

### webread

网页阅读

配置段键名：`allow_private`, `auto_chars`, `daily_cap`, `enabled`, `hourly_cap`, `max_chars`, `timeout`

源码引用的配置路径：`webread`

### websearch

联网搜索

配置段键名：`brief_chars`, `count`, `daily_cap`, `enabled`, `groups`, `hourly_cap`, `timeout`, `wide_chars`

源码引用的配置路径：`llm.key_file`, `websearch`
