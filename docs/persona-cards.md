# 人格卡

`persona.card` 优先于 `persona.cards_dir` 和 `persona.active`，最后兼容旧版 `persona.file`。非空的高优先级来源失效时启动失败。目录选择仅查找与 `active` 同名的 `.md`、`.json` 或 `.png` 文件。多个匹配文件会报歧义，内部 ID 也必须一致。

| 格式 | 规则 |
| --- | --- |
| Markdown | 从 [Markdown 模板](../examples/persona.template.md.example) 开始。首行与结束行使用 `---`。YAML 拒绝重复键、显式标签和别名引用。正文映射为 `description`。两处同时填写描述会报错。 |
| 自定义 JSON | 参见 [JSON 模板](../examples/persona.template.json.example) 和 [本地 Schema](../schemas/persona-card-v1.schema.json)。使用 `schema_version: "1.0"`，未知字段放进 `extensions`。示例只允许 user 和 assistant 文本消息。 |
| Character Card v2 JSON / PNG | [v2 模板](../examples/character-v2.json.example) 展示结构。接受 `chara_card_v2` / `2.0`。PNG 校验 PNG 块并从 `tEXt` 的 `chara` 读取 Base64 JSON，读取过程中不解压像素。头像引用保留在内存，控制台不提供原图或附加元数据。 |
| 旧版 Markdown | 在 `persona.file` 指定相对 `app.data_dir` 的文件。文件必须位于该目录内，普通正文另需 `persona.names`。内含 YAML front matter 时应用现代格式校验。 |

自定义卡必须有 ID 和名称，且描述、性格或系统设定至少一项有内容。ID 由 1–64 个小写英数字、连字符或下划线组成，并以小写字母或数字开头。兼容导入 ID 优先使用 `extensions.ciallo_bot.id`，否则由导入文件名确定。移动旧卡时建议先补写显式 ID。模板占位符必须替换。

人格名称、别名、自称、主人称呼及风格从卡片读取。行为支持 `initiative`（quiet、balanced、active）、`expressiveness`（restrained、natural、playful）与 `detail`（adaptive、brief、thorough）。显式运行策略可覆盖这些值。账号及权限取自运行配置。

文本模板支持字面变量 `{{char}}` 和 `{{user}}`。`{{original}}` 在系统设定和后置提示渲染中以空文本兼容。未知变量按原样保留。开场白仅保留为数据。扩展与世界书代码不会执行。世界书提供关键词或常驻命中，按优先级和字数预算选取；高级匹配功能保留原数据并标记兼容提示。

文本和解码后的 JSON 上限 1 MiB，PNG 上限 10 MiB，图像尺寸上限 1600 万像素。名称最多 64 字符，别名最多 32 个，结构深度最多 32 层。模型上下文还有独立预算。

控制台登录后可查看已加载名称、格式和版本。编辑当前卡片文件后，可校验、预览身份摘要或重载。校验失败、文件解析路径变化或 ID 变化会保留当前卡片。正在生成的回复使用原快照。切换卡片来源或 ID 后须重启。
