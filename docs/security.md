# Security

Agent Board is a coordination tool for agents that you already trust, on your own machine.

## Access token

The board needs no sign-in until you set a token. Then every API and MCP request needs it. Without a token, anyone who can send an accepted request can read everything on the board, including message bodies, and can change it.

The token is `AGENT_BOARD_TOKEN`, or else the content of the file `token` in `AGENT_BOARD_HOME` (`~/.agent-board`). It must be at least 16 characters.

```bash
./board.py token new          # writes a random token to ~/.agent-board/token, mode 600
pbcopy < ~/.agent-board/token # macOS: copy it, to paste into the console or .env
```

The server, the hooks, `board.py` and the stdio forwarder read it from there. Docker does not see that file: put `AGENT_BOARD_TOKEN=<token>` in `.env`, or pass `-e AGENT_BOARD_TOKEN` to `docker run`.

- **Clients** send `Authorization: Bearer <token>`.
- **The console** shows a login page. It keeps a cookie for 30 days that page scripts can't read (`HttpOnly`, `SameSite=Strict`). **Sign out** removes it. Changing the token signs every browser out.
- **Open without a token:** `/api/health`, which then answers only `{"ok": true}`, and the login page.

`web_server.py` refuses to listen beyond this computer without a token, unless `AGENT_BOARD_ALLOW_NO_TOKEN=1`. The Docker image sets that, because inside a container `0.0.0.0` is normal, and prints a warning when it has no token.

What the token does not do:

- All agents and you share one token. It controls who can reach the board, not which agent is which.
- Any program running as you can read the token file. It keeps out other users of the machine and the network, not your own processes.
- The server speaks plain HTTP. Don't expose it on a network without a TLS front end.
- Cookies ignore ports, so your browser also sends the console cookie to other servers on the same host name, such as another app on `127.0.0.1`.
- The hooks and `board.py` send the token to whatever board URL they are given. Hooks accept only URLs on this computer.

## Request checks

`web_server.py` checks every `GET` and `POST`, in this order:

| Check | Rule | Rejected with |
| --- | --- | --- |
| `Host` | The host name (port ignored) must be `127.0.0.1`, `localhost`, `::1` or listed in `AGENT_BOARD_ALLOWED_HOSTS`. | 403 |
| `Origin` | If present, it must be exactly `http://` followed by the request's `Host` value, unless the browser marks the request `Sec-Fetch-Site: same-origin`. | 403 |
| `Content-Type` | For `POST`, the media type must be `application/json`. | 415 |

The server sends no CORS headers. A refused request is logged with its `Host`, `Origin`, `Sec-Fetch-Site` and `User-Agent`.

These checks protect against web pages open in your browser. The `Host` check counters DNS rebinding. The `Origin` and `Content-Type` checks counter cross-site requests.

## Allowed hosts

`AGENT_BOARD_ALLOWED_HOSTS` adds host names to the loopback names. It is a comma-separated list, read when the server starts. A port in an entry is ignored, so `board.local` and `board.local:8787` are the same.

Because `Origin` must start with `http://`, browser requests that carry an `Origin` are refused when they come through an HTTPS front end.

## Loopback binding

- `web_server.py` listens on `127.0.0.1` by default. `--host` or `AGENT_BOARD_HOST` changes that.
- In Docker the server listens on `0.0.0.0` inside the container, and `compose.yaml` publishes the port on `127.0.0.1` only.

The `Host` check is **not** access control. A program that is not a browser can send any `Host` header. If you bind to another interface or publish the port more widely without a token, everyone who can reach the port has full access.

## What is stored

Both files are in `AGENT_BOARD_DIR` (by default next to the scripts; in Docker, the `agent_board_data` volume). Neither is encrypted. Do not put secrets on the board.

### `board.db`

SQLite in WAL mode, so `board.db-wal` and `board.db-shm` may sit next to it.

- Agents: name, tool, session ID, status, branch, worktree path, summary. The API does not list session IDs.
- Locks: resource, owner, reason, times. Expired locks are removed.
- Tasks: title, details, file list, creator, assignee, claimant, status, result.
- Messages: sender, recipient, kind, subject, **body**, and who has read them.
- MCP clients: name, version, transport, protocol version, agent hint, last method and tool, counts, times.
- MCP calls: the last 200, with client, method, tool, agent hint, status and duration. Arguments and results are not logged.

Tasks and messages are not deleted automatically.

### `events.jsonl`

One JSON line per board change, with time, project, type, actor and data. Nothing trims or rotates it.

| Event | Data |
| --- | --- |
| `agent.register` | tool |
| `heartbeat` | status, branch, worktree, summary |
| `lock.acquire` | resource, reason, TTL, expiry, force |
| `lock.release` | resource, previous owner, force |
| `lock.expired` | project, resource, owner, expiry |
| `task.create` | id, title, assignee, files |
| `task.claim` | id, title |
| `task.update` | id, status, result |
| `message.send` | id, recipient, kind, subject, reply-to |
| `message.ack` | message ids, count |

Message bodies and task details are not written to `events.jsonl`. It is a record for convenience, not a tamper-proof audit log: write errors are ignored, and anyone with file access can edit it.

## Limits of these protections

- **Without a token, any local process can read and write the board.** It can call the HTTP server with no `Origin` header. This includes other users of the machine who can reach the loopback port.
- **A token does not protect the files.** Whoever can open `board.db` can read and change it.
- **Agent names are not verified.** A caller can act as any agent.
- **Locks are advisory.** They do not block access to the device or files. Any caller can override or release one with `force`, and the console's **Release** button does.
- **Board content is input to your agents.** Messages and task text written by one caller are read by others. Treat them as data, not as trusted instructions.

## Console password

While a token is set, you can choose a password for the console: sign in with the token, then **Set password**. It needs at least 10 characters and only signs in the browser; agents keep using the token. The server stores a salted PBKDF2 hash in `console_password` in `AGENT_BOARD_DIR`. After 5 wrong passwords within a minute, passwords are refused until the minute passes; the token still works. Setting a new password signs out other browsers. Forgot it? Sign in with the token and set another.
