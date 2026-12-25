// @vitest-environment jsdom
import { act, useEffect } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Api } from "../api/client";
import type { Bot, CatalogModel, ModelsOut, ProvidersOut } from "../api/types";
import BotEditorPage from "./BotEditorPage";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let root: Root;
let el: HTMLDivElement;
let qc: QueryClient;
const bot = (id: string, name: string): Bot => ({ id, name, handle: id, description: "", icon: "bot", instructions: "", provider: "auto", model: "", model_settings: {}, tool_names: [], approval_tools: [], skill_names: [], memory_enabled: true, enabled: true, active: false, created_at: "", updated_at: "" });
const model = (id: string, extra: Partial<CatalogModel> = {}): CatalogModel => ({
  id, name: id, family: "", description: "", reasoning: false, effort_levels: [], image_input: false, context: 200000, output: null,
  cost_input: 1, cost_output: 5, release_date: "2026-01-01", status: null, ...extra,
});
const catalog: ModelsOut = { provider: "anthropic", configured: true, source: "catalog", stale: false, fetched_at: "2026-09-27T00:00:00Z", models: [
  model("claude-opus-5-5", { family: "claude-opus", reasoning: true, effort_levels: ["low", "high"] }),
  model("claude-haiku-4-5", { family: "claude-haiku" }),
] };
const providers: ProvidersOut = { embedding_model: "none", embeddings_configured: false, providers: [
  { id: "auto", configured: true, models: [], default_model: "anthropic/claude-opus-5-5" },
  { id: "anthropic", configured: true, models: ["claude-opus-5-5"], default_model: "claude-opus-5-5" },
  { id: "openrouter", configured: false, models: [], default_model: "" },
] };
const nameInput = () => el.querySelector<HTMLInputElement>("input[required]")?.value;
const effortSelect = () => el.querySelector<HTMLSelectElement>("select[aria-label=Effort]");
const submit = () => act(async () => { el.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
async function until(condition: () => boolean) {
  const deadline = Date.now() + 2000;
  while (!condition()) {
    if (Date.now() > deadline) throw new Error(`Timed out: name=${nameInput()}`);
    await act(async () => { await new Promise((r) => setTimeout(r, 10)); });
  }
}
// Navigates inside the router, so the editor instance is reused like when switching bots in the app.
function Go({ to }: { to: string }) {
  const nav = useNavigate();
  useEffect(() => { nav(to); }, [nav, to]);
  return null;
}
async function show(path: string) {
  await act(async () => root.render(
    <QueryClientProvider client={qc}><MemoryRouter initialEntries={["/edit/b1"]}>
      <Go to={path} />
      <Routes><Route path="/edit/:id" element={<BotEditorPage />} /></Routes>
    </MemoryRouter></QueryClientProvider>,
  ));
}
beforeEach(() => {
  qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  vi.spyOn(Api, "getProviders").mockResolvedValue({ providers: [], embedding_model: "none", embeddings_configured: false });
  vi.spyOn(Api, "listTools").mockResolvedValue({ tools: [], errors: [] });
  vi.spyOn(Api, "listSkills").mockResolvedValue({ skills: [] });
  vi.spyOn(Api, "getBot").mockImplementation((id: string) => Promise.resolve(bot(id, `Bot ${id}`)));
  vi.spyOn(Api, "getModels").mockResolvedValue(catalog);
  el = document.createElement("div"); document.body.append(el); root = createRoot(el);
});
afterEach(async () => {
  await act(async () => root.unmount());
  el.remove(); qc.clear(); vi.restoreAllMocks();
});

it("reloads the form when switching to another bot on the same page", async () => {
  await show("/edit/b1");
  await until(() => nameInput() === "Bot b1");

  await show("/edit/b2");
  await until(() => nameInput() === "Bot b2");

  // Back to a bot that is already cached: its settings come back, not the ones just shown.
  await show("/edit/b1");
  await until(() => nameInput() === "Bot b1");
  expect(Api.getBot).toHaveBeenCalledTimes(2);
});

it("keeps unsaved edits when a refetch only changes the bot's activity and usage", async () => {
  const saved = { ...bot("b1", "Bot b1"), instructions: "old prompt" };
  const getBot = vi.spyOn(Api, "getBot").mockResolvedValue(saved);
  const instructions = () => el.querySelector("textarea")!;
  const refetch = () => act(async () => { await qc.invalidateQueries({ queryKey: ["bot"] }); await new Promise((r) => setTimeout(r, 0)); });
  await show("/edit/b1");
  await until(() => el.querySelector("textarea")?.value === "old prompt");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(instructions(), "unsaved rewrite");
    instructions().dispatchEvent(new Event("input", { bubbles: true }));
  });

  // What GET /bots/{id} returns once the bot has started a run.
  getBot.mockResolvedValue({ ...saved, active: true, model_calls: 4, prompt_tokens: 250, cost_usd: 0.02 });
  await refetch();
  expect(getBot).toHaveBeenCalledTimes(2);
  expect(instructions().value).toBe("unsaved rewrite");

  // A real settings change on the server still loads.
  getBot.mockResolvedValue({ ...saved, instructions: "changed elsewhere" });
  await refetch();
  expect(instructions().value).toBe("changed elsewhere");
});

