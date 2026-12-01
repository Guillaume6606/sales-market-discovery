# Changelog

All notable changes to this project will be documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

### Production recovery (2026-11-30)
- LeBonCoin: a denied request is retried on a new proxy session. Since the sticky-session change the retry reused the denied exit IP, so all 3 attempts failed together (14 failed scheduled runs out of 42 on 2026-12-01, none recovered by a retry).
- Scheduler: LeBonCoin enqueues at most 2 due products per 5-minute tick, longest-waiting first, and a product whose last run failed is retried after 15 minutes instead of its full interval. Scanning all 6 products in the same seconds ended in a denial on every scheduled cycle (7 failed runs out of 18 on 2026-12-01).
- Halved scan frequency: the default product scan interval goes from 60 to 120 minutes (API, Product Setup form and catalog seed); existing products are updated through the API.
- Vinted: search moved to `api.vinted.fr/svc-catalogue/items` and rejects non-browser TLS fingerprints (0 successful run since 2026-09-14). The transport now uses `curl_cffi` Chrome impersonation, reads condition and brand from `item_box`, and takes listing details (description, one photo) from the public item page. Dropped the `vinted-scraper` dependency.
- LeBonCoin: denied detail fetches start a detail-only cooldown (`leboncoin_detail`); searches keep running. A search denial still pauses both.
- LeBonCoin: `SCRAPING_PROXY_SESSION_SUFFIX` pins one proxy exit IP per client session. With per-request rotation DataDome rejected most follow-up requests of a session (detail fetches 8/21 rotating vs 21/21 pinned).
- LeBonCoin: listing-detail fetches use the same bounded fresh-session retry as searches; a single denied detail no longer starts the shared cooldown (0 of 27 details were fetched on the first production run).
- LeBonCoin: upgrade `lbc` 1.1.2 → 1.2.1 (1.1.2 was rejected by DataDome on every request since 2026-11-23) and retry a denied search on a fresh rotating-proxy session, twice at most, before starting the shared cooldown.

### Revenue pilot
- Fixed the operator journey end to end: Product Setup loads the selected product, manual triggers honor the chosen providers and report queue failures (503), alert events on Alerts and Home identify the listing and delivery status, Listing Explorer counts and sorts with score filters, Discovery tolerates missing trends, selectors work by id, feedback `updated_at` is stamped, and listing reviews no longer assume free shipping.
- Added an optional home ingestion worker (`WORKER_ROLE`, `REMOTE_PROVIDERS`, `arq:queue:remote`, `/health/workers`, `docker-compose.home.yml`, tailnet-only db/redis gateway) to ingest LeBonCoin from a residential connection; defaults unchanged. See `docs/home-worker.md`.
- Added opt-in eBay.fr sold-comparable proposals (`SOLD_COMPS_ENABLED=false`, migration `0014_sold_comp_proposals`): weekly bounded fetch, identity-filtered median and quartiles per condition, operator approval creates a verified valuation reference; unapproved proposals never authorize alerts. The parser is not yet validated on live eBay HTML. See `docs/sold-comps.md`.
- Added a pilot catalog of 37 exact lens references, loaded inactive with `scripts/seed.py --catalog pilot-lenses`, and decision-ready French Telegram alerts with estimated maximum buy price, contribution at ask/max/offer and a deterministic negotiation draft.
- Shared title and valuation token normalization ("24-70mm", "f/2.8L") and explicit product identity tokens (`required_tokens`, `excluded_tokens`, migration `0015_product_identity_tokens`), exposed in the product API and Product Setup. Held-out synthetic titles: false negatives 18/33 → 2/33, false positives 1/52 → 1/52.

### Production reliability
- Build and run frozen, non-editable dependencies; retain writable worker reports and use ARQ's built-in heartbeat. Deployment now backs up the database before migration and rejects unsafe quick deployments.
- Distinguish successful ingestion, empty results and failures; bound LeBonCoin pagination and persist source-denial cooldowns across workers, including detail requests.
- Correct eBay seller-feedback normalization, remove unsupported transaction-count evidence and migrate historical seller proxies without deleting listings.
- Require current listing details for vision decisions; preserve all VLM, human-review, valuation and trade-ledger features.
- Align ORM index metadata with existing migrations and repair stale container/data-quality smoke checks. See `docs/production-readiness-2026-10-03.md` for deployment evidence and remaining provider-access limits.

