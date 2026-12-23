import os, pytest
from scripts import seed_leo_hotels_demo as s
URL="postgresql+asyncpg://postgres.clmnxkrtktnkzpmjiesw:pw@aws-0-x.pooler.supabase.com:5432/postgres"
def test_refused_by_default(monkeypatch):
    monkeypatch.delenv("SEED_ALLOWED_DB_MARKERS", raising=False)
    with pytest.raises(s.RefusedDatabase): s.check_database_is_dev(URL)
def test_allowed_when_named(monkeypatch):
    monkeypatch.setenv("SEED_ALLOWED_DB_MARKERS","clmnxkrtktnkzpmjiesw")
    assert "pw" not in s.check_database_is_dev(URL)
def test_neon_always_refused(monkeypatch):
    monkeypatch.setenv("SEED_ALLOWED_DB_MARKERS","neon")
    with pytest.raises(s.RefusedDatabase): s.check_database_is_dev("postgresql+asyncpg://u:p@ep-x.neon.tech/db")