it("offers effort levels only for models that declare them, including the auto provider's resolved model", async () => {
  vi.mocked(Api.getProviders).mockResolvedValue(providers);
  vi.spyOn(Api, "getBot").mockImplementation((id: string) => Promise.resolve(
    id === "b1" ? { ...bot("b1", "Opus"), provider: "anthropic", model: "claude-opus-5-5", model_settings: { reasoning_effort: "high" } }
    : id === "b2" ? { ...bot("b2", "Haiku"), provider: "anthropic", model: "claude-haiku-4-5" }
    : { ...bot("b3", "Auto"), provider: "auto", model: "" }));
  await show("/edit/b1");
  await until(() => effortSelect() !== null);
  expect([...effortSelect()!.options].map((o) => o.value)).toEqual(["", "low", "high"]);
  expect(effortSelect()!.value).toBe("high");

  await show("/edit/b2");
  await until(() => nameInput() === "Haiku");
  expect(effortSelect()).toBeNull();

  await show("/edit/b3");
  await until(() => nameInput() === "Auto");
  await until(() => effortSelect() !== null);
  expect(effortSelect()!.value).toBe("");
});

it("warns about web search's cost and caching effects, only where the toggle is offered", async () => {
  vi.mocked(Api.getProviders).mockResolvedValue(providers);
  vi.spyOn(Api, "getBot").mockResolvedValue({ ...bot("b1", "Searcher"), provider: "anthropic", model: "claude-opus-5-5", model_settings: { web_search: true } });
  await show("/edit/b1");
  await until(() => nameInput() === "Searcher");
  expect(document.body.textContent).toContain("the provider can charge for each search, and results add prompt tokens that are not cached");

  vi.spyOn(Api, "getBot").mockResolvedValue({ ...bot("b2", "Grok"), provider: "xai", model: "grok-4.5", model_settings: {} });
  await show("/edit/b2");
  await until(() => nameInput() === "Grok");
  expect(document.body.textContent).not.toContain("the provider can charge for each search");
});

