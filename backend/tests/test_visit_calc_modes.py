"""3.66: настраиваемые режимы расчёта визита."""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import AuthUser, get_current_user
from app.db import models as _orm_models  # noqa: F401
from app.db.base import Base
from app.db.models import (
    Client,
    MixSource,
    Service,
    ServiceCategory,
    ServiceSubcategory,
    Setting,
    User,
    UserRole,
    UserRoleAssignment,
    Visit,
    VisitCalcMode,
    VisitClientType,
    VisitMastersScope,
    VisitPriceType,
)
from app.db.session import get_db
from app.kit_inlay_visit import get_salon_cut_pct
from app.main import app
from app.setting_keys import SALON_CUT_PCT
from app.visit_calc_modes import (
    delete_visit_calc_mode,
    ensure_default_visit_calc_modes,
    list_visit_calc_modes,
    mode_allows_zero_amount,
    resolve_salon_cut_pct_for_visit,
    save_visit_calc_mode,
    visit_calc_mode_choices,
    visit_calc_mode_label,
)
from app.visit_draft import form_dict_from_json
from app.visit_multi_service import (
    VisitHeaderInput,
    VisitServiceLineInput,
    compute_visit_service_line,
)


@pytest.fixture()
def memory_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    with SessionLocal() as db:
        yield db


def _auth(user: User) -> AuthUser:
    return AuthUser(
        id=int(user.id),
        username=user.username,
        display_name=user.display_name or user.username,
        role=user.role,
        roles=(user.role,),
        master_level=user.master_level,
    )


def _seed_super(db) -> User:
    u = User(
        username="super_vcm",
        password_hash="x",
        display_name="Super",
        role=UserRole.ADMIN_SUPER,
        is_active=True,
    )
    db.add(u)
    db.flush()
    db.add(UserRoleAssignment(user_id=u.id, role=UserRole.ADMIN_SUPER))
    db.commit()
    db.refresh(u)
    return u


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


def _clear_overrides() -> None:
    app.dependency_overrides.clear()


def _seed_visit_service(db) -> tuple[User, Client, Service]:
    master = User(
        username="ma_vcm",
        password_hash="x",
        display_name="MA",
        role=UserRole.MASTER,
        is_active=True,
        salon_cut_pct_override=0.4,
    )
    db.add(master)
    db.flush()
    db.add(UserRoleAssignment(user_id=master.id, role=UserRole.MASTER))
    client = Client(name="К", is_confirmed=True)
    db.add(client)
    cat = ServiceCategory(name="Кат", is_active=True)
    db.add(cat)
    db.flush()
    sub = ServiceSubcategory(category_id=cat.id, name="Под", is_active=True)
    db.add(sub)
    db.flush()
    svc = Service(subcategory_id=sub.id, name="Услуга", is_active=True)
    db.add(svc)
    db.add(Setting(key=SALON_CUT_PCT, value="0.5"))
    ensure_default_visit_calc_modes(db)
    db.commit()
    db.refresh(master)
    db.refresh(client)
    db.refresh(svc)
    return master, client, svc


def _header(master: User, client: Client, *, calc_mode_code: str | None = None) -> VisitHeaderInput:
    from app.visit_calc_modes import client_type_for_calc_mode

    return VisitHeaderInput(
        client_mode="existing",
        existing_client_id=client.id,
        draft_name="",
        draft_phone="",
        draft_telegram="",
        draft_vk="",
        draft_instagram="",
        draft_other_contact="",
        client_type=client_type_for_calc_mode(calc_mode_code),
        performed_date=datetime(2026, 5, 1).date(),
        duration_minutes=60,
        masters_scope=VisitMastersScope.VISIT,
        same_master_shares_all_services=False,
        visit_master_allocations=[(master.id, 100)],
        booking_id=None,
        calc_mode_code=calc_mode_code,
    )


