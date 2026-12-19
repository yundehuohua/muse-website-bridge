# muse-website-bridge

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md)

**把 Muse（Meta 个人 AI 助理）接到你的个人博客上使用** — 专为部署在**甲骨文云（Oracle Cloud VPS）**或任意 Linux VPS 上的个人博客设计，架构参考并致敬 [wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)。

- **零第三方依赖**：服务端与 Muse 客户端全部基于 **Python 3.10+ 标准库 + SQLite WAL**，甲骨文 ARM64（Ampere A1）与 AMD64 均开箱即用，常驻内存 ~25 MB。
- **双前端开箱即用**：自带独立全页聊天端（支持 Markdown 排版与代码块一键复制、引用回复、图片/文件上传、深浅主题、后台配对码管理）+ **1 行 `<script>` 博客悬浮挂件**（Shadow DOM 样式隔离，适配 Hexo / Hugo / WordPress / Halo / Astro / Typecho / 静态 HTML，自动附带当前文章标题与路径上下文，划选文字按需勾选）。
- **生产级可靠投递**：完整继承 `wechat-ilink-muse-bridge` 的实战机制 — 两段式长轮询 + 提交（at-least-once 绝不静默丢消息）、原子租约认领（`claim`/`renew`/`finish`）、幂等发送账本（防重复 + 防 `--key` 误发守卫）、断线续传 + SHA-256 媒体校验、Warm Worker 免冷启动守候、Hybrid 常驻轮询 + Hook 分工、统一维护分发器。
- **默认安全关闭**：默认仅主人登录可用（PBKDF2 密码 + HttpOnly 签名 Cookie + CSRF 校验）；也支持**双向 opt-in 开启博客公开访客对话**（服务端与 Muse 端均需显式放行，访客会话严格隔离、限流、强制打标 `sender_role: "visitor"`）。
- **永久主动推送**：不依赖微信 24 小时过期的 `context_token`，Muse 随时可以向你的博客聊天端主动推送提醒、图片或文件。

---

## 整体架构

```
个人博客页面（1 行 widget.js 悬浮挂件 / 独立聊天页 /muse）
        │  HTTPS（REST + SSE 实时流，每 15s 保活心跳）
        ▼
甲骨文 VPS：server/relay_server.py（127.0.0.1:8765，Nginx / Caddy 反代）
        │  HTTPS 出站长轮询（Bearer Token，服务端 hold ≤30s，有消息秒唤醒）
        ▼
Muse VM：bridge.py + examples/muse-hook/（或独立 daemon.py）
        │  原子落盘 pending 队列 -> claim 租约 -> Muse Worker
        ▼
回复 / 主动推送 / 正在输入状态 / 图片与文件（SHA-256 校验）
```

> **为什么采用 Muse 主动出站长轮询？**  
> Muse 运行在云端沙盒 VM 内，没有公网入站端口；而你的博客跑在拥有公网 IP / 域名的甲骨文 VPS 上。由 VPS 提供轻量中继 + 网页界面，Muse 主动出站长轮询拉取，无需内网穿透，也不怕 Cloudflare 100 秒超时限制。

---

## 快速部署（三步完成）

### 第一步：在甲骨文 VPS 上启动中继服务端

#### 方式 A：Docker Compose（推荐）

```bash
git clone https://github.com/yundehuohua/muse-website-bridge.git
cd muse-website-bridge/deploy/oracle-vps

# 设置你的主人登录密码（至少 6 位）
export OWNER_PASSWORD='换成一个强密码'
# 如果博客和桥接服务用不同子域（如 blog.example.com 嵌入 muse.example.com），填写博客源：
export ALLOWED_ORIGINS='https://yourblog.com'

docker compose up -d
```

#### 方式 B：直接裸机 Python 3.10+ + systemd（免装 Docker）

```bash
sudo git clone https://github.com/yundehuohua/muse-website-bridge.git /opt/muse-website-bridge
sudo mkdir -p /var/lib/muse-website-bridge
sudo chown -R $USER:$USER /var/lib/muse-website-bridge

# 写入配置（权限 600）
sudo tee /etc/muse-website-bridge.env >/dev/null <<'EOF'
OWNER_PASSWORD=换成一个强密码
ALLOWED_ORIGINS=https://yourblog.com
# 若挂载到现有博客子路径 https://yourblog.com/muse/，取消下行注释：
# BASE_PATH=/muse
EOF
sudo chmod 600 /etc/muse-website-bridge.env

sudo cp /opt/muse-website-bridge/deploy/oracle-vps/muse-web-server.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now muse-web-server
```

