import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from kellblog_audio import publish as publish_mod
from kellblog_audio.catalog import Catalog
from kellblog_audio.config import R2_BUCKET
from kellblog_audio.distributed_backfill import (
    ShardManifest,
    ShardManifestItem,
    ShardManifestSnapshot,
    ShardProgress,
    read_shard_checkpoint,
    read_backfill_progress,
    read_backfill_manifest_state,
    shard_checkpoint_key,
    shard_progress_key,
)
from kellblog_audio.publish import backup_catalog, restore_catalog


OLD_SCHEMA = """
CREATE TABLE posts (
    slug TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT,
    published_at TEXT,
    year INTEGER,
    rss_excerpt TEXT,
    categories TEXT,
    body_raw TEXT,
    text TEXT,
    word_count INTEGER,
    content_hash TEXT,
    sitemap_lastmod TEXT,
    etag TEXT,
    last_modified TEXT,
    ingest_status TEXT DEFAULT 'pending',
    ingest_error TEXT,
    audio_path TEXT,
    audio_status TEXT DEFAULT 'pending',
    audio_error TEXT,
    duration_sec INTEGER,
    episode_in_season INTEGER,
    feed_published_at TEXT,
    skip_reason TEXT
);
"""


def test_init_schema_adds_backfill_audio_metadata_columns_to_existing_catalog(tmp_path):
    db = tmp_path / "catalog.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript(OLD_SCHEMA)

    cat = Catalog(db)
    cat.init_schema()
    cat.upsert_sitemap_entry("post", "https://example.com/post", None)
    cat.update_post(
        "post",
        audio_bytes=1234,
        audio_etag="etag-1",
        backfill_run_id="run-1",
    )

    post = cat.get("post")
    assert post is not None
    assert post.audio_bytes == 1234
    assert post.audio_etag == "etag-1"
    assert post.backfill_run_id == "run-1"


def test_backup_and_restore_catalog_accept_explicit_r2_keys_and_replace_stale_sidecars(
    tmp_path, monkeypatch
):
    class FakeS3Client:
        def __init__(self) -> None:
            self.upload_calls = []
            self.download_calls = []

        def upload_file(self, filename, bucket, key, ExtraArgs=None):
            self.upload_calls.append((filename, bucket, key, ExtraArgs))

        def download_file(self, bucket, key, filename):
            self.download_calls.append((bucket, key, filename))
            with open(filename, "wb") as fh:
                fh.write(b"restored")

    client = FakeS3Client()
    monkeypatch.setattr("kellblog_audio.publish.get_s3_client", lambda: client)

    db = tmp_path / "catalog.sqlite"
    cat = Catalog(db)
    cat.init_schema()

    key = "backfill/runs/r1/baseline/catalog.sqlite"
    assert backup_catalog(cat, key=key) == key
    assert client.upload_calls[0][2] == key

    restored = Catalog(tmp_path / "restored" / "catalog.sqlite")
    restored.path.write_bytes(b"stale")
    wal_path = restored.path.with_name(f"{restored.path.name}-wal")
    shm_path = restored.path.with_name(f"{restored.path.name}-shm")
    wal_path.write_bytes(b"stale wal")
    shm_path.write_bytes(b"stale shm")

    assert restore_catalog(restored, key=key) is True

    assert len(client.download_calls) == 1
    bucket, downloaded_key, download_target = client.download_calls[0]
    assert (bucket, downloaded_key) == (R2_BUCKET, key)
    assert Path(download_target).parent == restored.path.parent
    assert Path(download_target) != restored.path
    assert not Path(download_target).exists()
    assert restored.path.read_bytes() == b"restored"
    assert not wal_path.exists()
    assert not shm_path.exists()


def test_backup_catalog_snapshots_wal_commits_before_upload(tmp_path, monkeypatch):
    class FakeS3Client:
        def __init__(self) -> None:
            self.uploaded_path = tmp_path / "uploaded.sqlite"

        def upload_file(self, filename, bucket, key, ExtraArgs=None):
            self.uploaded_path.write_bytes(Path(filename).read_bytes())

    client = FakeS3Client()
    monkeypatch.setattr("kellblog_audio.publish.get_s3_client", lambda: client)

    db = tmp_path / "catalog.sqlite"
    cat = Catalog(db)
    cat.init_schema()

    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "INSERT INTO posts (slug, url, title, ingest_status) VALUES (?, ?, ?, 'done')",
            ("wal-post", "https://example.com/wal-post", "WAL Post"),
        )

    unsafe_copy = tmp_path / "unsafe-main.sqlite"
    unsafe_copy.write_bytes(db.read_bytes())
    with sqlite3.connect(unsafe_copy) as conn:
        missing = conn.execute(
            "SELECT COUNT(*) FROM posts WHERE slug = ?",
            ("wal-post",),
        ).fetchone()[0]
    assert missing == 0

    backup_catalog(cat, key="backfill/runs/r1/baseline/catalog.sqlite")

    with sqlite3.connect(client.uploaded_path) as conn:
        present = conn.execute(
            "SELECT COUNT(*) FROM posts WHERE slug = ?",
            ("wal-post",),
        ).fetchone()[0]
    assert present == 1


