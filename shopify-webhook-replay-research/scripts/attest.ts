#!/usr/bin/env node
/**
 * Builds and signs the operator authorization attestation.
 *
 * Run it, read the statement it prints, and re-run with `--confirm` once the
 * statement is true for your stores. The signature is HMAC-SHA256 over a
 * canonical payload, so the attestation cannot be hand-edited afterwards
 * without invalidating it (the replay engine re-verifies every run).
 *
 * Usage:
 *   RESEARCH_ID=... ATTESTATION_SECRET=... RESEARCH_OPERATOR=... \
 *   RESEARCH_SOURCE_SHOPS=... RESEARCH_TARGET_SHOPS=... \
 *     npm run attest            # preview
 *     npm run attest -- --confirm   # write data/attestation.json
 */
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { buildAttestation, ConfigError } from "../src/config.js";
import { normalizeShop, optionalEnv, requireEnv } from "../src/lib.js";
import { REQUIRED_STATEMENT } from "../src/security.js";
import { parseShopList } from "../src/lib.js";

function main(): number {
  const confirm = process.argv.includes("--confirm");
  const researchId = requireEnv(process.env, "RESEARCH_ID");
  const secret = requireEnv(process.env, "ATTESTATION_SECRET");
  const operator = requireEnv(process.env, "RESEARCH_OPERATOR");
  const sourceShops = parseShopList(process.env.RESEARCH_SOURCE_SHOPS);
  const targetShops = parseShopList(process.env.RESEARCH_TARGET_SHOPS);
  const path = optionalEnv(process.env, "RESEARCH_ATTESTATION_PATH", "data/attestation.json");

  if (sourceShops.length === 0 || targetShops.length === 0) {
    throw new ConfigError("RESEARCH_SOURCE_SHOPS and RESEARCH_TARGET_SHOPS must each name at least one shop");
  }
  if (sourceShops.some((shop) => targetShops.includes(normalizeShop(shop)))) {
    throw new ConfigError("source and target shops must differ: a self-replay proves nothing about cross-tenant acceptance");
  }

  const attestation = buildAttestation(
    {
      statement: REQUIRED_STATEMENT,
      researchId,
      operator,
      sourceShops,
      targetShops,
      issuedAt: new Date().toISOString(),
    },
    secret,
  );

  console.log("You are about to attest to the following statement:\n");
  console.log(`  "${REQUIRED_STATEMENT}"\n`);
  console.log(`researchId : ${researchId}`);
  console.log(`operator   : ${operator}`);
  console.log(`source     : ${sourceShops.join(", ")}`);
  console.log(`target     : ${targetShops.join(", ")}`);
  console.log(`signature  : ${attestation.signature}`);
  console.log(`path       : ${path}\n`);

  if (!confirm) {
    console.log("Preview only. Re-run with `--confirm` to write the signed attestation.");
    return 0;
  }

  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, `${JSON.stringify(attestation, null, 2)}\n`, "utf8");
  console.log(`Wrote signed attestation to ${path}.`);
  return 0;
}

try {
  process.exitCode = main();
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
}
