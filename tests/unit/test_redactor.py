"""Unit tests for the redactor of the ntfy notifications."""

from __future__ import annotations

from replicate_confluence.notify import Redactor


def test_known_hosts_and_users() -> None:
    """Known hosts (also user@host) become their roles; longer names first."""
    r = Redactor({"dev": "DEV", "dev.example.com": "DEV", "dev-db.example.com": "DEV_DB"}, resolve=False)
    assert r("ssh root@dev.example.com; dev-db.example.com; dev") == "ssh DEV; DEV_DB; DEV"
    assert r("device devel dev-tools") == "device devel dev-tools"  # only whole host names


def test_domain_and_addresses() -> None:
    """Other names in the domains of the known hosts, and all IP addresses, are hidden."""
    r = Redactor({"wiki.corp.example.org": "PROD"}, resolve=False)
    assert r("db7.corp.example.org at 192.168.1.20 or 2001:db8::5.") == "<host> at <address> or <address>."
    assert r("confluence.Tue.sql.gz 10:30:00 h:mm:ss") == "confluence.Tue.sql.gz 10:30:00 h:mm:ss"


def test_resolved_addresses() -> None:
    """The addresses of the known hosts become their roles."""
    r = Redactor({"localhost": "DEV"})
    assert r("connect to 127.0.0.1 failed") == "connect to DEV failed"