def test_publish_to_r2_skip_audio_marks_done_rows_feed_published(tmp_path, monkeypatch):
    class FakeS3Client:
        def __init__(self) -> None:
            self.uploaded_keys: list[str] = []

        def upload_file(self, filename, bucket, key, ExtraArgs=None):
            self.uploaded_keys.append(key)

        def copy_object(self, **kwargs):
            return kwargs

        def delete_object(self, **kwargs):
            return kwargs

    cat = Catalog(tmp_path / "catalog.sqlite")
    cat.init_schema()
    _seed_post(cat, "alpha")
    cat.update_post(
        "alpha",
        audio_status="done",
        audio_path="output/audio/2024/alpha.mp3",
        audio_bytes=1234,
        duration_sec=120,
    )

    review_page = tmp_path / "review" / "index.html"
    review_page.parent.mkdir(parents=True, exist_ok=True)
    review_page.write_text("<html>review</html>", encoding="utf-8")

    client = FakeS3Client()
    monkeypatch.setattr("kellblog_audio.publish.get_s3_client", lambda: client)
    monkeypatch.setattr(publish_mod, "FEEDS_DIR", tmp_path / "feeds")
    monkeypatch.setattr(
        publish_mod,
        "get_settings",
        lambda: SimpleNamespace(root=tmp_path, ensure_dirs=lambda: None),
    )
    monkeypatch.setattr(publish_mod, "qa_report_passed", lambda _slug, **_kw: True)
    monkeypatch.setattr(
        publish_mod, "write_review_page", lambda _catalog, **_kwargs: review_page
    )

    url = publish_mod.publish_to_r2(cat, upload_audio=False)

    assert url.endswith("/feed.xml")
    assert all(not key.startswith("audio/") for key in client.uploaded_keys)
    assert cat.get("alpha").feed_published_at is not None


def _seed_post(cat: Catalog, slug: str) -> None:
    cat.upsert_sitemap_entry(slug, f"https://example.com/{slug}", None)
    cat.update_post(
        slug,
        title=slug.replace("-", " ").title(),
        published_at="2024-01-01T00:00:00Z",
        year=2024,
        text="Body text for synthesis.",
        word_count=4,
        ingest_status="done",
        audio_status="pending",
    )


def test_shard_progress_key_uses_run_scoped_progress_prefix():
    assert shard_progress_key("run-1", 2, 6) == "backfill/runs/run-1/progress/shard-2-of-6.json"


def test_shard_checkpoint_key_uses_run_scoped_checkpoint_prefix():
    assert (
        shard_checkpoint_key("run-1", 2, 6)
        == "backfill/runs/run-1/checkpoints/shard-2-of-6.json"
    )


def test_read_shard_checkpoint_returns_manifest_when_present(monkeypatch):
    checkpoint = ShardManifest(
        run_id="run-1",
        shard_index=1,
        shard_count=4,
        provider="chatterbox",
        items=[
            ShardManifestItem(
                slug="alpha",
                year=2024,
                status="done",
                audio_path="output/audio/2024/alpha.mp3",
                duration_sec=120,
                audio_bytes=1234,
                audio_etag="etag-alpha",
            )
        ],
    )

    class FakeBody:
        def read(self) -> bytes:
            return checkpoint.to_json().encode("utf-8")

    class FakeS3Client:
        def get_object(self, *, Bucket, Key):
            assert Bucket == R2_BUCKET
            assert Key == shard_checkpoint_key("run-1", 1, 4)
            return {"Body": FakeBody()}

    monkeypatch.setattr(
        "kellblog_audio.distributed_backfill.get_s3_client",
        lambda: FakeS3Client(),
    )

    loaded = read_shard_checkpoint("run-1", 1, 4)

    assert loaded == checkpoint


