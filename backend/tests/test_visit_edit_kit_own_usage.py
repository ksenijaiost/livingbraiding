"""3.62: кредит своего списания при редактировании визита."""

from __future__ import annotations

import json
from datetime import date, datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker, selectinload
from sqlalchemy.pool import StaticPool

from app.auth import AuthUser, get_current_user
from app.db import models as _orm_models  # noqa: F401
from app.db.base import Base
from app.db.models import (
    CatalogProduct,
    Client,
    Kit,
    KitBlankStock,
    KitReserve,
    MixSource,
    PayrollPeriod,
    Service,
    ServiceCategory,
    ServiceSubcategory,
    User,
    UserRole,
    UserRoleAssignment,
    Visit,
    VisitAuditLog,
    VisitClientType,
    VisitKitUsage,
    VisitMastersScope,
    VisitService,
)
from app.db.session import get_db
from app.kit_blank_stock_core import blank_stock_qty_map
from app.kit_inlay_visit import StockKitLineInput, kit_suggest_dict_for_kit
from app.main import app
from app.visit_form_prefill import visit_to_form_prefill
from app.visit_kit_own_usage import visit_own_kit_usage_map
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


def _seed_two_keys(db, *, qty_a: int = 10, qty_b: int = 10):
    master = User(
        username="edkit",
        password_hash="x",
        display_name="Master",
        role=UserRole.MASTER,
        is_active=True,
    )
    db.add(master)
    db.flush()
    db.add(UserRoleAssignment(user_id=master.id, role=UserRole.MASTER))
    db.add(UserRoleAssignment(user_id=master.id, role=UserRole.ADMIN_SUPER))
    master.role = UserRole.ADMIN_SUPER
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
    svc2 = Service(subcategory_id=sub.id, name="Коррекция", is_active=True)
    db.add(svc2)
    client = Client(name="Клиент", phone="+79990001122", is_confirmed=True)
    db.add(client)
    for key, name, price in (
        ("KEY_A", "Вид A", 100.0),
        ("KEY_B", "Вид B", 120.0),
    ):
        db.add(
            CatalogProduct(
                is_active=True,
                category_name="Заказ",
                subcategory_name="Заготовки поштучно",
                name=name,
                price=price,
                meta_json=json.dumps({"kit_key": key}),
            )
        )
    total = qty_a + qty_b
    kit = Kit(
        sku="KIT-EDIT",
        title="Комплект edit",
        pieces_total=total,
        pieces_available=total,
        stock_price_total=float(total * 100),
        discount_percent=0,
        cost_total=1000.0,
        composition_json=json.dumps(
            [
                {"key": "KEY_A", "condition": "NEW", "by_staff": {"1": qty_a}},
                {"key": "KEY_B", "condition": "NEW", "by_staff": {"1": qty_b}},
            ],
            ensure_ascii=False,
        ),
        created_at=datetime(2026, 1, 1),
        is_in_stock=True,
        is_active=True,
    )
    db.add(kit)
    db.flush()
    db.add(KitBlankStock(kit_id=kit.id, kit_key="KEY_A", qty=qty_a))
    db.add(KitBlankStock(kit_id=kit.id, kit_key="KEY_B", qty=qty_b))
    db.commit()
    return master, int(svc.id), int(svc2.id), int(client.id), kit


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


def _line(
    service_id: int,
    kit_id: int,
    *,
    usage_by_key: dict[str, int],
    use_entire: bool = False,
    visit_service_id: int | None = None,
) -> VisitServiceLineInput:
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
                use_entire=use_entire,
                blanks_used=blanks,
                usage_by_key=usage_by_key,
            )
        ],
        visit_service_id=visit_service_id,
    )


def _save(db, master, client_id, service_id, kit_id, usage_by_key, *, use_entire=False):
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        with patch("app.staff_assignment_notifications.notify_visit_staff_assigned_on_create"):
            return save_visit_with_services(
                db,
                master.id,
                MultiServiceVisitInput(
                    header=_header(client_id, master.id),
                    lines=[_line(service_id, kit_id, usage_by_key=usage_by_key, use_entire=use_entire)],
                ),
                photos=("/media/x.png", None, None),
            )


