"""The query-embedding wait on a live call: longer on the dev deploy, unchanged everywhere else."""

import pytest

from app.config import Settings


def _settings(**kwargs) -> Settings:
    return Settings(_env_file=None, take_call_token_secret="x" * 40, exotel_webhook_token="real-token", **kwargs)


@pytest.mark.parametrize("environment, expected", [("dev", 2.0), ("development", 2.0), ("production", 1.0), ("test", 1.0)])
def test_only_dev_waits_two_seconds(environment, expected):
    assert _settings(environment=environment).kb_embedding_timeout_seconds == expected


def test_an_explicit_value_wins_on_dev():
    assert _settings(environment="dev", kb_embedding_timeout_seconds=0.5).kb_embedding_timeout_seconds == 0.5
