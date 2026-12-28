# MCP setup

Agent Board speaks MCP over HTTP and over stdio. Both offer the same [tools](tools.md). Read [security](security.md) before you expose the server: it needs no sign-in until you set a [token](security.md#access-token).

The code needs Python 3 and only the standard library. It imports `fcntl`, so it runs on Unix-like systems.

## HTTP

Start the server with Docker:

```bash
docker compose up -d --build
```

or directly:

```bash
python3 web_server.py
```

`web_server.py` accepts `--host`, `--port` and `--board-dir`, which override the environment variables below.

The MCP endpoint is:

```
http://127.0.0.1:8787/mcp
```

What the endpoint does:

- Takes one JSON-RPC 2.0 object per `POST`, with `Content-Type: application/json` and a body of at most 1 MiB. Batch arrays are rejected with status 400.
- Answers with a JSON body. There is no SSE stream, and `GET /mcp` returns 404.
- Answers a message without an `id` (a notification) with status 202 and no body.
- Handles `initialize`, `ping`, `tools/list` and `tools/call`.
- Supports protocol versions `2025-03-26` and `2024-11-05`. A request for any other version gets `2025-03-26`.

Check that it answers:

```bash
curl -s http://127.0.0.1:8787/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

### Request headers

| Header | Effect |
| --- | --- |
| `Authorization` | `Bearer <token>`. Needed when the server has a [token](security.md#access-token). Add it to your MCP client's HTTP headers. |
| `X-MCP-Project` | Default project for this request. `?project=<name>` does the same; the header wins. |
| `X-MCP-Client` | Client name shown in the console. Without it, the first part of `User-Agent` is used. On `initialize`, `clientInfo.name` wins. |
| `X-MCP-Transport` | `stdio` marks the client as stdio in the console. The forwarder sets it. |

## Stdio

`mcp_server.py` reads one JSON-RPC message per line from stdin. Add it to your MCP client:

```json
{
  "mcpServers": {
    "agent-board": {
      "command": "python3",
      "args": ["/absolute/path/to/agent-board/mcp_server.py"],
      "env": {
        "AGENT_BOARD_URL": "http://127.0.0.1:8787",
        "AGENT_BOARD_PROJECT": "my-repo"
      }
    }
  }
}
```

It has two modes:

- **Forwarding** (`AGENT_BOARD_URL` set): each line is sent to `<AGENT_BOARD_URL>/mcp`. The server owns the database. If a request fails, the forwarder writes the error to stderr and answers with JSON-RPC error `-32000`. A line that is not JSON is answered with `-32700`. Notifications get no reply.
- **Direct** (`AGENT_BOARD_URL` unset): it opens `board.db` in `AGENT_BOARD_DIR` itself. No server is needed.

### Which database you are using

The Docker setup keeps its database in the volume `agent_board_data`. Direct mode and `board.py` use a local `board.db`, by default next to the scripts. These are **separate boards**. To share the Docker board, use HTTP or the forwarding mode. `board.py` cannot connect to a server.

## Project scoping

Agents, locks, tasks, messages, events and MCP clients belong to a project. The first of these that is set wins:

1. The `project` argument of a tool call.
2. The `X-MCP-Project` header, then `?project=`. The forwarder sends its own `AGENT_BOARD_PROJECT` as this header.
3. `AGENT_BOARD_PROJECT` of the process that owns the database.
4. `default`.

Project names are 1-120 characters from `a-z A-Z 0-9 . _ : / @ + -`.

`all` is a query value for `board_status`, `list_tasks`, `check_inbox`, `ack_messages` and `wait_for_message`. Writing to it (`register_agent`, `heartbeat`, `lock_resource`, `release_resource`, `create_task`, `send_message`) is an error, also when it comes from `AGENT_BOARD_PROJECT`.

Locks on devices (`emulator-*`, `android:*`, `device:*`) always go to the project `global`, so two repositories cannot lock the same one. Use `global` by convention for anything else that several repositories share.

## Environment variables

| Variable | Read by | Default | Purpose |
| --- | --- | --- | --- |
| `AGENT_BOARD_DIR` | `web_server.py`, `mcp_server.py` (direct mode), `board.py` | the directory of the scripts | Directory for `board.db` and `events.jsonl`. Created if missing. |
| `AGENT_BOARD_PROJECT` | `web_server.py`, `mcp_server.py`, `board.py` | `default` | Default project. An invalid name stops the program that opens the database. |
| `AGENT_BOARD_HOST` | `web_server.py` | `127.0.0.1` | Listen address. `--host` overrides it. |
| `AGENT_BOARD_PORT` | `web_server.py` | `8787` | Listen port. `--port` overrides it. |
| `AGENT_BOARD_ALLOWED_HOSTS` | `web_server.py` | empty | Extra host names accepted in the `Host` header, comma-separated. Ports are ignored. See [security](security.md#allowed-hosts). |
| `AGENT_BOARD_STDIO_SCRIPT` | `web_server.py` | `mcp_server.py` next to `web_server.py` | Script path shown in the console's stdio snippet. It changes nothing else. |
| `AGENT_BOARD_URL` | `mcp_server.py` | empty (direct mode) | Server base URL, without `/mcp`. |
| `AGENT_BOARD_TOKEN` | server, `board.py`, `mcp_server.py` (forwarding mode), hooks | the file `token` in `AGENT_BOARD_HOME`, else none | [Access token](security.md#access-token), at least 16 characters. |
| `AGENT_BOARD_HOME` | server, `board.py`, `mcp_server.py`, hooks | `~/.agent-board` | Directory of the `token` file and the hooks' state. |
| `AGENT_BOARD_ALLOW_NO_TOKEN` | `web_server.py` | empty (the image sets `1`) | `1` lets the server listen beyond this computer without a token. |
| `AGENT_BOARD_AGENT` | the [hooks](handoffs.md#agent-names) | a generated name | Agent name for the session you start with it. |
| `AGENT_BOARD_CLIENT` | `mcp_server.py` (forwarding mode) | `stdio-forwarder` | Client name sent until `initialize` supplies `clientInfo.name`. |

### In Docker

The image and `compose.yaml` set these:

| Variable | Value in the container |
| --- | --- |
| `AGENT_BOARD_DIR` | `/data` |
| `AGENT_BOARD_HOST` | `0.0.0.0` (published on the host at `127.0.0.1:8787` only) |
| `AGENT_BOARD_PORT` | `8787` |
| `AGENT_BOARD_PROJECT` | from your shell or `.env`, else `default` |
| `AGENT_BOARD_ALLOWED_HOSTS` | from your shell or `.env`, else empty |
| `AGENT_BOARD_TOKEN` | from your shell or `.env`, else empty |
| `AGENT_BOARD_ALLOW_NO_TOKEN` | `1` |
| `AGENT_BOARD_STDIO_SCRIPT` | from your shell or `.env`, else `/app/mcp_server.py` |

Docker Compose reads `.env`. The Python scripts do not.
