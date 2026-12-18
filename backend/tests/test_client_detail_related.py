"""3.65: карточка клиента — работы, продажи, консультации, резервы."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import AuthUser, get_current_user
from app.db import models as _orm_models  # noqa: F401
from app.db.base import Base
from app.db.models import (
    Client,
    ClientPaymentKind,
    Consultation,
    Kit,
    KitBlankStock,
    KitBlanksCondition,
    KitReserve,
    ProductSale,
    ProductSaleKind,
    User,
    UserRole,
    UserRoleAssignment,
    WorkForInventory,
    WorkForInventoryStaff,
    WorkKind,
    WorkScope,
)
from app.db.session import get_db
from app.main import app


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


def _seed_user(db, *, username: str = "m65", role: UserRole = UserRole.MASTER) -> User:
    u = User(
        username=username,
        display_name="Master 65",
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


def test_empty_client_detail_ok(memory_db):
    db = memory_db
    master = _seed_user(db)
    client = Client(name="Пустой", phone="+79990000001", is_confirmed=True)
    db.add(client)
    db.commit()
    res = _client_for(db, master).get(f"/clients/{client.id}")
    assert res.status_code == 200
    assert "Пока нет работ." in res.text
    assert "Пока нет продаж." in res.text
    assert "Пока нет консультаций." in res.text
    assert "Нет резервов на этого клиента." in res.text


def test_client_detail_shows_related_sections(memory_db):
    db = memory_db
    master = _seed_user(db)
    client = Client(name="Клиент 65", phone="+79990000065", is_confirmed=True)
    db.add(client)
    db.flush()

    work_ok = WorkForInventory(
        created_by_user_id=master.id,
        created_at=datetime(2026, 3, 1, 10, 0, 0),
        performed_date=datetime(2026, 3, 2, 12, 0, 0),
        kind=WorkKind.KIT,
        scope=WorkScope.IN_STOCK,
        client_id=client.id,
        amount_from_client=1500,
        is_voided=False,
        kanekalon_grams=0,
        kudri_grams=0,
        materials_cost_total=0,
        extra_costs_amount=0,
        cost_total_amount=0,
        master_profit_amount=0,
        studio_profit_amount=0,
        profit_total_amount=0,
        studio_share_snapshot=0,
    )
    work_void = WorkForInventory(
        created_by_user_id=master.id,
        created_at=datetime(2026, 2, 1, 10, 0, 0),
        performed_date=datetime(2026, 2, 2, 12, 0, 0),
        kind=WorkKind.MIX,
        scope=WorkScope.CUSTOM_ORDER,
        client_id=client.id,
        amount_from_client=900,
        is_voided=True,
        kanekalon_grams=0,
        kudri_grams=0,
        materials_cost_total=0,
        extra_costs_amount=0,
        cost_total_amount=0,
        master_profit_amount=0,
        studio_profit_amount=0,
        profit_total_amount=0,
        studio_share_snapshot=0,
    )
    db.add(work_ok)
    db.add(work_void)
    db.flush()
    db.add(WorkForInventoryStaff(work_id=work_ok.id, user_id=master.id, share=1, master_profit_amount=0))

    sale = ProductSale(
        created_by_user_id=master.id,
        performed_date=datetime(2026, 4, 5, 15, 0, 0),
        client_id=client.id,
        amount_from_client=2500,
        client_payment_kind=ClientPaymentKind.CASH,
        kind=ProductSaleKind.OTHER,
        other_description="Расчёска",
        is_voided=False,
        studio_margin_amount=0,
    )
    db.add(sale)

    consultation = Consultation(
        created_by_user_id=master.id,
        client_id=client.id,
        consultation_date=datetime(2026, 5, 1, 11, 0, 0),
        types_json='{"BRAIDING": true}',
        comment="Хочет длинные",
    )
    db.add(consultation)

    kit = Kit(
        sku="RSV-65",
        title="Резервный",
        blank_type_se=True,
        blanks_condition=KitBlanksCondition.NEW,
        pieces_total=20,
        pieces_available=15,
        stock_price_total=2000,
        cost_total=800,
        discount_percent=0,
        created_at=datetime(2026, 1, 1),
        is_active=True,
        is_in_stock=True,
    )
    db.add(kit)
    db.flush()
    db.add(KitBlankStock(kit_id=kit.id, kit_key="KEY_A", qty=15))
    db.add(
        KitReserve(
            kit_id=kit.id,
            pieces_reserved=5,
            reserved_at=datetime(2026, 6, 1, 9, 0, 0),
            reserved_by_user_id=master.id,
            reserved_for_client_id=client.id,
            kit_key="KEY_A",
        )
    )
    db.commit()

    res = _client_for(db, master).get(f"/clients/{client.id}")
    assert res.status_code == 200
    html = res.text
    assert "Работы" in html
    assert f"/sales/work/{work_ok.id}" in html
    assert "Комплект/Заготовки" in html
    assert "Master 65" in html
    assert "1500" in html
    assert f"/sales/work/{work_void.id}" in html
    assert "lb-visit-row-cancelled" in html
    assert "❌ аннулирована" in html
    assert "Продажи товаров" in html
    assert f"/sales/products/{sale.id}" in html
    assert "Расчёска" in html
    assert "2500" in html
    assert "Консультации" in html
    assert f"/consultations/{consultation.id}" in html
    assert "Плетение" in html
    assert "Хочет длинные" in html
    assert "Резервы комплектов" in html
    assert f"/kits/{kit.id}" in html
    assert "RSV-65" in html
    assert ">5<" in html or "5</td>" in html


def test_work_and_sale_detail_link_back_to_client(memory_db):
    db = memory_db
    master = _seed_user(db, username="m65b")
    client = Client(name="Обратная", phone="+79990000066", is_confirmed=True)
    db.add(client)
    db.flush()
    work = WorkForInventory(
        created_by_user_id=master.id,
        created_at=datetime(2026, 3, 1),
        performed_date=datetime(2026, 3, 1),
        kind=WorkKind.OTHER,
        scope=WorkScope.IN_STOCK,
        client_id=client.id,
        amount_from_client=100,
        is_voided=False,
        kanekalon_grams=0,
        kudri_grams=0,
        materials_cost_total=0,
        extra_costs_amount=0,
        cost_total_amount=0,
        master_profit_amount=0,
        studio_profit_amount=0,
        profit_total_amount=0,
        studio_share_snapshot=0,
    )
    sale = ProductSale(
        created_by_user_id=master.id,
        performed_date=datetime(2026, 4, 1),
        client_id=client.id,
        amount_from_client=200,
        client_payment_kind=ClientPaymentKind.CASH,
        kind=ProductSaleKind.OTHER,
        other_description="x",
        is_voided=False,
        studio_margin_amount=0,
    )
    db.add(work)
    db.add(sale)
    db.commit()
    client_http = _client_for(db, master)
    w = client_http.get(f"/sales/work/{work.id}")
    assert w.status_code == 200
    assert f'href="/clients/{client.id}"' in w.text
    assert "Обратная" in w.text
    s = client_http.get(f"/sales/products/{sale.id}")
    assert s.status_code == 200
    assert f'href="/clients/{client.id}"' in s.text
    assert "Обратная" in s.text


def test_active_booking_consultation_label(memory_db):
    from app.db.models import Booking, BookingKind, BookingStatus

    db = memory_db
    master = _seed_user(db, username="m65c", role=UserRole.ADMIN_SUPER)
    client = Client(name="Бронь", phone="+79990000067", is_confirmed=True)
    db.add(client)
    db.flush()
    db.add(
        Booking(
            client_id=client.id,
            kind=BookingKind.CONSULTATION,
            status=BookingStatus.ACTIVE,
            planned_date=datetime(2026, 7, 1, 10, 0, 0),
            created_by_user_id=master.id,
        )
    )
    db.commit()
    res = _client_for(db, master).get(f"/clients/{client.id}")
    assert res.status_code == 200
    assert "Консультация" in res.text
    assert "Продажа</td>" not in res.text or "Консультация" in res.text