### Human VLM review
- Added a local Streamlit review interface for five hosted models on 30 shared selection listings, with blinded per-field judgments, saved human assessments, JSON export and measured timing / derived cost comparison.

### Simplified VLM extraction
- Completed 12-model development/selection comparison, four-finalist holdout and seeded runtime repetitions; retained Gemini 3.1 as the practical default and identified Scaleway Gemma 4 as the cheaper strong alternative.
- Replaced generated evidence and unknown-field lists with seven bounded factual fields and a directive prompt.
- Added expanded Scaleway pricing, explicit reasoning controls, historical V2 display, conservative V3 gates and a resumable benchmark runner.
- Added frozen development/selection/holdout evaluation with assessor provenance and paired group confidence intervals.

### Fixed
- Validate Gemini vision JSON Schema through the correct SDK field, enforce exclusive evidence sources, and support tested Gemini 3.1/3.5 Flash-Lite models with explicit pricing and minimal thinking. Use 3.1 Flash-Lite as the provisional vision default.

### Listing photo analysis
- Added factual photo/text extraction through Gemini, Scaleway Mistral Small or a configured local multimodal endpoint, with strict evidence validation and bounded image downloads.
- Added migration `0012_listing_vision` for separate shadow results, durable request leases, cache reuse and atomic per-currency budget reservations with reconciliation.
- Added vision status, evidence and spending visibility to listing details and Health; enforced mode blocks incomplete, contradictory, accessory and uncertain-variant results while preserving France delivery and financial gates.
- Replaced the retired enrichment default with Gemini 2.5 Flash-Lite and removed unsupported text-only photo-quality/authenticity scores.
- Added a private evaluation export/runner with duplicate-split checks, field metrics, baseline deltas and explicit unknown results when human labels are absent.

### Provider quality and France delivery
- Added Cash Converters individual-store offers to product selection, scheduled ingestion and purchase valuation.
- Added explicit France delivery evidence, expiring operator confirmation and migration `0011_france_delivery`; unknown delivery or shipping blocks actionable valuation.
- Added target-model classification for devices, bundles, accessories, empty packaging, parts and wrong variants; LLM failures no longer pass automatically.
- Wired Vinted proxy/session handling with bounded retries and cooldowns; corrected ingestion health labels and completed-fetch denominators.
- Restricted eBay searches to fixed-price offers deliverable to France and use only supported France/EUR shipping quotes.
- See `docs/provider-quality-france.md` for setup, measured probes and limitations.

### Personal resale profit workstreams
- Added reviewed valuation references with exact-token/condition checks, evidence expiry, explicit destination costs, net contribution and maximum buy price, plus an operator page and APIs.
- Added a separate trade ledger, inventory capital, signed realized profit, monthly overhead, settlement workflow and CSV export.
- Replaced PMN-only alert eligibility with current verified valuation, listing freshness and configured available-capital checks. Persisted delivery events now support bounded retries and duplicate enqueue prevention.
- Connected manual and scheduled ingestion to detail fetching, scoring and alerts; added product scan intervals, overlap protection, truthful failure/no-data outcomes and worker-aware readiness.
- Disabled unsupported sold ingestion, separated observation provenance, retained first-seen timestamps and change events, and added a dry-run-first archive/quarantine tool for historical LeBonCoin sold proxies.
- Revalidated operator monetary displays at read time, allowed loss feedback, and excluded unknown sold evidence and foreign currencies from EUR statistics.
- Replaced SQLite integration fixtures with isolated PostgreSQL schemas, removed network initialization from connector unit fixtures, registered migrations without importing the app, and added ingestion image builds to CI.


