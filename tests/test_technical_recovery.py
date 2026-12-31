"""Browser read-recovery samples are counted, never turned into admin incidents on their own.

Mailbox recovery tests were removed with email intake (2026-12-31)."""
import pytest
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from app.agents import technical_worker, diagnostics
from app.agents.models import TechnicalIssue
from app.events.models import Notification
from app.models import Organization
from conftest import owner_engine, login, company


@pytest.fixture
def org(client):
    login(client); company(client)
    with Session(owner_engine) as db: return db.scalar(select(Organization.id).where(Organization.slug == 'acme'))


def notices():
    with Session(owner_engine) as db:
        return db.scalar(select(func.count()).select_from(Notification).where(Notification.kind.like('technical.%')))


def test_successful_browser_recovery_is_a_sample_not_an_admin_incident(org, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', '')
    diagnostics.record('WEB', 'READ_RECOVERED', org)
    technical_worker.cycle(force=True)
    with Session(owner_engine) as db:
        assert db.scalar(select(func.count()).select_from(TechnicalIssue).where(TechnicalIssue.kind == 'RUNTIME_ERROR')) == 0
    assert notices() == 0


def test_successful_read_sample_cannot_hide_exhausted_or_api_failures(org, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', '')
    diagnostics.record('WEB', 'READ_RECOVERED', org)
    diagnostics.record('WEB', 'READ_RECOVERY_FAILED', org)
    diagnostics.record('API', 'HTTP_5XX', org)
    technical_worker.cycle(force=True); technical_worker.cycle(force=True)
    with Session(owner_engine) as db:
        rows = list(db.scalars(select(TechnicalIssue).where(TechnicalIssue.kind == 'RUNTIME_ERROR')))
        assert len(rows) == 2 and all(row.status == 'NEEDS_ADMIN' and row.diagnosis for row in rows)
    assert notices() == 2