def test_kit_suggest_own_usage_credits_qty(memory_db):
    db = memory_db
    master, sid, _, cid, kit = _seed_two_keys(db, qty_a=17, qty_b=0)
    # списали 3 с KEY_A
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 3})
    db.refresh(kit)
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 14
    own = visit_own_kit_usage_map(db, visit.id)
    assert own[kit.id]["pieces"] == 3
    assert own[kit.id]["by_key"]["KEY_A"] == 3
    d = kit_suggest_dict_for_kit(db, kit, for_client_id=cid, own_usage=own[kit.id])
    by_key = {p["key"]: p for p in d["per_key"]}
    assert by_key["KEY_A"]["qty_free"] == 17  # 14 + 3
    assert by_key["KEY_A"]["qty_max_for_client"] == 17
    assert by_key["KEY_A"]["own_used"] == 3
    assert "KEY_B" in by_key  # ключ с 0 на складе всё равно есть
    assert by_key["KEY_B"]["qty_free"] == 0
    assert d["own_used_total"] == 3
    assert d["pieces_available"] == int(kit.pieces_available or 0) + 3


def test_edit_get_contains_breakdown_and_credit(memory_db):
    db = memory_db
    master, sid, _, cid, kit = _seed_two_keys(db, qty_a=20, qty_b=5)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 3, "KEY_B": 2})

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
    assert "vsk-breakdown" in res.text
    assert "KEY_A" in res.text
    assert "3" in res.text
    # кредит в превью: freely 17+3 / 3+2
    assert "уже списаны этим визитом" in res.text or "списано в этом визите" in res.text or "qty_max" in res.text or "17" in res.text


def test_edit_noop_keeps_stock_and_usage(memory_db):
    db = memory_db
    master, sid, _, cid, kit = _seed_two_keys(db, qty_a=10, qty_b=10)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 3, "KEY_B": 2})
    stock_before = dict(blank_stock_qty_map(db, kit.id))
    vs = db.scalar(select(VisitService).where(VisitService.visit_id == visit.id))
    assert vs is not None
    usage_before = [
        (int(u.kit_id), int(u.pieces_used or 0), u.usage_breakdown_json)
        for u in db.scalars(select(VisitKitUsage).where(VisitKitUsage.visit_id == visit.id)).all()
    ]
    inp = MultiServiceVisitInput(
        header=_header(cid, master.id),
        lines=[
            _line(
                sid,
                kit.id,
                usage_by_key={"KEY_A": 3, "KEY_B": 2},
                visit_service_id=int(vs.id),
            )
        ],
    )
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(db, visit.id, master.id, inp)
    assert dict(blank_stock_qty_map(db, kit.id)) == stock_before
    usage_after = [
        (int(u.kit_id), int(u.pieces_used or 0), u.usage_breakdown_json)
        for u in db.scalars(select(VisitKitUsage).where(VisitKitUsage.visit_id == visit.id)).all()
    ]
    assert len(usage_after) == 1
    assert usage_after[0][0] == usage_before[0][0]
    assert usage_after[0][1] == 5
    bd = json.loads(usage_after[0][2] or "{}")
    assert bd.get("KEY_A") == 3 and bd.get("KEY_B") == 2


def test_edit_increase_within_credit_plus_free(memory_db):
    db = memory_db
    master, sid, _, cid, kit = _seed_two_keys(db, qty_a=20, qty_b=0)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 3})
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 17
    vs = db.scalar(select(VisitService).where(VisitService.visit_id == visit.id))
    inp = MultiServiceVisitInput(
        header=_header(cid, master.id),
        lines=[
            _line(sid, kit.id, usage_by_key={"KEY_A": 20}, visit_service_id=int(vs.id))
        ],
    )
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(db, visit.id, master.id, inp)
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 0


