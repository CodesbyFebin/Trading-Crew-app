# Changelog
All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased] - 2026-12-26 (RC9 accessibility, RC10 SBOM coverage, Testnet workflow)
### Added
- Accessibility (WCAG 2.2 AA basics) across all 19 pages: screen-reader `<h1>` per page, accessible names on every input (live symbol/interval, approval subject, TOTP, skill name/arguments, JEV note checkbox), contrast fixes in `app.css`, `base.css`, `showcase.css` (muted greys darkened on light panels, grok-desk badges and heatmap alpha capped so dark ink stays >= 4.5:1). New `tests_e2e/test_ui_smoke.py::test_all_pages_pass_the_accessibility_audit` runs the audit in the three-browser CI matrix.
- `.github/workflows/testnet.yml`: operator-dispatched Spot Testnet `reconcile` / `kill` via `scripts/testnet_safety.py`; refuses to run without the Testnet secrets and reports why.
- SBOM: `scripts/sbom.py --extra` merges another pinned lock; the packaging workflow freezes the desktop environment and feeds it to the release SBOM, and records the Android Gradle dependency graph (`android-dependencies.txt`) with the APK.
### Verified
- Local audit: all 19 pages pass (lang, h1, alt, control names, input labels, no positive tabindex, contrast 4.5:1 / 3:1 large).
- Full suite with PostgreSQL: 369 passed, 3 skipped; UI verified at 1440 px and 390 px with no console error and no overflow.

## [Unreleased] - 2026-12-26 (RC7 receipts for OMS and kill actions)
### Added
- `Oms(..., proof=log, proof_context=...)` emits one signed `crew-proof/v1` receipt per order transition (submit/submitted/ack = PENDING, fill = APPROVED, cancel = KILLED, expire/reject = REJECTED), with the order-intent hash covering the order state and the execution hash covering the fill. A duplicate fill emits nothing. Receipts carry the `:oms` strategy-version suffix.
- `CrewSystem.engage_kill` and `reset_kill` write a `kill-switch-v1` receipt (KILLED / APPROVED); a receipt failure is recorded in `receipt_errors` and never blocks the kill.
- `result["receipts"]["count"]` now counts OMS and decision receipts together.
- Tests: OMS transition receipts, kill/reset receipts, receipt-failure-does-not-block-kill.

## [Unreleased] - 2026-12-26 (RC7 OMS integration, RC8 multi-symbol + cost-adjusted research, RC10 backup)
### Added
- Engine: every D4 paper fill is recorded as a durable OMS order (submit -> submitted -> acknowledged -> filled) in the append-only `order_events` log; `result["oms"]` reports the count and a restart rebuilds the same orders. The fill receipt's order-intent hash now includes the OMS client_order_id.
- `crew/ml.py`: `trading_metrics()` prices a long-only rule on the out-of-sample bars with a `cost_bps` charge on every position change; `evaluate()` reports it for the model and both baselines; `scripts/train_eval.py --cost-bps`.
- Dataset workflow: `multi-symbol` job (ETHUSDT, BNBUSDT) alongside the multi-period job. Both artifacts verified against their manifests and committed under `research_data/`.
- `scripts/eval_all.py`: evaluates every dataset under `research_data/` and writes `reports/examples/ml-multisymbol-example.json`.
- `scripts/backup_db.py`: sqlite online backup + sha256/row-count manifest, `verify`, and `restore` that refuses to overwrite; `tests/test_backup.py`.
### Research result (2025-01, 1h, n=560 out-of-sample each, 10 bps per position change)
- BTCUSDT accuracy 0.4661, log loss 0.7524 vs majority 0.6962, net return -0.1701 (buy-and-hold +0.0466).
- ETHUSDT accuracy 0.5268, log loss 0.8167 vs majority 0.6966, net return -0.2703.
- BNBUSDT accuracy 0.4857, log loss 0.7331 vs majority 0.6979, net return -0.2006.
- No symbol shows an edge; the model remains ineligible for live trading.

