// @vitest-environment jsdom
// React 19: act() must know it runs in a test environment (no RTL here to set it for us).
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
import { afterEach, describe, expect, it, vi, beforeEach } from "vitest";
import { act, useEffect } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import ThreadPage from "./ThreadPage";
import type { Bot, Message, Run, ThreadDetail } from "../api/types";
import { clearThreadDraft } from "../lib/threadDrafts";

// SSE is replaced wholesale: the page only consumes callbacks, and jsdom has no EventSource.
// Capturing them lets a test inject live events as if they came off the bus.
const sse = vi.hoisted(() => ({
  onEvent: null as null | ((e: unknown) => void),
  onReconnect: null as null | (() => void),
}));
vi.mock("../api/sse", () => ({
  useBusEvents: (_id: string, onEvent: (e: unknown) => void, onReconnect?: () => void) => {
    sse.onEvent = onEvent;
    sse.onReconnect = onReconnect ?? null;
  },
}));

// A mutable fake Api so a test can change what the backend would answer mid-flight.
const fake = vi.hoisted(() => ({ api: {} as Record<string, (...args: never[]) => unknown> }));
vi.mock("../api/client", () => ({ Api: fake.api }));

const msg = (id: string, content: string, at: string, runId: string | null = null): Message =>
  ({ id, thread_id: "t1", sender_actor_id: null, sender_kind: "bot", sender_name: "Bot", content, mentions: [], hop: 0, run_id: runId, metadata: {}, created_at: at });
const run = (id: string, status: string): Run =>
  ({ id, actor_id: "b1", thread_id: "t1", status, interrupt: null, error: null, langsmith_run_id: null, created_at: "2026-01-01T00:00:00Z", started_at: null, finished_at: null });
// What the backend says about r1; GET /threads/{id} lists it only while it is open.
const runStatus: Record<string, string> = {};
const OPEN = ["queued", "running", "waiting_human"];
const detail = (id: string, messages: Message[], hasMore = false): ThreadDetail =>
  ({
    id, title: `title-${id}`, kind: "chat", created_by_actor_id: null, default_bot_actor_id: null, default_bot_handle: null,
    working_directory: null, external_ref: null, created_at: "", updated_at: "", last_message_at: null,
    participants: [], messages, has_more: hasMore, runs: OPEN.includes(runStatus.r1) ? [run("r1", runStatus.r1)] : [], waiters: [],
  }) as ThreadDetail;

const m1 = msg("m1", "first reply", "2026-01-01T00:00:01Z", "r1");
const m2 = msg("m2", "reply posted while away", "2026-01-01T00:00:02Z");
const m3 = msg("m3", "live after return", "2026-01-01T00:00:03Z");
const toolCall = { id: "e-tool", run_id: "r1", seq: 0, type: "tool_call", payload: { name: "shell", args: { command: "echo preserved" }, id: "call-1" }, created_at: "2026-01-01T00:00:01Z" } as const;

