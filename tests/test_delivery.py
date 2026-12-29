"""Tests for Markdown + JSON archiving, 7-day memory, and email delivery providers."""

from __future__ import annotations

import smtplib
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest

from executive_briefing.delivery.archive import MarkdownArchiver, iso_week_slug
from executive_briefing.delivery.email import (
    DeliveryError,
    DryRunEmailSender,
    ResendEmailSender,
    SMTPEmailSender,
)
from executive_briefing.models import DailyBriefing, SourceRunStat


def test_markdown_archiver_saves_md_and_json_and_loads_recent(tmp_path: Path) -> None:
    archiver = MarkdownArchiver(archive_dir=tmp_path / "archive")
    briefing = DailyBriefing(edition_date=date(2026, 12, 20), headline="Edição anterior")
    first = archiver.save(date(2026, 12, 20), "# First edition\n", briefing=briefing)
    assert first.exists()
    assert (tmp_path / "archive" / "2026-12-20.json").exists()

    # Write one old edition (outside 7 days) and one malformed JSON file
    old = DailyBriefing(edition_date=date(2026, 12, 1), headline="Muito antiga")
    archiver.save(date(2026, 12, 1), "# Old\n", briefing=old)
    (tmp_path / "archive" / "2026-12-21.json").write_text("{broken json", encoding="utf-8")

    recent = archiver.load_recent_briefings(before_date=date(2026, 12, 22), days=7)
    assert [item.edition_date for item in recent] == [date(2026, 12, 20)]

    second = archiver.save(date(2026, 12, 20), "# Updated edition\n")
    assert second == first
    assert second.read_text(encoding="utf-8") == "# Updated edition\n"


def test_markdown_archiver_updates_source_metrics_idempotently(tmp_path: Path) -> None:
    import json

    archiver = MarkdownArchiver(archive_dir=tmp_path / "archive")
    initial_stats = [
        SourceRunStat(
            source_id="bcb-noticias",
            source_name="Banco Central do Brasil",
            tier=1,
            status="error",
            fetched_count=0,
            selected_topic_count=0,
            selected_radar_count=0,
        )
    ]
    metrics_path = archiver.update_source_metrics(date(2026, 12, 23), initial_stats)
    assert metrics_path.exists()

    # Re-run on the same edition_date replaces that day's snapshot without double-counting.
    updated_stats = [
        SourceRunStat(
            source_id="bcb-noticias",
            source_name="Banco Central do Brasil",
            tier=1,
            status="ok",
            fetched_count=4,
            selected_topic_count=1,
            selected_radar_count=1,
        )
    ]
    archiver.update_source_metrics(date(2026, 12, 23), updated_stats)

    data = json.loads(metrics_path.read_text(encoding="utf-8"))
    bcb = data["sources"]["bcb-noticias"]
    assert bcb["runs"] == 1
    assert bcb["errors"] == 0
    assert bcb["total_fetched"] == 4
    assert bcb["total_selected_topics"] == 1
    assert bcb["total_selected_radar"] == 1
    assert bcb["signal_rate"] == 0.5
    assert bcb["daily_history"]["2026-12-23"]["fetched"] == 4


def test_markdown_archiver_computes_edition_number_idempotently(tmp_path: Path) -> None:
    archiver = MarkdownArchiver(archive_dir=tmp_path / "archive")
    assert archiver.compute_edition_number(date(2026, 12, 22)) == 1
    archiver.save(
        date(2026, 12, 22),
        "# Ed 1\n",
        briefing=DailyBriefing(edition_date=date(2026, 12, 22), headline="Ed 1"),
    )
    assert archiver.compute_edition_number(date(2026, 12, 22)) == 1
    assert archiver.compute_edition_number(date(2026, 12, 23)) == 2


def test_markdown_archiver_weekly_save_numbering_and_daily_loader(tmp_path: Path) -> None:
    archiver = MarkdownArchiver(archive_dir=tmp_path / "archive")
    assert iso_week_slug(date(2026, 12, 27)) == "2026-W52"
    assert archiver.compute_weekly_edition_number(date(2026, 12, 27)) == 1

    # Save daily editions inside and outside the 7-day window.
    archiver.save(
        date(2026, 12, 15),
        "# Old\n",
        briefing=DailyBriefing(edition_date=date(2026, 12, 15), headline="Antiga"),
    )
    archiver.save(
        date(2026, 12, 24),
        "# Day 1\n",
        briefing=DailyBriefing(edition_date=date(2026, 12, 24), headline="Quinta"),
    )
    archiver.save(
        date(2026, 12, 25),
        "# Day 2\n",
        briefing=DailyBriefing(edition_date=date(2026, 12, 25), headline="Sexta"),
    )
    dailies = archiver.load_daily_briefings_for_week(date(2026, 12, 27), days=7)
    assert [d.edition_date for d in dailies] == [date(2026, 12, 24), date(2026, 12, 25)]

    weekly_briefing = DailyBriefing(
        edition_type="weekly",
        edition_date=date(2026, 12, 27),
        week_start=date(2026, 12, 21),
        week_end=date(2026, 12, 27),
        headline="Balanço da semana",
    )
    md_path = archiver.save_weekly(date(2026, 12, 27), "# Weekly\n", briefing=weekly_briefing)
    assert md_path == tmp_path / "archive" / "weekly" / "2026-W52.md"
    assert (tmp_path / "archive" / "weekly" / "2026-W52.json").exists()
    assert archiver.compute_weekly_edition_number(date(2026, 12, 27)) == 1
    assert archiver.compute_weekly_edition_number(date(2027, 1, 3)) == 2


