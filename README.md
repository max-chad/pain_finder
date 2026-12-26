# pain_finder

`pain_finder` helps a researcher decide which recurring business problems are worth interviewing customers about. It reads Reddit, Hacker News and product reviews, checks model-generated quotes against the original text, and groups similar complaints. A person reviews the evidence before acting on a lead.

## Three decisions you can inspect without an API key

From the repository root, run the built-in keyword classifier on ten [sample posts](eval/seed_posts.jsonl) and compare the results with [human labels](eval/labels.jsonl). The first command installs dependencies. The second runs offline with no credentials, database or model downloads.

```bash
python -m pip install -r requirements.txt
python eval/run_eval.py --rules-only --dataset eval/seed_posts.jsonl --labels eval/labels.jsonl --output-dir eval/artifacts/rules
```

Three results from this run illustrate how to review a lead. Ages are relative to 21 April 2026. Scores are ranking points, not probabilities.

| Post | Age | Rules result | Reviewer’s interpretation |
|---|---:|---|---|
| [Weekly invoice reconciliation](eval/seed_posts.jsonl#L1) | 3 days | 99.85 · current | The founder reports losing half a day every week. Ask who controls the budget. |
| [Broken incident exports](eval/seed_posts.jsonl#L2) | 280 days | 87.52 · evergreen | The complaint is concrete but outside the 180-day window. Check whether the problem persists. |
| [Bookkeeping product launch](eval/seed_posts.jsonl#L3) | 11 days | 71.32 · current | **False positive.** The rules matched a real quote from a founder asking for product feedback. It shows no buyer demand. |

Open `eval/artifacts/rules/predictions.jsonl` for the matched quotes, rejection reasons and score components. The command also writes `metrics.json`. These results describe the keyword baseline on ten examples. They say nothing about a live model’s accuracy.

The [scorecard](eval/README.md) explains how to distinguish a missed complaint, a rejected quote and an old lead. The [budget settings](#budget-guardrail-behavior) apply before making paid requests.

## Glossary

- `evidence`: source-backed text spans in the title, body, or comments that support a candidate.
- `hard negative`: an intentionally non-promotable row such as a founder pitch, news item, generic advice, solved issue, stale post, or B2C noise.
- `cluster`: a group of related rows that share a recurring pain theme or market signal.
- `opportunity candidate`: a screened row that looks worth operator review because it has a plausible B2B pain and enough evidence to inspect.
- `promotion eligible`: a candidate that passed evidence checks and can surface in operator-facing promotion, export, or GTM flows.

## What It Does

- Collects opportunity candidates from:
  - Reddit (`scraper.py`)
  - Hacker News Algolia API (`scraper_hn.py`)
  - Configured review pages (`scraper_reviews.py`)
- Classifies pain with `legacy|b2b|dual` modes and strict JSON schemas.
- Defaults the full LLM stack (primary parse, legacy fallback, deep dive, clustering, GTM, embeddings) to the official OpenAI API (`LLM_PROVIDER=codex` or `openai`, authenticated with an API key), with OpenRouter-compatible env aliases still supported.
- Can route the primary Reddit pain parse through an optional DSPy backend (`gpt-5.3-spark`, `high`), with the same provider defaults.
- Tracks monetization signals (`pain_level`, `willingness_to_pay`, `is_monetizable`, `niche_category`, `competitor_tags`).
- Verifies evidence spans against source text, marks hard-negative noise, and caps promotion scores when evidence is not grounded.
- Auto-runs deep dives on high-value signals and supports manual deep dives.
- Runs macro trend clustering over historical high-signal items.
- Checks daily spend before chat and embedding requests, with pause and resume controls.
- Generates GTM assets (names, hero copy, MVP features, pricing, positioning) for selected pain points.
- Exports filtered data, promotion eligibility, hard-negative type, and verified-evidence counts to CSV and optionally upserts to Google Sheets.
- Can run in `APP_MODE=hermes`, which disables Telegram polling conflicts and publishes a once-daily grouped `.docx` digest back through the configured bot token/chat.

## Architecture

- `main.py`: wires services, scheduler jobs, Telegram app lifecycle.
- `db.py`: async SQLite layer, PRAGMAs, additive migrations, analytics helpers.
- `scraper.py`: Reddit scraping with PRAW + OAuth JSON + public JSON fallback, plus RSS fallback when Reddit blocks unauthenticated JSON; supports mixed feed ingestion (`new+rising+top`), optional subreddit pain-search queries, top comments, full thread extraction, retry/backoff.
- `scraper_hn.py`: Hacker News Algolia ingestion.
- `scraper_reviews.py`: review-source scraping for negative (1-2 star) reviews.
- `openrouter.py`: provider-agnostic OpenAI-compatible LLM client (Codex/OpenAI/OpenRouter), strict schema parsing, usage/cost accounting.
- `classifier.py`: scoring + classification mode orchestration + competitor tag normalization, with optional DSPy primary Reddit parser fallback.
- `pipeline.py`: ingestion->classification->persistence->deep dive->digest flow.
- `evidence.py`: deterministic evidence-span verification against post title/body/comments.
- `rejected_noise.py`: hard-negative taxonomy and normalization for non-promotable rows.
- `buyer_intelligence.py`: deterministic buyer/WTP summary helper for verified examples.
- `competitor_radar.py`: deterministic competitor-failure summary helper for evidence-gated rows.
- `feedback.py`: operator feedback values and metadata mapping for future labels.
- `clusterer.py`: hybrid local embedding clustering + LLM trend labels.
- `budget.py`: daily spend checks, pause state, override-to-next-UTC-day resume.
- `generator_gtm.py`: one-click GTM payload generation and persistence.
- `export_sheets.py`: CSV writer + optional Google Sheets push.
- `digest_delivery.py`: `.docx` daily digest builder grouped by niche/source/category tags.
- `scheduler.py`: monitored subreddit jobs + macro/HN/review jobs.
- `bot.py`: Telegram command handlers and inline callback actions.
- `eval_harness.py` + `eval/run_eval.py` evaluate screening, classification and promotion on labeled posts using live or saved predictions.
- `eval/calibrate_score.py`: deterministic calibration artifact writer for saved predictions; it reports candidate score weights but does not auto-apply them.

## Telegram Commands

Existing:

- `/analyze r/<subreddit> [limit]`
- `/monitor r/<subreddit> [Nh]`
- `/unmonitor r/<subreddit>`
- `/list`
- `/status`
- `/export [r/<subreddit>]`
- `/deepdive <post_id>`
- `/digest [r/<subreddit>] [hours]`

Phase 5-8 additions:

- `/macro [days]`
- `/budget`
- `/resume`
- `/gtm <post_id>`

Inline actions on pain cards:

- `Save to Favorites`
- `Discard`
- `Deep Dive`
- `Generate GTM`
- `Useful`
- `Not pain`
- `Bad evidence`
- `Duplicate`
- `Too generic`
- `Wrong segment`

Inline list/card callbacks use short in-memory session tokens so long source IDs still fit Telegram callback limits. These session callbacks are intentionally operator-session state: they expire after 24 hours or process restart. Older direct post-id callbacks remain supported and preserve source-prefixed IDs such as `reddit:abc123`.

## Environment Variables

Required:

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`
- `LLM_API_KEY` (or backward-compatible `OPENAI_API_KEY` / `OPENROUTER_API_KEY`)

Use a private chat for research you want to keep private. Its owner can use all commands and buttons with just `TELEGRAM_CHAT_ID`. For a group or supergroup, set `TELEGRAM_CHAT_ID` to the group ID and `TELEGRAM_OPERATOR_ID` to the positive numeric user ID of the person managing the bot. Without an operator, a group receives scheduled notifications only. Everyone in the group can read replies and exported files. Anonymous senders cannot operate the bot.

Core provider + models:

- `LLM_PROVIDER` (default `codex`)
- `LLM_API_BASE`
- `LLM_MODEL`
- `LLM_DEEP_DIVE_MODEL` (falls back to `LLM_MODEL`)
- `LLM_CLUSTER_MODEL` (falls back to `LLM_MODEL`)
- `LLM_GTM_MODEL` (falls back to `LLM_MODEL`)
- `LLM_MODEL_PRICING_JSON`
- `LLM_REASONING_EFFORT`
- `LLM_TEMPERATURE`
- `LLM_MAX_TOKENS`

Backward-compatible aliases still work:

- `OPENROUTER_API_KEY`
- `OPENROUTER_MODEL`
- `OPENROUTER_DEEP_DIVE_MODEL`
- `OPENROUTER_CLUSTER_MODEL`
- `OPENROUTER_GTM_MODEL`
- `OPENROUTER_MODEL_PRICING_JSON`

Classifier/deep dive controls:

- `CLASSIFIER_MODE` (`legacy|b2b|dual`, default `dual`)
- `CLASSIFIER_MAX_CONCURRENCY` (default `8`)
- `LLM_MAX_CLASSIFICATIONS_PER_RUN` (default `0`, disabled when `0`; set >0 to cap classifications per analysis run)
- `PRIMARY_MAX_OUTPUT_TOKENS` (default `min(1200, LLM_MAX_TOKENS)`; must not exceed `LLM_MAX_TOKENS`)
- `DEEP_DIVE_WTP_THRESHOLD` (default `8`)
- `DEEP_DIVE_MAX_COMMENTS` (default `250`)

Scraper controls:

- `SCRAPER_TOP_COMMENTS` (default `5`)
- `SCRAPER_COMMENT_FETCH_CONCURRENCY` (default `8`)
- `SCRAPER_RETRY_MAX_ATTEMPTS` (default `5`)
- `SCRAPER_RETRY_BASE_DELAY` (default `1.0`)
- `SCRAPER_MAX_RESPONSE_BYTES` (default `5000000`, minimum `1024`)
- `SCRAPER_FEED_MIX_JSON` (default `["new", "rising", "top"]`)
- `SCRAPER_SEARCH_QUERIES_JSON` (optional pain-intent subreddit search queries merged with feed results)

Optional DSPy Reddit parser:

- `DSPY_REDDIT_PARSER_ENABLED` (default `0`; keep disabled unless you have an audited DSPy install)
- `DSPY_PROVIDER` (defaults to `LLM_PROVIDER`, so Codex by default)
- `DSPY_MODEL` (defaults to `LLM_MODEL`)
- `DSPY_REASONING_EFFORT` (defaults to `LLM_REASONING_EFFORT`)
- `DSPY_API_KEY` (defaults to `LLM_API_KEY` / `OPENAI_API_KEY`)
- `DSPY_API_BASE` (defaults to `LLM_API_BASE`)
- `DSPY_TEMPERATURE`
- `DSPY_MAX_TOKENS`
- `DSPY_TIMEOUT_SECONDS` (default `60`)

The DSPy dependency is intentionally optional and is not installed by the base requirements. The project-managed `requirements-dspy.txt` is currently fail-closed and does not install DSPy because the upstream dependency set still pulls `diskcache 5.6.3` / `CVE-2025-69872` with no fixed version reported by `pip-audit`.

```bash
pip install -r requirements-dspy.txt
python -m pip_audit -r requirements-dspy.txt
```

Keep `DSPY_REDDIT_PARSER_ENABLED=0` for production until DSPy can be re-added to `requirements-dspy.txt` and the optional dependency audit passes with DSPy included.

Trend clustering:

- `MACRO_TREND_ENABLED`
- `TREND_LOOKBACK_DAYS`
- `TREND_MIN_CLUSTER_SIZE`
- `TREND_CLUSTER_SIMILARITY`
- `MACRO_TREND_WEEKDAY_UTC`
- `MACRO_TREND_HOUR_UTC`

HN ingestion:

- `HN_ENABLED`
- `HN_KEYWORDS_JSON`
- `HN_LOOKBACK_HOURS`
- `HN_MAX_POSTS`
- `HN_INTERVAL_HOURS`
- `HN_MAX_RESPONSE_BYTES` (default `2000000`, minimum `1024`)

Review ingestion:

- `REVIEWS_ENABLED`
- `REVIEW_TARGETS_JSON` (enabled targets must have `site`, `name`, and a public `http`/`https` `url`; localhost/private IP targets are rejected)
- `REVIEWS_MAX_PER_TARGET`
- `REVIEWS_INTERVAL_HOURS`
- `REVIEWS_MAX_HTML_BYTES` (default `2000000`, minimum `1024`)

Budget and runtime guardrails:

- `DAILY_BUDGET_USD`

Export:

- `EXPORT_MIN_WTP`
- `GOOGLE_SHEETS_CREDENTIALS_JSON`
- `GOOGLE_SHEETS_SPREADSHEET_ID`
- `GOOGLE_SHEETS_WORKSHEET_PREFIX`

Hermes-mode delivery:

- `APP_MODE` (`telegram` or `hermes`)
- `DIGEST_DELIVERY_ENABLED`
- `DIGEST_HOURS`
- `DIGEST_GROUP_BY` (`niche|source|category`)
- `DIGEST_HOUR_UTC`
- `DIGEST_MINUTE_UTC`
- `DIGEST_MIN_WTP`
- `DIGEST_MAX_ITEMS_PER_GROUP`
- `CURRENT_OPPORTUNITY_MAX_AGE_DAYS`
- `EVERGREEN_MAX_AGE_DAYS`

Paths and source auth:

- `DB_PATH`
- `REPORTS_DIR`
- `REDDIT_CLIENT_ID`
- `REDDIT_CLIENT_SECRET`
- `REDDIT_USER_AGENT`
- `EMBED_PROVIDER`
- `EMBED_API_KEY`
- `EMBED_API_BASE`
- `EMBED_MODEL`

## Data Model Highlights

- `pain_points`: canonical signals, source tag, competitor tags, triage/deep-dive/GTM context.
- `pain_point_competitors`: normalized `(post_id, competitor_tag)` map.
- `feedback_events`: append-only operator feedback from Telegram cards.
- `deep_dives`: deep-dive payload lifecycle per post.
- `analysis_runs`: per-run metrics.
- `macro_trend_runs`, `macro_trend_clusters`, `macro_trend_members`: macro analytics snapshots.
- `llm_usage_events`: token/cost ledger.
- `runtime_flags`: `llm_paused`, pause reason/day, resume override.
- `monitored_subreddits`: active subreddit schedules plus last success, last attempt, and last error for `/list` diagnostics.
- `gtm_assets`: generated GTM payloads.

## Budget Guardrail Behavior

Set `LLM_MODEL_PRICING_JSON` before using a paid model. Enter the provider's USD rates **per 1,000 tokens** under each exact model ID. Use `prompt_per_1k` and `completion_per_1k` for chat, including DSPy, deep dives, cluster labels and GTM. Remote embeddings only need `prompt_per_1k`. An empty map leaves paid requests blocked.

For an unbilled local chat endpoint, an explicit zero-rate entry looks like this. Replace `local-model` with its exact ID.

```json
{"local-model": {"prompt_per_1k": 0, "completion_per_1k": 0}}
```

- OpenRouter model IDs ending in `:free` work without an entry. A local proxy can forward to a billed provider, so its URL alone never implies a zero rate.
- A valid chat cache hit skips billing. Missing prices block new requests. An unpriced optional DSPy parser defers to the configured chat client.
- Remote embedding calls use the same guard, including startup backfill. A budget block leaves the post without a new vector for a later backfill. Set `EMBED_PROVIDER=bow` for local bag-of-words vectors.
- The guard records usage before parsing model output. Missing or invalid paid counts use an estimate of one token per four characters, rounded up. A malformed or oversized HTTP success still counts toward spend using the bounded response sample. The log and `llm_usage_events.fallback_reason` flag estimates as `estimated_usage`.
- `DAILY_BUDGET_USD` applies to the SQLite ledger for the UTC day. An admitted request can take spend over the limit. Estimates, transport failures and simultaneous processes can cause differences from the provider's bill.
- The app pauses further guarded requests when it reaches the cap or cannot record usage. If SQLite cannot store the pause either, only the running process can enforce it. Reconcile missing charges before restarting or using `/resume`, which overrides the pause until the next UTC midnight.

## Export Behavior

- `/export` always returns a CSV file.
- If Sheets credentials and spreadsheet ID are set, export also upserts to Sheets.
- Sheets failures do not block CSV; a warning message is returned.
- Exported research fields include `promotion_eligible`, `evidence_rejection_reason`, `hard_negative_type`, and `verified_evidence_count`.

## Promotion And Evidence Behavior

- Evidence spans are checked against post title, body, and comment text before promotion metadata is surfaced.
- `analysis_payload` and `score_components` store `verified_evidence`, `verified_evidence_count`, `exact_evidence_count`, `promotion_eligible`, `evidence_rejection_reason`, and `hard_negative_type`.
- Non-grounded or out-of-scope candidates fail closed for promotion and receive a capped opportunity score.
- Hard-negative taxonomy is deterministic; it is intended for eval/reporting and does not call external services.
- Buyer/WTP and competitor-radar helpers operate on already collected rows. They are deterministic summaries, not autonomous research agents.

## Setup and Run

```bash
pip install -r requirements.txt
```

Before the first run, set the required env vars. `config.py` imports during startup and fails fast if `TELEGRAM_BOT_TOKEN` or `TELEGRAM_CHAT_ID` is missing or blank. For the LLM key, `LLM_API_KEY` is the primary contract; `OPENAI_API_KEY` and `OPENROUTER_API_KEY` are accepted legacy fallbacks.

```bash
export TELEGRAM_BOT_TOKEN=...
export TELEGRAM_CHAT_ID=...
export LLM_API_KEY=...
# Configure paid model rates in LLM_MODEL_PRICING_JSON as described above.
# Accepted legacy fallbacks: OPENAI_API_KEY or OPENROUTER_API_KEY
python main.py
```

Optional local embedding model fallback (heavier install):

```bash
pip install -r requirements-ml.txt
```

## Docker

```bash
docker compose up -d --build
```

The image includes a local Docker healthcheck (`python healthcheck.py`) that validates required environment parsing, report-directory writability, and read-only access to an already initialized SQLite database without calling external APIs or running migrations. Its output includes `scheduled_job_errors` as a diagnostic counter; historical scheduled-job failures are reported but do not fail liveness.
The runtime handles `SIGTERM`/`SIGINT` through the asyncio loop so Docker stops and manual interrupts drain through scheduler/database cleanup.

For deployment readiness checks outside Docker liveness, use strict scheduled-job validation:

```bash
python healthcheck.py --fail-on-job-errors
```

This keeps container liveness tolerant of historical job errors while allowing release gates to fail when scheduled ingestion/digest jobs have active errors.

Persisted mounts in `docker-compose.yml`:

- `./data -> /app/data` (`DB_PATH=/app/data/pain_finder.db`)
- `./reports -> /app/reports`

The database contains collected text, analysis, cached model responses and usage records. The database and reports have no automatic expiry. The 24-hour limit applies only to interactive sessions. Restrict access to both folders and set a retention policy for exports, logs and backups. Keep provider credentials in the dedicated key settings and out of endpoint URLs. A configured Google Sheets export creates a separate copy with its own access and retention settings.

## Source Smoke Checks

Use the read-only source smoke check before a first data-collection run or after changing source env. It fetches source posts and prints JSON, but does not call LLMs, Telegram, database writes, exports, or schedulers.

```bash
python smoke_collect.py --source reddit --subreddit python --limit 5
python smoke_collect.py --source hn --hn-keyword "manual process" --limit 5
```

Use `python smoke_collect.py --source all --limit 5` only after configuring `REVIEW_TARGETS_JSON`, because `--source all` includes the reviews collector and fails closed when no enabled review targets exist.

Add `--require-posts` when a deployment gate should fail if a requested source returns zero posts. The script intentionally reads only source-related env (`REDDIT_*`, `SCRAPER_*`, `HN_*`, `REVIEW_TARGETS_JSON`, `REVIEWS_MAX_PER_TARGET`, `REVIEWS_MAX_HTML_BYTES`) and does not require Telegram or LLM credentials. Reddit subreddit names are validated before network calls, and review targets must be public `http`/`https` URLs that resolve to public addresses before fetch.

## Quality Gates

```bash
python healthcheck.py --fail-on-job-errors
ruff check .
mypy db.py scraper.py openrouter.py classifier.py pipeline.py bot.py scheduler.py export_sheets.py digest_delivery.py main.py healthcheck.py smoke_collect.py url_safety.py dspy_parser.py eval/run_eval.py eval_harness.py budget.py config.py deduplicator.py embedder.py eval/calibrate_score.py
docker compose config -q
python -m pip_audit -r requirements.txt
pytest --cov=. --cov-fail-under=80 -q
```

## Evaluation Harness

The [starter scorecard](eval/README.md) contains ten hand-labeled examples. Only two have cluster-usefulness labels and only one post is older than 180 days at the sample reference date. Use it to inspect individual predictions and regressions. It cannot establish production accuracy.

Live runs apply the app's prescreen limits, evidence verification, hard-negative attribution and opportunity scoring at the chosen reference time. They can incur charges and write usage and cached responses to the configured database. The harness skips collection, deduplication, persistence of candidates and deep dives.

Run live against the configured runtime (Codex/OpenAI + optional DSPy):

```bash
python eval/run_eval.py \
  --dataset eval/seed_posts.jsonl \
  --labels eval/labels.jsonl \
  --live \
  --output-dir eval/artifacts/seed-live \
  --reference-now-ts 1776729600
```

Or rescore a saved predictions file without making API calls:

```bash
python eval/run_eval.py \
  --dataset eval/seed_posts.jsonl \
  --labels eval/labels.jsonl \
  --predictions-path eval/artifacts/seed-live/predictions.jsonl \
  --output-dir eval/artifacts/seed-rescore \
  --reference-now-ts 1776729600
```

Metrics currently include:
- pain precision / recall / f1
- monetizable precision / recall / f1
- stale leakage among dated, non-current examples older than the configured window
- screening false negatives
- post-type confusion
- first-handness accuracy
- buyer-authority accuracy
- hard-negative false-positive rate
- verified-evidence counts and exact-match rate

Saved prediction calibration can be run without live API calls:

```bash
python eval/calibrate_score.py \
  --labels eval/labels.jsonl \
  --predictions eval/artifacts/seed-live/predictions.jsonl \
  --output eval/artifacts/seed-live/calibration.json
```

Calibration ranks classified live rows by their saved production score. The artifact is advisory and never changes runtime weights.

For labeling rules and the seed-set caveats, see `eval/README.md`.

## Design Notes

- `main.py` is the composition root: services and callbacks are injected into `bot.py`, `pipeline.py` and `scheduler.py`; there are no hidden globals.
- `config.py` reads required env at import time (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `LLM_API_KEY` or a legacy alias), so a missing value fails at startup.
- Database changes are additive only: new columns go into `PAIN_POINT_COLUMNS` and a named migration in `db.py`; existing columns are never dropped or renamed.
- SQLite runs with `WAL`, `synchronous=NORMAL`, `busy_timeout=5000` and `foreign_keys=ON`.
- Every LLM path checks the budget guard first; `/resume` overrides a pause only until the next UTC midnight.
- `CLASSIFIER_MODE=dual` is the safe default: strict B2B analysis first, legacy fallback second.
- Reports are written atomically (`.tmp` file, then `os.replace`).
- Cross-source duplicates are marked `triage_status='merged'`; export and digest queries skip `merged` and `discarded` rows.
- Telegram callback payloads may contain `:` inside `post_id`, so they are parsed with bounded splits.

## Status

A working prototype, not a production service: before relying on it, run `python healthcheck.py --fail-on-job-errors` and the live source smoke checks above.
