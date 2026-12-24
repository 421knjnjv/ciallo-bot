# 记忆、词库与学习统合 v2 实现说明

本版本按 **原地扩展 `plugins/memory`、保留既有插件身份、默认安全拒绝、渐进迁移** 原则落地了 P0–P5 核心能力，保持对现有插件接口、控制台与历史单测的向后兼容。

## 变更清单

| 模块 | 文件 | 核心能力 |
|---|---|---|
| P0 安全与学习资格 | `core/policy.py`、`plugins/memory/eligibility.py` | 修复 `ineligible_for_learning()` 漏检 `injection`；引入不可变 `SourcePermit`（5 位权限掩码，默认拒绝）与 `ReadScope` |
| P1 统一 SQLite v2 | `plugins/memory/schema_v2.py`、`plugins/memory/store.py` | 强制 `PRAGMA foreign_keys = ON`；原地扩展 `origin`、`person`、`mention`、`person_alias`、`global_alias`、`lexeme`、`lexeme_seen`、`entry_source`、`learn_work`、`rule_batch`/`rule_revision`、`consumed_review` 等核心表；修复 `summaries()` 未过滤 `superseded_by` |
| P1 统一仓储 | `plugins/memory/people.py`、`plugins/memory/lexicon.py`、`plugins/memory/rule_store.py` | `(k,s,uid)` 唯一人物与歧义拒绝称呼反查；多日多人词库孵化 + 乐观锁 + 衰减排序；带证据校验与整批原子回滚的规则仓储 |
| P1 迁移工具 | `plugins/memory/migrations_v2.py`、`tools/memory_migrate_v2.py` | 独立版本化幂等迁移器（`inspect` / `apply` / `verify`），内置历史条目离线安全批扫（干净条目仅授 `RECALL`，禁自动再学习） |
| P2 中文索引与召回 | `plugins/memory/index.py`、`plugins/memory/recall.py` | 统一 `normalize_v1` 双字分词 + 预分词 FTS5（自动降级 `gram WITHOUT ROWID` 与授权 LIKE）；意图路由、词库扩展、多路 RRF 融合、DL3→DL2 两跳回溯与分区预算规划 |
| P3 共享学习调度 | `plugins/memory/extraction.py`、`plugins/memory/learning.py` | 严格 JSON 提取协议（schema=1）与租约式 `LearningScheduler`（联合提取 `jargon+expression`、重叠率 >= 70% 时条件合并 `digest`、子任务独立退避） |
| P5 曝光与反馈闭环 | `plugins/reviews/__init__.py`、`plugins/persona/delivery.py`、`plugins/memory/feedback.py` | `reviews.db` 同库落账 `reply_trace`/`review_event`/`review_outbox`、乐观版本与人工优先保护；`FeedbackConsumer` 幂等有序消费（首版观察态 `effect=0`） |
| 回归测试 | `tests/test_cognition_v2.py`、`tests/test_cognition_v2_integration.py` | 覆盖 P0–P5 安全资格、隔离、索引、联合提取、迁移幂等、反馈消费、真实存储与调度 |

## 快速验证

```bash
python3 -B -m unittest tests/test_cognition_v2.py -v
python3 -B tools/plugin_manifest.py --check --config examples/config.example.json
python3 -B tools/audit_public_tree.py --check-files --check-sensitive --strict
```

## P0/P1 审查修复

- **真实入出站授权闭环**：`plugins/persona/__init__.py`（`record_incoming`）与 `plugins/persona/delivery.py`（`send_and_commit`）均通过 `SourcePermit` 写入 `origin`、索引与 `learn_work`。
- **统一召回权限过滤**：`SqliteStore.search` / `summaries` / `rows(recall_only=True)` / `attend` 全部校验 `origin.mask & PERM_RECALL`，阻断 `ARCHIVE-only` 与撤销内容从旧入口泄露。
- **跨群黑话严格隔离**：`plugins/jargon/__init__.py` 的 `match()` 与 `meaning_for()` 仅命中本群词条、全局公开词条或本群显式 `variants`，不再泄露他群私有黑话。
- **迁移工具路径与格式对齐**：`tools/memory_migrate_v2.py` 复用 `core.persona_card.state.state_path`，`inspect`/`verify`/`--dry-run` 在库不存在时不创建文件并返回退出码 2；`MigratorV2.migrate_names` 完整支持 `names` v2（`aliases`/`candidates` 字典与 `hits`）并对未知非空结构进行隔离。
- **P1 可靠性闭环**：`core/delivery.py` 与 `plugins/persona/__init__.py` 统一忽略大小写拦截整条 `<silent>`；`plugins/autoreview/__init__.py` 显式传入 `actor_type='auto'` 与 `expected_revision` 防止覆盖人工裁决；`MemoryPlugin` 注册 `tick_feedback` 定时消费 `reviews` outbox 并在 `context_builder` 写入 `_exposure_traces`。

## 复审修复

