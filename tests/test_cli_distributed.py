from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from kellblog_audio import cli


runner = CliRunner()


def test_restore_catalog_uses_uninitialized_catalog_then_inits_schema(monkeypatch):
    calls: list[object] = []

    class FakeCatalog:
        path = Path("/tmp/catalog.sqlite")

        def init_schema(self) -> None:
            calls.append("init_schema")

    fake_catalog = FakeCatalog()

    monkeypatch.setattr(
        cli,
        "_catalog",
        lambda: (_ for _ in ()).throw(AssertionError("_catalog should not be used")),
    )
    monkeypatch.setattr(
        cli,
        "_catalog_uninitialized",
        lambda: calls.append("_catalog_uninitialized") or fake_catalog,
    )
    monkeypatch.setattr(
        cli,
        "restore_catalog",
        lambda catalog, key=None: calls.append((catalog, key)) or True,
    )

    result = runner.invoke(cli.app, ["restore-catalog", "--run-id", "run-1", "--kind", "baseline"])

    assert result.exit_code == 0
    assert calls == [
        "_catalog_uninitialized",
        (fake_catalog, "backfill/runs/run-1/baseline/catalog.sqlite"),
        "init_schema",
    ]


def test_backup_catalog_accepts_explicit_or_run_scoped_keys(monkeypatch):
    fake_catalog = object()
    calls: list[tuple[object, str | None]] = []

    monkeypatch.setattr(cli, "_catalog", lambda: fake_catalog)
    monkeypatch.setattr(
        cli,
        "backup_catalog",
        lambda catalog, key=None: calls.append((catalog, key)) or (key or "backup/default.sqlite"),
    )

    explicit = runner.invoke(cli.app, ["backup-catalog", "--key", "custom/catalog.sqlite"])
    run_scoped = runner.invoke(
        cli.app,
        ["backup-catalog", "--run-id", "run-1", "--kind", "final"],
    )

    assert explicit.exit_code == 0
    assert run_scoped.exit_code == 0
    assert calls == [
        (fake_catalog, "custom/catalog.sqlite"),
        (fake_catalog, "backfill/runs/run-1/catalog/final.sqlite"),
    ]


@pytest.mark.parametrize(
    ("args", "expected_key"),
    [
        (["--key", "custom/catalog.sqlite"], "custom/catalog.sqlite"),
        (["--run-id", "run-1", "--kind", "final"], "backfill/runs/run-1/catalog/final.sqlite"),
    ],
)
def test_backup_catalog_key_resolution_examples(args, expected_key, monkeypatch):
    fake_catalog = object()
    calls: list[tuple[object, str | None]] = []

    monkeypatch.setattr(cli, "_catalog", lambda: fake_catalog)
    monkeypatch.setattr(
        cli,
        "backup_catalog",
        lambda catalog, key=None: calls.append((catalog, key)) or (key or "backup/default.sqlite"),
    )

    result = runner.invoke(cli.app, ["backup-catalog", *args])

    assert result.exit_code == 0
    assert calls == [(fake_catalog, expected_key)]


def test_progress_backfill_command_uses_helper(monkeypatch):
    snapshot = SimpleNamespace(
        run_id="run-1",
        shard_count=2,
        assigned_count=19,
        processed_count=14,
        counts={"done": 13, "error": 1, "skipped": 0},
        shards=[
            SimpleNamespace(
                shard_index=0,
                shard_count=2,
                processed_count=5,
                assigned_count=10,
                counts={"done": 4, "error": 1, "skipped": 0},
                last_slug="alpha",
                complete=False,
            )
        ],
    )
    calls: list[str] = []

    monkeypatch.setattr(cli, "read_backfill_progress", lambda run_id: calls.append(run_id) or snapshot)

    result = runner.invoke(cli.app, ["progress-backfill", "--run-id", "run-1"])

    assert result.exit_code == 0
    assert calls == ["run-1"]
    assert "run-1" in result.output
    assert "13 done / 1 errors / 0 skipped" in result.output
    assert "0/2" in result.output
    assert "5/10" in result.output


def test_progress_backfill_command_surfaces_empty_progress(monkeypatch):
    monkeypatch.setattr(
        cli,
        "read_backfill_progress",
        lambda _run_id: (_ for _ in ()).throw(ValueError("no shard progress found for run_id: run-1")),
    )

    result = runner.invoke(cli.app, ["progress-backfill", "--run-id", "run-1"])

    assert result.exit_code != 0
    assert isinstance(result.exception, ValueError)
    assert "no shard progress found" in str(result.exception)
