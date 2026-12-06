/**
 * The replay engine: the core of the hypothesis test.
 *
 * Flow for one replay:
 *
 *   1. authorization  - source and target must be allowlisted AND the operator
 *                       attestation must verify AND name the target shop.
 *   2. verification   - the captured body's HMAC is checked body-only (our
 *                       implementation) and again with Shopify's own SDK.
 *                       The shop domain is read from the unsigned header.
 *   3. tenancy        - the delivery is delivered under the TARGET shop's
 *                       app/session. Because the HMAC does not cover the
 *                       domain header, a delivery signed for the source shop
 *                       is accepted by the target app.
 *   4. action         - one product variant price change plus a verified
 *                       restore, or, in dry-run mode, no write at all.
 *
 * Refusals are recorded as verdicts, not thrown away, so the evidence
 * artifact shows what was refused and why.
 */
import { createHash } from "node:crypto";
import type { AuditLog } from "./audit.js";
import { verifyBodyOnlyHmac, verifyWithShopifySdk } from "./crypto.js";
import { normalizeShop } from "./lib.js";
import type { PacingGate } from "./pacing.js";
import { checkAllowlist, verifyAttestation } from "./security.js";
import type {
  CapturedDelivery,
  Mode,
  MutationOutcome,
  ReplayCheck,
  ReplayReport,
  ReplayVerdict,
  ShopClient,
} from "./types.js";
import type { ResearchConfig } from "./config.js";

export interface ReplayRequest {
  capture: CapturedDelivery;
  /** Authorized store the captured delivery is aimed at. */
  targetShop: string;
  client: ShopClient;
  /** Explicit opt-in for mutations. Absent/false = dry run. */
  execute: boolean;
}

export interface ReplayDeps {
  config: ResearchConfig;
  audit: AuditLog;
  pacing: PacingGate;
}

export function sha256Hex(value: string): string {
  return createHash("sha256").update(value, "utf8").digest("hex");
}

export class ReplayEngine {
  constructor(private readonly deps: ReplayDeps) {}