- **严格默认拒绝（Default-Deny）与 `mask=0` 防落库**：`SqliteStore.remember` 对缺少 `PERM_ARCHIVE` 的许可直接拒绝写入；`history`、`search`、`summaries`、`rows(recall_only=True)` 与 `attend` 统一改为 `EXISTS (origin ... AND (mask & PERM_RECALL) != 0)`，无 `origin` 的旧记录不再绕过召回权限。
- **后台整理 `PERM_FACT` 门控与派生来源链**：`pending_batches`、`take_pending` 及 `digest.run_digest` 仅放行具备 `PERM_FACT` 的条目；`apply_digest` 同事务计算合法来源的交集掩码（仅保留 `PERM_ARCHIVE | PERM_RECALL` 子集），写入派生 `origin`、`entry_source` 与中文索引。
- **曝光 trace 与真实注入严格对齐**：`context_builder.py` 清除旧 trace、真实注入已批准的 v2 规则块，并在 `fit_messages` 截断后按最终渲染文本二次核验 `_exposure_traces`。
- **迁移严格校验与 v2 调度选项**：`MigratorV2.migrate_names` 在事务内对非法容器类型和非法 `hits` 计数做隔离而不抛异常；`tools/memory_migrate_v2.py --strict` 在存在隔离项或缺失 `origin` 时返回退出码 1；`MemoryPlugin.tick_digest` 支持 `memory.v2_learning` 开关执行有界租约学习，避免与旧链路重复调模型。

## 收口与兼容说明

- **修复 `due_sessions` 签名缺陷**：`plugins/memory/__init__.py` 按真实签名调用 `learning.run_due(...)`，消除 `memory.v2_learning=true` 时的 `TypeError`。
- **修复 `verify --strict` 对账**：`MigratorV2.verify()` 新增 `entries_without_origin` 统计；`tools/memory_migrate_v2.py verify --strict` 在存在无 `origin` 条目时返回退出码 1，并在 `tests/test_cognition_v2.py` 补齐真实 CLI 测试。
- **旧库迁移自动回填来源**：`plugins/memory/migrate.py` 迁移完成后调用 `MigratorV2.backfill_entries_origin(grant_safe_recall=True)`。
- **插件兼容**：公开树保留 `plugins/summary`、`plugins/mood`、`plugins/demo` 与 `plugins/shadow` 以兼容既有配置与测试；`tests/fixtures/demo` 提供测试夹具。插件清单已同步刷新 `docs/plugin-manifest.json` 与 `docs/plugins.md`。

## 独立来源迁移与部署注意

- **独立来源迁移**：旧 JSON 导入的 `migrated_at` 不再阻止 SQLite 存量来源补齐。仅在写者取得锁且 `memory.migrate=true` 时，事务内设置独立标记 `cognition_origin_backfill_v1`；历史来源只授归档/召回，不开放自动学习。旧派生摘要已知来源不具备召回许可时拒绝其召回。
- **衍生权限失效**：SQLite origin 删除、ARCHIVE/RECALL/FACT 降级触发递归来源链失效，与源变更处于同一事务；搜索仍必须检查 origin，缓存使用 ACL epoch。真实 forget 路径同时清理相关检索索引。预先存在的派生摘要启动时一次性审计缺失/失效来源。失效派生数据为归档观察态，而非声称物理消除全部台账或备份。
- **严格迁移**：`--strict apply/verify` 检查缺失 origin、持久隔离项、当前源指纹和数量对账。重复迁移不能因为跳过同一指纹而绕过未处理的隔离项；对隔离源修正后重新执行，并复验。CLI 的来源导入在外部事务下进行，异常回滚。
- **学习调度**：新调度仅在明确启用的 SQLite 环境生效（`memory.v2_learning` 默认为 false）。真实到期会话批次、租约、模型消息适配器、提交参数一致；FACT 与 LEX 分离，统一摘要写入；群词库旧自动提取在该选项启用时关闭，新词条作为候选。模型忙/非法输出保留退避；正常路径、非空队列、私聊 FACT 的回归测试见 `tests/test_cognition_v2_integration.py`。生产启用学习前应先在测试群确认候选审核和成本。
- 保留 `mood`/`demo` 插件后的人格隔离测试；JSON 解析前限制嵌套深度；独立 DNS fixture 验证公网、内网和失败分支，不以生产 DNS 可达作为单测前提。

### 升级步骤

1. 先停旧服务、保留现役代码与依赖及整个数据目录的一致备份（含 SQLite 伴随 WAL 文件），在独立测试副本验证，不要直接覆盖正式库。
2. 使用与该人格实际配置相同的 `--config`：`python3 tools/memory_migrate_v2.py inspect --config <配置>`，再在已备份的副本运行 `apply --strict` 和 `verify --strict`。有隔离项先核对、修正来源或进行人工审核，严格失败不能忽略。
3. 在服务关闭或隔离配置条件下运行 `python3 -B tools/run_all_tests.py`、插件清单检查、敏感文件审计；再执行 `app.py --selftest`，并测试 OneBot 收发和真实模型。核对旧数据、计费、队列和手工删除后召回，才考虑受控测试群灰度。
4. 若新库数据与旧版本不兼容或回归失败，停止新版，保存故障副本，恢复升级前的完整备份及旧环境。不要用旧代码对升级中的库继续写入。
