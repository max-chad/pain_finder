import argparse
import importlib
import importlib.util
import json
import runpy
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from classifier import PainSignal
from scraper import Post


REFERENCE_NOW_TS = 1776729600  # 2026-04-21T00:00:00Z


def _load_run_eval_module():
    run_eval_path = Path(__file__).resolve().parents[1] / "eval" / "run_eval.py"
    spec = importlib.util.spec_from_file_location("run_eval_under_test", run_eval_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def eval_harness_module():
    import importlib

    module = importlib.import_module("eval_harness")
    return importlib.reload(module)


@pytest.fixture
def sample_posts():
    return [
        Post(
            post_id="reddit:p1",
            subreddit="ops",
            title="We still reconcile invoices in spreadsheets every week",
            body="Founder here. This manual workflow is awful and takes hours.",
            url="https://reddit.com/p1",
            score=15,
            source_created_at="2026-04-18T00:00:00+00:00",
            source_created_ts=1776470400,
        ),
        Post(
            post_id="reddit:p2",
            subreddit="saas",
            title="What newsletter should I read about pricing?",
            body="Just looking for resources.",
            url="https://reddit.com/p2",
            score=4,
            source_created_at="2025-08-01T00:00:00+00:00",
            source_created_ts=1754006400,
        ),
        Post(
            post_id="reddit:p3",
            subreddit="devops",
            title="PagerDuty exports keep failing and we built a CSV workaround",
            body="My team does this every day and it still breaks.",
            url="https://reddit.com/p3",
            score=11,
            source_created_at="2025-07-15T00:00:00+00:00",
            source_created_ts=1752537600,
        ),
    ]


@pytest.fixture
def sample_labels():
    return [
        {
            "post_id": "reddit:p1",
            "is_pain": True,
            "is_monetizable": True,
            "post_type": "first_person_pain",
            "is_current_opportunity": True,
            "first_handness": "first_hand",
            "buyer_authority": "founder_owner",
            "reference_now_ts": REFERENCE_NOW_TS,
            "cluster_useful": True,
        },
        {
            "post_id": "reddit:p2",
            "is_pain": False,
            "is_monetizable": False,
            "post_type": "advice_thread",
            "is_current_opportunity": False,
            "first_handness": "unknown",
            "buyer_authority": "unknown",
            "reference_now_ts": REFERENCE_NOW_TS,
            "hard_negative_type": "generic_question",
            "evidence_quality": "none",
            "cluster_useful": False,
        },
        {
            "post_id": "reddit:p3",
            "is_pain": True,
            "is_monetizable": False,
            "post_type": "vendor_rant",
            "is_current_opportunity": False,
            "first_handness": "first_hand",
            "buyer_authority": "manager",
            "reference_now_ts": REFERENCE_NOW_TS,
            "hard_negative_type": "solved_issue",
            "evidence_quality": "exact_quote",
            "cluster_useful": False,
        },
    ]


@pytest.fixture
def sample_predictions():
    return [
        {
            "post_id": "reddit:p1",
            "prediction_status": "classified",
            "prescreen_score": 6,
            "is_pain": True,
            "is_monetizable": True,
            "post_type": "first_person_pain",
            "first_handness": "first_hand",
            "buyer_authority": "founder_owner",
            "opportunity_bucket": "current_opportunity",
            "analysis_mode": "dspy_b2b",
            "exact_evidence_count": 1,
        },
        {
            "post_id": "reddit:p2",
            "prediction_status": "classified",
            "prescreen_score": 3,
            "is_pain": True,
            "is_monetizable": False,
            "post_type": "advice_thread",
            "first_handness": "unknown",
            "buyer_authority": "unknown",
            "opportunity_bucket": "current_opportunity",
            "analysis_mode": "legacy_llm",
            "hard_negative_type": "",
            "exact_evidence_count": 0,
        },
        {
            "post_id": "reddit:p3",
            "prediction_status": "screened_out",
            "prescreen_score": 1,
            "is_pain": False,
            "is_monetizable": False,
            "post_type": "unclassified",
            "first_handness": "unknown",
            "buyer_authority": "unknown",
            "opportunity_bucket": "evergreen_pain",
            "analysis_mode": "screened_out",
            "hard_negative_type": "solved_issue",
            "exact_evidence_count": 0,
        },
    ]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def test_evaluate_predictions_computes_core_metrics(eval_harness_module, sample_posts, sample_labels, sample_predictions):
    metrics = eval_harness_module.evaluate_predictions(
        posts=sample_posts,
        labels=sample_labels,
        predictions=sample_predictions,
        reference_now_ts=REFERENCE_NOW_TS,
    )

    assert metrics["dataset_size"] == 3
    assert metrics["pain"]["tp"] == 1
    assert metrics["pain"]["fp"] == 1
    assert metrics["pain"]["fn"] == 1
    assert metrics["pain"]["precision"] == pytest.approx(0.5)
    assert metrics["pain"]["recall"] == pytest.approx(0.5)
    assert metrics["pain"]["f1"] == pytest.approx(0.5)
    assert metrics["monetizable"]["precision"] == pytest.approx(1.0)
    assert metrics["stale_leakage"]["count"] == 1
    assert metrics["stale_leakage"]["rate"] == pytest.approx(0.5)
    assert metrics["screening_false_negative_count"] == 1
    assert metrics["screening_false_negative_post_ids"] == ["reddit:p3"]
    assert metrics["hard_negative_false_positive"]["candidate_count"] == 2
    assert metrics["hard_negative_false_positive"]["count"] == 1
    assert metrics["verified_evidence"]["expected_count"] == 1
    assert metrics["verified_evidence"]["exact_match_count"] == 0
    assert metrics["post_type_confusion"]["vendor_rant"]["unclassified"] == 1
    assert metrics["first_handness_accuracy"] == pytest.approx(0.667)
    assert metrics["buyer_authority_accuracy"] == pytest.approx(0.667)


@pytest.mark.parametrize(
    ("age", "status", "eligible", "candidates", "leaks"),
    [
        (None, "classified", True, 0, 0),
        (180 * 86400, "classified", True, 0, 0),
        (180 * 86400 + 1, "classified", False, 1, 0),
        (180 * 86400 + 1, "screen_capped", True, 1, 0),
        (180 * 86400 + 1, "classified", True, 1, 1),
    ],
)
def test_stale_leakage_requires_a_dated_old_post_and_a_promoted_prediction(
    eval_harness_module, sample_posts, sample_labels, sample_predictions, age, status, eligible, candidates, leaks
):
    post, label, prediction = sample_posts[1], sample_labels[1], sample_predictions[1]
    post.source_created_ts = REFERENCE_NOW_TS - age if age is not None else None
    prediction.update(prediction_status=status, promotion_eligible=eligible)
    metrics = eval_harness_module.evaluate_predictions(posts=[post], labels=[label], predictions=[prediction])
    assert metrics["stale_leakage"] == {
        "candidate_count": candidates, "count": leaks, "rate": float(leaks), "post_ids": [post.post_id] if leaks else [],
    }
    assert metrics["hard_negative_false_positive"]["count"] == int(eligible and status == "classified")


def test_checked_in_labels_exercise_cluster_useful(eval_harness_module):
    run_eval = _load_run_eval_module()
    labels_path = Path(__file__).resolve().parents[1] / "eval" / "labels.jsonl"
    raw_labels = eval_harness_module.load_jsonl(labels_path)

    contract = run_eval._build_evaluation_contract(raw_labels=raw_labels, reference_now_ts=REFERENCE_NOW_TS)

    assert contract["benchmark_type"] == "starter_product_level_opportunity_quality"
    assert contract["reference_now_ts"] == REFERENCE_NOW_TS
    assert contract["label_count"] == 10
    assert contract["dimensions"]["product_level"] == [
        "is_current_opportunity",
        "hard_negative_type",
        "evidence_quality",
        "feedback_useful",
        "cluster_useful",
    ]
    assert contract["cluster_useful"]["labeled_count"] == 2
    assert contract["cluster_useful"]["useful_count"] == 1
    assert contract["cluster_useful"]["not_useful_count"] == 1
    assert contract["cluster_useful"]["useful_rate"] == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_generate_live_predictions_tracks_prescreener_and_bucket(eval_harness_module):
    fresh_post = Post(
        post_id="reddit:fresh",
        subreddit="ops",
        title="Manual approvals still block deals",
        body="Founder here and this still hurts every week.",
        url="https://reddit.com/fresh",
        score=10,
        source_created_at="2026-04-17T00:00:00+00:00",
        source_created_ts=1776384000,
    )
    stale_post = Post(
        post_id="reddit:stale",
        subreddit="ops",
        title="Any good newsletter for revops?",
        body="Just collecting links.",
        url="https://reddit.com/stale",
        score=2,
        source_created_at="2025-07-10T00:00:00+00:00",
        source_created_ts=1752105600,
    )
    signal = PainSignal(
        post=fresh_post,
        category="complaint",
        summary="Manual approvals keep blocking deals",
        severity="high",
        is_monetizable=True,
        pain_level=8,
        willingness_to_pay=8,
        niche_category="RevOps",
        analysis_mode="b2b",
        post_type="first_person_pain",
        first_handness="first_hand",
        buyer_authority="founder_owner",
    )

    class FakeClassifier:
        screen_min_rule_score = 2

        def prescreen_score(self, post):
            return 5 if post.post_id == "reddit:fresh" else 1

        async def classify_batch(self, posts):
            assert [post.post_id for post in posts] == ["reddit:fresh", "reddit:stale"]
            return [signal]

    predictions = await eval_harness_module.generate_live_predictions(
        posts=[fresh_post, stale_post],
        classifier=FakeClassifier(),
        reference_now_ts=REFERENCE_NOW_TS,
        current_opportunity_max_age_days=180,
    )

    assert [row["post_id"] for row in predictions] == ["reddit:fresh", "reddit:stale"]
    assert predictions[0]["prediction_status"] == "classified"
    assert predictions[0]["is_pain"] is True
    assert predictions[0]["opportunity_bucket"] == "current_opportunity"
    assert predictions[0]["prescreen_score"] == 5
    assert predictions[0]["promotion_eligible"] is False
    assert predictions[0]["evidence_rejection_reason"] == "ungrounded_evidence"
    assert predictions[0]["hard_negative_type"] == "no_evidence"
    assert predictions[0]["opportunity_score"] == 35.0
    assert predictions[1]["prediction_status"] == "screened_out"
    assert predictions[1]["is_pain"] is False
    assert predictions[1]["opportunity_bucket"] == "evergreen_pain"
    assert predictions[1]["prescreen_score"] == 1


async def test_live_evaluation_shortlists_before_requests_and_reuses_cached_evidence(tmp_path, sample_posts, monkeypatch, respx_mock):
    import config

    run_eval = _load_run_eval_module()
    db_path = tmp_path / "eval.db"
    for key, value in {
        "DB_PATH": str(db_path), "LLM_PROVIDER": "openrouter", "LLM_API_BASE": "", "LLM_MODEL": "sample",
        "LLM_MODEL_PRICING": {"sample": {"prompt_per_1k": 0.1, "completion_per_1k": 0.2}},
        "LLM_MAX_CLASSIFICATIONS_PER_RUN": 1, "SCREEN_MAX_LLM_CANDIDATES_PER_RUN": 3,
        "SCREEN_MIN_RULE_SCORE": 2, "DAILY_BUDGET_USD": 1,
    }.items():
        monkeypatch.setattr(config, key, value)
    sample_posts[0].top_comments = ["Same here, spreadsheet exports take two hours."]
    payload = {
        "category": "complaint", "severity": "high", "summary": "Invoice reconciliation",
        "pain_level": 9, "willingness_to_pay": 8, "is_monetizable": True, "niche_category": "Ops",
        "evidence_spans": ["reconcile invoices", "spreadsheet exports take two hours", "invented quote"],
    }
    route = respx_mock.post("https://openrouter.ai/api/v1/chat/completions").mock(
        return_value=httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(payload)}}], "usage": {"input_tokens": 30, "output_tokens": 10},
        }),
    )
    args = argparse.Namespace(classifier_mode="b2b", disable_dspy=True, current_opportunity_max_age_days=3)
    rows = await run_eval._run_live_predictions(args, REFERENCE_NOW_TS, sample_posts)
    assert [row["prediction_status"] for row in rows] == ["classified", "screened_out", "screen_capped"]
    row = rows[0]
    assert row["promotion_eligible"] and row["opportunity_bucket"] == "current_opportunity"
    assert row["score_components"]["recency_score"] == 0.45
    assert row["exact_evidence_count"] == row["verified_evidence_count"] == 2
    assert [item["source_type"] for item in row["verified_evidence"]] == ["title", "comment", ""]
    assert row["opportunity_score"] > 35
    later = await run_eval._run_live_predictions(args, REFERENCE_NOW_TS + 1, sample_posts)
    assert later[0]["opportunity_bucket"] == "evergreen_pain"
    assert later[0]["opportunity_score"] < row["opportunity_score"]
    assert route.call_count == 1
    db = sqlite3.connect(db_path)
    try:
        assert db.execute("SELECT post_id, cost_usd FROM llm_usage_events").fetchall() == [("reddit:p1", 0.005)]
        assert db.execute("SELECT count(*) FROM pain_points").fetchone() == (0,)
    finally:
        db.close()


