# OpenBot Terminal Client

A terminal front-end for OpenBot: one interactive thread, in your shell, talking to
the same bots you talk to in the Electron UI. It reuses the **existing** OpenBot
REST + Server-Sent-Events API (`/api/v1/...`); it does not invent a new protocol.

Bare `openbot_cli` starts a server itself, opens one new thread, and drops you into
a REPL. `openbot_cli --server URL` attaches to a server that is already running
instead. Either way you get exactly one thread per invocation, and leaving the REPL
ends the session.

> **Name note:** the command is `openbot_cli`. The plain `openbot` command belongs to
> the repository-root launcher that starts the Electron desktop UI, and this package
> deliberately does not shadow it (see `backend/pyproject.toml`).

## Install

The client lives in the backend package. From the `backend/` directory:

```bash
uv pip install -e .        # or: pip install -e .
```

This installs the `openbot_cli` console script. Runtime deps: `httpx`, `click>=8.1`,
`uvicorn` (all already in the backend).

## Usage

### Owned mode — start everything

```bash
openbot_cli
```

- Starts an OpenBot server **inside this process** (the same ASGI app the Electron
  app serves: `openbot.main:create_app`), bound to an ephemeral port on `127.0.0.1`.
- Waits for `/api/v1/health` to answer, creates one new thread, opens the REPL.
- On exit the server is shut down and its port released. No orphan process is left
  behind.

Use `--port` if you want a fixed port instead of an ephemeral one:

```bash
openbot_cli --port 8000
```

### Attached mode — use a running server

```bash
openbot_cli --server http://127.0.0.1:8000
openbot_cli --server http://127.0.0.1:8000 --api-key "$OPENBOT_API_KEY"
```

- Probes the server's public `/api/v1/health` first, so a wrong URL or key fails
  immediately rather than half-way through a session.
- Creates one new thread and opens the REPL.
- **Never** starts or stops the server — exit leaves it running.
- `--port` is rejected here: it only applies to a server the CLI starts itself.

`--api-key` can be omitted when the server does not require one (`OPENBOT_API_KEY`
unset on the server side).

### In the REPL

| Input | Effect |
| --- | --- |
| any text | Sent to the thread. Bots reply visibly; `@handle` addresses a specific bot. |
| `/help` | Show the command list. |
| `/bots` | List the bots available on this server. |
| `/exit`, `/quit`, `exit`, `quit`, `Ctrl-D` | End the session (and stop an owned server). |
| `Ctrl-C` at the prompt | End the session. |
| `Ctrl-C` while a bot is replying | Stop watching that turn; the bot keeps working in the thread. |

Mentions and hand-offs are parsed **server-side**, exactly as in the UI, so
`@engineer ...` or a bot handing off to `@reviewer` behaves the same here.

When a bot stops to ask a question or request tool approval, the client prompts you
right there (`answer>` / `approve all? [y/N]`) and resumes the run — the terminal
equivalent of the UI's interrupt card.

## How the server is started and stopped

`openbot_cli/session.py` owns both modes.

*Owned mode:*

1. A listening socket is **pre-bound** on `127.0.0.1:<port>` (with `SO_REUSEADDR`), so
   the port is known before the server starts and a collision raises a plain `OSError`
   up front.
2. `OPENBOT_LISTEN_PORT` is set so the server's local `PUBLIC_URL` matches that port.
3. The ASGI app is built and run by `uvicorn.Server` on a **background daemon thread**,
   handed the pre-bound socket.
4. Startup polls `/api/v1/health` until it answers (30 s timeout); a failure closes
   the socket and raises instead of leaking a port.
5. On exit, `OwnedServer.stop()` closes the event bus first (an open SSE connection
   would otherwise prevent uvicorn's lifespan shutdown from draining), sets
   `should_exit`, joins the thread, then closes the socket.

*Attached mode:* nothing is started; `check_attached_server()` only probes `/health`.

## Turn model

A turn is: post your message, then follow `/api/v1/events?thread_id=...` until the
thread goes quiet (no open `queued`/`running`/`waiting_human` runs and no waiters).
The SSE stream is opened once per session, before the first message, so a run woken
by that message cannot start before the client is listening. If no bot picks the
message up within 20 s the prompt returns rather than hanging.

Two deliberate terminal-only differences from the UI: there is no inbox, so nothing
is "acked"; and a turn ends on quiescence rather than on an explicit acknowledgement.

## Testing

Unit tests mock the HTTP client with `httpx.MockTransport` and drive the session with
real local servers / fake seams — no external server required:

```bash
cd backend && uv run pytest tests/test_openbot_cli.py
```

## Credits / prior art

The run/transcript and session/resume model is inspired by
[harnlang.com sessions](https://harnlang.com/sessions.html) and the
[kodr](https://github.com/paulkohler/kodr) CLI run/scratchpad conventions.
Code is original; no third-party code is vendored.
