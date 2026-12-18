"""A source that fails must be retried once if asked to wait, and reported if not.

On 2026-12-11 both OpenAlex queries answered 429 Too Many Requests, the run
stayed green, and the issue shipped with no papers. Nothing said so.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml

from dailydive import cli, ingest
from dailydive.models import Source, SourceType

KEY = "OATESTKEY123"
FEED = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>A story</title><link>https://example.invalid/a</link>
<pubDate>Fri, 04 Sep 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""


def _openalex() -> Source:
    return Source(
        id="openalex-test",
        name="OpenAlex",
        url="https://api.openalex.org/works?filter=title.search:coral&mailto=x@example.invalid",
        type=SourceType.OPENALEX,
    )


def _feed() -> Source:
    return Source(id="plain-feed", name="Plain", url="https://example.invalid/feed.xml",
                  type=SourceType.WORDPRESS)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(ingest.time, "sleep", waits.append)
    return waits


def _fetcher(monkeypatch, handler):
    real = ingest.Fetcher

    def fake(*a, **kw):
        return real(client=httpx.Client(transport=httpx.MockTransport(handler)),
                    respect_robots=False)

    monkeypatch.setattr(ingest, "Fetcher", fake)


# ------------------------------------------------------------------ the key

def test_the_openalex_key_is_sent_when_present(monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", KEY)
    fetcher = ingest.Fetcher(client=httpx.Client())
    url = fetcher._authorize(_openalex())
    fetcher.close()
    assert url.endswith(f"&api_key={KEY}")
    assert "api_key" not in _openalex().url


def test_a_missing_openalex_key_degrades_to_a_keyless_request(monkeypatch):
    """Optional, unlike YouTube's: no key should cost a quota, not the section."""
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    fetcher = ingest.Fetcher(client=httpx.Client())
    assert fetcher._authorize(_openalex()) == _openalex().url
    fetcher.close()


def test_the_workflow_passes_the_openalex_key_to_the_build():
    spec = yaml.safe_load(Path(".github/workflows/daily.yml").read_text(encoding="utf-8"))
    build = next(s for s in spec["jobs"]["build"]["steps"] if s.get("id") == "build")
    assert build["env"]["OPENALEX_API_KEY"] == "${{ secrets.OPENALEX_API_KEY }}"


def test_no_openalex_source_carries_a_key_in_config():
    text = Path("sources.toml").read_text(encoding="utf-8")
    assert "api_key=" not in text


# ---------------------------------------------------------------- the retry

def test_a_429_is_retried_once_after_the_wait_it_asks_for(tmp_path, monkeypatch, _no_sleep):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, text=FEED)

    _fetcher(monkeypatch, handler)
    failures: cli.Failures = []
    fetched, _, _ = cli._collect_live([_feed()], tmp_path / "t.sqlite3", 30, failures)
    assert len(calls) == 2
    assert 7.0 in _no_sleep
    assert fetched and not failures


def test_a_long_retry_after_is_not_waited_for(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "3600"})

    _fetcher(monkeypatch, handler)
    failures: cli.Failures = []
    cli._collect_live([_feed()], tmp_path / "t.sqlite3", 30, failures)
    assert len(calls) == 1
    assert failures == [("plain-feed", "HTTP 429 Too Many Requests")]


def test_a_second_429_is_a_failure_not_a_loop(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429)

    _fetcher(monkeypatch, handler)
    failures: cli.Failures = []
    cli._collect_live([_feed()], tmp_path / "t.sqlite3", 30, failures)
    assert len(calls) == 2
    assert [sid for sid, _ in failures] == ["plain-feed"]


