"""Fail-closed transactional email delivery abstraction for invitations."""

import asyncio
from email.message import EmailMessage
import smtplib
from typing import Optional
import structlog

from app.core.config import settings

logger = structlog.get_logger(__name__)


class EmailDeliveryError(RuntimeError):
    """Raised when email delivery is unconfigured or rejected by the provider."""


class SmtpEmailProvider:
    """SMTP email delivery provider using explicit configuration and TLS."""

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        from_email: Optional[str] = None,
        use_tls: Optional[bool] = None,
    ) -> None:
        self.host = (host if host is not None else settings.SMTP_HOST) or ""
        self.port = int(port if port is not None else settings.SMTP_PORT)
        self.username = (username if username is not None else settings.SMTP_USER) or ""
        self.password = (password if password is not None else settings.SMTP_PASSWORD) or ""
        self.from_email = (from_email if from_email is not None else settings.FROM_EMAIL) or ""
        self.use_tls = settings.SMTP_USE_TLS if use_tls is None else bool(use_tls)

    def validate_configured(self) -> None:
        """Fail closed unless required SMTP delivery settings are present."""
        if not self.host.strip() or not self.from_email.strip():
            raise EmailDeliveryError("Email delivery provider is not configured (missing SMTP_HOST or FROM_EMAIL)")
        if self.username.strip() and not self.password:
            raise EmailDeliveryError("Email delivery provider credentials incomplete (missing SMTP_PASSWORD)")

    def _send_sync(self, msg: EmailMessage) -> None:
        with smtplib.SMTP(self.host.strip(), self.port, timeout=15) as server:
            server.ehlo()
            if self.use_tls:
                server.starttls()
                server.ehlo()
            if self.username.strip():
                server.login(self.username.strip(), self.password)
            refused = server.send_message(msg)
            if refused:
                raise EmailDeliveryError("Email provider refused recipient")

    async def send_invitation_email(
        self,
        recipient_email: str,
        accept_url: str,
        expires_hours: int,
        recipient_name: Optional[str] = None,
    ) -> None:
        """Send a single-use Automio invitation email without logging tokens or URLs."""
        self.validate_configured()

        greeting = f"Hello {recipient_name.strip()}," if recipient_name and recipient_name.strip() else "Hello,"
        msg = EmailMessage()
        msg["Subject"] = "You're invited to join Automio"
        msg["From"] = self.from_email.strip()
        msg["To"] = recipient_email
        msg.set_content(
            f"{greeting}\n\n"
            "You have been invited to create an Automio workspace account.\n"
            f"Use this single-use verification link (valid for {expires_hours} hours) to set your password and activate your account:\n\n"
            f"{accept_url}\n\n"
            "If you did not expect this invitation, you can safely ignore this email.\n"
        )

        try:
            await asyncio.to_thread(self._send_sync, msg)
            logger.info("Invitation email delivered", domain=recipient_email.split("@")[-1])
        except EmailDeliveryError:
            raise
        except Exception as exc:
            logger.error("Invitation email delivery failed", error_type=type(exc).__name__)
            raise EmailDeliveryError(f"Email delivery failed: {type(exc).__name__}") from exc

    async def send_verification_email(
        self,
        recipient_email: str,
        verify_url: str,
        expires_hours: int,
        recipient_name: Optional[str] = None,
    ) -> None:
        """Send a single-use email ownership verification link without logging tokens or URLs."""
        self.validate_configured()

        greeting = f"Hello {recipient_name.strip()}," if recipient_name and recipient_name.strip() else "Hello,"
        msg = EmailMessage()
        msg["Subject"] = "Verify your Automio email address"
        msg["From"] = self.from_email.strip()
        msg["To"] = recipient_email
        msg.set_content(
            f"{greeting}\n\n"
            "Verify your email address to activate your Automio workspace account.\n"
            f"Use this single-use verification link (valid for {expires_hours} hours):\n\n"
            f"{verify_url}\n\n"
            "If you did not request this verification, you can safely ignore this email.\n"
        )

        try:
            await asyncio.to_thread(self._send_sync, msg)
            logger.info("Verification email delivered", domain=recipient_email.split("@")[-1])
        except EmailDeliveryError:
            raise
        except Exception as exc:
            logger.error("Verification email delivery failed", error_type=type(exc).__name__)
            raise EmailDeliveryError(f"Email delivery failed: {type(exc).__name__}") from exc
