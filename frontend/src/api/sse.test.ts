import { describe, expect, it, vi } from "vitest";
import { subscribeBusEvents } from "./sse";

class FakeEventSource {
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  readyState = 1;
  listeners = new Map<string, EventListener>();
  closed = false;
  addEventListener(name: string, fn: EventListener) { this.listeners.set(name, fn); }
  close() { this.closed = true; }
  emit(name: string, data: unknown) { this.listeners.get(name)?.({ data: JSON.stringify(data) } as MessageEvent as Event); }
}

const subscribe = (onEvent = vi.fn(), onReconnect = vi.fn()) => {
  const es = new FakeEventSource();
  const stop = subscribeBusEvents("/events", onEvent, onReconnect, () => es as unknown as EventSource);
  return { es, stop, onEvent, onReconnect };
};

describe("subscribeBusEvents", () => {
  it("does not treat the first open as a reconnect", () => {
    const { es, onReconnect } = subscribe();
    es.onopen!();
    expect(onReconnect).not.toHaveBeenCalled();
  });

  it("fires onReconnect on every open after the first", () => {
    const { es, onReconnect } = subscribe();
    es.onopen!();
    es.onopen!();
    es.onopen!();
    expect(onReconnect).toHaveBeenCalledTimes(2);
  });

  it("opens a new stream after an error response ended the old one for good", () => {
    vi.useFakeTimers();
    try {
      const opened: FakeEventSource[] = [];
      const onEvent = vi.fn(), onReconnect = vi.fn();
      const stop = subscribeBusEvents("/events", onEvent, onReconnect, () => {
        opened.push(new FakeEventSource());
        return opened.at(-1) as unknown as EventSource;
      });
      opened[0].onopen!();
      opened[0].readyState = 0;           // a dropped connection: the browser retries by itself
      opened[0].onerror?.();
      vi.runAllTimers();
      expect(opened).toHaveLength(1);
      opened[0].readyState = 2;           // a 502: the browser gives up
      opened[0].onerror?.();
      vi.runAllTimers();
      expect(opened).toHaveLength(2);
      opened[1].onopen!();
      expect(onReconnect).toHaveBeenCalledTimes(1);
      opened[1].emit("run.updated", { event: "run.updated", data: { id: "r1" } });
      expect(onEvent).toHaveBeenCalledTimes(1);
      opened[1].readyState = 2;
      opened[1].onerror?.();
      stop();
      vi.runAllTimers();
      expect(opened).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("works without an onReconnect callback", () => {
    const es = new FakeEventSource();
    subscribeBusEvents("/events", vi.fn(), undefined, () => es as unknown as EventSource);
    expect(() => { es.onopen!(); es.onopen!(); }).not.toThrow();
  });

  it("parses bus events and ignores malformed payloads", () => {
    const { es, onEvent } = subscribe();
    es.emit("run.updated", { event: "run.updated", data: { id: "r1" } });
    expect(onEvent).toHaveBeenCalledWith({ event: "run.updated", data: { id: "r1" } });
    es.listeners.get("run.updated")!({ data: "not json" } as MessageEvent as Event);
    expect(onEvent).toHaveBeenCalledTimes(1);
  });

  it("subscribes to bot updates for sidebar activity", () => {
    const { es, onEvent } = subscribe();
    es.emit("bots.updated", { event: "bots.updated", data: { id: "b1", active: true } });
    expect(onEvent).toHaveBeenCalledWith({ event: "bots.updated", data: { id: "b1", active: true } });
  });

  it("subscribes to scheduled-message updates", () => {
    const { es, onEvent } = subscribe();
    es.emit("scheduled.updated", { event: "scheduled.updated", data: { id: "job-1", status: "delivered" } });
    expect(onEvent).toHaveBeenCalledWith({ event: "scheduled.updated", data: { id: "job-1", status: "delivered" } });
  });

  it("subscribes to todo list updates", () => {
    const { es, onEvent } = subscribe();
    const data = { actor_id: "b1", handle: "eng", todos: [{ content: "Fix it", status: "in_progress" }] };
    es.emit("todos.updated", { event: "todos.updated", thread_id: "t1", data });
    expect(onEvent).toHaveBeenCalledWith({ event: "todos.updated", thread_id: "t1", data });
  });

  it("closes the stream on unsubscribe", () => {
    const { es, stop } = subscribe();
    stop();
    expect(es.closed).toBe(true);
  });
});
