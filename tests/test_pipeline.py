import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from classifier import PainSignal
from db import Database
from eval_harness import prediction_from_signal
from openrouter import DeepDiveResult
from pipeline import AnalysisPipeline
from scraper import Post


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test_pipeline.db"))
    await database.init()
    yield database
    await database.close()


async def test_analyze_subreddit_persists_report_and_rows(db, tmp_path):
    post = Post(
        post_id="p1",
        subreddit="python",
        title="I can't make this work",
        body="Still broken",
        url="https://reddit.com/p1",
        score=10,
        top_comments=[
            "Same here — we still do this every week.",
            "Manual workaround: export CSV and patch rows in Sheets.",
        ],
        source_created_at="2026-04-20T12:40:00+00:00",
        source_created_ts=1776688800,
        author_name="ops_owner",
    )
    signal = PainSignal(
        post=post,
        category="complaint",
        summary="User reports failure",
        severity="high",
        is_monetizable=True,
        pain_level=8,
        willingness_to_pay=8,
        niche_category="DevTools",
        analysis_mode="b2b",
        analysis_payload={"sample": True},
        post_type="first_person_pain",
        first_handness="first_hand",
        buyer_authority="founder_owner",
        evidence_spans=["still broken", "can't make this work"],
        opportunity_bucket="current_opportunity",
    )

    scraper = AsyncMock()
    scraper.fetch_posts.return_value = [post]
    scraper.fetch_full_thread.return_value = ["comment"]

    openrouter = AsyncMock()
    openrouter.analyze_deep_dive.return_value = DeepDiveResult(
        workarounds=["manual reset"],
        competitors=["Tool A"],
        feature_wishlist=["auto retry"],
        buying_signals=["paying now"],
        icp_hypothesis="SMBs",
        actionable_summary="Build auto retry",
    )

    classifier = SimpleNamespace(
        classify_batch=AsyncMock(return_value=[signal]),
        openrouter=openrouter,
    )

    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
        deep_dive_wtp_threshold=8,
    )

    reference = datetime(2026, 4, 21, tzinfo=UTC)
    predicted = prediction_from_signal(
        post, deepcopy(signal), prescreen_score=4, prediction_status="classified",
        reference_now_ts=int(reference.timestamp()), current_opportunity_max_age_days=180,
    )
    with patch("pipeline.datetime", wraps=datetime) as clock:
        clock.now.return_value = reference
        run = await pipeline.analyze_subreddit("python", limit=25)

    assert run.subreddit == "python"
    assert run.post_count == 1
    assert run.pain_count == 1
    assert run.monetizable_count == 1
    assert run.deep_dive_count == 1
    assert run.report_id > 0
    assert run.analysis_run_id > 0
    assert (tmp_path / "reports").exists()

    with open(run.json_path, "r", encoding="utf-8") as handle:
        report_payload = json.load(handle)
    assert report_payload[0]["post_id"] == "p1"
    assert report_payload[0]["source_created_ts"] == 1776688800
    assert report_payload[0]["post_type"] == "first_person_pain"
    assert report_payload[0]["buyer_authority"] == "founder_owner"
    assert report_payload[0]["opportunity_bucket"] == "current_opportunity"
    assert report_payload[0]["comment_same_here_count"] == 1
    assert report_payload[0]["comment_workaround_count"] == 1
    assert report_payload[0]["comment_tool_mentions"] == []
    assert report_payload[0]["opportunity_score"] > 0
    assert report_payload[0]["score_components"]["consensus_score"] > 0
    for key in ("opportunity_bucket", "opportunity_score", "score_components", "promotion_eligible", "verified_evidence"):
        assert report_payload[0][key] == predicted[key]

    latest = await db.get_latest_report(subreddit="python")
    assert latest is not None
    assert latest["json_path"] == run.json_path

    rows = await db.get_pain_points("python")
    assert len(rows) == 1
    assert rows[0]["post_id"] == "p1"
    assert rows[0]["deep_dive_status"] == "completed"
    assert rows[0]["comment_same_here_count"] == 1
    assert rows[0]["comment_workaround_count"] == 1
    assert rows[0]["opportunity_score"] > 0


