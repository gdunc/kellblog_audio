"""Regeneration runs end to end against an in-memory R2: plan, shard, promote, roll back."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import wave
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

from kellblog_audio import config, podcast, promote, qa
from kellblog_audio import distributed_backfill as db
from kellblog_audio import publish as publish_mod
from kellblog_audio import synthesize as synth
from kellblog_audio.catalog import Catalog
from kellblog_audio.chunk_store import SynthesisPaused
from kellblog_audio.config import VOICE_PROFILE

RUN = "20260101T000000Z-1"


class FakeR2:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.writes: list[str] = []
        self.fail_copy_to: str | None = None

    def _store(self, key: str, body: bytes) -> None:
        self.objects[key] = body
        self.writes.append(key)

    def _read(self, key: str) -> bytes:
        if key not in self.objects:
            raise RuntimeError("NoSuchKey")
        return self.objects[key]

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self._read(Key))}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self._store(Key, bytes(Body))
        return {"ETag": f'"{hashlib.md5(Body).hexdigest()}"'}

    def head_object(self, Bucket, Key):
        body = self._read(Key)
        return {"ContentLength": len(body), "ETag": f'"{hashlib.md5(body).hexdigest()}"'}

    def upload_file(self, filename, bucket, key, ExtraArgs=None):
        with open(filename, "rb") as fh:
            self._store(key, fh.read())

    def download_file(self, bucket, key, filename):
        body = self._read(key)
        with open(filename, "wb") as fh:
            fh.write(body)

    def copy_object(self, Bucket, CopySource, Key, **_kwargs):
        if Key == self.fail_copy_to:
            raise RuntimeError("connection reset")
        self._store(Key, self._read(CopySource["Key"]))

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)
        self.writes.append(f"delete {Key}")

    def list_objects_v2(self, Bucket, Prefix):
        return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)]}

    def get_paginator(self, _name):
        return SimpleNamespace(paginate=lambda Bucket, Prefix: [self.list_objects_v2(Bucket, Prefix)])


@pytest.fixture
def env(tmp_path, monkeypatch):
    r2 = FakeR2()
    qa_dir = tmp_path / "output" / "transcribe" / "qa"
    qa_dir.mkdir(parents=True)
    audio_dir = tmp_path / "output" / "audio"
    settings = SimpleNamespace(root=tmp_path, ensure_dirs=lambda: None, skip_slugs=frozenset())

    for module in (publish_mod, db, synth):
        monkeypatch.setattr(module, "get_s3_client", lambda: r2)
    for module in (publish_mod, config):
        monkeypatch.setattr(module, "QA_TRANSCRIPTS_DIR", qa_dir)
    read_report, report_passed = qa.read_qa_report, qa.qa_report_passed
    monkeypatch.setattr(
        podcast, "read_qa_report", lambda slug, **kw: read_report(slug, **kw | {"output_dir": qa_dir})
    )
    monkeypatch.setattr(
        publish_mod,
        "qa_report_passed",
        lambda slug, **kw: report_passed(slug, **kw | {"output_dir": qa_dir}),
    )
    review = tmp_path / "index.html"
    review.write_text("<html></html>")
    monkeypatch.setattr(publish_mod, "write_review_page", lambda *_a, **_kw: review)
    monkeypatch.setattr(publish_mod, "FEEDS_DIR", tmp_path / "feeds")
    monkeypatch.setattr(publish_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(synth, "get_settings", lambda: settings)
    monkeypatch.setattr(synth, "get_provider", lambda _name=None: SimpleNamespace(name="fake"))
    monkeypatch.setattr(db, "ingest_all", lambda catalog: catalog)

    # The live podcast: three old-voice episodes.
    live = Catalog(tmp_path / "live.sqlite")
    live.init_schema()
    for slug, year, words in (("alpha", 2025, 50), ("beta", 2026, 10), ("old", 2010, 5)):
        _add_post(live, slug, year, words)
        r2.objects[f"audio/{year}/{slug}.mp3"] = f"original {slug}".encode()
        live.update_post(
            slug,
            audio_status="done",
            audio_bytes=len(f"original {slug}"),
            duration_sec=100,
            released_at="2025-05-05T00:00:00Z",
            feed_published_at="2025-06-06T00:00:00Z",
        )
    publish_mod.backup_catalog(live, key="backup/catalog-2025-12-31.sqlite")
    for slug in ("alpha", "beta", "old"):
        (qa_dir / f"{slug}.qa.json").write_text(json.dumps({"passed": True, "reason": "old"}))
    publish_mod.backup_qa_reports(key="backup/qa-reports-2025-12-31.zip")
    r2.objects["feed.xml"] = podcast.build_feed(live, require_qa=True).encode()
    r2.writes.clear()

    rendered: list[str] = []
    behaviour: dict[str, object] = {}

    def fake_synthesize_post(catalog, slug, *_args, **kwargs):
        rendered.append(slug)
        action = behaviour.get(slug)
        if callable(action):
            action(kwargs)
        post = catalog.get(slug)
        out = audio_dir / str(post.year) / f"{slug}.mp3"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(f"new voice {slug}".encode())
        report = {
            "passed": True,
            "reason": "ok",
            "chunk_retries": 2,
            "voice_profile": VOICE_PROFILE,
            "audio_bytes": out.stat().st_size,
            "audio_sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
        }
        (qa_dir / f"{slug}.qa.json").write_text(json.dumps(report))
        catalog.update_post(
            slug,
            audio_path=str(out.relative_to(tmp_path)),
            audio_bytes=out.stat().st_size,
            audio_status="done",
            duration_sec=120,
            voice_profile=VOICE_PROFILE,
        )
        return out

    monkeypatch.setattr(synth, "synthesize_post", fake_synthesize_post)
    return SimpleNamespace(
        r2=r2, tmp=tmp_path, live=live, qa_dir=qa_dir, rendered=rendered, behaviour=behaviour
    )


def _add_post(catalog: Catalog, slug: str, year: int, words: int) -> None:
    catalog.upsert_sitemap_entry(slug, f"https://example.com/{slug}", None)
    catalog.update_post(
        slug,
        title=slug.title(),
        published_at=f"{year}-01-01T00:00:00Z",
        year=year,
        text="word " * words,
        word_count=words,
        content_hash=f"hash-{slug}",
        ingest_status="done",
    )


def _plan(env, **kwargs):
    kwargs.setdefault("shard_count", 2)
    kwargs.setdefault("years", "2025-2026")
    return db.create_run_plan(Catalog(env.tmp / "baseline.sqlite"), RUN, **kwargs)


def _run_shards(env, plan) -> None:
    for index in range(plan.shard_count):
        catalog = Catalog(env.tmp / f"shard-{index}.sqlite")
        assert publish_mod.restore_catalog(catalog, key=db.baseline_catalog_key(RUN))
        assert synth.synthesize_shard(catalog, RUN, index)


def _catalog_in(env, key: str) -> Catalog:
    catalog = Catalog(env.tmp / f"read-{hashlib.md5(key.encode()).hexdigest()}.sqlite")
    assert publish_mod.restore_catalog(catalog, key=key)
    return catalog


def _latest_catalog(env) -> Catalog:
    keys = sorted(k for k in env.r2.objects if k.startswith("backup/catalog-"))
    return _catalog_in(env, keys[-1])


def _guids(env) -> set[str]:
    return {item.findtext("guid") for item in ET.fromstring(env.r2.objects["feed.xml"]).iter("item")}


def _finalize(env, **kwargs):
    return promote.finalize_run(RUN, log=lambda _msg: None, **kwargs)


def test_balance_shards_is_longest_first_and_drops_empty_shards():
    assert db.balance_shards({"a": 10, "b": 6, "c": 5, "d": 1}, 2) == [["a", "d"], ["b", "c"]]
    assert db.balance_shards({"a": 3}, 38) == [["a"]]


def test_parse_years():
    assert db.parse_years("2025-2026") == {2025, 2026}
    assert db.parse_years("2009, 2011") == {2009, 2011}
    assert db.parse_years("") is None
    with pytest.raises(ValueError):
        db.parse_years("2026-2025")


def test_worklist_is_old_voice_posts_in_range_and_plan_is_persisted(env):
    plan = _plan(env)

    assert sorted(plan.posts) == ["alpha", "beta"]
    assert db.load_run_plan(RUN) == plan
    assert all(k.startswith(f"backfill/runs/{RUN}/") for k in env.r2.writes)
    # The baseline never changes worklist statuses.
    baseline = _catalog_in(env, db.baseline_catalog_key(RUN))
    assert baseline.get("alpha").audio_status == "done"


def test_plan_aborts_without_a_live_catalog(env):
    for key in [k for k in env.r2.objects if k.startswith("backup/catalog-")]:
        del env.r2.objects[key]

    with pytest.raises(RuntimeError, match="no live catalog"):
        _plan(env)

    assert env.r2.writes == []


def test_shards_stage_under_the_run_prefix_only_and_unpublished_finalize_writes_no_live_keys(env):
    plan = _plan(env)
    _run_shards(env, plan)

    summary = _finalize(env, publish=False)

    assert all(k.removeprefix("delete ").startswith(f"backfill/runs/{RUN}/") for k in env.r2.writes)
    assert env.r2.objects["audio/2025/alpha.mp3"] == b"original alpha"
    assert [(r["slug"], r["status"], r["retries"]) for r in summary["episodes"]] == [
        ("alpha", "staged", 2),
        ("beta", "staged", 2),
    ]
    assert f"backfill/runs/{RUN}/reports/summary.json" in env.r2.objects


def test_publish_archives_first_then_updates_only_this_runs_rows(env):
    plan = _plan(env)
    _run_shards(env, plan)
    guids_before = _guids(env)
    env.r2.writes.clear()

    _finalize(env, publish=True)

    writes = env.r2.writes
    assert writes.index("archive/voice-v1/2025/alpha.mp3") < writes.index("audio/2025/alpha.mp3")
    assert writes.index("audio/2025/alpha.mp3") < writes.index("feed.xml")
    assert env.r2.objects["archive/voice-v1/2025/alpha.mp3"] == b"original alpha"
    assert env.r2.objects["audio/2025/alpha.mp3"] == b"new voice alpha"
    assert env.r2.objects["audio/2010/old.mp3"] == b"original old"
    assert _guids(env) == guids_before

    catalog = _latest_catalog(env)
    alpha, old = catalog.get("alpha"), catalog.get("old")
    assert (alpha.voice_profile, alpha.duration_sec, alpha.backfill_run_id) == (
        VOICE_PROFILE,
        120,
        RUN,
    )
    assert alpha.audio_bytes == len(b"new voice alpha")
    assert alpha.released_at == "2025-05-05T00:00:00Z"
    assert alpha.feed_published_at == "2025-06-06T00:00:00Z"
    assert (old.voice_profile, old.duration_sec) == (None, 100)
    assert not [k for k in env.r2.objects if k.startswith(f"backfill/runs/{RUN}/audio/")]

    env.r2.writes.clear()
    _finalize(env, publish=True)  # a repeat only cleans up
    assert all(w.startswith("delete backfill/runs/") for w in env.r2.writes)


def test_retry_after_partial_failure_keeps_the_original_archive(env):
    plan = _plan(env)
    _run_shards(env, plan)
    env.r2.fail_copy_to = "audio/2026/beta.mp3"
    with pytest.raises(RuntimeError, match="connection reset"):
        _finalize(env, publish=True)
    assert env.r2.objects["audio/2025/alpha.mp3"] == b"new voice alpha"
    snapshot = env.r2.objects[f"backfill/runs/{RUN}/catalog/pre-promotion.sqlite"]

    env.r2.fail_copy_to = None
    _finalize(env, publish=True)

    assert env.r2.objects["archive/voice-v1/2025/alpha.mp3"] == b"original alpha"
    assert env.r2.objects["audio/2026/beta.mp3"] == b"new voice beta"
    assert env.r2.objects[f"backfill/runs/{RUN}/catalog/pre-promotion.sqlite"] == snapshot


def test_dry_runs_write_nothing(env):
    plan = _plan(env)
    _run_shards(env, plan)
    env.r2.writes.clear()
    _finalize(env, dry_run=True)
    assert env.r2.writes == []

    _finalize(env, publish=True)
    env.r2.writes.clear()
    result = promote.rollback_run(RUN, dry_run=True, log=lambda _msg: None)
    assert result["restored"] == ["alpha", "beta"]
    assert env.r2.writes == []


def test_rollback_restores_audio_and_only_this_runs_rows(env):
    plan = _plan(env)
    _run_shards(env, plan)
    _finalize(env, publish=True)
    guids = _guids(env)
    nightly = _latest_catalog(env)
    nightly.update_post("old", duration_sec=777)  # a change made after promotion
    publish_mod.backup_catalog(nightly)

    promote.rollback_run(RUN, log=lambda _msg: None)

    assert env.r2.objects["audio/2025/alpha.mp3"] == b"original alpha"
    catalog = _latest_catalog(env)
    assert catalog.get("alpha").voice_profile is None
    assert catalog.get("alpha").duration_sec == 100
    assert catalog.get("alpha").audio_bytes == len(b"original alpha")
    assert catalog.get("old").duration_sec == 777
    assert _guids(env) == guids
    with pytest.raises(RuntimeError, match="rolled back"):
        _finalize(env, publish=True)


def test_changed_text_is_not_promoted(env):
    plan = _plan(env)
    _run_shards(env, plan)
    live = _latest_catalog(env)
    live.update_post("alpha", content_hash="edited")
    publish_mod.backup_catalog(live, key="backup/catalog-2026-01-02.sqlite")

    summary = _finalize(env, publish=True)

    assert env.r2.objects["audio/2025/alpha.mp3"] == b"original alpha"
    assert "text changed" in summary["episodes"][0]["status"]
    assert env.r2.objects["audio/2026/beta.mp3"] == b"new voice beta"


def test_errored_episode_keeps_old_audio_and_row(env):
    def boom(_kwargs):
        raise RuntimeError("model crashed")

    env.behaviour["alpha"] = boom
    plan = _plan(env)
    _run_shards(env, plan)

    summary = _finalize(env, publish=True)

    assert env.rendered.count("alpha") == synth.EPISODE_ATTEMPTS
    assert summary["episodes"][0]["status"] == "error"
    assert env.r2.objects["audio/2025/alpha.mp3"] == b"original alpha"
    assert _latest_catalog(env).get("alpha").voice_profile is None


def test_publish_refuses_to_drop_an_episode(env):
    plan = _plan(env)
    _run_shards(env, plan)
    live = _latest_catalog(env)
    live.update_post("old", audio_status="pending")  # would fall out of the feed
    publish_mod.backup_catalog(live, key="backup/catalog-2026-01-02.sqlite")
    env.r2.writes.clear()

    with pytest.raises(RuntimeError, match="would drop episodes"):
        _finalize(env, publish=True)

    assert env.r2.writes == []


def test_stale_or_foreign_manifests_cannot_leak_into_finalize(env, monkeypatch):
    """Regression: manifests committed in the checkout (another run, 24 shards) were
    merged along with the downloaded ones: "manifest run_id mismatch for
    artifacts/manifests/shard-0-of-24.json"."""
    plan = _plan(env)
    _run_shards(env, plan)
    stale = env.tmp / "artifacts" / "manifests" / "shard-0-of-24.json"
    stale.parent.mkdir(parents=True)
    stale.write_text(json.dumps({"run_id": "20260723T094431Z-qa-reruns", "items": []}))
    env.r2.objects[f"backfill/runs/{RUN}/manifests/shard-0-of-24.json"] = stale.read_bytes()
    monkeypatch.chdir(env.tmp)

    assert _finalize(env, publish=False)["complete"] is True

    key = db.manifest_key(RUN, 0, plan.shard_count)
    foreign = json.loads(env.r2.objects[key]) | {"run_id": "other"}
    env.r2.objects[key] = json.dumps(foreign).encode()
    with pytest.raises(ValueError, match="run_id mismatch"):
        _finalize(env, publish=True)


