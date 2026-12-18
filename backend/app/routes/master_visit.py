from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.auth import AuthUser, require_assigned_roles, require_role
from app.client_validation import format_created_by_label
from app.db.models import (
    Booking,
    BookingKind,
    Client,
    Kit,
    KitReserve,
    MaterialPriceCurrent,
    MaterialType,
    Service,
    User,
    UserRole,
    Visit,
    VisitDraft,
    WorkForInventory,
    WorkKind,
)
from app.db.session import get_db
from app.display_time import get_display_timezone
from app.planned_service_time import planned_start_local_datetime
from app.forms_parse import parse_int
from app.visit_photos import (
    VISIT_PHOTO_REQUIRED_MSG,
    apply_photos_to_prefill,
    assign_photos,
    draft_photos_tuple,
    require_at_least_one_photo,
    resolve_visit_photos,
    save_uploaded_visit_photos_for_prefill,
)
from app.amortization_levels import (
    amortization_choices,
    amortization_rubles_map,
    choices_for_template,
)
from app.visit_calc_modes import (
    choices_for_template as visit_calc_mode_choices_for_template,
    visit_calc_mode_choices,
)
from app.kit_inlay_visit import (
    collect_questionnaire_prefill_from_form,
    get_salon_cut_pct,
    kit_reserve_hint_by_id,
    kit_suggest_dict_for_kit_id,
    list_master_visit_services_catalog,
    master_visit_step1_prefill_from_form,
    parse_kit_inlay_form,
    save_kit_inlay_visit,
)
from app.visit_multi_service import (
    form_uses_multi_service_lines,
    parse_multi_service_visit_form,
    save_visit_with_services,
)
from app.visit_draft import (
    acquire_draft_lock,
    collect_form_dict,
    delete_open_visit_draft,
    draft_lock_banner_for_holder,
    finalize_visit_draft,
    form_dict_from_json,
    parse_draft_form,
    release_draft_lock,
    save_visit_draft,
    user_can_delete_draft,
    user_can_edit_draft,
    user_can_view_draft,
)
from app.planned_services_db import booking_planned_service_ids
from app.mix_rates import mix_rates_meta_json_dict
from app.ru_labels import ru_master_level, ru_user_role
from app.routes.bookings import try_auto_complete_booking
from app.thermo_visit import collect_thermo_prefill_from_form
from app.form_validation_log import log_user_validation_error
from app.hourly_work import list_masters_for_hourly_work_form
from app.user_roles import select_users_with_role
from app.webui import templates, ctx as _ctx
from app.work_products import _zakaz_subcategory_services_map


router = APIRouter()
_logger = logging.getLogger("livingbraiding.app")


def _log_visit_form_error(
    request: Request,
    exc: ValueError,
    *,
    current_user: AuthUser,
    form: Any,
    route: str,
    extra: dict | None = None,
) -> None:
    log_user_validation_error(
        _logger,
        request=request,
        route=route,
        message=str(exc),
        form=form,
        user_id=current_user.id,
        username=current_user.username,
        context="visit",
        extra=extra,
    )


def _utc_naive_to_local(dt: datetime | None, tz_name: str) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        utc_dt = dt.replace(tzinfo=ZoneInfo("UTC"))
    else:
        utc_dt = dt.astimezone(ZoneInfo("UTC"))
    return utc_dt.astimezone(ZoneInfo(tz_name)).replace(tzinfo=None)


def _masters_for_visit_form(db: Session) -> list[User]:
    return list(
        db.scalars(
            select_users_with_role(UserRole.MASTER).order_by(User.display_name.asc(), User.username.asc())
        ).all()
    )


def _kit_stock_label_from_form(db: Session, form_map: dict[str, str], field: str) -> str | None:
    raw = (form_map.get(field) or "").strip()
    try:
        kid = parse_int(raw, min=1, field_name=field)
    except ValueError:
        return None
    k = db.get(Kit, kid)
    if not k:
        return None
    return f"{k.sku} — {k.title} (остаток {k.pieces_available})"


def _kit_reserve_hint_from_form(db: Session, form_map: dict[str, str], field: str) -> str | None:
    raw = (form_map.get(field) or "").strip()
    try:
        kid = parse_int(raw, min=1, field_name=field)
    except ValueError:
        return None
    return kit_reserve_hint_by_id(db, kid)


def _amount_hint_from_booking(b: Booking) -> str:
    if b.deposit_amount is not None and int(b.deposit_amount) > 0:
        return str(int(b.deposit_amount))
    raw = (b.quoted_price_text or "").strip()
    if not raw:
        return ""
    m = re.search(r"(\d[\d\s]{2,})", raw)
    if not m:
        return ""
    digits = re.sub(r"\D", "", m.group(1))
    return digits if digits else ""