### Added
- **20 new product templates in `scripts/seed.py`** — Batch 2 candidates selected for high absolute margin (BUSINESS_ROADMAP §5 criteria): MacBook Air M1/M2, Fujifilm X100V, iPhone 14, DJI Mini 4 Pro, Steam Deck OLED, Apple Watch Ultra 2, Bambu Lab P1S, Nintendo Switch 2, RTX 4070, Garmin Fenix 7, Technics SL-1200, iPad Air 5, Dyson V15/Airwrap, AirPods Max, Meta Quest 3, Tamron 28-75, Sonos Beam, Seiko Presage Cocktail Time. Six new categories (Computers, Smartphones, Tablets, Drones, Home, 3D Printing); per-product `words_to_avoid` tuned for substring matching (variant exclusion, iCloud locks, accessory-only listings).
- **eBay Browse API connector** — Full rewrite of `ingestion/connectors/ebay.py` off the decommissioned Finding/Shopping APIs: OAuth2 client-credentials with token caching, `item_summary/search` on `EBAY_FR` for active listings, `getItem` for details. Sold data returns empty until Marketplace Insights is granted (PMN falls back to active-listing statistics). New `EBAY_CERT_ID` env var. Condition normalizer learned eBay FR labels ("Ouvert (jamais utilisé)" → like_new, "Reconditionné" → good).
- **eBay account deletion webhook** (`GET/POST /webhooks/ebay/account-deletion`) — Challenge-response handshake + notification acknowledgment required to flip a production eBay keyset to compliant. Configured via `EBAY_VERIFICATION_TOKEN` and `EBAY_DELETION_ENDPOINT_URL`; already public through the existing Caddy `/webhooks/*` route.
- **Residential proxy support** (`SCRAPING_PROXY_URL`) — Single env var routes all scraper traffic through a rotating residential proxy: curl_cffi session, Playwright persistent context, and the LeBonCoin `lbc.Client`. Fixes DataDome blocking of the datacenter VPS IP.
- **VPS deployment infrastructure** — One-command deployment via `make deploy` with rsync + SSH
- **Caddy reverse proxy** — Auto-HTTPS via Let's Encrypt, basic auth on dashboard/API, public webhook endpoint for Telegram
- **Production docker-compose override** (`docker-compose.prod.yml`) — Restart policies, log rotation, resource limits, db healthcheck
- **Dev docker-compose override** (`docker-compose.override.yml`) — Auto-loaded for local dev, keeps ports and gcloud mount out of base config
- **Makefile deployment targets** — `deploy`, `deploy-quick`, `remote-logs`, `remote-health`, `remote-status`, `remote-shell`, `remote-db`, `backup`, `setup-vps`, `telegram-setup`, `telegram-test`, `caddy-hash`
- **VPS provisioning script** (`infra/setup-vps.sh`) — Docker install, firewall, systemd service, backup cron
- **Database backup script** (`infra/backup.sh`) — Daily pg_dump with gzip and 14-day retention
- **Systemd service** (`infra/systemd/market-discovery.service`) — Auto-start on VPS reboot

### Changed
- Restructured `docker-compose.yml` — Ports and dev-only mounts moved to `docker-compose.override.yml` (auto-loaded, no workflow change)
- Remote deployment targets use `docker compose` (v2 plugin) on VPS

---

### Added
- **Enriched data model** — Three new tables (`listing_detail`, `listing_enrichment`, `listing_score`) for capturing logistics, seller psychology, temporal signals, and product completeness
- **Selective detail fetch** — 2nd-pass detail page fetching for promising listings with cold-start fallback
- **LLM enrichment pipeline** — Hourly batch job analyzing listings via Gemini Flash for urgency, completeness, photo quality, fakeness, and seller motivation
- **Composite action scores** — `arbitrage_spread_eur`, `net_roi_pct`, `risk_adjusted_confidence` materialized after each enrichment batch
- **Shared condition normalization** — Extracted from 5 connector files into `libs/common/condition.py`
- **Scored listings API** — `/products/{id}/scored-listings` endpoint with sort and confidence filter
- **Enrichment health monitoring** — `/health/enrichment` endpoint tracking pipeline freshness

### Changed
- Connectors now use shared `normalize_condition()` instead of per-connector implementations

---

- **Enrichment batch job** (`ingestion/enrichment.py`): hourly ARQ cron job that queries listings with detail but no enrichment (or stale enrichment), calls Gemini Flash LLM via `get_genai_client()`, and upserts results into `listing_enrichment`; supports both fresh and re-enrichment buckets with configurable batch sizes
- **Enrichment smoke tests** (`tests/smoke/test_07_enrichment.py`): 12 structural tests for `parse_enrichment_response` (score clamping, missing keys, markdown fences, null booleans) and a skippable golden-set accuracy test class; all structural tests run without network access
- Registered `run_enrichment_batch` in `WorkerSettings.functions` and `WorkerSettings.cron_jobs` (every hour at :30)