def test_edit_use_entire_forced_piece_does_not_take_incoming(memory_db):
    db = memory_db
    master, sid, _, cid, kit = _seed_two_keys(db, qty_a=5, qty_b=0)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 5}, use_entire=True)
    # Приход после визита
    row = db.scalar(select(KitBlankStock).where(KitBlankStock.kit_id == kit.id, KitBlankStock.kit_key == "KEY_A"))
    assert row is not None
    row.qty = 8
    kit.pieces_available = 8
    db.commit()
    fp, *_ = visit_to_form_prefill(db, db.get(Visit, visit.id), for_edit=True)
    lines = json.loads(fp["stock_kit_lines_json"])
    assert lines[0]["use_entire"] is False
    assert int(lines[0]["blanks_used"]) == 5
    vs = db.scalar(select(VisitService).where(VisitService.visit_id == visit.id))
    inp = MultiServiceVisitInput(
        header=_header(cid, master.id),
        lines=[
            _line(sid, kit.id, usage_by_key={"KEY_A": 5}, visit_service_id=int(vs.id))
        ],
    )
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(db, visit.id, master.id, inp)
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 8


def test_two_kits_on_second_service_preserved(memory_db):
    db = memory_db
    master, sid, sid2, cid, kit = _seed_two_keys(db, qty_a=20, qty_b=20)
    kit2 = Kit(
        sku="KIT-2",
        title="Второй",
        pieces_total=10,
        pieces_available=10,
        stock_price_total=1000,
        discount_percent=0,
        cost_total=100,
        composition_json=json.dumps(
            [{"key": "KEY_A", "condition": "NEW", "by_staff": {"1": 10}}],
            ensure_ascii=False,
        ),
        created_at=datetime(2026, 1, 2),
        is_in_stock=True,
        is_active=True,
    )
    db.add(kit2)
    db.flush()
    db.add(KitBlankStock(kit_id=kit2.id, kit_key="KEY_A", qty=10))
    db.commit()
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        with patch("app.staff_assignment_notifications.notify_visit_staff_assigned_on_create"):
            visit = save_visit_with_services(
                db,
                master.id,
                MultiServiceVisitInput(
                    header=_header(cid, master.id),
                    lines=[
                        _line(sid, kit.id, usage_by_key={"KEY_A": 1}),
                        VisitServiceLineInput(
                            service_id=sid2,
                            amount_from_client=3000,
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
                                    kit_id=kit.id,
                                    use_entire=False,
                                    blanks_used=2,
                                    usage_by_key={"KEY_B": 2},
                                ),
                                StockKitLineInput(
                                    kit_id=kit2.id,
                                    use_entire=False,
                                    blanks_used=3,
                                    usage_by_key={"KEY_A": 3},
                                ),
                            ],
                        ),
                    ],
                ),
                photos=("/media/x.png", None, None),
            )
    services = list(
        db.scalars(
            select(VisitService)
            .where(VisitService.visit_id == visit.id, VisitService.is_cancelled.is_(False))
            .order_by(VisitService.sort_order)
        ).all()
    )
    assert len(services) == 2
    usages = list(db.scalars(select(VisitKitUsage).where(VisitKitUsage.visit_id == visit.id)).all())
    assert len(usages) == 3
    inp = MultiServiceVisitInput(
        header=_header(cid, master.id),
        lines=[
            _line(sid, kit.id, usage_by_key={"KEY_A": 1}, visit_service_id=int(services[0].id)),
            VisitServiceLineInput(
                service_id=sid2,
                amount_from_client=3000,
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
                        kit_id=kit.id,
                        use_entire=False,
                        blanks_used=2,
                        usage_by_key={"KEY_B": 2},
                    ),
                    StockKitLineInput(
                        kit_id=kit2.id,
                        use_entire=False,
                        blanks_used=3,
                        usage_by_key={"KEY_A": 3},
                    ),
                ],
                visit_service_id=int(services[1].id),
            ),
        ],
    )
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(db, visit.id, master.id, inp)
    usages2 = list(db.scalars(select(VisitKitUsage).where(VisitKitUsage.visit_id == visit.id)).all())
    assert len(usages2) == 3
    kids = sorted(int(u.kit_id) for u in usages2)
    assert kids.count(kit.id) == 2
    assert kids.count(kit2.id) == 1