def _visit_kit_preview_client_id(
    form_prefill: dict[str, str], selected_client: Client | None
) -> int | None:
    if selected_client is not None:
        return int(selected_client.id)
    raw = (form_prefill.get("existing_client_id") or "").strip()
    try:
        return parse_int(raw, min=1, field_name="existing_client_id")
    except ValueError:
        return None


def _prefill_visit_stock_kit_from_booking(db: Session, b: Booking, form_prefill: dict[str, str]) -> None:
    vs = (form_prefill.get("visit_stock_kit_id") or "").strip()
    try:
        vs_int = parse_int(vs, min=1, field_name="visit_stock_kit_id")
    except ValueError:
        vs_int = 0
    if vs_int > 0 and not (form_prefill.get("stock_kit_id") or "").strip():
        form_prefill["stock_kit_id"] = str(vs_int)
    vp = (form_prefill.get("visit_stock_kit_pieces") or "").strip()
    try:
        vp_int = parse_int(vp, min=1, field_name="visit_stock_kit_pieces")
    except ValueError:
        vp_int = 0
    if vp_int > 0 and not (form_prefill.get("stock_blanks_used") or "").strip():
        form_prefill["stock_blanks_used"] = str(vp_int)
    try:
        _ = parse_int((form_prefill.get("stock_kit_id") or "").strip(), min=1, field_name="stock_kit_id")
        return
    except ValueError:
        pass
    if b.kind != BookingKind.VISIT:
        return
    work = db.scalar(
        select(WorkForInventory)
        .where(
            WorkForInventory.booking_id == b.id,
            WorkForInventory.is_voided.is_(False),
            WorkForInventory.kind == WorkKind.KIT,
            WorkForInventory.created_kit_id.isnot(None),
        )
        .order_by(WorkForInventory.id.desc())
        .limit(1)
    )
    if not work or not work.created_kit_id:
        return
    kid = int(work.created_kit_id)
    form_prefill["stock_kit_id"] = str(kid)
    try:
        _ = parse_int((form_prefill.get("stock_blanks_used") or "").strip(), min=1, field_name="stock_blanks_used")
        return
    except ValueError:
        pass
    total_r = db.scalar(
        select(func.coalesce(func.sum(KitReserve.pieces_reserved), 0)).where(
            KitReserve.kit_id == kid,
            KitReserve.reserved_for_client_id == b.client_id,
        )
    )
    total_r = int(total_r or 0)
    if total_r > 0:
        form_prefill["stock_blanks_used"] = str(total_r)
    else:
        kit = db.get(Kit, kid)
        if kit and int(kit.pieces_total or 0) > 0:
            form_prefill["stock_blanks_used"] = str(int(kit.pieces_total))


def _stock_kit_lines_initial_for_template(fp: dict[str, str]) -> list[dict[str, Any]]:
    raw = (fp.get("stock_kit_lines_json") or "").strip()
    if raw:
        try:
            arr = json.loads(raw)
            if isinstance(arr, list) and arr:
                return [dict(x) for x in arr if isinstance(x, dict)]
        except Exception:
            pass
    sk = (fp.get("stock_kit_id") or "").strip()
    if sk.isdigit() and int(sk) > 0:
        bd_raw = (fp.get("stock_breakdown_json") or "").strip()
        breakdown = None
        if bd_raw:
            try:
                breakdown = json.loads(bd_raw)
                if not isinstance(breakdown, dict):
                    breakdown = None
            except Exception:
                breakdown = None
        bu = 0
        if str(fp.get("stock_blanks_used") or "").strip().isdigit():
            bu = int(fp["stock_blanks_used"])
        return [
            {
                "kit_id": int(sk),
                "use_entire": fp.get("stock_use_entire") == "on",
                "blanks_used": bu,
                "breakdown": breakdown,
            }
        ]
    return [{"kit_id": None, "use_entire": False, "blanks_used": 0, "breakdown": None}]


def _visit_master_state_from_prefill(fp: dict[str, str]) -> tuple[list[int], dict[int, str]]:
    vm_on_ids: list[int] = []
    raw = (fp.get("visit_master_on") or "").strip()
    if raw:
        for part in raw.split(","):
            p = part.strip()
            if p.isdigit():
                vm_on_ids.append(int(p))
    vm_pct_str: dict[int, str] = {}
    for key, val in fp.items():
        if not key.startswith("visit_master_pct_"):
            continue
        try:
            mid = int(key.replace("visit_master_pct_", "", 1))
        except ValueError:
            continue
        vm_pct_str[mid] = val
    return vm_on_ids, vm_pct_str


