"""Feedback hardening: secret scrubbing, clipping and 90-day expiry."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from percona_dk import metrics, shared
from percona_dk.shared import (FEEDBACK_MAX_CHARS, append_feedback,
                               purge_feedback, scrub_secrets)

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def test_scrub_password_assignment():
    assert scrub_secrets("password=hunter2") == "password=[redacted]"


@pytest.mark.parametrize("text, expected", [
    ("passwd: s3cret!", "passwd: [redacted]"),
    ("PWD=abc", "PWD=[redacted]"),
    ("api_key=xyz123 then more", "api_key=[redacted] then more"),
    ("API-KEY: xyz", "API-KEY: [redacted]"),
    ("my token = abc.def", "my token = [redacted]"),
    ('secret: "quoted value"', "secret: [redacted]"),
])
def test_scrub_key_value_variants(text, expected):
    assert scrub_secrets(text) == expected


def test_scrub_uri_userinfo():
    assert scrub_secrets("mysql://root:pw@db:3306") == "mysql://[redacted]@db:3306"


def test_scrub_aws_key_and_bearer():
    out = scrub_secrets("key AKIAABCDEFGHIJKLMNOP and Authorization: Bearer eyJhbGciOi.x.y")
    assert "AKIAABCDEFGHIJKLMNOP" not in out
    assert "eyJhbGciOi" not in out
    assert out.count("[redacted]") == 2


def test_scrub_pem_block():
    pem = ("before\n-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nIBAAK\n"
           "-----END RSA PRIVATE KEY-----\nafter")
    assert scrub_secrets(pem) == "before\n[redacted]\nafter"


def test_scrub_ipv4():
    assert scrub_secrets("node 10.0.12.7 failed") == "node [redacted] failed"


def test_scrub_keeps_doc_text():
    for text in ("set innodb_buffer_pool_size=8G",
                 "Percona Server 8.0.35-27 release notes",
                 "https://docs.percona.com/percona-xtrabackup/8.4/backup-overview.html",
                 "wsrep_sst_method=xtrabackup-v2",
                 "the token bucket algorithm"):
        assert scrub_secrets(text) == text


def test_append_feedback_scrubs_message_and_context(tmp_path):
    f = tmp_path / "feedback.jsonl"
    entry = append_feedback(f, "login with password=hunter2 fails", "product",
                            context="dsn mysql://app:pw@10.1.2.3:3306/db")
    assert "hunter2" not in entry["message"]
    assert "app:pw" not in entry["context"] and "10.1.2.3" not in entry["context"]
    stored = json.loads(f.read_text())
    assert stored == entry


def test_feedback_clipped_to_2000(tmp_path):
    assert FEEDBACK_MAX_CHARS == 2000
    entry = append_feedback(tmp_path / "f.jsonl", "x" * 5000, "other", context="y" * 5000)
    assert len(entry["message"]) == 2000 and len(entry["context"]) == 2000


def _write(f, *ages_days, extra_lines=()):
    lines = [json.dumps({"id": str(i), "timestamp": (NOW - timedelta(days=d)).isoformat()})
             for i, d in enumerate(ages_days)]
    f.write_text("\n".join([*lines, *extra_lines]) + "\n")


def test_purge_feedback_removes_old(tmp_path):
    f = tmp_path / "feedback.jsonl"
    _write(f, 91, 89, 120, 1)
    assert purge_feedback(f, NOW) == 2
    kept = [json.loads(line)["id"] for line in f.read_text().splitlines()]
    assert kept == ["1", "3"]


def test_purge_feedback_keeps_unparseable_lines(tmp_path):
    f = tmp_path / "feedback.jsonl"
    _write(f, 100, extra_lines=["not json", json.dumps({"id": "no-ts"})])
    assert purge_feedback(f, NOW) == 1
    assert f.read_text().splitlines() == ["not json", json.dumps({"id": "no-ts"})]


def test_purge_feedback_missing_file(tmp_path):
    f = tmp_path / "feedback.jsonl"
    assert purge_feedback(f, NOW) == 0
    assert not f.exists()


def test_purge_feedback_nothing_old_leaves_file_untouched(tmp_path):
    f = tmp_path / "feedback.jsonl"
    _write(f, 1, 2)
    before = f.stat().st_mtime_ns
    assert purge_feedback(f, NOW) == 0
    assert f.stat().st_mtime_ns == before


def test_daily_purge_also_purges_feedback(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(metrics, "purge", lambda now: None)
    monkeypatch.setattr(shared, "purge_feedback",
                        lambda path, now, days=90: seen.append(path) or 0)
    monkeypatch.setattr(metrics, "FEEDBACK_FILE", tmp_path / "feedback.jsonl")
    metrics.daily_purge()
    assert seen == [tmp_path / "feedback.jsonl"]