  async replay(request: ReplayRequest): Promise<ReplayReport> {
    const { config, audit } = this.deps;
    const startedAt = new Date().toISOString();
    const sourceShop = normalizeShop(request.capture.headers.shopDomain);
    const targetShop = normalizeShop(request.targetShop);
    const dryRun = !request.execute;

    audit.append({
      researchId: config.researchId,
      event: "replay.requested",
      captureId: request.capture.id,
      sourceShop,
      targetShop,
      dryRun,
      detail: {
        topic: request.capture.headers.topic,
        mode: config.mode,
        execute: request.execute,
        variantId: config.variantId,
      },
    });

    const checks: ReplayCheck[] = [];
    const allow = checkAllowlist(sourceShop, targetShop, config.sourceAllowlist, config.targetAllowlist);
    checks.push({ name: "allowlist", passed: allow.ok, detail: allow.reason });

    const attestation = verifyAttestation(config.attestation, config.attestationSecret, config.researchId, targetShop);
    checks.push({ name: "attestation", passed: attestation.ok, detail: attestation.reason });

    const bodyIntact = sha256Hex(request.capture.rawBody) === request.capture.bodySha256;
    checks.push({
      name: "body-sha256",
      passed: bodyIntact,
      detail: bodyIntact ? "captured body matches its stored digest" : "captured body was modified after capture",
    });

    const localHmac = verifyBodyOnlyHmac(request.capture.rawBody, request.capture.hmac, config.webhookSecret);
    checks.push({
      name: "body-only-hmac",
      passed: localHmac,
      detail: localHmac
        ? "HMAC over the raw body verifies; the shop-domain header is NOT part of the signed input"
        : "HMAC over the raw body does not verify with the configured webhook secret",
    });

    const sdk = await verifyWithShopifySdk(
      request.capture.rawBody,
      {
        "x-shopify-hmac-sha256": request.capture.hmac,
        "x-shopify-shop-domain": request.capture.headers.shopDomain,
        "x-shopify-topic": request.capture.headers.topic,
        "x-shopify-webhook-id": request.capture.headers.webhookId,
        "x-shopify-api-version": request.capture.headers.apiVersion,
      },
      config.webhookSecret,
    );
    checks.push({
      name: "shopify-sdk-hmac",
      passed: sdk.valid,
      detail: sdk.valid
        ? `shopify-api accepted the delivery and reported domain=${sdk.domain} from the unsigned header`
        : `shopify-api rejected the delivery: ${sdk.reason}`,
    });

    // Tenancy assertion, scoped honestly: this proves the receiver reads the tenant from
    // the unsigned header (the SDK echo equals the header we sent). It does NOT prove how
    // Shopify itself routes a real delivery — that is what the live two-store run is for.
    const domainFromHeader = sdk.domain !== null && normalizeShop(sdk.domain) === sourceShop;
    checks.push({
      name: "unsigned-domain-selects-tenant",
      passed: domainFromHeader,
      detail: domainFromHeader
        ? "receiver selected the tenant from the unsigned X-Shopify-Shop-Domain header (echo assertion, not Shopify routing)"
        : "receiver did not report the captured header domain",
    });

    const accepted = checks.every((check) => check.passed);
    const verdict: ReplayVerdict = { accepted, reason: accepted ? "accepted" : "rejected", checks };

    audit.append({
      researchId: config.researchId,
      event: "replay.verdict",
      captureId: request.capture.id,
      sourceShop,
      targetShop,
      dryRun,
      detail: {
        accepted,
        failed: checks.filter((check) => !check.passed).map((check) => check.name),
      },
    });

    if (!accepted) {
      return this.finish({
        startedAt,
        capture: request.capture,
        sourceShop,
        targetShop,
        dryRun,
        verdict,
        mutations: [],
        restoreVerified: false,
        evidencePath: null,
      });
    }

    const mutations = await this.runDemoAction(request, { sourceShop, targetShop, dryRun });
    const restore = mutations.find((mutation) => mutation.action === "price_restore");
    const restoreVerified = restore ? restore.verified : false;

    return this.finish({
      startedAt,
      capture: request.capture,
      sourceShop,
      targetShop,
      dryRun,
      verdict,
      mutations,
      restoreVerified,
      evidencePath: null,
    });
  }

