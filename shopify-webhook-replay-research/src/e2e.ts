/**
 * Deterministic end-to-end proof.
 *
 * This is the artifact that answers the research question. It runs the full
 * pipeline against a real local HTTP capture server and an in-process mock
 * Admin API, with two distinct shops:
 *
 *   source-shop.myshopify.com  -> delivery is signed here, then captured
 *   target-shop.myshopify.com  -> delivery is REPLAYED here under its own session
 *
 * It proves the mechanism (body-only HMAC + unsigned tenant header) end to
 * end, and it proves the safety rails actually refuse things: tampered body,
 * wrong secret, off-allowlist target.
 *
 * It does NOT prove that a live merchant store is affected. That requires real
 * credentials and is reported as BLOCKED until a live two-store run happens.
 */
import { createHmac } from "node:crypto";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { AuditLog } from "./audit.js";
import { buildEvidence, writeEvidence, type WrittenEvidence } from "./evidence.js";
import { startServer } from "./http.js";
import { normalizeShop } from "./lib.js";
import { MockShopClient } from "./mock-shop.js";
import { PacingGate } from "./pacing.js";
import { ReplayEngine } from "./replay.js";
import { REQUIRED_STATEMENT, signAttestation } from "./security.js";
import { createCaptureHandler, signDelivery } from "./server.js";
import { CaptureStore } from "./store.js";
import type { Attestation, ReplayReport } from "./types.js";

export const SOURCE_SHOP = "source-shop.myshopify.com";
export const TARGET_SHOP = "target-shop.myshopify.com";
export const WEBHOOK_SECRET = "shpss_research_webhook_secret";
export const CAPTURE_SECRET = "research-capture-secret";
export const ATTESTATION_SECRET = "research-attestation-secret";
export const VARIANT_ID = "gid://shopify/ProductVariant/4242";
export const ORIGINAL_PRICE = "42.00";

export interface E2eResult {
  reports: ReplayReport[];
  evidence: WrittenEvidence | null;
  auditLines: number;
  /** The single question the run answers, and the answer. */
  hypothesis: {
    statement: string;
    supportedLocally: boolean;
    why: string;
  };
  cleanup: () => void;
}

function attestationFor(researchId: string, container: string[], extra?: Partial<Attestation>): Attestation {
  const payload = {
    statement: REQUIRED_STATEMENT,
    researchId,
    operator: "research-operator@example.com",
    sourceShops: [SOURCE_SHOP],
    targetShops: [TARGET_SHOP],
    issuedAt: "2025-01-01T00:00:00.000Z",
    ...extra,
  };
  return { ...payload, signature: signAttestation(payload, ATTESTATION_SECRET) };
}