it("drops an effort the model does not accept on save and removes the key when Default is chosen", async () => {
  vi.mocked(Api.getProviders).mockResolvedValue(providers);
  vi.spyOn(Api, "getBot").mockResolvedValue({ ...bot("b1", "Stale"), provider: "anthropic", model: "claude-haiku-4-5", model_settings: { reasoning_effort: "high", web_search: true } });
  const update = vi.spyOn(Api, "updateBot").mockImplementation(async (id, b) => ({ ...bot(id, "Stale"), ...b } as Bot));
  await show("/edit/b1");
  await until(() => nameInput() === "Stale");
  // Save reconciles the effort against the catalog the editor last rendered with, so wait until the
  // catalog is cached, then flush React Query's batched (setTimeout 0) update to the editor. Waiting
  // for "Not in the catalog" to be absent raced the fetch: that text is also hidden while loading.
  await until(() => qc.getQueryData(["models", "anthropic"]) !== undefined);
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  await submit();
  await until(() => update.mock.calls.length > 0);
  expect(update.mock.calls[0][1].model_settings).toEqual({ web_search: true });

  vi.spyOn(Api, "getBot").mockResolvedValue({ ...bot("b2", "Opus"), provider: "anthropic", model: "claude-opus-5-5", model_settings: { reasoning_effort: "low" } });
  await show("/edit/b2");
  await until(() => effortSelect() !== null && effortSelect()!.value === "low");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(effortSelect()!, "");
    effortSelect()!.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await submit();
  await until(() => update.mock.calls.length > 1);
  expect(update.mock.calls[1][1].model_settings).toEqual({});
});

it("uses the catalog picker for catalog providers and warns only when the bot's provider has no key", async () => {
  const withOpenRouter = (anthropic: boolean) => ({ ...providers, providers: providers.providers.map((p) =>
    p.id === "openrouter" ? { ...p, configured: true } : p.id === "anthropic" ? { ...p, configured: anthropic } : p) });
  vi.mocked(Api.getProviders).mockResolvedValue(withOpenRouter(true));
  vi.spyOn(Api, "getBot").mockResolvedValue({ ...bot("b1", "Opus"), provider: "anthropic", model: "claude-opus-5-5" });
  await show("/edit/b1");
  await until(() => el.querySelector("input[role=combobox]") !== null);
  expect(el.querySelector<HTMLInputElement>("input[role=combobox]")!.value).toBe("claude-opus-5-5");
  await until(() => qc.getQueryData(["providers"]) !== undefined);
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  expect(el.textContent).not.toContain("default OpenRouter model");

  vi.mocked(Api.getProviders).mockResolvedValue(withOpenRouter(false));
  qc.clear();
  await show("/edit/b1");
  await until(() => el.textContent!.includes("No anthropic key is configured"));
});

it("never warns for a bot on its own OpenRouter model", async () => {
  vi.mocked(Api.getProviders).mockResolvedValue({ ...providers, providers: providers.providers.map((p) => (p.id === "openrouter" ? { ...p, configured: true } : p)) });
  vi.spyOn(Api, "getBot").mockResolvedValue({ ...bot("b1", "Router"), provider: "openrouter", model: "z-ai/glm-5.3-flash" });
  await show("/edit/b1");
  await until(() => nameInput() === "Router" && qc.getQueryData(["providers"]) !== undefined);
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  expect(el.textContent).not.toContain("default OpenRouter model");
});

it("lists discovered skills and saves the enabled ones", async () => {
  vi.spyOn(Api, "listSkills").mockResolvedValue({
    skills: [{ id: "py", name: "Git Rebasing", description: "Clean up commit history.", path: "skills/py/SKILL.md" }],
  });
  const update = vi.spyOn(Api, "updateBot").mockImplementation(async (id, b) => ({ ...bot(id, "Eng"), ...b } as Bot));
  await show("/edit/b1");
  await until(() => el.textContent!.includes("py"));
  // The checkbox mirrors the backend's skill_names field, not the display name.
  const box = el.querySelectorAll<HTMLInputElement>(".divide-y input[type=checkbox]")[0];
  await act(async () => { box.click(); });
  await until(() => box.checked);
  await submit();
  await until(() => update.mock.calls.length > 0);
  expect(update.mock.calls[0][1].skill_names).toEqual(["py"]);
});