def test_a_404_is_not_retried(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(404)

    _fetcher(monkeypatch, handler)
    failures: cli.Failures = []
    cli._collect_live([_feed()], tmp_path / "t.sqlite3", 30, failures)
    assert len(calls) == 1
    assert failures == [("plain-feed", "HTTP 404 Not Found")]


def test_a_failed_keyed_request_never_logs_the_key(tmp_path, monkeypatch, caplog):
    """httpx quotes the request URL in its error, and the request URL carries
    the key. run.log is uploaded as an artifact, where Actions does not mask."""
    monkeypatch.setenv("OPENALEX_API_KEY", KEY)
    _fetcher(monkeypatch, lambda request: httpx.Response(429))
    failures: cli.Failures = []
    caplog.handler.addFilter(cli.RedactSecrets())
    with caplog.at_level("DEBUG"):
        cli._collect_live([_openalex()], tmp_path / "t.sqlite3", 30, failures)
    assert failures
    assert KEY not in caplog.text
    assert KEY not in repr(failures)
    assert "api.openalex.org" in caplog.text, "the un-keyed URL should still be named"


# ---------------------------------------------------------------- the alert

def test_the_report_names_each_failed_source():
    body = cli._report_failed_sources(
        [("openalex-coral", "HTTP 429 Too Many Requests"), ("mail-x", "a | b")],
        datetime(2026, 12, 11, tzinfo=UTC),
    )
    assert "2026-12-11" in body
    assert "| `openalex-coral` | HTTP 429 Too Many Requests |" in body
    assert "a / b" in body, "a pipe in a reason must not break the table"


def test_the_marker_is_written_only_inside_the_publish_gate():
    """A --limit test run that hits a 429 is not news."""
    src = Path("dailydive/cli.py").read_text(encoding="utf-8")
    gate = src.index("if _is_publishing_run(args):\n        # The seen log")
    write = src.index("SOURCES_FAILED_MARKER.write_text(")
    send = src.index("elif args.send:\n        log.warning(\"not sending: a partial run")
    assert gate < write < send


def test_a_stale_marker_is_cleared_before_the_run_writes_its_own():
    src = Path("dailydive/cli.py").read_text(encoding="utf-8")
    assert "(BUILT_MARKER, SEND_FAILED_MARKER, SOURCES_FAILED_MARKER)" in src


def test_the_workflow_opens_an_issue_from_the_marker_without_failing_the_run():
    spec = yaml.safe_load(Path(".github/workflows/daily.yml").read_text(encoding="utf-8"))
    steps = spec["jobs"]["build"]["steps"]
    step = next(s for s in steps if s.get("name") == "Open an issue if sources failed")
    assert "steps.gate.outputs.publish == 'true'" in step["if"]
    assert "--body-file .sources-failed" in step["run"]
    assert "${{" not in step["run"]
    assert "exit 1" not in step["run"], "the issue published; this is a notice, not a failure"


def test_the_marker_is_never_committed():
    assert ".sources-failed" in Path(".gitignore").read_text(encoding="utf-8")


# ------------------------------------------------------------- redaction

def test_secret_values_are_blanked_from_every_log_line(monkeypatch):
    """httpx logs each request URL, keys included. run.log is an artifact of a
    public repository, and Actions masks only the console, not that file."""
    import logging

    monkeypatch.setenv("OPENALEX_API_KEY", KEY)
    monkeypatch.setenv("YOUTUBE_API_KEY", "AIzaYOUTUBEKEY99")
    record = logging.LogRecord(
        "httpx", logging.INFO, __file__, 1, "HTTP Request: GET %s %s",
        (f"https://api.openalex.org/works?api_key={KEY}",
         "https://www.googleapis.com/youtube/v3/x?key=AIzaYOUTUBEKEY99"),
        None,
    )
    assert cli.RedactSecrets().filter(record)
    text = record.getMessage()
    assert KEY not in text and "AIzaYOUTUBEKEY99" not in text
    assert "api_key=***" in text and "key=***" in text


def test_redaction_is_installed_on_the_handlers_main_configures():
    src = Path("dailydive/cli.py").read_text(encoding="utf-8")
    body = src.split("def main(", 1)[1]
    assert body.index("logging.basicConfig(") < body.index("_install_redaction()") \
        < body.index('if args.command == "send"')


def test_every_key_the_workflow_hands_the_build_is_redacted():
    spec = yaml.safe_load(Path(".github/workflows/daily.yml").read_text(encoding="utf-8"))
    build = next(s for s in spec["jobs"]["build"]["steps"] if s.get("id") == "build")
    secrets = {k for k, v in build["env"].items()
               if "secrets." in str(v) and k != "IMAP_USER"}
    assert secrets <= set(cli.SECRET_ENV), secrets - set(cli.SECRET_ENV)
