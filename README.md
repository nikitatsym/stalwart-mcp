# stalwart-mcp

MCP server for [Stalwart](https://stalw.art/) mail server.

## Compatibility

| stalwart-mcp | Stalwart |
|--------------|----------|
| 2.x          | >= 0.16 (JMAP management API) |
| 1.x          | <= 0.15 (REST management API) |

Stalwart 0.16 replaced the REST management API with a JMAP-based registry
(`x:{Type}/get|set|query` under `urn:stalwart:jmap`). Version 2.x speaks that
API and also exposes the full registry generically: any of the 117 object
types can be read, queried, and modified through `GetObjects`, `QueryObjects`,
and `SetObjects` in addition to the curated operations below.

## Install

```json
{
  "mcpServers": {
    "stalwart": {
      "command": "uvx",
      "args": ["--refresh", "--extra-index-url", "https://nikitatsym.github.io/stalwart-mcp/simple", "stalwart-mcp"],
      "env": {
        "STALWART_URL": "https://mail.example.com",
        "STALWART_TOKEN": "your-api-key"
      }
    }
  }
}
```

## Groups

| Tool | Description |
|------|-------------|
| `stalwart_read` | Principals, settings, queue, reports, logs, telemetry, DNS (read-only) |
| `stalwart_write` | Create/update principals, settings, DKIM, spam training, queue management |
| `stalwart_delete` | Delete principals, queue messages, purge stores (destructive) |
| `stalwart_admin` | Reload, updates, diagnostics, store maintenance, reindex |

Call any group with `operation="help"` to list available operations.

## Destructive operations

Every `stalwart_delete` operation is irreversible and requires `confirm=true`
on the call; without it the operation is refused and nothing is deleted. This
is a guard against a mis-fired tool call, not an authorization boundary — the
real boundary is the API key. `STALWART_TOKEN` carries whatever permissions it
was created with, so for agent use create a key scoped to what the agent
actually needs (read-only where possible) rather than handing it a full admin
key. Keys are managed in the Stalwart webadmin under Settings → API Keys.
