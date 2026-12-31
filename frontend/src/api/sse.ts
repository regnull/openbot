import { useEffect, useRef } from "react";
import { BASE, getApiKey } from "./client";
import type { BusEvent } from "./types";

const EVENTS = ["message.created", "run.updated", "run.event", "inbox.updated", "bots.updated", "waiters.updated", "thread.updated", "scheduled.updated", "todos.updated"];
const CLOSED = 2;         // EventSource.CLOSED
const RETRY_MS = 3_000;

/**
 * Open one bus subscription. Returns the unsubscribe function.
 *
 * EventSource reconnects on its own after a dropped connection, but gives up for good on an error
 * response, which is what a proxy in front of a restarting backend answers. This opens a new one then.
 *
 * `onReconnect` fires on every `onopen` *after* the first one:
 * events published while the socket was down are never replayed, so a caller holding state
 * derived from those events has to refetch at that point or it silently drifts out of date.
 *
 * Framework-free (and with an injectable EventSource) so the first-open-is-not-a-reconnect rule is
 * testable without a DOM.
 */
export function subscribeBusEvents(
  url: string,
  onEvent: (e: BusEvent) => void,
  onReconnect?: () => void,
  open: (u: string) => EventSource = (u) => new EventSource(u),
): () => void {
  let es: EventSource;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let opened = false;
  const handler = (ev: MessageEvent) => { try { onEvent(JSON.parse(ev.data)); } catch { /* ignore */ } };
  const connect = () => {
    es = open(url);
    es.onopen = () => {
      if (opened) onReconnect?.();
      opened = true;
    };
    es.onerror = () => { if (es.readyState === CLOSED) retry = setTimeout(connect, RETRY_MS); };
    EVENTS.forEach((n) => es.addEventListener(n, handler as EventListener));
  };
  connect();
  return () => { clearTimeout(retry); es.close(); };
}

export function useBusEvents(
  threadId: string | null,
  onEvent: (e: BusEvent) => void,
  onReconnect?: () => void,
) {
  const cb = useRef(onEvent);
  const reconnected = useRef(onReconnect);
  useEffect(() => {
    cb.current = onEvent;
    reconnected.current = onReconnect;
  });
  useEffect(() => {
    const connect = () => {
      const params = new URLSearchParams();
      if (threadId) params.set("thread_id", threadId);
      const key = getApiKey();
      if (key) params.set("api_key", key);
      return subscribeBusEvents(`${BASE}/events?${params}`, (e) => cb.current(e), () => reconnected.current?.());
    };
    let close = connect();
    // Settings saves no longer reload the page; live subscriptions need the new credential too.
    const onKeyChanged = () => { close(); close = connect(); };
    window.addEventListener("openbot:api-key-changed", onKeyChanged);
    return () => { window.removeEventListener("openbot:api-key-changed", onKeyChanged); close(); };
  }, [threadId]);
}