## [Unreleased] - 2026-12-26 (RC6 packaging + SBOM; RC4 Testnet kill control)
### Added
- `scripts/sbom.py`: CycloneDX 1.5 SBOM from `requirements.lock` (one pypi-purl component per pin, lock sha256, build provenance from the GitHub environment). Wired into the CI security job (artifact) and the release job (published with SHA256SUMS).
- `Oms.kill_all(reason)`: cancels every open order, venue-first when a venue is attached; a failed venue cancel marks the order UNKNOWN instead of reporting it cancelled. `TestnetVenue.cancel_all(symbol)` uses the testnet-only cancel-all endpoint.
### Fixed
- `desktop/build_deb.sh`: dpkg-deb refused the package because the inherited umask/setgid left the control directory at 2775; the script now clears the setgid bit and sets 0755/0644 explicitly.
### Verified locally
- Linux `.deb` built (42.6 MB), extracted, the bundled binary started headless, `/health/ready` returned ready and `tokens.json` was mode 600.
- Firefox and WebKit cannot launch in this sandbox (missing libXcursor/libgtk-3/libgdk-3, no root): three-browser testing still has to run in CI.

## [Unreleased] - 2026-12-26 (RC3 OMS hardening: 12 findings)
### Fixed
- Atomic fencing: `try_acquire_lease` (token = MAX+1 in one conditional INSERT, partial unique index on (name, token)) and `append_order_event_if_lease` (EXISTS check + INSERT in one statement) replace the read-then-write lease helpers; a stale token writes nothing. `leases` gains `expires_ms` and `kind` (SQLite and Postgres, with migration; Postgres columns widened to BIGINT).
- Transitions are validated before the event is persisted, so an illegal event leaves no row behind.
- An execution writer (constructed with a venue) must hold a lease and its token.
- `recover()` persists UNKNOWN on a failed query or an unrecognised venue status, handles PARTIALLY_FILLED, prices each increment from the change in cumulative quote quantity, and uses a per-application fill id (`recover:<executedQty>`).
- `submit()` binds a client_order_id to its intent: a conflicting payload raises instead of returning the old order.
- Fill identity is namespaced by venue and symbol; `Order` is a frozen dataclass (immutable projection); `reconcile()` reports UNKNOWN_VENUE_STATUS.
- Tests: `tests/test_oms_hardening.py` (12 SQLite tests + a PostgreSQL concurrency test).

## [Unreleased] - 2026-12-26 (RC5 workspace shell: status strip + page switcher)
### Added
- `#wsbar` workspace strip on every one of the 19 pages: data class (LIVE PUBLIC · READ-ONLY vs NO LIVE FEED · REPLAY SAMPLE), strategy evidence class, kill state. MODE and EXECUTION stay in the nav badges, so nothing is said twice.
- Page switcher (Ctrl/⌘ K or the "Pages · Ctrl+K" button): filterable list of the 19 pages, arrow keys + Enter to open, Esc to close, `role="dialog"`/`aria-modal`.
- `tests/test_workspace_ui.py`; verified in headless Chromium at 1440x900 and 390x844: all 19 pages render the strip with no console error and no horizontal overflow, and the switcher navigates (Ctrl+K -> "risk" -> Enter -> Risk Console).

## [Unreleased] - 2026-12-26 (RC3 durable OMS, RC2 real dataset + walk-forward evaluation)
### Added
- `crew/oms.py`: event-sourced durable OMS (append-only `order_events`), idempotent `client_order_id` and `fill_id`, partial fills with weighted average price, lease fencing (`Lease`, monotonic token, `Fenced`), crash recovery from the log, `recover(query)` after a restart (leaves UNKNOWN on a failed query), `reconcile(venue_orders)` drift report, `TestnetVenue` adapter over the testnet-only client. `tests/test_oms.py`.
- `crew/ml.py` + `scripts/train_eval.py`: causal features, h-bar label, embargoed expanding-window walk-forward, deterministic logistic-regression baseline, naive baselines, metrics (accuracy, log loss, Brier). `tests/test_ml.py`.
- `research_data/BTCUSDT-1h-2025-01`: the real dataset produced by the dataset workflow (744 BTCUSDT hourly bars, Jan 2025, sha256 d1907df1024d6c75…, 0 gaps/duplicates); `reports/examples/ml-walkforward-example.json` is the evaluation run (pooled accuracy 0.466 vs 0.507 base rate; log loss 0.752 vs majority 0.693 — no edge demonstrated).
- `numpy==2.5.5` pinned; `order_events` and `leases` tables in both stores.
### Verified
- Dataset workflow run 51856343101 succeeded on push; the artifact manifest sha256 matches a local recomputation.
- Full suite with PostgreSQL: 331 passed, 3 skipped, 0 failed.

