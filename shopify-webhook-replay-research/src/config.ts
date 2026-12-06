/**
 * Configuration and safety defaults.
 *
 * Safety-relevant settings are validated here AND enforced in the engine:
 * a config typo cannot silently turn on live mutations, because the engine
 * requires an explicit `execute` flag in addition to a valid attestation and
 * allowlists. Loopback binding is mandatory.
 */
import { existsSync, readFileSync } from "node:fs";
import { normalizeShop, parseShopList, requireEnv } from "./lib.js";
import { REQUIRED_STATEMENT, signAttestation, type AttestationPayload } from "./security.js";
import type { Attestation, Mode } from "./types.js";

export { REQUIRED_STATEMENT };

export interface ResearchConfig {
  researchId: string;
  mode: Mode;
  webhookSecret: string;
  captureSecret: string;
  attestationSecret: string;
  attestation: Attestation;
  captureDbPath: string;
  auditLogPath: string;
  evidenceDir: string;
  sourceAllowlist: Set<string>;
  targetAllowlist: Set<string>;
  /** Loopback only: the capture server must not be exposed publicly. */
  bindHost: string;
  port: number;
  /** Minimum spacing between two mutations, so a target store is not hammered. */
  minMutationIntervalMs: number;
  /** The demo performs at most 2 mutations (change + restore) on ONE variant. */
  maxMutationsPerReplay: number;
  /** Only this variant may ever be mutated, and only to `targetPrice`. */
  variantId: string;
  targetPrice: string;
  /** Used to build the OAuth authorize URL shown to the operator. */
  oauthApiKey: string;
  oauthHostName: string;
}

export class ConfigError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ConfigError";
  }
}

function optional(env: NodeJS.ProcessEnv, name: string, fallback: string): string {
  const value = env[name];
  return value && value.trim().length > 0 ? value : fallback;
}

function positiveInt(env: NodeJS.ProcessEnv, name: string, fallback: number, min: number, max: number): number {
  const raw = optional(env, name, String(fallback));
  const value = Number(raw);
  if (!Number.isInteger(value) || value < min || value > max) {
    throw new ConfigError(`${name} must be an integer between ${min} and ${max}, got ${raw}`);
  }
  return value;
}

function money(value: string, name: string): string {
  if (!/^\d+(\.\d{1,2})?$/.test(value)) throw new ConfigError(`${name} must look like 19.99, got ${value}`);
  return Number(value).toFixed(2);
}

export function readAttestation(path: string): Attestation {
  if (!existsSync(path)) throw new ConfigError(`attestation file not found at ${path}`);
  const parsed = JSON.parse(readFileSync(path, "utf8")) as Partial<Attestation>;
  const required: (keyof Attestation)[] = [
    "statement",
    "researchId",
    "operator",
    "sourceShops",
    "targetShops",
    "issuedAt",
    "signature",
  ];
  for (const key of required) {
    if (parsed[key] === undefined) throw new ConfigError(`attestation is missing "${key}"`);
  }
  if (!Array.isArray(parsed.sourceShops) || !Array.isArray(parsed.targetShops)) {
    throw new ConfigError("attestation sourceShops/targetShops must be arrays");
  }
  return parsed as Attestation;
}

/**
 * Builds an attestation from an operator payload and signs it. Exposed as a
 * script so the operator never hand-writes the signature (a hand-edited
 * attestation is exactly what `verifyAttestation` rejects).
 */
export function buildAttestation(payload: AttestationPayload, secret: string): Attestation {
  if (payload.statement !== REQUIRED_STATEMENT) {
    throw new ConfigError("attestation statement must equal the required authorization text");
  }
  return { ...payload, signature: signAttestation(payload, secret) };
}

export function loadConfig(env: NodeJS.ProcessEnv = process.env): ResearchConfig {
  const mode = optional(env, "SHOPIFY_MODE", "mock") as Mode;
  if (mode !== "mock" && mode !== "live") throw new ConfigError("SHOPIFY_MODE must be mock or live");

  const sourceAllowlist = new Set(parseShopList(env.RESEARCH_SOURCE_SHOPS));
  const targetAllowlist = new Set(parseShopList(env.RESEARCH_TARGET_SHOPS));
  if (sourceAllowlist.size === 0) throw new ConfigError("RESEARCH_SOURCE_SHOPS must name at least one source shop");
  if (targetAllowlist.size === 0) throw new ConfigError("RESEARCH_TARGET_SHOPS must name at least one target shop");

  const bindHost = optional(env, "RESEARCH_BIND_HOST", "127.0.0.1");
  if (!["127.0.0.1", "localhost", "::1"].includes(bindHost)) {
    throw new ConfigError(`RESEARCH_BIND_HOST must be loopback, got ${bindHost}`);
  }

  const attestationSecret = requireEnv(env, "ATTESTATION_SECRET");
  const attestationPath = optional(env, "RESEARCH_ATTESTATION_PATH", "data/attestation.json");
  const attestation = readAttestation(attestationPath);
  // Fail fast on an obviously wrong attestation; the engine re-verifies per replay.
  if (attestation.statement !== REQUIRED_STATEMENT) {
    throw new ConfigError("attestation statement does not match the required research authorization text");
  }
  if (!attestation.targetShops.map(normalizeShop).some((shop) => targetAllowlist.has(shop))) {
    throw new ConfigError("no attestation target shop overlaps RESEARCH_TARGET_SHOPS; replay would be refused");
  }
  if (mode === "live") {
    // Live mode needs real credentials. Absent these, the run stays in mock mode
    // and the report marks two-store verification as BLOCKED.
    requireEnv(env, "SHOPIFY_API_KEY");
    requireEnv(env, "SHOPIFY_API_SECRET");
    // The Admin API token is deliberately NOT read from the environment: scripts/replay.ts
    // takes it per shop from `data/sessions.json` via SessionStore, so a global fallback
    // would be a second, silently-diverging source of truth.
  }

  const port = positiveInt(env, "RESEARCH_PORT", 8787, 1, 65535);
  const oauthApiKey = optional(env, "SHOPIFY_API_KEY", "");
  const oauthHostName = optional(env, "RESEARCH_HOST_NAME", `${bindHost}:${port}`);

  return {
    researchId: requireEnv(env, "RESEARCH_ID"),
    mode,
    webhookSecret: requireEnv(env, "SHOPIFY_WEBHOOK_SECRET"),
    captureSecret: requireEnv(env, "CAPTURE_SECRET"),
    attestationSecret,
    attestation,
    captureDbPath: optional(env, "RESEARCH_CAPTURE_DB", "data/captures.db"),
    auditLogPath: optional(env, "RESEARCH_AUDIT_LOG", "data/audit.ndjson"),
    evidenceDir: optional(env, "RESEARCH_EVIDENCE_DIR", "artifacts/demo"),
    sourceAllowlist,
    targetAllowlist,
    bindHost,
    port,
    minMutationIntervalMs: positiveInt(env, "RESEARCH_MIN_MUTATION_INTERVAL_MS", 500, 100, 60_000),
    maxMutationsPerReplay: positiveInt(env, "RESEARCH_MAX_MUTATIONS_PER_REPLAY", 2, 1, 2),
    variantId: optional(env, "RESEARCH_VARIANT_ID", "gid://shopify/ProductVariant/1"),
    targetPrice: money(optional(env, "RESEARCH_TARGET_PRICE", "19.99"), "RESEARCH_TARGET_PRICE"),
    oauthApiKey,
    oauthHostName,
  };
}
