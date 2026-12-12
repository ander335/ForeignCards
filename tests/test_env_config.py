# Regression tests for environment variable parsing with trailing newlines and URL masking.

import pytest
from db.db_utils import get_database_url, mask_db_url


def test_get_database_url_strips_trailing_crlf_and_normalizes_scheme(monkeypatch):
    monkeypatch.setenv("FOREIGN_CARDS_DB_URL", "postgres://user:pass@host/neondb?sslmode=require&channel_binding=require\r\n")
    assert get_database_url() == "postgresql://user:pass@host/neondb?sslmode=require&channel_binding=require"


@pytest.mark.parametrize("bad_val", ["", "   \r\n"])
def test_get_database_url_rejects_empty_or_whitespace(monkeypatch, bad_val):
    monkeypatch.setenv("FOREIGN_CARDS_DB_URL", bad_val)
    with pytest.raises(ValueError):
        get_database_url()


def test_mask_db_url_redacts_password():
    masked = mask_db_url("postgresql://owner:s3cr3t@ep-test.aws.neon.tech/neondb?sslmode=require")
    assert "s3cr3t" not in masked
    assert "owner:***@" in masked