def test_same_kit_two_services_edit_with_total_credit(memory_db):
    db = memory_db
    master, sid, sid2, cid, kit = _seed_two_keys(db, qty_a=10, qty_b=0)
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        with patch("app.staff_assignment_notifications.notify_visit_staff_assigned_on_create"):
            visit = save_visit_with_services(
                db,
                master.id,
                MultiServiceVisitInput(
                    header=_header(cid, master.id),
                    lines=[
                        _line(sid, kit.id, usage_by_key={"KEY_A": 3}),
                        _line(sid2, kit.id, usage_by_key={"KEY_A": 2}),
                    ],
                ),
                photos=("/media/x.png", None, None),
            )
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 5
    services = list(
        db.scalars(
            select(VisitService)
            .where(VisitService.visit_id == visit.id, VisitService.is_cancelled.is_(False))
            .order_by(VisitService.sort_order)
        ).all()
    )
    inp = MultiServiceVisitInput(
        header=_header(cid, master.id),
        lines=[
            _line(sid, kit.id, usage_by_key={"KEY_A": 4}, visit_service_id=int(services[0].id)),
            _line(sid2, kit.id, usage_by_key={"KEY_A": 3}, visit_service_id=int(services[1].id)),
        ],
    )
    # Итого 7 ≤ 5 свободно + 5 своё
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(db, visit.id, master.id, inp)
    assert blank_stock_qty_map(db, kit.id).get("KEY_A") == 3


def test_edit_without_increase_keeps_client_reserve(memory_db):
    db = memory_db
    master, sid, _, cid, kit = _seed_two_keys(db, qty_a=10, qty_b=0)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 2})
    db.add(
        KitReserve(
            kit_id=kit.id,
            pieces_reserved=4,
            reserved_for_client_id=cid,
            reserved_by_user_id=master.id,
            reserved_at=datetime(2026, 1, 1),
            kit_key="KEY_A",
        )
    )
    db.commit()
    vs = db.scalar(select(VisitService).where(VisitService.visit_id == visit.id))
    inp = MultiServiceVisitInput(
        header=_header(cid, master.id),
        lines=[_line(sid, kit.id, usage_by_key={"KEY_A": 2}, visit_service_id=int(vs.id))],
    )
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(db, visit.id, master.id, inp)
    reserves = list(
        db.scalars(select(KitReserve).where(KitReserve.kit_id == kit.id, KitReserve.reserved_for_client_id == cid)).all()
    )
    assert len(reserves) == 1
    assert int(reserves[0].pieces_reserved or 0) == 4


def test_audit_kit_usages_on_change(memory_db):
    db = memory_db
    master, sid, _, cid, kit = _seed_two_keys(db, qty_a=20, qty_b=0)
    visit = _save(db, master, cid, sid, kit.id, {"KEY_A": 3})
    vs = db.scalar(select(VisitService).where(VisitService.visit_id == visit.id))
    inp = MultiServiceVisitInput(
        header=_header(cid, master.id),
        lines=[_line(sid, kit.id, usage_by_key={"KEY_A": 5}, visit_service_id=int(vs.id))],
    )
    with patch("app.client_after_visit.schedule_after_visit_notifications"):
        update_visit_with_services(db, visit.id, master.id, inp)
    rows = list(
        db.scalars(
            select(VisitAuditLog).where(
                VisitAuditLog.visit_id == visit.id,
                VisitAuditLog.field_name.in_(("kit_usages", "Комплекты")),
            )
        ).all()
    )
    # field_name хранится как метка или сырое имя — смотрим оба варианта через apply
    all_rows = list(db.scalars(select(VisitAuditLog).where(VisitAuditLog.visit_id == visit.id)).all())
    kit_rows = [r for r in all_rows if "омплект" in (r.field_name or "") or r.field_name == "kit_usages"]
    assert kit_rows, [r.field_name for r in all_rows]
    assert any("KEY_A=5" in (r.new_value or "") or "5 шт" in (r.new_value or "") for r in kit_rows)
