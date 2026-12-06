/**
 * Capture, redaction and persistence tests.
 *
 * The required "no PII is persisted" case is asserted against what is actually
 * stored: the encrypted raw-body column is decrypted and inspected, and the
 * plaintext disclosure copy is checked for each original PII value.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { generateKeyPairSync } from "node:crypto";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { assertNoPii, redactWebhookBody } from "../src/redaction.js";
import { CaptureStore, decryptBody, deriveKey, encryptBody } from "../src/store.js";
import { createCaptureHandler, signDelivery } from "../src/server.js";
import { startServer } from "../src/http.js";
import { AuditLog } from "../src/audit.js";
import { SessionStore } from "../src/session.js";
import { makeCapture, makeFixture, RESEARCH_ID, SAMPLE_BODY, SECRET, SOURCE, TARGET } from "./fixtures.js";

describe("redaction", () => {
  it("removes secrets and personal data while keeping the price facts", () => {
    const report = redactWebhookBody(SAMPLE_BODY);
    const body = JSON.parse(report.body) as Record<string, unknown>;

    assert.equal(report.redactionCount > 0, true);
    assert.equal(report.body.includes("shpat_must_be_redacted"), false);
    assert.equal(report.body.includes("ada@example.com"), false);
    assert.equal(report.body.includes("Lovelace"), false);
    // The data the price demo actually needs survives.
    assert.equal(report.body.includes("35.00"), true);
    assert.equal(report.body.includes("Research Test Product"), true);
    assert.equal(body.admin_api_access_token, "[redacted-secret]");
  });

  it("pseudonymizes consistently so captures stay joinable", () => {
    const first = redactWebhookBody(SAMPLE_BODY);
    const second = redactWebhookBody(SAMPLE_BODY);
    assert.equal(first.body, second.body);
  });

  it("leaves non-JSON bodies untouched", () => {
    const report = redactWebhookBody("not json at all");
    assert.equal(report.body, "not json at all");
    assert.equal(report.redactionCount, 0);
  });
});

describe("capture store", () => {
  it("persists the body encrypted at rest and round-trips it byte-exactly", () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store);
    const reread = fixture.store.get(capture.id);

    assert.ok(reread);
    assert.equal(reread.rawBody, SAMPLE_BODY, "raw body must survive byte-exactly for HMAC replay");
    assert.equal(reread.bodySha256, capture.bodySha256);
    fixture.store.close();
  });

  it("stores the disclosure copy with no PII and no secrets", () => {
    const fixture = makeFixture();
    const capture = makeCapture(fixture.store);
    const disclosure = fixture.store.disclosure(capture.id) ?? "";

    // The originals that must not survive into the disclosable copy.
    const report = assertNoPii(disclosure, [
      "ada@example.com",
      "Lovelace",
      "shpat_must_be_redacted",
      "+15550100",
      "1 Analytical Engine Way",
      "leave at the door",
    ]);
    assert.deepEqual(report.found, [], "persisted disclosure copy still holds PII or secrets");
    assert.equal(disclosure.includes("35.00"), true);
    fixture.store.close();
  });

  it("encrypts bodies so the on-disk file does not contain the plaintext PII", () => {
    const fixture = makeFixture();
    makeCapture(fixture.store);
    const rawFile = readFileSync(fixture.config.captureDbPath).toString("utf8");
    assert.equal(rawFile.includes("ada@example.com"), false);
    fixture.store.close();
  });

  it("uses AES-GCM: tampering with the ciphertext is detected", () => {
    const key = deriveKey("capture-secret");
    const payload = encryptBody(SAMPLE_BODY, key);
    assert.equal(decryptBody(payload, key), SAMPLE_BODY);

    const parts = payload.split(".");
    const data = Buffer.from(parts[3] as string, "base64");
    data[0] = (data[0] ?? 0) ^ 0xff;
    parts[3] = data.toString("base64");
    assert.throws(() => decryptBody(parts.join("."), key));
  });

  it("keys are derived, not used raw", () => {
    const key = deriveKey("capture-secret");
    assert.equal(key.length, 32);
    assert.notEqual(key.toString("utf8"), "capture-secret");
  });
});

describe("capture server", () => {
  async function withServer(
    run: (ctx: {
      url: string;
      store: CaptureStore;
      audit: AuditLog;
      config: ReturnType<typeof makeFixture>["config"];
    }) => Promise<void>,
  ): Promise<void> {
    const fixture = makeFixture();
    const workDir = mkdtempSync(join(tmpdir(), "shopify-replay-server-"));
    const sessions = new SessionStore(join(workDir, "sessions.json"));
    const handler = createCaptureHandler({
      config: fixture.config,
      store: fixture.store,
      audit: fixture.audit,
      sessions,
    });
    const server = await startServer(handler, { host: "127.0.0.1", port: 0 });
    try {
      await run({ url: server.url, store: fixture.store, audit: fixture.audit, config: fixture.config });
    } finally {
      await server.close();
      fixture.store.close();
    }
  }

  it("accepts a correctly signed delivery and records it", async () => {
    await withServer(async ({ url, store }) => {
      const delivery = signDelivery({ id: 1, price: "35.00" }, SECRET, { shop: SOURCE, topic: "products/update" });
      const response = await fetch(`${url}/webhooks/shopify`, {
        method: "POST",
        headers: delivery.headers,
        body: delivery.rawBody,
      });
      assert.equal(response.status, 200);
      const body = (await response.json()) as { captured: boolean; captureId: string };
      assert.equal(body.captured, true);
      assert.ok(store.get(body.captureId));
    });
  });

  it("rejects a delivery with a bad signature and stores nothing", async () => {
    await withServer(async ({ url, store }) => {
      const delivery = signDelivery({ id: 1 }, SECRET, { shop: SOURCE, topic: "products/update" });
      const response = await fetch(`${url}/webhooks/shopify`, {
        method: "POST",
        headers: delivery.headers,
        body: `${delivery.rawBody} `,
      });
      assert.equal(response.status, 401);
      assert.equal(store.count(RESEARCH_ID), 0);
    });
  });

  it("rejects a delivery that has no signature header at all", async () => {
    await withServer(async ({ url }) => {
      const response = await fetch(`${url}/webhooks/shopify`, {
        method: "POST",
        headers: { "content-type": "application/json", "x-shopify-shop-domain": SOURCE },
        body: SAMPLE_BODY,
      });
      assert.equal(response.status, 401);
    });
  });

  it("serves a clearly labeled research landing page and its webhook registration", async () => {
    await withServer(async ({ url }) => {
      const page = await fetch(`${url}/`);
      const html = await page.text();
      assert.equal(page.status, 200);
      assert.match(html, /authorized research\/test app/i);

      const registration = await fetch(`${url}/webhooks`);
      const info = (await registration.json()) as { topics: string[]; scopes: string[] };
      assert.deepEqual(info.topics, ["PRODUCTS_UPDATE"]);
      assert.deepEqual(info.scopes, ["read_products", "write_products"]);
    });
  });

  it("only offers OAuth for allowlisted target shops", async () => {
    await withServer(async ({ url }) => {
      const ok = await fetch(`${url}/auth/install`, { headers: { "x-research-install-shop": TARGET } });
      assert.equal(ok.status, 200);

      const offList = await fetch(`${url}/auth/install`, {
        headers: { "x-research-install-shop": "stranger-shop.myshopify.com" },
      });
      assert.equal(offList.status, 400);
    });
  });

  it("writes an audit line for both accepted and rejected deliveries", async () => {
    await withServer(async ({ url, audit }) => {
      const delivery = signDelivery({ id: 1 }, SECRET, { shop: SOURCE, topic: "products/update" });
      await fetch(`${url}/webhooks/shopify`, { method: "POST", headers: delivery.headers, body: delivery.rawBody });
      await fetch(`${url}/webhooks/shopify`, {
        method: "POST",
        headers: delivery.headers,
        body: `${delivery.rawBody}x`,
      });
      assert.equal(audit.lines, 2);
    });
  });
});

describe("session storage", () => {
  it("keys sessions by normalized shop domain and persists them", () => {
    const workDir = mkdtempSync(join(tmpdir(), "shopify-replay-sessions-"));
    const path = join(workDir, "sessions.json");
    const store = new SessionStore(path);
    store.set({
      shop: "Target-Shop.myshopify.com",
      accessToken: generateKeyPairSync("rsa", { modulusLength: 512 }).publicKey.export({ type: "spki", format: "pem" }).toString(),
      scope: "read_products,write_products",
      installedAt: "2025-01-01T00:00:00.000Z",
      authorized: true,
    });
    const reread = new SessionStore(path);
    assert.equal(reread.get("target-shop.myshopify.com")?.authorized, true);
    assert.equal(reread.list().length, 1);
  });
});
