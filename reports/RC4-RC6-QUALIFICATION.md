# MAX RC4–RC6 qualification
Baseline: 9d1ba9984df04601f147cf0f144145c93856c311. Draft only; no live orders.

- Receipt append is serialized across connections; a separate anchor keyring can verify
  checkpoint anchors, including genesis. Export the full receipt log to JSONL, then run
  `scripts/create_checkpoint.py receipts.jsonl receipt-keys.json anchor-keys.json anchor-id checkpoint.json`
  on the independently controlled anchor machine with CREW_ANCHOR_KEY_HEX set there.
  Verify with `scripts/verify_receipts.py receipts.jsonl receipt-keys.json checkpoint.json anchor-keys.json`.
  Keep the latest checkpoint outside the application database. No external anchor has been provisioned.
- D4 fills, vetoes and terminal rejection outcomes and D1–D3 research outcomes have signed
  run-report receipts when a valid key is configured. These are post-run receipts, not a
  crash-atomic decision/outbox protocol. D5 remains archived; administrative and OMS event
  coverage is not complete.
- The Testnet safety CLI reconciles a real authenticated snapshot or explicitly cancels
  specified Testnet symbol orders and reads back open orders. It needs a dedicated
  Testnet account, a durable ledger and configured Testnet credentials. Do not use a live
  account. A local kill is persisted before remote cancellation; successful cancellation
  is not confirmation of flat inventory. Network failures are non-passing.
- Research workflow runs four fixed historical windows independently using public data only.
  The majority probability baseline now uses the training fold, not the held-out labels.
  Historic Jan 2025 evidence remains unchanged; no claim of predictive edge or promotion.
- Browser CI runs 19 pages at desktop and mobile widths across three engines, including
  keyboard page switcher, focus and navigation. Packaging builds Linux, Windows and Android
  on PRs and attests outputs; no release on PRs. Python lockfile CycloneDX SBOM is generated
  in CI; it does not cover all Android/desktop transitive dependencies.
- A successful CI run, independent retrieval of artifacts and real Testnet qualification
  remain necessary before any release. No release or merge is authorized.

## Executed research evidence (commit 1e6ddb9f)
Run: https://github.com/CodesbyFebin/Trading-Crew-app/actions/runs/51861310291.
Four artifacts downloaded and matched to GitHub's ZIP SHA-256; manifest verification and
local re-evaluation agreed to within 1e-10 for both model and majority log loss.
All windows had zero gaps, duplicates, invalid prices and out-of-order bars.

| Window | Bars | OOS n | Accuracy | Log loss | Majority loss | Artifact ID |
|---|---:|---:|---:|---:|---:|---:|
| 2021-01 | 744 | 560 | 0.5482 | 0.7068 | 0.6959 | 17877808781 |
| 2022-06 | 720 | 560 | 0.4964 | 0.7132 | 0.6927 | 17878371162 |
| 2023-08 | 744 | 560 | 0.5107 | 0.7475 | 0.6947 | 17877372946 |
| 2024-03 | 744 | 560 | 0.5357 | 0.7043 | 0.6944 | 17877602123 |

Dataset manifest hashes, in the same order:
- e23961aacad9c8803b61ef1aed48c8d8b84916cfda88d4586c293c0fb56f72c4
- d4e969864b62dacad78588ae0a07ef7f80a163063b7f0466eca38fe87e0aa686
- 4e1720f9bf10d2b185534b7ba6eb16709023b720a641cb09fac4a0ce733b2c69
- 08e363eeb2f544d5945282defd4e980dbe7a4983883a9e0ce33c4b157b103703

No edge: all four model log losses exceed the causal majority baseline.
Jan 2025 rerun with corrected training-only majority baseline: accuracy 0.4661,
model log loss 0.7524 vs majority 0.6962. Historical report left untouched.
