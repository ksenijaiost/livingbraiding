"""3.69: итоговая сумма сальдо сотрудников на странице фондов."""

from __future__ import annotations

from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import AuthUser, get_current_user
from app.db import models as _orm_models  # noqa: F401
from app.db.base import Base
from app.db.models import (
    PayrollFundEntryKind,
    PayrollFundSide,
    PayrollFundSourceKind,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.db.session import get_db
from app.help_docs import clear_help_cache
from app.main import app
from app.payroll_fund import append_ledger


def _memory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _auth(user: User) -> AuthUser:
    return AuthUser(
        id=int(user.id),
        username=user.username,
        display_name=user.display_name or user.username,
        role=user.role,
        roles=(user.role,),
        master_level=user.master_level,
    )


def _client_for(db, user: User) -> TestClient:
    auth = _auth(user)

    def _override_user():
        return auth

    def _override_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _clear() -> None:
    app.dependency_overrides.clear()


def _user(db, username: str, role: UserRole) -> User:
    u = User(username=username, password_hash="x", display_name=username, role=role, is_active=True)
    db.add(u)
    db.flush()
    db.add(UserRoleAssignment(user_id=u.id, role=role))
    return u


def _accrue(db, user: User, amount: float) -> None:
    append_ledger(
        db,
        entry_kind=PayrollFundEntryKind.ACCRUAL,
        side=PayrollFundSide.MASTER,
        user_id=int(user.id),
        amount=amount,
        source_kind=PayrollFundSourceKind.VISIT,
        source_id=1,
        created_by_user_id=int(user.id),
        effective_at=datetime(2026, 8, 1),
    )


def test_payroll_fund_shows_masters_balance_total_for_several_employees() -> None:
    db = _memory()
    super_u = _user(db, "super69", UserRole.ADMIN_SUPER)
    m1 = _user(db, "m69a", UserRole.MASTER)
    m2 = _user(db, "m69b", UserRole.MASTER)
    m1.display_name = "Анна"
    m2.display_name = "Борис"
    db.flush()
    _accrue(db, m1, 100.50)
    _accrue(db, m2, 200.25)
    db.commit()
    client = _client_for(db, super_u)
    try:
        r = client.get("/admin/payroll-fund")
        assert r.status_code == 200
        assert "Сальдо сотрудников" in r.text
        assert "Всего: 300.75 руб." in r.text
        assert "100.50" in r.text
        assert "200.25" in r.text
    finally:
        _clear()


def test_payroll_fund_masters_balance_total_zero_when_all_balances_zero() -> None:
    db = _memory()
    super_u = _user(db, "super69z", UserRole.ADMIN_SUPER)
    _user(db, "m69z1", UserRole.MASTER)
    _user(db, "m69z2", UserRole.MASTER)
    db.commit()
    client = _client_for(db, super_u)
    try:
        r = client.get("/admin/payroll-fund")
        assert r.status_code == 200
        assert "Всего: 0.00 руб." in r.text
    finally:
        _clear()


def test_payroll_fund_help_mentions_masters_total() -> None:
    clear_help_cache()
    db = _memory()
    super_u = _user(db, "super69h", UserRole.ADMIN_SUPER)
    db.commit()
    client = _client_for(db, super_u)
    try:
        r = client.get("/admin/payroll-fund")
        assert r.status_code == 200
        assert "Всего" in r.text
        assert "сумма сальдо всех сотрудников" in r.text
    finally:
        _clear()
