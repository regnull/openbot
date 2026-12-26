"""Thin HTTP/SSE client for the OpenBot REST API.

Everything here is a thin wrapper around endpoints the server already exposes
under ``/api/v1``; there is no bespoke client->server protocol. The interactive
session in :mod:`openbot_cli.repl` drives this client.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:8000"

# Event names the server publishes over the /events SSE stream. Discovering these
# in the bus publish sites (runtime/delivery.py, runtime/runner.py, runtime/actors.py)
# keeps this client from inventing its own vocabulary.
EVENT_MESSAGE_CREATED = "message.created"
EVENT_RUN_UPDATED = "run.updated"
EVENT_RUN_EVENT = "run.event"
EVENT_WAITERS_UPDATED = "waiters.updated"
EVENT_BOTS_UPDATED = "bots.updated"


class OpenBotClientError(RuntimeError):
    """Raised when the server returns a non-2xx status."""


class OpenBotClient:
    """Minimal client for the OpenBot ``/api/v1`` REST surface."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str | None = None,
        *,
        client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        if client is not None:
            self._client = client
            return
        headers = {"Accept": "application/json"}
        if api_key:
            headers["X-API-Key"] = api_key
        self._client = httpx.Client(
            base_url=self.base_url, headers=headers, timeout=timeout, follow_redirects=True
        )

    # -- low level ---------------------------------------------------------

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            # Transport failures (connection refused, timeouts, resets) never
            # produce a response, so normalise them into the client's one error
            # type; callers' ``except OpenBotClientError`` handling then really
            # does cover a dead server. The cause stays attached for diagnosis.
            raise OpenBotClientError(f"{method} {path} failed: {e}") from e
        if resp.status_code >= 400:
            raise OpenBotClientError(
                f"{method} {path} -> {resp.status_code}: {resp.text[:300]}"
            )
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    # -- health / connect --------------------------------------------------

    def ping(self) -> dict[str, Any]:
        """Probe the server. The /health route is on the public (unauthenticated) router."""
        return self._request("GET", "/api/v1/health")

    # -- threads -----------------------------------------------------------

    def list_threads(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/threads")

    def get_thread(self, thread_id: str, limit: int = 50) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/threads/{thread_id}", params={"limit": limit})

    def get_thread_usage(self, thread_id: str) -> dict[str, Any]:
        """Totals for the thread's odometer (all runs, not one model call)."""
        return self._request("GET", f"/api/v1/threads/{thread_id}/usage")

    def create_thread(
        self,
        title: str = "",
        handles: list[str] | None = None,
        default_bot: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title, "handles": handles or []}
        if default_bot:
            body["default_bot_handle"] = default_bot
        return self._request("POST", "/api/v1/threads", json=body)

    def send_message(
        self,
        thread_id: str,
        content: str,
        to: list[str] | None = None,
        sender: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"content": content, "to": to or []}
        if sender:
            body["from"] = sender
        return self._request("POST", f"/api/v1/threads/{thread_id}/messages", json=body)

    # -- bots / runs -------------------------------------------------------

    def list_bots(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/v1/bots")

    def list_runs(self, thread_id: str | None = None) -> list[dict[str, Any]]:
        params = {"thread_id": thread_id} if thread_id else {}
        return self._request("GET", "/api/v1/runs", params=params)

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/v1/runs/{run_id}")

    def resume_run(
        self,
        run_id: str,
        *,
        answer: str | None = None,
        decisions: list[str] | None = None,
        interrupt_id: str | None = None,
    ) -> dict[str, Any]:
        """Resume a run that stopped for a person (``waiting_human``).

        ``answer`` replies to a question interrupt; ``decisions`` approves or rejects
        a tool-approval interrupt, one entry per requested action.
        ``interrupt_id`` names the interrupt being answered, so the server refuses the
        answer if the run has moved on. Mirrors ``Api.resumeRun`` in the web UI.
        """
        body: dict[str, Any] = {}
        if answer is not None:
            body["answer"] = answer
        if decisions:
            body["decisions"] = decisions
        if interrupt_id:
            body["interrupt_id"] = interrupt_id
        return self._request("POST", f"/api/v1/runs/{run_id}/resume", json=body)

    # -- SSE ---------------------------------------------------------------

    def stream_events(self, thread_id: str | None = None) -> Iterator[dict[str, Any]]:
        """Yield parsed SSE payloads from ``/api/v1/events`` until disconnected.

        Each yielded item is ``{"event": <name>, **data}``. Use a ``break`` from
        the caller to stop streaming.
        """
        headers = {"Accept": "text/event-stream"}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        with self._client.stream(
            "GET",
            "/api/v1/events",
            params={"thread_id": thread_id} if thread_id else {},
            headers=headers,
            timeout=None,
        ) as resp:
            resp.raise_for_status()
            event = "message"
            for line in resp.iter_lines():
                if not line or line.startswith(":"):
                    continue  # comment / ping
                if line.startswith("event:"):
                    event = line[len("event:") :].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[len("data:") :].strip()
                try:
                    data = json.loads(data_str)
                except json.JSONDecodeError:
                    data = {"raw": data_str}
                if isinstance(data, dict):
                    data.setdefault("event", event)
                yield data
                event = "message"
