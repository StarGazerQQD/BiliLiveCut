from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.core.config import settings
from app.core.media_usage import media_reference_scope
from app.core.paths import to_storage_relative
from app.db.entities import FinalClip
from app.db.session import get_session
from app.pipeline.storage_lifecycle import run_disk_maintenance
from app.web.routers.review_router import _ensure_review_preview, _review_preview_path


def _expire(path: Path) -> None:
    old = time.time() - (settings.raw_retention_days + 1) * 86400
    os.utime(path, (old, old))


def test_maintenance_reclaims_only_expired_unused_preview_cache(temp_db: None) -> None:
    start = datetime(2026, 11, 1, tzinfo=UTC)
    end = start + timedelta(minutes=1)
    expired, viewed, shared, fresh = (_review_preview_path(i, start, end) for i in range(1, 5))
    root = expired.parent
    root.mkdir()
    partial = root / ("a" * 32 + ".partial.mp4")
    cover = partial.with_suffix(".jpg")
    unknown = root / (expired.name + ".copy.mp4")
    for path in (expired, viewed, shared, fresh, partial, cover, unknown):
        path.write_bytes(b"cache")
        if path != fresh:
            _expire(path)
    with get_session() as db:
        db.add(FinalClip(candidate_id=3, file_path=to_storage_relative(shared)))
    assert _ensure_review_preview(2, start, end) == viewed
    run_disk_maintenance(cleanup=False)
    with media_reference_scope():
        run_disk_maintenance()
    assert all(path.exists() for path in (expired, partial, cover))
    report = run_disk_maintenance()
    assert not any(path.exists() for path in (expired, partial, cover))
    assert all(path.exists() for path in (viewed, shared, fresh, unknown))
    assert report["cleaned_previews"] == 3
    assert run_disk_maintenance()["cleaned_previews"] == 0
