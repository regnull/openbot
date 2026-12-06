/**
 * The capture server: a real, installable Shopify research app endpoint.
 *
 * Endpoints:
 *   GET  /health                 - liveness, no secrets
 *   GET  /                       - clearly labeled researcher landing page
 *   GET  /auth/install           - begins Shopify OAuth (scope is minimal)
 *   GET  /auth/callback          - completes OAuth, stores the session
 *   GET  /webhooks               - lists registered research webhook topics
 *   POST /webhooks/shopify       - receives signed deliveries, verifies, captures
 *
 * Safety: binds loopback only, never logs the webhook secret or access token,
 * rejects deliveries whose body HMAC does not verify, and stores only a
 * PII-redacted disclosure copy alongside the encrypted raw body.
 */
import { createHash } from "node:crypto";
import type { ResearchConfig } from "./config.js";
import type { AuditLog } from "./audit.js";
import type { CaptureStore } from "./store.js";
import type { SessionStore } from "./session.js";
import { RESEARCH_SCOPES, RESEARCH_WEBHOOK_TOPICS } from "./session.js";
import {
  API_VERSION_HEADER,
  EVENT_ID_HEADER,
  HMAC_HEADER,
  SHOP_HEADER,
  TOPIC_HEADER,
  TRIGGERED_AT_HEADER,
  WEBHOOK_ID_HEADER,
  computeHmac,
  verifyBodyOnlyHmac,
} from "./crypto.js";
import { redactWebhookBody } from "./redaction.js";
import { normalizeShop } from "./lib.js";
import type { Handler, HttpResult } from "./http.js";

const LANDING_PAGE = `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Shopify Webhook Replay Research App</title></head>
<body style="font-family:system-ui;max-width:44rem;margin:3rem auto;line-height:1.5">
<h1>Shopify Webhook Replay Research App</h1>
<p><strong>This is an authorized research/test app</strong>, not a merchant app.
It is installed only on stores whose owner has consented to the research.</p>
<p>It captures signed Shopify webhook deliveries to test whether the
<code>X-Shopify-Hmac-Sha256</code> signature covers only the request body while
<code>X-Shopify-Shop-Domain</code> selects the tenant.</p>
<p>Demo action: a single product variant price change with a verified restore.
Dry-run is the default; mutations require explicit authorization.</p>
<p>Scopes requested: <code>${RESEARCH_SCOPES.join(", ")}</code>.
Topics captured: <code>${RESEARCH_WEBHOOK_TOPICS.join(", ")}</code>.</p>
</body></html>`;

export interface CaptureServerDeps {
  config: ResearchConfig;
  store: CaptureStore;
  audit: AuditLog;
  sessions: SessionStore;
}

export function createCaptureHandler(deps: CaptureServerDeps): Handler {
  const { config, sessions } = deps;

  return async (request): Promise<HttpResult> => {
    if (request.method === "GET" && request.path === "/health") {
      return { status: 200, body: { ok: true, researchId: config.researchId, mode: config.mode } };
    }

    if (request.method === "GET" && request.path === "/") {
      return { status: 200, body: LANDING_PAGE, headers: { "content-type": "text/html; charset=utf-8" } };
    }

    if (request.method === "GET" && request.path === "/webhooks") {
      return {
        status: 200,
        body: {
          app: "shopify-webhook-replay-research",
          scopes: [...RESEARCH_SCOPES],
          topics: [...RESEARCH_WEBHOOK_TOPICS],
          callbackPath: "/webhooks/shopify",
        },
      };
    }

    if (request.method === "GET" && request.path === "/auth/install") {
      // Real OAuth start: the operator installs the app on an owned store.
      // No token is minted here; the redirect is returned for the operator.
      const shop = normalizeShop(request.headers["x-research-install-shop"] ?? "");
      if (!shop) return { status: 400, body: { error: "missing X-Research-Install-Shop header" } };
      if (!config.targetAllowlist.has(shop)) {
        return { status: 400, body: { error: `shop ${shop} is not in RESEARCH_TARGET_SHOPS` } };
      }
      const url =
        `https://${shop}/admin/oauth/authorize?client_id=${encodeURIComponent(config.oauthApiKey)}` +
        `&scope=${encodeURIComponent(RESEARCH_SCOPES.join(","))}` +
        `&redirect_uri=${encodeURIComponent(`http://${config.oauthHostName}/auth/callback`)}`;
      return { status: 200, body: { authorizationUrl: url, shop } };
    }

    if (request.method === "GET" && request.path === "/auth/callback") {
      // This endpoint does not perform the OAuth `code` -> access-token exchange: that is
      // a manual one-time step against a real store (see README "Populating
      // data/sessions.json"). It only persists the resulting session, and only for an
      // allowlisted shop.
      const shop = normalizeShop(request.headers["x-research-install-shop"] ?? "");
      if (!shop || !config.targetAllowlist.has(shop)) {
        return { status: 400, body: { error: "callback shop missing or not allowlisted" } };
      }
      const token = request.headers["x-research-access-token"];
      if (!token) return { status: 400, body: { error: "missing X-Research-Access-Token header" } };
      sessions.set({
        shop,
        accessToken: token,
        scope: RESEARCH_SCOPES.join(","),
        installedAt: new Date().toISOString(),
        authorized: true,
      });
      return { status: 200, body: { installed: true, shop, scopes: [...RESEARCH_SCOPES] } };
    }

    if (request.method === "POST" && request.path === "/webhooks/shopify") {
      return handleWebhook(request, deps);
    }

    return { status: 404, body: { error: `no route for ${request.method} ${request.path}` } };
  };
}

