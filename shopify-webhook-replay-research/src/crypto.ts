/**
 * HMAC primitives for the replay hypothesis.
 *
 * Two verification paths are implemented on purpose:
 *
 * 1. `verifyBodyOnlyHmac` - our own byte-exact HMAC-SHA256 check of the raw
 *    body only. This is what the hypothesis claims Shopify does.
 * 2. `verifyWithShopifySdk` - the real `@shopify/shopify-api` webhook
 *    validator, so the claim is checked against Shopify's own code rather
 *    than only against our reading of the docs.
 *
 * The property under test is that neither path looks at
 * `X-Shopify-Shop-Domain` when computing or comparing the HMAC: the domain
 * header is unsigned metadata that the receiver then uses to pick a tenant.
 */
import { createHmac, timingSafeEqual } from "node:crypto";
import "@shopify/shopify-api/adapters/node";
// Imported after the node adapter on purpose: the mock adapter installs the
// last-wins HTTP hooks, so `webhooks.validate` never opens a socket.
import "@shopify/shopify-api/adapters/mock";
import { ApiVersion, shopifyApi, type Shopify } from "@shopify/shopify-api";

export const HMAC_HEADER = "x-shopify-hmac-sha256";
export const SHOP_HEADER = "x-shopify-shop-domain";
export const TOPIC_HEADER = "x-shopify-topic";
export const WEBHOOK_ID_HEADER = "x-shopify-webhook-id";
export const API_VERSION_HEADER = "x-shopify-api-version";
export const EVENT_ID_HEADER = "x-shopify-event-id";
export const TRIGGERED_AT_HEADER = "x-shopify-triggered-at";

/** Shopify signs the raw body bytes with HMAC-SHA256, base64-encoded. */
export function computeHmac(rawBody: string | Buffer, secret: string): string {
  return createHmac("sha256", secret).update(rawBody).digest("base64");
}

function decodeBase64Signature(signature: string): Buffer | null {
  const trimmed = signature.trim();
  if (!/^[A-Za-z0-9+/]+={0,2}$/.test(trimmed)) return null;
  const decoded = Buffer.from(trimmed, "base64");
  return decoded.length === 32 ? decoded : null;
}

/**
 * Byte-exact body-only HMAC check with a constant-time compare.
 *
 * Comparing base64 STRINGS directly is the classic bug: differing padding or a
 * non-canonical encoding rejects a valid delivery. Both sides are decoded to
 * the same 32-byte digest first.
 */
export function verifyBodyOnlyHmac(
  rawBody: string | Buffer,
  signature: string | undefined,
  secret: string,
): boolean {
  if (!signature) return false;
  const provided = decodeBase64Signature(signature);
  if (!provided) return false;
  const expected = createHmac("sha256", secret).update(rawBody).digest();
  return provided.length === expected.length && timingSafeEqual(provided, expected);
}

let cachedSdk: { key: string; sdk: Shopify } | null = null;

/**
 * The real Shopify SDK, configured as a plain (non-embedded) webhook receiver.
 *
 * Memoized per (secret, key) pair: the SDK bakes the secret into its validator,
 * so a run that switches secrets must not reuse an instance holding the old one.
 */
export function getShopifySdk(apiSecret: string, apiKey = "research-app-mock-key"): Shopify {
  const cacheKey = `${apiKey}\u0000${apiSecret}`;
  if (cachedSdk?.key === cacheKey) return cachedSdk.sdk;
  const sdk = shopifyApi({
    apiKey,
    apiSecretKey: apiSecret,
    apiVersion: ApiVersion.January25,
    isEmbeddedApp: false,
    isCustomStoreApp: false,
    hostName: "127.0.0.1:8787",
    hostScheme: "http",
    scopes: ["read_products", "write_products"],
    userAgentPrefix: "shopify-webhook-replay-research",
  });
  cachedSdk = { key: cacheKey, sdk };
  return sdk;
}

export interface SdkValidationResult {
  valid: boolean;
  reason: string;
  /** Domain taken from the UNSIGNED X-Shopify-Shop-Domain header. */
  domain: string | null;
  topic: string | null;
  webhookId: string | null;
}

/**
 * Runs Shopify's own webhook validator against a captured body and headers.
 *
 * The `rawRequest` shape is the documented mock-adapter input; it is what
 * Shopify's own tests use to validate webhook HMACs without real HTTP.
 */
export async function verifyWithShopifySdk(
  rawBody: string,
  headers: Record<string, string>,
  secret: string,
  apiKey = "research-app-mock-key",
): Promise<SdkValidationResult> {
  // Side-effect import: installs the mock HTTP adapter so the SDK can validate
  // webhooks without a live socket. `rawRequest` below is passed through as-is.
  const shopify = getShopifySdk(secret, apiKey);
  try {
    const result = await shopify.webhooks.validate({
      rawBody,
      rawRequest: {
        method: "POST",
        url: "http://127.0.0.1:8787/webhooks/shopify",
        headers: { "content-type": "application/json", ...headers },
        body: rawBody,
      },
    });
    if (!result.valid) {
      return {
        valid: false,
        reason: "reason" in result ? String(result.reason) : "invalid",
        domain: null,
        topic: null,
        webhookId: null,
      };
    }
    return {
      valid: true,
      reason: "shopify-sdk-accepted",
      domain: result.domain ?? null,
      topic: result.topic ?? null,
      webhookId: result.webhookId ?? null,
    };
  } catch (error) {
    return {
      valid: false,
      reason: `sdk-error: ${error instanceof Error ? error.message : String(error)}`,
      domain: null,
      topic: null,
      webhookId: null,
    };
  }
}

/** Only used to reset the memoized SDK between tests/configs. */
export function resetSdkCache(): void {
  cachedSdk = null;
}