describe("ThreadPage window re-entry", () => {
  let root: Root;
  let el: HTMLDivElement;
  let qc: QueryClient;
  let getThreadCalls: string[];
  // Append-only fake backend: what GET /threads/{id} would answer, per thread. A message the
  // bus published is persisted first (see delivery), so once it is emitted it stays in every
  // later response — the fake must behave the same way or it manufactures bugs.
  let server: Record<string, Message[]>;
  let usageTotals: { model_calls: number; prompt_tokens: number; completion_tokens: number; cache_read_tokens: number; cost_usd: number };
  const navRef: { current: null | ((to: string) => void) } = { current: null };

  const text = (): string => el.textContent ?? "";
  const textarea = (): HTMLTextAreaElement => el.querySelector("textarea")!;
  const type = async (value: string): Promise<void> => {
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea(), value);
      textarea().setSelectionRange(value.length, value.length);
      textarea().dispatchEvent(new Event("input", { bubbles: true }));
    });
  };
  const until = async (cond: () => boolean, what: string): Promise<void> => {
    const deadline = Date.now() + 2_000;
    while (!cond()) {
      if (Date.now() > deadline) throw new Error(`timeout waiting for ${what}; page text: ${text().slice(0, 300)}`);
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); });
    }
  };
  const t1Calls = (): number => getThreadCalls.filter((c) => c === "t1").length;
  // ThreadPage reads the thread id from the router, so window switches are driven through the
  // router itself: another thread window is just another route, like in the real app.
  const App = () => {
    const navigate = useNavigate();
    useEffect(() => { navRef.current = navigate; }, [navigate]);
    return (
      <Routes>
        <Route path="/threads/:id" element={<ThreadPage />} />
        <Route path="/other" element={<div>other window</div>} />
      </Routes>
    );
  };
  const mount = async (path: string): Promise<void> => {
    await act(async () => {
      root.render(
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={[path]}>
            <App />
          </MemoryRouter>
        </QueryClientProvider>,
      );
    });
  };
  const go = async (path: string): Promise<void> => { await act(async () => { navRef.current?.(path); }); };

  beforeEach(() => {
    clearThreadDraft("t1");
    clearThreadDraft("t2");
    Element.prototype.scrollTo = () => {};
    getThreadCalls = [];
    server = { t1: [m1], t2: [] };
    usageTotals = { model_calls: 0, prompt_tokens: 0, completion_tokens: 0, cache_read_tokens: 0, cost_usd: 0 };
    runStatus.r1 = "running";
    fake.api.getThread = (id: string) => {
      getThreadCalls.push(id);
      return Promise.resolve(detail(id, [...(server[id] ?? [])])) as never;
    };
    fake.api.getThreadUsage = () => Promise.resolve(usageTotals) as never;
    fake.api.listBots = () => Promise.resolve([{ id: "b1", name: "Bot", handle: "bot", enabled: true, icon: null } as unknown as Bot]) as never;
    fake.api.ackThread = () => Promise.resolve({ acked: 0 }) as never;
    fake.api.getRun = (id: string) => Promise.resolve({ ...run(id, runStatus[id] ?? "running"), events: [] }) as never;
    qc = new QueryClient({ defaultOptions: { queries: { staleTime: 5_000, retry: false } } });
    el = document.createElement("div");
    document.body.appendChild(el);
    root = createRoot(el);
  });
  // A page left mounted keeps its window Esc listener, which would cancel runs in later tests.
  afterEach(() => { act(() => root.unmount()); el.remove(); });

  it("renders and refreshes live usage counters", async () => {
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    expect(el.querySelector('a[aria-label="Back to threads"]')?.getAttribute("title")).toBe("Back to threads");
    expect(el.querySelector('[aria-label="Thread usage"]')?.getAttribute("role")).toBe("group");
    expect(el.querySelector('[aria-label="calls: 0"]')?.getAttribute("role")).toBe("img");
    expect(el.querySelector('[aria-label="calls: 0"]')).toBeTruthy();
    expect(el.querySelector('[aria-label="tokens in: 0 tok"]')).toBeTruthy();
    expect(el.querySelector('[aria-label="tokens out: 0 tok"]')).toBeTruthy();
    expect(el.querySelector('[title="Tokens in"] svg')).toBeTruthy();
    expect(el.querySelector('[title="Tokens out"] svg')).toBeTruthy();
    expect(el.querySelector('[aria-label="tokens in: 0 tok"] path')?.getAttribute("d")).toBe("M5 12h14M12 5l7 7-7 7");
    expect(el.querySelector('[aria-label="tokens out: 0 tok"] path')?.getAttribute("d")).toBe("M19 12H5M12 5l-7 7 7 7");
    expect(el.querySelector('[aria-label="cost: $0.0000"]')).toBeTruthy();

    usageTotals = { model_calls: 2, prompt_tokens: 12345, completion_tokens: 678, cache_read_tokens: 0, cost_usd: 0.0123 };
    await act(async () => {
      sse.onEvent?.({ event: "run.updated", thread_id: "t1", data: { ...run("r1", "running"), status: "running" } });
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await until(() => !!el.querySelector('[aria-label="calls: 2"]'), "updated usage counters");
    expect(el.querySelector('[aria-label="tokens in: 12,345 tok"]')).toBeTruthy();
    expect(el.querySelector('[aria-label="tokens out: 678 tok"]')).toBeTruthy();
    expect(el.querySelector('[aria-label="cost: $0.0123"]')).toBeTruthy();
    expect(el.querySelector('[aria-label="tokens in: 12,345 tok"] path')?.getAttribute("d")).toBe("M5 12h14M12 5l7 7-7 7");
    expect(el.querySelector('[aria-label="tokens out: 678 tok"] path')?.getAttribute("d")).toBe("M19 12H5M12 5l-7 7 7 7");
  });

  it("shows the bots' todo lists from the thread detail and keeps them live", async () => {
    const todos = [{ actor_id: "b1", handle: "bot", todos: [{ content: "Write the parser", status: "in_progress" as const }] }];
    fake.api.getThread = (id: string) => Promise.resolve({ ...detail(id, [...(server[id] ?? [])]), todos }) as never;
    await mount("/threads/t1");
    await until(() => text().includes("Write the parser"), "todo list from the thread detail");
    const panel = () => el.querySelector('[aria-label="@bot todo list"]');
    expect(panel()?.textContent).toContain("0/1");

    const next = { actor_id: "b1", handle: "bot", todos: [{ content: "Write the parser", status: "completed" }, { content: "Run the tests", status: "in_progress" }] };
    await act(async () => { sse.onEvent?.({ event: "todos.updated", thread_id: "t1", data: next }); });
    expect(panel()?.textContent).toContain("1/2");
    expect(panel()?.textContent).toContain("Run the tests");

    await act(async () => { sse.onEvent?.({ event: "todos.updated", thread_id: "t1", data: { ...next, todos: [] } }); });
    expect(panel()).toBeNull();
  });

  it("keeps the full long title accessible and moves focus into the actions menu", async () => {
    const longTitle = "A thread title long enough to exercise the responsive two-line clamp without losing its accessible name ".repeat(3);
    fake.api.getThread = (id: string) => Promise.resolve({ ...detail(id, [...(server[id] ?? [])]), title: longTitle }) as never;
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    const heading = el.querySelector("h1")!;
    expect(heading.textContent).toBe(longTitle);
    expect(heading.getAttribute("title")).toBe(longTitle);
    expect(heading.getAttribute("aria-label")).toBe(longTitle);
    const trigger = el.querySelector<HTMLButtonElement>('[aria-label="Thread actions"]')!;
    await act(async () => { trigger.click(); });
    expect(trigger.getAttribute("aria-expanded")).toBe("true");
    expect(el.querySelector('[role="menu"]')).not.toBeNull();
    expect(document.activeElement?.getAttribute("aria-label")).toBe("Default bot");
    await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(el.querySelector('[role="menu"]')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it("closes the actions menu when switching threads", async () => {
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    const trigger = () => el.querySelector<HTMLButtonElement>('[aria-label="Thread actions"]')!;
    await act(async () => { trigger().click(); });
    expect(el.querySelector('[role="menu"]')).not.toBeNull();
    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window");
    expect(el.querySelector('[role="menu"]')).toBeNull();
    await go("/threads/t1");
    await until(() => text().includes("first reply"), "thread after route switch");
    expect(el.querySelector('[role="menu"]')).toBeNull();
    expect(trigger().getAttribute("aria-expanded")).toBe("false");
  });

  it("restores each thread's draft after switching away and back", async () => {
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await type("draft for t1");
    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window");
    expect(textarea().value).toBe("");
    await type("draft for t2");
    await go("/threads/t1");
    await until(() => textarea().value === "draft for t1", "t1 draft restored");
    await go("/threads/t2");
    await until(() => textarea().value === "draft for t2", "t2 draft restored");
  });

  it("persists mention selection when switching away and back", async () => {
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await type("@bo");
    const option = el.querySelector('[role="option"]') as HTMLDivElement | null;
    expect(option?.textContent).toContain("@bot");
    await act(async () => { option?.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true })); });
    expect(textarea().value).toBe("@bot ");

    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window");
    await go("/threads/t1");
    await until(() => textarea().value === "@bot ", "mention draft restored");
  });

  // A post that is still pending: `settle(true)` lets it succeed, `settle(false)` fail.
  const pendingPost = () => {
    let settle = (_ok: boolean) => {};
    fake.api.postMessage = () => new Promise((resolve, reject) => {
      settle = (ok) => (ok ? resolve({ unaddressed: false }) : reject(new Error("post failed")));
    }) as never;
    return async (ok: boolean) => { await act(async () => { settle(ok); await new Promise((r) => setTimeout(r, 20)); }); };
  };
  const pressEnter = async () => { await act(async () => { textarea().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })); }); };

  it("keeps what was typed while the previous message was still sending", async () => {
    const settle = pendingPost();
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await type("first message");
    await pressEnter();
    await type("typed while sending");
    await settle(true);
    expect(textarea().value).toBe("typed while sending");
    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window");
    await go("/threads/t1");
    await until(() => textarea().value === "typed while sending", "newer draft restored");
  });

  it("does not bring a sent message back as a draft when the thread is reopened mid-send", async () => {
    const settle = pendingPost();
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await type("sent once");
    await pressEnter();
    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window");
    await go("/threads/t1");
    await until(() => text().includes("first reply"), "back on t1");
    expect(textarea().value).toBe("");
    await settle(true);
    expect(textarea().value).toBe("");
    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window again");
    await go("/threads/t1");
    await until(() => text().includes("first reply"), "back on t1 again");
    expect(textarea().value).toBe("");
  });

  it("shows the text again when a send fails after the thread was reopened", async () => {
    const settle = pendingPost();
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await type("retry me");
    await pressEnter();
    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window");
    await go("/threads/t1");
    await until(() => text().includes("first reply"), "back on t1");
    await settle(false);
    expect(textarea().value).toBe("retry me");
    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window again");
    await go("/threads/t1");
    await until(() => textarea().value === "retry me", "failed text still the draft");
  });

  it("keeps the same text typed again while the first copy was still sending", async () => {
    const settle = pendingPost();
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await type("ok");
    await pressEnter();
    await type("");
    await type("ok");
    await settle(true);
    expect(textarea().value).toBe("ok");
  });

  it("does not send on the Enter that confirms an input method's word", async () => {
    const posted: string[] = [];
    fake.api.postMessage = (_id: string, body: { content: string }) => { posted.push(body.content); return Promise.resolve({ unaddressed: false }) as never; };
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await type("\u65e5\u672c");
    const enter = (init: KeyboardEventInit) => act(async () => {
      textarea().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true, ...init }));
    });
    await enter({ isComposing: true });
    await enter({ keyCode: 229 });      // Safari
    expect(posted).toEqual([]);
    await enter({});
    expect(posted).toEqual(["\u65e5\u672c"]);
  });

  it("clears a draft only after sending succeeds", async () => {
    const posted: string[] = [];
    fake.api.postMessage = (_id: string, body: { content: string }) => { posted.push(body.content); return Promise.resolve({ unaddressed: false }) as never; };
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await type("send this draft");
    await act(async () => { textarea().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })); });
    await until(() => textarea().value === "", "draft cleared after send");
    expect(posted).toEqual(["send this draft"]);
    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window");
    await go("/threads/t1");
    await until(() => textarea().value === "", "cleared draft stays cleared");
  });

  it("retains a draft after a failed send and restores it after switching threads", async () => {
    fake.api.postMessage = () => Promise.reject(new Error("send failed")) as never;
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await type("retry this draft");
    await act(async () => { textarea().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })); });
    await until(() => textarea().value === "retry this draft", "failed send retains draft");

    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window");
    await go("/threads/t1");
    await until(() => textarea().value === "retry this draft", "failed draft restored");
  });

  it("restores history after leaving to another window and returning mid-run", async () => {
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    expect(text()).toContain("first reply");

    // --- away: while the user reads the other window, the bot posts m2 (the backend now
    // serves it, but the closed SSE socket will never replay it).
    await go("/other");
    await until(() => text().includes("other window"), "switched away");
    server.t1 = [...server.t1, m2];

    // --- back on the thread: the reply posted while away must be there too. Waiting on m2
    // (not m1) is the point: m1 alone also renders from the stale cache.
    await go("/threads/t1");
    await until(() => text().includes("reply posted while away"), "history restored");
    expect(text()).toContain("first reply");
    expect(t1Calls()).toBeGreaterThan(1);

    // --- a live update after returning still shows up (AC2); it is persisted server-side too.
    await act(async () => {
      server.t1 = [...server.t1, m3];
      sse.onEvent?.({ event: "message.created", thread_id: "t1", data: m3 });
    });
    await until(() => text().includes("live after return"), "live message after return");

    // --- back and forth again: still exactly one copy of everything (AC3), in order. The
    // SSE-only m3 must survive this fresh fetch too, because hydrate merges instead of replacing.
    await go("/other");
    await until(() => text().includes("other window"), "switched away again");
    await go("/threads/t1");
    await until(() => t1Calls() >= 3, "third fetch of t1");
    await until(() => text().includes("live after return"), "sse-posted message survives refetch");
    expect(text().split("first reply")).toHaveLength(2);
    expect(text().split("reply posted while away")).toHaveLength(2);
    expect(text().split("live after return")).toHaveLength(2);
    const order = [text().indexOf("first reply"), text().indexOf("reply posted while away"), text().indexOf("live after return")];
    expect([...order].sort((a, b) => a - b)).toEqual(order);
  });

  it("preserves active tool output when switching away and back", async () => {
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");

    await act(async () => {
      sse.onEvent?.({ event: "run.event", thread_id: "t1", data: toolCall });
    });
    await until(() => {
      const btn = el.querySelector<HTMLButtonElement>('[aria-expanded="false"]');
      if (btn) act(() => btn.click());
      return text().includes("echo preserved");
    }, "tool output");

    await go("/other");
    await until(() => text().includes("other window"), "switched away");
    await go("/threads/t1");
    await until(() => {
      const btn = el.querySelector<HTMLButtonElement>('[aria-expanded="false"]');
      if (btn) act(() => btn.click());
      return text().includes("echo preserved");
    }, "tool output after return");
    expect(text().split("echo preserved")).toHaveLength(2);
  });

  it("restores history when switching directly between two thread windows", async () => {
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");

    // --- to the other thread window; while there, the bot posts m2 into t1.
    await go("/threads/t2");
    await until(() => text().includes("title-t2"), "second thread window");
    server.t1 = [...server.t1, m2];

    // --- straight back to t1: m2 must render, not just the cached m1.
    await go("/threads/t1");
    await until(() => text().includes("reply posted while away"), "history restored on direct re-entry");
    expect(text()).toContain("first reply");
    // Exactly one copy of each message, in order (AC3).
    expect(text().split("first reply")).toHaveLength(2);
    expect(text().split("reply posted while away")).toHaveLength(2);
    const order = [text().indexOf("first reply"), text().indexOf("reply posted while away")];
    expect(order[0]).toBeLessThan(order[1]);
  });

  it("does not put older messages into a thread opened while they were loading", async () => {
    server.t2 = [msg("m9", "only in t2", "2026-01-01T00:00:09Z")];
    let deliver = () => {};
    fake.api.getThread = (id: string, before?: string) => {
      if (!before) return Promise.resolve(detail(id, server[id], id === "t1")) as never;
      return new Promise((resolve) => { deliver = () => resolve(detail(id, [msg("m0", "older in t1", "2026-01-01T00:00:00Z")])); }) as never;
    };
    await mount("/threads/t1");
    await until(() => text().includes("Load older messages"), "older messages button");
    await act(async () => { [...el.querySelectorAll("button")].find((b) => b.textContent === "Load older messages")!.click(); });
    await go("/threads/t2");
    await until(() => text().includes("only in t2"), "second thread history");
    await act(async () => { deliver(); });
    expect(text()).toContain("title-t2");
    expect(text()).not.toContain("older in t1");
  });

  it("does not carry one thread's transcript into another", async () => {
    server.t2 = [msg("m9", "only in t2", "2026-01-01T00:00:09Z")];
    await mount("/threads/t1");
    await until(() => text().includes("first reply"), "initial history");
    await act(async () => {
      sse.onEvent?.({ event: "run.event", thread_id: "t1", data: toolCall });
    });
    await until(() => {
      const btn = el.querySelector<HTMLButtonElement>('[aria-expanded="false"]');
      if (btn) act(() => btn.click());
      return text().includes("echo preserved");
    }, "tool output");

    await go("/threads/t2");
    await until(() => text().includes("only in t2"), "second thread history");
    expect(text()).not.toContain("first reply");
    expect(text()).not.toContain("echo preserved");
  });

  it("does not send a message without the image that was just pasted into it", async () => {
    let decoded!: () => void;
    vi.stubGlobal("createImageBitmap", () => new Promise((resolve) => { decoded = () => resolve({ width: 100, height: 100, close() {} }); }));
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({ drawImage() {} } as never);
    vi.spyOn(HTMLCanvasElement.prototype, "toDataURL").mockReturnValue("data:image/png;base64,AAAA");
    const posts: unknown[] = [];
    fake.api.postMessage = ((_id: string, body: unknown) => { posts.push(body); return Promise.resolve({ message: m2, addressed: ["x"], unaddressed: false }); }) as never;
    const enter = () => act(async () => { textarea().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })); });
    try {
      await mount("/threads/t1");
      await until(() => text().includes("first reply"), "initial history");
      await type("what is this?");
      const paste = Object.assign(new Event("paste", { bubbles: true, cancelable: true }), {
        clipboardData: { items: [{ kind: "file", getAsFile: () => new File(["x"], "shot.png", { type: "image/png" }) }] },
      });
      await act(async () => { textarea().dispatchEvent(paste); });
      await enter();
      expect(posts).toEqual([]);
      await act(async () => { decoded(); });
      await until(() => el.querySelector('img[alt="shot.png"]') !== null, "pasted image");
      await enter();
      expect(posts).toEqual([{ content: "what is this?", attachments: [{ url: "data:image/png;base64,AAAA", name: "shot.png" }] }]);
    } finally {
      vi.unstubAllGlobals();
      vi.restoreAllMocks();
    }
  });

  describe("after a long disconnect", () => {
    const at = (n: number) => msg(`n${n}`, `#${n}#`, new Date(Date.UTC(2026, 0, 1) + n * 1000).toISOString());
    const range = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, i) => from + i);
    const shown = () => Array.from(text().matchAll(/#(\d+)#/g), (m) => Number(m[1]));
    const older = () => [...el.querySelectorAll("button")].find((b) => b.textContent === "Load older messages");
    const loadAll = async () => {
      while (older()) {
        const count = shown().length;
        await act(async () => { older()!.click(); });
        await until(() => shown().length > count, "older messages");
      }
    };
    let hold: Promise<void> | undefined;     // delays the answer for older messages
    const open = async (count: number) => {
      hold = undefined;
      server.t1 = range(1, count).map(at);
      fake.api.getThread = (async (id: string, before?: string) => {      // pages of 50, like the server
        const end = before ? server[id].findIndex((m) => m.id === before) : server[id].length;
        const page = detail(id, server[id].slice(Math.max(0, end - 50), end), end > 50);
        if (before) await hold;
        return page;
      }) as never;
      await mount("/threads/t1");
      await until(() => shown().includes(count), "initial history");
    };
    // `live` is published after the reconnect and before the response is in.
    const reconnect = async (count: number, live?: number) => {
      server.t1 = range(1, count).map(at);
      await act(async () => {
        sse.onReconnect!();
        if (live) sse.onEvent!({ event: "message.created", thread_id: "t1", data: at(live) });
      });
      await until(() => shown().includes(count - 1), "messages after the reconnect");
    };

    it.each([["not in the response", 121], ["also in the response", 120]])("can load every missed message, with a live one %s", async (_, live) => {
      await open(40);
      await reconnect(120, live);
      expect(shown()).toEqual(range(71, live));
      await loadAll();
      expect(shown()).toEqual(range(1, live));
    });

    it("ignores older messages that were asked for before it", async () => {
      await open(80);
      let release = () => {};
      hold = new Promise((resolve) => { release = resolve; });
      await act(async () => { older()!.click(); });
      await reconnect(160);
      await act(async () => { release(); });
      await until(() => !older()?.disabled, "the late answer");
      expect(shown()).toEqual(range(111, 160));
      await loadAll();
      expect(shown()).toEqual(range(1, 160));
    });

    it("marks the new messages as read when there are as many as before", async () => {
      const ack = vi.fn(() => Promise.resolve({ acked: 0 }));
      fake.api.ackThread = ack as never;
      await open(80);
      ack.mockClear();
      await reconnect(160);
      expect(shown()).toHaveLength(50);
      expect(ack).toHaveBeenCalled();
    });
  });

  it("settles a run that finished while the page was away", async () => {
    await mount("/threads/t1");
    await until(() => text().includes("first reply") && text().includes("running"), "open run card");

    // r1 finishes while another window is open, so its run.updated never reaches this page. Coming
    // back restores the cached transcript, and the thread response no longer lists r1 at all.
    await go("/other");
    await until(() => text().includes("other window"), "switched away");
    runStatus.r1 = "completed";
    await go("/threads/t1");
    await until(() => text().includes("completed"), "run card settled");
    expect(text()).not.toContain("running");
  });

  it("says running, not waiting, the moment a thread with an in-flight run is opened", async () => {
    // The reported bug: the human posts a mention, the bot picks it up, and while the run works with
    // no reply message and no tool call yet, opening the thread showed the bot "waiting". GET
    // /threads/{id} returns the open run but NOT its event transcript, and the inline indicator was
    // status-blind, so it read "waiting" until the first run.event made MessageList swap to RunCard.
    server.t1 = [msg("m0", "@bot please do the thing", "2026-01-01T00:00:00Z")];
    runStatus.r1 = "running";
    await mount("/threads/t1");
    await until(() => text().includes("please do the thing"), "thread loaded");
    // No run.event was injected: this is exactly the open-mid-run window before any LLM/tool call.
    expect(text()).toContain("running");
    expect(text()).not.toContain("waiting");
    const status = el.querySelector("[role='status']");
    expect(status?.getAttribute("aria-label")).toBe("Bot is running");
  });

  it("still says running after switching away and back to the live thread", async () => {
    server.t1 = [msg("m0", "@bot please do the thing", "2026-01-01T00:00:00Z")];
    runStatus.r1 = "running";
    await mount("/threads/t1");
    await until(() => text().includes("please do the thing"), "thread loaded");
    await go("/other");
    await until(() => text().includes("other window"), "switched away");
    await go("/threads/t1");
    await until(() => text().includes("please do the thing"), "back on the thread");
    expect(text()).toContain("running");
    expect(text()).not.toContain("waiting");
  });

  it("does not fake running when the live-run flag has gone stale", async () => {
    // The guard that keeps the fix honest: the label comes from the payload's run status, so once the
    // run is genuinely finished the page must stop saying "running". A cached snapshot that still had
    // r1 open is settled from the fresh response.
    server.t1 = [msg("m0", "@bot please do the thing", "2026-01-01T00:00:00Z")];
    runStatus.r1 = "running";
    await mount("/threads/t1");
    await until(() => text().includes("running"), "live run shown");
    await go("/other");
    await until(() => text().includes("other window"), "switched away");
    runStatus.r1 = "completed";
    await go("/threads/t1");
    await until(() => !text().includes("running"), "stale live state dropped");
    expect(text()).not.toContain("waiting");
  });
});

