#!/usr/bin/env node
/**
 * Replays a captured delivery at the authorized target shop.
 *
 * Dry run is the default; `--execute` is required before anything is written,
 * and even then the only action is a single variant price change followed by a
 * verified restore. Refusals (off-allowlist target, bad attestation, altered
 * body, wrong secret) are printed as verdicts, not thrown away.
 *
 * Usage:
 *   npm run replay                       # dry run on the latest capture
 *   npm run replay -- --execute          # perform the reversible price change
 *   npm run replay -- --capture cap_ab12 # a specific capture id
 */
import { loadConfig } from "../src/config.js";
import { AuditLog } from "../src/audit.js";
import { CaptureStore } from "../src/store.js";
import { SessionStore } from "../src/session.js";
import { LiveShopClient } from "../src/live-shop.js";
import { MockShopClient } from "../src/mock-shop.js";
import { PacingGate } from "../src/pacing.js";
import { ReplayEngine, describeMode } from "../src/replay.js";
import { optionalEnv } from "../src/lib.js";
import type { ShopClient } from "../src/types.js";

function argValue(name: string): string | undefined {
  const index = process.argv.indexOf(name);
  return index >= 0 ? process.argv[index + 1] : undefined;
}

function buildClient(config: ReturnType<typeof loadConfig>): ShopClient {
  if (config.mode === "mock") {
    // Offline rehearsal: the same interface, in memory, no network.
    const price = optionalEnv(process.env, "RESEARCH_MOCK_PRICE", "42.00");
    return new MockShopClient(config.targetAllowlist.values().next().value ?? "target.myshopify.com", [
      { variantId: config.variantId, productId: "gid://shopify/Product/1", price },
    ]);
  }
  const target = [...config.targetAllowlist][0];
  if (!target) throw new Error("RESEARCH_TARGET_SHOPS must name the live target shop");
  const session = new SessionStore("data/sessions.json").get(target);
  if (!session) {
    throw new Error(`no stored session for ${target}; install the app on it first (see README)`);
  }
  return new LiveShopClient(target, session.accessToken);
}

async function main(): Promise<number> {
  const config = loadConfig();
  const execute = process.argv.includes("--execute");
  const captureId = argValue("--capture");

  const store = new CaptureStore(config.captureDbPath, config.captureSecret);
  const audit = new AuditLog(config.auditLogPath);
  try {
    const id = captureId ?? store.list(config.researchId)[0]?.id;
    if (!id) throw new Error(`no captures stored for research ${config.researchId} in ${config.captureDbPath}`);
    const capture = store.get(id);
    if (!capture) throw new Error(`capture ${id} not found`);

    const target = argValue("--target") ?? [...config.targetAllowlist][0];
    if (!target) throw new Error("RESEARCH_TARGET_SHOPS must name the target shop");

    console.log(`Shopify webhook-replay research - replay`);
    console.log(`  mode          : ${describeMode(config.mode, execute)}`);
    console.log(`  capture       : ${capture.id} (source ${capture.headers.shopDomain}, topic ${capture.headers.topic})`);
    console.log(`  target        : ${target}`);
    console.log(`  variant       : ${config.variantId} -> ${config.targetPrice} then restore`);
    console.log(`  pacing        : >= ${config.minMutationIntervalMs}ms between writes, max ${config.maxMutationsPerReplay} writes\n`);

    const engine = new ReplayEngine({
      config,
      audit,
      pacing: new PacingGate({
        minIntervalMs: config.minMutationIntervalMs,
        maxMutations: config.maxMutationsPerReplay,
      }),
    });

    const report = await engine.replay({ capture, targetShop: target, client: buildClient(config), execute });

    console.log(`verdict: ${report.verdict.accepted ? "ACCEPTED" : "REJECTED"} (${report.dryRun ? "dry-run" : "execute"})`);
    for (const check of report.verdict.checks) {
      console.log(`  ${check.passed ? "PASS" : "FAIL"}  ${check.name}: ${check.detail}`);
    }
    for (const mutation of report.mutations) {
      console.log(
        `  ${mutation.dryRun ? "would " : ""}${mutation.action}: ${mutation.beforePrice} -> ${mutation.plannedPrice} ` +
          `(readback ${mutation.afterPrice}, verified ${String(mutation.verified)})`,
      );
    }
    console.log(`restore verified: ${String(report.restoreVerified)}`);
    if (config.mode === "mock") {
      console.log(`\nNOTE: mock mode. Live two-store verification stays BLOCKED until SHOPIFY_MODE=live and real`);
      console.log(`      test-store credentials are configured.`);
    }
    return report.verdict.accepted ? 0 : 2;
  } finally {
    store.close();
  }
}

try {
  process.exitCode = await main();
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
}