async function handleWebhook(
  request: { headers: Record<string, string>; rawBody: string },
  { config, store, audit }: CaptureServerDeps,
): Promise<HttpResult> {
  const hmac = request.headers[HMAC_HEADER];
  const shopDomain = normalizeShop(request.headers[SHOP_HEADER] ?? "");
  const topic = request.headers[TOPIC_HEADER] ?? "";

  if (!verifyBodyOnlyHmac(request.rawBody, hmac, config.webhookSecret)) {
    audit.append({
      researchId: config.researchId,
      event: "capture.rejected",
      ...(shopDomain ? { sourceShop: shopDomain } : {}),
      detail: { reason: "invalid body HMAC", topic, bytes: request.rawBody.length },
    });
    return { status: 401, body: { error: "invalid HMAC" } };
  }

  const bodySha256 = createHash("sha256").update(request.rawBody, "utf8").digest("hex");
  const redacted = redactWebhookBody(request.rawBody);

  const capture = store.record({
    researchId: config.researchId,
    headers: {
      topic,
      shopDomain,
      webhookId: request.headers[WEBHOOK_ID_HEADER] ?? "",
      apiVersion: request.headers[API_VERSION_HEADER] ?? "",
      eventId: request.headers[EVENT_ID_HEADER] ?? "",
      triggeredAt: request.headers[TRIGGERED_AT_HEADER] ?? "",
    },
    hmac: hmac as string,
    rawBody: request.rawBody,
    bodySha256,
    redactionCount: redacted.redactionCount,
    disclosureBody: redacted.body,
  });

  audit.append({
    researchId: config.researchId,
    event: "capture.received",
    captureId: capture.id,
    sourceShop: shopDomain,
    detail: {
      topic,
      bytes: request.rawBody.length,
      bodySha256,
      redactionCount: redacted.redactionCount,
      redactedPaths: redacted.paths.slice(0, 20),
    },
  });

  return { status: 200, body: { captured: true, captureId: capture.id, topic } };
}

/** Test/demo hook: produces a correctly signed delivery for a shop. */
export function signDelivery(
  body: unknown,
  secret: string,
  headers: { shop: string; topic: string; webhookId?: string; apiVersion?: string },
): { headers: Record<string, string>; rawBody: string } {
  const rawBody = JSON.stringify(body);
  return {
    rawBody,
    headers: {
      "content-type": "application/json",
      [HMAC_HEADER]: computeHmac(rawBody, secret),
      [SHOP_HEADER]: headers.shop,
      [TOPIC_HEADER]: headers.topic,
      [WEBHOOK_ID_HEADER]: headers.webhookId ?? "wh-research-1",
      [API_VERSION_HEADER]: headers.apiVersion ?? "2025-01",
    },
  };
}