const pick = (select: HTMLSelectElement, value: string) => act(async () => {
  Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(select, value);
  select.dispatchEvent(new Event("change", { bubbles: true }));
});
const providerSelect = () => el.querySelectorAll<HTMLSelectElement>("select")[0];
const withCli = (found: boolean): ProvidersOut => ({ ...providers,
  providers: providers.providers.map((p) => (p.id === "openrouter" ? { ...p, configured: true } : p)),
  cli_agents: [{ id: "claude-code", label: "Claude Code", found, models: ["sonnet", "opus"] }] });
const ready = { id: "claude-code", label: "Claude Code", path: "/usr/local/bin/claude", version: "2.1.283", logged_in: true, problem: null };

it("offers Claude Code only when the CLI is found, and replaces the tools with its access level", async () => {
  vi.mocked(Api.getProviders).mockResolvedValue(withCli(false));
  const status = vi.spyOn(Api, "getCliAgent").mockResolvedValue(ready);
  vi.spyOn(Api, "getBot").mockResolvedValue({ ...bot("b1", "Opus"), provider: "anthropic", model: "claude-opus-5-5" });
  await show("/edit/b1");
  await until(() => nameInput() === "Opus" && qc.getQueryData(["providers"]) !== undefined);
  await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
  expect([...providerSelect().options].map((o) => o.value)).not.toContain("claude-code");

  vi.mocked(Api.getProviders).mockResolvedValue(withCli(true));
  qc.clear();
  await show("/edit/b1");
  await until(() => [...providerSelect()?.options ?? []].some((o) => o.value === "claude-code"));
  expect(status).not.toHaveBeenCalled();
  await pick(providerSelect(), "claude-code");
  await until(() => el.textContent!.includes("Claude Code 2.1.283 at /usr/local/bin/claude, logged in."));
  expect(el.querySelector<HTMLInputElement>("input[list=cli-models]")!.value).toBe("");
  expect(el.querySelector<HTMLSelectElement>("select[aria-label=Access]")!.value).toBe("read-only");
  expect(el.textContent).toContain("Changes nothing, runs no commands.");
  expect(el.textContent).not.toContain("run_shell");
  expect(el.textContent).not.toContain("default OpenRouter model");
  expect(effortSelect()).toBeNull();

  const update = vi.spyOn(Api, "updateBot").mockImplementation(async (id, b) => ({ ...bot(id, "Opus"), ...b } as Bot));
  await pick(el.querySelector<HTMLSelectElement>("select[aria-label=Access]")!, "edit");
  expect(el.textContent).toContain("Reads and changes files in the thread's working directory. Runs no commands.");
  await submit();
  await until(() => update.mock.calls.length > 0);
  expect(update.mock.calls[0][1]).toMatchObject({ provider: "claude-code", model: "", model_settings: { permission: "edit" } });
});

it("says why a CLI bot cannot run, also when the CLI is gone", async () => {
  vi.mocked(Api.getProviders).mockResolvedValue(withCli(false));
  vi.spyOn(Api, "getCliAgent").mockResolvedValue({ ...ready, path: null, version: null, logged_in: null,
    problem: "Claude Code CLI (claude) not found. Install it, log in once in a terminal, then restart OpenBot." });
  vi.spyOn(Api, "getBot").mockResolvedValue({ ...bot("b1", "Coder"), provider: "claude-code", model: "sonnet", model_settings: { permission: "edit" } });
  await show("/edit/b1");
  await until(() => el.textContent!.includes("Claude Code CLI (claude) not found."));
  expect(providerSelect().value).toBe("claude-code");
  expect(providerSelect().selectedOptions[0].textContent).toBe("Claude Code (not found)");
  expect(el.querySelector<HTMLSelectElement>("select[aria-label=Access]")!.value).toBe("edit");
  expect(el.querySelector<HTMLInputElement>("input[list=cli-models]")!.value).toBe("sonnet");
});
