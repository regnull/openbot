/**
 * End-to-end proof driver test.
 *
 * `runE2e` is the thing that produces the evidence bundle, so it gets its own
 * test: if the harness ever stops proving what the demo claims, CI fails here
 * rather than in a report written by hand.
 *
 * The run is deterministic and offline. It does NOT contact Shopify; live
 * two-store verification remains BLOCKED without real credentials.
 */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it } from "node:test";
import { runE2e, summarizeReports } from "../src/e2e.js";

describe("deterministic end-to-end run", () => {
  it("supports the hypothesis offline and refuses every negative case", async () => {
    const dir = mkdtempSync(join(tmpdir(), "research-e2e-test-"));
    try {
      const result = await runE2e({ evidenceDir: dir });
      try {
        assert.equal(result.hypothesis.supportedLocally, true, result.hypothesis.why);

        const [execute, dryRun, ...negatives] = result.reports;
        assert.ok(execute && dryRun, "execute and dry-run reports must both be produced");

        // The positive case: every mechanism check passes.
        assert.equal(execute.dryRun, false);
        assert.equal(execute.verdict.accepted, true);
        assert.deepEqual(
          execute.verdict.checks.map((check) => check.name),
          [
            "allowlist",
            "attestation",
            "body-sha256",
            "body-only-hmac",
            "shopify-sdk-hmac",
            "unsigned-domain-selects-tenant",
          ],
        );
        assert.ok(execute.verdict.checks.every((check) => check.passed));

        // The reversible action really did happen and really was undone.
        assert.equal(execute.mutations.length, 2);
        assert.equal(execute.mutations[0]?.action, "price_change");
        assert.equal(execute.mutations[0]?.verified, true);
        assert.equal(execute.mutations[1]?.action, "price_restore");
        assert.equal(execute.mutations[1]?.verified, true);
        assert.equal(execute.mutations[1]?.afterPrice, "42.00");
        assert.equal(execute.restoreVerified, true);

        // Dry run: accepted, but nothing written.
        assert.equal(dryRun.dryRun, true);
        assert.equal(dryRun.verdict.accepted, true);
        assert.equal(dryRun.mutations.length, 1);
        assert.equal(dryRun.mutations[0]?.dryRun, true);
        assert.equal(dryRun.restoreVerified, false);

        // Negative cases: each refused for its own reason.
        assert.equal(negatives.length, 3);
        const failedChecks = negatives.map((report) =>
          report.verdict.checks.filter((check) => !check.passed).map((check) => check.name),
        );
        assert.ok(failedChecks[0]?.includes("body-sha256"), "an altered body must fail the digest check");
        assert.ok(failedChecks[0]?.includes("body-only-hmac"), "an altered body must fail the HMAC check");
        assert.ok(failedChecks[1]?.includes("body-only-hmac"), "a wrong secret must fail the HMAC check");
        assert.ok(failedChecks[2]?.includes("allowlist"), "an off-allowlist target must be refused");
        for (const report of negatives) assert.equal(report.verdict.accepted, false);

        // Honest reporting: the live claim is absent, with a stated reason.
        assert.ok(result.evidence, "an evidence bundle must be written");
        const bundle = JSON.parse(readFileSync(result.evidence.path, "utf8")) as {
          liveTwoStoreVerified: boolean;
          blockedReason: string | null;
          proves: string[];
          doesNotProve: string[];
        };
        assert.equal(bundle.liveTwoStoreVerified, false);
        assert.match(bundle.blockedReason ?? "", /BLOCKED/);
        assert.ok(bundle.proves.length > 0 && bundle.doesNotProve.length > 0);

        // The digest file must match the bundle, or the evidence is worthless.
        const payload = readFileSync(result.evidence.path);
        const digest = createHash("sha256").update(payload).digest("hex");
        assert.equal(digest, result.evidence.sha256);
        assert.match(readFileSync(`${result.evidence.path}.sha256`, "utf8"), new RegExp(digest));

        // The bundle carries no customer PII from the captured delivery.
        const text = payload.toString("utf8");
        for (const value of ["shopper@example.com", "Ada", "Lovelace", "shpat_should_not_persist"]) {
          assert.equal(text.includes(value), false, `evidence bundle leaked ${value}`);
        }
      } finally {
        result.cleanup();
      }
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("summarizes reports with the verdict, mode and failed checks", async () => {
    const dir = mkdtempSync(join(tmpdir(), "research-e2e-test-"));
    let result: Awaited<ReturnType<typeof runE2e>> | null = null;
    try {
      result = await runE2e({ evidenceDir: dir });
      const lines = summarizeReports(result.reports);
      assert.equal(lines.length, 5);
      assert.match(lines[0] ?? "", /\[execute\] accepted=true restoreVerified=true failedChecks=none/);
      assert.match(lines[1] ?? "", /\[dry-run\] accepted=true/);
      assert.match(lines[4] ?? "", /failedChecks=allowlist/);
    } finally {
      result?.cleanup();
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