- **Multi-page Streamlit UI**: converted monolithic 1041-line `ui/app.py` into 6-page multi-page app with auto sidebar navigation
- **Health & Observability page** (`5_Health.py`): system status banner, per-connector health cards, stale product warnings, ingestion run history with pagination, PMN computation status, aggregate PMN accuracy (worst/best products), connector audit quality
- **Alert Management page** (`6_Alerts.py`): alert precision dashboard, alert rules CRUD, rule testing, alert events timeline with pagination, one-click feedback buttons (interested/not interested/purchased)
- **Shared UI library** (`ui/lib/`): centralized API client with Docker/localhost auto-fallback, 20+ fetch functions covering all backend endpoints, display formatters (confidence badges, relative times, discount formatting)
- PMN confidence column in Discovery table (ProgressColumn)
- PMN accuracy section in product detail panel (hit rate, MAE, matched sales count)
- Pagination on Discovery, Listing Explorer, and Alert Events pages
- `st.dataframe` with `column_config` for Discovery table (replaces row-by-row rendering)
- Loading spinners on all data fetches
- Cross-page navigation from Listing Explorer to Discovery (select product → view in Discovery)
- LLM validation badge and filter toggle in Listing Explorer
- Smart column toggle in Listing Explorer (default 7 columns, toggle for all 12)
- `words_to_avoid` and `enable_llm_validation` fields in Product Setup form
- `st.number_input` for price fields in Product Setup (replaces text inputs)
- Per-product ingestion history expander in Product Setup
- Job ID display and status check in Import Data page
- Queue status section in Import Data page

### Changed
- **UI architecture**: `ui/app.py` stripped to ~24-line entry point; all page logic moved to `ui/pages/` directory
- **API URL resolution**: auto-probes Docker hostname then falls back to localhost, works in both Docker and local dev without manual config
- **Discovery filters**: "Delta vs PMN" slider (negative %) replaced with "Minimum Discount %" (positive = better deal)
- **Listing Explorer `is_sold`**: now sends Python booleans instead of string `"false"`/`"true"`

### Removed
- Monolithic tab-based navigation in `ui/app.py`
- Row-by-row rendering loop in Discovery tab

---

- URL slug title fallback for Vinted connector — extracts title from `/items/{id}-{slug}` when CSS selectors fail
- Per-connector field exclusions in audit (`CONNECTOR_FIELD_EXCLUSIONS`) for known API limitations (e.g. LeBonCoin condition)
- Verifiable listing count in audit reports to distinguish auditable vs unverifiable listings
- Timestamp filter on audit DB query to scope to freshly-ingested listings only
- Consent banner dismissal (Accepter / OneTrust) in audit page capture
- Browser stealth fingerprint test script (`test-stealth-config.py`)
- Vinted stealth bypass plan (`docs/plan-vinted-stealth-bypass.md`)

### Changed
- **LLM service**: migrated from LangChain + langchain-google-genai to unified `google-genai` SDK with Vertex AI and Application Default Credentials
- **Audit page capture**: switched from fixed 2s sleep to `networkidle` wait (8s timeout, 3s fallback) for better JS hydration
- **Ingestion dispatch**: `run_full_ingestion()` now only calls sub-sources explicitly present in `limits` dict (prevents audit from running unwanted sources like `leboncoin_sold`)
- **Start script**: uses `uv run` and `patchright` instead of raw `python` and `playwright`
- **Dockerfile**: `patchright install chromium` instead of `playwright install` + `patchright install chrome`; ensure `/home/pwuser/.cache/uv` directory exists

### Fixed
- LeBonCoin audit accuracy: 50% -> 91.7% by removing `leboncoin_sold` from audit source map (active listings wrongly marked `is_sold=True`)
- `db.expunge()` failures in worker audit: replaced with `make_transient()` to avoid lazy-load issues
- Loguru format strings in audit capture (`%s` -> `{}`)
- Removed invalid `channel="chrome"` arg from Playwright persistent context

### Removed
- `langchain`, `langchain-google-genai`, `google-generativeai` dependencies (replaced by `google-genai`)
