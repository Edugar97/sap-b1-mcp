"""Expiry watch of the Service Layer certificate ([service_layer] ca_bundle).

At start-up and then once a day while the service runs, every certificate in
the bundle is checked. One that expires in fewer than ``WARN_DAYS`` days (or
has already expired) is reported as a warning in the server log and as a
``certificate_expiring`` event in the audit trail. Only the bundle file is
read: nothing is sent over the network.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from cryptography import x509
from cryptography.hazmat.primitives import hashes

from src.org.audit import AuditLog

log = logging.getLogger(__name__)

WARN_DAYS = 60
CHECK_INTERVAL_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class CertificateInfo:
    subject: str
    not_after: datetime          # UTC
    sha256: str                  # AA:BB:... fingerprint

    def days_left(self, now: datetime) -> int:
        return (self.not_after - now).days


def read_bundle(path: str | Path) -> list[CertificateInfo]:
    """Every certificate of a PEM bundle (raises OSError / ValueError)."""
    certs = x509.load_pem_x509_certificates(Path(path).read_bytes())
    return [CertificateInfo(
        subject=c.subject.rfc4514_string(),
        not_after=c.not_valid_after_utc,
        sha256=c.fingerprint(hashes.SHA256()).hex(":").upper(),
    ) for c in certs]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def check_certificate_expiry(path: str | Path, audit: AuditLog, *, warn_days: int = WARN_DAYS,
                             now: Callable[[], datetime] = _utc_now) -> list[CertificateInfo]:
    """Warn (log + audit) about certificates of ``path`` that expire in fewer
    than ``warn_days`` days. Returns those certificates."""
    try:
        certs = read_bundle(path)
    except (OSError, ValueError) as exc:
        log.warning("Cannot read the Service Layer certificate bundle %s (%s)",
                    path, type(exc).__name__)
        return []
    moment = now()
    expiring = [c for c in certs if c.days_left(moment) < warn_days]
    for cert in expiring:
        days = cert.days_left(moment)
        state = "has EXPIRED" if days < 0 else f"expires in {days} days"
        log.warning("Service Layer certificate %s %s (%s UTC, SHA-256 %s). Renew it and "
                    "update ca_bundle.", cert.subject, state,
                    cert.not_after.isoformat(timespec="seconds"), cert.sha256)
        audit.write("certificate_expiring", subject=cert.subject, sha256=cert.sha256,
                    not_after=cert.not_after.isoformat(timespec="seconds"),
                    days_left=days, ca_bundle=str(path))
    return expiring


class CertificateExpiryWatch:
    """Runs the check now and then every ``interval`` seconds in a daemon thread."""

    def __init__(self, path: str | Path, audit: AuditLog, *,
                 interval: float = CHECK_INTERVAL_SECONDS, warn_days: int = WARN_DAYS) -> None:
        self.path, self.audit = path, audit
        self.interval, self.warn_days = interval, warn_days
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        check_certificate_expiry(self.path, self.audit, warn_days=self.warn_days)
        self._thread = threading.Thread(target=self._loop, name="cert-expiry-watch",
                                        daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            check_certificate_expiry(self.path, self.audit, warn_days=self.warn_days)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