def _line(svc: Service, amount: float) -> VisitServiceLineInput:
    return VisitServiceLineInput(
        service_id=svc.id,
        amount_from_client=amount,
        client_discount_percent=0,
        kanekalon_grams=0.0,
        kudri_grams=0.0,
        mix_source=MixSource.NO_MIX,
        mix_complexity=None,
        mix_bonus_master_id=None,
        amortization_level=None,
        kit_kind="OWN",
        stock_kit_lines=[],
        own_origin="STUDIO",
        own_correction=False,
        own_extra_blanks=False,
    )


def test_ensure_defaults_seed_self(memory_db) -> None:
    db = memory_db
    assert ensure_default_visit_calc_modes(db) is True
    db.commit()
    rows = list_visit_calc_modes(db)
    assert [r.code for r in rows] == ["SELF"]
    assert float(rows[0].salon_pct) == 0.0
    assert rows[0].allow_zero_amount is True
    assert ensure_default_visit_calc_modes(db) is False


def test_settings_crud_visit_calc_modes(memory_db) -> None:
    db = memory_db
    super_u = _seed_super(db)
    ensure_default_visit_calc_modes(db)
    db.commit()
    client = _client_for(db, super_u)
    try:
        r = client.post(
            "/admin/settings/visit-calc-modes",
            data={
                "action": "save",
                "name": "Скидка",
                "salon_pct": "25",
                "description": "тест",
                "allow_zero_amount": "1",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        codes = [x.code for x in list_visit_calc_modes(db)]
        assert "SELF" in codes
        new_row = next(x for x in list_visit_calc_modes(db) if x.name == "Скидка")
        assert float(new_row.salon_pct) == 0.25
        assert new_row.allow_zero_amount is True

        r2 = client.post(
            "/admin/settings/visit-calc-modes",
            data={
                "action": "save",
                "id": str(new_row.id),
                "name": "Скидка+",
                "salon_pct": "10",
                "description": "",
            },
            follow_redirects=False,
        )
        assert r2.status_code == 303
        db.refresh(new_row)
        assert new_row.name == "Скидка+"
        assert float(new_row.salon_pct) == 0.1
        assert new_row.allow_zero_amount is False

        r3 = client.post(
            "/admin/settings/visit-calc-modes",
            data={"action": "delete", "id": str(new_row.id)},
            follow_redirects=False,
        )
        assert r3.status_code == 303
        assert all(x.code != new_row.code for x in list_visit_calc_modes(db))
    finally:
        _clear_overrides()


def test_ordinary_uses_master_override(memory_db) -> None:
    db = memory_db
    master, client, svc = _seed_visit_service(db)
    assert get_salon_cut_pct(db, master.id) == 0.4
    computed = compute_visit_service_line(
        db,
        _line(svc, 5000.0),
        _header(master, client),
        default_mix_bonus_master_id=master.id,
        apply_kit_stock=False,
    )
    assert computed.salon_cut_pct_at_time == 0.4


def test_mode_overrides_master_pct_including_self(memory_db) -> None:
    db = memory_db
    master, client, svc = _seed_visit_service(db)
    computed_self = compute_visit_service_line(
        db,
        _line(svc, 0.0),
        _header(master, client, calc_mode_code="SELF"),
        default_mix_bonus_master_id=master.id,
        apply_kit_stock=False,
    )
    assert computed_self.salon_cut_pct_at_time == 0.0

    custom = save_visit_calc_mode(
        db,
        mode_id=None,
        name="Половина",
        salon_pct=0.5,
        description=None,
        allow_zero_amount=False,
        user_id=int(master.id),
    )
    db.commit()
    computed = compute_visit_service_line(
        db,
        _line(svc, 5000.0),
        _header(master, client, calc_mode_code=custom.code),
        default_mix_bonus_master_id=master.id,
        apply_kit_stock=False,
    )
    assert computed.salon_cut_pct_at_time == 0.5


def test_zero_amount_only_when_allowed(memory_db) -> None:
    db = memory_db
    master, client, svc = _seed_visit_service(db)
    assert mode_allows_zero_amount(db, "SELF") is True
    assert mode_allows_zero_amount(db, None) is False

    custom = save_visit_calc_mode(
        db,
        mode_id=None,
        name="Без нуля",
        salon_pct=0.2,
        description=None,
        allow_zero_amount=False,
        user_id=int(master.id),
    )
    db.commit()
    assert mode_allows_zero_amount(db, custom.code) is False

    from app.visit_multi_service import _line_needs_client_amount

    assert (
        _line_needs_client_amount(db, _header(master, client, calc_mode_code="SELF"), _line(svc, 0.0))
        is False
    )
    assert (
        _line_needs_client_amount(db, _header(master, client, calc_mode_code=custom.code), _line(svc, 0.0))
        is True
    )


def test_edit_keeps_snapshot_when_mode_unchanged(memory_db) -> None:
    db = memory_db
    master, client, svc = _seed_visit_service(db)
    header = _header(master, client, calc_mode_code="SELF")
    header.previous_calc_mode_code = "SELF"
    header.previous_salon_cut_pct = 0.0
    self_row = db.scalar(select(VisitCalcMode).where(VisitCalcMode.code == "SELF"))
    assert self_row is not None
    self_row.salon_pct = 0.99
    db.commit()

    computed = compute_visit_service_line(
        db,
        _line(svc, 0.0),
        header,
        default_mix_bonus_master_id=master.id,
        apply_kit_stock=False,
    )
    assert computed.salon_cut_pct_at_time == 0.0
    assert resolve_salon_cut_pct_for_visit(db, calc_mode_code="SELF", master_id=master.id) == 0.99


def test_deleted_mode_shows_deleted_label(memory_db) -> None:
    db = memory_db
    master, _client, _svc = _seed_visit_service(db)
    custom = save_visit_calc_mode(
        db,
        mode_id=None,
        name="Временный",
        salon_pct=0.15,
        description="x",
        allow_zero_amount=True,
        user_id=int(master.id),
    )
    db.commit()
    code = custom.code
    delete_visit_calc_mode(db, mode_id=int(custom.id), user_id=int(master.id))
    db.commit()
    choices = visit_calc_mode_choices(db, code, current_salon_pct=0.15, current_allow_zero=True)
    assert any(c.code == code and c.deleted and c.name == "(удалён)" for c in choices)
    assert visit_calc_mode_label(db, code) == f"{code} (удалён)"


def test_draft_migrates_client_is_self(memory_db) -> None:
    fp = form_dict_from_json('{"client_is_self": "on", "amount_from_client": "0"}')
    assert fp.get("calc_mode_code") == "SELF"


def test_migration_backfill_self_without_recalc(memory_db) -> None:
    """Симуляция бэкапа calc_mode_code для SELF без изменения сумм."""
    db = memory_db
    master, client, _svc = _seed_visit_service(db)
    visit = Visit(
        performed_date=datetime(2026, 1, 1),
        duration_minutes=60,
        client_id=client.id,
        client_type=VisitClientType.SELF,
        price_type=VisitPriceType.CLIENT,
        amount_from_client=0.0,
        cost_total=100.0,
        profit_before_split=-100.0,
        salon_cut_pct_at_time=0.0,
        salon_profit=0.0,
        masters_pool=0.0,
        created_by_user_id=master.id,
    )
    db.add(visit)
    db.commit()
    old_amount = float(visit.amount_from_client)
    old_cut = float(visit.salon_cut_pct_at_time)
    db.execute(
        text(
            """
            UPDATE visits
            SET calc_mode_code = 'SELF'
            WHERE client_type = 'SELF'
              AND (calc_mode_code IS NULL OR calc_mode_code = '')
            """
        )
    )
    db.commit()
    db.refresh(visit)
    assert visit.calc_mode_code == "SELF"
    assert float(visit.amount_from_client) == old_amount
    assert float(visit.salon_cut_pct_at_time) == old_cut
