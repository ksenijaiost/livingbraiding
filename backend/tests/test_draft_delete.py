"""3.67: удаление открытых черновиков визита/работы; purge не возвращает черновик."""

from __future__ import annotations

from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import AuthUser, get_current_user
from app.db import models as _orm_models  # noqa: F401
from app.db.base import Base
from app.db.models import (
    Client,
    PayrollPeriod,
    Service,
    ServiceCategory,
    ServiceSubcategory,
    User,
    UserRole,
    UserRoleAssignment,
    Visit,
    VisitClientType,
    VisitDraft,
    VisitMastersScope,
    VisitPriceType,
    WorkDraft,
    WorkForInventory,
    WorkKind,
    WorkScope,
)
from app.db.session import get_db
from app.main import app
from app.super_admin_purge import purge_visit_hard, purge_work_hard
from app.visit_draft import draft_counts_by_day, save_visit_draft
from app.visit_multi_service import MultiServiceVisitInput, VisitHeaderInput, VisitServiceLineInput
from app.work_draft import draft_counts_by_day as work_draft_counts_by_day
from app.work_draft import save_work_draft


@pytest.fixture()
def memory_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _fk(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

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
    u = User(
        username=username,
        password_hash="x",
        display_name=username,
        role=role,
        is_active=True,
    )
    db.add(u)
    db.flush()
    db.add(UserRoleAssignment(user_id=u.id, role=role))
    return u


def _seed_common(db) -> tuple[User, User, User, User, User, Client, int]:
    m1 = _user(db, "m1", UserRole.MASTER)
    m2 = _user(db, "m2", UserRole.MASTER)
    admin = _user(db, "adm", UserRole.ADMIN)
    super_u = _user(db, "super", UserRole.ADMIN_SUPER)
    helper = _user(db, "help", UserRole.HELPER)
    db.add(
        PayrollPeriod(
            date_from=datetime(2020, 1, 1),
            date_to=datetime(2030, 12, 31, 23, 59, 59),
            closed_at=None,
        )
    )
    client = Client(name="Клиент", phone="79001234567", is_confirmed=True)
    db.add(client)
    db.flush()
    cat = ServiceCategory(name="Кат", is_active=True)
    db.add(cat)
    db.flush()
    sub = ServiceSubcategory(category_id=cat.id, name="Под", is_active=True)
    db.add(sub)
    db.flush()
    svc = Service(subcategory_id=sub.id, name="Услуга", is_active=True)
    db.add(svc)
    db.commit()
    return m1, m2, admin, super_u, helper, client, int(svc.id)


def _visit_inp(client_id: int, service_id: int, master_id: int) -> MultiServiceVisitInput:
    return MultiServiceVisitInput(
        header=VisitHeaderInput(
            client_mode="existing",
            existing_client_id=client_id,
            draft_name="",
            draft_phone="",
            draft_telegram="",
            draft_vk="",
            draft_instagram="",
            draft_other_contact="",
            client_type=VisitClientType.RETURNING,
            performed_date=date(2026, 5, 15),
            duration_minutes=60,
            masters_scope=VisitMastersScope.VISIT,
            same_master_shares_all_services=True,
            visit_master_allocations=[(master_id, 100)],
        ),
        lines=[
            VisitServiceLineInput(
                service_id=service_id,
                amount_from_client=1000.0,
                client_discount_percent=0,
                kanekalon_grams=0.0,
                kudri_grams=0.0,
                mix_source=None,
                mix_complexity=None,
                mix_bonus_master_id=None,
                amortization_level=None,
                kit_kind="STOCK",
            )
        ],
    )


def _make_visit_draft(db, *, master: User, client: Client, service_id: int) -> VisitDraft:
    draft = save_visit_draft(
        db,
        None,
        _visit_inp(int(client.id), service_id, int(master.id)),
        master.id,
        {"performed_date": "2026-05-15"},
        created_by_label="test",
    )
    db.commit()
    db.refresh(draft)
    return draft


def _make_work_draft(db, *, master: User, client: Client) -> WorkDraft:
    draft = save_work_draft(
        db,
        None,
        {
            "performed_date": "2026-05-15",
            "kind": WorkKind.MIX.value,
            "scope": WorkScope.CUSTOM_ORDER.value,
            "client_id": str(client.id),
        },
        master.id,
    )
    db.commit()
    db.refresh(draft)
    return draft


def _work_row(db, *, master: User, client: Client) -> WorkForInventory:
    work = WorkForInventory(
        created_by_user_id=master.id,
        performed_date=datetime(2026, 5, 15),
        kind=WorkKind.MIX,
        scope=WorkScope.CUSTOM_ORDER,
        client_id=client.id,
        amount_from_client=0,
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
    db.add(work)
    db.flush()
    return work


@pytest.mark.parametrize("who", ("participant", "admin", "super"))
def test_delete_visit_draft_ok(memory_db, who: str) -> None:
    db = memory_db
    m1, _m2, admin, super_u, _helper, client, sid = _seed_common(db)
    draft = _make_visit_draft(db, master=m1, client=client, service_id=sid)
    actor = {"participant": m1, "admin": admin, "super": super_u}[who]
    before = draft_counts_by_day(
        db, user=_auth(m1), day_from=date(2026, 5, 1), day_to_excl=date(2026, 6, 1)
    )
    assert before.get(date(2026, 5, 15), 0) >= 1
    client_http = _client_for(db, actor)
    try:
        r = client_http.post(f"/master/visit/draft/{draft.id}/delete", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers.get("location") == "/"
        assert db.get(VisitDraft, draft.id) is None
        after = draft_counts_by_day(
            db, user=_auth(m1), day_from=date(2026, 5, 1), day_to_excl=date(2026, 6, 1)
        )
        assert after.get(date(2026, 5, 15), 0) == before.get(date(2026, 5, 15), 0) - 1
    finally:
        _clear()


def test_delete_visit_draft_foreign_master_403(memory_db) -> None:
    db = memory_db
    m1, m2, _admin, _super_u, _helper, client, sid = _seed_common(db)
    draft = _make_visit_draft(db, master=m1, client=client, service_id=sid)
    client_http = _client_for(db, m2)
    try:
        r = client_http.post(f"/master/visit/draft/{draft.id}/delete", follow_redirects=False)
        assert r.status_code == 403
        assert db.get(VisitDraft, draft.id) is not None
    finally:
        _clear()


def test_delete_visit_draft_finalized_400(memory_db) -> None:
    db = memory_db
    m1, _m2, _admin, _super_u, _helper, client, sid = _seed_common(db)
    draft = _make_visit_draft(db, master=m1, client=client, service_id=sid)
    visit = Visit(
        performed_date=datetime(2026, 5, 15),
        duration_minutes=60,
        client_id=client.id,
        client_type=VisitClientType.RETURNING,
        price_type=VisitPriceType.CLIENT,
        amount_from_client=0,
        cost_total=0,
        profit_before_split=0,
        salon_cut_pct_at_time=0.5,
        salon_profit=0,
        masters_pool=0,
        created_by_user_id=m1.id,
    )
    db.add(visit)
    db.flush()
    draft.finalized_visit_id = visit.id
    db.commit()
    client_http = _client_for(db, m1)
    try:
        r = client_http.post(f"/master/visit/draft/{draft.id}/delete", follow_redirects=False)
        assert r.status_code == 400
        assert db.get(VisitDraft, draft.id) is not None
    finally:
        _clear()


@pytest.mark.parametrize("who", ("participant", "admin", "super"))
def test_delete_work_draft_ok(memory_db, who: str) -> None:
    db = memory_db
    m1, _m2, admin, super_u, _helper, client, _sid = _seed_common(db)
    draft = _make_work_draft(db, master=m1, client=client)
    actor = {"participant": m1, "admin": admin, "super": super_u}[who]
    before = work_draft_counts_by_day(
        db, user=_auth(m1), day_from=date(2026, 5, 1), day_to_excl=date(2026, 6, 1)
    )
    assert before.get(date(2026, 5, 15), 0) >= 1
    client_http = _client_for(db, actor)
    try:
        r = client_http.post(f"/sales/work/draft/{draft.id}/delete", follow_redirects=False)
        assert r.status_code == 303
        assert db.get(WorkDraft, draft.id) is None
        after = work_draft_counts_by_day(
            db, user=_auth(m1), day_from=date(2026, 5, 1), day_to_excl=date(2026, 6, 1)
        )
        assert after.get(date(2026, 5, 15), 0) == before.get(date(2026, 5, 15), 0) - 1
    finally:
        _clear()


def test_delete_work_draft_foreign_master_403(memory_db) -> None:
    db = memory_db
    m1, m2, _admin, _super_u, _helper, client, _sid = _seed_common(db)
    draft = _make_work_draft(db, master=m1, client=client)
    client_http = _client_for(db, m2)
    try:
        r = client_http.post(f"/sales/work/draft/{draft.id}/delete", follow_redirects=False)
        assert r.status_code == 403
        assert db.get(WorkDraft, draft.id) is not None
    finally:
        _clear()


def test_delete_work_draft_finalized_400(memory_db) -> None:
    db = memory_db
    m1, _m2, _admin, _super_u, _helper, client, _sid = _seed_common(db)
    draft = _make_work_draft(db, master=m1, client=client)
    work = _work_row(db, master=m1, client=client)
    draft.finalized_work_id = work.id
    db.commit()
    client_http = _client_for(db, m1)
    try:
        r = client_http.post(f"/sales/work/draft/{draft.id}/delete", follow_redirects=False)
        assert r.status_code == 400
        assert db.get(WorkDraft, draft.id) is not None
    finally:
        _clear()


def test_purge_visit_hard_deletes_linked_draft(memory_db) -> None:
    db = memory_db
    m1, _m2, _admin, _super_u, _helper, client, sid = _seed_common(db)
    draft = _make_visit_draft(db, master=m1, client=client, service_id=sid)
    visit = Visit(
        performed_date=datetime(2026, 5, 15),
        duration_minutes=60,
        client_id=client.id,
        client_type=VisitClientType.RETURNING,
        price_type=VisitPriceType.CLIENT,
        amount_from_client=0,
        cost_total=0,
        profit_before_split=0,
        salon_cut_pct_at_time=0.5,
        salon_profit=0,
        masters_pool=0,
        created_by_user_id=m1.id,
    )
    db.add(visit)
    db.flush()
    draft.finalized_visit_id = visit.id
    db.commit()
    purge_visit_hard(db, int(visit.id), actor_user_id=m1.id)
    db.commit()
    assert db.get(Visit, visit.id) is None
    assert db.get(VisitDraft, draft.id) is None
    open_count = draft_counts_by_day(
        db, user=_auth(m1), day_from=date(2026, 5, 1), day_to_excl=date(2026, 6, 1)
    )
    assert open_count.get(date(2026, 5, 15), 0) == 0


def test_purge_work_hard_deletes_linked_draft(memory_db) -> None:
    db = memory_db
    m1, _m2, _admin, _super_u, _helper, client, _sid = _seed_common(db)
    draft = _make_work_draft(db, master=m1, client=client)
    work = _work_row(db, master=m1, client=client)
    draft.finalized_work_id = work.id
    db.commit()
    purge_work_hard(db, int(work.id), actor_user_id=m1.id)
    db.commit()
    assert db.get(WorkForInventory, work.id) is None
    assert db.get(WorkDraft, draft.id) is None
