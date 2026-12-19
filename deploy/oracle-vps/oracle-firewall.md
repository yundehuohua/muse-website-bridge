# 甲骨文云（Oracle Cloud VPS）部署排坑指南

甲骨文云免费实例（ARM64 Ampere A1 / AMD Micro）有两个常见网络坑，部署博客桥接时建议逐项检查：

## 1. 两层防火墙都要放行 80 / 443

甲骨文云不仅有 **云控制台安全列表（VCN Security List）**，Ubuntu 镜像里还预装了默认 `REJECT` 的 **系统 iptables 规则**（只开 `ufw` 有时不生效！）：

1. **Oracle Cloud 控制台**：
   - 进入 `Networking -> Virtual Cloud Networks -> 你的 VCN -> Security Lists -> Default Security List`
   - 添加 Ingress Rules：
     - Source CIDR `0.0.0.0/0`，TCP 目标端口 `80`
     - Source CIDR `0.0.0.0/0`，TCP 目标端口 `443`
   - **不要**把 `8765` 端口直接暴露到公网！保持 `127.0.0.1:8765`，只通过 Nginx/Caddy 走 HTTPS 443。
2. **VPS 系统内放行**：
   ```bash
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
   sudo netfilter-persistent save
   ```

## 2. 如果博客套了 Cloudflare（小黄云）

- Cloudflare 免费版对单个 HTTP 请求有约 100 秒超时限制：
  - 本项目的 Muse 长轮询单次最多 hold **25~30 秒**，完全在 Cloudflare 100 秒限制内，稳定无报错。
  - 本项目的 SSE (`/api/web/events`) 每 **15 秒**发一次 `: keepalive` 心跳，浏览器 `EventSource` 在偶发断连后也会自动重连。
- 若使用子域名 `muse.yourblog.com`，建议在 Nginx/Caddy 配置 `proxy_buffering off` / `flush_interval -1`，确保 SSE 不被反代缓冲。

## 3. ARM64（Ampere A1）兼容性

服务端和客户端均使用 **纯 Python 3.10+ 标准库 + SQLite WAL**，无需编译 C 扩展、无需安装 Node.js 依赖，在甲骨文 ARM64 与 AMD64 上均开箱即用，常驻内存约 20~35 MB。
