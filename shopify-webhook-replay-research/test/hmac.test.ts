/**
 * HMAC verification tests.
 *
 * Covers the required cases: valid signature accepted, altered body rejected,
 * wrong secret rejected. Also pins the *mechanism*: the shop domain header is
 * not part of the signed input, which is what makes cross-shop replay possible.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { computeHmac, resetSdkCache, verifyBodyOnlyHmac, verifyWithShopifySdk } from "../src/crypto.js";
import { SAMPLE_BODY, SECRET, SOURCE } from "./fixtures.js";

describe("body-only HMAC verification", () => {
  it("accepts a valid signature", () => {
    const signature = computeHmac(SAMPLE_BODY, SECRET);
    assert.equal(verifyBodyOnlyHmac(SAMPLE_BODY, signature, SECRET), true);
  });

  it("rejects an altered body", () => {
    const signature = computeHmac(SAMPLE_BODY, SECRET);
    const tampered = SAMPLE_BODY.replace("35.00", "0.01");
    assert.notEqual(tampered, SAMPLE_BODY);
    assert.equal(verifyBodyOnlyHmac(tampered, signature, SECRET), false);
  });

  it("rejects a signature made with the wrong secret", () => {
    const signature = computeHmac(SAMPLE_BODY, "shpss_a_different_secret");
    assert.equal(verifyBodyOnlyHmac(SAMPLE_BODY, signature, SECRET), false);
  });

  it("rejects a missing or malformed signature without throwing", () => {
    assert.equal(verifyBodyOnlyHmac(SAMPLE_BODY, undefined, SECRET), false);
    assert.equal(verifyBodyOnlyHmac(SAMPLE_BODY, "", SECRET), false);
    assert.equal(verifyBodyOnlyHmac(SAMPLE_BODY, "not base64!!", SECRET), false);
    assert.equal(verifyBodyOnlyHmac(SAMPLE_BODY, "c2hvcnQ=", SECRET), false);
  });

  it("is not fooled by a valid signature for a different body", () => {
    const otherSignature = computeHmac(JSON.stringify({ different: true }), SECRET);
    assert.equal(verifyBodyOnlyHmac(SAMPLE_BODY, otherSignature, SECRET), false);
  });

  it("accepts the same signature regardless of which shop header is present", () => {
    // The signing input never includes the shop domain, so one captured
    // signature verifies while claiming to be any shop.
    const signature = computeHmac(SAMPLE_BODY, SECRET);
    assert.equal(verifyBodyOnlyHmac(SAMPLE_BODY, signature, SECRET), true);
    assert.equal(verifyBodyOnlyHmac(Buffer.from(SAMPLE_BODY), signature, SECRET), true);
  });
});

describe("Shopify SDK compatibility", () => {
  it("Shopify's own validator accepts the body-only signature and trusts the unsigned domain header", async () => {
    resetSdkCache();
    const signature = computeHmac(SAMPLE_BODY, SECRET);
    const result = await verifyWithShopifySdk(
      SAMPLE_BODY,
      {
        "x-shopify-hmac-sha256": signature,
        "x-shopify-shop-domain": SOURCE,
        "x-shopify-topic": "products/update",
        "x-shopify-webhook-id": "wh-test-1",
        "x-shopify-api-version": "2025-01",
      },
      SECRET,
    );
    assert.equal(result.valid, true, result.reason);
    // The tenant came from the header, not from a signed field.
    assert.equal(result.domain, SOURCE);
  });

  it("Shopify's validator rejects a body it was not signed for", async () => {
    resetSdkCache();
    const signature = computeHmac(SAMPLE_BODY, SECRET);
    const result = await verifyWithShopifySdk(
      SAMPLE_BODY.replace("35.00", "0.01"),
      {
        "x-shopify-hmac-sha256": signature,
        "x-shopify-shop-domain": SOURCE,
        "x-shopify-topic": "products/update",
        "x-shopify-webhook-id": "wh-test-1",
        "x-shopify-api-version": "2025-01",
      },
      SECRET,
    );
    assert.equal(result.valid, false);
  });
});