  /**
   * Product price change + verified restore on exactly one variant.
   *
   * Dry run: read, compute the planned price, read again. No write is issued,
   * and the audit line says `mutation.skipped`, so a dry run is provable.
   */
  private async runDemoAction(
    request: ReplayRequest,
    ctx: { sourceShop: string; targetShop: string; dryRun: boolean },
  ): Promise<MutationOutcome[]> {
    const { config, audit } = this.deps;
    const { client } = request;
    const variantId = config.variantId;
    const targetPrice = config.targetPrice;

    const before = await client.getProductVariantPrice(variantId);

    if (ctx.dryRun) {
      const planned = await client.getProductVariantPrice(variantId);
      const line = audit.append({
        researchId: config.researchId,
        event: "mutation.skipped",
        captureId: request.capture.id,
        sourceShop: ctx.sourceShop,
        targetShop: ctx.targetShop,
        dryRun: true,
        detail: {
          action: "price_change",
          variantId,
          currentPrice: planned.price,
          plannedPrice: targetPrice,
          note: "dry run: no write issued, price unchanged",
        },
      });
      return [
        {
          action: "price_change",
          plannedPrice: targetPrice,
          beforePrice: before.price,
          afterPrice: planned.price,
          verified: planned.price === before.price,
          dryRun: true,
          auditLine: line,
        },
      ];
    }

    // Reserve one mutation slot before touching the store, so pacing and the
    // per-replay budget are enforced rather than advisory.
    await this.deps.pacing.acquire();
    audit.append({
      researchId: config.researchId,
      event: "mutation.planned",
      captureId: request.capture.id,
      sourceShop: ctx.sourceShop,
      targetShop: ctx.targetShop,
      dryRun: false,
      detail: { action: "price_change", variantId, from: before.price, to: targetPrice },
    });

    const changed = await client.setProductVariantPrice(variantId, targetPrice);
    const readback = await client.getProductVariantPrice(variantId);
    const changeVerified = readback.price === targetPrice;

    const changeLine = audit.append({
      researchId: config.researchId,
      event: changeVerified ? "mutation.verified" : "mutation.applied",
      captureId: request.capture.id,
      sourceShop: ctx.sourceShop,
      targetShop: ctx.targetShop,
      dryRun: false,
      detail: { action: "price_change", variantId, requested: targetPrice, readback: readback.price, verified: changeVerified },
    });

    const outcomes: MutationOutcome[] = [
      {
        action: "price_change",
        plannedPrice: targetPrice,
        beforePrice: before.price,
        afterPrice: readback.price,
        verified: changeVerified,
        dryRun: false,
        auditLine: changeLine,
      },
    ];

    if (!changeVerified) {
      // Do not restore blindly: if the change did not take, restoring would
      // write over state we do not understand. Stop and report.
      return outcomes;
    }

    await this.deps.pacing.acquire();
    await client.setProductVariantPrice(variantId, before.price);
    const restoreReadback = await client.getProductVariantPrice(variantId);
    const restoreVerified = restoreReadback.price === before.price;

    const restoreLine = audit.append({
      researchId: config.researchId,
      event: restoreVerified ? "restore.verified" : "mutation.applied",
      captureId: request.capture.id,
      sourceShop: ctx.sourceShop,
      targetShop: ctx.targetShop,
      dryRun: false,
      detail: {
        action: "price_restore",
        variantId,
        requested: before.price,
        readback: restoreReadback.price,
        verified: restoreVerified,
      },
    });

    outcomes.push({
      action: "price_restore",
      plannedPrice: before.price,
      beforePrice: changed.price,
      afterPrice: restoreReadback.price,
      verified: restoreVerified,
      dryRun: false,
      auditLine: restoreLine,
    });

    return outcomes;
  }

  private finish(input: {
    startedAt: string;
    capture: CapturedDelivery;
    sourceShop: string;
    targetShop: string;
    dryRun: boolean;
    verdict: ReplayVerdict;
    mutations: MutationOutcome[];
    restoreVerified: boolean;
    evidencePath: string | null;
  }): ReplayReport {
    const finishedAt = new Date().toISOString();
    this.deps.audit.append({
      researchId: this.deps.config.researchId,
      event: input.verdict.accepted ? "replay.completed" : "replay.failed",
      captureId: input.capture.id,
      sourceShop: input.sourceShop,
      targetShop: input.targetShop,
      dryRun: input.dryRun,
      detail: {
        accepted: input.verdict.accepted,
        mutations: input.mutations.length,
        restoreVerified: input.restoreVerified,
      },
    });

    return {
      researchId: this.deps.config.researchId,
      captureId: input.capture.id,
      sourceShop: input.sourceShop,
      targetShop: input.targetShop,
      dryRun: input.dryRun,
      attestationVerified: input.verdict.checks.some((check) => check.name === "attestation" && check.passed),
      verdict: input.verdict,
      mutations: input.mutations,
      restoreVerified: input.restoreVerified,
      startedAt: input.startedAt,
      finishedAt,
      evidencePath: input.evidencePath,
    };
  }
}

/** Shared helper used by the server and scripts to describe the run mode. */
export function describeMode(mode: Mode, execute: boolean): string {
  if (mode === "mock") return execute ? "mock + execute (local simulation only)" : "mock + dry-run";
  return execute ? "live + execute (real store mutations)" : "live + dry-run (reads only)";
}