async def test_promotion_gate_caps_noisy_signals_and_skips_deep_dive(db, tmp_path):
    posts = [
        Post(
            post_id="founder_noise",
            subreddit="startups",
            title="Launching my SaaS and looking for cofounder",
            body="People say compliance workflows are broken but I do not have exact customer evidence.",
            url="https://reddit.com/founder_noise",
            score=5,
            source_created_ts=1776688800,
        ),
        Post(
            post_id="news_noise",
            subreddit="hackernews",
            title="Industry news analysis: CRM vendors face lawsuits",
            body="This is a market recap, not a first-hand operator pain report.",
            url="https://news.ycombinator.com/item?id=1",
            score=7,
            source="hn",
            source_created_ts=1776688800,
        ),
        Post(
            post_id="b2c_noise",
            subreddit="gaming",
            title="Fortnite game is broken",
            body="My controller lags every match.",
            url="https://reddit.com/b2c_noise",
            score=9,
            source_created_ts=1776688800,
        ),
    ]
    signals = [
        PainSignal(
            post=posts[0],
            category="complaint",
            summary="Founder pitch with vague market claims",
            severity="high",
            is_monetizable=True,
            pain_level=10,
            willingness_to_pay=10,
            niche_category="Compliance",
            analysis_mode="b2b",
            analysis_payload={},
            post_type="founder_pitch",
            first_handness="aggregated",
            buyer_authority="founder_owner",
            evidence_spans=["not in source text"],
        ),
        PainSignal(
            post=posts[1],
            category="complaint",
            summary="News recap about vendors",
            severity="high",
            is_monetizable=True,
            pain_level=10,
            willingness_to_pay=10,
            niche_category="CRM",
            analysis_mode="b2b",
            analysis_payload={},
            post_type="news_analysis",
            first_handness="speculative",
            buyer_authority="unknown",
            evidence_spans=["market recap"],
        ),
        PainSignal(
            post=posts[2],
            category="complaint",
            summary="Consumer gaming complaint",
            severity="high",
            is_monetizable=False,
            pain_level=8,
            willingness_to_pay=0,
            niche_category="B2C-noise",
            analysis_mode="b2b",
            analysis_payload={},
            post_type="first_person_pain",
            first_handness="first_hand",
            buyer_authority="unknown",
            evidence_spans=["Fortnite game is broken"],
        ),
    ]

    scraper = AsyncMock()
    scraper.fetch_full_thread.return_value = ["should not be fetched"]
    openrouter = AsyncMock()
    classifier = SimpleNamespace(
        classify_batch=AsyncMock(return_value=signals),
        openrouter=openrouter,
    )
    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
        deep_dive_wtp_threshold=8,
    )

    run = await pipeline.analyze_external_posts(posts=posts, source="mixed", run_scope="promotion")

    assert run.deep_dive_count == 0
    scraper.fetch_full_thread.assert_not_awaited()
    with open(run.json_path, "r", encoding="utf-8") as handle:
        report_payload = {row["post_id"]: row for row in json.load(handle)}

    assert report_payload["founder_noise"]["promotion_eligible"] is False
    assert report_payload["founder_noise"]["evidence_rejection_reason"] == "insufficient_first_hand_evidence"
    assert report_payload["founder_noise"]["verified_evidence"][0]["match_type"] == "none"
    assert report_payload["founder_noise"]["opportunity_score"] <= 35.0
    assert report_payload["news_noise"]["promotion_eligible"] is False
    assert report_payload["news_noise"]["evidence_rejection_reason"] == "unsupported_post_type"
    assert report_payload["b2c_noise"]["promotion_eligible"] is False
    assert report_payload["b2c_noise"]["evidence_rejection_reason"] == "not_monetizable"

    founder_row = await db.get_pain_point("founder_noise")
    assert founder_row is not None
    analysis_payload = json.loads(founder_row["analysis_payload_json"])
    assert analysis_payload["promotion_eligible"] is False
    assert analysis_payload["evidence_rejection_reason"] == "insufficient_first_hand_evidence"
    assert analysis_payload["hard_negative_type"] == "founder_pitch"
    assert analysis_payload["verified_evidence"][0]["match_type"] == "none"
    assert analysis_payload["score_components"]["promotion_score_cap"] == 35.0


async def test_promotion_gate_allows_grounded_first_hand_founder_signal(db, tmp_path):
    post = Post(
        post_id="founder_grounded",
        subreddit="startups",
        title="As founder, QuickBooks reconciliation breaks every week",
        body="Our finance team loses two days every month reconciling invoices manually.",
        url="https://reddit.com/founder_grounded",
        score=12,
        source_created_ts=1776688800,
    )
    signal = PainSignal(
        post=post,
        category="complaint",
        summary="Founder reports recurring reconciliation pain",
        severity="high",
        is_monetizable=True,
        pain_level=9,
        willingness_to_pay=9,
        niche_category="Finance Ops",
        analysis_mode="b2b",
        analysis_payload={},
        post_type="founder_pitch",
        first_handness="first_hand",
        buyer_authority="founder_owner",
        evidence_spans=["QuickBooks reconciliation breaks every week"],
    )

    scraper = AsyncMock()
    scraper.fetch_full_thread.return_value = []
    openrouter = AsyncMock()
    openrouter.analyze_deep_dive.return_value = DeepDiveResult(
        workarounds=[],
        competitors=["QuickBooks"],
        feature_wishlist=["auto reconciliation"],
        buying_signals=["loses two days every month"],
        icp_hypothesis="Founder-led finance teams",
        actionable_summary="Validate reconciliation automation",
    )
    classifier = SimpleNamespace(
        classify_batch=AsyncMock(return_value=[signal]),
        openrouter=openrouter,
    )
    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
        deep_dive_wtp_threshold=8,
    )

    run = await pipeline.analyze_external_posts(posts=[post], source="reddit", run_scope="promotion")

    assert run.deep_dive_count == 1
    with open(run.json_path, "r", encoding="utf-8") as handle:
        report_payload = json.load(handle)
    assert report_payload[0]["promotion_eligible"] is True
    assert report_payload[0]["evidence_rejection_reason"] is None
    assert report_payload[0]["verified_evidence"][0]["match_type"] == "exact"
    assert report_payload[0]["opportunity_score"] > 35.0