def test_missing_staged_audio_blocks_promotion(env):
    plan = _plan(env)
    _run_shards(env, plan)
    del env.r2.objects[f"backfill/runs/{RUN}/audio/2025/alpha.mp3"]

    with pytest.raises(RuntimeError, match="staged audio missing"):
        _finalize(env, publish=True)


def test_pause_keeps_shard_incomplete_and_resume_finishes_it(env):
    attempts = []

    def pause_once(kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            kwargs["chunk_store"].on_put()  # a chunk was saved before time ran out
            raise SynthesisPaused("time")

    env.behaviour["alpha"] = pause_once
    plan = _plan(env, shard_count=1)
    catalog = Catalog(env.tmp / "shard.sqlite")
    publish_mod.restore_catalog(catalog, key=db.baseline_catalog_key(RUN))

    assert synth.synthesize_shard(catalog, RUN, 0) is False
    assert catalog.get("alpha").audio_status == "done"  # untouched, not marked as error
    assert _finalize(env, publish=True)["complete"] is False
    assert db.stalled_shards(RUN) == []
    decision = db.plan_backfill_auto_restart(run_id=RUN, shard_count=plan.shard_count)
    assert decision.should_dispatch

    assert synth.synthesize_shard(catalog, RUN, 0) is True
    assert _finalize(env, publish=False)["complete"] is True


def test_auto_restart_stops_when_nothing_advanced(env):
    def pause(_kwargs):
        raise SynthesisPaused("time")

    env.behaviour["alpha"] = pause
    _plan(env, shard_count=1)
    catalog = Catalog(env.tmp / "shard.sqlite")
    publish_mod.restore_catalog(catalog, key=db.baseline_catalog_key(RUN))
    synth.synthesize_shard(catalog, RUN, 0)

    decision = db.plan_backfill_auto_restart(
        run_id=RUN, shard_count=1, stalled_shards=db.stalled_shards(RUN)
    )

    assert not decision.should_dispatch
    assert "no progress" in decision.reason


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
@pytest.mark.parametrize("codec", ["pcm_s16le", "pcm_f32le"])
def test_chunk_store_round_trips_wav_through_flac(tmp_path, codec):
    r2 = FakeR2()
    source, restored = tmp_path / "in.wav", tmp_path / "out.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.2",
         "-ar", "24000", "-c:a", codec, str(source)],
        check=True, capture_output=True,
    )
    saved = []
    store = db.R2ChunkStore(r2, "chunks/x/", on_put=lambda: saved.append(1))

    assert store.get("k", restored) is False
    store.put("k", source)
    assert store.get("k", restored) is True

    assert saved == [1]
    assert db._ffprobe_codec(restored) == codec
    if codec == "pcm_s16le":
        with wave.open(str(source)) as a, wave.open(str(restored)) as b:
            assert a.readframes(a.getnframes()) == b.readframes(b.getnframes())
    stats, loaded = tmp_path / "s.json", tmp_path / "loaded.json"
    stats.write_text('{"attempts": 2}')
    store.put("k-stats", stats)
    assert store.get("k-stats", loaded) is True
    assert loaded.read_text() == '{"attempts": 2}'
    assert saved == [1]  # only audio counts as progress

    store.clear()
    assert r2.objects == {}


def test_publish_does_not_upload_a_leftover_older_render(env):
    catalog = Catalog(env.tmp / "leftover.sqlite")
    catalog.init_schema()
    _add_post(catalog, "alpha", 2025, 5)
    local = env.tmp / "output" / "audio" / "2025" / "alpha.mp3"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"old render")
    catalog.update_post(
        "alpha", audio_status="done", audio_path="output/audio/2025/alpha.mp3", audio_bytes=999
    )

    publish_mod._upload_done_audio(catalog, env.r2, settings=SimpleNamespace(root=env.tmp))

    assert env.r2.writes == []