def test_rules_only_replays_seed_decisions_without_runtime_config(tmp_path, monkeypatch, capsys, eval_harness_module):
    run_eval = _load_run_eval_module()
    monkeypatch.setitem(sys.modules, "config", None)
    inputs = ["run_eval.py", "--dataset", "eval/seed_posts.jsonl", "--labels", "eval/labels.jsonl"]
    monkeypatch.setattr(sys, "argv", [*inputs, "--rules-only", "--output-dir", str(tmp_path)])
    assert run_eval.main() == 0
    assert "Offline rules only" in capsys.readouterr().out
    predictions = tmp_path / "predictions.jsonl"
    rows = eval_harness_module.load_jsonl(predictions)
    assert len(rows) == 10
    assert rows[0]["analysis_mode"] == "legacy"
    assert rows[0]["opportunity_bucket"] == "current_opportunity"
    assert rows[1]["opportunity_bucket"] == "evergreen_pain"
    assert rows[5]["prediction_status"] == "screened_out"
    assert rows[7]["evidence_rejection_reason"] == "unsupported_post_type"
    assert rows[9]["promotion_eligible"] is False
    replay = tmp_path / "replay"
    monkeypatch.setattr(sys, "argv", [*inputs, "--predictions-path", str(predictions), "--output-dir", str(replay)])
    assert run_eval.main() == 0
    for filename in ("predictions.jsonl", "metrics.json"):
        assert (replay / filename).read_bytes() == (tmp_path / filename).read_bytes()