def test_read_shard_checkpoint_returns_none_when_missing(monkeypatch):
    class FakeS3Client:
        def get_object(self, *, Bucket, Key):
            raise RuntimeError("NoSuchKey")

    monkeypatch.setattr(
        "kellblog_audio.distributed_backfill.get_s3_client",
        lambda: FakeS3Client(),
    )

    assert read_shard_checkpoint("run-1", 1, 4) is None


def test_read_backfill_progress_aggregates_per_shard_progress(monkeypatch):
    shard0 = ShardProgress(
        run_id="run-1",
        shard_index=0,
        shard_count=2,
        provider="chatterbox",
        started_at="2026-06-29T15:00:00Z",
        updated_at="2026-06-29T15:05:00Z",
        assigned_count=10,
        processed_count=5,
        counts={"done": 4, "error": 1, "skipped": 0},
        last_slug="alpha",
        last_status="error",
        complete=False,
    )
    shard1 = ShardProgress(
        run_id="run-1",
        shard_index=1,
        shard_count=2,
        provider="chatterbox",
        started_at="2026-06-29T15:00:00Z",
        updated_at="2026-06-29T15:06:00Z",
        finished_at="2026-06-29T15:06:00Z",
        assigned_count=9,
        processed_count=9,
        counts={"done": 9, "error": 0, "skipped": 0},
        last_slug="omega",
        last_status="done",
        complete=True,
    )

    payloads = {
        shard_progress_key("run-1", 0, 2): shard0.to_json().encode("utf-8"),
        shard_progress_key("run-1", 1, 2): shard1.to_json().encode("utf-8"),
    }

    class FakePaginator:
        def paginate(self, **_kwargs):
            return [{"Contents": [{"Key": key} for key in sorted(payloads)]}]

    class FakeBody:
        def __init__(self, payload: bytes) -> None:
            self.payload = payload

        def read(self) -> bytes:
            return self.payload

    class FakeS3Client:
        def get_paginator(self, name):
            assert name == "list_objects_v2"
            return FakePaginator()

        def get_object(self, *, Bucket, Key):
            assert Bucket == R2_BUCKET
            return {"Body": FakeBody(payloads[Key])}

    monkeypatch.setattr(
        "kellblog_audio.distributed_backfill.get_s3_client",
        lambda: FakeS3Client(),
    )

    snapshot = read_backfill_progress("run-1")

    assert snapshot.run_id == "run-1"
    assert snapshot.shard_count == 2
    assert snapshot.assigned_count == 19
    assert snapshot.processed_count == 14
    assert snapshot.counts == {"done": 13, "error": 1, "skipped": 0}
    assert [progress.shard_index for progress in snapshot.shards] == [0, 1]
    assert snapshot.shards[0].complete is False
    assert snapshot.shards[1].complete is True


def test_read_backfill_progress_rejects_missing_run_progress(monkeypatch):
    class FakePaginator:
        def paginate(self, **_kwargs):
            return [{"Contents": []}]

    class FakeS3Client:
        def get_paginator(self, name):
            assert name == "list_objects_v2"
            return FakePaginator()

    monkeypatch.setattr(
        "kellblog_audio.distributed_backfill.get_s3_client",
        lambda: FakeS3Client(),
    )

    with pytest.raises(ValueError, match="no shard progress found"):
        read_backfill_progress("run-1")


def test_read_backfill_manifest_state_reports_found_missing_and_unexpected(monkeypatch):
    keys = [
        "backfill/runs/run-1/manifests/notes.txt",
        "backfill/runs/run-1/manifests/shard-0-of-3.json",
        "backfill/runs/run-1/manifests/shard-1-of-4.json",
        "backfill/runs/run-1/manifests/shard-2-of-3.json",
    ]

    class FakePaginator:
        def paginate(self, **_kwargs):
            return [{"Contents": [{"Key": key} for key in keys]}]

    class FakeS3Client:
        def get_paginator(self, name):
            assert name == "list_objects_v2"
            return FakePaginator()

    monkeypatch.setattr(
        "kellblog_audio.distributed_backfill.get_s3_client",
        lambda: FakeS3Client(),
    )

    snapshot = read_backfill_manifest_state("run-1", 3)

    assert snapshot == ShardManifestSnapshot(
        run_id="run-1",
        shard_count=3,
        found_shards=[0, 2],
        missing_shards=[1],
        unexpected_keys=[
            "backfill/runs/run-1/manifests/notes.txt",
            "backfill/runs/run-1/manifests/shard-1-of-4.json",
        ],
    )
