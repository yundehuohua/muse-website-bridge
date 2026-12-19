# Security Policy

## Credential Handling

The following files and environment variables are **live credentials** and must NEVER be committed to Git or shared publicly:

- VPS side: `OWNER_PASSWORD`, `BRIDGE_TOKEN`, `<data_dir>/initial-credentials.txt`, and the SQLite database under `MUSE_SERVER_DATA_DIR` (`relay.db`, which holds session signing secrets and chat history).
- Muse side: `$MUSE_WEB_DATA_DIR/session.json` (`bridge_token`), `owner.json`, `contacts.json`, `bind_state.json`, `standalone-burst.json`, `chatlog.jsonl`, and `media/`.

Always place runtime data directories **outside** the Git checkout (e.g. `/var/lib/muse-website-bridge` on VPS, `$HOME/muse-website-data` on Muse VM). On POSIX systems, the server and client attempt to set `0700` on data directories and `0600` on credential files, and warn on `stderr` if `chmod` fails.

## Default-Closed Access Control

1. **Owner-only by default**: The VPS web UI requires `OWNER_PASSWORD` login (`PBKDF2-HMAC-SHA256`, 200,000 iterations), and `PUBLIC_VISITOR_MODE` defaults to `0` (disabled).
2. **Double gate for visitors**: Enabling blog visitors requires opting in on **both** the VPS (`PUBLIC_VISITOR_MODE=1`) **and** the Muse client (`bridge.py allow-visitors on` -> `owner.json: allow_visitors=true`). Visitors are isolated to their own session IDs, rate-limited per IP, tagged with `sender_role: "visitor"`, and cannot read owner sessions, media, or admin endpoints.
3. **Allowlist enforcement in code**: Unknown senders are dropped during `bridge.py poll` and recorded in `unknown_senders.json` for approval only from Muse's main chat — never from inside the web chat itself.
4. **Transport & Web hardening**:
   - Always terminate HTTPS via Nginx or Caddy on your Oracle VPS; bind `relay_server.py` strictly to `127.0.0.1:8765`.
   - Owner cookies use `HttpOnly; SameSite=Lax` (+ `Secure` under HTTPS) with HMAC-SHA256 signatures, generation-counter revocation (invalidated immediately on password rotation or logout), and CSRF verification (`X-CSRF-Token`).
   - Owner login and `/api/web/admin/*` endpoints are strictly **same-origin only**; cross-origin blog embeds (`ALLOWED_ORIGINS`, wildcard `*` forbidden) can only use visitor chat and short-lived single-use SSE tickets (`/api/web/sse-ticket`), never reusable tokens in URLs. Note: if you mount the bridge on the **same origin** as your blog (e.g. `https://yourblog.com/muse/`), it shares that origin's JavaScript trust boundary — deploy on a dedicated subdomain (`https://muse.yourblog.com`) if your blog loads third-party scripts!
   - Uploaded SVG/HTML/JS files are always served with `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff` to prevent stored XSS. Visitor file uploads are disabled by default (`VISITOR_ALLOW_UPLOADS=0`).
   - Markdown output in the web UI escapes all HTML first and only permits `http://` / `https://` links.
   - Inbound media downloads verify SHA-256 checksums and stay locked to the configured `server_url` origin to prevent SSRF.

## Reporting a Vulnerability

Please open a private security advisory on GitHub or contact the repository maintainer directly rather than posting exploit details in a public issue.