async def test_analyze_subreddit_skips_already_persisted_posts_before_classification(db, tmp_path):
    existing_post = Post(
        post_id="existing1",
        subreddit="python",
        title="Already processed",
        body="still broken",
        url="https://reddit.com/existing1",
        score=7,
    )
    fresh_post = Post(
        post_id="fresh1",
        subreddit="python",
        title="Need better deploy rollback",
        body="current process is manual",
        url="https://reddit.com/fresh1",
        score=12,
    )

    await db.insert_pain_point(
        subreddit="python",
        post_id="existing1",
        url="https://reddit.com/existing1",
        title="Already processed",
        body="still broken",
        category="complaint",
        summary="existing",
        severity="medium",
    )

    signal = PainSignal(
        post=fresh_post,
        category="complaint",
        summary="Rollback process is painful",
        severity="high",
        is_monetizable=True,
        pain_level=8,
        willingness_to_pay=8,
        niche_category="DevOps",
        analysis_mode="b2b",
    )

    scraper = AsyncMock()
    scraper.fetch_posts.return_value = [existing_post, fresh_post]
    classifier = SimpleNamespace(
        classify_batch=AsyncMock(return_value=[signal]),
        openrouter=AsyncMock(),
    )

    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
    )

    run = await pipeline.analyze_subreddit("python", limit=10)

    classify_arg = classifier.classify_batch.await_args.args[0]
    assert [post.post_id for post in classify_arg] == ["fresh1"]
    assert run.post_count == 2
    assert run.pain_count == 1

    latest_run = await db.get_latest_analysis_run("python")
    assert latest_run is not None
    assert latest_run["skipped_existing_count"] == 1
    assert latest_run["dedup_merged_count"] == 0
    assert latest_run["screen_rule_dropped_count"] == 0
    assert latest_run["screen_kept_count"] == 1
    assert latest_run["screen_capped_count"] == 0


async def test_analyze_subreddit_existing_only_batch_skips_llm_pause_check(db, tmp_path):
    await db.insert_pain_point(
        subreddit="python",
        post_id="existing1",
        url="https://reddit.com/existing1",
        title="Already processed",
        body="still broken",
        category="complaint",
        summary="existing",
        severity="medium",
    )
    await db.pause_llm(reason="cap hit")

    existing_post = Post(
        post_id="existing1",
        subreddit="python",
        title="Already processed",
        body="still broken",
        url="https://reddit.com/existing1",
        score=7,
    )
    scraper = AsyncMock()
    scraper.fetch_posts.return_value = [existing_post]
    classifier = SimpleNamespace(
        classify_batch=AsyncMock(return_value=[]),
        openrouter=None,
    )

    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
        budget_guard=None,
    )

    run = await pipeline.analyze_subreddit("python", limit=10)

    assert run.post_count == 1
    assert run.pain_count == 0
    classifier.classify_batch.assert_not_awaited()
    latest_run = await db.get_latest_analysis_run("python")
    assert latest_run is not None
    assert latest_run["skipped_existing_count"] == 1


async def test_analyze_subreddit_applies_llm_classification_cap_per_run(db, tmp_path):
    posts = [
        Post(
            post_id=f"fresh{i}",
            subreddit="python",
            title=f"pain {i}",
            body="manual process",
            url=f"https://reddit.com/fresh{i}",
            score=10 - i,
        )
        for i in range(3)
    ]

    capped_signal = PainSignal(
        post=posts[0],
        category="complaint",
        summary="Manual process hurts",
        severity="high",
        is_monetizable=True,
        pain_level=8,
        willingness_to_pay=8,
        niche_category="DevOps",
        analysis_mode="b2b",
    )

    scraper = AsyncMock()
    scraper.fetch_posts.return_value = posts
    classifier = SimpleNamespace(
        prescreen_posts=MagicMock(return_value=(posts[:1], {"screen_rule_dropped_count": 0, "screen_kept_count": 3, "screen_capped_count": 2})),
        classify_batch=AsyncMock(return_value=[capped_signal]),
        openrouter=AsyncMock(),
    )

    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
        llm_max_classifications_per_run=1,
        screen_max_llm_candidates_per_run=5,
    )

    run = await pipeline.analyze_subreddit("python", limit=10)

    classifier.prescreen_posts.assert_called_once()
    classify_arg = classifier.classify_batch.await_args.args[0]
    assert [post.post_id for post in classify_arg] == ["fresh0"]
    assert run.post_count == 3
    assert run.pain_count == 1

    latest_run = await db.get_latest_analysis_run("python")
    assert latest_run is not None
    assert latest_run["screen_rule_dropped_count"] == 0
    assert latest_run["screen_kept_count"] == 3
    assert latest_run["screen_capped_count"] == 2


