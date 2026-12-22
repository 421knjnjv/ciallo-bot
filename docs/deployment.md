# 服务器部署与维护

本仓库不附带针对具体环境的一键部署脚本。请自行使用 **dsh（DeepSeek Harness）或其他具备代码和终端能力的 agent harness** 进行部署、维护、调试。这里指操作者在服务器侧使用的 harness，示例配置可继续保持机器人内的 `dsh.enabled` 关闭。

1. 把仓库路径和 `docs/` 交给 harness，先让它阅读[安装](install.md)、[配置](configuration.md)、[人格卡](persona-cards.md)和[安全](security.md)。
2. 准备服务器、独立服务账号、Python 虚拟环境和依赖。配置人格卡、OneBot、模型及凭据来源，在私有环境注入凭据。
3. 在干净的源码树运行下文的测试和审计。用部署配置做启动自检，再交给 systemd 启动。
4. 查看应用日志和服务状态，验证测试会话收发。维护时沿用下文的备份、升级和回滚流程。

## 推荐环境

- 优先选择 Debian 或 Ubuntu，使用 Python 3.10+。接入远程模型服务时，建议从 2 vCPU、4 GB RAM 起步，4 vCPU、4 GB RAM 更稳妥。使用持久化磁盘保存 `data/`，按日志、安全备份和数据库增长预留空间。
- 自行准备支持 HTTP API 和 HTTP 事件上报的 OneBot v11 实现。同机部署时使用回环地址。跨主机时优先使用固定内网地址或稳定的私网名称并限制对端访问。机器人与 OneBot 无需固定公网地址，如需固定公网入口，将其分配给受控反向代理。
- 控制台仅监听本机。远程操作通过 SSH 转发，或通过启用 TLS、限制访问来源的反向代理，保留控制台自身认证。禁止将控制台或 OneBot 端口直接暴露到公网。

## 安装与首次启动

1. 创建独立的非 root 服务账号，为其准备仓库和可写的持久化数据目录。从仓库根目录以服务账号运行以下命令。复制配置仅用于首次安装。

   ```bash
   umask 077
   python3 -m venv .venv
   . .venv/bin/activate
   python3 -m pip install -r requirements.txt
   mkdir -p data
   cp examples/config.example.json data/config.json
   ```

2. 按[人格卡说明](persona-cards.md)准备卡片，例如保存为 `data/my-card.md`，将 `persona.card` 设为 `my-card.md`。填写 `persona.owner` 和允许接话的 `persona.groups`。
3. 配置 `onebot.api`、`onebot.self_id`、监听地址和端口。让 OneBot 把事件 POST 到该监听地址，使用与机器人侧相同的上报令牌作为 HTTP Bearer 凭据，再开启 `onebot.receive`。出站 API 令牌按 OneBot 实现配置。模型设置填写服务的聊天补全端点 `llm.api` 和模型名 `llm.model`。
4. `onebot.token_env`、`onebot.receive_token_env`、`llm.key_env` 可分别填写环境变量名 `BOT_ONEBOT_API_TOKEN`、`BOT_ONEBOT_RECEIVE_TOKEN`、`BOT_LLM_KEY`。如启用口令控制台，`console.password_env` 可填写 `BOT_CONSOLE_PASSWORD`，并设置 `console.enabled`、`console.auth` 和 `console.host`。凭据实际值只放在受保护的环境或外部文件内。文件配置及其他认证模式见[配置说明](configuration.md)。
5. 在已注入相应凭据的服务账号终端自检并前台启动。自检会加载插件和打开已启用的监听端口，请在服务未启动时运行，或使用数据目录和端口都独立的测试配置。自检通过后，再用测试会话验证真实收发。

   ```bash
   python3 -B app.py --config data/config.json --selftest
   python3 -B app.py --config data/config.json
   ```

发布前的检查从尚未放入运行数据、凭据和虚拟环境的干净源码树执行。使用该树之外已装好 `requirements.txt` 和 `pytest` 的环境。

```bash
python3 -B tools/run_all_tests.py
python3 -B tools/plugin_manifest.py --check --config examples/config.example.json
python3 -B tools/audit_public_tree.py --check-files --check-sensitive --strict
```

