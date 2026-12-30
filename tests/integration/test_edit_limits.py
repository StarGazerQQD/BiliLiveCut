from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.clipping.narrative import NarrativeDraft
from app.web.routers import collection_router, editorial, llm, narrative, topics

_CUT = {"session_id": 1, "start_us": 0, "end_us": 1000000, "label": "片段"}
_CHAPTER = {"title": "章节", "start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:01:00Z"}
_PROVIDER = {"base_url": "https://example.invalid", "model": "local"}


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("PUT", "/sessions/1/narrative", {"revision": 0, "ranges": [_CUT] * 201}),
        ("POST", "/sessions/1/narrative/preview", {"revision": 0, "ranges": [_CUT] * 201}),
        ("PUT", "/sessions/1/chapters", {"expected": "a", "chapters": [_CHAPTER] * 4097}),
        ("POST", "/topics/1/split", {"event_ids": list(range(257))}),
        ("POST", "/topics/1/reorder", {"event_ids": list(range(257))}),
        ("POST", "/collection/api/1/reorder", {"event_ids": list(range(257))}),
        ("POST", "/collection/api/1/reorder", {"event_ids": [], "chapter_titles": {str(i): "a" for i in range(257)}}),
        ("POST", "/collection/api/1/render", {"event_ids": [], "chapter_titles": ["a"] * 257}),
        ("POST", "/collection/api/1/copywriter", {"event_ids": list(range(257))}),
        ("PUT", "/llm-providers", {"providers": [_PROVIDER] * 51}),
        ("POST", "/llm-providers/test", {"providers": [_PROVIDER] * 51}),
    ],
)
def test_edit_limits_reject_before_handler(method: str, path: str, payload: dict[str, object]) -> None:
    api = FastAPI()
    for router in (editorial.router, topics.router, narrative.router, collection_router.collection_router, llm.router):
        api.include_router(router)
    with TestClient(api) as client:
        response = client.request(method, path, json=payload)
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "too_long"


def test_limits_allow_boundary_and_preserve_historical_drafts() -> None:
    assert len(NarrativeDraft.model_validate({"revision": 1, "ranges": [_CUT] * 201}).ranges) == 201
    assert len(narrative.NarrativeEdit.model_validate({"revision": 1, "ranges": [_CUT] * 200}).ranges) == 200
    assert len(topics.SplitTopicRequest(event_ids=list(range(256))).event_ids) == 256
    assert len(llm.LLMProvidersRequest.model_validate({"providers": [_PROVIDER] * 50}).providers) == 50
    assert llm.LLMProvidersRequest(providers=[]).providers == []
