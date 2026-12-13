"""Expiry watch of the ca_bundle certificate (organization mode). Certificates
are generated in the test (invented names); nothing goes over the network."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from src.org.audit import AuditLog
from src.org.cert_check import CertificateExpiryWatch, check_certificate_expiry, read_bundle

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def make_pem(name: str, not_after: datetime) -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(not_after - timedelta(days=800)).not_valid_after(not_after)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


def events(tmp_path):
    out = []
    for path in sorted((tmp_path / "logs").glob("*.jsonl")):
        out += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [e for e in out if e["event"] == "certificate_expiring"]


def check(tmp_path, pem: bytes, caplog):
    bundle = tmp_path / "bundle.pem"
    bundle.write_bytes(pem)
    audit = AuditLog(tmp_path / "logs")
    with caplog.at_level(logging.WARNING, logger="src.org.cert_check"):
        found = check_certificate_expiry(bundle, audit, now=lambda: NOW)
    return found, events(tmp_path)


def test_far_expiry_is_silent(tmp_path, caplog):
    found, audit = check(tmp_path, make_pem("sl.test", NOW + timedelta(days=60, hours=1)),
                         caplog)
    assert found == [] and audit == [] and caplog.records == []


def test_less_than_60_days_warns_in_log_and_audit(tmp_path, caplog):
    pem = make_pem("sl.test", NOW + timedelta(days=59, hours=23))
    found, audit = check(tmp_path, pem, caplog)
    assert len(found) == 1
    assert len(audit) == 1 and audit[0]["days_left"] == 59
    assert audit[0]["subject"] == "CN=sl.test"
    assert audit[0]["sha256"] == read_bundle(tmp_path / "bundle.pem")[0].sha256
    assert "expires in 59 days" in caplog.text


def test_expired_and_only_the_expiring_one_of_a_bundle(tmp_path, caplog):
    pem = (make_pem("ok.test", NOW + timedelta(days=400))
           + make_pem("old.test", NOW - timedelta(days=2)))
    found, audit = check(tmp_path, pem, caplog)
    assert [c.subject for c in found] == ["CN=old.test"]
    assert audit[0]["days_left"] < 0 and "has EXPIRED" in caplog.text


def test_unreadable_bundle_only_logs(tmp_path, caplog):
    found, audit = check(tmp_path, b"not a certificate", caplog)
    assert found == [] and audit == []
    assert "Cannot read the Service Layer certificate bundle" in caplog.text


def test_watch_checks_at_start_and_repeats(tmp_path):
    bundle = tmp_path / "bundle.pem"
    bundle.write_bytes(make_pem("sl.test", datetime.now(timezone.utc) + timedelta(days=10)))
    watch = CertificateExpiryWatch(bundle, AuditLog(tmp_path / "logs"), interval=0.05)
    watch.start()
    assert len(events(tmp_path)) == 1          # the start-up check is synchronous
    deadline = time.monotonic() + 5
    while len(events(tmp_path)) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    watch.stop()
    assert len(events(tmp_path)) >= 3


def test_self_signed_single_certificate_bundle(tmp_path):
    """A typical Service Layer bundle: a PEM with one self-signed certificate."""
    pem = make_pem("sl-host.test", NOW + timedelta(days=808))
    (tmp_path / "chain.pem").write_bytes(pem)
    [info] = read_bundle(tmp_path / "chain.pem")
    assert info.days_left(NOW) == 808 and len(info.sha256.split(":")) == 32
