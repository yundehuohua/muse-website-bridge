# muse-website-bridge

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md)

**Bridge Muse (Meta's personal AI assistant) to your personal blog hosted on an Oracle Cloud VPS (or any Linux VPS).**  
Inspired by [gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge), rebuilt for a self-hosted web chat portal and drop-in blog floating widget with zero third-party dependencies.

## Highlights

- **Zero external dependencies**: Pure Python 3.10+ stdlib on both VPS (`server/`, with built-in SQLite WAL) and Muse VM (`bridge.py`, with atomic JSON state files). Runs smoothly on Oracle Cloud Free Tier ARM64 (Ampere A1) and AMD64 (~25 MB RAM).
- **Full Web Chat Portal + 1-line Blog Widget**: Includes a responsive dark/light Markdown chat UI (with code block copy buttons, quote replies, and media uploads) plus a Shadow-DOM floating widget (`/widget.js`) that drops into Hexo, Hugo, WordPress, Halo, Astro, Typecho, Ghost, or static HTML and optionally attaches clean article context (`origin + pathname`, `title`, and opt-in selected text).
- **Production-grade delivery semantics**: Outbound HTTPS long-polling (no inbound port needed on Muse VM), two-phase `poll` + `commit`, atomic lease claiming (`claim`/`renew`/`finish`), idempotent send ledger with `--` flag guard, HTTP Range media download with SHA-256 verification, warm worker wait, hybrid daemon + Muse hook mode, and unified maintenance dispatcher.
- **Secure by default**: Owner-only by default (`OWNER_PASSWORD` PBKDF2 + signed `HttpOnly` cookie + CSRF token). Public blog visitor chat is double opt-in (`PUBLIC_VISITOR_MODE=1` on VPS **and** `bridge.py allow-visitors on` on Muse), with per-IP rate limiting, strict session isolation, and explicit `sender_role: "visitor"` tagging.
- **Non-expiring proactive push**: Muse can push messages, images, and files to your blog chat anytime.

## Quick Start

### 1. Run the Relay Server on Your Oracle VPS

```bash
git clone https://github.com/yundehuohua/muse-website-bridge.git
cd muse-website-bridge/deploy/oracle-vps
export OWNER_PASSWORD='choose-a-strong-password'
export ALLOWED_ORIGINS='https://yourblog.com'
docker compose up -d
```

Place Nginx (`deploy/oracle-vps/nginx.conf.example`) or Caddy (`deploy/oracle-vps/Caddyfile.example`) in front of `127.0.0.1:8765`, open TCP 80/443 in Oracle Cloud VCN + `iptables` (see `deploy/oracle-vps/oracle-firewall.md`), log into the web UI, and click **Settings -> Generate Pair Code**.

### 2. Connect Muse (One Message)

Send this to your Muse:

```text
Connect my personal blog to you using https://github.com/yundehuohua/muse-website-bridge
Server URL: https://muse.yourblog.com, one-time pair code: PAIR-XXXX-XXXX
```

Muse follows [`AGENTS.md`](AGENTS.md) to pair, run `bind`, and wire up `examples/muse-hook/`.

### 3. Embed the Widget into Your Blog

```html
<script src="https://muse.yourblog.com/widget.js" data-server="https://muse.yourblog.com" defer></script>
```

## Running Tests

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
```

## License

[MIT](LICENSE)