async def test_analyze_subreddit_cleans_tmp_file_on_atomic_write_error(db, tmp_path, monkeypatch):
    post = Post(
        post_id="p2",
        subreddit="python",
        title="Wish this existed",
        body="Need feature",
        url="https://reddit.com/p2",
        score=4,
    )
    signal = PainSignal(
        post=post,
        category="wish",
        summary="Feature request",
        severity="low",
        is_monetizable=False,
        pain_level=2,
        willingness_to_pay=1,
        niche_category="Uncategorized",
        analysis_mode="legacy",
    )

    scraper = AsyncMock()
    scraper.fetch_posts.return_value = [post]
    classifier = SimpleNamespace(
        classify_batch=AsyncMock(return_value=[signal]),
        openrouter=AsyncMock(),
    )

    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
    )

    def fail_replace(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr("pipeline.os.replace", fail_replace)

    with pytest.raises(OSError):
        await pipeline.analyze_subreddit("python", limit=5)

    tmp_files = list((tmp_path / "reports").glob("*.tmp"))
    assert tmp_files == []


async def test_write_report_rejects_non_standard_json_payload(db, tmp_path):
    reports_dir = tmp_path / "reports"
    pipeline = AnalysisPipeline(
        scraper=AsyncMock(),
        classifier=AsyncMock(),
        db=db,
        reports_dir=str(reports_dir),
    )

    with pytest.raises(ValueError, match="Out of range float"):
        await pipeline._write_report(run_label="bad-json", payload=[{"score": float("nan")}])

    assert list(reports_dir.glob("*.tmp")) == []
    assert list(reports_dir.glob("*.json")) == []


async def test_write_report_sanitizes_run_label_path(db, tmp_path):
    reports_dir = tmp_path / "reports"
    pipeline = AnalysisPipeline(
        scraper=AsyncMock(),
        classifier=AsyncMock(),
        db=db,
        reports_dir=str(reports_dir),
    )

    json_path = await pipeline._write_report(run_label="../bad/path", payload=[])

    assert json_path.startswith(str(reports_dir))
    assert ".." not in json_path.replace(str(reports_dir), "")
    assert "bad_path" in json_path
    assert (reports_dir).exists()


async def test_run_deep_dive_manual_success(db, tmp_path):
    await db.insert_pain_point(
        subreddit="python",
        post_id="manual1",
        url="https://reddit.com/manual1",
        title="Need better billing sync",
        body="body",
        category="complaint",
        summary="billing sync pain",
        severity="high",
        is_monetizable=True,
        pain_level=8,
        willingness_to_pay=9,
        niche_category="FinOps",
    )

    scraper = AsyncMock()
    scraper.fetch_full_thread.return_value = ["comment A", "comment B"]

    openrouter = AsyncMock()
    openrouter.analyze_deep_dive.return_value = DeepDiveResult(
        workarounds=["manual spreadsheets"],
        competitors=["Tool B"],
        feature_wishlist=["real-time sync"],
        buying_signals=["ready to pay"],
        icp_hypothesis="SMB agencies",
        actionable_summary="Build real-time sync",
    )

    classifier = SimpleNamespace(classify_batch=AsyncMock(return_value=[]), openrouter=openrouter)
    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
    )

    outcome = await pipeline.run_deep_dive(
        post_id="manual1",
        subreddit="python",
        source="manual",
        title="Need better billing sync",
        body="Body",
    )

    assert outcome.status == "completed"
    row = await db.get_pain_point("manual1")
    assert row is not None
    assert row["deep_dive_status"] == "completed"
    assert "real-time sync" in (row["deep_dive_summary"] or "")


async def test_generate_digest_returns_ranked_rows(db, tmp_path):
    await db.insert_pain_point(
        subreddit="python",
        post_id="d1",
        url="",
        title="t1",
        body="",
        category="complaint",
        summary="s1",
        severity="high",
        is_monetizable=True,
        pain_level=7,
        willingness_to_pay=7,
        niche_category="DevOps",
        deep_dive_summary="Need better alerts",
        opportunity_score=87.5,
        score_components={"consensus_score": 0.9, "impact_score": 0.8},
    )
    await db.insert_pain_point(
        subreddit="python",
        post_id="d2",
        url="",
        title="t2",
        body="",
        category="wish",
        summary="s2",
        severity="medium",
        is_monetizable=True,
        pain_level=9,
        willingness_to_pay=9,
        niche_category="DevOps",
        opportunity_score=61.0,
        score_components={"consensus_score": 0.2, "impact_score": 0.5},
    )

    pipeline = AnalysisPipeline(
        scraper=AsyncMock(),
        classifier=SimpleNamespace(classify_batch=AsyncMock(), openrouter=None),
        db=db,
        reports_dir=str(tmp_path / "reports"),
    )

    run_id = await db.create_macro_trend_run(window_days=30, candidate_count=2, cluster_count=1)
    await db.save_macro_cluster(
        run_id=run_id,
        canonical_key="alert-fatigue",
        cluster_key="d1",
        label="Alert fatigue",
        summary="Multiple teams complain about noisy alerting and weak escalation.",
        estimated_monetization_signal="high",
        item_count=2,
        aggregate_wtp=16.0,
        fresh_post_count=2,
        evergreen_post_count=0,
        median_buyer_authority=0.75,
        incumbents=["pagerduty"],
        avg_opportunity_score=74.25,
        latest_source_created_ts=1713772800,
        members=[("d1", 0.9), ("d2", 0.88)],
    )

    digest = await pipeline.generate_digest(subreddit="python", hours=24)
    assert digest["total"] == 2
    assert digest["top_items"][0]["post_id"] == "d1"
    assert digest["top_items"][0]["opportunity_score"] == 87.5
    assert digest["top_items"][1]["post_id"] == "d2"
    assert digest["niche_counts"]["DevOps"] == 2
    assert digest["top_clusters"][0]["canonical_key"] == "alert-fatigue"
    assert "Need better alerts" in digest["recurring_blockers"]