def test_dry_run_email_sender(tmp_path: Path) -> None:
    preview_path = tmp_path / "out" / "preview.html"
    sender = DryRunEmailSender(preview_path=preview_path)
    result = sender.send(
        subject="Test Subject",
        html_body="<h1>Hello</h1>",
        text_body="Hello",
        to_address="exec@example.com",
        from_address="bot@example.com",
    )
    assert result.provider == "dry_run"
    assert result.delivered is False
    assert result.preview_path == preview_path
    assert preview_path.read_text(encoding="utf-8") == "<h1>Hello</h1>"


def test_resend_email_sender_success_and_errors() -> None:
    with pytest.raises(DeliveryError):
        ResendEmailSender(api_key="")

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer resend-secret"
        return httpx.Response(200, json={"id": "msg_123"})

    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as client:
        sender = ResendEmailSender(api_key="resend-secret", client=client)
        result = sender.send(
            subject="Daily",
            html_body="<p>Hi</p>",
            text_body="Hi",
            to_address="to@example.com",
            from_address="from@example.com",
        )
    assert result.delivered is True
    assert result.message_id == "msg_123"

    def err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Forbidden")

    with httpx.Client(transport=httpx.MockTransport(err_handler)) as client:
        with pytest.raises(DeliveryError):
            ResendEmailSender(api_key="resend-secret", client=client).send(
                subject="Daily",
                html_body="<p>Hi</p>",
                text_body="Hi",
                to_address="to@example.com",
                from_address="from@example.com",
            )


def test_resend_email_sender_retries_transient_503_and_does_not_retry_400() -> None:
    transient_calls = 0

    def transient_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal transient_calls
        transient_calls += 1
        if transient_calls == 1:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, json={"id": "msg_retry_ok"})

    with httpx.Client(transport=httpx.MockTransport(transient_handler)) as client:
        result = ResendEmailSender(api_key="k", client=client).send(
            subject="Daily",
            html_body="<p>Hi</p>",
            text_body="Hi",
            to_address="to@example.com",
            from_address="from@example.com",
        )
    assert transient_calls == 2
    assert result.delivered is True
    assert result.message_id == "msg_retry_ok"

    bad_req_calls = 0

    def bad_req_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal bad_req_calls
        bad_req_calls += 1
        return httpx.Response(400, text="Bad Request")

    with httpx.Client(transport=httpx.MockTransport(bad_req_handler)) as client:
        with pytest.raises(DeliveryError):
            ResendEmailSender(api_key="k", client=client).send(
                subject="Daily",
                html_body="<p>Hi</p>",
                text_body="Hi",
                to_address="to@example.com",
                from_address="from@example.com",
            )
    assert bad_req_calls == 1


def test_smtp_email_sender_multipart_tls_and_error() -> None:
    with pytest.raises(DeliveryError):
        SMTPEmailSender(host="")

    events: list[str] = []
    sent_messages: list[EmailMessage] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            events.append(f"connect:{host}:{port}:{int(timeout)}")

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *args: object) -> None:
            events.append("close")

        def ehlo(self) -> None:
            events.append("ehlo")

        def starttls(self) -> None:
            events.append("starttls")

        def login(self, username: str, password: str) -> None:
            events.append(f"login:{username}:{bool(password)}")

        def send_message(self, message: EmailMessage) -> None:
            sent_messages.append(message)
            events.append("send")

    sender = SMTPEmailSender(
        host="smtp.example.com",
        port=587,
        username="user@example.com",
        password="pw",
        use_tls=True,
        smtp_factory=FakeSMTP,
    )
    result = sender.send(
        subject="Briefing",
        html_body="<p>HTML</p>",
        text_body="Plain",
        to_address="exec@example.com",
        from_address="bot@example.com",
    )
    assert result.delivered is True
    assert result.provider == "smtp"
    assert "starttls" in events
    assert "login:user@example.com:True" in events
    assert len(sent_messages) == 1
    assert sent_messages[0].is_multipart()

    class FailingSMTP(FakeSMTP):
        def send_message(self, message: EmailMessage) -> None:
            del message
            raise smtplib.SMTPException("relay denied")

    def failing_factory(host: str, port: int, timeout: float) -> Any:
        return FailingSMTP(host, port, timeout)

    failing_sender = SMTPEmailSender(
        host="smtp.example.com",
        use_tls=False,
        smtp_factory=failing_factory,
    )
    with pytest.raises(DeliveryError):
        failing_sender.send(
            subject="Briefing",
            html_body="<p>HTML</p>",
            text_body="Plain",
            to_address="exec@example.com",
            from_address="bot@example.com",
        )
