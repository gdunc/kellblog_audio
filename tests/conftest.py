import boto3
import pytest


@pytest.fixture(autouse=True)
def _no_real_r2(monkeypatch):
    """Tests must never reach R2, even on a machine whose .env holds credentials."""

    def refuse(*_args, **_kwargs):
        raise RuntimeError("tests must fake the S3 client")

    monkeypatch.setattr(boto3, "client", refuse)
    monkeypatch.delenv("SLACK_WEBHOOK_URL_KELLBLOG", raising=False)
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