async def test_generate_digest_tolerates_malformed_row_values(tmp_path):
    fake_db = AsyncMock()
    fake_db.get_recent_pain_points.return_value = [
        {
            "post_id": "bad-values",
            "niche_category": 123,
            "source": 456,
            "deep_dive_summary": None,
            "opportunity_score": "NaN",
            "source_created_ts": "not-a-timestamp",
            "willingness_to_pay": "not-an-int",
            "pain_level": "not-an-int",
            "score_components_json": "{bad-json",
            "evidence_spans": None,
        }
    ]
    fake_db.get_latest_canonical_clusters.return_value = []
    pipeline = AnalysisPipeline(
        scraper=AsyncMock(),
        classifier=SimpleNamespace(classify_batch=AsyncMock(), openrouter=None),
        db=fake_db,
        reports_dir=str(tmp_path / "reports"),
    )

    digest = await pipeline.generate_digest(subreddit=None, hours=24)

    assert digest["total"] == 1
    assert digest["top_items"][0]["post_id"] == "bad-values"
    assert digest["top_items"][0]["opportunity_score"] == 0.0
    assert digest["niche_counts"] == {"123": 1}
    assert digest["source_counts"] == {"456": 1}
    assert digest["recurring_blockers"] == []


async def test_generate_digest_returns_no_clusters_when_no_rows(db, tmp_path):
    run_id = await db.create_macro_trend_run(window_days=30, candidate_count=1, cluster_count=1)
    await db.save_macro_cluster(
        run_id=run_id,
        canonical_key="unrelated-cluster",
        cluster_key="x1",
        label="Unrelated cluster",
        summary="No matching posts in this digest window.",
        estimated_monetization_signal="medium",
        item_count=1,
        aggregate_wtp=9.0,
        fresh_post_count=1,
        evergreen_post_count=0,
        median_buyer_authority=0.6,
        incumbents=["asana"],
        avg_opportunity_score=55.0,
        latest_source_created_ts=1713772800,
        members=[("x1", 0.9)],
    )

    pipeline = AnalysisPipeline(
        scraper=AsyncMock(),
        classifier=SimpleNamespace(classify_batch=AsyncMock(), openrouter=None),
        db=db,
        reports_dir=str(tmp_path / "reports"),
    )

    digest = await pipeline.generate_digest(subreddit="missing", hours=24)

    assert digest["total"] == 0
    assert digest["top_clusters"] == []


async def test_analyze_external_posts_records_source(db, tmp_path):
    post = Post(
        post_id="hn:123",
        subreddit="hackernews",
        title="Internal tool pain",
        body="We built our own ETL tooling",
        url="https://news.ycombinator.com/item?id=123",
        score=12,
        source="hn",
    )
    signal = PainSignal(
        post=post,
        category="complaint",
        summary="HN complaint",
        severity="high",
        is_monetizable=True,
        pain_level=8,
        willingness_to_pay=8,
        niche_category="Data",
        analysis_mode="b2b",
    )
    scraper = AsyncMock()
    classifier = SimpleNamespace(classify_batch=AsyncMock(return_value=[signal]), openrouter=AsyncMock())
    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
    )

    run = await pipeline.analyze_external_posts(posts=[post], source="hn", run_scope="hackernews")

    assert run.source == "hn"
    assert run.subreddit == "hackernews"
    stored = await db.get_pain_point("hn:123")
    assert stored is not None
    assert stored["source"] == "hn"


async def test_analyze_posts_allows_empty_batch_during_llm_pause(db, tmp_path):
    await db.pause_llm(reason="cap hit")
    classifier = SimpleNamespace(classify_batch=AsyncMock(return_value=[]), openrouter=None)
    pipeline = AnalysisPipeline(
        scraper=AsyncMock(),
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
        budget_guard=None,
    )

    run = await pipeline.analyze_external_posts(posts=[], source="hn", run_scope="hn")

    assert run.post_count == 0
    assert run.pain_count == 0
    classifier.classify_batch.assert_not_awaited()


