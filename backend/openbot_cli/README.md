# OpenBot Terminal Client

A terminal front-end for OpenBot: one interactive thread, in your shell, talking to
the same bots you talk to in the Electron UI. It reuses the **existing** OpenBot
REST + Server-Sent-Events API (`/api/v1/...`); it does not invent a new protocol.

Bare `openbot_cli` starts a server itself, opens one new thread, and drops you into
an interactive session. `openbot_cli --server URL` attaches to a server that is
already running instead. Either way you get exactly one thread per invocation, and
leaving the session ends it.

> **Name note:** the command is `openbot_cli`. The plain `openbot` command belongs to
> the repository-root launcher that starts the Electron desktop UI, and this package
> deliberately does not shadow it (see `backend/pyproject.toml`).

## Install

The client lives in the backend package. From the `backend/` directory:

```bash
uv pip install -e .        # or: pip install -e .
```

This installs the `openbot_cli` console script. Runtime deps: `httpx`, `click>=8.1`,
`uvicorn` (all already in the backend), plus `prompt-toolkit` for the interactive TUI
(see [The interactive TUI](#the-interactive-tui)).

## Usage

### The interactive TUI

When stdin and stdout are a terminal, the session runs a managed full-screen TUI
(`prompt_toolkit`). Its layout mirrors the useful structure of the Electron thread
screen and keeps the important context on screen instead of scrolling it away:

- **a persistent header** — the thread title, participants/default bot, working
  directory, and live usage counters (calls, tokens in/out, cost). A title change is
  picked up from the server; usage is `—` until the first real fetch and shows real
  zeroes afterwards.
- **a scrollable Markdown transcript** — headings, bold/italic/strikethrough, lists,
  block quotes, links, inline code and fenced code blocks are rendered for the
  terminal width. Bot replies stream live under a `▌ @handle` header, tool calls appear
  as compact `✓`/`✗` rows paired with their results, and a final message that matches a
  streamed reply replaces it rather than duplicating it. PageUp/PageDown, Ctrl-Home
  and Ctrl-End scroll back through history; the transcript follows new output again
  once you return to the bottom.
- **an editable composer** — arrow keys, Home/End, word motions, and Up/Down for input
  history persisted to `~/.openbot_cli_history`. Enter submits; Ctrl-D on a non-empty
  composer keeps its normal delete-character meaning, and on an empty composer at a
  prompt it ends the session.
- **an always-visible activity/connection footer** — the current state (`ready`,
  `sending`, `waiting`, `interrupted`, approval, disconnected), the thread id, and the
  key bindings. A dropped event stream is re-opened and the header, transcript and
  usage are re-hydrated on reconnect; open runs are re-adopted from thread detail, so a
  reply that continues after the reconnect still belongs to its bot.
- **a startup splash** — the screen is cleared and one of **eight ASCII arts** is drawn
  once, chosen **at random per launch**, then the session appears immediately (no extra
  keypress). The arts live in `openbot_cli/splash.py` (`SPLASH_ART`), stored verbatim as
  supplied; replace or add to that tuple to change the pool. The arts vary in width, so
  the gate is **per-art**: an art is drawn only when the terminal is at least as wide as
  its widest line. When the chosen art does not fit — or the width cannot be read — a
  one-line `OPENBOT` banner is drawn instead, so nothing wraps or garbles. Turn the
  splash off with `--no-splash` or `OPENBOT_CLI_SPLASH=0`. It exists only in the TUI: the
  plain path below never clears the screen or emits an escape sequence.

The TUI is one managed full-screen application, not a prompt that scrolls away; the
server lifecycle, the REST/SSE protocol and the turn model below are unchanged. The
older inline renderer remains as the `TuiUI(rich=False)` compatibility path and for
focused unit tests. Plain output is a different renderer again and never imports the
managed UI.

### Plain output — pipes, CI, and `--plain`

The TUI is an addition, never a replacement. When **stdin or stdout is not a
terminal** — piped, redirected to a file, run under CI, or driven by another program
— the client automatically falls back to the original line-oriented output, so
scripting and logging keep working:

```bash
openbot_cli < commands.txt > session.log     # plain line output
```

The fallback is also forced by `--plain`, or by `OPENBOT_CLI_PLAIN=1` in the
environment (handy if a terminal's escape handling misbehaves):

```bash
openbot_cli --plain
OPENBOT_CLI_PLAIN=1 openbot_cli
```

In plain mode the transcript is exactly what earlier versions printed
(`[you] …`, `[timestamp] sender:` + body), with no escape sequences. The splash is
**TUI-only**: the plain path implements `splash()` as a no-op, so piped output is
byte-for-byte what it was before the splash existed.

The splash is on by default in the TUI. `--no-splash`, or `OPENBOT_CLI_SPLASH=0` in the
environment, keeps the TUI but skips the art (only the literal `0` disables it; any other
value, or unset, leaves it on):

```bash
openbot_cli --no-splash
OPENBOT_CLI_SPLASH=0 openbot_cli
```

Attaching to a server (`--server`) splashes the same way: the splash is a property of the
local renderer, not of the server the session talks to.

When the fallback is the *expected* one — `--plain`, `OPENBOT_CLI_PLAIN=1`, or both
streams not a terminal — it stays silent, so scripts and logs are unaffected. But a
downgrade that was **not** asked for is never invisible: if only one of stdin/stdout is
a terminal (e.g. stdout piped while stdin is still the keyboard), or `prompt_toolkit` is
missing or fails to start, one line naming the reason goes to **stderr** before the
session continues in plain mode:

```bash
openbot_cli 2> session.err     # e.g. openbot_cli: rich UI disabled: stdout is not a terminal ...
```

### Owned mode — start everything

```bash
openbot_cli
```

- Starts an OpenBot server **inside this process** (the same ASGI app the Electron
  app serves: `openbot.main:create_app`), bound to an ephemeral port on `127.0.0.1`.
- Runs from the directory of the nearest `.env` (searched upwards from where you are), so
  the relative paths in it mean the same database and workspace the desktop app uses.
- Refuses to start when another OpenBot server has that SQLite database open: a second one
  would interrupt its running bots. Use `--server` to attach to it.
- Waits for `/api/v1/health` to answer, creates one new thread, opens the REPL.
- On exit the server is shut down and its port released. No orphan process is left
  behind.

Use `--port` if you want a fixed port instead of an ephemeral one:

```bash
openbot_cli --port 8000
```

#### The server's log goes to a file, not the terminal

A server this command starts logs **only** to a file, so its startup warnings and every
later line never land in the middle of your session. The startup banner names the file:

```
Started a local OpenBot server at http://127.0.0.1:53124
Server log: /path/to/.openbot/logs/openbot.log
```

The file is the server's own `LOG_FILE` — `<state dir>/logs/openbot.log` beside the SQLite
database by default, so a CLI-owned server shares one log with the rest of the install
rather than inventing a second one. Override it with `--log-file PATH` or
`OPENBOT_CLI_LOG_FILE`; `--log-file` wins over the variable, and both win over the server's
configured path. Relative paths are resolved against the directory the CLI settles into.

If the file cannot be opened (a permission problem, a missing directory that cannot be
created, a read-only mount) the server still starts: one line goes to stderr, and the
banner simply omits the `Server log:` line:

```
openbot_cli: could not write the server log ([Errno 13] Permission denied: '...'); it will stay on the terminal
```

Attached mode is untouched by all of this: nothing is started, and `--log-file` is rejected
with `--server` because there is no server of ours whose log it could name.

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

### In the session

| Input | Effect |
| --- | --- |
| any text | Sent to the thread. Bots reply visibly; `@handle` addresses a specific bot. |
| `/help` | Show the command list. |
| `/bots` | List the bots available on this server. |
| `/exit`, `/quit`, `exit`, `quit`, `Ctrl-D` | End the session (and stop an owned server). |
| `PageUp` / `PageDown` | Scroll back through the transcript, or return toward the newest output. |
| `Ctrl-Home` / `Ctrl-End` | Jump to the oldest visible transcript row / back to the live tail. |
| `Ctrl-C` at the prompt | End the session. |
| `Ctrl-C` while a bot is replying | Stop watching that turn; the bot keeps working in the thread. The next prompt is unaffected. |
| `Ctrl-D` | Readline delete: with text in the composer it removes the character under the cursor, or the one before it when the cursor is at the end of the line (the normal state right after typing). With an empty composer it ends the session at a prompt; while a turn is running it does nothing (the key is not queued, so it cannot end the next prompt). |

Mentions and hand-offs are parsed **server-side**, exactly as in the UI, so
`@engineer ...` or a bot handing off to `@reviewer` behaves the same here.

When a bot stops to ask a question or request tool approval, the client prompts you
right there (`answer>` / `approve all? [y/N]`) and resumes the run — the terminal
equivalent of the UI's interrupt card.

## How the server is started and stopped

`openbot_cli/session.py` owns both modes.

*Owned mode:*

0. `preflight_owned_server()` runs first and refuses to start for configurations that
   cannot work (see Troubleshooting) — before any socket is bound. The `sqlite3` check is
   scoped to a SQLite `database_url`; a Postgres deployment never opens the SQLite store,
   so it is not held back by this machine's interpreter.
1. A listening socket is **pre-bound** on `127.0.0.1:<port>` (with `SO_REUSEADDR`), so
   the port is known before the server starts and a collision raises a plain `OSError`
   up front.
2. `OPENBOT_LISTEN_PORT` is set so the server's local `PUBLIC_URL` matches that port.
3. The ASGI app is built and run by `uvicorn.Server` on a **background daemon thread**,
   handed the pre-bound socket. The app is wrapped so a failure inside its lifespan is
   captured verbatim.
4. Startup polls `/api/v1/health` until it answers (30 s timeout). A failure closes the
   socket and raises with the **real exception** — the captured lifespan traceback and
   the URL that never answered — rather than a bare timeout.
5. On exit, `OwnedServer.stop()` closes the event bus first (an open SSE connection
   would otherwise prevent uvicorn's lifespan shutdown from draining), sets
   `should_exit`, joins the thread, then closes the socket.

*Attached mode:* nothing is started; `check_attached_server()` only probes `/health`.

### Server logging in owned mode

Left alone, the server's logging floods the terminal: `create_app` installs a console
handler, and uvicorn's default config adds a stderr handler for `uvicorn` plus a stdout one
for `uvicorn.access`, so startup warnings and every HTTP access line interleave with the
REPL. `start_owned_server` moves all of it into a file:

- `resolve_log_file()` picks the destination: the explicit path, else `OPENBOT_CLI_LOG_FILE`,
  else the server's own `Settings().log_file` (the same `<state dir>/logs/openbot.log` the
  app's file sink already writes), else `~/.openbot/logs/openbot.log` when the settings
  cannot be read at all. Delegating to `Settings` keeps one log per install instead of a
  second convention nobody looks for.
- The path is **probed** first (`open_log_file`), so an unopenable file becomes one line on
  stderr while the server still starts — not a traceback out of a logging call later.
- `redirect_server_logging()` reuses the app's file handler when it already writes to that
  path, otherwise creates one, detaches every other handler from the `openbot`/`uvicorn`
  loggers, and turns `propagate` off. `uvicorn.Config(log_config=None)` stops uvicorn from
  installing its own stderr/stdout handlers. The result is returned as a
  `ServerLogRedirect`, which `OwnedServer.stop()` calls to put every logger back: the
  surgery is process-global, so leaving it in place would reconfigure logging for a later
  session or an embedding application.

## Troubleshooting

### "this Python's sqlite3 module was built without loadable-extension support"

**Applies to SQLite deployments.** OpenBot defaults to SQLite; with `DATABASE_URL`
pointing at Postgres the check is skipped entirely, because the SQLite store — the only
thing that loads `sqlite-vec` — is never opened there.

**Symptom.** Bare `openbot_cli` refuses to start (owned mode only) with:

```
Error: this Python's sqlite3 module was built without loadable-extension support, which
OpenBot's vector memory store (sqlite-vec) requires.
```

Before this check existed, the same broken install failed *inside* the server's startup
and the CLI only reported a health timeout — `the OpenBot server did not answer
http://127.0.0.1:<port>/api/v1/health within 30s` — which pointed at the network instead
of the interpreter. If you are on an older build you may still see that message; the real
cause is printed above it in the server's log:

```
langgraph/store/sqlite/aio.py:191 → await self.conn.enable_load_extension(True)
AttributeError: 'sqlite3.Connection' object has no attribute 'enable_load_extension'
```

**Cause.** OpenBot's semantic memory uses LangGraph's SQLite store, which loads the
bundled `sqlite-vec` extension whenever an embedding model is configured. Loading
extensions requires the `sqlite3` module to be built with
`--enable-loadable-sqlite-extensions`. CPython does **not** enable this by default, and
pyenv and the python.org macOS installers in particular ship without it, so
`sqlite3.Connection.enable_load_extension` does not exist at all.

**Fix.** Rebuild the interpreter with the flag, then reinstall dependencies:

```bash
brew install sqlite openssl
PYTHON_CONFIGURE_OPTS="--enable-loadable-sqlite-extensions --with-openssl=$(brew --prefix openssl)" \
LDFLAGS="-L$(brew --prefix sqlite)/lib" \
CPPFLAGS="-I$(brew --prefix sqlite)/include" \
pyenv install <your-python-version>

cd backend && uv pip install -e .   # or: pip install -e .
```

Use `$(brew --prefix …)` rather than a literal `/opt/homebrew` or `/usr/local`: a
hard-coded path is the usual reason the rebuild silently does not help.

**Verify.** This must print nothing:

```bash
python -c "import sqlite3; sqlite3.connect(':memory:').enable_load_extension(True)"
```

**Is there a way around it?** On SQLite, the vector store is only opened when an
embedding model is configured — `embedding_model` empty, or set to a provider with no key
configured, means `embeddings()` returns `None` and the store is opened without an index.
The CLI deliberately does **not** fall back to that automatically: it would silently
degrade memory search to recency-only, and `embedding_model` can be set from the database
(the setup wizard writes it there), so the value is not reliably known before startup.
Fix the interpreter instead. (Postgres deployments are unaffected: `sqlite-vec` is only
loaded by the SQLite store.)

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
cd backend && uv run pytest tests/test_openbot_cli.py tests/test_openbot_cli_ui.py
```

`tests/test_openbot_cli_ui.py` guards the presentation layer: that a non-terminal
stdin/stdout selects the plain renderer, that `--plain` / `OPENBOT_CLI_PLAIN=1` force
it, and that the TUI renders and reads input as expected. Those tests drive a real
`prompt_toolkit` `PromptSession` through a pipe input, so they exercise the library
rather than a stub.

The splash has its own tests there too: the pool holds eight non-empty arts, each stored
verbatim (the arts are perfect rectangles, so a trimmed trailing space or a re-wrap fails
a test rather than reaching a user), every art is reachable through `pick` (driven by an
injected RNG pinned to each index), `pick` is deterministic under a seeded `Random`, the
splash is drawn in rich mode and absent in plain mode, `--no-splash` / `OPENBOT_CLI_SPLASH=0`
suppress it, and an art wider than the terminal degrades to the one-line banner instead of
wrapping.

## Credits / prior art

The run/transcript and session/resume model is inspired by
[harnlang.com sessions](https://harnlang.com/sessions.html) and the
[kodr](https://github.com/paulkohler/kodr) CLI run/scratchpad conventions.
Code is original; no third-party code is vendored.
