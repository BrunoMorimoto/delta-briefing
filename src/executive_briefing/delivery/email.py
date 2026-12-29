"""Email delivery providers (dry-run preview, Resend API, and SMTP)."""

from __future__ import annotations

import logging
import smtplib
import time
from collections.abc import Callable
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel

from executive_briefing.config import Settings

logger = logging.getLogger(__name__)


class DeliveryError(RuntimeError):
    """Raised when an email delivery backend fails or is misconfigured."""


class DeliveryResult(BaseModel):
    """Outcome metadata for an email delivery attempt."""

    provider: str
    recipient: str
    subject: str
    delivered: bool
    message_id: str | None = None
    preview_path: Path | None = None


class EmailSender(Protocol):
    """Protocol implemented by all email delivery backends."""

    def send(
        self,
        *,
        subject: str,
        html_body: str,
        text_body: str,
        to_address: str,
        from_address: str,
    ) -> DeliveryResult:
        """Deliver a multipart email message."""
        ...


class DryRunEmailSender:
    """Writes the rendered HTML email to a local preview file without sending."""

    def __init__(self, preview_path: Path = Path("archive/latest_preview.html")) -> None:
        self._preview_path = preview_path

    def send(
        self,
        *,
        subject: str,
        html_body: str,
        text_body: str,
        to_address: str,
        from_address: str,
    ) -> DeliveryResult:
        del text_body, from_address
        self._preview_path.parent.mkdir(parents=True, exist_ok=True)
        self._preview_path.write_text(html_body, encoding="utf-8")
        logger.info("Dry-run email preview saved to %s", self._preview_path)
        return DeliveryResult(
            provider="dry_run",
            recipient=to_address,
            subject=subject,
            delivered=False,
            preview_path=self._preview_path,
        )


_RESEND_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_RESEND_BACKOFF_SECONDS = (1.0, 3.0)


class ResendEmailSender:
    """Transactional email sender backed by the Resend HTTP API."""

    URL = "https://api.resend.com/emails"

    def __init__(
        self,
        api_key: str,
        client: httpx.Client | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        if not api_key:
            raise DeliveryError("RESEND_API_KEY is required when EMAIL_PROVIDER=resend.")
        self._api_key = api_key
        self._client = client
        self._timeout_seconds = timeout_seconds

    def send(
        self,
        *,
        subject: str,
        html_body: str,
        text_body: str,
        to_address: str,
        from_address: str,
    ) -> DeliveryResult:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "from": from_address,
            "to": [to_address],
            "subject": subject,
            "html": html_body,
            "text": text_body,
        }
        def _post_with_retry(client: httpx.Client, *, sleep_enabled: bool) -> dict[str, Any]:
            max_attempts = len(_RESEND_BACKOFF_SECONDS) + 1
            for attempt in range(max_attempts):
                try:
                    response = client.post(self.URL, headers=headers, json=payload)
                    if (
                        response.status_code in _RESEND_RETRYABLE_STATUS_CODES
                        and attempt < max_attempts - 1
                    ):
                        delay = _RESEND_BACKOFF_SECONDS[attempt]
                        logger.warning(
                            "Resend API returned HTTP %d (attempt %d/%d); retrying in %.1fs",
                            response.status_code,
                            attempt + 1,
                            max_attempts,
                            delay,
                        )
                        if sleep_enabled:
                            time.sleep(delay)
                        continue
                    response.raise_for_status()
                    parsed = response.json()
                    return parsed if isinstance(parsed, dict) else {}
                except (httpx.TimeoutException, httpx.ConnectError) as exc:
                    if attempt < max_attempts - 1:
                        delay = _RESEND_BACKOFF_SECONDS[attempt]
                        logger.warning(
                            "Resend API network error (%s, attempt %d/%d); retrying in %.1fs",
                            type(exc).__name__,
                            attempt + 1,
                            max_attempts,
                            delay,
                        )
                        if sleep_enabled:
                            time.sleep(delay)
                        continue
                    raise DeliveryError(f"Resend API request failed: {exc}") from exc
                except (httpx.HTTPError, ValueError) as exc:
                    raise DeliveryError(f"Resend API request failed: {exc}") from exc
            raise DeliveryError("Resend API request failed after retries.")

        if self._client is not None:
            data = _post_with_retry(self._client, sleep_enabled=False)
        else:
            with httpx.Client(timeout=self._timeout_seconds) as temp_client:
                data = _post_with_retry(temp_client, sleep_enabled=True)

        message_id: str | None = None
        if isinstance(data, dict) and data.get("id") is not None:
            message_id = str(data["id"])

        logger.info("Email delivered via Resend to %s (id=%s)", to_address, message_id)
        return DeliveryResult(
            provider="resend",
            recipient=to_address,
            subject=subject,
            delivered=True,
            message_id=message_id,
        )


class SMTPEmailSender:
    """Multipart email sender using standard library SMTP."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 587,
        username: str = "",
        password: str = "",
        use_tls: bool = True,
        timeout_seconds: float = 30.0,
        smtp_factory: Callable[[str, int, float], Any] | None = None,
    ) -> None:
        if not host:
            raise DeliveryError("SMTP_HOST is required when EMAIL_PROVIDER=smtp.")
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._use_tls = use_tls
        self._timeout_seconds = timeout_seconds
        self._smtp_factory = smtp_factory

    def send(
        self,
        *,
        subject: str,
        html_body: str,
        text_body: str,
        to_address: str,
        from_address: str,
    ) -> DeliveryResult:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = from_address
        message["To"] = to_address
        message.set_content(text_body, subtype="plain", charset="utf-8")
        message.add_alternative(html_body, subtype="html", charset="utf-8")

        try:
            if self._smtp_factory is not None:
                smtp_cm = self._smtp_factory(self._host, self._port, self._timeout_seconds)
            else:
                smtp_cm = smtplib.SMTP(self._host, self._port, timeout=self._timeout_seconds)
            with smtp_cm as server:
                if self._use_tls:
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                if self._username:
                    server.login(self._username, self._password)
                server.send_message(message)
        except (smtplib.SMTPException, OSError) as exc:
            raise DeliveryError(f"SMTP delivery failed: {exc}") from exc

        logger.info("Email delivered via SMTP (%s:%s) to %s", self._host, self._port, to_address)
        return DeliveryResult(
            provider="smtp",
            recipient=to_address,
            subject=subject,
            delivered=True,
        )


def create_email_sender(
    settings: Settings,
    preview_path: Path = Path("archive/latest_preview.html"),
) -> EmailSender:
    """Instantiate the configured email delivery backend."""
    provider = settings.email_provider
    if provider == "dry_run":
        return DryRunEmailSender(preview_path=preview_path)
    if provider == "resend":
        return ResendEmailSender(api_key=settings.resend_api_key.get_secret_value())
    if provider == "smtp":
        return SMTPEmailSender(
            host=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_username,
            password=settings.smtp_password.get_secret_value(),
            use_tls=settings.smtp_use_tls,
        )
    raise DeliveryError(f"Unsupported email provider: {provider}")
