#!/usr/bin/env node
/**
 * Deterministic offline demo: the full hypothesis test with no network access.
 *
 * It runs a real loopback HTTP capture server, captures a genuinely signed
 * delivery from the source shop, replays it at the target shop through a mock
 * Admin API, and records the negative cases (tampered body, wrong secret,
 * off-allowlist target). Evidence is written to `artifacts/demo/` with a
 * SHA-256 digest.
 *
 * What it does NOT do: contact Shopify. Live two-store verification needs real
 * credentials and is reported as BLOCKED, never as done.
 *
 * Usage: npm run demo
 */
import { runE2e, summarizeReports } from "../src/e2e.js";
import { describeMode } from "../src/replay.js";

async function main(): Promise<number> {
  const result = await runE2e({ evidenceDir: "artifacts/demo" });
  try {
    console.log("=".repeat(78));
    console.log("Shopify webhook-replay research - deterministic offline demo");
    console.log(`mode: ${describeMode("mock", true)}`);
    console.log("=".repeat(78));
    console.log("\nReplays:");
    for (const line of summarizeReports(result.reports)) console.log(`  ${line}`);

    const execute = result.reports[0];
    console.log("\nExecute replay checks:");
    for (const check of execute?.verdict.checks ?? []) {
      console.log(`  ${check.passed ? "PASS" : "FAIL"}  ${check.name}: ${check.detail}`);
    }

    const restore = execute?.mutations.find((mutation) => mutation.action === "price_restore");
    console.log("\nReversible action:");
    console.log(`  price change verified : ${String(execute?.mutations[0]?.verified ?? false)}`);
    console.log(`  restore verified      : ${String(Boolean(restore?.verified))}`);
    if (restore) console.log(`  price after run       : ${restore.afterPrice}`);

    console.log("\nHypothesis:");
    console.log(`  ${result.hypothesis.statement}`);
    console.log(`  supported locally: ${String(result.hypothesis.supportedLocally)}`);
    console.log(`  why: ${result.hypothesis.why}`);

    console.log("\nLive two-store verification: BLOCKED");
    console.log("  no real Shopify test-store credentials are configured in this environment;");
    console.log("  the mock Admin API cannot witness Shopify's own signature or tenant selection.");

    if (result.evidence) {
      console.log("\nEvidence:");
      console.log(`  file   : ${result.evidence.path}`);
      console.log(`  sha256 : ${result.evidence.sha256}`);
      console.log(`  bytes  : ${result.evidence.bytes}`);
    }
    console.log(`\nAudit lines written: ${result.auditLines}`);
    return result.hypothesis.supportedLocally ? 0 : 1;
  } finally {
    result.cleanup();
  }
}

try {
  process.exitCode = await main();
} catch (error) {
  console.error(error instanceof Error ? error.stack ?? error.message : String(error));
  process.exitCode = 1;
}