async def test_analyze_posts_respects_llm_pause_for_fresh_candidates_without_budget_guard(db, tmp_path):
    await db.pause_llm(reason="cap hit")
    post = Post(
        post_id="hn:fresh",
        subreddit="hackernews",
        title="Manual billing reconciliation is painful",
        body="We still spend hours fixing invoices by hand.",
        url="https://news.ycombinator.com/item?id=1",
        score=5,
        source="hn",
    )
    classifier = SimpleNamespace(classify_batch=AsyncMock(return_value=[]), openrouter=None)
    pipeline = AnalysisPipeline(
        scraper=AsyncMock(),
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
        budget_guard=None,
    )

    with pytest.raises(RuntimeError):
        await pipeline.analyze_external_posts(posts=[post], source="hn", run_scope="hn")
    classifier.classify_batch.assert_not_awaited()


async def test_cross_source_dedup_skips_second_insert(db, tmp_path):
    """When deduplicator marks a signal as a dup, DB insert is skipped.

    Two separate ingestion runs simulate real cross-source dedup: a Reddit post
    is ingested first, then a semantically-identical HN post is processed and
    should be merged into the canonical reddit row rather than inserted.
    """
    import math
    from deduplicator import Deduplicator
    from embedder import Embedder

    post_reddit = Post(
        post_id="r_post1", subreddit="test", title="Stripe webhooks unreliable",
        body="They keep failing randomly", url="https://reddit.com/r_post1", score=5,
    )
    post_hn = Post(
        post_id="hn_post1", subreddit="hackernews", title="Stripe reliability is terrible",
        body="Webhooks drop all the time", url="https://news.ycombinator.com/hn_post1", score=3,
        source="hn",
    )
    signal_reddit = PainSignal(
        post=post_reddit, category="complaint", summary="Stripe webhook failures",
        severity="high", is_monetizable=True, pain_level=7, willingness_to_pay=7,
        niche_category="Payments", analysis_mode="b2b",
    )
    signal_hn = PainSignal(
        post=post_hn, category="complaint", summary="Stripe webhook failures",
        severity="high", is_monetizable=True, pain_level=7, willingness_to_pay=7,
        niche_category="Payments", analysis_mode="b2b",
    )

    scraper = AsyncMock()
    scraper.fetch_full_thread.return_value = []

    shared_vec = [1.0 / math.sqrt(96)] * 96
    embedder = MagicMock(spec=Embedder)
    embedder.embed = AsyncMock(return_value=shared_vec)

    deduplicator = Deduplicator(db=db, embedder=embedder, threshold=0.88)

    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=SimpleNamespace(classify_batch=AsyncMock(return_value=[signal_reddit]), openrouter=None),
        db=db,
        reports_dir=str(tmp_path / "reports"),
        deep_dive_wtp_threshold=99,  # disable deep dive
        deduplicator=deduplicator,
    )

    # First ingestion: Reddit post → inserted as canonical, source="reddit"
    first_run = await pipeline.analyze_external_posts(posts=[post_reddit], source="reddit", run_scope="test")

    # Second ingestion: HN post (source="hn") → semantically identical, should merge
    pipeline.classifier = SimpleNamespace(classify_batch=AsyncMock(return_value=[signal_hn]), openrouter=None)
    second_run = await pipeline.analyze_external_posts(posts=[post_hn], source="hn", run_scope="hackernews")

    # Regression: run-level pain accounting must exclude dedup-merged non-persisted items.
    # Previously this run incorrectly reported pain_count=1 with one returned signal.
    assert first_run.pain_count == 1
    assert len(first_run.signals) == 1
    assert second_run.post_count == 1
    assert second_run.pain_count == 0
    assert second_run.signals == []

    with open(second_run.json_path, "r", encoding="utf-8") as handle:
        report_payload = json.load(handle)
    assert report_payload == []

    latest_report = await db.get_latest_report(subreddit="hackernews")
    assert latest_report is not None
    assert latest_report["pain_count"] == 0

    latest_analysis_run = await db.get_latest_analysis_run("hackernews")
    assert latest_analysis_run is not None
    assert latest_analysis_run["pain_count"] == 0

    # Only the canonical reddit row should exist; HN post was never inserted
    canonical = await db.get_pain_point("r_post1")
    assert canonical is not None
    assert canonical["cross_source_count"] == 2

    # The HN post was detected as a dup and skipped entirely — not in DB
    hn_row = await db.get_pain_point("hn_post1")
    assert hn_row is None