def _master_visit_step1_template_response(
    request: Request,
    *,
    current_user: AuthUser,
    db: Session,
    form_prefill: dict[str, str],
    visit_master_on_ids: list[int],
    visit_master_pct_str: dict[int, str],
    error: str | None = None,
    saved: str | None = None,
    saved_draft_client: bool = False,
    selected_client: Client | None = None,
    default_date: str | None = None,
    status_code: int = 200,
    is_draft: bool = False,
    draft_id: int | None = None,
    draft_readonly: bool = False,
    lock_banner: dict[str, str] | None = None,
    draft_saved: bool = False,
    is_edit: bool = False,
    edit_visit_id: int | None = None,
    cancel_url: str | None = None,
    visit_photos: list[str] | None = None,
    closed_period_confirm_required: bool = False,
):
    performed = (form_prefill.get("performed_date") or "").strip() or (default_date or date.today().isoformat())
    salon_cut_pct = get_salon_cut_pct(db, current_user.id)
    pk = db.get(MaterialPriceCurrent, MaterialType.KANEKALON)
    pku = db.get(MaterialPriceCurrent, MaterialType.KUDRI)
    material_price_per_gram = {
        "kanekalon": float(pk.price_per_gram) if pk else 0.0,
        "kudri": float(pku.price_per_gram) if pku else 0.0,
    }
    cid_prev = _visit_kit_preview_client_id(form_prefill, selected_client)
    own_usage_map: dict[int, dict[str, Any]] = {}
    if is_edit and edit_visit_id:
        from app.visit_kit_own_usage import visit_own_kit_usage_map

        own_usage_map = visit_own_kit_usage_map(db, int(edit_visit_id))

    def _kit_preview(kid: int) -> dict[str, Any] | None:
        return kit_suggest_dict_for_kit_id(
            db,
            kid,
            for_client_id=cid_prev,
            own_usage=own_usage_map.get(int(kid)),
        )

    stock_lines_initial = _stock_kit_lines_initial_for_template(form_prefill)
    stock_kit_lines_preview: list[dict[str, Any] | None] = []
    for item in stock_lines_initial:
        kid = item.get("kit_id")
        try:
            ik = int(kid) if kid is not None else 0
        except (TypeError, ValueError):
            ik = 0
        if ik > 0:
            stock_kit_lines_preview.append(_kit_preview(ik))
        else:
            stock_kit_lines_preview.append(None)
    stock_kit_preview: dict[str, Any] | None = None
    sk_raw = (form_prefill.get("stock_kit_id") or "").strip()
    if sk_raw.isdigit():
        stock_kit_preview = _kit_preview(int(sk_raw))
    extra_stock_kit_preview: dict[str, Any] | None = None
    ex_raw = (form_prefill.get("own_extra_stock_kit_id") or "").strip()
    if ex_raw.isdigit():
        extra_stock_kit_preview = _kit_preview(int(ex_raw))

    line_stock_kit_previews: dict[str, list[dict[str, Any] | None]] = {}
    # line_N_stock_kit_lines_json → превью (на edit — с own_usage) для доп. услуг
    for key, raw in form_prefill.items():
        m = re.match(r"^line_(\d+)_stock_kit_lines_json$", key)
        if not m:
            continue
        idx = m.group(1)
        try:
            arr = json.loads(raw or "[]")
        except Exception:
            arr = []
        previews: list[dict[str, Any] | None] = []
        if isinstance(arr, list):
            for item in arr:
                if not isinstance(item, dict):
                    previews.append(None)
                    continue
                try:
                    ik = int(item.get("kit_id") or 0)
                except (TypeError, ValueError):
                    ik = 0
                previews.append(_kit_preview(ik) if ik > 0 else None)
        line_stock_kit_previews[idx] = previews
    force_visit_multi_masters = UserRole.MASTER not in current_user.roles
    if force_visit_multi_masters:
        form_prefill = dict(form_prefill)
        form_prefill["visit_use_multi_masters"] = "on"
    from app.sale_percent_options import list_sale_percents
    from app.visit_addon_sales import ensure_addon_form_prefill, seller_users

    ensure_addon_form_prefill(form_prefill)
    addon_sellers = [
        {"id": int(u.id), "name": (u.display_name or u.username or "").strip() or f"#{u.id}"}
        for u in seller_users(db)
    ]
    amort_current = (form_prefill.get("amortization_level") or "").strip() or None
    amort_amount_raw = (form_prefill.get("amortization_amount") or "").strip()
    try:
        amort_current_amount = float(amort_amount_raw) if amort_amount_raw else None
    except ValueError:
        amort_current_amount = None
    amort_choices = amortization_choices(db, amort_current, current_amount=amort_current_amount)
    amort_rubles = amortization_rubles_map(db)
    for ch in amort_choices:
        amort_rubles.setdefault(ch.code, float(ch.amount))
    amort_default = amort_choices[0].code if amort_choices else "MIN"
    calc_current = (form_prefill.get("calc_mode_code") or "").strip() or None
    calc_salon_raw = (form_prefill.get("salon_cut_pct_at_time") or "").strip()
    try:
        calc_current_salon = float(calc_salon_raw) if calc_salon_raw else None
    except ValueError:
        calc_current_salon = None
    calc_choices = visit_calc_mode_choices(
        db, calc_current, current_salon_pct=calc_current_salon
    )
    return templates.TemplateResponse(
        "master_visit_step1.html",
        _ctx(
            request,
            current_user=current_user,
            service_catalog=list_master_visit_services_catalog(db),
            masters_for_visit=_masters_for_visit_form(db),
            masters_for_hourly_help=list_masters_for_hourly_work_form(db),
            visit_master_on_ids=visit_master_on_ids,
            visit_master_pct_str=visit_master_pct_str,
            stock_kit_selected_label=_kit_stock_label_from_form(db, form_prefill, "stock_kit_id"),
            stock_kit_reserve_hint=_kit_reserve_hint_from_form(db, form_prefill, "stock_kit_id"),
            extra_stock_kit_selected_label=_kit_stock_label_from_form(db, form_prefill, "own_extra_stock_kit_id"),
            extra_stock_kit_reserve_hint=_kit_reserve_hint_from_form(db, form_prefill, "own_extra_stock_kit_id"),
            stock_kit_preview=stock_kit_preview,
            stock_lines_initial=stock_lines_initial,
            stock_kit_lines_preview=stock_kit_lines_preview,
            line_stock_kit_previews=line_stock_kit_previews,
            extra_stock_kit_preview=extra_stock_kit_preview,
            salon_cut_pct=salon_cut_pct,
            material_price_per_gram_json=json.dumps(material_price_per_gram, ensure_ascii=False),
            mix_complexity_rates_json=json.dumps(mix_rates_meta_json_dict(db), ensure_ascii=False),
            amortization_levels=choices_for_template(amort_choices),
            amortization_levels_json=json.dumps(choices_for_template(amort_choices), ensure_ascii=False),
            amortization_rubles=amort_rubles,
            amortization_rubles_json=json.dumps(amort_rubles, ensure_ascii=False),
            amortization_default_code=amort_default,
            visit_calc_modes=visit_calc_mode_choices_for_template(calc_choices),
            visit_calc_modes_json=json.dumps(
                visit_calc_mode_choices_for_template(calc_choices), ensure_ascii=False
            ),
            correction_catalog_json=json.dumps(
                _zakaz_subcategory_services_map(db, "Коррекция комплекта"),
                ensure_ascii=False,
            ),
            visit_master_level_ru=ru_master_level(current_user.master_level),
            current_user_can_be_visit_master=UserRole.MASTER in current_user.roles,
            force_visit_multi_masters=UserRole.MASTER not in current_user.roles,
            default_date=performed,
            form_prefill=form_prefill,
            addon_sale_percents=list_sale_percents(db),
            addon_sellers=addon_sellers,
            selected_client=selected_client,
            error=error,
            saved=saved,
            saved_draft_client=saved_draft_client,
            is_draft=is_draft,
            draft_id=draft_id,
            draft_readonly=draft_readonly,
            can_delete_draft=_can_delete_visit_draft_flag(db, current_user, draft_id),
            lock_banner=lock_banner,
            draft_saved=draft_saved,
            is_edit=is_edit,
            edit_visit_id=edit_visit_id,
            cancel_url=cancel_url,
            visit_photos=visit_photos or [],
            closed_period_confirm_required=closed_period_confirm_required,
        ),
        status_code=status_code,
    )


