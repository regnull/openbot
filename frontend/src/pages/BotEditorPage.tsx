import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { Api } from "../api/client";
import type { Bot, BotInput } from "../api/types";
import { useSaveMutation } from "../lib/saveNotifications";
import { Button, Card, ErrorText, Field, Hint, Input, PageTitle, SectionTitle, Select, Spinner, Textarea } from "../components/ui";
import { ChevronDownIcon, ChevronRightIcon } from "../components/icons";
import { BOT_ICONS, DEFAULT_BOT_ICON, botIconFor } from "../lib/botIcons";
import { groupState, groupTools, toggleGroup, toolLabel, unavailableGrants } from "../lib/toolGroups";
import { supportsWebSearch } from "../lib/webSearch";
import { ModelPicker } from "../components/ModelPicker";
import { effortLevelsFor, hasCatalog, reconcileEffort, splitAutoDefault } from "../lib/modelCatalog";

function ToolRow({ name, label, description, on, approval, onToggle, onToggleApproval }:
  { name: string; label: string; description: string; on: boolean; approval: boolean; onToggle: () => void; onToggleApproval: () => void }) {
  return (
    <div className="flex items-start gap-3 py-2">
      <input type="checkbox" className="mt-1" checked={on} onChange={onToggle} aria-label={name} />
      <div className="min-w-0 flex-1">
        <div className="text-[13px]">{label}</div>
        <div className="font-sans text-xs text-muted">{description}</div>
      </div>
      {on && <label className="flex shrink-0 items-center gap-1.5 text-xs text-muted"><input type="checkbox" checked={approval} onChange={onToggleApproval} /> needs approval</label>}
    </div>
  );
}

const Toggle = ({ checked, onChange, children }: { checked: boolean; onChange: (v: boolean) => void; children: React.ReactNode }) => (
  <label className="flex items-center gap-2 text-[13px]"><input type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} /> {children}</label>
);

// The CLI hints quote commands in backticks.
const withCode = (text: string) => text.split("`").map((part, i) => (i % 2 ? <code key={i}>{part}</code> : part));

const empty: BotInput = { handle: "", name: "", description: "", icon: DEFAULT_BOT_ICON, instructions: "", provider: "auto", model: "", model_settings: {},
  tool_names: [], approval_tools: [], skill_names: [], memory_enabled: true, enabled: true };

// The bot's own settings, without the activity and usage the server updates while the bot works.
function settingsOf(bot: Bot): BotInput {
  const { id: _i, created_at: _c, updated_at: _u, active: _a, model_calls: _m, prompt_tokens: _p, completion_tokens: _o,
    cache_read_tokens: _r, cache_write_tokens: _w, reasoning_tokens: _t, cost_usd: _d, ...settings } = bot;
  return settings;
}
const sameSettings = (a: Bot, b: Bot) => a.id === b.id && JSON.stringify(settingsOf(a)) === JSON.stringify(settingsOf(b));

