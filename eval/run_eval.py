from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval_harness import (  # noqa: E402
    evaluate_predictions,
    generate_live_predictions,
    labels_from_jsonl,
    load_jsonl,
    posts_from_jsonl,
    reference_now_ts_from_labels,
    validate_dataset,
    write_json,
    write_jsonl,
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the starter product-level opportunity scorecard")
    parser.add_argument("--dataset", required=True, help="Path to seed posts JSONL")
    parser.add_argument("--labels", required=True, help="Path to hand labels JSONL")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--predictions-path", help="Path to precomputed predictions JSONL")
    source.add_argument("--rules-only", action="store_true", help="Run the built-in keyword classifier offline, without credentials or a database")
    source.add_argument("--live", action="store_true", help="Run live classification and evidence checks. This can incur charges and writes usage to DB_PATH.")
    parser.add_argument("--output-dir", required=True, help="Directory for metrics.json and predictions.jsonl artifacts")
    parser.add_argument("--reference-now-ts", type=int, help="Override evaluation reference timestamp")
    parser.add_argument("--current-opportunity-max-age-days", type=int, help="Freshness window in days (live config default, 180 offline)")
    parser.add_argument("--classifier-mode", choices=("legacy", "b2b", "dual"), help="Override classifier mode for a live run")
    parser.add_argument("--disable-dspy", action="store_true", help="Disable DSPy even if enabled in config when running live")
    args = parser.parse_args()
    if not args.live and (args.classifier_mode or args.disable_dspy):
        parser.error("--classifier-mode and --disable-dspy require --live")
    if args.reference_now_ts is not None and args.reference_now_ts <= 0:
        parser.error("--reference-now-ts must be a positive Unix timestamp")
    if args.current_opportunity_max_age_days is not None and args.current_opportunity_max_age_days < 1:
        parser.error("--current-opportunity-max-age-days must be positive")
    return args


def _summarize_cluster_useful(raw_labels: list[dict[str, Any]]) -> dict[str, Any]:
    labeled = [label["cluster_useful"] for label in raw_labels if label.get("cluster_useful") is not None]
    labeled_count = len(labeled)
    useful_count = labeled.count(True)
    not_useful_count = labeled_count - useful_count
    return {
        "labeled_count": labeled_count,
        "useful_count": useful_count,
        "not_useful_count": not_useful_count,
        "useful_rate": round(useful_count / labeled_count, 3) if labeled_count else 0.0,
    }


def _build_evaluation_contract(*, raw_labels: list[dict[str, Any]], reference_now_ts: int) -> dict[str, Any]:
    return {
        "benchmark_type": "starter_product_level_opportunity_quality",
        "reference_now_ts": int(reference_now_ts),
        "label_count": len(raw_labels),
        "dimensions": {
            "core": [
                "is_pain",
                "is_monetizable",
                "post_type",
                "first_handness",
                "buyer_authority",
            ],
            "product_level": [
                "is_current_opportunity",
                "hard_negative_type",
                "evidence_quality",
                "feedback_useful",
                "cluster_useful",
            ],
        },
        "cluster_useful": _summarize_cluster_useful(raw_labels),
    }


def _build_runtime_classifier(*, budget_guard, classifier_mode: str | None = None, disable_dspy: bool = False):
    import config
    from classifier import Classifier
    from dspy_parser import DSPyRedditPainParser
    from openrouter import OpenRouterClient
    from pipeline import screening_limit

    openrouter = OpenRouterClient(
        api_key=config.LLM_API_KEY,
        model=config.LLM_MODEL,
        deep_dive_model=config.LLM_DEEP_DIVE_MODEL,
        cluster_model=config.LLM_CLUSTER_MODEL,
        gtm_model=config.LLM_GTM_MODEL,
        pricing_map=config.LLM_MODEL_PRICING,
        provider=config.LLM_PROVIDER,
        api_base=config.LLM_API_BASE,
        reasoning_effort=config.LLM_REASONING_EFFORT,
        temperature=config.LLM_TEMPERATURE,
        max_tokens=config.LLM_MAX_TOKENS,
        primary_max_output_tokens=config.PRIMARY_MAX_OUTPUT_TOKENS,
        budget_guard=budget_guard,
        cache_db=budget_guard.db,
    )

    dspy_parser = None
    if not disable_dspy and config.DSPY_REDDIT_PARSER_ENABLED and config.DSPY_API_KEY and DSPyRedditPainParser.is_available():
        dspy_parser = DSPyRedditPainParser(
            api_key=config.DSPY_API_KEY,
            provider=config.DSPY_PROVIDER,
            model=config.DSPY_MODEL,
            api_base=config.DSPY_API_BASE,
            reasoning_effort=config.DSPY_REASONING_EFFORT,
            temperature=config.DSPY_TEMPERATURE,
            max_tokens=config.DSPY_MAX_TOKENS,
            timeout_seconds=config.DSPY_TIMEOUT_SECONDS,
            budget_guard=budget_guard,
            pricing_map=config.LLM_MODEL_PRICING,
        )

    return Classifier(
        openrouter=openrouter,
        dspy_parser=dspy_parser,
        mode=classifier_mode or config.CLASSIFIER_MODE,
        max_concurrency=config.CLASSIFIER_MAX_CONCURRENCY,
        screen_min_rule_score=config.SCREEN_MIN_RULE_SCORE,
        screen_max_llm_candidates_per_run=screening_limit(
            config.SCREEN_MAX_LLM_CANDIDATES_PER_RUN, config.LLM_MAX_CLASSIFICATIONS_PER_RUN
        ),
    )


async def _run_live_predictions(args: argparse.Namespace, reference_now_ts: int, posts):
    import config
    from budget import BudgetGuard
    from db import Database

    db = Database(config.DB_PATH)
    try:
        await db.init()
        budget_guard = BudgetGuard(db=db, daily_cap_usd=config.DAILY_BUDGET_USD)
        classifier = _build_runtime_classifier(
            classifier_mode=args.classifier_mode,
            disable_dspy=args.disable_dspy,
            budget_guard=budget_guard,
        )
        return await generate_live_predictions(
            posts=posts,
            classifier=classifier,
            reference_now_ts=reference_now_ts,
            current_opportunity_max_age_days=args.current_opportunity_max_age_days,
        )
    finally:
        await db.close()


def main() -> int:
    args = _parse_args()
    posts = posts_from_jsonl(args.dataset)
    labels = labels_from_jsonl(args.labels)
    label_reference_now_ts = reference_now_ts_from_labels(labels)
    reference_now_ts = args.reference_now_ts or label_reference_now_ts
    if reference_now_ts is None:
        raise SystemExit("reference_now_ts must be provided either via labels or --reference-now-ts")

    validate_dataset(posts, labels)
    if args.live:
        if len(posts) != len(labels):
            raise SystemExit("Live evaluation requires a label for every post before making paid requests.")
        import config
        from budget import BudgetCapReachedError, UsageAccountingError

        args.current_opportunity_max_age_days = args.current_opportunity_max_age_days or config.CURRENT_OPPORTUNITY_MAX_AGE_DAYS
        try:
            predictions = asyncio.run(_run_live_predictions(args, reference_now_ts, posts))
        except (BudgetCapReachedError, UsageAccountingError) as exc:
            raise SystemExit(f"Live evaluation stopped. {exc}") from exc
    else:
        args.current_opportunity_max_age_days = args.current_opportunity_max_age_days or 180
        if args.rules_only:
            from classifier import Classifier

            predictions = asyncio.run(generate_live_predictions(
                posts=posts,
                classifier=Classifier(openrouter=None, mode="legacy", screen_min_rule_score=2),
                reference_now_ts=reference_now_ts,
                current_opportunity_max_age_days=args.current_opportunity_max_age_days,
            ))
            print("Offline rules only | score | exact quotes | decision | post")
            for post, row in zip(posts, predictions, strict=True):
                decision = row["prediction_status"]
                if decision == "classified":
                    decision = row["evidence_rejection_reason"] or row["opportunity_bucket"]
                print(f"{post.post_id:<18} {row['opportunity_score']:6.2f} {row['exact_evidence_count']:>6}     {decision:<24} {post.title}")
        else:
            predictions = load_jsonl(args.predictions_path)

    metrics = evaluate_predictions(
        posts=posts,
        labels=labels,
        predictions=predictions,
        reference_now_ts=reference_now_ts,
        current_opportunity_max_age_days=args.current_opportunity_max_age_days,
    )
    metrics["evaluation_contract"] = _build_evaluation_contract(raw_labels=labels, reference_now_ts=reference_now_ts)
    metrics["evaluation_contract"]["current_opportunity_max_age_days"] = args.current_opportunity_max_age_days

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / "metrics.json", metrics)
    write_jsonl(output_dir / "predictions.jsonl", predictions)

    print(
        "dataset_size={dataset} pain_precision={pain_precision:.3f} monetizable_precision={monetizable_precision:.3f} "
        "stale_leakage_rate={stale_leakage:.3f} stale_candidates={stale_candidates} "
        "exact_evidence={exact_matches}/{expected} cluster_useful_labeled={cluster_useful_labeled} "
        "cluster_useful_true_rate={cluster_useful_true_rate:.3f}".format(
            dataset=metrics["dataset_size"],
            pain_precision=metrics["pain"]["precision"],
            monetizable_precision=metrics["monetizable"]["precision"],
            stale_leakage=metrics["stale_leakage"]["rate"],
            stale_candidates=metrics["stale_leakage"]["candidate_count"],
            exact_matches=metrics["verified_evidence"]["exact_match_count"],
            expected=metrics["verified_evidence"]["expected_count"],
            cluster_useful_labeled=metrics["evaluation_contract"]["cluster_useful"]["labeled_count"],
            cluster_useful_true_rate=metrics["evaluation_contract"]["cluster_useful"]["useful_rate"],
        )
    )
    return 0


if __name__ == "__main__":
    main()
