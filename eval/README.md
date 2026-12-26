# Starter opportunity-quality benchmark

Run the classifier against a small set of labeled posts or rescore a saved predictions file offline. The live path uses the same prescreening, evidence checks, promotion rules and scoring as the collection pipeline. It skips source fetching, database deduplication, saving candidates, deep dives and clustering.

## Inspect the offline baseline

After installing `requirements.txt`, run this command from the repository root.

```bash
python eval/run_eval.py --rules-only --dataset eval/seed_posts.jsonl --labels eval/labels.jsonl --output-dir eval/artifacts/rules
```

This uses the existing keyword classifier with a minimum rule score of two, no candidate cap and no model, database or credentials. It prints a decision for each post and saves the same artifacts as a live run. Look up `reddit:seed3` in `predictions.jsonl` and [the labels](labels.jsonl#L3). Its exact title match passes the evidence check even though the post is a product pitch. This is a false positive worth reviewing.

## Sample coverage

- [seed_posts.jsonl](seed_posts.jsonl) contains ten Reddit-like examples.
- [labels.jsonl](labels.jsonl) contains hand labels using the [label schema](labels.schema.json).
- Two examples have `cluster_useful` labels. Their useful rate describes the annotations only. No clusterer runs during this evaluation.
- One example falls outside the default 180-day window at the frozen reference time. A single error changes the sample stale-leakage rate by 100 percentage points.

Use these examples to examine individual decisions and catch regressions. Broader claims about accuracy need a larger, independently labeled set spanning more sources, ages and negative categories.

## Label fields
Each `labels.jsonl` row records:
- `is_pain`
- `is_monetizable`
- `post_type`
- `is_current_opportunity`
- `first_handness`
- `buyer_authority`
- optional `hard_negative_type`
- optional `evidence_quality`
- optional `feedback_useful`
- optional `cluster_useful`
- `reference_now_ts`
- optional `notes`

`reference_now_ts` is important: it freezes the freshness boundary so `current_opportunity` vs `evergreen_pain` stays deterministic over time.

Current checked-in seed labels use:
- `reference_now_ts = 1776729600`
- which corresponds to `2026-04-21T00:00:00Z`

## Reading the results

- `pain` and `monetizable` report precision, recall and F1 for classifier output. A classified signal can still fail promotion.
- `prediction_status_counts` distinguishes low rule scores (`screened_out`), candidate limits (`screen_capped`), unsuccessful classification (`no_signal`), returned signals (`classified`) and absent saved rows (`missing`). Only the rule filter contributes to `screening_false_negative_count`.
- `stale_leakage.candidate_count` counts non-current labels with a known source timestamp older than the chosen window. A leak requires a classified, promotion-eligible prediction marked `current_opportunity`. See `stale_leakage.post_ids` for the affected rows. A recent founder pitch and an undated post both stay outside the denominator.
- `hard_negative_false_positive` measures how often a labeled hard negative passes promotion. Inspect `hard_negative_type` and `evidence_rejection_reason` in the predictions to see why a row was blocked.
- `verified_evidence` reports how many `exact_quote` or `multi_quote` labels had at least one exact source match. The check measures text overlap. It cannot establish that a quote supports the interpretation.
- `post_type_confusion`, `first_handness_accuracy` and `buyer_authority_accuracy` describe the predicted taxonomy.
- `evaluation_contract` records the reference time, age window and the small `cluster_useful` label summary.

Older saved predictions may omit `promotion_eligible`. For those rows, the stale metric uses positive classifier decisions and the hard-negative metric falls back to monetization and rejection tags. Repeat a live run to capture evidence and promotion metadata missing from older files.

## Run the live classifier

Configure the [required environment](../README.md#setup-and-run) and [model rates](../README.md#budget-guardrail-behavior) first. Provide one label per post. Live runs may incur charges. They use `DB_PATH` for the response cache, runtime pauses and usage ledger. The smaller positive value of `SCREEN_MAX_LLM_CANDIDATES_PER_RUN` and `LLM_MAX_CLASSIFICATIONS_PER_RUN` limits the shortlist. Zero disables that particular limit.

```bash
python eval/run_eval.py \
  --dataset eval/seed_posts.jsonl \
  --labels eval/labels.jsonl \
  --live \
  --output-dir eval/artifacts/seed-live \
  --reference-now-ts 1776729600
```

Use `--disable-dspy` to skip the optional parser. Live runs default to `CURRENT_OPPORTUNITY_MAX_AGE_DAYS`. Offline runs default to 180 days. Use `--current-opportunity-max-age-days` to keep the same window across runs.

## Run against a saved predictions file
Useful when you already captured predictions and want deterministic re-scoring.

```bash
python eval/run_eval.py \
  --dataset eval/seed_posts.jsonl \
  --labels eval/labels.jsonl \
  --predictions-path eval/artifacts/seed-live/predictions.jsonl \
  --output-dir eval/artifacts/seed-rescore \
  --reference-now-ts 1776729600
```

## Artifacts

The chosen output directory contains `metrics.json` and `predictions.jsonl`. Each classified live row includes its score, promotion decision, rejection tags and verified quote matches against the title, body and comments. Offline scoring reads saved predictions as supplied and leaves those decisions intact.

## Score calibration

Saved predictions can be scored into an advisory calibration artifact:

```bash
python eval/calibrate_score.py \
  --labels eval/labels.jsonl \
  --predictions eval/artifacts/seed-live/predictions.jsonl \
  --output eval/artifacts/seed-live/calibration.json
```

The script ranks classified live predictions by `opportunity_score`. Saved predictions with explicit `score_components.factors` use the advisory weights and penalties instead. The script skips unclassified rows, makes no model calls and leaves runtime weights unchanged. Older files without scores or factors tie at zero.

Each label and prediction file must contain unique post IDs. Rates use only rows with the corresponding annotation. A `null` rate means the selected rows contain no annotations for that metric.

## Labeling guidance
Prefer these rules when expanding the set:
- `is_pain=true` only when there is a concrete broken workflow, repeated frustration, or clear unmet demand.
- `is_monetizable=true` only when the pain plausibly maps to a software budget owner or operational buyer.
- `founder_pitch`, `news_analysis`, and generic `advice_thread` rows should mostly be hard negatives.
- use `hard_negative_type` when a row is intentionally non-promotable, such as founder pitches, news, generic questions, B2C noise, stale items, solved items, or out-of-scope segments.
- use `evidence_quality=exact_quote` only when the source contains the quoted text.
- use `feedback_useful` to model the operator judgement that would make a card worth keeping for future labeling.
- mark B2C complaints as `is_pain=false` for this product, even if they are emotionally intense.
- if freshness is ambiguous, label `is_current_opportunity=false` until proven fresh.