def test_live_rejects_unlabeled_posts_before_loading_credentials(tmp_path, monkeypatch):
    run_eval = _load_run_eval_module()
    labels = tmp_path / "labels.jsonl"
    labels.write_text(Path("eval/labels.jsonl").read_text(encoding="utf-8").splitlines()[0], encoding="utf-8")
    monkeypatch.setitem(sys.modules, "config", None)
    monkeypatch.setattr(sys, "argv", [
        "run_eval.py", "--live", "--dataset", "eval/seed_posts.jsonl", "--labels", str(labels), "--output-dir", str(tmp_path),
    ])
    with pytest.raises(SystemExit, match="label for every post"):
        run_eval.main()


def test_run_eval_offline_writes_artifacts(tmp_path, monkeypatch, capsys):
    dataset_path = tmp_path / "dataset.jsonl"
    labels_path = tmp_path / "labels.jsonl"
    predictions_path = tmp_path / "predictions.jsonl"
    output_dir = tmp_path / "artifacts"

    _write_jsonl(
        dataset_path,
        [
            {
                "post_id": "reddit:p1",
                "subreddit": "ops",
                "title": "Invoices still require manual review",
                "body": "Founder here. This takes hours every week.",
                "url": "https://reddit.com/p1",
                "score": 12,
                "source_created_at": "2026-04-18T00:00:00+00:00",
                "source_created_ts": 1776470400,
            }
        ],
    )
    _write_jsonl(
        labels_path,
        [
            {
                "post_id": "reddit:p1",
                "is_pain": True,
                "is_monetizable": True,
                "post_type": "first_person_pain",
                "is_current_opportunity": True,
                "first_handness": "first_hand",
                "buyer_authority": "founder_owner",
                "reference_now_ts": REFERENCE_NOW_TS,
                "cluster_useful": True,
            }
        ],
    )
    _write_jsonl(
        predictions_path,
        [
            {
                "post_id": "reddit:p1",
                "prediction_status": "classified",
                "prescreen_score": 5,
                "is_pain": True,
                "is_monetizable": True,
                "post_type": "first_person_pain",
                "first_handness": "first_hand",
                "buyer_authority": "founder_owner",
                "opportunity_bucket": "current_opportunity",
                "analysis_mode": "dspy_b2b",
            }
        ],
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_eval.py",
            "--dataset",
            str(dataset_path),
            "--labels",
            str(labels_path),
            "--predictions-path",
            str(predictions_path),
            "--output-dir",
            str(output_dir),
        ],
    )

    run_eval_path = Path(__file__).resolve().parents[1] / "eval" / "run_eval.py"
    runpy.run_path(str(run_eval_path), run_name="__main__")

    metrics_path = output_dir / "metrics.json"
    written_predictions_path = output_dir / "predictions.jsonl"
    assert metrics_path.exists()
    assert written_predictions_path.exists()

    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    assert metrics["dataset_size"] == 1
    assert metrics["pain"]["precision"] == pytest.approx(1.0)
    assert metrics["stale_leakage"]["count"] == 0
    assert metrics["evaluation_contract"]["benchmark_type"] == "starter_product_level_opportunity_quality"
    assert metrics["evaluation_contract"]["dimensions"]["product_level"][-1] == "cluster_useful"
    assert metrics["evaluation_contract"]["cluster_useful"]["labeled_count"] == 1
    assert metrics["evaluation_contract"]["cluster_useful"]["useful_count"] == 1
    assert metrics["evaluation_contract"]["cluster_useful"]["not_useful_count"] == 0
    assert metrics["evaluation_contract"]["cluster_useful"]["useful_rate"] == pytest.approx(1.0)

    stdout = capsys.readouterr().out
    assert "dataset_size=1" in stdout
    assert "pain_precision=1.000" in stdout
    assert "cluster_useful_labeled=1" in stdout
    assert "cluster_useful_true_rate=1.000" in stdout


