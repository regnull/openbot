#!/usr/bin/env node
/**
 * Capture helpers.
 *
 *   npm run capture                # list captures stored for this research
 *   npm run capture -- --deliver   # POST a signed test delivery to the local
 *                                  # receiver, so the pipeline can be exercised
 *                                  # before real webhooks arrive
 *
 * A "delivery" here is genuinely signed with SHOPIFY_WEBHOOK_SECRET, exactly as
 * Shopify signs one: HMAC-SHA256 over the raw body, with the shop domain in an
 * unsigned header. That is the thing under study, so the harness must not fake
 * it by sending the signature out of band.
 */
import { createHash } from "node:crypto";
import { loadConfig } from "../src/config.js";
import { CaptureStore } from "../src/store.js";
import { optionalEnv, requireEnv } from "../src/lib.js";
import { signDelivery } from "../src/server.js";

async function list(): Promise<number> {
  const config = loadConfig();
  const store = new CaptureStore(config.captureDbPath, config.captureSecret);
  try {
    const captures = store.list(config.researchId);
    if (captures.length === 0) {
      console.log(`No captures for research ${config.researchId} in ${config.captureDbPath}.`);
      return 0;
    }
    console.log(`${captures.length} capture(s) for research ${config.researchId}:`);
    for (const capture of captures) {
      console.log(
        `  ${capture.id}  ${capture.receivedAt}  ${capture.headers.shopDomain}  ${capture.headers.topic}  ` +
          `sha256=${capture.bodySha256.slice(0, 12)}  redactions=${capture.redactionCount}`,
      );
    }
    return 0;
  } finally {
    store.close();
  }
}

async function deliver(): Promise<number> {
  const secret = requireEnv(process.env, "SHOPIFY_WEBHOOK_SECRET");
  const url = optionalEnv(process.env, "RESEARCH_CAPTURE_URL", "http://127.0.0.1:8787/webhooks/shopify");
  const shop = requireEnv(process.env, "RESEARCH_SOURCE_SHOP");

  const body = {
    id: 9001,
    admin_graphql_api_id: optionalEnv(process.env, "RESEARCH_VARIANT_ID", "gid://shopify/ProductVariant/1"),
    title: "Research Test Product",
    variants: [{ id: 4242, price: optionalEnv(process.env, "RESEARCH_MOCK_PRICE", "42.00") }],
    // Illustrative customer-adjacent fields: the point is that they are
    // redacted before the disclosure copy is written. Nothing is exfiltrated.
    customer: { email: "shopper@example.com", first_name: "Ada", last_name: "Lovelace" },
  };
  const delivery = signDelivery(body, secret, { shop, topic: "products/update" });

  const response = await fetch(url, {
    method: "POST",
    headers: { ...delivery.headers, "content-length": String(Buffer.byteLength(delivery.rawBody)) },
    body: delivery.rawBody,
  });
  const text = await response.text();
  console.log(`POST ${url} -> ${response.status}`);
  console.log(text);
  console.log(`body sha256: ${createHash("sha256").update(delivery.rawBody, "utf8").digest("hex")}`);
  return response.ok ? 0 : 2;
}

try {
  process.exitCode = process.argv.includes("--deliver") ? await deliver() : await list();
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
}