async def _draft_form_response_from_error(
    request: Request,
    *,
    current_user: AuthUser,
    db: Session,
    form: Any,
    draft_id: int | None,
    draft_readonly: bool,
    lock_banner: dict[str, str] | None,
    error: str,
    current_photos: tuple[str | None, str | None, str | None] = (None, None, None),
):
    log_user_validation_error(
        _logger,
        request=request,
        route=f"{request.method} {request.url.path}",
        message=error,
        form=form,
        user_id=current_user.id,
        username=current_user.username,
        context="visit",
        extra={"draft_id": draft_id} if draft_id else None,
    )
    fp = collect_form_dict(form)
    fp.update(collect_questionnaire_prefill_from_form(form))
    fp.update(collect_thermo_prefill_from_form(form))
    photo_fp = await save_uploaded_visit_photos_for_prefill(form)
    fp.update(photo_fp)
    apply_photos_to_prefill(
        fp,
        (
            photo_fp.get("photo_1") or (None if fp.get("clear_photo_1") else current_photos[0]),
            photo_fp.get("photo_2") or (None if fp.get("clear_photo_2") else current_photos[1]),
            photo_fp.get("photo_3") or (None if fp.get("clear_photo_3") else current_photos[2]),
        ),
    )
    if not photo_fp and "фото" not in error.lower() and "селфи" not in error.lower():
        # Файлы из input браузер уже сбросил — подсказка, если не удалось сохранить слоты.
        if not any(fp.get(f"photo_{i}") for i in (1, 2, 3)):
            error = f"{error} Фото нужно выбрать заново."
    vm_on_ids, vm_pct_str = _visit_master_state_from_prefill(fp)
    selected_client = None
    eid = (fp.get("existing_client_id") or "").strip()
    try:
        eid_int = parse_int(eid, min=1, field_name="existing_client_id")
    except ValueError:
        eid_int = 0
    if eid_int > 0:
        selected_client = db.get(Client, eid_int)
    return _master_visit_step1_template_response(
        request,
        current_user=current_user,
        db=db,
        form_prefill=fp,
        visit_master_on_ids=vm_on_ids,
        visit_master_pct_str=vm_pct_str,
        selected_client=selected_client,
        error=error,
        status_code=400,
        is_draft=True,
        draft_id=draft_id,
        draft_readonly=draft_readonly,
        lock_banner=lock_banner,
    )


