# Security notes

This harness runs against real Shopify stores, so its own security posture matters as much
as the hypothesis it tests.

## What the app is allowed to do

| Capability | Scope |
| --- | --- |
| Read a product variant price | `read_products` |
| Set that variant's price, then restore it | `write_products` |
| Receive `products/update` webhooks | `products/update` subscription |

Nothing else. No customers, orders, checkouts, staff, themes, payments, or discounts. No
token exchange beyond Shopify's documented OAuth code exchange. There is no hidden admin
route, no credential capture, and no outbound exfiltration: the only writes are to local
`data/` files.

## Secrets

- `SHOPIFY_WEBHOOK_SECRET`, `CAPTURE_SECRET`, `ATTESTATION_SECRET`,
  `SHOPIFY_ADMIN_ACCESS_TOKEN` come from the environment and are never logged.
- `src/live-shop.ts` reports Admin API failures as `responded <status> for <shop>`. The
  response body is dropped because it can echo request metadata; the access token is sent
  only in the request header.
- `.env` is gitignored; `env.example` holds placeholders only.
- `data/` is gitignored. It holds `data/sessions.json` — each installed shop's **plaintext
  OAuth access token** — and `data/attestation.json`, the signed authorization attestation.
  Both are per-run local state; committing them would leak a token and pin a stale
  attestation, so `npm start` / `npm run replay` create them outside git.
- The webhook HMAC is a signature, not a secret — storing it is required for exact replay and
  is safe to disclose.

## Captured data

- Raw bodies are required byte-exact for a meaningful replay, so they are stored encrypted
  (AES-256-GCM, key derived with scrypt from `CAPTURE_SECRET`) in `node:sqlite`.
- The disclosable copy is redacted first: `customer.email`, names, phone, shipping address
  and free-text notes are replaced, and token-shaped values (`admin_api_access_token`,
  `webhook_secret`) are replaced with `[redacted-secret]`. Tests assert the persisted copy
  contains none of the originals.
- Capture DBs (`*.db`) and audit logs are gitignored per run; only the evidence bundle
  (domains + variant ids + verdicts, no PII, no tokens) is intended to be shared.

## Exposure

- `RESEARCH_BIND_HOST` must be loopback (`127.0.0.1`, `localhost`, `::1`). Do not bind
  `0.0.0.0`; put a tunnel in front if Shopify needs to reach the receiver.
- The capture receiver rejects any delivery whose body HMAC does not verify, and logs the
  rejection before returning 401.
- OAuth start/callback only accept shops that are on `RESEARCH_TARGET_SHOPS`.

## Blast radius

- Exactly one variant (`RESEARCH_VARIANT_ID`) and exactly one price
  (`RESEARCH_TARGET_PRICE`) can be written.
- At most two writes per replay (change + restore), spaced by at least
  `RESEARCH_MIN_MUTATION_INTERVAL_MS`.
- Restore only happens after the change is verified by readback. If the change did not take,
  the harness stops rather than writing over state it does not understand.
- Dry run is the default and issues no writes at all.

## Reporting a problem

If you find a defect in the harness, do not include a real store domain or token in the
report; the evidence bundle already shows the shape of a run with placeholders.

---

Notes left on third-party systems are signed `[OpenBot](https://github.com/regnull/openbot) - `@engineer``.
