"""Pre-flight checks: each integration, reported pass/fail without leaking secrets."""
from __future__ import annotations

import imaplib
import smtplib
import ssl

from . import broker, config, db


def run_checks() -> int:
    failures = 0

    def check(name, fn):
        nonlocal failures
        try:
            detail = fn()
            print(f"[ok]   {name}: {detail}")
        except Exception as e:
            failures += 1
            print(f"[FAIL] {name}: {e}")

    check("database", lambda: (db.engine(), db.kv_set("healthcheck", True), "reachable")[-1])
    check("alpaca paper account", lambda: (lambda a: f"status {a['status']}, equity ${float(a['equity']):,.2f}")(broker.account()))
    check("alpaca clock", lambda: (lambda c: f"market {'open' if c['is_open'] else 'closed'}, next open {c['next_open']}")(broker.clock()))
    check("alpaca news", lambda: f"{len(broker.news('2026-12-01T00:00:00Z', limit=5, max_pages=1))} items")

    def claude():
        import anthropic
        r = anthropic.Anthropic().messages.create(model=config.ANTHROPIC_MODEL, max_tokens=50,
                                                  messages=[{"role": "user", "content": "Reply OK"}])
        return f"{r.model} responded"
    check("claude api", claude)

    def smtp():
        with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, context=ssl.create_default_context(), timeout=30) as s:
            s.login(config.SYSTEM_EMAIL, config.SYSTEM_EMAIL_PASSWORD)
        return f"login as {config.SYSTEM_EMAIL} ok"
    check("smtp", smtp)

    def imap():
        with imaplib.IMAP4_SSL(config.IMAP_HOST) as m:
            m.login(config.SYSTEM_EMAIL, config.SYSTEM_EMAIL_PASSWORD)
        return "login ok"
    check("imap", imap)
    return 1 if failures else 0