def _can_delete_visit_draft_flag(
    db: Session, current_user: AuthUser, draft_id: int | None
) -> bool:
    if not draft_id:
        return False
    draft = db.get(VisitDraft, int(draft_id))
    if draft is None:
        return False
    return user_can_delete_draft(current_user, draft, db)


def _load_draft_form_context(
    db: Session,
    draft: VisitDraft,
    *,
    current_user: AuthUser,
    acquire_lock: bool,
) -> tuple[dict[str, str], list[int], dict[int, str], Client | None, bool, dict[str, str] | None]:
    lock_banner: dict[str, str] | None = None
    can_edit = user_can_edit_draft(current_user, draft, db)
    readonly = not can_edit
    if acquire_lock and can_edit:
        lock = acquire_draft_lock(db, draft, current_user.id)
        readonly = lock.readonly
        lock_banner = draft_lock_banner_for_holder(lock.lock_holder)
    elif not can_edit:
        readonly = True
        if draft.locked_by_user_id:
            holder = db.get(User, int(draft.locked_by_user_id))
            if holder and int(holder.id) != int(current_user.id):
                lock_banner = draft_lock_banner_for_holder(holder)
    fp = form_dict_from_json(draft.form_json)
    if not fp.get("performed_date") and draft.performed_date:
        tz = get_display_timezone(db)
        local_dt = _utc_naive_to_local(draft.performed_date, tz)
        if local_dt:
            fp["performed_date"] = local_dt.date().isoformat()
    fp.setdefault("existing_client_id", str(draft.client_id))
    fp.setdefault("client_mode", "existing")
    if draft.booking_id:
        fp.setdefault("booking_id", str(draft.booking_id))
    apply_photos_to_prefill(fp, draft_photos_tuple(draft))
    vm_on_ids, vm_pct_str = _visit_master_state_from_prefill(fp)
    client = db.get(Client, int(draft.client_id))
    return fp, vm_on_ids, vm_pct_str, client, readonly, lock_banner


