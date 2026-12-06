/**
 * Shared test fixtures.
 *
 * Builds a valid config, signed attestation, capture store and mock clients so
 * each test only has to state the one thing it changes.
 */
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { AuditLog } from "../src/audit.js";
import { computeHmac } from "../src/crypto.js";
import type { ResearchConfig } from "../src/config.js";
import { MockShopClient } from "../src/mock-shop.js";
import { PacingGate } from "../src/pacing.js";
import { redactWebhookBody } from "../src/redaction.js";
import { sha256Hex } from "../src/replay.js";
import { REQUIRED_STATEMENT, signAttestation } from "../src/security.js";
import { CaptureStore } from "../src/store.js";
import type { Attestation, AttestationPayload, CapturedDelivery } from "../src/types.js";

export const RESEARCH_ID = "research-test-1";
export const OPERATOR = "operator@example.test";
export const SECRET = "shpss_test_webhook_secret_value";
export const CAPTURE_SECRET = "test-capture-secret";
export const ATTEST_SECRET = "test-attestation-secret";
export const SOURCE = "source-research-shop.myshopify.com";
export const TARGET = "target-research-shop.myshopify.com";
export const OTHER = "third-research-shop.myshopify.com";
export const VARIANT = "gid://shopify/ProductVariant/9001";
export const BASE_PRICE = "35.00";
export const TEST_PRICE = "19.99";
export const PRODUCT_TITLE = "Research Test Product";

export const PRODUCT_UPDATE_BODY = {
  id: 9001,
  admin_graphql_api_id: VARIANT,
  product_id: 4242,
  title: PRODUCT_TITLE,
  price: BASE_PRICE,
  sku: "RESEARCH-SKU-1",
  updated_at: "2025-01-01T00:00:00-05:00",
};

/**
 * A richer payload used for the redaction and PII-persistence tests.
 *
 * The harness only needs the price facts; everything identity-shaped is
 * pseudonymized before it is written to disk, and every token-shaped value is
 * replaced. This body is what proves that.
 */
export const SAMPLE_BODY = JSON.stringify({
  ...PRODUCT_UPDATE_BODY,
  admin_api_access_token: "shpat_must_be_redacted",
  webhook_secret: "shpss_also_redacted",
  customer: {
    email: "ada@example.com",
    first_name: "Ada",
    last_name: "Lovelace",
    phone: "+15550100",
  },
  shipping_address: { address1: "1 Analytical Engine Way", city: "London" },
  note: "leave at the door",
});

export function makeAttestationPayload(overrides: Partial<AttestationPayload> = {}): AttestationPayload {
  return {
    statement: REQUIRED_STATEMENT,
    researchId: RESEARCH_ID,
    operator: OPERATOR,
    sourceShops: [SOURCE],
    targetShops: [TARGET],
    issuedAt: "2025-01-01T00:00:00.000Z",
    ...overrides,
  };
}

export function makeAttestation(overrides: Partial<AttestationPayload> = {}): Attestation {
  const payload = makeAttestationPayload(overrides);
  return { ...payload, signature: signAttestation(payload, ATTEST_SECRET) };
}

export interface Fixture {
  config: ResearchConfig;
  store: CaptureStore;
  audit: AuditLog;
  pacing: PacingGate;
  targetClient: MockShopClient;
  cleanup: () => void;
}

export function makeFixture(
  overrides: {
    attestation?: Attestation;
    targetAllowlist?: Set<string>;
    sourceAllowlist?: Set<string>;
  } = {},
): Fixture {
  const dir = mkdtempSync(join(tmpdir(), "research-fixture-"));
  const attestation = overrides.attestation ?? makeAttestation();

  const config: ResearchConfig = {
    researchId: RESEARCH_ID,
    mode: "mock",
    webhookSecret: SECRET,
    captureSecret: CAPTURE_SECRET,
    attestationSecret: ATTEST_SECRET,
    attestation,
    captureDbPath: join(dir, "captures.db"),
    auditLogPath: join(dir, "audit.ndjson"),
    evidenceDir: join(dir, "evidence"),
    sourceAllowlist: overrides.sourceAllowlist ?? new Set([SOURCE]),
    targetAllowlist: overrides.targetAllowlist ?? new Set([TARGET]),
    bindHost: "127.0.0.1",
    port: 8787,
    minMutationIntervalMs: 500,
    maxMutationsPerReplay: 2,
    variantId: VARIANT,
    targetPrice: TEST_PRICE,
    oauthApiKey: "test-api-key",
    oauthHostName: "127.0.0.1:8787",
  };

  return {
    config,
    store: new CaptureStore(config.captureDbPath, CAPTURE_SECRET),
    audit: new AuditLog(config.auditLogPath),
    pacing: makeTestPacing(),
    targetClient: new MockShopClient(TARGET, [
      { variantId: VARIANT, productId: "gid://shopify/Product/4242", price: BASE_PRICE, title: PRODUCT_TITLE },
    ]),
    cleanup: () => rmSync(dir, { recursive: true, force: true }),
  };
}

/** Deterministic pacing: no real waiting, but the gate still enforces limits. */
export class TestPacingGate extends PacingGate {
  /** Every enforced gap, so a test can assert that pacing really happened. */
  waits: number[] = [];

  constructor(maxMutations = 2) {
    const waits: number[] = [];
    let clock = 1_000;
    super({
      minIntervalMs: 500,
      maxMutations,
      now: () => clock,
      sleep: async (ms) => {
        waits.push(ms);
        clock += ms;
      },
    });
    this.waits = waits;
  }
}

export function makeTestPacing(maxMutations = 2): TestPacingGate {
  return new TestPacingGate(maxMutations);
}

/** Signs a PRODUCTS_UPDATE delivery for `shop` and stores it as a capture. */
export function makeCapture(
  store: CaptureStore,
  shop = SOURCE,
  body: unknown = SAMPLE_BODY,
  secret = SECRET,
): CapturedDelivery {
  const rawBody = typeof body === "string" ? body : JSON.stringify(body);
  const redacted = redactWebhookBody(rawBody);
  return store.record({
    researchId: RESEARCH_ID,
    headers: {
      topic: "products/update",
      shopDomain: shop,
      webhookId: "wh-research-1",
      apiVersion: "2025-01",
      eventId: "evt-research-1",
      triggeredAt: "2025-01-01T00:00:01Z",
    },
    hmac: computeHmac(rawBody, secret),
    rawBody,
    bodySha256: sha256Hex(rawBody),
    redactionCount: redacted.redactionCount,
    disclosureBody: redacted.body,
  });
}