#### 配置 HTTPS 反代与甲骨文防火墙

- **Nginx 示例**（支持独立子域名 `muse.yourblog.com` 或子路径 `yourblog.com/muse/`）：见 [`deploy/oracle-vps/nginx.conf.example`](deploy/oracle-vps/nginx.conf.example)（已写好 SSE 必需的 `proxy_buffering off` 与长轮询超时）。
- **Caddy 示例**（5 行自动申请 HTTPS 证书）：见 [`deploy/oracle-vps/Caddyfile.example`](deploy/oracle-vps/Caddyfile.example)。
- **甲骨文云防火墙排坑指南**（VCN 安全列表 + Ubuntu `iptables` + Cloudflare 小黄云）：见 [`deploy/oracle-vps/oracle-firewall.md`](deploy/oracle-vps/oracle-firewall.md)。

部署完成后，在浏览器打开 `https://muse.yourblog.com`（或 `https://yourblog.com/muse/`），用 `OWNER_PASSWORD` 登录，点击左下角 **`⚙ 桥接设置` -> `生成配对码`**（10 分钟内有效、单次使用）。

---

### 第二步：在 Muse 里一句话完成接入

直接把下面这句话发给你的 Muse（替换成你的域名和刚生成的配对码）：

```
帮我用 muse-website-bridge 把我的个人博客接入你：https://github.com/yundehuohua/muse-website-bridge
我的中继地址是 https://muse.yourblog.com，一次性配对码是 PAIR-XXXX-XXXX
```

Muse 会按照仓库根目录的 [`AGENTS.md`](AGENTS.md) 自动完成配对、环境预检、Hook 安装与定时维护配置；当它提示 `BIND_WAITING` 时，你在博客聊天页发一条任意消息即可完成主人绑定。

---

### 第三步：把悬浮挂件嵌入你的个人博客（1 行代码）

在你的博客主题模板（Hexo / Hugo / WordPress / Halo / Astro / Typecho / Ghost / 任意 HTML）的 `</body>` 前插入一行：

```html
<!-- 独立子域名部署 -->
<script src="https://muse.yourblog.com/widget.js" data-server="https://muse.yourblog.com" defer></script>

<!-- 或子路径部署 -->
<script src="https://yourblog.com/muse/widget.js" data-server="https://yourblog.com/muse" defer></script>
```

挂件采用 **Shadow DOM 封装**，不会污染博客样式，也不会被博客 CSS 破坏；打开挂件聊天时可一键勾选 **「附带当前页上下文」**，Muse 会自动看到你正在浏览的文章标题、URL 与划选段落！

---

## 可选功能：向博客读者开放访客对话

为了保护个人 Muse 的隐私，公开访客模式采用**双开关默认关闭**：

1. **VPS 端**：在网页后台 `⚙ 桥接设置` 中勾选「开启博客公开访客对话」（可设置可选访客邀请码），或设置环境变量 `PUBLIC_VISITOR_MODE=1`。
2. **Muse 端**：仅在 Muse 私人主聊天里运行（永远不能由网页访客触发）：
   ```bash
   python3 bridge.py allow-visitors on
   ```

开启后：
- 每位访客拥有独立隔离的 `session_id`，按 IP 限流，无法读取主人会话、媒体或管理接口。
- 传给 Muse 的每条消息都带有显式 `sender_role: "visitor"` 标记，`AGENTS.md` 约定 Muse 对访客严格不泄露私人记忆与本地文件，只作为博客公开助理交流。

---

## 独立模式（不依赖 Muse 运行时也能玩）

如果你只想在服务器或本地先测试，或者接任意 OpenAI 兼容大模型（OpenAI / DeepSeek / 通义 / Ollama）：

```bash
python3 bridge.py pair https://muse.yourblog.com <PAIR_CODE>
python3 bridge.py bind --timeout 600

# 回声测试模式（连发多条会自动合并成一条回复）
python3 daemon.py --echo

# 大模型模式
LLM_API_KEY=sk-... LLM_BASE_URL=https://api.openai.com/v1 LLM_MODEL=gpt-4o-mini python3 daemon.py --llm
```

---

## CLI 速查表

### VPS 服务端 (`python3 -m server`)