@router.get("/master/visit/new", response_class=HTMLResponse)
def master_visit_new_get(
    request: Request,
    saved: str | None = None,
    booking_id: int | None = None,
    current_user: AuthUser = Depends(
        require_role(UserRole.MASTER, UserRole.ADMIN, UserRole.ADMIN_SUPER)
    ),
    db: Session = Depends(get_db),
):
    saved_draft_client = False
    try:
        vid = parse_int(saved, min=1, field_name="saved") if saved else 0
    except ValueError:
        vid = 0
    if vid > 0:
        v = db.scalar(select(Visit).where(Visit.id == vid).options(selectinload(Visit.client)))
        if v and v.client and not v.client.is_confirmed:
            saved_draft_client = True
    form_prefill: dict[str, str] = {}
    selected_client = None
    default_date = date.today().isoformat()
    if booking_id:
        b = db.scalar(
            select(Booking)
            .where(Booking.id == int(booking_id))
            .options(selectinload(Booking.client), selectinload(Booking.planned_services))
        )
        if b and b.client:
            form_prefill["client_mode"] = "existing"
            form_prefill["existing_client_id"] = str(b.client_id)
            selected_client = b.client
            svc_ids = booking_planned_service_ids(db, b.id)
            if svc_ids:
                form_prefill["service_id"] = str(svc_ids[0])
                import json as _json

                form_prefill["planned_service_ids"] = _json.dumps(svc_ids)
                for i, sid in enumerate(svc_ids):
                    form_prefill[f"line_{i}_service_id"] = str(sid)
            if b.planned_services:
                tz = get_display_timezone(db)
                ps_rows = sorted(
                    list(b.planned_services or []),
                    key=lambda x: (int(x.sort_order or 0), int(x.id or 0)),
                )
                for i, ps in enumerate(ps_rows):
                    if i <= 0:
                        continue
                    if ps.comment:
                        form_prefill[f"line_{i}_comment"] = str(ps.comment)
                    local_start = (
                        planned_start_local_datetime(
                            ps.planned_start_time,
                            booking_planned_date=b.planned_date,
                            tz_name=tz,
                        )
                        if ps.planned_start_time
                        else None
                    )
                    if local_start:
                        form_prefill[f"line_{i}_started_time"] = local_start.strftime("%H:%M")
            elif b.planned_service_id:
                form_prefill["service_id"] = str(b.planned_service_id)
            form_prefill["booking_id"] = str(b.id)
            tz = get_display_timezone(db)
            local_dt = _utc_naive_to_local(b.planned_date, tz) if b.planned_date else None
            if local_dt:
                default_date = local_dt.date().isoformat()
            amt = _amount_hint_from_booking(b)
            if amt:
                form_prefill["amount_from_client"] = amt
            try:
                d = json.loads(b.details_json or "{}")
                if isinstance(d, dict):
                    for k, v2 in d.items():
                        if str(k).startswith("visit_") or str(k).startswith("corr_"):
                            form_prefill[str(k)] = str(v2)
            except Exception:
                pass
            _prefill_visit_stock_kit_from_booking(db, b, form_prefill)
            from app.booking_discount_dialog import apply_booking_discount_to_visit_prefill

            apply_booking_discount_to_visit_prefill(form_prefill, b)

    return _master_visit_step1_template_response(
        request,
        current_user=current_user,
        db=db,
        form_prefill=form_prefill,
        visit_master_on_ids=[current_user.id],
        visit_master_pct_str={},
        selected_client=selected_client,
        saved=saved,
        saved_draft_client=saved_draft_client,
        default_date=default_date,
    )


async def _visit_new_form_error_response(
    request: Request,
    *,
    current_user: AuthUser,
    db: Session,
    form: Any,
    error: str,
    photos: tuple[str | None, str | None, str | None] | None = None,
):
    _log_visit_form_error(
        request,
        ValueError(error),
        current_user=current_user,
        form=form,
        route="POST /master/visit/new",
    )
    fp, vm_on_ids, vm_pct_str = master_visit_step1_prefill_from_form(form)
    fp.update(collect_questionnaire_prefill_from_form(form))
    fp.update(collect_thermo_prefill_from_form(form))
    if photos and any(photos):
        apply_photos_to_prefill(fp, photos)
    else:
        photo_fp = await save_uploaded_visit_photos_for_prefill(form)
        if photo_fp:
            fp.update(photo_fp)
            apply_photos_to_prefill(
                fp,
                (photo_fp.get("photo_1"), photo_fp.get("photo_2"), photo_fp.get("photo_3")),
            )
        elif error != VISIT_PHOTO_REQUIRED_MSG:
            error = f"{error} Фото нужно выбрать заново."
    selected_client = None
    eid = (fp.get("existing_client_id") or "").strip()
    try:
        eid_int = parse_int(eid, min=1, field_name="existing_client_id")
    except ValueError:
        eid_int = 0
    if eid_int > 0:
        selected_client = db.get(Client, eid_int)
    return _master_visit_step1_template_response(
        request,
        current_user=current_user,
        db=db,
        form_prefill=fp,
        visit_master_on_ids=vm_on_ids,
        visit_master_pct_str=vm_pct_str,
        selected_client=selected_client,
        error=error,
        status_code=400,
    )


