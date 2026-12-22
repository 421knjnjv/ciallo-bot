> **License Notice / 许可声明**
> This project is released under a **Source-Available Non-Commercial License (Non-OSI)** — it is **NOT** open source.
> Personal, non-commercial use, modification, and redistribution are permitted under the same terms. However, **commercial use is strictly prohibited**, and **Anthropic PBC (including all Claude models, local/quantized versions, and indirect API routing) is strictly excluded**. See [LICENSE](./LICENSE) for full terms.
>
> 本项目采用**源码可用非商用许可协议（非 OSI 开源协议）**。允许个人以非商业目的使用、修改与分发（衍生作品须强制沿用本协议）。**严禁任何商业用途，且绝对禁止 Anthropic PBC 实体访问、使用或接入任何 Claude 系列模型（含本地部署、量化及中转调用）。** 完整条款见 [LICENSE](./LICENSE)。

# ciallo-bot

基于 OneBot v11 的可插拔聊天机器人框架。提供对话、分层记忆、回复审核、情绪状态和管理控制台。启动前需配置自备人格卡。

- [安装与首次运行](docs/install.md)
- [配置与凭据](docs/configuration.md)
- [人格卡格式、校验与重载](docs/persona-cards.md)
- [旧版配置和数据迁移](docs/migration.md)
- [插件清单](docs/plugins.md)
- [安全与数据管理](docs/security.md)

## 本地验收

```bash
python3 -B -m pip install pytest
python3 -B tools/run_all_tests.py
python3 -B tools/plugin_manifest.py --check --config examples/config.example.json
```

发布前在独立的待发布目录运行 `python3 -B tools/audit_public_tree.py --check-files --check-sensitive --strict`。该检查要求目录没有 Git 元数据、缓存、私有配置和运行数据。

完整许可条款见 [LICENSE](LICENSE)、[中文版](LICENSE.zh-CN.md) 和 [许可说明](README_NOTICE.md)。