## [Unreleased] - 2026-12-26 (RC1 risk edge cases, RC4 receipt hardening + integration, RC2 dataset tooling)
### Added (this round)
- Receipts are emitted per decision: `CrewSystem(proof=ReceiptLog)` signs one `crew-proof/v1` receipt for every D4 paper fill and every risk veto into the append-only `receipts` table; `GET /api/receipts` returns the chain and its verification. No key configured -> `NOT_CONFIGURED`, never a placeholder.
- `crew.proof`: chain-head checkpoints (`make_checkpoint`/`verify_checkpoint`) detect a truncated or rewritten chain; key statuses `active`/`retired`/`revoked` (retire keeps history verifiable, revoke invalidates it); key ids are immutable, validated and a revoked key cannot be reactivated; `ReceiptLog` appends and verifies the chain across runs.
- `crew/datasets.py` + `scripts/fetch_binance_klines.py` + `.github/workflows/dataset.yml`: reproducible public kline datasets with a sha256 manifest and QA counters (fetch runs on a GitHub runner; exchange hosts are blocked in this sandbox).
- Regression tests for the three risk-engine edge cases (shutdown race, worker startup failure, invalid timeout) and the receipt hardening.
### Fixed (this round)
- `crew/risk.py` rechecks `_closed` after the worker returns, fails closed when the worker cannot start, and rejects NaN/infinite/negative/zero/non-numeric timeouts (commits 7ea1537, with tests added here).
- `crew/proof.py` rejects unsigned extra fields, non-UTC timestamps, non-finite JSON values and malformed key ids (commit 896b086, with tests added here).

