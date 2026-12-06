/**
 * Replay engine tests: the hypothesis and the safety rails.
 *
 * These are the required proofs:
 *   - a valid replay is accepted against a different shop than it was signed for
 *   - an altered body / wrong HMAC is rejected
 *   - an off-allowlist or unattested target is refused
 *   - a dry run causes no mutation
 *   - the execute path verifies both the price change and the restore
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";
import { ReplayEngine } from "../src/replay.js";
import { checkAllowlist, verifyAttestation } from "../src/security.js";
import {
  ATTEST_SECRET,
  BASE_PRICE,
  makeAttestation,
  makeCapture,
  makeFixture,
  makeTestPacing,
  OTHER,
  RESEARCH_ID,
  SOURCE,
  TARGET,
  TEST_PRICE,
  VARIANT,
} from "./fixtures.js";
import type { Attestation } from "../src/types.js";

function engineFor(fixture: ReturnType<typeof makeFixture>) {
  return new ReplayEngine({ config: fixture.config, audit: fixture.audit, pacing: fixture.pacing });
}

describe("authorization gate", () => {
  it("accepts allowlisted, distinct source and target shops", () => {
    const result = checkAllowlist(SOURCE, TARGET, new Set([SOURCE]), new Set([TARGET]));
    assert.equal(result.ok, true, result.reason);
  });

  it("refuses a target that is not on the target allowlist", () => {
    const result = checkAllowlist(SOURCE, OTHER, new Set([SOURCE]), new Set([TARGET]));
    assert.equal(result.ok, false);
    assert.match(result.reason, /RESEARCH_TARGET_SHOPS/);
  });

  it("refuses a source that is not on the source allowlist", () => {
    const result = checkAllowlist(OTHER, TARGET, new Set([SOURCE]), new Set([TARGET]));
    assert.equal(result.ok, false);
  });

  it("refuses a same-shop replay, which would not test cross-tenant acceptance", () => {
    const result = checkAllowlist(SOURCE, SOURCE, new Set([SOURCE]), new Set([TARGET, SOURCE]));
    assert.equal(result.ok, false);
    assert.match(result.reason, /must differ/);
  });

  it("verifies a correctly signed attestation", () => {
    const attestation = makeAttestation();
    const result = verifyAttestation(attestation, ATTEST_SECRET, RESEARCH_ID, TARGET);
    assert.equal(result.ok, true, result.reason);
  });

  it("refuses a hand-edited attestation (signature no longer matches)", () => {
    const attestation = makeAttestation();
    const tampered: Attestation = { ...attestation, targetShops: [TARGET, OTHER] };
    const result = verifyAttestation(tampered, ATTEST_SECRET, RESEARCH_ID, TARGET);
    assert.equal(result.ok, false);
    assert.match(result.reason, /signature/);
  });

  it("refuses an attestation issued for a different research id", () => {
    const result = verifyAttestation(makeAttestation(), ATTEST_SECRET, "some-other-research", TARGET);
    assert.equal(result.ok, false);
  });

  it("refuses an attestation that does not name the target shop", () => {
    const result = verifyAttestation(makeAttestation(), ATTEST_SECRET, RESEARCH_ID, OTHER);
    assert.equal(result.ok, false);
    assert.match(result.reason, /does not name target shop/);
  });

  it("refuses an attestation whose statement was reworded", () => {
    const attestation = makeAttestation({ statement: "I promise this is fine." });
    const result = verifyAttestation(attestation, ATTEST_SECRET, RESEARCH_ID, TARGET);
    assert.equal(result.ok, false);
  });
});

describe("replay of a source-shop delivery at the target shop", () => {
  it("accepts a valid replay and proves the body-only HMAC + unsigned domain mechanism", async () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store); // signed for SOURCE
    const report = await engineFor(fixture).replay({
      capture,
      targetShop: TARGET, // delivered to a different shop
      client: fixture.targetClient,
      execute: false,
    });

    assert.equal(report.verdict.accepted, true, JSON.stringify(report.verdict.checks, null, 2));
    assert.equal(report.sourceShop, SOURCE);
    assert.equal(report.targetShop, TARGET);
    assert.equal(report.attestationVerified, true);

    const names = report.verdict.checks.map((check) => check.name);
    assert.deepEqual(names, [
      "allowlist",
      "attestation",
      "body-sha256",
      "body-only-hmac",
      "shopify-sdk-hmac",
      "unsigned-domain-selects-tenant",
    ]);
    assert.equal(
      report.verdict.checks.every((check) => check.passed),
      true,
    );
    fixture.store.close();
  });

  it("rejects a replay whose captured body was altered after capture", async () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store);
    const tampered = { ...capture, rawBody: capture.rawBody.replace(BASE_PRICE, "0.01") };

    const report = await engineFor(fixture).replay({
      capture: tampered,
      targetShop: TARGET,
      client: fixture.targetClient,
      execute: true,
    });

    assert.equal(report.verdict.accepted, false);
    assert.equal(report.mutations.length, 0);
    const failed = report.verdict.checks.filter((check) => !check.passed).map((check) => check.name);
    assert.ok(failed.includes("body-sha256"), `expected body-sha256 to fail, got ${failed.join(",")}`);
    assert.ok(failed.includes("body-only-hmac"));
    fixture.store.close();
  });

  it("rejects a replay signed with a different webhook secret", async () => {
    const fixture = makeFixture();
    // Captured under the correct secret, but the target app has a different one.
    const capture = makeCapture(fixture.store);
    const engine = new ReplayEngine({
      config: { ...fixture.config, webhookSecret: "shpss_the_target_app_secret" },
      audit: fixture.audit,
      pacing: fixture.pacing,
    });

    const report = await engine.replay({
      capture,
      targetShop: TARGET,
      client: fixture.targetClient,
      execute: true,
    });

    assert.equal(report.verdict.accepted, false);
    assert.equal(report.mutations.length, 0);
    const failed = report.verdict.checks.filter((check) => !check.passed).map((check) => check.name);
    assert.ok(failed.includes("body-only-hmac"));
    assert.ok(failed.includes("shopify-sdk-hmac"));
    fixture.store.close();
  });

  it("refuses an off-allowlist target shop and mutates nothing", async () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store);
    const stranger = "unlisted-shop.myshopify.com";

    const report = await engineFor(fixture).replay({
      capture,
      targetShop: stranger,
      client: fixture.targetClient,
      execute: true,
    });

    assert.equal(report.verdict.accepted, false);
    assert.equal(report.targetShop, stranger);
    assert.equal(fixture.targetClient.writes(), 0);
    assert.match(
      report.verdict.checks.find((check) => check.name === "allowlist")?.detail ?? "",
      /RESEARCH_TARGET_SHOPS/,
    );
    fixture.store.close();
  });

  it("refuses when the attestation does not cover the target shop", async () => {
    const fixture = makeFixture({
      attestation: makeAttestation({ targetShops: ["some-other-consenting-shop.myshopify.com"] }),
      targetAllowlist: new Set([TARGET]),
    });
    const capture = makeCapture(fixture.store);

    const report = await engineFor(fixture).replay({
      capture,
      targetShop: TARGET,
      client: fixture.targetClient,
      execute: true,
    });

    assert.equal(report.verdict.accepted, false);
    assert.equal(fixture.targetClient.writes(), 0);
    assert.equal(report.attestationVerified, false);
    fixture.store.close();
  });
});

describe("dry run", () => {
  it("causes no mutation and reports the planned price", async () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store);

    const report = await engineFor(fixture).replay({
      capture,
      targetShop: TARGET,
      client: fixture.targetClient,
      execute: false, // default
    });

    assert.equal(report.dryRun, true);
    assert.equal(fixture.targetClient.writes(), 0, "dry run must issue no writes");
    assert.ok(fixture.targetClient.reads() > 0, "dry run may still read to prove the pre-state");

    const [mutation] = report.mutations;
    assert.ok(mutation);
    assert.equal(mutation.dryRun, true);
    assert.equal(mutation.action, "price_change");
    assert.equal(mutation.plannedPrice, TEST_PRICE);
    assert.equal(mutation.beforePrice, BASE_PRICE);
    assert.equal(mutation.afterPrice, BASE_PRICE, "price must still be the pre-run price");
    assert.equal(mutation.verified, true, "verified here means 'still unchanged'");

    const priceNow = await fixture.targetClient.getProductVariantPrice(VARIANT);
    assert.equal(priceNow.price, BASE_PRICE);
    assert.equal(report.restoreVerified, false, "no restore happens when nothing changed");
    fixture.store.close();
  });

  it("records a mutation.skipped audit event so a dry run is provable after the fact", async () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store);
    await engineFor(fixture).replay({ capture, targetShop: TARGET, client: fixture.targetClient, execute: false });
    const audit = readAudit(fixture.config.auditLogPath);
    const skipped = audit.filter((line) => line.event === "mutation.skipped");
    assert.equal(skipped.length, 1);
    assert.equal(skipped[0]?.dryRun, true);
    fixture.store.close();
  });
});

describe("execute path: price change and verified restore", () => {
  it("changes the price, reads it back, restores it, and reads it back again", async () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store);

    const report = await engineFor(fixture).replay({
      capture,
      targetShop: TARGET,
      client: fixture.targetClient,
      execute: true,
    });

    assert.equal(report.verdict.accepted, true);
    assert.equal(report.dryRun, false);
    assert.equal(report.restoreVerified, true);

    const [change, restore] = report.mutations;
    assert.ok(change && restore, "expected a change and a restore");
    assert.equal(change.action, "price_change");
    assert.equal(change.beforePrice, BASE_PRICE);
    assert.equal(change.afterPrice, TEST_PRICE);
    assert.equal(change.verified, true, "the price change must be confirmed by readback");
    assert.equal(restore.action, "price_restore");
    assert.equal(restore.afterPrice, BASE_PRICE);
    assert.equal(restore.verified, true, "the restore must be confirmed by readback");

    // And the store really is back where it started.
    const finalPrice = await fixture.targetClient.getProductVariantPrice(VARIANT);
    assert.equal(finalPrice.price, BASE_PRICE);
    assert.equal(fixture.targetClient.writes(), 2, "exactly one change and one restore");

    const events = readAudit(fixture.config.auditLogPath).map((line) => line.event);
    assert.ok(events.includes("mutation.verified"));
    assert.ok(events.includes("restore.verified"));
    fixture.store.close();
  });

  it("stops without restoring if the change was not confirmed, so it never writes blind", async () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store);

    // A store that accepts the write but reports a different price back.
    const flaky = {
      shopDomain: TARGET,
      writes: 0,
      async getProductVariantPrice(variantId: string) {
        return { variantId, productId: "gid://shopify/Product/1", price: "77.00", title: "Research Test Product" };
      },
      async setProductVariantPrice(variantId: string, price: string) {
        this.writes += 1;
        return { variantId, productId: "gid://shopify/Product/1", price: `${price}.odd`, title: "Research Test Product" };
      },
    };

    const report = await engineFor(fixture).replay({
      capture,
      targetShop: TARGET,
      client: flaky,
      execute: true,
    });

    assert.equal(report.verdict.accepted, true);
    assert.equal(report.restoreVerified, false);
    assert.equal(report.mutations.length, 1, "no restore attempt when the change is unverified");
    assert.equal(flaky.writes, 1);
    fixture.store.close();
  });
});

describe("pacing and mutation budget", () => {
  it("enforces a minimum interval between mutations", async () => {
    const fixture = makeFixture();
    const pacing = makeTestPacing();
    const capture = makeCapture(fixture.store);
    const engine = new ReplayEngine({ config: fixture.config, audit: fixture.audit, pacing });

    await engine.replay({ capture, targetShop: TARGET, client: fixture.targetClient, execute: true });

    // Two mutations, so exactly one enforced gap.
    assert.equal(pacing.waits.length, 1);
    assert.equal(pacing.waits[0], 500);
    fixture.store.close();
  });

  it("refuses to exceed the per-replay mutation budget", async () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store);
    const pacing = makeTestPacing(1); // room for the change only
    const engine = new ReplayEngine({ config: fixture.config, audit: fixture.audit, pacing });

    await assert.rejects(
      () => engine.replay({ capture, targetShop: TARGET, client: fixture.targetClient, execute: true }),
      /mutation budget exhausted/,
    );
    fixture.store.close();
  });
});

function readAudit(path: string): { event: string; dryRun?: boolean }[] {
  return readFileSync(path, "utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line) as { event: string; dryRun?: boolean });
}