## systemd 服务

将示例保存为 `/etc/systemd/system/ciallo-bot.service`，替换全部占位符。`<BOT_DIR>` 和 `<CONFIG_PATH>` 为绝对路径，后者通常指向部署目录下的 `data/config.json`。运行配置中的相对 `app.data_dir` 从 `WorkingDirectory` 解析。环境文件放在仓库外，由系统管理员维护，仅允许必要的读取权限。每行用 `变量名=值` 提供上文实际选择的环境变量。如果全部使用外部凭据文件，可以移除 `EnvironmentFile`，并确保服务账号能读取所配置的文件。

```ini
[Unit]
Description=ciallo-bot
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=<BOT_USER>
WorkingDirectory=<BOT_DIR>
EnvironmentFile=/etc/ciallo-bot/ciallo-bot.env
ExecStart=<BOT_DIR>/.venv/bin/python3 -B <BOT_DIR>/app.py --config <CONFIG_PATH>
Restart=always
RestartSec=5
UMask=0077
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

前台验证完成后停止前台实例，再由有权限的操作者执行以下命令。

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ciallo-bot.service
sudo systemctl status ciallo-bot.service
sudo journalctl -u ciallo-bot.service -n 100
```

## 日志、健康检查与备份

- 通过 `journalctl -u ciallo-bot.service -f` 跟踪服务日志，应用轮转日志在 `app.log_file` 指定的位置，按示例为 `data/logs/app.log`。通过 `systemctl is-active ciallo-bot.service` 检查进程，启用控制台时登录后可查询同源的 `/api/health` 并查看 `ready`、`fully_ready` 和降级原因。另用授权测试群验证 OneBot 和模型的端到端收发。
- 定期停服务后备份完整 `data/`，包括配置、人格卡、记忆、回复评审、状态和日志。有自定义外部存储路径时同时备份对应文件。停机复制可保留 SQLite 数据库及伴随文件的一致性。保留文件属主和权限，限制备份访问并验证恢复。外部凭据按原有密钥管理方式另行保护。

## 升级与回滚

1. 记录当前发布版本或提交、Python 版本及已安装的依赖版本。先在隔离目录检出拟升级版本，创建新虚拟环境，按新版 `requirements.txt` 安装依赖并执行测试。比较配置变化，按[迁移说明](migration.md)核对数据兼容性。依赖更新也走同一验证流程，保留可用的旧版本及其环境。
2. 停止服务并完成升级前备份。切换到已验证的代码、依赖和配置。先自检，再启动服务，检查日志、健康状态和测试会话。若 unit 定义有变动，先运行 `systemctl daemon-reload`。
3. 如需回滚，先停服务并单独备份升级后的状态以供排查。切回旧代码、虚拟环境和匹配的配置。若新版写入的数据与旧版不兼容或兼容性未知，恢复升级前的一致备份，并确认升级后产生的数据将从运行实例中移除。重新启动后复查健康和收发。

## 常见故障

| 现象 | 排查 |
| --- | --- |
| 缺失或无效人格卡，退出码 2 | 查看启动输出中的错误码。核对 `persona.card` 相对配置文件的位置，或 `persona.cards_dir` 与 `persona.active` 的文件名、ID 和格式。 |
| OneBot 未连接或收不到消息 | 分别核对出站 API 和入站 HTTP 上报的地址、端口、监听状态、账号 ID 与对应令牌，确认已开启 `onebot.receive`。收到了事件却不接话时，核对群名单和群模式。 |
| 凭据缺失 | 核对 systemd 环境文件、变量名和非空值，或所选文件路径及服务账号读取权限。单独在交互式终端设置的变量不会自动传给服务。 |
| 控制台不可达 | 核对 `console.enabled`、绑定和端口、已配置的认证凭据，以及代理或 SSH 转发路径。先从服务器本机确认监听状态。 |

凭据不得提交到仓库。保持最小权限，限制服务账号、环境文件、日志和备份的访问权限，禁止把 `data/` 放入公开目录或通过代理提供静态访问。参见[安全与数据管理](security.md)。
