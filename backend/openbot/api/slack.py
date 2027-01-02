"""Slack channel Events API endpoint (webhook transport only).

Socket Mode (the default transport) needs no inbound endpoint at all; this
webhook is for deployments that prefer Slack's Events API. Bot responses are
delivered asynchronously via the SlackDeliveryListener either way.

``slack_transport`` and ``slack_signing_secret`` are runtime tunables (see
runtime/app_settings.py), so the gate below is evaluated PER REQUEST from the
current settings — the router is (and must be) mounted unconditionally. A
router mounted only for the webhook transport would either ignore a later
transport change or need a restart to pick it up.

The endpoint cannot sit behind the API-key guard (Slack does not send our
header), so it authenticates every request itself:

* transport other than ``webhook`` — the endpoint does not exist here: reject
  with 404. Chosen over 403 because Socket Mode means there is no such ingress,
  so we neither disclose that an Events endpoint is available to probe nor
  imply any success. Nothing is created or mutated.
* ``webhook`` without a signing secret — refuse every request with 503 (fail
  closed). We cannot validate the signature, and we must never fall back to
  processing unsigned payloads. The misconfiguration is surfaced at startup
  (see main.start_background) and on ``GET /status``.
* otherwise — the ``X-Slack-Signature`` over the raw body is mandatory (403),
  including for the ``url_verification`` challenge.
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from openbot.api.deps import get_services
from openbot.channels.slack import (
    deliver_to_slack,
    parse_slack_event,
    process_slack_message,
    validate_slack_signature,
)
from openbot.services import Services

log = logging.getLogger(__name__)

router = APIRouter(prefix="/channels/slack", tags=["slack"])


@router.post("/events")
async def slack_events(request: Request, services: Services = Depends(get_services)):
    """Handle incoming Slack Events API payloads (webhook transport only).

    Flow:
        0. Gate on the current settings: socket_mode is not a webhook transport
           (404); webhook without a signing secret fails closed (503).
        1. Validate the Slack request signature (mandatory in webhook mode).
        2. Answer url_verification challenges.
        3. For commands (/new, /start, /help): process synchronously and post the
           response immediately.
        4. For regular messages: post to the thread and return 200. The bot response
           is generated asynchronously and delivered by SlackDeliveryListener.
    """
    settings = services.settings

    # Read live settings, not a value captured when the router was created: both
    # keys are runtime tunables, so the gate has to follow them per request.
    if settings.slack_transport != "webhook":
        # Socket Mode does not use the Events API. A POST here is either a
        # misdirected probe or an attack; either way there is no endpoint, so
        # answer 404 and touch nothing (no actor, thread or message is created).
        log.warning(
            "Rejected POST /channels/slack/events: transport is %r, not 'webhook'",
            settings.slack_transport,
        )
        raise HTTPException(404, "Slack Events webhook is disabled for this transport")

    secret = settings.slack_signing_secret
    if not secret:
        # Fail closed: without a signing secret we cannot tell a genuine Slack
        # request from a forgery, so refuse rather than process unsigned events.
        log.warning(
            "Rejected POST /channels/slack/events: webhook transport without "
            "SLACK_SIGNING_SECRET (set it, or switch to socket_mode)"
        )
        raise HTTPException(503, "Slack webhook transport requires a signing secret")

    body = await request.body()
    signature = request.headers.get("X-Slack-Signature", "")
    timestamp = request.headers.get("X-Slack-Request-Timestamp", "")
    if not validate_slack_signature(secret, timestamp, body, signature):
        raise HTTPException(403, "Invalid Slack request signature")

    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid JSON")

    if payload.get("type") == "url_verification":
        return {"challenge": payload.get("challenge", "")}

    # Slack retries unacknowledged events; app-level dedup is out of scope for v1.
    if payload.get("type") != "event_callback":
        return Response(status_code=200)

    event = parse_slack_event(payload.get("event") or {})
    if event is None:
        return Response(status_code=200)
    # Only the original post starts a run (see channels/slack.py): an edited or
    # replied-to message is re-announced with ts != event_ts.
    raw = payload.get("event") or {}
    if raw.get("ts") != raw.get("event_ts"):
        return Response(status_code=200)

    session_factory = services.session_factory

    # Process the event — returns a response text for commands, None for messages
    async with session_factory() as session:
        response_text = await process_slack_message(services, session, event)
        await session.commit()

    # Commands produce an immediate response; regular messages have None here
    if response_text and event.channel_id:
        await deliver_to_slack(services, event.channel_id, response_text)

    return Response(status_code=200)


@router.get("/status")
async def slack_status(services: Services = Depends(get_services)):
    """Get Slack channel status.

    ``events_endpoint`` reports the state of the public Events webhook so a
    misconfiguration (webhook transport with no signing secret) is visible here
    rather than only in the logs: "disabled" (socket_mode), "misconfigured"
    (webhook, no secret — every request is refused), or "enabled".
    """
    settings = services.settings
    if settings.slack_transport != "webhook":
        events_endpoint = "disabled"
    elif settings.slack_signing_secret:
        events_endpoint = "enabled"
    else:
        events_endpoint = "misconfigured"
    return {
        "configured": settings.slack_bot_token is not None,
        "transport": settings.slack_transport,
        "socket_mode": settings.slack_app_token is not None,
        "signing_secret": settings.slack_signing_secret is not None,
        "events_endpoint": events_endpoint,
        "socket_running": getattr(services, "_slack_socket", None) is not None
            and getattr(services._slack_socket, "_running", False),
    }