async def test_analyze_external_posts_continues_when_dedup_embed_fails(db, tmp_path, caplog):
    from deduplicator import Deduplicator
    from embedder import Embedder

    posts = [
        Post(
            post_id="hn_bad_embed",
            subreddit="hackernews",
            title="Stripe webhooks unreliable",
            body="They keep failing randomly",
            url="https://news.ycombinator.com/item?id=bad",
            score=5,
            source="hn",
        ),
        Post(
            post_id="hn_good_embed",
            subreddit="hackernews",
            title="Need better invoice reconciliation",
            body="Manual CSV work is painful",
            url="https://news.ycombinator.com/item?id=good",
            score=6,
            source="hn",
        ),
    ]
    signals = [
        PainSignal(
            post=posts[0],
            category="complaint",
            summary="Webhook reliability pain",
            severity="high",
            is_monetizable=True,
            pain_level=7,
            willingness_to_pay=8,
            niche_category="Payments",
            analysis_mode="b2b",
        ),
        PainSignal(
            post=posts[1],
            category="complaint",
            summary="Invoice reconciliation pain",
            severity="high",
            is_monetizable=True,
            pain_level=8,
            willingness_to_pay=8,
            niche_category="FinOps",
            analysis_mode="b2b",
        ),
    ]

    scraper = AsyncMock()
    scraper.fetch_full_thread.return_value = []

    shared_vec = [1.0] + [0.0] * 95
    embedder = MagicMock(spec=Embedder)

    async def embed_for_text(text: str) -> list[float]:
        if "stripe webhooks unreliable" in text.lower():
            raise RuntimeError("embed failed")
        return shared_vec

    embedder.embed = AsyncMock(side_effect=embed_for_text)
    deduplicator = Deduplicator(db=db, embedder=embedder, threshold=0.88)

    classifier = SimpleNamespace(
        classify_batch=AsyncMock(return_value=signals),
        openrouter=None,
    )
    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=classifier,
        db=db,
        reports_dir=str(tmp_path / "reports"),
        deep_dive_wtp_threshold=99,
        deduplicator=deduplicator,
    )

    with caplog.at_level("INFO"):
        run = await pipeline.analyze_external_posts(posts=posts, source="hn", run_scope="hackernews")

    assert run.pain_count == 2
    assert [signal.post.post_id for signal in run.signals] == ["hn_bad_embed", "hn_good_embed"]

    bad_row = await db.get_pain_point("hn_bad_embed")
    good_row = await db.get_pain_point("hn_good_embed")
    assert bad_row is not None
    assert good_row is not None
    assert bad_row["emb_vector"] is None

    with open(run.json_path, "r", encoding="utf-8") as handle:
        report_payload = json.load(handle)
    assert len(report_payload) == 2

    completion_logs = [rec.message for rec in caplog.records if "analysis_complete stage=analyze" in rec.message]
    assert any("dedup_embed_failed_count=1" in message for message in completion_logs)


