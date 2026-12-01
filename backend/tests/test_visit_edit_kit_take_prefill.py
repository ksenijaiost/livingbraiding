"""3.63: на edit колонка «Списать» заполнена; пустой/0/новое число при сохранении."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from unittest.mock import patch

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
    Client,
    Kit,
    KitBlankStock,
    MixSource,
    PayrollPeriod,
    Service,
    ServiceCategory,
    ServiceSubcategory,
    User,
    UserRole,
    UserRoleAssignment,
    Visit,
    VisitClientType,
    VisitKitUsage,
    VisitMastersScope,
    VisitService,
)
from app.db.session import get_db
from app.kit_blank_stock_core import blank_stock_qty_map
from app.kit_inlay_visit import StockKitLineInput
from app.main import app
from app.visit_form_prefill import visit_to_form_prefill
from app.visit_multi_service import (
    MultiServiceVisitInput,
    VisitHeaderInput,
    VisitServiceLineInput,
    save_visit_with_services,
    update_visit_with_services,
)


@pytest.fixture()
def memory_db(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, future=True)
    monkeypatch.setenv("LB_MEDIA_ROOT", str(tmp_path / "media"))
    with SessionLocal() as db:
        yield db
    app.dependency_overrides.clear()


def _seed(db, *, qty_a: int = 20):
    master = User(
        username="take63",
        password_hash="x",
        display_name="Master",
        role=UserRole.ADMIN_SUPER,
        is_active=True,
    )
    db.add(master)
    db.flush()
    db.add(UserRoleAssignment(user_id=master.id, role=UserRole.MASTER))
    db.add(UserRoleAssignment(user_id=master.id, role=UserRole.ADMIN_SUPER))
    db.add(
        PayrollPeriod(
            date_from=datetime(2020, 1, 1),
            date_to=datetime(2030, 12, 31, 23, 59, 59),
            closed_at=None,
        )
    )
    cat = ServiceCategory(name="Вся голова", is_active=True)
    db.add(cat)
    db.flush()
    sub = ServiceSubcategory(category_id=cat.id, name="Плетение", is_active=True, show_kit_section=True)
    db.add(sub)
    db.flush()
    svc = Service(subcategory_id=sub.id, name="Наращивание", is_active=True)
    db.add(svc)
    client = Client(name="Клиент", phone="+79990003344", is_confirmed=True)
    db.add(client)
    db.add(
        CatalogProduct(
            is_active=True,
            category_name="Заказ",
            subcategory_name="Заготовки поштучно",
            name="Вид A",
            price=100.0,
            meta_json=json.dumps({"kit_key": "KEY_A"}),
        )
    )
    kit = Kit(
        sku="KIT-TAKE",
        title="Комплект take",
        pieces_total=qty_a,
        pieces_available=qty_a,
        stock_price_total=float(qty_a * 100),
        discount_percent=0,
        cost_total=1000.0,
        composition_json=json.dumps(
            [{"key": "KEY_A", "condition": "NEW", "by_staff": {"1": qty_a}}],
            ensure_ascii=False,
        ),
        created_at=datetime(2026, 1, 1),
        is_in_stock=True,
        is_active=True,
    )
    db.add(kit)
    db.flush()
    db.add(KitBlankStock(kit_id=kit.id, kit_key="KEY_A", qty=qty_a))
    db.commit()
    return master, int(svc.id), int(client.id), kit


def _header(client_id: int, master_id: int) -> VisitHeaderInput:
    return VisitHeaderInput(
        client_mode="existing",
        existing_client_id=client_id,
        draft_name="",
        draft_phone="",
        draft_telegram="",
        draft_vk="",
        draft_instagram="",
        draft_other_contact="",
        client_type=VisitClientType.RETURNING,
        performed_date=date(2026, 8, 4),
        duration_minutes=60,
        masters_scope=VisitMastersScope.VISIT,
        same_master_shares_all_services=False,
        visit_master_allocations=[(master_id, 100)],
    )


def _line(service_id: int, kit_id: int, usage_by_key: dict[str, int], *, visit_service_id=None):
    blanks = sum(int(v) for v in usage_by_key.values())
    return VisitServiceLineInput(
        service_id=service_id,
        amount_from_client=5000,
        client_discount_percent=0,
        kanekalon_grams=0,
        kudri_grams=0,
        mix_source=MixSource.NO_MIX,
        mix_complexity=None,
        mix_bonus_master_id=None,
        amortization_level=None,
        kit_kind="STOCK",
        stock_kit_lines=[
            StockKitLineInput(
                kit_id=kit_id,
                use_entire=False,
                blanks_used=blanks,
                usage_by_key=usage_by_key,
            )
        ],
        visit_service_id=visit_service_id,
    )


def _save(db, master, cid, sid, kit_id, usage_by_key):
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        with patch("app.staff_assignment_notifications.notify_visit_staff_assigned_on_create"):
            return save_visit_with_services(
                db,
                master.id,
                MultiServiceVisitInput(
                    header=_header(cid, master.id),
                    lines=[_line(sid, kit_id, usage_by_key)],
                ),
                photos=("/media/x.png", None, None),
            )


def test_edit_prefill_breakdown_filled(memory_db):
    db = memory_db
    master, sid, cid, kit = _seed(db, qty_a=20)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 5})
    fp, *_ = visit_to_form_prefill(db, db.get(Visit, visit.id), for_edit=True)
    lines = json.loads(fp["stock_kit_lines_json"])
    assert lines[0]["breakdown"]["KEY_A"] == 5


def test_edit_prefill_synthesizes_breakdown_when_usage_json_empty(memory_db):
    db = memory_db
    master, sid, cid, kit = _seed(db, qty_a=20)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 7})
    u = db.scalar(select(VisitKitUsage).where(VisitKitUsage.visit_id == visit.id))
    assert u is not None
    u.usage_breakdown_json = None
    vs = db.scalar(select(VisitService).where(VisitService.visit_id == visit.id))
    details = json.loads(vs.details_json or "{}")
    kit_block = details.get("kit") or {}
    stocks = kit_block.get("from_stocks") or []
    if stocks:
        stocks[0]["usage_by_key"] = None
        kit_block["from_stocks"] = stocks
        if kit_block.get("from_stock"):
            kit_block["from_stock"]["usage_by_key"] = None
        details["kit"] = kit_block
        vs.details_json = json.dumps(details, ensure_ascii=False)
    db.commit()
    visit = db.get(Visit, visit.id)
    fp, *_ = visit_to_form_prefill(db, visit, for_edit=True)
    lines = json.loads(fp["stock_kit_lines_json"])
    assert lines[0]["breakdown"]["KEY_A"] == 7


def test_edit_get_html_breakdown_in_hidden_and_parseable(memory_db):
    db = memory_db
    master, sid, cid, kit = _seed(db, qty_a=20)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 5})

    def _auth():
        return AuthUser(
            id=master.id,
            username=master.username,
            display_name=master.display_name or "",
            role=UserRole.ADMIN_SUPER,
            roles=(UserRole.ADMIN_SUPER, UserRole.MASTER),
            master_level=master.master_level,
        )

    def _db():
        yield db

    app.dependency_overrides[get_current_user] = _auth
    app.dependency_overrides[get_db] = _db
    client = TestClient(app, follow_redirects=False)
    res = client.get(f"/visits/{visit.id}/edit")
    assert res.status_code == 200
    # single-quoted value with real JSON quotes (not broken value="{")
    m = re.search(r'class="vsk-breakdown"[^>]*value=\'(\{.*?\})\'', res.text)
    assert m, res.text[res.text.find("vsk-breakdown") : res.text.find("vsk-breakdown") + 200]
    bd = json.loads(m.group(1))
    assert bd.get("KEY_A") == 5
    assert "own_used" in res.text or "уже списан" in res.text


def test_edit_noop_keeps_usages_and_stock(memory_db):
    db = memory_db
    master, sid, cid, kit = _seed(db, qty_a=20)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 5})
    stock_before = dict(blank_stock_qty_map(db, kit.id))
    vs = db.scalar(select(VisitService).where(VisitService.visit_id == visit.id))
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(
            db,
            visit.id,
            master.id,
            MultiServiceVisitInput(
                header=_header(cid, master.id),
                lines=[_line(sid, kit.id, {"KEY_A": 5}, visit_service_id=int(vs.id))],
            ),
        )
    assert dict(blank_stock_qty_map(db, kit.id)) == stock_before
    u = db.scalar(select(VisitKitUsage).where(VisitKitUsage.visit_id == visit.id))
    assert u is not None
    assert int(u.pieces_used or 0) == 5
    assert json.loads(u.usage_breakdown_json or "{}").get("KEY_A") == 5


def test_edit_explicit_zero_returns_all_to_stock(memory_db):
    db = memory_db
    master, sid, cid, kit = _seed(db, qty_a=20)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 5})
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 15
    vs = db.scalar(select(VisitService).where(VisitService.visit_id == visit.id))
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(
            db,
            visit.id,
            master.id,
            MultiServiceVisitInput(
                header=_header(cid, master.id),
                lines=[_line(sid, kit.id, {"KEY_A": 0}, visit_service_id=int(vs.id))],
            ),
        )
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 20
    usages = list(db.scalars(select(VisitKitUsage).where(VisitKitUsage.visit_id == visit.id)).all())
    assert usages == [] or all(int(u.pieces_used or 0) <= 0 for u in usages)


def test_edit_reduce_124_to_100(memory_db):
    db = memory_db
    master, sid, cid, kit = _seed(db, qty_a=200)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 124})
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 76
    vs = db.scalar(select(VisitService).where(VisitService.visit_id == visit.id))
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(
            db,
            visit.id,
            master.id,
            MultiServiceVisitInput(
                header=_header(cid, master.id),
                lines=[_line(sid, kit.id, {"KEY_A": 100}, visit_service_id=int(vs.id))],
            ),
        )
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 100  # 200 - 100
    u = db.scalar(select(VisitKitUsage).where(VisitKitUsage.visit_id == visit.id))
    assert int(u.pieces_used or 0) == 100
    assert json.loads(u.usage_breakdown_json or "{}").get("KEY_A") == 100