def test_build_runtime_classifier_wires_budget_guard(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setenv("LLM_API_KEY", "key")
    monkeypatch.setenv("DSPY_REDDIT_PARSER_ENABLED", "1")
    monkeypatch.setenv("SCREEN_MAX_LLM_CANDIDATES_PER_RUN", "20")
    monkeypatch.setenv("LLM_MAX_CLASSIFICATIONS_PER_RUN", "3")

    import classifier
    import config
    import dspy_parser
    import openrouter

    importlib.reload(config)
    config.DSPY_API_KEY = "dspy-key"
    config.DSPY_REDDIT_PARSER_ENABLED = True

    class FakeOpenRouterClient:
        instances = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            FakeOpenRouterClient.instances.append(self)

    class FakeDSPyRedditPainParser:
        instances = []

        @staticmethod
        def is_available():
            return True

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            FakeDSPyRedditPainParser.instances.append(self)

    class FakeClassifier:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    monkeypatch.setattr(openrouter, "OpenRouterClient", FakeOpenRouterClient)
    monkeypatch.setattr(dspy_parser, "DSPyRedditPainParser", FakeDSPyRedditPainParser)
    monkeypatch.setattr(classifier, "Classifier", FakeClassifier)
    budget_guard = SimpleNamespace(db=object())
    run_eval = _load_run_eval_module()

    built = run_eval._build_runtime_classifier(budget_guard=budget_guard)

    assert isinstance(built, FakeClassifier)
    assert FakeOpenRouterClient.instances[0].kwargs["budget_guard"] is budget_guard
    assert FakeOpenRouterClient.instances[0].kwargs["cache_db"] is budget_guard.db
    assert built.kwargs["screen_max_llm_candidates_per_run"] == 3
    assert FakeDSPyRedditPainParser.instances[0].kwargs["budget_guard"] is budget_guard
    assert FakeDSPyRedditPainParser.instances[0].kwargs["timeout_seconds"] == config.DSPY_TIMEOUT_SECONDS
    assert built.kwargs["openrouter"] is FakeOpenRouterClient.instances[0]
    assert built.kwargs["dspy_parser"] is FakeDSPyRedditPainParser.instances[0]


@pytest.mark.asyncio
async def test_run_live_predictions_closes_budget_db(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setenv("LLM_API_KEY", "key")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "eval.db"))

    import budget
    import config
    import db

    importlib.reload(config)

    class FakeDatabase:
        instances = []

        def __init__(self, path):
            self.path = path
            self.init_called = False
            self.close_called = False
            FakeDatabase.instances.append(self)

        async def init(self):
            self.init_called = True

        async def close(self):
            self.close_called = True

    class FakeBudgetGuard:
        instances = []

        def __init__(self, db, daily_cap_usd):
            self.db = db
            self.daily_cap_usd = daily_cap_usd
            FakeBudgetGuard.instances.append(self)

    run_eval = _load_run_eval_module()

    captured = {}

    def fake_build_runtime_classifier(*, classifier_mode=None, disable_dspy=False, budget_guard=None):
        captured["classifier_mode"] = classifier_mode
        captured["disable_dspy"] = disable_dspy
        captured["budget_guard"] = budget_guard
        return object()

    async def fake_generate_live_predictions(**kwargs):
        captured["generate_kwargs"] = kwargs
        return [{"post_id": "reddit:one"}]

    monkeypatch.setattr(db, "Database", FakeDatabase)
    monkeypatch.setattr(budget, "BudgetGuard", FakeBudgetGuard)
    monkeypatch.setattr(run_eval, "_build_runtime_classifier", fake_build_runtime_classifier)
    monkeypatch.setattr(run_eval, "generate_live_predictions", fake_generate_live_predictions)

    args = argparse.Namespace(
        classifier_mode="dual",
        disable_dspy=True,
        current_opportunity_max_age_days=90,
    )

    result = await run_eval._run_live_predictions(args, REFERENCE_NOW_TS, [])

    assert result == [{"post_id": "reddit:one"}]
    assert FakeDatabase.instances[0].path == str(tmp_path / "eval.db")
    assert FakeDatabase.instances[0].init_called is True
    assert FakeDatabase.instances[0].close_called is True
    assert FakeBudgetGuard.instances[0].db is FakeDatabase.instances[0]
    assert captured["budget_guard"] is FakeBudgetGuard.instances[0]
    assert captured["classifier_mode"] == "dual"
    assert captured["disable_dspy"] is True
    assert captured["generate_kwargs"]["reference_now_ts"] == REFERENCE_NOW_TS
    assert captured["generate_kwargs"]["current_opportunity_max_age_days"] == 90


