/**
 * Evidence artifacts.
 *
 * A run produces machine-readable evidence, not prose claims: the verdict per
 * check, the mutation readbacks, the audit line numbers, and an explicit
 * statement of what the run does and does not establish. Reports are written
 * to RESEARCH_EVIDENCE_DIR and are safe to attach: they contain shop domains
 * and variant ids, but no tokens and no customer PII.
 */
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { sha256Hex } from "./replay.js";
import type { ReplayReport } from "./types.js";

export interface EvidenceBundle {
  researchId: string;
  generatedAt: string;
  mode: string;
  liveTwoStoreVerified: boolean;
  blockedReason: string | null;
  reports: ReplayReport[];
  /** Honest scope statement; keeps the artifact from over-claiming. */
  proves: string[];
  doesNotProve: string[];
  auditTail: string[];
}

export const PROVES = [
  "A delivery signed for the source shop verifies against the same webhook secret on the target app instance.",
  "The verifying receiver takes the shop domain from the unsigned X-Shopify-Shop-Domain header.",
  "Both our byte-exact HMAC check and Shopify's own @shopify/shopify-api validator accept the replayed body.",
  "The scoped demo action changes one product variant price and verifies the restore by readback.",
];

export const DOES_NOT_PROVE = [
  "That any specific production store is affected today; this harness tests the mechanism, not a live merchant.",
  "That an attacker can reach a shop that has not installed the app.",
  "That Shopify currently behaves differently from the documented body-only HMAC.",
];

export function buildEvidence(input: {
  researchId: string;
  mode: string;
  reports: ReplayReport[];
  auditTail: string[];
  liveTwoStoreVerified: boolean;
  blockedReason: string | null;
}): EvidenceBundle {
  return {
    researchId: input.researchId,
    generatedAt: new Date().toISOString(),
    mode: input.mode,
    liveTwoStoreVerified: input.liveTwoStoreVerified,
    blockedReason: input.blockedReason,
    reports: input.reports,
    proves: PROVES,
    doesNotProve: DOES_NOT_PROVE,
    auditTail: input.auditTail,
  };
}

export interface WrittenEvidence {
  path: string;
  sha256: string;
  bytes: number;
}

/** Writes the bundle plus a digest file so a reviewer can verify it untampered. */
export function writeEvidence(dir: string, bundle: EvidenceBundle): WrittenEvidence {
  mkdirSync(dir, { recursive: true });
  const stamp = bundle.generatedAt.replace(/[:.]/g, "-");
  const path = join(dir, `evidence-${stamp}.json`);
  const payload = `${JSON.stringify(bundle, null, 2)}\n`;
  writeFileSync(path, payload, "utf8");
  const digest = sha256Hex(payload);
  writeFileSync(`${path}.sha256`, `${digest}  ${path.split("/").pop()}\n`, "utf8");
  return { path, sha256: digest, bytes: Buffer.byteLength(payload) };
}
