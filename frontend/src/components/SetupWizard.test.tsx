// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Api } from "../api/client";
import type { SetupStatus } from "../api/types";
import SetupWizard from "./SetupWizard";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let root: Root;
let el: HTMLDivElement;
// GET /setup/status with ANTHROPIC_API_KEY in .env and the default embedding model.
const status: SetupStatus = { complete: false, chat: { ok: true, providers: ["anthropic"] },
  embeddings: { ok: false, model: "openai:text-embedding-3-small", reason: "no key" }, missing: ["embeddings"] };
const click = (label: string) => act(async () => {
  [...el.querySelectorAll("button")].find((b) => b.textContent?.includes(label))!.click();
  await new Promise((r) => setTimeout(r, 0));
});

beforeEach(async () => {
  vi.spyOn(Api, "patchSettings").mockResolvedValue([]);
  el = document.createElement("div"); document.body.append(el); root = createRoot(el);
  await act(async () => root.render(
    <QueryClientProvider client={new QueryClient()}><SetupWizard status={status} onDone={() => {}} /></QueryClientProvider>,
  ));
});
afterEach(async () => {
  await act(async () => root.unmount());
  el.remove(); vi.restoreAllMocks();
});

it("finishes from step 2 when the chat provider is already configured", async () => {
  await click("No semantic search");
  await click("Finish");
  expect(vi.mocked(Api.patchSettings).mock.calls).toEqual([[{ embedding_model: "" }]]);
});

it("asks for the key of an embeddings provider that is not configured", async () => {
  await click("OpenRouter: openai/text-embedding-3-small");
  await click("Finish");
  expect(Api.patchSettings).not.toHaveBeenCalled();
  expect(el.textContent).toContain("OpenRouter embeddings need an OpenRouter API key");
});