export default function BotEditorPage() {
  const { id } = useParams();
  const nav = useNavigate();
  const qc = useQueryClient();
  const isNew = !id;
  const bot = useQuery({ queryKey: ["bot", id], queryFn: () => Api.getBot(id!), enabled: !isNew });
  const tools = useQuery({ queryKey: ["tools"], queryFn: Api.listTools });
  const skills = useQuery({ queryKey: ["skills"], queryFn: Api.listSkills });
  const providers = useQuery({ queryKey: ["providers"], queryFn: Api.getProviders });
  const [form, setForm] = useState<BotInput>(empty);
  // Load the form while rendering, so switching bots never shows a frame of the previous bot's
  // settings. A refetch that only moved the bot's activity or usage must not discard unsaved edits.
  const [loadedFrom, setLoadedFrom] = useState<Bot>();
  if (bot.data && !(loadedFrom && sameSettings(bot.data, loadedFrom))) {
    setLoadedFrom(bot.data);
    setForm(settingsOf(bot.data));
  }

  const save = useSaveMutation({
    mutationFn: () => {
      const payload = {
        ...form,
        approval_tools: form.approval_tools.filter((t) => form.tool_names.includes(t)),
        model_settings: reconcileEffort(form.model_settings, effortCatalog.data?.models, effortModel),
      };
      return isNew ? Api.createBot(payload) : Api.updateBot(id!, payload);
    },
    onSuccess: (b) => { qc.invalidateQueries({ queryKey: ["bots"] }); qc.invalidateQueries({ queryKey: ["bot", b.id] }); nav(`/bots/${b.id}?tab=settings`); },
  }, isNew ? "Bot created" : "Bot settings saved");
  const remove = useMutation({ mutationFn: () => Api.deleteBot(id!), onSuccess: () => { qc.invalidateQueries({ queryKey: ["bots"] }); nav("/bots"); } });

  const set = <K extends keyof BotInput>(k: K, v: BotInput[K]) => setForm((f) => ({ ...f, [k]: v }));
  const toggleTool = (name: string) => setForm((f) => {
    const on = f.tool_names.includes(name);
    const tool_names = on ? f.tool_names.filter((t) => t !== name) : [...f.tool_names, name];
    const approval_tools = on ? f.approval_tools.filter((t) => t !== name) : f.approval_tools;
    return { ...f, tool_names, approval_tools };
  });
  const toggleApproval = (name: string) => set("approval_tools", form.approval_tools.includes(name) ? form.approval_tools.filter((t) => t !== name) : [...form.approval_tools, name]);
  const toggleSkill = (id: string) => set("skill_names", form.skill_names.includes(id) ? form.skill_names.filter((s) => s !== id) : [...form.skill_names, id]);

  const [iconPickerOpen, setIconPickerOpen] = useState(false);
  const iconPickerRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!iconPickerOpen) return;
    const handleClickOutside = (e: MouseEvent) => {
      if (iconPickerRef.current && !iconPickerRef.current.contains(e.target as Node)) {
        setIconPickerOpen(false);
      }
    };
    document.addEventListener("mousedown", handleClickOutside);
    return () => document.removeEventListener("mousedown", handleClickOutside);
  }, [iconPickerOpen]);

  const isAuto = form.provider === "auto";
  const auto = providers.data?.providers.find((p) => p.id === "auto");
  const prov = providers.data?.providers.find((p) => p.id === form.provider);
  const cliAgents = providers.data?.cli_agents ?? [];
  const cli = cliAgents.find((a) => a.id === form.provider);
  // Runs the CLI (version, login), so only once a bot is on it; refetched on focus, e.g. after a login.
  const cliStatus = useQuery({ queryKey: ["cli-agent", cli?.id], queryFn: () => Api.getCliAgent(cli!.id), enabled: !!cli });
  const permission = form.model_settings.permission === "edit" ? "edit" : "read-only";
  // The model whose effort levels apply: the bot's own, or for "auto" whatever the server resolves to.
  const autoTarget = isAuto ? splitAutoDefault(auto?.default_model) : null;
  const effortProvider = isAuto ? autoTarget?.provider : form.provider;
  const effortModel = isAuto ? autoTarget?.model ?? "" : form.model;
  const effortCatalog = useQuery({
    queryKey: ["models", effortProvider], queryFn: () => Api.getModels(effortProvider!),
    enabled: !!effortProvider && hasCatalog(effortProvider), staleTime: 5 * 60_000,
  });
  const effortLevels = effortLevelsFor(effortCatalog.data?.models, effortModel);
  const effort = typeof form.model_settings.reasoning_effort === "string" ? form.model_settings.reasoning_effort : "";
  const setEffort = (v: string) => {
    const { reasoning_effort: _current, ...rest } = form.model_settings;
    set("model_settings", v ? { ...rest, reasoning_effort: v } : rest);
  };
  // effective_bot_profile runs a bot on its own provider and model; only a cloud bot whose provider has
  // no key falls back to the default OpenRouter model, when OpenRouter is configured.
  const configured = (id: string) => providers.data?.providers.find((p) => p.id === id)?.configured ?? false;
  const rerouted = !isAuto && !cli && form.provider !== "ollama" && form.provider !== "openrouter"
    && !configured(form.provider) && configured("openrouter");
  const grouped = groupTools(tools.data?.tools ?? []);
  const unavailable = unavailableGrants(form.tool_names, tools.data?.tools ?? []);
  const [openGroups, setOpenGroups] = useState<Record<string, boolean>>({});
  if (!isNew && bot.isLoading) return <Spinner />;

  return (
    <form className="mx-auto max-w-3xl space-y-5" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
      {isNew && <PageTitle>New bot</PageTitle>}
      <Card className="grid gap-4 sm:grid-cols-2">
        <SectionTitle className="sm:col-span-2">Identity</SectionTitle>
        <Field label="Name"><Input value={form.name} onChange={(e) => set("name", e.target.value)} required /></Field>
        <Field label="Handle" hint="Lowercase letters, digits, _ or -. This is the @handle people and other bots use."><Input value={form.handle} onChange={(e) => set("handle", e.target.value)} pattern="[a-z0-9_\-]{2,32}" required /></Field>
        <div className="sm:col-span-2"><Field label="Description" hint="Shown to other bots so they know when to hand work to this one."><Input value={form.description} onChange={(e) => set("description", e.target.value)} /></Field></div>
        <div className="sm:col-span-2"><Field label="Icon">
          <div ref={iconPickerRef}>
            {!iconPickerOpen ? (
              <button
                type="button"
                onClick={() => setIconPickerOpen(true)}
                className="flex h-11 w-11 items-center justify-center rounded-ui border border-line bg-canvas text-2xl transition-colors hover:bg-sunken"
                title="Click to change icon"
                aria-label="Change icon"
              >
                {botIconFor(form.icon).glyph}
              </button>
            ) : (
              <div className="grid grid-cols-8 gap-1 rounded-ui border border-line bg-canvas p-1.5 sm:grid-cols-10 md:grid-cols-12" role="radiogroup" aria-label="Icon">
                {BOT_ICONS.map((icon) => (
                  <button
                    key={icon.key}
                    type="button"
                    role="radio"
                    aria-checked={form.icon === icon.key}
                    aria-label={icon.label}
                    title={icon.label}
                    onClick={() => { set("icon", icon.key); setIconPickerOpen(false); }}
                    className={`flex h-9 w-9 items-center justify-center rounded-ui border text-lg transition-colors
                      ${form.icon === icon.key
                        ? "border-accent bg-accent/10"
                        : "border-transparent hover:bg-sunken"}`}
                  >
                    {icon.glyph}
                  </button>
                ))}
              </div>
            )}
          </div>
        </Field></div>
        <div className="sm:col-span-2"><Field label="Instructions" hint="The system prompt. Say what the bot is for, how it should work, and when to hand off."><Textarea rows={12} value={form.instructions} onChange={(e) => set("instructions", e.target.value)} className="font-sans text-[13.5px]" /></Field></div>
        <SectionTitle className="sm:col-span-2">Model</SectionTitle>
        <Field label="Provider" hint={cli ? `Runs the installed ${cli.label} CLI with the login you set up for it.` : "Auto picks whichever provider is configured on the server and keeps working if that changes."}>
          <Select value={form.provider} onChange={(e) => {
            const value = e.target.value;
            if (value === "auto") { setForm((f) => ({ ...f, provider: "auto", model: "" })); return; }
            const p = providers.data?.providers.find((x) => x.id === value);
            setForm((f) => ({ ...f, provider: value, model: p?.default_model ?? "" }));
          }}>
            <option value="auto">Auto (recommended){auto?.configured ? "" : " (no provider configured)"}</option>
            {providers.data?.providers.filter((p) => p.id !== "auto").map((p) => <option key={p.id} value={p.id}>{p.id}{p.configured ? "" : " (not configured)"}</option>)}
            {cliAgents.filter((a) => a.found || a.id === form.provider).map((a) => <option key={a.id} value={a.id}>{a.label}{a.found ? "" : " (not found)"}</option>)}
          </Select>
        </Field>
        {isAuto ? (
          <Field label="Model" hint="Chosen automatically from the configured provider.">
            <Input value={auto?.configured ? `auto (currently ${auto.default_model})` : "auto (no provider configured yet)"} disabled />
          </Field>
        ) : cli ? (
          <Field label="Model" hint="Passed to the CLI. Empty uses the CLI's own default.">
            <Input list="cli-models" value={form.model} onChange={(e) => set("model", e.target.value)} placeholder="CLI default" />
            <datalist id="cli-models">{cli.models.map((m) => <option key={m} value={m} />)}</datalist>
          </Field>
        ) : hasCatalog(form.provider) ? (
          <Field label="Model" hint="Pick from the catalog or type any model id.">
            <ModelPicker provider={form.provider} value={form.model} onChange={(v) => set("model", v)}
              suggested={prov?.models ?? []} suggestedLabel={form.provider === "ollama" ? "Installed" : "Suggested"} required />
          </Field>
        ) : (
          <Field label="Model" hint="Pick from the list or type any model id.">
            <Input list="models" value={form.model} onChange={(e) => set("model", e.target.value)} required />
            <datalist id="models">{prov?.models.map((m) => <option key={m} value={m} />)}</datalist>
          </Field>
        )}
        {effortLevels.length > 0 && (
          <Field label="Effort" hint="How much reasoning the model spends per step. Default lets the provider decide.">
            <Select aria-label="Effort" value={effortLevels.includes(effort) ? effort : ""} onChange={(e) => setEffort(e.target.value)}>
              <option value="">Default (provider decides)</option>
              {effortLevels.map((l) => <option key={l} value={l}>{l}</option>)}
            </Select>
          </Field>
        )}
        {cli && (
          <>
            <Field label="Access" hint={permission === "edit"
              ? "Reads and changes files in the thread's working directory. Runs no commands."
              : "Reads files in the thread's working directory. Changes nothing, runs no commands."}>
              <Select aria-label="Access" value={permission} onChange={(e) => set("model_settings", { ...form.model_settings, permission: e.target.value })}>
                <option value="read-only">Read only</option>
                <option value="edit">Read and edit files</option>
              </Select>
            </Field>
            <Hint className={`text-xs sm:col-span-2${cliStatus.data?.problem ? " text-warn" : ""}`}>
              {cliStatus.isLoading ? `Checking ${cli.label}…`
                : cliStatus.data?.problem ? withCode(cliStatus.data.problem)
                : cliStatus.data ? `${cli.label} ${cliStatus.data.version} at ${cliStatus.data.path}, ${cliStatus.data.logged_in ? "logged in" : "login state unknown"}.`
                : `Could not check ${cli.label}.`}
            </Hint>
          </>
        )}
        {rerouted && (
          <Hint className="text-xs text-warn sm:col-span-2">
            No {form.provider} key is configured, so this bot runs on the default OpenRouter model from Settings. This model is saved and used once a {form.provider} key is added.
          </Hint>
        )}
        <div className="space-y-2 sm:col-span-2">
          <Toggle checked={form.memory_enabled} onChange={(v) => set("memory_enabled", v)}>Background memory extraction</Toggle>
          {supportsWebSearch(form.provider, auto?.default_model) && (
            <div>
              <Toggle checked={form.model_settings.web_search === true} onChange={(v) => set("model_settings", { ...form.model_settings, web_search: v })}>Web search <span className="font-sans text-xs text-muted">(provider-hosted)</span></Toggle>
              <Hint className={`text-xs${form.model_settings.web_search === true ? " text-warn" : ""}`}>
                Raises cost: the provider can charge for each search, and results add prompt tokens that are not cached. Search fees are not included in the run cost shown in OpenBot. Turn it on only for bots that need the web.
              </Hint>
            </div>
          )}
          <Toggle checked={form.enabled} onChange={(v) => set("enabled", v)}>Enabled</Toggle>
        </div>
      </Card>
      {cli ? (
        <Card className="space-y-3">
          <SectionTitle>Tools</SectionTitle>
          <Hint className="text-xs">{cli.label} works with its own file tools at the access level above. OpenBot's tools, skills and MCP servers are not available inside it.</Hint>
        </Card>
      ) : (
        <>
          <Card className="space-y-3">
            <SectionTitle>Tools</SectionTitle>
            <Hint className="text-xs">Core tools (ask_human, list_bots, memory, history recall) are always available.</Hint>
            <p className="rounded-ui border border-warn/40 border-l-2 border-l-warn bg-warn/[0.06] px-3 py-2 font-sans text-xs leading-relaxed text-fg"><span className="font-mono text-warn">run_shell</span> runs any command the bot asks for. By default it does so <span className="font-semibold">on the host as the server user</span>, with access to the whole filesystem and the server environment — including your provider API keys — unless <span className="font-mono">SHELL_USER</span> is set. An opt-in container mode (<span className="font-mono">OPENBOT_SHELL_DOCKER=1</span>, environment only) confines each command to a per-thread container, and applies <span className="font-mono">patch_file</span>'s diffs in that same container; with the mode off both run on the host. It is not a full confinement either, and the file tools remain confined to the workspace.</p>
            {tools.data?.errors.map((e) => <p key={e.file} className="text-xs text-danger">{e.file}: {e.error}</p>)}
            <div className="divide-y divide-line">
              {grouped.flat.map((t) => <ToolRow key={t.name} name={t.name} label={t.name} description={t.description} on={form.tool_names.includes(t.name)} approval={form.approval_tools.includes(t.name)} onToggle={() => toggleTool(t.name)} onToggleApproval={() => toggleApproval(t.name)} />)}
            </div>
            {grouped.servers.length > 0 && (
              <>
                <SectionTitle className="pt-2">MCP servers</SectionTitle>
                <Hint className="text-xs">Grant a whole server, or expand it and pick tools. Only connected servers list their tools; grants for a server that is disabled or down are kept and shown below so you can remove them.</Hint>
                <div className="divide-y divide-line">
                  {grouped.servers.map((g) => {
                    const names = g.tools.map((t) => t.name);
                    const state = groupState(names, form.tool_names);
                    const expanded = !!openGroups[g.server];
                    return (
                      <div key={g.server} className="py-2">
                        <div className="flex items-center gap-3">
                          <input type="checkbox" checked={state === "all"} ref={(el) => { if (el) el.indeterminate = state === "some"; }}
                            onChange={() => setForm((f) => ({ ...f, ...toggleGroup(f, names) }))} aria-label={`All ${g.server} tools`} />
                          <button type="button" className="flex min-w-0 flex-1 items-center gap-2 text-left" aria-expanded={expanded} onClick={() => setOpenGroups((o) => ({ ...o, [g.server]: !expanded }))}>
                            <span className="text-[13px]">{g.server}</span>
                            <span className="text-xs text-muted">{state === "all" ? `all ${names.length}` : state === "some" ? `${names.filter((n) => form.tool_names.includes(n)).length} of ${names.length}` : `${names.length}`} tools</span>
                            <span className="ml-auto text-faint">{expanded ? <ChevronDownIcon className="h-3.5 w-3.5" /> : <ChevronRightIcon className="h-3.5 w-3.5" />}</span>
                          </button>
                        </div>
                        {expanded && <div className="ml-6 divide-y divide-line/60">{g.tools.map((t) => <ToolRow key={t.name} name={t.name} label={toolLabel(g.server, t.name)} description={t.description} on={form.tool_names.includes(t.name)} approval={form.approval_tools.includes(t.name)} onToggle={() => toggleTool(t.name)} onToggleApproval={() => toggleApproval(t.name)} />)}</div>}
                      </div>
                    );
                  })}
                </div>
              </>
            )}
            {unavailable.length > 0 && (
              <>
                <SectionTitle className="pt-2">Granted but currently unavailable</SectionTitle>
                <Hint className="text-xs">These tools are granted to the bot but their server is not connected right now. They come back when it is; untick to remove the grant.</Hint>
                <div className="divide-y divide-line">
                  {unavailable.map((n) => <ToolRow key={n} name={n} label={n} description="not available right now" on approval={form.approval_tools.includes(n)} onToggle={() => toggleTool(n)} onToggleApproval={() => toggleApproval(n)} />)}
                </div>
              </>
            )}
          </Card>
          <Card>
            <SectionTitle>Skills</SectionTitle>
            <Hint className="text-xs">Enable skills to give this bot specialized, on-demand instructions. A skill's name and description are added to the prompt; the bot loads the full instructions with load_skill when a task matches.</Hint>
            {(skills.data?.skills.length ?? 0) === 0 ? (
              <Hint className="text-xs">No skills found. Drop a SKILL.md (name + description front matter) under skills/ in the workspace, e.g. skills/git-rebase/SKILL.md.</Hint>
            ) : (
              <div className="divide-y divide-line">
                {skills.data!.skills.map((s) => (
                  <Toggle key={s.id} checked={form.skill_names.includes(s.id)} onChange={() => toggleSkill(s.id)}>
                    <span className="min-w-0">
                      <span className="font-medium text-fg">{s.id}</span>
                      <span className="block text-xs text-muted">{s.description}</span>
                    </span>
                  </Toggle>
                ))}
              </div>
            )}
          </Card>
        </>
      )}
      <ErrorText error={save.error ?? remove.error} />
      <div className="flex gap-2">
        <Button type="submit" disabled={save.isPending}>{isNew ? "Create bot" : "Save"}</Button>
        <Button type="button" variant="secondary" onClick={() => nav("/bots")}>Cancel</Button>
        {!isNew && <Button type="button" variant="danger" className="ml-auto" onClick={() => confirm("Delete this bot?") && remove.mutate()}>Delete bot</Button>}
      </div>
    </form>
  );
}
