# Evidence artifacts

Each `npm run demo` (and each CI run) writes a bundle here:

```
evidence-<timestamp>.json          what was executed and observed: capture receipt,
                                   per-check verdicts, mutation + restore readbacks,
                                   proves / doesNotProve, liveTwoStoreVerified, blockedReason
evidence-<timestamp>.json.sha256   digest, verify with `sha256sum -c evidence-*.sha256`
```

`evidence-reference.json` is the checked-in output of one local run on this machine, so a
reviewer can inspect a result without running anything. It is a **snapshot, not a claim**: it
proves the offline (mock two-shop) path works, and it records `liveTwoStoreVerified: false`
until someone with real Store A / Store B credentials runs the live path.

Regenerate at any time:

```bash
npm run demo                       # offline two-shop demo, writes a fresh bundle
npm run demo -- --keep-artifacts   # also keeps the runtime audit/DB files
```

The bundle is safe to share: shop domains, variant id, verdicts, timestamps. No access tokens
and no customer PII (the capture store keeps those, encrypted at rest and redacted, under
`data/`, which is gitignored).
