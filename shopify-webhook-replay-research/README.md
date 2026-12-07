# Shopify webhook-replay research harness

An **authorized research/test Shopify app** that tests one specific hypothesis about
Shopify webhook authentication:

> **Hypothesis.** `X-Shopify-Hmac-Sha256` authenticates only the request body, while
> `X-Shopify-Shop-Domain` selects the tenant/session. Therefore a signed delivery captured
> from a *source* shop can be replayed against an *authorized target* shop that has the same
> app installed and the same webhook secret, and the target receiver will accept it and act
> under the tenant named by the unsigned header.

This is a hypothesis under test, **not** a proven vulnerability. The harness is built so a
run produces evidence of what the mechanism does and an explicit statement of what it does
not establish.

- **Not** a merchant app: it is installed only on stores whose owner has consented.
- **Not** a credential stealer: the only Admin API surface used is one product variant price
  (read, change, restore).
- **Not** touching customer/order data: only product webhooks are captured, and every
  capture is PII-redacted before it is written in disclosable form.
- Dry-run by default, loopback-only by default, at most 2 mutations (change + restore).

## Status: what is verified, what is blocked

| Verification | Status |
| --- | --- |
| Deterministic offline end-to-end (signature, capture, replay, negative cases, restore) | **DONE** — `npm run demo`, asserted in `test/` |
| Valid replay accepted; altered body / wrong HMAC rejected; off-allowlist target refused | **DONE** — `test/replay.test.ts`, `test/hmac.test.ts` |
| Dry run mutates nothing; restore is verified by readback; no PII persisted | **DONE** — `test/replay.test.ts`, `test/capture.test.ts` |
| Live two-store verification against real Shopify stores | **BLOCKED** — no test-store credentials in this environment; see [Limitations](#limitations-and-what-is-blocked) |

The mock Admin API proves the *harness* honours the mechanism. It cannot witness Shopify's
own signature or Shopify's own tenant selection, so live two-store verification stays
BLOCKED until real consenting test stores and credentials are available.

## Installment / setup

Requires Node **22+** (`node:sqlite` is used for the capture store).

```bash
cd shopify-webhook-replay-research
npm ci
cp env.example .env          # then fill in secrets (see below)
npm run check                # typecheck + lint + tests
npm run demo                 # deterministic offline proof, writes evidence
```

`node:sqlite` prints an experimental-feature warning on Node 22; it is expected.

### Populating `data/sessions.json` (live mode only)

`SHOPIFY_MODE=live` needs a stored Admin API token for the target shop, which
`scripts/replay.ts` reads from `data/sessions.json`. That file is **gitignored** (it holds a
plaintext token). Populate it one of two ways on an owned/consenting test store:

```bash
# 1. Manual one-time OAuth: the receiver is already running (`npm start`).
#    Ask it for the authorize URL for an allowlisted target shop, open that URL in a
#    browser, approve the two read/write_products scopes, and note the `code` Shopify
#    redirects to /auth/callback with:
curl -s "http://127.0.0.1:8787/auth/install" \
  -H "X-Research-Install-Shop: target-research-shop.myshopify.com"
# -> {"authorizationUrl": "https://target-.../admin/oauth/authorize?...", "shop": "..."}

#    The `code` -> token exchange is intentionally manual: this harness does not store a
#    client secret capable of minting tokens on its own. Exchange it once, then hand the
#    resulting token to the callback, which persists the session for an allowlisted shop:
curl -s "http://127.0.0.1:8787/auth/callback" \
  -H "X-Research-Install-Shop: target-research-shop.myshopify.com" \
  -H "X-Research-Access-Token: shpat_..."
# -> {"installed": true, "shop": "...", "scopes": ["read_products", "write_products"]}

# 2. Or write data/sessions.json directly with one entry per installed shop:
#    [{"shop": "...", "accessToken": "shpat_...", "scope": "read_products,write_products",
#      "installedAt": "...", "authorized": true}]
```

The callback only accepts shops on `RESEARCH_TARGET_SHOPS`, and the token is never logged
or committed. Mock mode (`SHOPIFY_MODE=mock`, the default) needs none of this.

### Configuration

All settings come from the environment (see `env.example`). The safety-relevant ones:

| Variable | Purpose |
| --- | --- |
| `RESEARCH_ID` | Names this research run; the attestation must match it. |
| `SHOPIFY_WEBHOOK_SECRET` | The app's webhook signing secret. Never logged. |
| `CAPTURE_SECRET` | Derives the AES-256-GCM key for stored raw bodies. |
| `ATTESTATION_SECRET` | HMAC key for the authorization attestation. |
| `RESEARCH_ATTESTATION_PATH` | Signed attestation file (default `data/attestation.json`). |
| `RESEARCH_SOURCE_SHOPS` / `RESEARCH_TARGET_SHOPS` | Allowlists. A target not on the list is refused. |
| `RESEARCH_BIND_HOST` | Loopback only: `127.0.0.1`, `localhost` or `::1`. |
| `RESEARCH_MIN_MUTATION_INTERVAL_MS` | Minimum gap between writes (default 500 ms, min 100). |
| `RESEARCH_MAX_MUTATIONS_PER_REPLAY` | 1 or 2; the demo needs change + restore. |
| `RESEARCH_VARIANT_ID` / `RESEARCH_TARGET_PRICE` | The one variant that may ever be touched, and the price to set. |
| `SHOPIFY_MODE` | `mock` (default) or `live`. `live` additionally requires `SHOPIFY_API_KEY` and `SHOPIFY_API_SECRET`; the Admin API token is read per shop from `data/sessions.json`, not from the environment. |

### Authorization attestation

The attestation is what makes "authorized research only" checkable rather than a claim. It
is HMAC-SHA256 signed over a canonical payload, so it cannot be hand-edited after signing:

```bash
RESEARCH_ID=... ATTESTATION_SECRET=... RESEARCH_OPERATOR=you@example.com \
RESEARCH_SOURCE_SHOPS=source.myshopify.com RESEARCH_TARGET_SHOPS=target.myshopify.com \
  npm run attest                    # preview the statement and the signature
  npm run attest -- --confirm       # write data/attestation.json
```

The statement you sign is fixed:

> I confirm I own or have written permission to test the target Shopify stores named here,
> that the only mutation is a reversible product variant price change, and that no customer
> or order data will be collected or shared.

Every replay re-verifies the signature, the research id, and that the target shop is named.
A stale, edited or foreign attestation makes the replay refuse with `attestation` failed.

## Run order

### 1. Capture a signed delivery

```bash
npm start                      # loopback capture receiver on 127.0.0.1:8787
```

The receiver exposes `POST /webhooks/shopify`, verifies the body HMAC, and stores the
delivery. Register that path (behind a tunnel) as the app's webhook endpoint for
`PRODUCTS_UPDATE` with the same signing secret, then trigger a test notification or edit the
research product once.

To exercise the pipeline without Shopify:

```bash
RESEARCH_SOURCE_SHOP=source.myshopify.com SHOPIFY_WEBHOOK_SECRET=... \
SHOPIFY_MODE=mock ATTESTATION_SECRET=... RESEARCH_ID=... CAPTURE_SECRET=... \
RESEARCH_SOURCE_SHOPS=source.myshopify.com RESEARCH_TARGET_SHOPS=target.myshopify.com \
  npm run capture -- --deliver
npm run capture                # list what is stored
```

### 2. Replay at the authorized target

```bash
npm run replay                 # dry run: reads only, logs mutation.skipped
npm run replay -- --execute    # one variant price change + verified restore
```

The replay verdict records each check separately, so a refusal shows *why*:

```
allowlist                     both shops are allowlisted and distinct
attestation                   attestation verified for this research and target shop
body-sha256                   captured body matches its stored digest
body-only-hmac                HMAC over the raw body verifies; the shop-domain header is
                              NOT part of the signed input
shopify-sdk-hmac              shopify-api accepted the delivery and reported
                              domain=<source shop> from the unsigned header
unsigned-domain-selects-tenant receiver selected the tenant from the unsigned header
```

### 3. Restore

Restore is part of the same replay, not a separate manual step: after the price change is
read back and verified, the original price is written back and **read back again**. If the
change did not take, the harness stops without restoring, because restoring over state it
does not understand would be a write it cannot justify. `restoreVerified` is `true` only
when the readback matches the pre-run price.

### 4. Evidence

```bash
npm run demo
# artifacts/demo/evidence-<timestamp>.json
# artifacts/demo/evidence-<timestamp>.json.sha256
```

The bundle contains the per-check verdicts, the mutation readbacks, the audit line count,
`liveTwoStoreVerified: false`, a `blockedReason`, and the `proves` / `doesNotProve` lists.
It contains shop domains and variant ids — never tokens, never customer PII. Verify the
digest with `sha256sum -c`.

`artifacts/demo/evidence-reference.json` is the checked-in output of one local run
(`sha256` in the sibling `.sha256` file): a reviewer can read a real result without running
anything. It is a snapshot, not a claim — it says `liveTwoStoreVerified: false` because no
live Shopify run has happened. Fresh timestamped bundles are gitignored to stop an old
result from being mistaken for a new one; CI uploads them as build artifacts.

CI for this directory is defined in `ci/shopify-webhook-replay-research.yml`
(path-filtered on `shopify-webhook-replay-research/**`): `npm ci`, typecheck, lint, tests,
`npm run demo`, digest verification, and a check that the evidence still says live
verification is BLOCKED.

The file is staged at `ci/` instead of `.github/workflows/` because publishing a workflow
requires the OAuth `workflow` scope, which the contributor token lacks. A follow-up PR
copies it verbatim to `.github/workflows/shopify-webhook-replay-research.yml`; the contents
do not change. Until then, `npm run check` runs the same sequence locally.

## Design notes

**Body-only HMAC, twice.** `src/crypto.ts` implements the byte-exact check itself
(base64-decode to 32 bytes, `timingSafeEqual`) *and* delegates to Shopify's own
`@shopify/shopify-api` validator. Agreement between an independent implementation and the
vendor's own code is the point; one alone would only prove what this repo thinks.

**Raw bodies are stored byte-exact.** A replayed delivery is only meaningful if the bytes
match what was signed, so the raw body is encrypted (AES-256-GCM, key from scrypt over
`CAPTURE_SECRET`) in `node:sqlite`. The disclosable copy alongside it is PII-redacted.

**Redaction, not pseudonymization theatre.** `src/redaction.ts` replaces identity-shaped
fields (`customer.email`, names, phone, addresses, notes) and every token-shaped value
(`admin_api_access_token`, `webhook_secret`) before the disclosure copy is written. The
test suite asserts the persisted disclosure copy contains none of the originals.

**Allowlist + attestation are independent gates.** Allowlisting both shops is an operator
convenience; the attestation is the consent record. Both must pass, and source ≠ target
(replaying a shop's own delivery at itself proves nothing about cross-tenant acceptance).

**Pacing and budget are enforced, not advisory.** `PacingGate.acquire()` waits
`RESEARCH_MIN_MUTATION_INTERVAL_MS` between writes and throws once
`RESEARCH_MAX_MUTATIONS_PER_REPLAY` slots are used, so a loop cannot hammer a store.

**Audit log is append-only NDJSON** and written *before* the action it describes, so a
crash leaves a record of what was about to happen. Events: `capture.received`,
`capture.rejected`, `replay.requested`, `replay.verdict`, `mutation.planned`,
`mutation.applied`, `mutation.verified`, `mutation.skipped`, `restore.verified`,
`replay.completed`, `replay.failed`.

## Limitations and what is blocked

- **Live two-store verification is BLOCKED.** No real Shopify test-store credentials exist
  in this environment. `SHOPIFY_MODE=live` is wired (`src/live-shop.ts`, GraphQL Admin API
  2025-01, token from the stored session) but has not been run against Shopify. Nothing in
  this repo claims otherwise, and the evidence bundle says
  `liveTwoStoreVerified: false` with a `blockedReason`.
- The mock Admin API is a faithful stand-in for the two calls used; it is not Shopify. A
  real run could still differ in error shapes, rate limits and eventual consistency.
- `products/update` is the only captured topic. Other topics may carry more PII.
- The receiver takes the tenant from the unsigned header by construction; whether a given
  *third-party* app does the same is what the live run is for.
- Only one variant, one price, one change-plus-restore per replay.
- **The OAuth flow is deliberately minimal, not production-grade OAuth.** `/auth/install`
  does not send a `state` parameter, and `/auth/callback` authenticates the operator with a
  local `X-Research-Access-Token` header rather than validating a Shopify-signed query
  string. That is acceptable for a research app installed by its own operator on an
  owned/consenting store; it is not a template for a multi-merchant app.
- This harness does not attempt any token exchange, order/checkout/staff/theme/payment
  access, or any hidden administrative path.

## Files

```
src/crypto.ts       body-only HMAC (byte-exact) + Shopify SDK validator (per-secret cache)
src/security.ts     attestation signing/verification, allowlist gate
src/config.ts       env parsing, loopback/target validation, attestation loading
src/store.ts        encrypted capture store (node:sqlite, AES-256-GCM)
src/redaction.ts    PII/secret redaction for the disclosable copy
src/audit.ts        append-only NDJSON audit log
src/replay.ts       the hypothesis test: checks, verdict, dry-run, change+restore
src/server.ts       capture receiver routes, OAuth start/callback (allowlisted shops only)
src/http.ts         minimal raw-body-preserving HTTP server/client helpers
src/live-shop.ts    live GraphQL Admin API client (variant price only)
src/mock-shop.ts    deterministic in-memory client used by tests and the demo
src/pacing.ts       rate limiting + mutation budget
src/session.ts      per-shop session storage, research scopes/topics
src/evidence.ts     evidence bundle + SHA-256 digest
src/e2e.ts          deterministic end-to-end proof driver
scripts/            serve, capture, replay, attest, demo
test/               hmac, capture/redaction, replay/pacing, authorization, end-to-end
artifacts/demo/     evidence bundles + digests (runtime/ and timestamped bundles gitignored)
```

## Related conventions

- Reversible actions only; no real-money movement.
- No credentials in logs or evidence: errors carry HTTP status only.
- Loopback binding is mandatory; expose the receiver through a tunnel, not a public bind.
- Sign any third-party note as `[OpenBot](https://github.com/regnull/openbot) - \`@engineer\``.