> 注意：管理命令必须指向运行中的服务端数据目录（找不到 `relay.db` 时会明确报错退出，避免误建空库）。

```bash
# Docker 部署执行管理命令：
docker compose exec muse-web-server python3 -m server pair-code
docker compose exec muse-web-server python3 -m server status
docker compose exec -T muse-web-server python3 -m server set-password - <<< '新密码'

# systemd 裸机部署执行管理命令（在仓库目录执行）：
sudo -u ubuntu python3 -m server --data-dir /var/lib/muse-website-bridge pair-code
sudo -u ubuntu python3 -m server --data-dir /var/lib/muse-website-bridge status
sudo -u ubuntu python3 -m server --data-dir /var/lib/muse-website-bridge rotate-token
sudo -u ubuntu python3 -m server --data-dir /var/lib/muse-website-bridge prune-orphans
```

### Muse 客户端 (`python3 bridge.py`)

```bash
python3 bridge.py pair <url> <pair_code>               # 配对并写入 session.json (0600)
python3 bridge.py init <url> <bridge_token>            # 用已有 token 初始化
python3 bridge.py bind [--timeout 600]                 # 开启 10 分钟主人绑定窗口
python3 bridge.py poll                                 # 两段式长轮询（不推进游标）
python3 bridge.py commit                               # 从 stdin 提交游标与去重 ID
python3 bridge.py send <uid> <sid> - --key <id>        # 幂等发送回复（正文走 stdin）
python3 bridge.py retry-send <key>                     # 用已落盘的精确正文安全重发失败消息
python3 bridge.py proactive <uid> - [--session <sid>]  # 主动推送文本（永不过期）
python3 bridge.py send-image <uid> <sid> <path>        # 回复图片（SHA-256 校验）
python3 bridge.py send-file <uid> <sid> <path>         # 回复文件
python3 bridge.py proactive-image <uid> <path>         # 主动推送图片
python3 bridge.py proactive-file <uid> <path>          # 主动推送文件
python3 bridge.py typing <uid> <start|stop>            # 推送“正在输入”状态
python3 bridge.py fetch-media                          # 断点续传 + SHA-256 下载待处理媒体
python3 bridge.py allow-visitors <on|off>              # 开关博客访客放行
python3 bridge.py approve-sender <uid>                 # 审批待批名单中的发信人
python3 bridge.py daemon                               # Hybrid 常驻轮询模式
python3 bridge.py health [--offline]                   # 全链路健康检查（退出码 0/1/2）
python3 bridge.py smoke-test [--no-send]               # 端到端冒烟自检
python3 bridge.py preflight                            # 运行环境预检
python3 bridge.py stats                                # 纯本地统计快照
python3 bridge.py watchdog [--max-age-mins 30]         # Hook 存活看门狗
python3 bridge.py prune-media [--dry-run]              # 清理过期媒体（默认 30 天 / 500MB）
python3 bridge.py rotate-chatlog                       # 按月归档对话日志
```

---

## 仓库结构

```text
muse-website-bridge/
├── server/                     # 甲骨文 VPS 中继服务端 + 前端页面 + 博客悬浮挂件
│   ├── relay_server.py         #   纯标准库 HTTP / SSE / 长轮询服务
│   ├── storage.py              #   SQLite WAL 持久化、PBKDF2、幂等与媒体存储
│   └── static/                 #   全页聊天 UI (index.html/app.js/style.css) + Shadow DOM widget.js
├── bridge.py                   # Muse 端纯标准库桥接客户端（含 Hybrid daemon 与租约管理）
├── daemon.py                   # 独立示例驱动（--echo / --llm + 连发合并）
├── examples/muse-hook/         # 生产级 Muse Hook 套件（watch / warm-wait / dispatch / keeper / watchdog）
├── deploy/oracle-vps/          # 甲骨文云 Dockerfile、Compose、systemd、Nginx、Caddy 与防火墙指南
├── docs/PROTOCOL.md            # 完整架构与 HTTP 协议契约
├── AGENTS.md                   # Muse 一句话自助部署与 Worker 契约
├── SECURITY.md                 # 安全模型与凭证保护说明
└── tests/                      # 服务端、客户端与联调自动化测试套件
```

## 致谢

本项目在两段式轮询提交、发送幂等账本、防误发守卫、Warm Worker 守候、Hybrid 分工以及 Muse Hook 契约设计上大量参考了 [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)，特此致谢。

## License

[MIT](LICENSE)