def test_labels_from_jsonl_rejects_invalid_values(eval_harness_module, tmp_path):
    labels_path = tmp_path / "labels.jsonl"
    _write_jsonl(
        labels_path,
        [
            {
                "post_id": "reddit:bad",
                "is_pain": "tru",
                "is_monetizable": True,
                "post_type": "first_person_paiin",
                "is_current_opportunity": True,
                "first_handness": "first_hand",
                "buyer_authority": "founder_owner",
                "reference_now_ts": REFERENCE_NOW_TS,
            }
        ],
    )

    with pytest.raises(ValueError, match="invalid"):
        eval_harness_module.labels_from_jsonl(labels_path)


def test_evaluate_predictions_rejects_mixed_reference_now_ts(eval_harness_module, sample_posts, sample_predictions):
    labels = [
        {
            "post_id": "reddit:p1",
            "is_pain": True,
            "is_monetizable": True,
            "post_type": "first_person_pain",
            "is_current_opportunity": True,
            "first_handness": "first_hand",
            "buyer_authority": "founder_owner",
            "reference_now_ts": REFERENCE_NOW_TS,
        },
        {
            "post_id": "reddit:p2",
            "is_pain": False,
            "is_monetizable": False,
            "post_type": "advice_thread",
            "is_current_opportunity": False,
            "first_handness": "unknown",
            "buyer_authority": "unknown",
            "reference_now_ts": REFERENCE_NOW_TS + 86400,
        },
    ]

    with pytest.raises(ValueError, match="reference_now_ts"):
        eval_harness_module.evaluate_predictions(
            posts=sample_posts,
            labels=labels,
            predictions=sample_predictions,
        )


