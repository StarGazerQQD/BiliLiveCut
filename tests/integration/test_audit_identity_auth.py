"""事件与候选 ID 分离、认证冷却和部署配置的真实入口回归。"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlmodel import select

from app.db.entities import FinalClip, HighlightCandidate, HighlightEvent, HighlightTopic, Topic
from app.db.session import get_session


def authorization(username: str, password: str) -> dict[str, str]:
    encoded = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {encoded}"}


@pytest.mark.parametrize(
    "username,password,path",
    [
        ("admin", "中文密码🔒", "/api/settings"),
        ("审核员", "审核口令🌟", "/review/api/queue"),
    ],
)
async def test_unicode_basic_auth_enters_authorized_page(
    temp_db: None, monkeypatch: pytest.MonkeyPatch, username: str, password: str, path: str
) -> None:
    from app.web import main

    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "中文密码🔒")
    monkeypatch.setattr(main, "_REVIEWER_PASSWORDS", {"审核员": "审核口令🌟"})
    monkeypatch.setattr(main, "_LOGIN_FAILURES", {})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://127.0.0.1") as client:
        result = await client.get(path, headers=authorization(username, password))
        assert result.status_code == 200
        if username != "admin":
            denied = await client.get("/api/settings", headers=authorization(username, password))
            assert denied.status_code == 403


def test_login_failures_are_bounded_and_reads_do_not_create_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from app.web import main

    monkeypatch.setattr(main, "_LOGIN_FAILURES", {})
    monkeypatch.setattr(main, "_MAX_LOGIN_ADDRESSES", 2)
    assert main._check_login_rate("unused")
    assert not main._LOGIN_FAILURES
    main._record_login_failure("old")
    main._record_login_failure("recent")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(main._record_login_failure, ["repeated"] * 50))
    assert set(main._LOGIN_FAILURES) == {"recent", "repeated"}
    assert len(main._LOGIN_FAILURES["repeated"]) == main._MAX_LOGIN_ATTEMPTS
    assert not main._check_login_rate("repeated")
    main._LOGIN_FAILURES["recent"] = [main._time.time() - main._LOGIN_WINDOW_S - 1]
    assert main._check_login_rate("recent")
    assert "recent" not in main._LOGIN_FAILURES


async def test_correct_password_cannot_bypass_cooldown(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.web import main

    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "correct")
    monkeypatch.setattr(main, "_LOGIN_FAILURES", {})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://127.0.0.1") as client:
        for _ in range(main._MAX_LOGIN_ATTEMPTS):
            failure = await client.get("/api/settings", headers=authorization("admin", "wrong"))
        assert failure.status_code == 429
        blocked = await client.get("/api/settings", headers=authorization("admin", "correct"))
        assert blocked.status_code == 429
        main._LOGIN_FAILURES["127.0.0.1"] = [main._time.time() - main._LOGIN_WINDOW_S - 1]
        allowed = await client.get("/api/settings", headers=authorization("admin", "correct"))
        assert allowed.status_code == 200


def test_env_example_loads_with_strict_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import Settings

    example = Path(__file__).resolve().parents[2] / ".env.example"
    target = tmp_path / ".env"
    target.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    parsed = Settings(_env_file=target)
    assert parsed.room_metadata_refresh_interval_s == 30
    assert "PIP_INDEX_URL=" not in target.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        Settings(_env_file=None, unknown_app_setting=True)


def test_docker_extras_cover_default_asr_and_llm() -> None:
    root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    dockerfile = (root / "packaging/docker/Dockerfile").read_text(encoding="utf-8")
    extras = set(re.findall(r"--extra ([a-z0-9-]+)", dockerfile))
    assert extras and extras <= project["optional-dependencies"].keys()
    pending = list(extras)
    while pending:
        extra = pending.pop()
        for requirement in project["optional-dependencies"][extra]:
            match = re.fullmatch(r"bili-live-cut\[([^]]+)\]", requirement)
            if match:
                for child in match[1].split(","):
                    if child not in extras:
                        extras.add(child)
                        pending.append(child)
    assert {"asr-funasr", "asr-qwen", "asr-vad", "web", "llm"} <= extras
    assert "asr-whisper" not in extras


@pytest.fixture
def topic_media(temp_db: None, tmp_path: Path) -> Path:
    now = datetime.now(UTC)
    with get_session() as db:
        for candidate_id in (1001, 1002, 707, 708):
            db.add(
                HighlightCandidate(
                    id=candidate_id,
                    session_id=1,
                    peak_ts=now,
                    start_ts=now,
                    end_ts=now + timedelta(seconds=30),
                    dedup_hash=f"identity-{candidate_id}",
                    status="approved" if candidate_id > 1000 else "rejected",
                    reason=f"候选 {candidate_id}",
                    features_json=json.dumps({"keyword_hits": ["游戏", "翻盘"]}),
                )
            )
            path = tmp_path / f"candidate-{candidate_id}.mp4"
            path.write_bytes(b"media boundary fixture")
            db.add(FinalClip(candidate_id=candidate_id, file_path=str(path), duration_s=30, status="generated"))
    with get_session() as db:
        for eid, cid in ((707, 1001), (708, 1002)):
            db.add(
                HighlightEvent(
                    id=eid,
                    candidate_id=cid,
                    session_id=1,
                    review_status="approved_collection",
                    asr_text="游戏最后一局精彩翻盘赢下比赛",
                )
            )
        db.add(Topic(id=1, session_id=1, title="已选主题"))
        db.add(Topic(id=2, session_id=2, title="其他场次"))
    with get_session() as db:
        for order, eid in enumerate((707, 708)):
            db.add(HighlightTopic(event_id=eid, topic_id=1, sort_order=order))
    return tmp_path


async def test_event_variant_contract_preserves_pending_fields_and_event_scope(topic_media: Path) -> None:
    from app.db.entities import ClipVariant
    from app.web.main import app

    with get_session() as db:
        db.add(ClipVariant(event_id=707, variant_type="single"))
        db.add(ClipVariant(event_id=708, variant_type="archive", file_path="other.mp4"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        response = await client.get("/api/events/707/variants")
        assert response.status_code == 200
        assert (await client.get("/api/events/1001/variants")).json() == []
    (item,) = response.json()
    assert item["variant_type"] == "single" and item["render_status"] == "queued"
    assert item["version_number"] == 1 and item["has_subtitles"]
    assert all(item[key] is None for key in ("file_path", "file_hash", "duration_s", "resolution"))
    schema = app.openapi()
    endpoint = schema["paths"]["/api/events/{event_id}/variants"]["get"]
    items = endpoint["responses"]["200"]["content"]["application/json"]["schema"]["items"]
    model = items["$ref"].split("/")[-1]
    assert set(schema["components"]["schemas"][model]["properties"]) == set(item)


async def test_asr_monitor_responses_and_traceable_errors(temp_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.analysis import asr_metrics
    from app.analysis.transcription import process_pool
    from app.web.main import app

    def unavailable() -> None:
        raise OSError("private-monitor-failure")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        for resource, module, getter in (
            ("metrics", asr_metrics, "get_snapshot"),
            ("models", process_pool, "get_process_pool"),
        ):
            path = f"/api/monitor/asr-{resource}"
            response = await client.get(path)
            assert response.status_code == 200
            schema = app.openapi()
            shape = schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
            assert set(response.json()) == set(
                schema["components"]["schemas"][shape["$ref"].split("/")[-1]]["properties"]
            )
            with monkeypatch.context() as patch:
                patch.setattr(module, getter, unavailable)
                error = await client.get(path)
                assert error.status_code == 500
                assert re.search(r"编号 [0-9a-f]{12}", error.json()["detail"])
                assert "private-monitor-failure" not in error.text


@pytest.mark.parametrize("features", [{"event": {"entities": ["比赛"]}}, {"keyword_hits": []}])
def test_historical_event_clusters_without_stored_keywords(topic_media: Path, features: dict[str, object]) -> None:
    from app.analysis.topic_cluster import cluster_candidates

    with get_session() as db:
        for cid in (1001, 1002):
            db.get_one(HighlightCandidate, cid).features_json = json.dumps(features)
    assert len(cluster_candidates(1)) == 1


def test_topic_cluster_links_real_event_ids(topic_media: Path) -> None:
    from app.analysis.topic_cluster import cluster_candidates

    created = cluster_candidates(1)
    assert len(created) == 1
    cluster_candidates(1)
    with get_session() as db:
        links = db.exec(select(HighlightTopic).where(HighlightTopic.topic_id == created[0]["id"])).all()
        assert {link.event_id for link in links} == {707, 708}
        assert len(links) == 2


def test_topic_list_batches_links_and_preserves_order(topic_media: Path) -> None:
    from sqlalchemy import event

    from app.analysis.topic_cluster import get_topic, list_topics
    from app.db import session as database

    with get_session() as db:
        db.add_all(Topic(id=i, session_id=1, entities_json='["人物"]') for i in range(3, 203))
        db.flush()
        db.add(HighlightTopic(topic_id=202, event_id=707, sort_order=2))
        db.add(HighlightTopic(topic_id=202, event_id=708, sort_order=1))
    statements: list[str] = []

    def observe(
        conn: object, cursor: object, statement: str, parameters: object, context: object, executemany: bool
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", observe)
    try:
        assert list_topics(-1) == [] and len(statements) == 1
        statements.clear()
        rows = {row["id"]: row for row in list_topics(1)}
        assert len(statements) == 3
    finally:
        event.remove(database.engine, "before_cursor_execute", observe)
    assert len(rows) == 201 and 2 not in rows
    assert rows[1]["event_ids"] == [707, 708]
    assert rows[3]["event_ids"] == [] and rows[3]["event_count"] == 0
    detail = get_topic(202)
    assert detail and detail["event_ids"] == rows[202]["event_ids"] == [708, 707]
    assert detail["entities"] == rows[202]["entities"] == ["人物"]


async def test_topic_keyword_contract_and_repair_of_legacy_rows(topic_media: Path) -> None:
    from app.web import main

    with get_session() as db:
        db.get_one(Topic, 1).keywords_json = "歌回, 杂谈"
        db.get_one(Topic, 1).entities_json = '["未完成"'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://127.0.0.1") as client:
        path = "/api/topics/1"
        for invalid in (
            {"keywords_json": "invalid"},
            {"keywords_json": "[1]"},
            {"keywords_json": json.dumps(["词"] * 65)},
            {"keywords_json": json.dumps(["词" * 81])},
            {"status": "other"},
            {"title": " "},
            {"summary": "长" * 4001},
        ):
            assert (await client.patch(path, json=invalid)).status_code == 422
        listing = await client.get("/api/topics")
        assert listing.status_code == 200
        assert next(t for t in listing.json()["topics"] if t["id"] == 1)["entities"] == []
        assert (await client.get(path)).json()["entities"] == []
        assert (await client.get(path)).json()["keywords"] == []
        assert (await client.get("/collection/api/1")).json()["topic"]["keywords"] == []
        with get_session() as db:
            assert db.get_one(Topic, 1).keywords_json == "歌回, 杂谈"
            assert db.get_one(Topic, 1).entities_json == '["未完成"'
        result = await client.patch(path, json={"keywords_json": '["歌回", "杂谈"]', "status": "confirmed"})
        assert result.status_code == 200
        assert (await client.get(path)).json()["keywords"] == ["歌回", "杂谈"]


async def test_topic_list_detail_and_collection_identify_the_source_room(topic_media: Path) -> None:
    from app.db.entities import LiveRoom, RecordingSession
    from app.web import main

    with get_session() as db:
        db.add(LiveRoom(id=7, input_url="fixture", room_id=247, uploader_name="示例主播"))
        db.add(RecordingSession(id=1, room_id=7))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://127.0.0.1") as client:
        topics = (await client.get("/api/topics")).json()["topics"]
        first = next(item for item in topics if item["id"] == 1)
        other = next(item for item in topics if item["id"] == 2)
        detail = (await client.get("/api/topics/1")).json()
        editor = (await client.get("/collection/api/1")).json()
        collection = editor["topic"]
    assert first["source"] == detail["source"] == collection["source"]
    assert first["source"]["uploader_name"] == "示例主播" and first["source"]["room_id"] == 247
    assert first["title"] == "已选主题" and other["source"]["uploader_name"] is None
    schema = main.app.openapi()["components"]["schemas"]
    assert set(first) == set(schema["TopicItem"]["properties"])
    assert "events" not in first and set(detail) == set(first) | {"events"}
    assert set(detail) == set(schema["TopicDetail"]["properties"]) == set(collection)
    assert set(detail["events"][0]) == set(schema["TopicEventLink"]["properties"])
    assert set(editor["events"][0]) == set(schema["CollectionEvent"]["properties"])
    assert set(editor["events"][0]["clip"]) == set(schema["CollectionClip"]["properties"])
    assert editor["overlaps"] == [{"index": 0, "overlap_s": 30.0, "mergeable": True}]


@pytest.mark.parametrize(
    "invalid",
    [
        {"title": "缺少其他字段"},
        {
            "chapters": [{"ts": "invalid"}],
            "tags": ["示例"],
            "title": "标题",
            "description": "简介",
            "summary": "摘要",
            "cover_title": "封面",
        },
    ],
)
def test_collection_copy_uses_adjusted_duration_and_rejects_invalid_response(
    topic_media: Path, monkeypatch: pytest.MonkeyPatch, invalid: dict[str, object]
) -> None:
    from app.pipeline.collection import get_collection_events
    from app.publishing.collection_copywriter import generate_copywriter_for_topic
    from tests.integration.test_recording_imports import _configure_llm

    with get_session() as db:
        event = db.get(HighlightEvent, 707)
        candidate = db.get(HighlightCandidate, 1001)
        event.adjusted_start_ts = candidate.start_ts + timedelta(seconds=3)
        event.adjusted_end_ts = candidate.end_ts - timedelta(seconds=7)
        db.add(event)
    calls = _configure_llm(monkeypatch, [json.dumps(invalid)])
    copy = generate_copywriter_for_topic(1)
    assert len(calls) == 1 and "00:00:20" in json.dumps(calls[0])
    assert copy and copy["chapters"][1]["ts"] == "00:00:20"
    assert get_collection_events(1)[0]["duration_s"] == 20


@pytest.mark.parametrize(
    ("cards", "titles", "expected"),
    [(True, ["开篇", ""], "00:00:17"), (True, ["", "结尾"], "00:00:15"), (False, ["开篇", "结尾"], "00:00:15")],
)
def test_collection_copy_follows_render_order_and_cards_even_with_wrong_model_times(
    topic_media: Path, monkeypatch: pytest.MonkeyPatch, cards: bool, titles: list[str], expected: str
) -> None:
    from app.publishing.collection_copywriter import generate_copywriter_for_topic
    from tests.integration.test_recording_imports import _configure_llm

    with get_session() as db:
        db.exec(select(FinalClip).where(FinalClip.candidate_id == 1002)).one().duration_s = 15
    options = {"event_ids": [708, 707], "chapter_titles": titles, "include_chapter_cards": cards}
    fallback = generate_copywriter_for_topic(1, **options)
    assert [chapter["ts"] for chapter in fallback["chapters"]] == ["00:00:00", expected]
    reply = dict(fallback, chapters=[{"ts": "00:09:59", "title": name} for name in ("开始", "后续")])
    calls = _configure_llm(monkeypatch, [json.dumps(reply)])
    result = generate_copywriter_for_topic(1, **options)
    assert expected in json.dumps(calls[0])
    assert result["chapters"] == [{"ts": "00:00:00", "title": "开始"}, {"ts": expected, "title": "后续"}]
    with pytest.raises(ValueError, match="事件"):
        generate_copywriter_for_topic(1, event_ids=[708, 708])
    assert len(calls) == 1


def test_collection_job_records_topic_session_and_rejects_changed_owner(topic_media: Path) -> None:
    import asyncio

    from fastapi.testclient import TestClient

    from app.db import job_store
    from app.pipeline.collection import render_collection
    from app.web.main import app
    from tests.integration.test_background_jobs import _wait_for_status

    with TestClient(app) as client:
        response = client.post("/collection/api/1/render", json={"event_ids": [707]})
        assert response.status_code == 200
        job_id = response.json()["job"]["id"]
        asyncio.run(_wait_for_status(job_id, {"failed"}))
        job = job_store.get_job(job_id)
        assert job and job["payload"]["session_id"] == 1
    with pytest.raises(ValueError, match="所属场次"):
        render_collection(1, [707, 708], expected_session_id=2)


def test_collection_copy_job_persists_chapter_layout_and_accepts_legacy_requests(topic_media: Path) -> None:
    import asyncio

    from fastapi.testclient import TestClient

    from app.web.main import app
    from tests.integration.test_background_jobs import _wait_for_status

    with TestClient(app) as client:
        path = "/collection/api/1/copywriter"
        for body, expected in [
            ({"event_ids": [708, 707], "include_chapter_cards": True}, "00:00:32"),
            (None, "00:00:30"),
        ]:
            response = client.post(path, json=body) if body else client.post(path)
            assert response.status_code == 200
            job_id = response.json()["job"]["id"]
            state = asyncio.run(_wait_for_status(job_id, {"failed", "succeeded"}))
            assert state["status"] == "succeeded"
            persisted = client.get(f"/api/jobs/{job_id}").json()
            assert persisted["result"]["chapters"][1]["ts"] == expected


def test_collection_excludes_rejected_clips_and_previous_collections(topic_media: Path) -> None:
    from app.db.entities import ClipVariant, ClipVariantType
    from app.pipeline.collection import get_collection_events

    with get_session() as db:
        original = db.exec(select(FinalClip).where(FinalClip.candidate_id == 1001)).one()
        original.status = "published"
        original_id = original.id
        db.exec(select(FinalClip).where(FinalClip.candidate_id == 1002)).one().status = "rejected"
        path = str(topic_media / "old-collection.mp4")
        db.add(FinalClip(candidate_id=1001, file_path=path, status="ready"))
        db.add(ClipVariant(event_id=707, variant_type=ClipVariantType.COLLECTION_CHAPTER, file_path=path))
    first, second = get_collection_events(1)
    assert first["clip"]["id"] == original_id
    assert second["clip"] is None


def test_collection_reads_and_renders_correct_candidates(topic_media: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.clipping import core
    from app.pipeline import collection

    with get_session() as db:
        for cid, status in ((1001, "reviewing"), (1002, "published")):
            db.exec(select(FinalClip).where(FinalClip.candidate_id == cid)).one().status = status
    events = collection.get_collection_events(1)
    assert [(event["event_id"], event["candidate_id"]) for event in events] == [(707, 1001), (708, 1002)]
    assert all(event["clip"] is not None for event in events)
    inputs: list[str] = []

    def ffmpeg(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "-show_entries" in command:
            metadata = '{"streams":[{"codec_type":"video","width":320,"height":180}],"format":{"duration":"60"}}'
            return subprocess.CompletedProcess(command, 0, metadata, "")
        if "-af" in command:
            inputs.append(command[command.index("-i") + 1])
        Path(command[-1]).write_bytes(b"rendered result")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(collection, "run_cancellable", ffmpeg)
    monkeypatch.setattr(core, "run_cancellable", ffmpeg)
    from app.core import paths

    monkeypatch.setattr(paths, "clips_dir", lambda: topic_media)
    variant = collection.render_collection(1, [708, 707], include_chapter_cards=False)
    assert variant is not None and variant.event_id == 708
    assert Path(variant.file_path).parent == topic_media / "session_1"
    assert [Path(path).name for path in inputs] == ["candidate-1002.mp4", "candidate-1001.mp4"]
    with get_session() as db:
        assert db.get(HighlightCandidate, 1001).status == "approved"
        assert db.get(HighlightCandidate, 1002).status == "approved"
        assert db.get(HighlightCandidate, 707).status == "rejected"
        output = db.exec(select(FinalClip).where(FinalClip.file_path == variant.file_path)).one()
        assert output.candidate_id == 1002 and output.title == "已选主题"
        assert output.status == "reviewing" and output.content_hash == variant.file_hash
    second = collection.render_collection(1, [708, 707], include_chapter_cards=False)
    assert second is not None and second.file_path != variant.file_path
    assert inputs[2:] == inputs[:2]


def test_topic_membership_rejects_foreign_or_duplicate_ids(topic_media: Path) -> None:
    from app.analysis.topic_cluster import add_event_to_topic, reorder_topic_events, split_topic
    from app.pipeline.collection import render_collection

    assert not add_event_to_topic(707, 2)
    assert not add_event_to_topic(1001, 1)
    assert not reorder_topic_events(1, [707, 1001])
    assert reorder_topic_events(1, [708, 707])
    assert split_topic(1, [999]) is None
    assert render_collection(1, [707, 707]) is None
    assert render_collection(2, [707, 708]) is None


def test_collection_copy_uses_event_candidate_and_transcript(
    topic_media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.publishing import collection_copywriter as module

    summaries: list[dict[str, object]] = []

    def capture(
        topic_title: str, event_summaries: list[dict[str, object]], total_duration_s: float
    ) -> dict[str, object]:
        summaries.extend(event_summaries)
        return {"title": topic_title, "duration_s": total_duration_s}

    monkeypatch.setattr(module, "generate_copywriter", capture)
    result = module.generate_copywriter_for_topic(1)
    assert result["duration_s"] == 60
    assert [item["candidate_id"] for item in summaries] == [1001, 1002]
    assert all(item["asr_text"] == "游戏最后一局精彩翻盘赢下比赛" for item in summaries)


async def test_collection_page_is_owned_by_independent_frontend(
    topic_media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.web import main

    monkeypatch.setattr(main, "_ADMIN_PASSWORD", "")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://127.0.0.1") as client:
        response = await client.get("/collection/1")
        assert response.status_code == 404
        assert (await client.get("/collection/api/1")).status_code == 200