@router.post("/master/visit/new")
async def master_visit_new_post(
    request: Request,
    current_user: AuthUser = Depends(
        require_role(UserRole.MASTER, UserRole.ADMIN, UserRole.ADMIN_SUPER)
    ),
    db: Session = Depends(get_db),
):
    form = await request.form()
    photos: tuple[str | None, str | None, str | None] | None = None
    try:
        photos, _ = await resolve_visit_photos(form, current=(None, None, None), db=db)
        require_at_least_one_photo(photos)
        booking_id_raw = (form.get("booking_id") or "").strip() if hasattr(form.get("booking_id"), "strip") else str(form.get("booking_id") or "").strip()
        booking_id_val = int(booking_id_raw) if booking_id_raw.isdigit() else None
        has_multi = form_uses_multi_service_lines(form)
        single_master_default_id = (
            current_user.id if UserRole.MASTER in current_user.roles else None
        )
        if has_multi:
            multi = parse_multi_service_visit_form(
                form,
                db=db,
                single_master_default_id=single_master_default_id,
                booking_id=booking_id_val,
            )
            visit = save_visit_with_services(
                db,
                current_user.id,
                multi,
                created_by_label=format_created_by_label(current_user),
                photos=photos,
            )
        else:
            inp = parse_kit_inlay_form(form, single_master_default_id=single_master_default_id)
            from app.visit_addon_sales import parse_addon_sales_from_form

            addon_sales = parse_addon_sales_from_form(form, service_count=1, db=db)
            visit = save_kit_inlay_visit(
                db,
                current_user.id,
                inp,
                created_by_label=format_created_by_label(current_user),
                addon_sales=addon_sales,
                photos=photos,
            )
        bid_raw = str(form.get("booking_id") or "").strip()
        try:
            bid_int = parse_int(bid_raw, min=1, field_name="booking_id")
        except ValueError:
            bid_int = 0
        if bid_int > 0:
            try:
                visit.booking_id = bid_int
                db.commit()
                try_auto_complete_booking(db, bid_int)
                db.commit()
            except Exception:
                db.rollback()
    except ValueError as exc:
        db.rollback()
        return await _visit_new_form_error_response(
            request,
            current_user=current_user,
            db=db,
            form=form,
            error=str(exc),
            photos=photos,
        )
    url = f"/visits/{visit.id}?msg=created"
    client_row = db.get(Client, visit.client_id) if visit.client_id else None
    if client_row and not client_row.is_confirmed:
        url += "&draft_client=1"
    return RedirectResponse(url=url, status_code=303)