@pytest.mark.parametrize(
    ("posts", "label_rows", "prediction_rows", "expected_message"),
    [
        (
            [
                Post(
                    post_id="reddit:p1",
                    subreddit="ops",
                    title="dup one",
                    body="a",
                    url="https://reddit.com/p1a",
                    score=1,
                    source_created_at="2026-04-18T00:00:00+00:00",
                    source_created_ts=1776470400,
                ),
                Post(
                    post_id="reddit:p1",
                    subreddit="ops",
                    title="dup two",
                    body="b",
                    url="https://reddit.com/p1b",
                    score=2,
                    source_created_at="2026-04-19T00:00:00+00:00",
                    source_created_ts=1776556800,
                ),
            ],
            None,
            None,
            "duplicate post_id in posts",
        ),
        (
            None,
            [
                {
                    "post_id": "reddit:p1",
                    "is_pain": True,
                    "is_monetizable": True,
                    "post_type": "first_person_pain",
                    "is_current_opportunity": True,
                    "first_handness": "first_hand",
                    "buyer_authority": "founder_owner",
                    "reference_now_ts": REFERENCE_NOW_TS,
                },
                {
                    "post_id": "reddit:p1",
                    "is_pain": False,
                    "is_monetizable": False,
                    "post_type": "advice_thread",
                    "is_current_opportunity": False,
                    "first_handness": "unknown",
                    "buyer_authority": "unknown",
                    "reference_now_ts": REFERENCE_NOW_TS,
                },
            ],
            None,
            "duplicate label post_id",
        ),
        (
            None,
            None,
            [
                {
                    "post_id": "reddit:p1",
                    "prediction_status": "classified",
                    "prescreen_score": 6,
                    "is_pain": True,
                    "is_monetizable": True,
                    "post_type": "first_person_pain",
                    "first_handness": "first_hand",
                    "buyer_authority": "founder_owner",
                    "opportunity_bucket": "current_opportunity",
                    "analysis_mode": "dspy_b2b",
                },
                {
                    "post_id": "reddit:p1",
                    "prediction_status": "classified",
                    "prescreen_score": 3,
                    "is_pain": False,
                    "is_monetizable": False,
                    "post_type": "advice_thread",
                    "first_handness": "unknown",
                    "buyer_authority": "unknown",
                    "opportunity_bucket": "evergreen_pain",
                    "analysis_mode": "legacy_llm",
                },
            ],
            "duplicate prediction post_id",
        ),
    ],
)
def test_evaluate_predictions_rejects_duplicate_post_ids(
    eval_harness_module,
    sample_posts,
    sample_labels,
    sample_predictions,
    posts,
    label_rows,
    prediction_rows,
    expected_message,
):
    with pytest.raises(ValueError, match=expected_message):
        eval_harness_module.evaluate_predictions(
            posts=posts or sample_posts,
            labels=label_rows or sample_labels,
            predictions=prediction_rows or sample_predictions,
            reference_now_ts=REFERENCE_NOW_TS,
        )
