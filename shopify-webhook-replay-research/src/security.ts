/**
 * Authorization gate.
 *
 * Two independent conditions must hold before anything is mutated:
 *
 *   1. Both shops are on the operator's allowlists.
 *   2. A signed attestation exists, names this exact research id, and lists
 *      the target shop.
 *
 * The attestation is signed (HMAC-SHA256 over a canonical payload) because a
 * plain JSON flag is trivially editable after the fact, which would make the
 * "authorized research only" claim meaningless.
 */
import { createHmac, timingSafeEqual } from "node:crypto";
import { normalizeShop } from "./lib.js";
import type { Attestation, AttestationPayload } from "./types.js";

export type { Attestation, AttestationPayload } from "./types.js";

/** The exact sentence an operator must attest to. */
export const REQUIRED_STATEMENT =
  "I confirm I own or have written permission to test the target Shopify stores named here, " +
  "that the only mutation is a reversible product variant price change, " +
  "and that no customer or order data will be collected or shared.";

function canonicalize(payload: AttestationPayload): string {
  // Stable key order and sorted shop lists: an attestation must not become
  // invalid just because a shop was reordered in the file.
  return JSON.stringify({
    statement: payload.statement,
    researchId: payload.researchId,
    operator: payload.operator,
    sourceShops: [...payload.sourceShops].map(normalizeShop).sort(),
    targetShops: [...payload.targetShops].map(normalizeShop).sort(),
    issuedAt: payload.issuedAt,
  });
}

export function signAttestation(payload: AttestationPayload, secret: string): string {
  return createHmac("sha256", secret).update(canonicalize(payload)).digest("base64");
}

export interface GateResult {
  ok: boolean;
  reason: string;
}

export function checkAllowlist(
  sourceShop: string,
  targetShop: string,
  sourceAllowlist: Set<string>,
  targetAllowlist: Set<string>,
): GateResult {
  if (!sourceAllowlist.has(normalizeShop(sourceShop))) {
    return { ok: false, reason: `source shop ${sourceShop} is not in RESEARCH_SOURCE_SHOPS` };
  }
  if (!targetAllowlist.has(normalizeShop(targetShop))) {
    return { ok: false, reason: `target shop ${targetShop} is not in RESEARCH_TARGET_SHOPS` };
  }
  if (normalizeShop(sourceShop) === normalizeShop(targetShop)) {
    // Replaying a shop's own delivery back at itself does not test anything
    // about cross-tenant acceptance, so it is refused rather than quietly
    // counted as a positive result.
    return { ok: false, reason: "source and target shops must differ for a meaningful replay" };
  }
  return { ok: true, reason: "both shops are allowlisted and distinct" };
}

export function verifyAttestation(
  attestation: Attestation,
  secret: string,
  researchId: string,
  targetShop: string,
): GateResult {
  const payload: AttestationPayload = {
    statement: attestation.statement,
    researchId: attestation.researchId,
    operator: attestation.operator,
    sourceShops: attestation.sourceShops,
    targetShops: attestation.targetShops,
    issuedAt: attestation.issuedAt,
  };

  const expected = Buffer.from(signAttestation(payload, secret), "base64");
  const provided = Buffer.from(attestation.signature ?? "", "base64");
  if (expected.length !== provided.length || !timingSafeEqual(expected, provided)) {
    return { ok: false, reason: "attestation signature does not verify; regenerate it with scripts/attest.ts" };
  }
  if (attestation.statement !== REQUIRED_STATEMENT) {
    return { ok: false, reason: "attestation statement is not the required authorization text" };
  }
  if (attestation.researchId !== researchId) {
    return { ok: false, reason: `attestation is for research ${attestation.researchId}, not ${researchId}` };
  }
  if (!attestation.targetShops.map(normalizeShop).includes(normalizeShop(targetShop))) {
    return { ok: false, reason: `attestation does not name target shop ${targetShop}` };
  }
  return { ok: true, reason: "attestation verified for this research and target shop" };
}