## [Unreleased] - 2026-12-26 (RC1 audit + RC4 receipts)
### Fixed
- `crew/risk.py`: every `RiskEngine` started a daemon `risk-check` thread that never exited. The suite leaked 81 of them, and under a 1.6 GB memory limit thread creation then failed (`RuntimeError: can't start new thread`) — the cause of the intermittent `test_two_concurrent_runs_sqlite_file` failure. The worker now exits after `IDLE_EXIT_S` idle seconds and is restarted on the next check; `shutdown()` stops it and later checks fail closed.
- bandit: the 10 medium findings are resolved — the public market-data fetch pins the https scheme and the fixed host (`_public_url`), the constant-only SQL interpolations in `crew/store.py` and `crew/memory.py` carry justified `# nosec B608`, and the desktop launcher's loopback default / local health URL carry justified `# nosec B104`/`B310`. CI now runs bandit at `-ll` (medium and above).
- Promotion approvals now sign the evidence digest: `Approval.evidence_digest` is part of the HMAC payload, so an approval cannot be moved to different evidence.
### Added
- `crew/proof.py`: `crew-proof/v1` Ed25519-signed decision receipts with a hash chain, a public-key `KeyRing` with rotation and retirement, `verify_receipt`/`verify_chain`, `scripts/verify_receipts.py` and `scripts/new_proof_key.py`. Not yet emitted by the paper engine.
- `cryptography==51.0.1` (with `cffi`, `pycparser`) in `requirements.txt` and `requirements.lock`.
- `tests/test_proof_receipts.py`, `tests/test_risk_worker_lifecycle.py`.
### Verified in this round
- PostgreSQL 16.2 server started locally: the full suite passes with `TEST_DATABASE_URL` set and `REQUIRE_POSTGRES=1` (270 passed, 3 skipped) — the Postgres store, engine-on-Postgres, TRUNCATE guard, 8-session concurrent migration and the Postgres concurrent-run test all run and pass.
### Fixed (RC1)
- Documentation workflow: `scripts/build_docs_src.py` now rewrites `reports/LIVE_GATES.md`, `docs/trading-lifecycle.md` and `docs/assets/...` links when it copies README sections into `docs/`, and `trading-lifecycle.md` is in the mkdocs nav; `mkdocs build --strict` completes with 0 warnings.
- `requirements.lock`: `opentelemetry-api` 1.45.1 -> 1.45.2 (pip-audit: CVE-2026-126360).
- `.github/workflows/pages.yml`: the PR-docs `concurrency:` block was a flow mapping holding `${{ github.ref }}`, which is not valid YAML (the workflow could not load); rewritten in block style, and the docs workflow now also validates strict builds on pull requests.
### Added
- Promotion statistics are validated: `crew.modes.Stats` rejects NaN, infinity, wrong types and negative day counts, and `gate()` returns a denial instead of raising when it is handed malformed statistics.
- Durable mode state: `ModeController` writes every mode change to the append-only audit log (`mode_state`) and restores the last mode on start-up; unknown, unreadable or unverifiable state fails closed at PAPER, a live rung only restores while `LIVE_ENABLED=true`, and a promotion that cannot be recorded durably is refused.
- `crew/evidence.py`: promotion statistics derived from the ledger, D4 result, drill report and walk-forward report with a sha256 digest; `/api/approvals` records the digest and `/api/mode` only honours an approval whose digest still matches.
- CI security job: bandit (high severity), pip-audit on `requirements.lock`, and `scripts/check_secrets.py` (committed-credential scan); every workflow action is pinned to a commit SHA.
### Added (2026-10-24)
- Read-only Binance Spot public REST/WebSocket feed for live quotes and candles, status/freshness, reconnects, and authenticated API/UI delivery. Feed is isolated from strategy evaluation, paper fills, risk state and PnL; no account or order integration.
### Changed
- Migrated FastAPI service startup and feed cleanup to the lifespan lifecycle, including cleanup if startup fails.
- Corrected Binance Spot `bookTicker` parsing for the documented payload shape (no `e` field); expose bounded rejection diagnostics for unexpected stream messages.
### Added (2026-10-23)
- Fixed chronological S15 train/validation/holdout replay windows for all six parameter variants; per-fold source provenance, QA, costs, open-position marks and reconciliation.
- Durable kill-state recovery across restarts via the append-only audit journal, plus an owner-only HMAC/TOTP reset route and dashboard control.
- Deterministic replay-chaos tests for duplicate, reordered, crossed, halted, gap and stale feed cases.
### Added / changed (round 4)
- Automatic daily-loss kill through the same path as the API kill; kill/fill serialisation; `daily_loss_kill` drill (6 drills).
- PAPER hard cap above the existing LIVE_APPROVAL checks; API hardening (health endpoints, bounded queries, `research` permission and 16 KiB cap for skills, WebSocket permission and channel allowlist).
- Postgres append-only triggers created only if missing; single-worker risk check.
- Stricter replay tick validation and connector contract; no-lookahead test.
- Batch SLA (10 s) for S01/S09/S10, fixing the intermittent concurrent-run failure; `websockets` pinned so `/ws/*` works under uvicorn.
- CI fails if the Postgres tests are skipped.
### Added (round 3)
- `run_id` isolation for all ledger/store tables (SQLite + Postgres) with migration and concurrent-run tests.
- LLM usage metering (provider `usage`; verified free prices; UNKNOWN otherwise).
- Prometheus metrics at `/api/v1/metrics` (auth-protected).
- Offline L2 order book and feed-staleness / clock-drift guard (`crew/orderbook.py`, `config/feed_guard.json`).
- Lightweight Charts candlesticks with fill markers; risk-limit utilisation heatmap; `/api/candles`, `/api/risk/utilisation`.
- Schema for `L2Book` (27 schemas); `AdvisoryNote` gains token and cost fields.
### Added
- Open-source files: LICENSE (MIT), CONTRIBUTING, CODE_OF_CONDUCT (Contributor Covenant 2.1), SECURITY, issue/PR templates, FUNDING, AGENTS.md, llms.txt.
- JSON Schemas (draft 2020-12) for 26 typed models in `schemas/`, with a validation test.
- MkDocs documentation site published to GitHub Pages; favicon and social meta tags.
- Detailed README.

## [0.3.0] - 2026-10-20: review fixes
- Fresh-clone-safe tests (D5 skips without the archived project); Dockerfile, docker-compose (app, postgres, redis); CI workflow.
- Pinned dependencies (`requirements.txt`, `requirements.lock`); runtime reports untracked.
- Header-only auth, WebSocket first-message auth, optional owner TOTP; Playwright smoke tests.
- Agents wired to real offline work: 32 of 34 enabled agents invoked per paper day; S16 set to DISABLED_IDLE.

## [0.2.0] - 2026-10-20: audit and brain layer
- `reports/AUDIT.md`; real Postgres and Redis Streams adapters; SQLite write lock.
- Shared append-only memory; 15 deterministic trading skills; S15 backtests API.
- Advisory-only LLM router (OpenRouter, Kilo, Groq, Cline) and the JEV assistant.

## [0.1.0] - 2026-10-20: initial
- Paper-only multi-agent platform: risk engine, kill switch, mode ladder, append-only ledger, D1–D5 desks, dashboard, drills.
