"""3.64: мастер создаёт комплекты и правит только свои."""

from __future__ import annotations

import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import AuthUser, get_current_user
from app.db import models as _orm_models  # noqa: F401
from app.db.base import Base
from app.db.models import (
    CatalogProduct,
    Kit,
    KitAuditLog,
    KitBlankStock,
    KitBlanksCondition,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.db.session import get_db
from app.kit_access import kit_creator_user_id, user_can_edit_kit
from app.main import app


@pytest.fixture()
def memory_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, future=True)
    with SessionLocal() as db:
        yield db
    app.dependency_overrides.clear()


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
        yield db

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db] = _override_db
    return TestClient(app, follow_redirects=False)


def _user(db, *, username: str, role: UserRole) -> User:
    u = User(
        username=username,
        display_name=username,
        password_hash="x",
        role=role,
        is_active=True,
    )
    db.add(u)
    db.flush()
    db.add(UserRoleAssignment(user_id=u.id, role=role))
    db.commit()
    db.refresh(u)
    return u


def _seed_catalog(db) -> None:
    db.add(
        CatalogProduct(
            category_name="Заказ",
            subcategory_name="Заготовки поштучно",
            name="Вид A",
            price=100.0,
            meta_json=json.dumps({"kit_key": "KEY_A"}),
            is_active=True,
        )
    )
    db.commit()


def _kit_form(**overrides) -> dict[str, str]:
    data = {
        "sku": "M-KIT-1",
        "title": "Комплект мастера",
        "blank_type_se": "on",
        "blanks_condition": "NEW",
        "stock_price_total": "1000",
        "cost_total": "400",
        "discount_percent": "0",
        "kit_qty_0_KEY_A": "10",
        "pieces_total": "10",
        "stock_remainder_mode": "all",
        "is_active": "on",
    }
    data.update(overrides)
    return data


def _make_kit(db, *, sku: str, creator_id: int | None) -> Kit:
    kit = Kit(
        sku=sku,
        title=f"Kit {sku}",
        blank_type_de=False,
        blank_type_se=True,
        blanks_condition=KitBlanksCondition.NEW,
        pieces_total=10,
        pieces_available=10,
        stock_price_total=1000.0,
        cost_total=400.0,
        discount_percent=0,
        composition_json=json.dumps([{"key": "KEY_A", "qty": 10}], ensure_ascii=False),
        created_at=datetime(2026, 1, 1),
        created_by_user_id=creator_id,
        is_active=True,
        is_in_stock=True,
    )
    db.add(kit)
    db.flush()
    db.add(KitBlankStock(kit_id=kit.id, kit_key="KEY_A", qty=10))
    db.commit()
    db.refresh(kit)
    return kit


def test_master_creates_kit(memory_db):
    db = memory_db
    _seed_catalog(db)
    master = _user(db, username="m_create", role=UserRole.MASTER)
    client = _client_for(db, master)
    res = client.get("/kits/new")
    assert res.status_code == 200
    res = client.post("/kits/new", data=_kit_form())
    assert res.status_code == 303
    assert res.headers["location"].startswith("/kits/")
    kit = db.scalar(select(Kit).where(Kit.sku == "M-KIT-1"))
    assert kit is not None
    assert int(kit.created_by_user_id or 0) == int(master.id)
    assert int(kit.pieces_available or 0) == 10
    blank_ok = db.scalar(
        select(KitBlankStock).where(KitBlankStock.kit_id == kit.id, KitBlankStock.kit_key == "KEY_A")
    )
    assert blank_ok is not None
    assert int(blank_ok.qty or 0) == 10


def test_master_edits_own_kit_200(memory_db):
    db = memory_db
    _seed_catalog(db)
    master = _user(db, username="m_own", role=UserRole.MASTER)
    kit = _make_kit(db, sku="OWN-1", creator_id=master.id)
    client = _client_for(db, master)
    res = client.get(f"/kits/{kit.id}/edit")
    assert res.status_code == 200
    detail = client.get(f"/kits/{kit.id}")
    assert detail.status_code == 200
    assert f'/kits/{kit.id}/edit' in detail.text
    assert "Редактировать" in detail.text
    res = client.post(
        f"/kits/{kit.id}/edit",
        data=_kit_form(sku="OWN-1", title="Свой обновлённый", kit_qty_0_KEY_A="10"),
    )
    assert res.status_code == 303, res.text[:500] if res.status_code == 400 else res.headers
    db.refresh(kit)
    assert kit.title == "Свой обновлённый"


def test_master_edits_foreign_kit_403(memory_db):
    db = memory_db
    master = _user(db, username="m1", role=UserRole.MASTER)
    other = _user(db, username="m2", role=UserRole.MASTER)
    kit = _make_kit(db, sku="OTHER-1", creator_id=other.id)
    client = _client_for(db, master)
    assert client.get(f"/kits/{kit.id}/edit").status_code == 403
    assert (
        client.post(
            f"/kits/{kit.id}/edit",
            data=_kit_form(sku="OTHER-1", title="hack"),
        ).status_code
        == 403
    )
    detail = client.get(f"/kits/{kit.id}")
    assert detail.status_code == 200
    assert f'href="/kits/{kit.id}/edit"' not in detail.text
    assert ">Редактировать<" not in detail.text


def test_master_delete_and_archive_403(memory_db):
    db = memory_db
    master = _user(db, username="m_del", role=UserRole.MASTER)
    kit = _make_kit(db, sku="DEL-1", creator_id=master.id)
    client = _client_for(db, master)
    assert client.post(f"/kits/{kit.id}/delete").status_code == 403
    assert client.post(f"/kits/{kit.id}/toggle-active").status_code == 403


def test_admin_can_edit_any_and_delete(memory_db):
    db = memory_db
    _seed_catalog(db)
    master = _user(db, username="m_a", role=UserRole.MASTER)
    admin = _user(db, username="adm", role=UserRole.ADMIN_SUPER)
    kit = _make_kit(db, sku="ADM-1", creator_id=master.id)
    client = _client_for(db, admin)
    assert client.get("/kits/new").status_code == 200
    assert client.get(f"/kits/{kit.id}/edit").status_code == 200
    res = client.post(
        f"/kits/{kit.id}/edit",
        data=_kit_form(sku="ADM-1", title="Админ правил", kit_qty_0_KEY_A="10"),
    )
    assert res.status_code == 303
    db.refresh(kit)
    assert kit.title == "Админ правил"
    res = client.post(f"/kits/{kit.id}/toggle-active")
    assert res.status_code == 303
    db.refresh(kit)
    assert kit.is_active is False


def test_creator_from_audit_when_field_empty(memory_db):
    db = memory_db
    master = _user(db, username="m_aud", role=UserRole.MASTER)
    kit = _make_kit(db, sku="AUD-1", creator_id=None)
    db.add(
        KitAuditLog(
            kit_id=kit.id,
            changed_at=datetime(2026, 1, 2),
            changed_by_user_id=master.id,
            field_name="title",
            old_value=None,
            new_value="x",
        )
    )
    db.commit()
    assert kit_creator_user_id(db, kit) == int(master.id)
    assert user_can_edit_kit(db, _auth(master), kit) is True
    other = _user(db, username="m_other", role=UserRole.MASTER)
    assert user_can_edit_kit(db, _auth(other), kit) is False