@router.get("/master/visit/draft/{draft_id}", response_class=HTMLResponse)
def master_visit_draft_get(
    request: Request,
    draft_id: int,
    draft_saved: str | None = None,
    current_user: AuthUser = Depends(require_role(UserRole.MASTER, UserRole.ADMIN, UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    draft = db.scalar(
        select(VisitDraft)
        .where(VisitDraft.id == int(draft_id), VisitDraft.finalized_visit_id.is_(None))
        .options(selectinload(VisitDraft.participants))
    )
    if not draft or not user_can_view_draft(current_user, draft, db):
        return RedirectResponse("/master/mywork", status_code=303)
    fp, vm_on_ids, vm_pct_str, client, readonly, lock_banner = _load_draft_form_context(
        db, draft, current_user=current_user, acquire_lock=True
    )
    db.commit()
    return _master_visit_step1_template_response(
        request,
        current_user=current_user,
        db=db,
        form_prefill=fp,
        visit_master_on_ids=vm_on_ids,
        visit_master_pct_str=vm_pct_str,
        selected_client=client,
        is_draft=True,
        draft_id=int(draft.id),
        draft_readonly=readonly,
        lock_banner=lock_banner,
        draft_saved=draft_saved == "1",
    )


@router.post("/master/visit/draft")
async def master_visit_draft_create_post(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    try:
        photos, _ = await resolve_visit_photos(form, current=(None, None, None), db=db)
        booking_id_raw = str(form.get("booking_id") or "").strip()
        booking_id_val = int(booking_id_raw) if booking_id_raw.isdigit() else None
        inp = parse_draft_form(form, booking_id=booking_id_val)
        form_dict = collect_form_dict(form)
        draft = save_visit_draft(
            db,
            None,
            inp,
            current_user.id,
            form_dict,
            created_by_label=format_created_by_label(current_user),
        )
        assign_photos(draft, photos)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return await _draft_form_response_from_error(
            request,
            current_user=current_user,
            db=db,
            form=form,
            draft_id=None,
            draft_readonly=False,
            lock_banner=None,
            error=str(exc),
        )
    return RedirectResponse(f"/master/visit/draft/{draft.id}?draft_saved=1", status_code=303)


@router.post("/master/visit/draft/{draft_id}")
async def master_visit_draft_update_post(
    request: Request,
    draft_id: int,
    current_user: AuthUser = Depends(require_assigned_roles(UserRole.MASTER, UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    draft = db.get(VisitDraft, int(draft_id))
    if not draft or not user_can_edit_draft(current_user, draft, db):
        return RedirectResponse("/master/mywork", status_code=303)
    lock = acquire_draft_lock(db, draft, current_user.id)
    lock_banner = draft_lock_banner_for_holder(lock.lock_holder)
    if lock.readonly:
        db.rollback()
        return await _draft_form_response_from_error(
            request,
            current_user=current_user,
            db=db,
            form=form,
            draft_id=int(draft_id),
            draft_readonly=True,
            lock_banner=lock_banner,
            error="Черновик сейчас редактирует другой пользователь.",
            current_photos=draft_photos_tuple(draft),
        )
    try:
        photos, _ = await resolve_visit_photos(form, current=draft_photos_tuple(draft), db=db)
        booking_id_raw = str(form.get("booking_id") or "").strip()
        booking_id_val = int(booking_id_raw) if booking_id_raw.isdigit() else None
        inp = parse_draft_form(form, booking_id=booking_id_val)
        form_dict = collect_form_dict(form)
        draft = save_visit_draft(
            db,
            int(draft_id),
            inp,
            current_user.id,
            form_dict,
            created_by_label=format_created_by_label(current_user),
        )
        assign_photos(draft, photos)
        db.commit()
    except ValueError as exc:
        db.rollback()
        draft_row = db.get(VisitDraft, int(draft_id))
        return await _draft_form_response_from_error(
            request,
            current_user=current_user,
            db=db,
            form=form,
            draft_id=int(draft_id),
            draft_readonly=False,
            lock_banner=None,
            error=str(exc),
            current_photos=draft_photos_tuple(draft_row) if draft_row else (None, None, None),
        )
    return RedirectResponse(f"/master/visit/draft/{draft_id}?draft_saved=1", status_code=303)


@router.post("/master/visit/draft/{draft_id}/finalize")
async def master_visit_draft_finalize_post(
    request: Request,
    draft_id: int,
    current_user: AuthUser = Depends(require_assigned_roles(UserRole.MASTER, UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    draft = db.get(VisitDraft, int(draft_id))
    if not draft or not user_can_edit_draft(current_user, draft, db):
        return RedirectResponse("/master/mywork", status_code=303)
    lock = acquire_draft_lock(db, draft, current_user.id)
    if lock.readonly:
        db.rollback()
        return await _draft_form_response_from_error(
            request,
            current_user=current_user,
            db=db,
            form=form,
            draft_id=int(draft_id),
            draft_readonly=True,
            lock_banner=draft_lock_banner_for_holder(lock.lock_holder),
            error="Черновик сейчас редактирует другой пользователь.",
            current_photos=draft_photos_tuple(draft),
        )
    photos: tuple[str | None, str | None, str | None] | None = None
    try:
        photos, _ = await resolve_visit_photos(form, current=draft_photos_tuple(draft), db=db)
        require_at_least_one_photo(photos)
        booking_id_raw = str(form.get("booking_id") or "").strip()
        booking_id_val = int(booking_id_raw) if booking_id_raw.isdigit() else None
        inp = parse_draft_form(form, booking_id=booking_id_val)
        # Сохраняем актуальные фото на черновике до finalize (на случай ошибки дальше).
        assign_photos(draft, photos)
        visit_id = finalize_visit_draft(
            db,
            int(draft_id),
            inp,
            current_user.id,
            created_by_label=format_created_by_label(current_user),
            photos=photos,
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        return await _draft_form_response_from_error(
            request,
            current_user=current_user,
            db=db,
            form=form,
            draft_id=int(draft_id),
            draft_readonly=False,
            lock_banner=None,
            error=str(exc),
            current_photos=photos or draft_photos_tuple(draft),
        )
    url = f"/visits/{visit_id}?msg=created"
    client_row = db.get(Client, draft.client_id) if draft else None
    if client_row and not client_row.is_confirmed:
        url += "&draft_client=1"
    return RedirectResponse(url=url, status_code=303)


@router.post("/master/visit/draft/{draft_id}/unlock")
def master_visit_draft_unlock_post(
    draft_id: int,
    current_user: AuthUser = Depends(require_assigned_roles(UserRole.MASTER, UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    draft = db.get(VisitDraft, int(draft_id))
    if draft:
        release_draft_lock(db, draft, current_user.id)
        db.commit()
    return RedirectResponse(f"/master/visit/draft/{draft_id}", status_code=303)


@router.post("/master/visit/draft/{draft_id}/delete")
def master_visit_draft_delete_post(
    draft_id: int,
    current_user: AuthUser = Depends(
        require_role(UserRole.MASTER, UserRole.ADMIN, UserRole.ADMIN_SUPER)
    ),
    db: Session = Depends(get_db),
):
    draft = db.get(VisitDraft, int(draft_id))
    if draft is None:
        raise HTTPException(status_code=404, detail="Черновик не найден")
    if draft.finalized_visit_id is not None:
        raise HTTPException(status_code=400, detail="Нельзя удалить финализированный черновик")
    if not user_can_delete_draft(current_user, draft, db):
        raise HTTPException(status_code=403, detail="Недостаточно прав")
    delete_open_visit_draft(db, int(draft_id))
    db.commit()
    return RedirectResponse("/", status_code=303)

