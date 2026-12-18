# Security Policy

## Network & Access Model

- **Tailscale-only binding & allowlist**: TailSendBox binds only to the host's Tailscale IPv4 address and `127.0.0.1`, and rejects requests from any IP outside `100.64.0.0/10`, `127.0.0.0/8`, and `::1` with HTTP `403`.
- **Tailnet Trust Model & Optional Auth Token**: By default (`"auth_token": ""`), any device on your Tailnet can access the Web UI and queued downloads. On shared Tailnets, set a strong, high-entropy `"auth_token"` in `config.json` (there is no built-in brute-force rate limiter). The Web UI uses cookies/Bearer headers rather than embedding tokens in URLs.
- **No external CDN requests**: The Web UI is completely self-contained and makes zero outbound network calls.
- **Browser sessions** use an HttpOnly, SameSite=Strict cookie bound to the client IP and Host for up to eight hours. Restarting the service invalidates sessions. Query tokens and legacy raw token cookies are ignored. Cookies are shared across ports on a host, so only use trusted hosts and restrict access to the intended devices.
- **Path & Data Exposure Guards**: Uploaded and inbox filenames are sanitized (`safe_filename`), `/api/files` omits local filesystem paths (`file_path`), task file deletion is strictly limited to `outbox_dir` and `upload_dir`, and request URLs are omitted from server access logs.
- **Upload Limits**: Raw streaming uploads (`POST /api/upload?name=...`) stream directly to disk in 256 KB chunks up to `max_upload_mb`. Legacy `multipart/form-data` uploads are capped at 64 MB.

## Reporting a Vulnerability

Please open a private security advisory on GitHub or contact the repository maintainer before disclosing any vulnerability publicly.
