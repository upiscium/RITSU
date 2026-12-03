# custom.ritsu — RITSU gateway connector

One connector for every MCP server published by RITSU (the user's home MCP gateway). It replaces the
per-server connectors (`custom.netbox`, `custom.obsidian-webdav`) once equivalence is verified (see
"Migration").

## Use

```text
python3 ~/workspace/custom-connectors/custom.ritsu/bin/client.py list-tools --server <name>
python3 ~/workspace/custom-connectors/custom.ritsu/bin/client.py call-tool --server <name> --name <tool> --arguments-file <json-file>
```

- `<name>`: `netbox` or `obsidian`. A new server is added in `SERVERS` / `ALLOWED_TOOLS` in `client.py`.
- Always read the schema from `list-tools --server <name>` before calling. One process = initialize,
  one request, exit. Arguments go through a JSON file, never on the command line.
- Initial scope is **read-only**: NetBox 12 tools, Obsidian 4 tools. Write tools are not allowed in
  `ALLOWED_TOOLS` and are not published by RITSU.

## Connection

- HTTPS (443) to a **host name** registered with the platform (fixed in `client.py`, `GATEWAY`). The name
  points at the shared TLS front on the tailnet, which forwards to the gateway. No IP literal, no plain
  HTTP, no other port (the platform substitutes the credential only for a registered HTTPS host name).
- Requests go through the runtime tailnet tunnel proxy (`HTTPS_PROXY` with port `3130`, CONNECT). The proxy
  value embeds a runtime credential: never print or log it. The certificate is verified normally.
- The endpoint is checked at start-up (scheme, host, port, no userinfo/query/fragment); redirects are refused;
  no automatic retry or replay; timeout 45 s.

## Token

- RITSU issues a token for this client (shown once, by the admin). It is registered once as a
  platform credential for the gateway host; the runtime substitutes it into requests to that host only.
  The value is never in this folder, in a file, in a command line, in logs or in this document.
- `client.py` gets the header value from `platform_bearer()` (wired to the platform helper; verified end to end for this path).
  `RITSU_TOKEN_FILE` (mode 0600, outside Git) exists only for development and tests.
- Rotation / recovery: re-register the credential with the new token. The client keeps no state.

## Two gates

1. RITSU: only tools the admin approved *and* allowed for this client are listed or callable.
2. `ALLOWED_TOOLS` in `client.py`: per server, fail-closed. A new tool must have its schema read and
   its exact name added before it can be called.

## Troubleshooting — RITSU side or upstream side?

| Symptom | Meaning | Where |
|---|---|---|
| `error: credential helper ...` / `token file ...` | credential not registered or not wired | this machine |
| `RITSU returned HTTP 401` | token revoked, expired or wrong | RITSU admin: reissue, re-register the credential |
| `RITSU returned HTTP 403` | host/origin not allowed, or plain HTTP where HTTPS is required | connection path / RITSU config |
| `RITSU returned HTTP 404` | server or endpoint not published | RITSU catalog |
| `RITSU refused the call (reason: ...)` | `unpublished` (not approved / not in the catalog), `denied` (client rule) | RITSU admin |
| `MCP request did not complete` | gateway or tunnel unreachable / timed out | network, tunnel approval, RITSU host |
| `MCP returned HTTP 5xx` | gateway or upstream failure | RITSU host (`status`), then the upstream stack |
| tool result text starting `Error: ... HTTP 401` (or similar) | the upstream's own backend credential failed (NetBox / WebDAV) | the upstream server's `.env`, not RITSU |

First check after any fix: `list-tools --server <name>` (harmless read).

## Migration (parallel)

Keep `custom.netbox` and `custom.obsidian-webdav` until, per server, `list-tools` through RITSU matches the
direct connector (tool count and names, title and outputSchema) and read operations return equal
results. Then retire the old endpoint and connector, and remove remaining references (old connector
folders, their CONNECTOR.md, `MEMORY.md` entries, design-memo references).