describe("ThreadPage Esc stops open runs", () => {
  let root: Root;
  let el: HTMLDivElement;
  let cancelled: string[];
  let runs: Run[];

  const text = (): string => el.textContent ?? "";
  const until = async (cond: () => boolean, what: string): Promise<void> => {
    const deadline = Date.now() + 2_000;
    while (!cond()) {
      if (Date.now() > deadline) throw new Error(`timeout waiting for ${what}; page text: ${text().slice(0, 300)}`);
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); });
    }
  };
  const esc = async (target: EventTarget = document.body): Promise<void> => {
    await act(async () => { target.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true })); });
  };
  const textarea = () => el.querySelector("textarea")!;
  const type = async (value: string): Promise<void> => {
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea(), value);
      textarea().setSelectionRange(value.length, value.length);
      textarea().dispatchEvent(new Event("input", { bubbles: true }));
    });
  };
  const mount = async (): Promise<void> => {
    const qc = new QueryClient({ defaultOptions: { queries: { staleTime: 5_000, retry: false } } });
    await act(async () => {
      root.render(
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={["/threads/t1"]}>
            <Routes><Route path="/threads/:id" element={<ThreadPage />} /></Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );
    });
    await until(() => text().includes("first reply"), "thread loaded");
  };

  beforeEach(() => {
    clearThreadDraft("t1");
    clearThreadDraft("t2");
    Element.prototype.scrollTo = () => {};
    cancelled = [];
    runs = [run("r1", "running"), { ...run("r2", "queued"), actor_id: "b2" }];
    fake.api.getThread = () => Promise.resolve({ ...detail("t1", [m1]), runs }) as never;
    fake.api.getThreadUsage = () => Promise.resolve({ model_calls: 0, prompt_tokens: 0, completion_tokens: 0, cache_read_tokens: 0 }) as never;
    fake.api.listBots = () => Promise.resolve([{ id: "b1", name: "Coder", handle: "coder", enabled: true, icon: null } as unknown as Bot]) as never;
    fake.api.ackThread = () => Promise.resolve({ acked: 0 }) as never;
    fake.api.getRun = (id: string) => Promise.resolve({ ...(runs.find((r) => r.id === id) ?? run(id, "completed")), events: [] }) as never;
    fake.api.cancelRun = (id: string) => { cancelled.push(id); return Promise.resolve(run(id, "cancelled")) as never; };
    el = document.createElement("div");
    document.body.appendChild(el);
    root = createRoot(el);
  });
  afterEach(() => { act(() => root.unmount()); el.remove(); });

  it("cancels every open run in the thread once, and shows the hint while they run", async () => {
    await mount();
    expect(text()).toContain("Esc stop");
    await esc(el.querySelector("textarea")!);
    expect(cancelled.sort()).toEqual(["r1", "r2"]);
    await esc();
    expect(cancelled).toHaveLength(2);
  });

  it("does nothing when no run is open", async () => {
    runs = [];
    await mount();
    expect(text()).not.toContain("Esc stop");
    await esc();
    expect(cancelled).toEqual([]);
  });

  it("leaves Esc to an open menu", async () => {
    await mount();
    await act(async () => { el.querySelector<HTMLButtonElement>('[aria-label="Thread actions"]')!.click(); });
    expect(el.querySelector('[role="menu"]')).not.toBeNull();
    await esc();
    await until(() => el.querySelector('[role="menu"]') === null, "menu closed");
    expect(cancelled).toEqual([]);
  });

  it("marks the Esc that closes the actions menu as handled", async () => {
    // A browser removes the menu before the listener that stops runs is called, so an open menu is not enough
    // to hold it back. Here the menu is still in the page at that point, hence the check on the event.
    await mount();
    await act(async () => { el.querySelector<HTMLButtonElement>('[aria-label="Thread actions"]')!.click(); });
    const event = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
    await act(async () => { document.body.dispatchEvent(event); });
    expect(el.querySelector('[role="menu"]')).toBeNull();
    expect(event.defaultPrevented).toBe(true);
  });

  it("closes the mention list first, then stops on the next Esc", async () => {
    await mount();
    const listOpen = () => el.querySelector('[role="listbox"]') !== null;
    await type("@c");
    expect(listOpen()).toBe(true);
    await esc(textarea());
    expect(listOpen()).toBe(false);
    expect(cancelled).toEqual([]);
    await type("@co");
    expect(listOpen()).toBe(false);
    await esc(textarea());
    expect(cancelled.sort()).toEqual(["r1", "r2"]);
  });

  it("offers the mention list again for a new mention after dismissing one", async () => {
    await mount();
    await type("@c");
    await esc(textarea());
    await type("");
    await type("@c");
    expect(el.querySelector('[role="listbox"]')).not.toBeNull();
  });

  it("forgets a dismissed mention list once the draft is sent", async () => {
    fake.api.postMessage = () => Promise.resolve({ unaddressed: false }) as never;
    await mount();
    await type("@c");
    await esc(textarea());
    await act(async () => { textarea().dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })); });
    await until(() => textarea().value === "", "draft sent");
    await type("@");
    expect(el.querySelector('[role="listbox"]')).not.toBeNull();
  });
});
