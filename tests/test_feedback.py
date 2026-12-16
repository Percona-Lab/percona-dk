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


# ---------------------------------------------------------------------------
# Review follow-ups: real-world key names, hostile input, file safety
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, secret", [
    ("access_token=abc123", "abc123"),
    ("DB_PASSWORD=hunter2", "hunter2"),
    ("client_secret: xyz789", "xyz789"),
    ("aws_secret_access_key=wJalrXUtnFEMI", "wJalrXUtnFEMI"),
    ("MYSQL_PWD=foo", "foo"),
    ("secret_key=abc", "abc"),
    ('{"password": "hunter2"}', "hunter2"),
    ('{"token":"abc999"}', "abc999"),
    ("Authorization: Basic dXNlcjpwdw==", "dXNlcjpwdw=="),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAK", "MIIEowIBAAK"),
])
def test_scrub_real_world_secrets(text, secret):
    out = scrub_secrets(text)
    assert secret not in out and "[redacted]" in out


def test_scrub_json_keeps_structure():
    assert scrub_secrets('{"password": "hunter2", "user": "app"}') == \
        '{"password": [redacted], "user": "app"}'


def test_scrub_does_not_cross_lines():
    assert scrub_secrets("password:\nnext line") == "password:\nnext line"


def test_scrub_keeps_bearer_in_prose():
    assert scrub_secrets("the Bearer of bad news") == "the Bearer of bad news"


@pytest.mark.parametrize("hostile", [
    "a." * 50000,
    "-----BEGIN A-----" * 6000,
    "a_" * 50000,
    "x://" * 25000,
])
def test_append_feedback_is_fast_on_hostile_input(tmp_path, hostile):
    import time
    start = time.perf_counter()
    append_feedback(tmp_path / "f.jsonl", hostile, "other", context=hostile)
    assert time.perf_counter() - start < 0.5


def test_tool_name_scrubbed_and_clipped(tmp_path):
    entry = append_feedback(tmp_path / "f.jsonl", "m", "other",
                            tool_name="token=abc " + "t" * 500)
    assert "abc" not in entry["tool_name"] and len(entry["tool_name"]) <= 100


def test_concurrent_append_and_purge_lose_nothing(tmp_path):
    import threading
    f = tmp_path / "feedback.jsonl"
    _write(f, *([200] * 50))

    def appender():
        for _ in range(100):
            append_feedback(f, "new", "other")

    threads = [threading.Thread(target=appender) for _ in range(3)]
    for t in threads:
        t.start()
    removed = sum(purge_feedback(f, datetime.now(timezone.utc)) for _ in range(20))
    for t in threads:
        t.join()
    removed += purge_feedback(f, datetime.now(timezone.utc))
    assert removed == 50
    assert len(f.read_text().splitlines()) == 300


def test_purge_keeps_file_mode_and_undecodable_bytes(tmp_path):
    f = tmp_path / "feedback.jsonl"
    old = json.dumps({"id": "old", "timestamp": (NOW - timedelta(days=100)).isoformat()})
    f.write_bytes(old.encode() + b"\n\xff\xfe raw\n")
    f.chmod(0o600)
    assert purge_feedback(f, NOW) == 1
    assert f.read_bytes() == b"\xff\xfe raw\n"
    assert f.stat().st_mode & 0o777 == 0o600


def test_purge_handles_unicode_line_separators(tmp_path):
    f = tmp_path / "feedback.jsonl"
    append_feedback(f, "a b c\x85d", "other")
    later = datetime.now(timezone.utc) + timedelta(days=200)
    assert purge_feedback(f, later) == 1
    assert f.read_text() == ""


@pytest.mark.parametrize("text", [
    "validate_password.policy=MEDIUM",
    "password_lifetime=0",
    "default_password_lifetime = 0",
    "max_tokens=100",
    "token_bucket=10",
    "tokenizer: simple",
    "secret_manager: vault",
    "Basic authentication is used",
    "the Basic configuration here",
])
def test_scrub_keeps_config_and_prose(text):
    assert scrub_secrets(text) == text