async def test_analyze_external_posts_mixed_outcomes_contract(db, tmp_path):
    """Mixed batch contract: only persisted canonical inserts count as pain."""
    import math
    from deduplicator import Deduplicator
    from embedder import Embedder

    canonical = Post(
        post_id="reddit_seed",
        subreddit="test",
        title="Stripe webhooks fail often",
        body="Production incidents every week",
        url="https://reddit.com/reddit_seed",
        score=10,
        source="reddit",
    )
    merge_candidate = Post(
        post_id="hn_dup2",
        subreddit="hackernews",
        title="Stripe webhook outages are frequent",
        body="Teams hit reliability issues repeatedly",
        url="https://news.ycombinator.com/item?id=dup2",
        score=4,
        source="hn",
    )
    inserted_post = Post(
        post_id="hn_new_insert",
        subreddit="hackernews",
        title="Need better vendor invoice reconciliation",
        body="Manual CSV work is painful",
        url="https://news.ycombinator.com/item?id=new_insert",
        score=6,
        source="hn",
    )
    non_pain_post = Post(
        post_id="hn_non_pain",
        subreddit="hackernews",
        title="Show and tell",
        body="Not a pain point",
        url="https://news.ycombinator.com/item?id=non_pain",
        score=1,
        source="hn",
    )

    canonical_signal = PainSignal(
        post=canonical,
        category="complaint",
        summary="Webhook reliability pain",
        severity="high",
        is_monetizable=True,
        pain_level=8,
        willingness_to_pay=8,
        niche_category="Payments",
        analysis_mode="b2b",
    )
    merge_signal = PainSignal(
        post=merge_candidate,
        category="complaint",
        summary="Webhook reliability pain",
        severity="high",
        is_monetizable=True,
        pain_level=8,
        willingness_to_pay=8,
        niche_category="Payments",
        analysis_mode="b2b",
    )
    inserted_signal = PainSignal(
        post=inserted_post,
        category="complaint",
        summary="Invoice reconciliation is manual",
        severity="medium",
        is_monetizable=True,
        pain_level=7,
        willingness_to_pay=7,
        niche_category="FinOps",
        analysis_mode="b2b",
    )

    scraper = AsyncMock()
    scraper.fetch_full_thread.return_value = []

    shared_vec = [1.0 / math.sqrt(96)] * 96
    unique_vec = [0.0] * 96
    unique_vec[0] = 1.0

    embedder = MagicMock(spec=Embedder)

    async def embed_for_text(text: str) -> list[float]:
        if "webhook" in text.lower():
            return shared_vec
        return unique_vec

    embedder.embed = AsyncMock(side_effect=embed_for_text)
    deduplicator = Deduplicator(db=db, embedder=embedder, threshold=0.88)

    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=SimpleNamespace(classify_batch=AsyncMock(return_value=[canonical_signal]), openrouter=None),
        db=db,
        reports_dir=str(tmp_path / "reports"),
        deep_dive_wtp_threshold=99,
        deduplicator=deduplicator,
    )

    seed_run = await pipeline.analyze_external_posts(posts=[canonical], source="reddit", run_scope="test")
    assert seed_run.pain_count == 1

    pipeline.classifier = SimpleNamespace(
        classify_batch=AsyncMock(return_value=[merge_signal, inserted_signal]),
        openrouter=None,
    )

    mixed_run = await pipeline.analyze_external_posts(
        posts=[merge_candidate, inserted_post, non_pain_post],
        source="hn",
        run_scope="hackernews",
    )

    assert mixed_run.post_count == 3
    assert mixed_run.pain_count == 1
    assert [signal.post.post_id for signal in mixed_run.signals] == ["hn_new_insert"]

    with open(mixed_run.json_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    assert len(payload) == 1
    assert payload[0]["post_id"] == "hn_new_insert"

    latest_report = await db.get_latest_report(subreddit="hackernews")
    assert latest_report is not None
    assert latest_report["pain_count"] == 1

    latest_analysis_run = await db.get_latest_analysis_run("hackernews")
    assert latest_analysis_run is not None
    assert latest_analysis_run["pain_count"] == 1

    canonical_row = await db.get_pain_point("reddit_seed")
    assert canonical_row is not None
    assert canonical_row["cross_source_count"] == 2

    inserted_row = await db.get_pain_point("hn_new_insert")
    assert inserted_row is not None

    merged_row = await db.get_pain_point("hn_dup2")
    assert merged_row is None

    non_pain_row = await db.get_pain_point("hn_non_pain")
    assert non_pain_row is None


async def test_analyze_external_posts_logs_dedup_outcome_metrics(db, tmp_path, caplog):
    """Completion log includes inserted/dedup/discarded counters."""
    import math
    from deduplicator import Deduplicator
    from embedder import Embedder

    post_reddit = Post(
        post_id="r_metrics", subreddit="test", title="API keeps failing", body="Broken often", url="https://reddit.com/r_metrics", score=5
    )
    post_hn_dup = Post(
        post_id="hn_metrics_dup", subreddit="hackernews", title="API failures are frequent", body="Broken often", url="https://news.ycombinator.com/dup", score=3, source="hn"
    )
    post_hn_new = Post(
        post_id="hn_metrics_new", subreddit="hackernews", title="Need onboarding automation", body="Manual setup takes hours", url="https://news.ycombinator.com/new", score=4, source="hn"
    )
    post_non_pain = Post(
        post_id="hn_metrics_non_pain", subreddit="hackernews", title="Launch post", body="No issue", url="https://news.ycombinator.com/non_pain", score=1, source="hn"
    )

    signal_reddit = PainSignal(
        post=post_reddit,
        category="complaint",
        summary="API reliability issue",
        severity="high",
        is_monetizable=True,
        pain_level=7,
        willingness_to_pay=7,
        niche_category="DevTools",
        analysis_mode="b2b",
    )
    signal_hn_dup = PainSignal(
        post=post_hn_dup,
        category="complaint",
        summary="API reliability issue",
        severity="high",
        is_monetizable=True,
        pain_level=7,
        willingness_to_pay=7,
        niche_category="DevTools",
        analysis_mode="b2b",
    )
    signal_hn_new = PainSignal(
        post=post_hn_new,
        category="wish",
        summary="Needs onboarding automation",
        severity="medium",
        is_monetizable=True,
        pain_level=6,
        willingness_to_pay=6,
        niche_category="Operations",
        analysis_mode="b2b",
    )

    scraper = AsyncMock()
    scraper.fetch_full_thread.return_value = []

    shared_vec = [1.0 / math.sqrt(96)] * 96
    unique_vec = [0.0] * 96
    unique_vec[1] = 1.0

    embedder = MagicMock(spec=Embedder)

    async def embed_for_text(text: str) -> list[float]:
        if "api" in text.lower():
            return shared_vec
        return unique_vec

    embedder.embed = AsyncMock(side_effect=embed_for_text)
    deduplicator = Deduplicator(db=db, embedder=embedder, threshold=0.88)

    pipeline = AnalysisPipeline(
        scraper=scraper,
        classifier=SimpleNamespace(classify_batch=AsyncMock(return_value=[signal_reddit]), openrouter=None),
        db=db,
        reports_dir=str(tmp_path / "reports"),
        deep_dive_wtp_threshold=99,
        deduplicator=deduplicator,
    )

    await pipeline.analyze_external_posts(posts=[post_reddit], source="reddit", run_scope="test")

    pipeline.classifier = SimpleNamespace(
        classify_batch=AsyncMock(return_value=[signal_hn_dup, signal_hn_new]),
        openrouter=None,
    )

    with caplog.at_level("INFO"):
        await pipeline.analyze_external_posts(
            posts=[post_hn_dup, post_hn_new, post_non_pain],
            source="hn",
            run_scope="hackernews",
        )

    completion_logs = [rec.message for rec in caplog.records if "analysis_complete stage=analyze" in rec.message]
    assert any("inserted_count=1" in message for message in completion_logs)
    assert any("dedup_merged_count=1" in message for message in completion_logs)
    assert any("discarded_non_pain_count=1" in message for message in completion_logs)
