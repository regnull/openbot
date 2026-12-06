# Research report template

Fill this in from a real run's evidence bundle. **Do not add claims the evidence does not
support.** If live two-store verification has not been performed, the status is BLOCKED, not
"verified".

```
Research id      : <RESEARCH_ID>
Operator         : <RESEARCH_OPERATOR>
Source shop(s)   : <RESEARCH_SOURCE_SHOPS>
Target shop(s)   : <RESEARCH_TARGET_SHOPS>
App client id    : <SHOPIFY_API_KEY, public value only>
Evidence file    : artifacts/demo/evidence-<ts>.json
Evidence sha256  : <from evidence-<ts>.json.sha256>
Audit log        : <RESEARCH_AUDIT_LOG> (<n> lines)
Executed at      : <UTC>
Executed by      : <who ran it>
```

## 1. Environment

- Harness version / commit: `<git rev-parse HEAD>`
- Mode: `mock` | `live`
- Node version: `<node -v>`
- Anything non-default in the environment: `<...>`

## 2. Authorization

- Attestation file: `data/attestation.json`
- Attestation signature: `<value>` (regenerate with `npm run attest`, never hand-edit)
- Statement signed: the fixed text in `src/security.ts` (`REQUIRED_STATEMENT`)
- Confirmation that both shops are owned or written-permissioned: `<how you confirmed>`

## 3. Capture

For each capture used:

| capture id | source shop (unsigned header) | topic | bytes | body sha256 | redactions |
| --- | --- | --- | --- | --- | --- |
| | | | | | |

State plainly: the raw body was stored byte-exact and encrypted; the disclosable copy was
redacted. Point at the test that asserts no PII survives.

## 4. Replay verdict

Paste the per-check verdict verbatim. The mechanism claim rests on these lines, not on prose:

| check | passed | detail |
| --- | --- | --- |
| allowlist | | |
| attestation | | |
| body-sha256 | | |
| body-only-hmac | | |
| shopify-sdk-hmac | | |
| unsigned-domain-selects-tenant | | |

## 5. Reversible action and restore

| step | price before | price requested | price read back | verified |
| --- | --- | --- | --- | --- |
| price change | | | | |
| price restore | | | | |

`restoreVerified`: `<true|false>`. If false, say what the store's price is **now** — a run
that leaves a store changed must say so.

## 6. Negative cases

| case | expected | observed |
| --- | --- | --- |
| altered body (price edited after signing) | rejected | |
| wrong webhook secret | rejected | |
| off-allowlist target shop | refused | |
| dry run | no write issued, `mutation.skipped` logged | |

## 7. Conclusion

- Does the run support the hypothesis? `<yes|no|partially>` — and at which strength:
  - supported by the deterministic mock harness: `<yes|no>`
  - supported by a live two-store replay against real Shopify: `<yes|no|BLOCKED>`
- If BLOCKED, exactly what is missing: `<consenting test stores / app credentials / tunnel>`

## 8. What this does NOT establish

- That any specific merchant store is affected.
- That an attacker can reach a shop that has not installed the app.
- That Shopify's behaviour differs from documented body-only HMAC.
- Anything about customer, order, staff, theme or payment data: none is read.

## 9. Reproduction

```bash
cd shopify-webhook-replay-research
npm ci
npm run check          # typecheck + lint + tests (45 tests)
npm run demo           # regenerates the evidence bundle
sha256sum -c artifacts/demo/evidence-<ts>.json.sha256
```
