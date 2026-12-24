# 安装与首次运行

服务器部署、systemd 和维护流程见[部署说明](deployment.md)。

需要 Python 3.10+。接入真实消息需要使用者自行配置 OneBot v11 实现及模型服务。

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements.txt
mkdir -p data
cp examples/config.example.json data/config.json
```

1. 从 [模板](../examples/persona.template.md.example) 创建自己的 Markdown 卡片，填写唯一 ID、名称和描述。也可使用自备 JSON 或 Character Card v2 卡片。
2. 将卡片保存为 `data/my-card.md` 并将配置中的 `persona.card` 设为 `my-card.md`。此路径相对于配置文件目录。
3. 要处理消息，配置 `onebot.api`、`onebot.self_id`、出站令牌及上报令牌，再开启 `onebot.receive`。在 OneBot 端使用相同的上报令牌。填入 `persona.owner` 和允许响应的群。
4. 填入模型服务地址和模型名。环境变量与外部密钥文件见[配置](configuration.md)。
5. 从仓库根目录执行 `python3 -B app.py --config data/config.json`。可使用 `--selftest` 检查启动就绪性。

缺失或无效人格卡会在加载插件前退出，状态码为 2。仅查看 CLI 帮助可执行 `python3 -B app.py --help`。

使用 B 站视频自动摘要时，另按 [B 站视频自动摘要](bili.md) 安装 `requirements-bili.txt` 并在配置中启用 `bili`。
