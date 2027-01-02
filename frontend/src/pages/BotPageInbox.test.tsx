// @vitest-environment jsdom
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import BotPage from "./BotPage";
import type { Bot, BotInboxItem, Message } from "../api/types";
import { BOT_INBOX_LIMIT } from "../lib/messagePreview";

const fake = vi.hoisted(() => ({ api: {} as Record<string, (...args: never[]) => unknown> }));
vi.mock("../api/client", () => ({ Api: fake.api }));

const bot: Bot = {
  id: "b1", handle: "eng", name: "Engineer", description: "", icon: "robot", enabled: true, active: false, instructions: "",
  provider: "auto", model: "", model_settings: {}, tool_names: [], approval_tools: [], skill_names: [], memory_enabled: true, created_at: "", updated_at: "",
};

const message = (id: string, content: string): Message => ({
  id, thread_id: "t1", sender_actor_id: "you", sender_kind: "user", sender_name: "You", content,
  mentions: [], hop: 0, run_id: null, metadata: {}, created_at: "2026-01-01T00:00:00Z",
});
const item = (id: string, content: string, createdAt = "2026-01-01T00:00:00Z"): BotInboxItem => ({
  id, actor_id: "b1", thread_id: "t1", kind: "message", message_id: `m-${id}`, run_id: null, payload: {},
  status: "done", attempts: 1, last_error: null, created_at: createdAt, processed_at: null,
  message: message(`m-${id}`, content), thread_kind: "direct", run_status: "completed", reply: null,
});

describe("BotPage inbox bounds and previews messages", () => {
  let root: Root;
  let el: HTMLDivElement;
  let items: BotInboxItem[];
  let inboxArgs: unknown[][];
  const text = (): string => el.textContent ?? "";
  const until = async (cond: () => boolean, what: string): Promise<void> => {
    const deadline = Date.now() + 2_000;
    while (!cond()) {
      if (Date.now() > deadline) throw new Error(`timeout waiting for ${what}; page text: ${text().slice(0, 300)}`);
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); });
    }
  };

  beforeEach(async () => {
    items = [];
    inboxArgs = [];
    fake.api.getBot = () => Promise.resolve(bot) as never;
    fake.api.getBotInbox = (...args: unknown[]) => { inboxArgs.push(args); return Promise.resolve(items) as never; };
    el = document.createElement("div");
    document.body.appendChild(el);
    root = createRoot(el);
  });

  const render = async () => {
    await act(async () => {
      root.render(
        <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
          <MemoryRouter initialEntries={["/bots/b1"]}>
            <Routes><Route path="/bots/:id" element={<BotPage />} /></Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );
    });
    await until(() => text().includes("@eng"), "bot header");
  };

  afterEach(() => { act(() => root.unmount()); el.remove(); vi.unstubAllGlobals(); });

  it("asks the backend for a bounded slice, not the whole history", async () => {
    await render();
    await until(() => inboxArgs.length > 0, "inbox request");
    expect(inboxArgs[0]).toEqual(["b1", BOT_INBOX_LIMIT]);   // the bound is passed down, not left to the server default
  });

  it("renders a long body clamped with a working expand/collapse toggle", async () => {
    items = [item("1", Array.from({ length: 12 }, (_, i) => `line ${i}`).join("\n"))];
    await render();
    await until(() => text().includes("Show more"), "collapse control");
    expect(text()).not.toContain("line 11");
    act(() => { el.querySelector<HTMLButtonElement>('button[aria-expanded="false"]')!.click(); });
    expect(text()).toContain("line 11");
    act(() => { el.querySelector<HTMLButtonElement>('button[aria-expanded="true"]')!.click(); });
    expect(text()).not.toContain("line 11");
  });

  it("names each row's toggle distinctly, so a page of previews is not a run of identical buttons", async () => {
    const long = (word: string) => Array.from({ length: 12 }, (_, i) => `${word} ${i}`).join("\n");
    const withReply = { ...item("2", long("beta"), "2026-01-01T06:00:00Z"), reply: { ...message("r2", long("gamma")), created_at: "2026-01-01T06:00:30Z" } };
    items = [
      item("1", long("alpha"), "2026-01-01T00:00:00Z"),
      withReply,
    ];
    await render();
    await until(() => el.querySelectorAll('button[aria-expanded="false"]').length === 3, "three toggles");
    const names = Array.from(el.querySelectorAll('button[aria-expanded="false"]'))
      .map((b) => b.getAttribute("aria-label"));
    expect(new Set(names).size).toBe(3);                 // row 1, row 2, and row 2's reply all differ
    expect(names.every((n) => n?.startsWith("Show more: "))).toBe(true);
    expect(names.some((n) => n?.includes("You,"))).toBe(true);   // the incoming side is named for the sender
  });

  it("offers no toggle when a body's only hidden content is a trailing blank line", async () => {
    // Bot replies are joined with "\n\n", so the last line is blank; expanding that shows nothing new.
    items = [item("1", "first\nsecond\nthird\n")];
    await render();
    await until(() => text().includes("third"), "body rendered");
    expect(el.querySelector("button[aria-expanded]")).toBeNull();
  });
});