export async function runE2e(options: { evidenceDir?: string; keepArtifacts?: boolean } = {}): Promise<E2eResult> {
  const researchId = "research-webhook-replay-e2e";
  const workDir = mkdtempSync(join(tmpdir(), "shopify-replay-e2e-"));
  const auditPath = join(workDir, "audit.ndjson");
  const dbPath = join(workDir, "captures.db");

  const audit = new AuditLog(auditPath);
  const store = new CaptureStore(dbPath, CAPTURE_SECRET);
  const sessionsPath = join(workDir, "sessions.json");
  const { SessionStore } = await import("./session.js");
  const sessions = new SessionStore(sessionsPath);

  const attestation = attestationFor(researchId, []);
  const config = {
    researchId,
    mode: "mock" as const,
    webhookSecret: WEBHOOK_SECRET,
    captureSecret: CAPTURE_SECRET,
    attestationSecret: ATTESTATION_SECRET,
    attestation,
    captureDbPath: dbPath,
    auditLogPath: auditPath,
    evidenceDir: options.evidenceDir ?? "artifacts/demo",
    sourceAllowlist: new Set([SOURCE_SHOP]),
    targetAllowlist: new Set([TARGET_SHOP]),
    bindHost: "127.0.0.1",
    port: 0,
    minMutationIntervalMs: 500,
    maxMutationsPerReplay: 2,
    variantId: VARIANT_ID,
    targetPrice: "19.99",
    oauthApiKey: "research-api-key",
    oauthHostName: "127.0.0.1:8787",
  };

  // Real local HTTP capture server on a loopback ephemeral port.
  const handler = createCaptureHandler({ config, store, audit, sessions });
  let port = 0;
  const probe = await startServer(handler, { host: "127.0.0.1", port });
  port = Number(new URL(probe.url).port);
  config.port = port;

  const cleanup = () => {
    store.close();
    void probe.close();
    rmSync(workDir, { recursive: true, force: true });
  };

  const targetClient = new MockShopClient(TARGET_SHOP, [
    { variantId: VARIANT_ID, productId: "gid://shopify/Product/1", price: ORIGINAL_PRICE },
  ]);
  const pacing = new PacingGate({ minIntervalMs: 1, maxMutations: 2, sleep: async () => {}, now: () => Date.now() });
  const engine = new ReplayEngine({ config, audit, pacing });

  // ---- 1. Capture a genuinely signed delivery from the source shop ----
  const delivery = signDelivery(
    {
      id: 9001,
      title: "Research Test Product",
      variants: [{ id: 4242, price: ORIGINAL_PRICE }],
      customer: { email: "shopper@example.com", first_name: "Ada", last_name: "Lovelace" },
      admin_api_access_token: "shpat_should_not_persist",
    },
    WEBHOOK_SECRET,
    { shop: SOURCE_SHOP, topic: "products/update" },
  );

  const captureResponse = await fetch(`${probe.url}/webhooks/shopify`, {
    method: "POST",
    headers: { ...delivery.headers, "content-length": String(Buffer.byteLength(delivery.rawBody)) },
    body: delivery.rawBody,
  });
  const capturedBody = (await captureResponse.json()) as { captureId?: string };
  const captureId = capturedBody.captureId;
  if (!captureId) throw new Error(`capture failed: ${JSON.stringify(capturedBody)}`);

  // ---- 2. Replay it at the authorized target shop (execute path) ----
  const captured = store.get(captureId);
  if (!captured) throw new Error("captured delivery could not be read back");

  const executeReport = await engine.replay({
    capture: captured,
    targetShop: TARGET_SHOP,
    client: targetClient,
    execute: true,
  });

  // ---- 3. Dry run as the default: must not write ----
  const dryClient = new MockShopClient(TARGET_SHOP, [
    { variantId: VARIANT_ID, productId: "gid://shopify/Product/1", price: ORIGINAL_PRICE },
  ]);
  const dryPacing = new PacingGate({ minIntervalMs: 1, maxMutations: 2, sleep: async () => {}, now: () => Date.now() });
  const dryReport = await new ReplayEngine({ config, audit, pacing: dryPacing }).replay({
    capture: captured,
    targetShop: TARGET_SHOP,
    client: dryClient,
    execute: false,
  });

  // ---- 4. Negative cases: the rails must actually refuse ----
  const tampered = { ...captured, rawBody: captured.rawBody.replace(ORIGINAL_PRICE, "0.01") };
  const tamperedReport = await engine.replay({
    capture: tampered,
    targetShop: TARGET_SHOP,
    client: new MockShopClient(TARGET_SHOP, [{ variantId: VARIANT_ID, productId: "gid://shopify/Product/1", price: ORIGINAL_PRICE }]),
    execute: true,
  });

  const wrongSecretEngine = new ReplayEngine({
    config: { ...config, webhookSecret: "shpss_wrong_secret" },
    audit,
    pacing: new PacingGate({ minIntervalMs: 1, maxMutations: 2, sleep: async () => {}, now: () => Date.now() }),
  });
  const wrongHmacReport = await wrongSecretEngine.replay({
    capture: captured,
    targetShop: TARGET_SHOP,
    client: new MockShopClient(TARGET_SHOP, [{ variantId: VARIANT_ID, productId: "gid://shopify/Product/1", price: ORIGINAL_PRICE }]),
    execute: true,
  });

  const offAllowlistReport = await engine.replay({
    capture: captured,
    targetShop: "unauthorized-shop.myshopify.com",
    client: new MockShopClient(TARGET_SHOP, [{ variantId: VARIANT_ID, productId: "gid://shopify/Product/1", price: ORIGINAL_PRICE }]),
    execute: true,
  });

  const reports = [executeReport, dryReport, tamperedReport, wrongHmacReport, offAllowlistReport];

  // ---- 5. Evidence ----
  const hypothesisSupported =
    executeReport.verdict.accepted &&
    executeReport.verdict.checks.every((check) => check.passed) &&
    executeReport.restoreVerified &&
    dryClient.writes() === 0 &&
    !tamperedReport.verdict.accepted &&
    !wrongHmacReport.verdict.accepted &&
    !offAllowlistReport.verdict.accepted;

  const evidence = writeEvidence(
    options.evidenceDir ?? "artifacts/demo",
    buildEvidence({
      researchId,
      mode: "mock",
      reports,
      auditTail: [`${audit.lines} audit lines written to ${auditPath}`],
      liveTwoStoreVerified: false,
      blockedReason:
        "BLOCKED: no live Shopify test-store credentials in this environment, so the two-store replay was verified against a deterministic mock Admin API only.",
    }),
  );

  return {
    reports,
    evidence,
    auditLines: audit.lines,
    hypothesis: {
      statement:
        "Shopify webhook HMAC authenticates only the request body, while X-Shopify-Shop-Domain selects the tenant/session.",
      supportedLocally: hypothesisSupported,
      why: hypothesisSupported
        ? "the signed source-shop delivery verified body-only, the receiver took the tenant from the unsigned header, and the target store executed the scoped action then verified the restore"
        : "one or more checks failed; see reports[].verdict.checks",
    },
    cleanup,
  };
}

/** Used by scripts/demo.ts to print a compact, honest summary. */
export function summarizeReports(reports: ReplayReport[]): string[] {
  return reports.map((report) => {
    const failed = report.verdict.checks.filter((check) => !check.passed).map((check) => check.name);
    const mode = report.dryRun ? "dry-run" : "execute";
    return `${report.captureId} -> ${normalizeShop(report.targetShop)} [${mode}] accepted=${report.verdict.accepted} restoreVerified=${report.restoreVerified} failedChecks=${failed.join(",") || "none"}`;
  });
}

/** Local helper so the E2E can prove a wrong signature is rejected cheaply. */
export function wrongHmacFor(rawBody: string): string {
  return createHmac("sha256", "not-the-secret").update(rawBody).digest("base64");
}
