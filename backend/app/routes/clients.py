from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.datastructures import UploadFile
from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.auth import AuthUser, require_admin_super_assigned, require_role
from app.client_validation import (
    CLIENT_AGE_GROUP_OPTIONS,
    client_age_group_label,
    client_db_to_form_dict,
    client_has_any_contact,
    format_client_birth_display,
    format_created_by_label,
    load_client_source_options,
    parse_age_group,
    parse_birth_fields,
    parse_client_source,
    source_extra_option_for_form,
    strip_or_none,
)
from app.client_phone import DuplicateClientPhone, apply_client_phone, find_client_by_normalized_phone
from app.forms_parse import parse_bool
from app.phone_ru import InvalidPhoneError, display_phone, normalize_phone, phone_search_digits
from app.consultation_booking import OPEN_BOOKING_STATUSES
from app.client_notify_history import client_recent_messages
from app.db.models import (
    Booking,
    BookingMaster,
    BookingStatus,
    Client,
    ClientAuditLog,
    ClientNotificationRuleKind,
    ClientThermoTemplate,
    Consultation,
    KitReserve,
    ProductSale,
    ProductSaleKind,
    UserRole,
    Visit,
    VisitKitUsage,
    WorkForInventory,
    WorkForInventoryStaff,
    WorkKind,
)
from app.client_bulk_import import (
    MAX_BULK_CLIENTS,
    MAX_BULK_JSON_BYTES,
    import_single_client_row,
    parse_bulk_clients_json,
    summarize_bulk_client_results,
)
from app.client_export import build_all_clients_csv_bytes
from app.client_marks import apply_client_marks, no_promo_source_label
from app.client_retention import (
    build_retention_report,
    default_retention_periods,
    list_active_masters,
    load_clients_brief,
)
from app.client_status import (
    CLIENT_STATUS_FILTER_OPTIONS,
    CLIENT_STATS_CARD_STATUSES,
    ClientActivity,
    aggregate_client_status_counts,
    client_display_status,
    display_status,
    filter_client_ids_by_status,
    load_client_activities,
    parse_client_status,
    status_hint,
    status_label,
)
from app.booking_status_notify import (
    add_status_rule,
    delete_status_rule,
    ensure_default_status_rules,
    move_status_rule,
    save_status_rules_from_form,
    status_rules_for_ui,
)
from app.client_notifications import (
    DEFAULT_AFTER_TEMPLATE,
    DEFAULT_BEFORE_TEMPLATE,
    KIND_AFTER,
    KIND_BEFORE,
    add_rule,
    booking_link_still_used,
    delete_rule,
    ensure_default_rules,
    get_services_marker,
    move_rule,
    parse_latest_time,
    parse_rule_hours,
    rules_for_ui,
    save_rules_from_form,
    set_services_marker,
)
from app.telegram_link import (
    CHANNEL_MAX,
    CHANNEL_TELEGRAM,
    CHANNEL_VK,
    create_client_link_token,
)
from app.db.session import get_db
from app.display_time import get_display_timezone
from app.audit import diff_fields, write_audit_rows
from app.media_store import get_nonempty_upload, note_media_for_release, save_upload_image
from app.operational_report import list_closed_payroll_periods, resolve_report_dates
from app.time_utils import utcnow_naive
from app.consultation_types import format_types_display
from app.list_master_labels import work_list_master_labels
from app.ui_visit_display import visit_services_catalog_line

_WORK_KIND_LABELS = {
    WorkKind.KIT: "Комплект/Заготовки",
    WorkKind.MIX: "Смешка",
    WorkKind.RUBBER: "Хвосты/резинки",
    WorkKind.KIT_CORRECTION: "Коррекция комплекта",
    WorkKind.OTHER: "Другое",
    WorkKind.HAIR_EXT_PREP: "Подготовка к наращиванию",
}
_SALE_KIND_LABELS = {
    ProductSaleKind.MATERIAL: "Материал",
    ProductSaleKind.KIT: "Комплект",
    ProductSaleKind.RUBBER: "Резинка",
    ProductSaleKind.OTHER: "Другое",
}


def _work_kind_label(kind: WorkKind | object | None) -> str:
    if isinstance(kind, WorkKind):
        return _WORK_KIND_LABELS.get(kind, kind.value)
    if kind is None:
        return "—"
    raw = getattr(kind, "value", kind)
    try:
        return _WORK_KIND_LABELS.get(WorkKind(str(raw)), str(raw))
    except ValueError:
        return str(raw or "—")


def _sale_kind_label(kind: ProductSaleKind | object | None) -> str:
    if isinstance(kind, ProductSaleKind):
        return _SALE_KIND_LABELS.get(kind, kind.value)
    if kind is None:
        return "—"
    raw = getattr(kind, "value", kind)
    try:
        return _SALE_KIND_LABELS.get(ProductSaleKind(str(raw)), str(raw))
    except ValueError:
        return str(raw or "—")


def _sale_description_line(sale: ProductSale) -> str:
    kind = sale.kind
    if kind == ProductSaleKind.MATERIAL:
        return (sale.material_description or "").strip() or "—"
    if kind == ProductSaleKind.KIT:
        kit = sale.kit
        if kit is not None:
            sku = (kit.sku or "").strip()
            title = (kit.title or "").strip()
            if sku and title:
                return f"{sku} — {title}"
            return sku or title or (sale.kit_description or "").strip() or "—"
        return (sale.kit_description or "").strip() or "—"
    if kind == ProductSaleKind.RUBBER:
        return (sale.rubber_description or "").strip() or "—"
    if kind == ProductSaleKind.OTHER:
        return (sale.other_description or "").strip() or "—"
    return "—"
from app.webui import templates, ctx as _ctx


router = APIRouter(prefix="/clients", tags=["clients"])
# GET-алиас: /admin/clients/... -> 308 -> /clients/...
legacy_clients_admin_router = APIRouter(prefix="/admin/clients", tags=["clients-legacy"])


def _redirect_admin_clients_to_canon(request: Request, *, suffix: str = "") -> RedirectResponse:
    suf = (suffix or "").strip()
    if suf and not suf.startswith("/"):
        suf = f"/{suf}"
    new_path = f"/clients{suf}"
    return RedirectResponse(url=str(request.url.replace(path=new_path)), status_code=308)


_CLIENTS_STAFF = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER))
_CLIENTS_ADMINS = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER))
_SUPER_EXPORT = Depends(require_admin_super_assigned())


def _client_contact_preview(row: dict, contact_by_id: dict | None = None) -> str | None:
    shown = display_phone(row.get("phone_normalized"), row.get("phone"))
    if shown:
        return shown
    cid = row.get("contact_client_id")
    if cid and contact_by_id:
        contact = contact_by_id.get(int(cid))
        if contact is not None:
            from app.client_contact import via_contact_preview

            class _Tmp:
                contact_relation = row.get("contact_relation")
                contact_client_id = cid

            preview = via_contact_preview(_Tmp(), contact)  # type: ignore[arg-type]
            phone = display_phone(contact.phone_normalized, contact.phone)
            if preview and phone:
                return f"{preview}, {phone}"
            if preview:
                return preview
    for key in ("telegram", "vk", "instagram", "other_contact"):
        value = str(row.get(key) or "").strip()
        if value:
            return value
    return None


def _phone_field_error(raw: str) -> str | None:
    if not str(raw or "").strip():
        return None
    try:
        normalize_phone(raw)
    except InvalidPhoneError as exc:
        return str(exc)
    return None


def _duplicate_phone_page(request, current_user, form, exc: DuplicateClientPhone, *, is_new: bool, client_id, created_by):
    message = exc.html()
    form = dict(form)
    form["duplicate_contact_client_id"] = str(exc.client_id)
    form["duplicate_contact_client_name"] = exc.client_name
    return _admin_client_form_page(
        request,
        current_user,
        form=form,
        error=message,
        phone_error=message,
        is_new=is_new,
        client_id=client_id,
        created_by_display=created_by,
        status_code=400,
        show_use_as_contact=True,
        duplicate_contact_id=exc.client_id,
        duplicate_contact_name=exc.client_name,
    )


def _admin_client_form_page(
    request: Request,
    current_user: AuthUser,
    *,
    form: dict,
    error: str | None,
    is_new: bool,
    phone_error: str | None = None,
    client_id: int | None = None,
    created_by_display: str | None = None,
    status_code: int = 200,
    contact_warn: str | None = None,
    show_use_as_contact: bool = False,
    duplicate_contact_id: int | None = None,
    duplicate_contact_name: str | None = None,
):
    so = load_client_source_options()
    seo = source_extra_option_for_form(form, so)
    return templates.TemplateResponse(
        "admin_client_form.html",
        _ctx(
            request,
            current_user=current_user,
            is_new=is_new,
            form_action="/clients/new" if is_new else f"/clients/{client_id}/edit",
            page_heading="Новый клиент" if is_new else "Редактирование клиента",
            submit_label="Создать" if is_new else "Сохранить",
            age_options=CLIENT_AGE_GROUP_OPTIONS,
            source_options=so,
            source_extra_option=seo,
            created_by_label=created_by_display,
            form=form,
            error=error,
            phone_error=phone_error,
            contact_warn=contact_warn,
            show_use_as_contact=show_use_as_contact,
            duplicate_contact_id=duplicate_contact_id,
            duplicate_contact_name=duplicate_contact_name,
        ),
        status_code=status_code,
    )


@router.get("/export")
def admin_clients_export_csv(
    _current_user: AuthUser = _SUPER_EXPORT,
    db: Session = Depends(get_db),
):
    """Полный список клиентов в CSV (UTF-8 BOM, `;`) — только суперадмин."""
    body = build_all_clients_csv_bytes(db)
    fn = f"clients_{date.today().isoformat()}.csv"
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fn}"'},
    )


@legacy_clients_admin_router.get("/export")
def admin_clients_export_csv_legacy_redirect(request: Request):
    return _redirect_admin_clients_to_canon(request, suffix="/export")


@router.get("", response_class=HTMLResponse)
def admin_clients(
    request: Request,
    q: str | None = None,
    status: str | None = None,
    created: int | None = None,
    updated: int | None = None,
    no_promo: str | None = None,
    interested_in_training: str | None = None,
    is_student: str | None = None,
    is_model: str | None = None,
    current_user=Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    """Список клиентов (админ + мастер; создание/редактирование — только админ)."""
    q_norm = (q or "").strip()
    status_filter = parse_client_status(status)
    where = []
    if q_norm:
        like = f"%{q_norm}%"
        search_conds = [
            Client.name.ilike(like),
            Client.phone.ilike(like),
            Client.telegram.ilike(like),
            Client.vk.ilike(like),
            Client.instagram.ilike(like),
            Client.other_contact.ilike(like),
        ]
        phone_digits = phone_search_digits(q_norm)
        if phone_digits:
            search_conds.append(Client.phone_normalized.like(f"%{phone_digits}%"))
            owner_ids = list(
                db.scalars(
                    select(Client.id).where(Client.phone_normalized.like(f"%{phone_digits}%")).limit(200)
                ).all()
            )
            if owner_ids:
                search_conds.append(Client.contact_client_id.in_(owner_ids))
        where.append(or_(*search_conds))
    if status_filter is not None:
        matched_ids = filter_client_ids_by_status(db, status_filter)
        if not matched_ids:
            where.append(Client.id == -1)
        else:
            where.append(Client.id.in_(matched_ids))
    mark_filters = {
        "no_promo": parse_bool(no_promo),
        "interested_in_training": parse_bool(interested_in_training),
        "is_student": parse_bool(is_student),
        "is_model": parse_bool(is_model),
    }
    if mark_filters["no_promo"]:
        where.append(Client.no_promo.is_(True))
    if mark_filters["interested_in_training"]:
        where.append(Client.interested_in_training.is_(True))
    if mark_filters["is_student"]:
        where.append(Client.is_student.is_(True))
    if mark_filters["is_model"]:
        where.append(Client.is_model.is_(True))

    # One row per visit in the join; sum 1 only for real, non-cancelled visits
    visits_count = func.coalesce(func.sum(case((Visit.is_cancelled.is_(False), 1), else_=0)), 0)

    has_active_booking = func.coalesce(
        func.max(case((Booking.status.in_(OPEN_BOOKING_STATUSES), 1), else_=0)),
        0,
    ).label("has_active_booking")

    stmt = (
        select(
            Client.id.label("id"),
            Client.name.label("name"),
            Client.is_confirmed.label("is_confirmed"),
            Client.is_blacklisted.label("is_blacklisted"),
            Client.no_promo.label("no_promo"),
            Client.interested_in_training.label("interested_in_training"),
            Client.is_student.label("is_student"),
            Client.is_model.label("is_model"),
            Client.phone.label("phone"),
            Client.phone_normalized.label("phone_normalized"),
            Client.telegram.label("telegram"),
            Client.vk.label("vk"),
            Client.instagram.label("instagram"),
            Client.other_contact.label("other_contact"),
            Client.contact_client_id.label("contact_client_id"),
            Client.contact_relation.label("contact_relation"),
            visits_count.label("visits_count"),
            has_active_booking,
        )
        .select_from(Client)
        .join(Visit, Visit.client_id == Client.id, isouter=True)
        .join(Booking, Booking.client_id == Client.id, isouter=True)
        .where(*where)
        .group_by(
            Client.id,
            Client.name,
            Client.is_confirmed,
            Client.is_blacklisted,
            Client.no_promo,
            Client.interested_in_training,
            Client.is_student,
            Client.is_model,
            Client.phone,
            Client.phone_normalized,
            Client.telegram,
            Client.vk,
            Client.instagram,
            Client.other_contact,
            Client.contact_client_id,
            Client.contact_relation,
        )
        .order_by(Client.name.asc())
        .limit(500)
    )
    rows = list(db.execute(stmt).mappings().all())
    contact_ids = {
        int(r["contact_client_id"])
        for r in rows
        if r.get("contact_client_id") is not None
    }
    contact_by_id: dict[int, Client] = {}
    if contact_ids:
        contact_by_id = {
            int(c.id): c
            for c in db.scalars(select(Client).where(Client.id.in_(contact_ids))).all()
        }
    acts = load_client_activities(db, [int(r["id"]) for r in rows])
    enriched = []
    for r in rows:
        row = dict(r)
        act = acts.get(int(row["id"]), ClientActivity(dates=()))
        st = display_status(is_blacklisted=bool(row.get("is_blacklisted")), activity=act)
        row["status"] = st
        row["status_label"] = status_label(st)
        row["contact_preview"] = _client_contact_preview(row, contact_by_id)
        enriched.append(row)
    created_ok = db.get(Client, created) if created is not None else None
    updated_ok = db.get(Client, updated) if updated is not None else None
    return templates.TemplateResponse(
        "admin_clients.html",
        _ctx(
            request,
            current_user=current_user,
            rows=enriched,
            q=q_norm,
            status_filter=status_filter.value if status_filter else "",
            status_filter_options=[
                {"value": s.value, "label": status_label(s), "hint": status_hint(s)}
                for s in CLIENT_STATUS_FILTER_OPTIONS
            ],
            created_ok=created_ok,
            updated_ok=updated_ok,
            mark_filters=mark_filters,
        ),
    )


def _retention_period_params(
    db: Session,
    *,
    report_mode: str | None,
    period_id: str | None,
    df: str | None,
    dt: str | None,
    default_from: date,
    default_to: date,
) -> tuple[date, date, int | None, str]:
    return resolve_report_dates(
        db,
        report_mode=report_mode,
        period_id_raw=period_id,
        df_raw=df or default_from.isoformat(),
        dt_raw=dt or default_to.isoformat(),
        month_start=default_from,
        today=default_to,
    )


def _retention_query_base(
    *,
    visit_mode: str,
    visit_period_id: int | None,
    vdf: date,
    vdt: date,
    return_mode: str,
    return_period_id: int | None,
    rdf: date,
    rdt: date,
    master_id: int | None,
) -> dict[str, str]:
    p: dict[str, str] = {
        "visit_mode": visit_mode,
        "vdf": vdf.isoformat(),
        "vdt": vdt.isoformat(),
        "return_mode": return_mode,
        "rdf": rdf.isoformat(),
        "rdt": rdt.isoformat(),
    }
    if visit_mode == "payroll_period" and visit_period_id is not None:
        p["visit_period_id"] = str(visit_period_id)
    if return_mode == "payroll_period" and return_period_id is not None:
        p["return_period_id"] = str(return_period_id)
    if master_id is not None:
        p["master_id"] = str(master_id)
    return p


@router.get("/stats", response_class=HTMLResponse)
def admin_clients_stats(
    request: Request,
    current_user=Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    total = int(db.scalar(select(func.count()).select_from(Client)) or 0)
    counts = aggregate_client_status_counts(db)
    cards = [
        {
            "status": s.value,
            "label": status_label(s),
            "hint": status_hint(s),
            "count": int(counts.get(s, 0)),
            "url": f"/clients?status={s.value}",
        }
        for s in CLIENT_STATS_CARD_STATUSES
    ]
    return templates.TemplateResponse(
        "admin_clients_stats.html",
        _ctx(
            request,
            current_user=current_user,
            total_clients=total,
            cards=cards,
        ),
    )


def _client_notifications_page(
    request: Request,
    *,
    current_user: AuthUser,
    db: Session,
    error: str | None = None,
    info: str | None = None,
    memo_delete: dict | None = None,
    digit_field_errors: dict[str, str] | None = None,
    reply_digits_form: list[dict] | None = None,
):
    # Дефолты только при совсем пустой таблице (первый заход), не после ручной очистки.
    from app.client_reply_digits import ensure_default_reply_digits, reply_digits_for_ui

    created_defaults = ensure_default_rules(db)
    created_defaults = ensure_default_status_rules(db) or created_defaults
    created_defaults = ensure_default_reply_digits(db) or created_defaults
    if created_defaults:
        db.commit()
    rules = rules_for_ui(db)
    status_ui = status_rules_for_ui(db)
    from app.client_bot_replies import bot_replies_for_ui, ensure_bot_reply_templates
    from app.settings import get_settings
    from app.studio_template_variables import ensure_builtin_studio_variables, variables_for_ui

    changed = ensure_builtin_studio_variables(db)
    changed = ensure_bot_reply_templates(db) or changed
    if changed:
        db.commit()
    var_ui = variables_for_ui(db)
    from app.care_memos import care_memos_for_ui

    return templates.TemplateResponse(
        "admin_client_notifications.html",
        _ctx(
            request,
            current_user=current_user,
            before_rules=rules["before"],
            after_rules=rules["after"],
            status_rules=status_ui["rules"],
            status_free=status_ui["free_statuses"],
            services_marker=get_services_marker(db),
            studio_builtins=var_ui["builtins"],
            studio_custom=var_ui["custom"],
            template_palette=var_ui["palette"],
            booking_link_warning=booking_link_still_used(db),
            video_max_mb=get_settings().studio_route_video_max_mb,
            bot_replies=bot_replies_for_ui(db),
            reply_digits=reply_digits_form if reply_digits_form is not None else reply_digits_for_ui(db),
            digit_field_errors=digit_field_errors or {},
            care_memos=care_memos_for_ui(db),
            memo_delete=memo_delete,
            error=error,
            info=info,
        ),
    )


@router.get("/notifications", response_class=HTMLResponse)
def admin_client_notifications(
    request: Request,
    msg: str | None = None,
    err: str | None = None,
    memo_confirm: int | None = None,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    error = None
    info = None
    if err == "invalid":
        error = "Проверьте часы и текст шаблона."
    elif err == "marker":
        error = "Маркер списка услуг задан некорректно."
    elif err == "missing":
        error = "Правило не найдено."
    elif err == "limit":
        error = "Достигнут лимит правил этого типа."
    elif msg == "saved":
        info = "Настройки уведомлений сохранены."
    elif msg == "added":
        info = "Правило добавлено."
    elif msg == "deleted":
        info = "Правило удалено."
    elif msg == "moved":
        info = "Порядок обновлён."
    elif msg == "vars_saved":
        info = "Переменные студии сохранены."
    elif msg == "var_added":
        info = "Своя переменная добавлена."
    elif msg == "var_deleted":
        info = "Своя переменная удалена."
    elif msg == "video_saved":
        info = "Видео «Как нас найти» сохранено."
    elif msg == "video_cleared":
        info = "Видео удалено."
    elif msg == "bot_replies":
        info = "Тексты ответов бота сохранены."
    elif msg == "digits_saved":
        info = "Цифры ответов сохранены."
    elif msg == "digits_changed":
        from app.client_reply_digits import DIGITS_CHANGED_WARNING

        info = DIGITS_CHANGED_WARNING
    elif msg == "memo_saved":
        info = "Памятка сохранена."
    elif msg == "memo_deleted":
        info = "Памятка удалена."
    if err and err not in ("invalid", "marker", "missing", "limit") and error is None:
        error = err
    memo_delete = None
    if memo_confirm:
        from app.care_memos import memo_delete_preview

        memo_delete = memo_delete_preview(db, int(memo_confirm))
    resp = _client_notifications_page(
        request,
        current_user=current_user,
        db=db,
        error=error,
        info=info,
        memo_delete=memo_delete,
    )
    return resp


@router.get("/mailings", response_class=HTMLResponse)
def admin_client_mailings(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
):
    return templates.TemplateResponse(
        "admin_client_mailings.html",
        _ctx(request, current_user=current_user, help_page_id="clients_mailings"),
    )


@router.post("/notifications/admin-chat/code")
@router.post("/notifications/admin-chat/unlink")
@router.post("/notifications/admin-chat/test")
def admin_client_notifications_admin_chat_legacy(
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
):
    return RedirectResponse(url="/studio/notifications", status_code=303)


@router.post("/notifications/save")
async def admin_client_notifications_save(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    try:
        set_services_marker(db, str(form.get("services_marker") or ""), user_id=current_user.id)
        before_ids = form.getlist("before_id") if hasattr(form, "getlist") else []
        before_hours = form.getlist("before_hours") if hasattr(form, "getlist") else []
        before_templates = form.getlist("before_template") if hasattr(form, "getlist") else []
        before_enabled = [
            "1" if form.get(f"before_enabled_{rid}") else "0" for rid in before_ids
        ]
        save_rules_from_form(
            db,
            kind=KIND_BEFORE,
            ids=before_ids,
            hours_list=before_hours,
            templates=before_templates,
            enabled_flags=before_enabled,
        )
        after_ids = form.getlist("after_id") if hasattr(form, "getlist") else []
        after_hours = form.getlist("after_hours") if hasattr(form, "getlist") else []
        after_latest = form.getlist("after_latest") if hasattr(form, "getlist") else []
        after_templates = form.getlist("after_template") if hasattr(form, "getlist") else []
        after_enabled = [
            "1" if form.get(f"after_enabled_{rid}") else "0" for rid in after_ids
        ]
        after_memo = [
            "1" if form.get(f"after_memo_{rid}") else "0" for rid in after_ids
        ]
        save_rules_from_form(
            db,
            kind=KIND_AFTER,
            ids=after_ids,
            hours_list=after_hours,
            templates=after_templates,
            enabled_flags=after_enabled,
            latest_times=after_latest,
            memo_flags=after_memo,
        )
        status_ids = form.getlist("status_id") if hasattr(form, "getlist") else []
        status_values = form.getlist("status_value") if hasattr(form, "getlist") else []
        status_templates = form.getlist("status_template") if hasattr(form, "getlist") else []
        status_enabled = ["1" if form.get(f"status_enabled_{rid}") else "0" for rid in status_ids]
        status_memo = ["1" if form.get(f"status_memo_{rid}") else "0" for rid in status_ids]
        save_status_rules_from_form(
            db,
            ids=status_ids,
            statuses=status_values,
            templates=status_templates,
            enabled_flags=status_enabled,
            memo_flags=status_memo,
        )
        db.commit()
    except ValueError as e:
        db.rollback()
        msg = str(e) or "invalid"
        if "Маркер" in msg:
            return RedirectResponse(url="/clients/notifications?err=marker", status_code=303)
        return RedirectResponse(
            url=f"/clients/notifications?err={quote(msg)}",
            status_code=303,
        )
    return RedirectResponse(url="/clients/notifications?msg=saved", status_code=303)


def _memo_err(exc: Exception) -> RedirectResponse:
    return RedirectResponse(url=f"/clients/notifications?err={quote(str(exc))}", status_code=303)


@router.post("/notifications/memos/add")
async def admin_care_memo_add(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.care_memos import create_care_memo
    from app.media_store import get_nonempty_upload

    form = await request.form()
    try:
        await create_care_memo(db, name=form.get("name"), upload=get_nonempty_upload(form, "file"))
        db.commit()
    except ValueError as e:
        db.rollback()
        return _memo_err(e)
    return RedirectResponse(url="/clients/notifications?msg=memo_saved", status_code=303)


@router.post("/notifications/memos/{memo_id}/rename")
async def admin_care_memo_rename(
    memo_id: int,
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.care_memos import rename_care_memo

    form = await request.form()
    try:
        rename_care_memo(db, memo_id, form.get("name"))
        db.commit()
    except ValueError as e:
        db.rollback()
        return _memo_err(e)
    return RedirectResponse(url="/clients/notifications?msg=memo_saved", status_code=303)


@router.post("/notifications/memos/{memo_id}/replace")
async def admin_care_memo_replace(
    memo_id: int,
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.care_memos import replace_care_memo_file
    from app.media_store import get_nonempty_upload

    form = await request.form()
    try:
        await replace_care_memo_file(db, memo_id, get_nonempty_upload(form, "file"))
        db.commit()
    except ValueError as e:
        db.rollback()
        return _memo_err(e)
    return RedirectResponse(url="/clients/notifications?msg=memo_saved", status_code=303)


@router.post("/notifications/memos/{memo_id}/delete")
async def admin_care_memo_delete(
    memo_id: int,
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.care_memos import CareMemoInUse, delete_care_memo

    form = await request.form()
    confirmed = str(form.get("confirm") or "").strip() == "1"
    try:
        delete_care_memo(db, memo_id, confirmed=confirmed)
        db.commit()
    except CareMemoInUse:
        db.rollback()
        return RedirectResponse(url=f"/clients/notifications?memo_confirm={int(memo_id)}", status_code=303)
    except ValueError as e:
        db.rollback()
        return _memo_err(e)
    return RedirectResponse(url="/clients/notifications?msg=memo_deleted", status_code=303)


@router.post("/notifications/add")
async def admin_client_notifications_add(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    kind_raw = str(form.get("kind") or "").strip()
    try:
        kind = ClientNotificationRuleKind(kind_raw)
    except ValueError:
        return RedirectResponse(url="/clients/notifications?err=invalid", status_code=303)
    try:
        hours = parse_rule_hours(form.get("hours"), kind=kind)
        latest = parse_latest_time(form.get("latest_time")) if kind == KIND_AFTER else None
        template = DEFAULT_BEFORE_TEMPLATE if kind == KIND_BEFORE else DEFAULT_AFTER_TEMPLATE
        add_rule(db, kind=kind, hours=hours, template=template, latest_time=latest)
        db.commit()
    except ValueError as e:
        db.rollback()
        msg = str(e) or "invalid"
        if "Не больше" in msg:
            return RedirectResponse(url="/clients/notifications?err=limit", status_code=303)
        return RedirectResponse(
            url=f"/clients/notifications?err={quote(msg)}",
            status_code=303,
        )
    return RedirectResponse(url="/clients/notifications?msg=added", status_code=303)


@router.post("/notifications/delete")
async def admin_client_notifications_delete(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    try:
        delete_rule(db, int(str(form.get("rule_id") or "0")))
        db.commit()
    except (ValueError, TypeError):
        db.rollback()
        return RedirectResponse(url="/clients/notifications?err=missing", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=deleted", status_code=303)


@router.post("/notifications/move")
async def admin_client_notifications_move(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    try:
        move_rule(db, int(str(form.get("rule_id") or "0")), direction=str(form.get("direction") or ""))
        db.commit()
    except (ValueError, TypeError):
        db.rollback()
        return RedirectResponse(url="/clients/notifications?err=missing", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=moved", status_code=303)


@router.post("/notifications/status-rules/add")
async def admin_status_notify_add(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    try:
        add_status_rule(db, form.get("status"))
        db.commit()
    except ValueError as e:
        db.rollback()
        msg = str(e) or "invalid"
        return RedirectResponse(url=f"/clients/notifications?err={quote(msg)}", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=added", status_code=303)


@router.post("/notifications/status-rules/delete")
async def admin_status_notify_delete(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    try:
        delete_status_rule(db, int(str(form.get("status_rule_id") or "0")))
        db.commit()
    except (ValueError, TypeError):
        db.rollback()
        return RedirectResponse(url="/clients/notifications?err=missing", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=deleted", status_code=303)


@router.post("/notifications/status-rules/move")
async def admin_status_notify_move(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    try:
        move_status_rule(
            db,
            int(str(form.get("status_rule_id") or "0")),
            direction=str(form.get("direction") or ""),
        )
        db.commit()
    except (ValueError, TypeError):
        db.rollback()
        return RedirectResponse(url="/clients/notifications?err=missing", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=moved", status_code=303)


@router.post("/notifications/variables/builtin")
async def admin_client_notifications_variables_builtin(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.studio_template_variables import BUILTIN_KINDS, KIND_VIDEO, save_builtin_values

    form = await request.form()
    values = {
        key: str(form.get(f"builtin_{key}") or "")
        for key, kind in BUILTIN_KINDS.items()
        if kind != KIND_VIDEO
    }
    try:
        save_builtin_values(db, values, user_id=current_user.id)
        db.commit()
    except ValueError as e:
        db.rollback()
        return RedirectResponse(url=f"/clients/notifications?err={quote(str(e))}", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=vars_saved", status_code=303)


@router.post("/notifications/variables/video")
async def admin_client_notifications_variables_video(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.studio_template_variables import clear_route_video, save_route_video

    form = await request.form()
    try:
        if parse_bool(form.get("clear")):
            clear_route_video(db, user_id=current_user.id)
            db.commit()
            return RedirectResponse(url="/clients/notifications?msg=video_cleared", status_code=303)
        upload = get_nonempty_upload(form, "video")
        if upload is None:
            raise ValueError("Выберите файл видео (mp4, mov или webm).")
        await save_route_video(db, upload, user_id=current_user.id)
        db.commit()
    except ValueError as e:
        db.rollback()
        return RedirectResponse(url=f"/clients/notifications?err={quote(str(e))}", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=video_saved", status_code=303)


@router.post("/notifications/variables/custom/add")
async def admin_client_notifications_variables_add(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.studio_template_variables import add_custom_variable

    form = await request.form()
    try:
        add_custom_variable(
            db,
            str(form.get("key") or ""),
            str(form.get("value") or ""),
            user_id=current_user.id,
        )
        db.commit()
    except ValueError as e:
        db.rollback()
        return RedirectResponse(url=f"/clients/notifications?err={quote(str(e))}", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=var_added", status_code=303)


@router.post("/notifications/variables/custom/save")
async def admin_client_notifications_variables_save(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.studio_template_variables import update_custom_variable

    form = await request.form()
    try:
        update_custom_variable(
            db,
            str(form.get("key") or ""),
            str(form.get("value") or ""),
            user_id=current_user.id,
        )
        db.commit()
    except ValueError as e:
        db.rollback()
        return RedirectResponse(url=f"/clients/notifications?err={quote(str(e))}", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=vars_saved", status_code=303)


@router.post("/notifications/variables/custom/delete")
async def admin_client_notifications_variables_delete(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.studio_template_variables import delete_variable

    form = await request.form()
    try:
        delete_variable(db, str(form.get("key") or ""))
        db.commit()
    except ValueError as e:
        db.rollback()
        return RedirectResponse(url=f"/clients/notifications?err={quote(str(e))}", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=var_deleted", status_code=303)


@router.post("/notifications/reply-digits")
async def admin_client_notifications_reply_digits(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.client_reply_digits import (
        ACTION_ORDER,
        ACTION_TITLES,
        DigitConflictError,
        DEFAULT_HINT_LABELS,
        HINT_MEMBERSHIP_NOTE,
        save_reply_digits_from_form,
    )

    form = await request.form()
    actions = list(ACTION_ORDER)
    digits = [form.get(f"digit_{action}") for action in actions]
    enabled = ["1" if form.get(f"digit_enabled_{action}") else "0" for action in actions]
    labels = [form.get(f"digit_label_{action}") for action in actions]
    try:
        changed = save_reply_digits_from_form(
            db,
            actions=actions,
            digits=digits,
            enabled_flags=enabled,
            labels=labels,
        )
        db.commit()
    except DigitConflictError as e:
        db.rollback()
        form_rows = []
        for action, digit, en, label in zip(actions, digits, enabled, labels, strict=True):
            form_rows.append(
                {
                    "action": action,
                    "title": ACTION_TITLES.get(action, action),
                    "digit": str(digit or ""),
                    "is_enabled": str(en) == "1",
                    "hint_label": str(label or DEFAULT_HINT_LABELS.get(action, "")),
                    "hint_membership": HINT_MEMBERSHIP_NOTE.get(action, ""),
                }
            )
        return _client_notifications_page(
            request,
            current_user=current_user,
            db=db,
            error=str(e),
            digit_field_errors=e.field_errors,
            reply_digits_form=form_rows,
        )
    except ValueError as e:
        db.rollback()
        return RedirectResponse(url=f"/clients/notifications?err={quote(str(e))}", status_code=303)
    msg = "digits_changed" if changed else "digits_saved"
    return RedirectResponse(url=f"/clients/notifications?msg={msg}", status_code=303)


@router.post("/notifications/bot-replies")
async def admin_client_notifications_bot_replies(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    from app.client_bot_replies import BOT_REPLY_LABELS, save_bot_reply_templates

    form = await request.form()
    values = {key: str(form.get(f"bot_{key}") or "") for key, _label in BOT_REPLY_LABELS}
    try:
        save_bot_reply_templates(db, values, user_id=current_user.id)
        db.commit()
    except ValueError as e:
        db.rollback()
        return RedirectResponse(url=f"/clients/notifications?err={quote(str(e))}", status_code=303)
    return RedirectResponse(url="/clients/notifications?msg=bot_replies", status_code=303)


@router.get("/stats/retention", response_class=HTMLResponse)
def admin_clients_retention(
    request: Request,
    visit_mode: str | None = Query(None),
    visit_period_id: str | None = Query(None),
    vdf: str | None = Query(None),
    vdt: str | None = Query(None),
    return_mode: str | None = Query(None),
    return_period_id: str | None = Query(None),
    rdf: str | None = Query(None),
    rdt: str | None = Query(None),
    master_id: str | None = Query(None),
    current_user=Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    closed_periods = list_closed_payroll_periods(db)
    def_vf, def_vt, def_rf, def_rt = default_retention_periods()
    visit_d0, visit_d1, visit_sel_pid, visit_rmode = _retention_period_params(
        db,
        report_mode=visit_mode,
        period_id=visit_period_id,
        df=vdf,
        dt=vdt,
        default_from=def_vf,
        default_to=def_vt,
    )
    ret_d0, ret_d1, ret_sel_pid, ret_rmode = _retention_period_params(
        db,
        report_mode=return_mode,
        period_id=return_period_id,
        df=rdf,
        dt=rdt,
        default_from=def_rf,
        default_to=def_rt,
    )

    masters = list_active_masters(db)
    filter_mid: int | None = None
    if master_id and str(master_id).strip().isdigit():
        mid = int(str(master_id).strip())
        if any(int(m.id) == mid for m in masters):
            filter_mid = mid

    report = build_retention_report(
        db,
        visit_from=visit_d0,
        visit_to=visit_d1,
        return_from=ret_d0,
        return_to=ret_d1,
        filter_master_id=filter_mid,
    )
    q_base = _retention_query_base(
        visit_mode=visit_rmode,
        visit_period_id=visit_sel_pid,
        vdf=visit_d0,
        vdt=visit_d1,
        return_mode=ret_rmode,
        return_period_id=ret_sel_pid,
        rdf=ret_d0,
        rdt=ret_d1,
        master_id=filter_mid,
    )

    def lost_url(*, cohort: str, row_master_id: int | None = None) -> str:
        p = dict(q_base)
        p["cohort"] = cohort
        if row_master_id is not None:
            p["master_id"] = str(row_master_id)
        elif filter_mid is None and "master_id" in p:
            del p["master_id"]
        return "/clients/stats/retention/lost?" + urlencode(p)

    master_rows = [
        {
            "master_id": row.master_id,
            "display_name": row.display_name,
            "slice": row.slice,
            "lost_total_url": lost_url(cohort="total", row_master_id=row.master_id),
            "lost_new_url": lost_url(cohort="new", row_master_id=row.master_id),
        }
        for row in report.by_master
    ]

    return templates.TemplateResponse(
        "admin_clients_retention.html",
        _ctx(
            request,
            current_user=current_user,
            closed_periods=closed_periods,
            masters=masters,
            visit_mode=visit_rmode,
            visit_period_id=visit_sel_pid,
            form_vdf=visit_d0.isoformat(),
            form_vdt=visit_d1.isoformat(),
            return_mode=ret_rmode,
            return_period_id=ret_sel_pid,
            form_rdf=ret_d0.isoformat(),
            form_rdt=ret_d1.isoformat(),
            filter_master_id=filter_mid,
            company=report.company,
            company_lost_total_url=lost_url(cohort="total", row_master_id=filter_mid),
            company_lost_new_url=lost_url(cohort="new", row_master_id=filter_mid),
            master_rows=master_rows,
            visit_label=f"{visit_d0.isoformat()} — {visit_d1.isoformat()}",
            return_label=f"{ret_d0.isoformat()} — {ret_d1.isoformat()}",
        ),
    )


@router.get("/stats/retention/lost", response_class=HTMLResponse)
def admin_clients_retention_lost(
    request: Request,
    cohort: str | None = Query("total"),
    visit_mode: str | None = Query(None),
    visit_period_id: str | None = Query(None),
    vdf: str | None = Query(None),
    vdt: str | None = Query(None),
    return_mode: str | None = Query(None),
    return_period_id: str | None = Query(None),
    rdf: str | None = Query(None),
    rdt: str | None = Query(None),
    master_id: str | None = Query(None),
    current_user=Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    def_vf, def_vt, def_rf, def_rt = default_retention_periods()
    visit_d0, visit_d1, visit_sel_pid, visit_rmode = _retention_period_params(
        db,
        report_mode=visit_mode,
        period_id=visit_period_id,
        df=vdf,
        dt=vdt,
        default_from=def_vf,
        default_to=def_vt,
    )
    ret_d0, ret_d1, ret_sel_pid, ret_rmode = _retention_period_params(
        db,
        report_mode=return_mode,
        period_id=return_period_id,
        df=rdf,
        dt=rdt,
        default_from=def_rf,
        default_to=def_rt,
    )
    masters = list_active_masters(db)
    filter_mid: int | None = None
    master_name: str | None = None
    if master_id and str(master_id).strip().isdigit():
        mid = int(str(master_id).strip())
        for m in masters:
            if int(m.id) == mid:
                filter_mid = mid
                master_name = m.display_name
                break

    report = build_retention_report(
        db,
        visit_from=visit_d0,
        visit_to=visit_d1,
        return_from=ret_d0,
        return_to=ret_d1,
        filter_master_id=filter_mid,
    )
    cohort_key = (cohort or "total").strip().lower()
    if cohort_key not in ("total", "new"):
        cohort_key = "total"
    lost_ids = report.company_lost_new_ids if cohort_key == "new" else report.company_lost_total_ids

    clients = load_clients_brief(db, lost_ids)
    acts = load_client_activities(db, [int(c.id) for c in clients])
    rows = []
    for c in clients:
        act = acts.get(int(c.id), ClientActivity(dates=()))
        rows.append(
            {
                "id": int(c.id),
                "name": c.name,
                "phone": display_phone(c.phone_normalized, c.phone),
                "last_visit": act.last.isoformat() if act.last else "",
                "visits": act.count,
            }
        )

    back_q = _retention_query_base(
        visit_mode=visit_rmode,
        visit_period_id=visit_sel_pid,
        vdf=visit_d0,
        vdt=visit_d1,
        return_mode=ret_rmode,
        return_period_id=ret_sel_pid,
        rdf=ret_d0,
        rdt=ret_d1,
        master_id=filter_mid,
    )
    return templates.TemplateResponse(
        "admin_clients_retention_lost.html",
        _ctx(
            request,
            current_user=current_user,
            cohort=cohort_key,
            master_name=master_name,
            rows=rows,
            visit_label=f"{visit_d0.isoformat()} — {visit_d1.isoformat()}",
            return_label=f"{ret_d0.isoformat()} — {ret_d1.isoformat()}",
            back_url="/clients/stats/retention?" + urlencode(back_q),
        ),
    )


def _clients_bulk_import_page(
    request: Request,
    current_user: AuthUser,
    *,
    results,
    top_error: str | None,
    payload_prefill: str,
    status_code: int = 200,
):
    summary = summarize_bulk_client_results(results) if results is not None else None
    return templates.TemplateResponse(
        "admin_clients_bulk_import.html",
        _ctx(
            request,
            current_user=current_user,
            results=results,
            summary=summary,
            top_error=top_error,
            payload_prefill=payload_prefill,
            max_bytes=MAX_BULK_JSON_BYTES,
            max_clients=MAX_BULK_CLIENTS,
        ),
        status_code=status_code,
    )


@router.get("/bulk-import", response_class=HTMLResponse)
def admin_clients_bulk_import_get(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN_SUPER)),
):
    return _clients_bulk_import_page(
        request,
        current_user,
        results=None,
        top_error=None,
        payload_prefill="",
    )


@router.post("/bulk-import", response_class=HTMLResponse)
async def admin_clients_bulk_import_post(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    payload = str(form.get("payload") or "")
    try:
        rows = parse_bulk_clients_json(payload)
    except ValueError as exc:
        return _clients_bulk_import_page(
            request,
            current_user,
            results=None,
            top_error=str(exc),
            payload_prefill=payload,
            status_code=400,
        )
    reserved: set[str] = set()
    results = []
    for index, row in enumerate(rows, start=1):
        results.append(
            import_single_client_row(
                db,
                row,
                reserved_phones=reserved,
                changed_by_user_id=current_user.id,
                line=index,
            )
        )
    return _clients_bulk_import_page(
        request,
        current_user,
        results=results,
        top_error=None,
        payload_prefill=payload,
    )


@router.get("/new", response_class=HTMLResponse)
def admin_client_new_get(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER)),
):
    return _admin_client_form_page(
        request,
        current_user,
        form={},
        error=None,
        is_new=True,
    )


@router.post("/new")
@legacy_clients_admin_router.post("/new")
async def admin_client_new_post(
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    form_raw = await request.form()
    form = {k: form_raw.get(k) for k in form_raw.keys() if not isinstance(form_raw.get(k), UploadFile)}
    err: str | None = None

    name = (str(form.get("name") or "")).strip()
    phone = str(form.get("phone") or "")
    telegram = str(form.get("telegram") or "")
    vk = str(form.get("vk") or "")
    instagram = str(form.get("instagram") or "")
    other_contact = str(form.get("other_contact") or "")
    source = str(form.get("source") or "")
    source_other = str(form.get("source_other") or "")
    comment = str(form.get("comment") or "")
    mark_draft = str(form.get("mark_draft") or "")

    contact_client_id_raw = str(form.get("contact_client_id") or "")
    contact_relation_raw = str(form.get("contact_relation") or "")
    phone_error = _phone_field_error(phone)
    if not name:
        err = "Укажите имя клиента."
    elif phone_error:
        err = phone_error
    elif not client_has_any_contact(
        phone, telegram, vk, instagram, other_contact, contact_client_id=contact_client_id_raw
    ):
        err = "Нужен хотя бы один контакт: телефон, соцсеть или контактное лицо."

    bd_raw = str(form.get("birth_day") or "")
    bm_raw = str(form.get("birth_month") or "")
    by_raw = str(form.get("birth_year") or "")
    age_raw = str(form.get("age_group") or "")

    birth_day = birth_month = birth_year = None
    age_group = None

    source_parsed: str | None = None
    if not err:
        try:
            birth_day, birth_month, birth_year = parse_birth_fields(bd_raw, bm_raw, by_raw)
            age_group = parse_age_group(age_raw)
            source_parsed = parse_client_source(source)
        except ValueError as exc:
            err = str(exc)

    if err:
        return _admin_client_form_page(
            request,
            current_user,
            form=form,
            error=None if phone_error and err == phone_error else err,
            phone_error=phone_error,
            is_new=True,
            status_code=400,
        )

    photo_1_url: str | None = None
    photo_2_url: str | None = None
    try:
        p1 = get_nonempty_upload(form_raw, "photo_1")
        p2 = get_nonempty_upload(form_raw, "photo_2")
        if p1 is not None:
            photo_1_url = await save_upload_image(p1)
        if p2 is not None:
            photo_2_url = await save_upload_image(p2)
    except ValueError as exc:
        return _admin_client_form_page(
            request,
            current_user,
            form=form,
            error=str(exc),
            is_new=True,
            status_code=400,
        )

    from app.client_contact import validate_and_apply_contact

    client = Client(
        name=name[:200],
        photo_1=photo_1_url,
        photo_2=photo_2_url,
        telegram=strip_or_none(telegram, 100),
        vk=strip_or_none(vk, 120),
        instagram=strip_or_none(instagram, 120),
        other_contact=strip_or_none(other_contact, 200),
        age_group=age_group,
        source=source_parsed,
        source_other=strip_or_none(source_other, 200),
        comment=strip_or_none(comment) or None,
        is_confirmed=(not parse_bool(mark_draft)),
        birth_day=birth_day,
        birth_month=birth_month,
        birth_year=birth_year,
        created_by_label=format_created_by_label(current_user),
    )
    apply_client_marks(
        client,
        interested_in_training=parse_bool(form.get("interested_in_training")),
        is_student=parse_bool(form.get("is_student")),
        is_model=parse_bool(form.get("is_model")),
        no_promo=parse_bool(form.get("no_promo")),
    )
    try:
        apply_client_phone(client, phone, db)
        validate_and_apply_contact(
            db,
            client,
            contact_client_id_raw=contact_client_id_raw,
            contact_relation_raw=contact_relation_raw,
            phone_normalized=client.phone_normalized,
            is_create=True,
        )
        db.add(client)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _admin_client_form_page(
            request,
            current_user,
            form=form,
            error=str(exc),
            is_new=True,
            status_code=400,
        )
    except DuplicateClientPhone as exc:
        db.rollback()
        return _duplicate_phone_page(
            request, current_user, form, exc, is_new=True, client_id=None, created_by=None
        )
    except IntegrityError:
        db.rollback()
        taken = None
        try:
            normalized = normalize_phone(phone)
        except InvalidPhoneError:
            normalized = None
        if normalized:
            taken = find_client_by_normalized_phone(db, normalized)
        if taken is not None:
            return _duplicate_phone_page(
                request,
                current_user,
                form,
                DuplicateClientPhone(taken),
                is_new=True,
                client_id=None,
                created_by=None,
            )
        return _admin_client_form_page(
            request,
            current_user,
            form=form,
            error="Не удалось сохранить телефон. Попробуйте ещё раз.",
            is_new=True,
            status_code=400,
        )
    db.refresh(client)
    return RedirectResponse(url=f"/clients/{client.id}?msg=created", status_code=303)


@router.get("/{client_id}/edit", response_class=HTMLResponse)
def admin_client_edit_get(
    request: Request,
    client_id: int,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    client = db.scalar(
        select(Client)
        .where(Client.id == client_id)
        .options(selectinload(Client.contact_client))
    )
    if client is None:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    form = client_db_to_form_dict(client)
    from app.client_contact import client_has_messenger_channel

    contact_warn = None
    if (
        not client.phone_normalized
        and not client.contact_client_id
        and not client_has_messenger_channel(client)
    ):
        contact_warn = (
            "У клиента нет телефона и контактного лица. "
            "Укажите телефон, контактное лицо или привяжите канал уведомлений."
        )
    return _admin_client_form_page(
        request,
        current_user,
        form=form,
        error=None,
        is_new=False,
        client_id=client.id,
        created_by_display=client.created_by_label,
        contact_warn=contact_warn,
    )


@router.post("/{client_id}/edit")
@legacy_clients_admin_router.post("/{client_id}/edit")
async def admin_client_edit_post(
    request: Request,
    client_id: int,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    client = db.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    before = SimpleNamespace(
        **{
            k: getattr(client, k)
            for k in (
                "name",
                "phone",
                "phone_normalized",
                "photo_1",
                "photo_2",
                "telegram",
                "vk",
                "instagram",
                "other_contact",
                "age_group",
                "source",
                "source_other",
                "comment",
                "is_confirmed",
                "is_blacklisted",
                "blacklist_comment",
                "birth_day",
                "birth_month",
                "birth_year",
                "no_promo",
                "no_promo_at",
                "no_promo_source",
                "interested_in_training",
                "is_student",
                "is_model",
                "contact_client_id",
                "contact_relation",
            )
        }
    )
    form_raw = await request.form()
    form: dict[str, str] = {}
    for k in form_raw.keys():
        if k in ("is_confirmed", "is_blacklisted"):
            continue
        v = form_raw.get(k)
        if isinstance(v, UploadFile):
            continue
        form[k] = str(v or "")
    form["is_confirmed"] = "1" if any(parse_bool(v) for v in form_raw.getlist("is_confirmed")) else "0"
    form["is_blacklisted"] = "1" if any(parse_bool(v) for v in form_raw.getlist("is_blacklisted")) else "0"
    for photo_field in ("photo_1", "photo_2"):
        if not (form.get(photo_field) or "").strip():
            form[photo_field] = getattr(client, photo_field) or ""

    name = (str(form.get("name") or "")).strip()
    phone = str(form.get("phone") or "")
    telegram = str(form.get("telegram") or "")
    vk = str(form.get("vk") or "")
    instagram = str(form.get("instagram") or "")
    other_contact = str(form.get("other_contact") or "")
    source = str(form.get("source") or "")
    source_other = str(form.get("source_other") or "")
    comment = str(form.get("comment") or "")
    blacklist_comment = str(form.get("blacklist_comment") or "")
    is_blacklisted = form["is_blacklisted"] == "1"
    contact_client_id_raw = str(form.get("contact_client_id") or "")
    contact_relation_raw = str(form.get("contact_relation") or "")

    err: str | None = None
    phone_error = _phone_field_error(phone)
    if not name:
        err = "Укажите имя клиента."
    elif phone_error:
        err = phone_error
    elif not client_has_any_contact(
        phone, telegram, vk, instagram, other_contact, contact_client_id=contact_client_id_raw
    ):
        err = "Нужен хотя бы один контакт: телефон, соцсеть или контактное лицо."
    elif is_blacklisted and not blacklist_comment.strip():
        err = "Для чёрного списка укажите комментарий с причиной."
    elif bool(getattr(client, "is_blacklisted", False)) != is_blacklisted and not parse_bool(
        form_raw.get("blacklist_change_ack")
    ):
        err = "Подтвердите изменение статуса чёрного списка."

    bd_raw = str(form.get("birth_day") or "")
    bm_raw = str(form.get("birth_month") or "")
    by_raw = str(form.get("birth_year") or "")
    age_raw = str(form.get("age_group") or "")

    birth_day = birth_month = birth_year = None
    age_group = None
    source_parsed: str | None = None
    is_confirmed = form["is_confirmed"] == "1"
    contact_warn: str | None = None

    if not err:
        try:
            birth_day, birth_month, birth_year = parse_birth_fields(bd_raw, bm_raw, by_raw)
            age_group = parse_age_group(age_raw)
            source_parsed = parse_client_source(source, legacy_label=client.source)
        except ValueError as exc:
            err = str(exc)

    if err:
        return _admin_client_form_page(
            request,
            current_user,
            form=form,
            error=None if phone_error and err == phone_error else err,
            phone_error=phone_error,
            is_new=False,
            client_id=client.id,
            created_by_display=client.created_by_label,
            status_code=400,
        )

    from app.client_contact import validate_and_apply_contact

    client.name = name[:200]
    try:
        apply_client_phone(client, phone, db, exclude_id=client.id)
        contact_warn = validate_and_apply_contact(
            db,
            client,
            contact_client_id_raw=contact_client_id_raw,
            contact_relation_raw=contact_relation_raw,
            phone_normalized=client.phone_normalized,
            is_create=False,
        )
    except DuplicateClientPhone as exc:
        db.rollback()
        return _duplicate_phone_page(
            request,
            current_user,
            form,
            exc,
            is_new=False,
            client_id=client.id,
            created_by=client.created_by_label,
        )
    except ValueError as exc:
        db.rollback()
        return _admin_client_form_page(
            request,
            current_user,
            form=form,
            error=str(exc),
            is_new=False,
            client_id=client.id,
            created_by_display=client.created_by_label,
            status_code=400,
        )
    client.telegram = strip_or_none(telegram, 100)
    client.vk = strip_or_none(vk, 120)
    client.instagram = strip_or_none(instagram, 120)
    client.other_contact = strip_or_none(other_contact, 200)
    client.age_group = age_group
    client.source = source_parsed
    client.source_other = strip_or_none(source_other, 200)
    client.comment = strip_or_none(comment) or None
    client.is_confirmed = is_confirmed
    client.is_blacklisted = is_blacklisted
    client.blacklist_comment = strip_or_none(blacklist_comment) if is_blacklisted else None
    client.birth_day = birth_day
    client.birth_month = birth_month
    client.birth_year = birth_year
    apply_client_marks(
        client,
        interested_in_training=parse_bool(form.get("interested_in_training")),
        is_student=parse_bool(form.get("is_student")),
        is_model=parse_bool(form.get("is_model")),
        no_promo=parse_bool(form.get("no_promo")),
    )

    # photos: replace/clear
    clear_p1 = parse_bool(form_raw.get("clear_photo_1"))
    clear_p2 = parse_bool(form_raw.get("clear_photo_2"))
    try:
        if clear_p1:
            note_media_for_release(db, getattr(client, "photo_1", None))
            client.photo_1 = None
        if clear_p2:
            note_media_for_release(db, getattr(client, "photo_2", None))
            client.photo_2 = None
        up1 = get_nonempty_upload(form_raw, "photo_1")
        up2 = get_nonempty_upload(form_raw, "photo_2")
        if up1 is not None:
            new_url = await save_upload_image(up1)
            note_media_for_release(db, getattr(client, "photo_1", None))
            client.photo_1 = new_url
        if up2 is not None:
            new_url = await save_upload_image(up2)
            note_media_for_release(db, getattr(client, "photo_2", None))
            client.photo_2 = new_url
    except ValueError as exc:
        return _admin_client_form_page(
            request,
            current_user,
            form=form,
            error=str(exc),
            is_new=False,
            client_id=client.id,
            created_by_display=client.created_by_label,
            status_code=400,
        )

    client.updated_at = utcnow_naive()
    client.updated_by_user_id = current_user.id

    changes = diff_fields(
        before,
        client,
        (
            "name",
            "phone",
            "phone_normalized",
            "photo_1",
            "photo_2",
            "telegram",
            "vk",
            "instagram",
            "other_contact",
            "age_group",
            "source",
            "source_other",
            "comment",
            "is_confirmed",
            "is_blacklisted",
            "blacklist_comment",
            "birth_day",
            "birth_month",
            "birth_year",
            "no_promo",
            "no_promo_at",
            "no_promo_source",
            "interested_in_training",
            "is_student",
            "is_model",
            "contact_client_id",
            "contact_relation",
        ),
    )
    write_audit_rows(
        db,
        log_model=ClientAuditLog,
        entity_field="client_id",
        entity_id=client.id,
        changed_by_user_id=current_user.id,
        changes=changes,
    )

    created_by_label = client.created_by_label
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        taken = None
        try:
            normalized = normalize_phone(phone)
        except InvalidPhoneError:
            normalized = None
        if normalized:
            taken = find_client_by_normalized_phone(db, normalized, exclude_id=client_id)
        if taken is not None:
            return _duplicate_phone_page(
                request,
                current_user,
                form,
                DuplicateClientPhone(taken),
                is_new=False,
                client_id=client_id,
                created_by=created_by_label,
            )
        return _admin_client_form_page(
            request,
            current_user,
            form=form,
            error="Не удалось сохранить телефон. Попробуйте ещё раз.",
            is_new=False,
            client_id=client_id,
            status_code=400,
        )
    return RedirectResponse(url=f"/clients?updated={client.id}", status_code=303)


def _form_to_str_map(form) -> dict[str, str]:
    out: dict[str, str] = {}
    for k in form.keys():
        v = form.get(k)
        if isinstance(v, UploadFile):
            continue
        if isinstance(v, (bytes, bytearray)):
            out[k] = v.decode()
        else:
            out[k] = str(v)
    return out


def _client_suggest_items(db: Session, q: str) -> list[dict[str, str | int | bool]]:
    from app.client_contact import expand_phone_search_clients, suggest_hint_for_client

    needle = (q or "").strip()
    stmt = select(Client).options(selectinload(Client.contact_client)).order_by(Client.name.asc()).limit(30)
    rows: list[Client]
    if needle:
        conds = [Client.name.ilike(f"%{needle}%")]
        phone_digits = phone_search_digits(needle)
        owners: list[Client] = []
        if phone_digits:
            owners = list(
                db.scalars(
                    select(Client)
                    .where(Client.phone_normalized.like(f"%{phone_digits}%"))
                    .order_by(Client.name.asc())
                    .limit(30)
                ).all()
            )
            conds.append(Client.phone_normalized.like(f"%{phone_digits}%"))
            if owners:
                conds.append(Client.contact_client_id.in_([int(o.id) for o in owners]))
        rows = list(db.scalars(stmt.where(or_(*conds))).all())
        if phone_digits and owners:
            rows = expand_phone_search_clients(db, owners)
            # merge name matches
            name_rows = list(
                db.scalars(
                    select(Client)
                    .where(Client.name.ilike(f"%{needle}%"))
                    .options(selectinload(Client.contact_client))
                    .order_by(Client.name.asc())
                    .limit(30)
                ).all()
            )
            seen = {int(c.id) for c in rows}
            for c in name_rows:
                if int(c.id) not in seen:
                    rows.append(c)
                    seen.add(int(c.id))
            rows = rows[:30]
    else:
        rows = list(db.scalars(stmt).all())
    items: list[dict[str, str | int | bool]] = []
    for c in rows:
        items.append(
            {
                "id": c.id,
                "name": c.name,
                "hint": suggest_hint_for_client(c),
                "is_draft": (not c.is_confirmed),
            }
        )
    return items


@router.get("/suggest")
def admin_clients_suggest(
    q: str = "",
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    # Must be defined BEFORE /clients/{client_id}, otherwise "suggest" is parsed as client_id -> 422.
    return JSONResponse({"clients": _client_suggest_items(db, q)})


@router.get("/{client_id}", response_class=HTMLResponse)
def admin_client_detail(
    request: Request,
    client_id: int,
    confirmed: str | None = None,
    msg: str | None = None,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    client = db.scalar(
        select(Client)
        .where(Client.id == client_id)
        .options(
            selectinload(Client.contact_client),
            selectinload(Client.contact_for_clients),
        )
    )
    if client is None:
        raise HTTPException(status_code=404, detail="Клиент не найден")

    audit_rows = list(
        db.scalars(
            select(ClientAuditLog)
            .options(selectinload(ClientAuditLog.changed_by_user))
            .where(ClientAuditLog.client_id == client_id)
            .order_by(ClientAuditLog.changed_at.desc(), ClientAuditLog.id.desc())
            .limit(200)
        ).all()
    )

    visits_stmt = (
        select(Visit)
        .where(Visit.client_id == client_id)
        .options(selectinload(Visit.services))
        .order_by(Visit.performed_date.desc())
    )
    visits = list(db.scalars(visits_stmt).all())
    visit_rows = [{"visit": v, "services_line": visit_services_catalog_line(v)} for v in visits]

    works = list(
        db.scalars(
            select(WorkForInventory)
            .where(WorkForInventory.client_id == client_id)
            .options(
                selectinload(WorkForInventory.staff_rows).selectinload(WorkForInventoryStaff.user)
            )
            .order_by(
                func.coalesce(WorkForInventory.performed_date, WorkForInventory.created_at).desc(),
                WorkForInventory.id.desc(),
            )
        ).all()
    )
    work_masters = work_list_master_labels(works)
    work_rows = [
        {
            "work": w,
            "kind_label": _work_kind_label(w.kind),
            "masters_label": work_masters.get(int(w.id), "") or "—",
            "date": w.performed_date or w.created_at,
        }
        for w in works
    ]

    sales = list(
        db.scalars(
            select(ProductSale)
            .where(ProductSale.client_id == client_id)
            .options(selectinload(ProductSale.kit))
            .order_by(ProductSale.performed_date.desc(), ProductSale.id.desc())
        ).all()
    )
    sale_rows = [
        {
            "sale": s,
            "kind_label": _sale_kind_label(s.kind),
            "description": _sale_description_line(s),
        }
        for s in sales
    ]

    consultations = list(
        db.scalars(
            select(Consultation)
            .where(Consultation.client_id == client_id)
            .options(
                selectinload(Consultation.created_by_user),
                selectinload(Consultation.service),
            )
            .order_by(Consultation.consultation_date.desc(), Consultation.id.desc())
        ).all()
    )
    consultation_rows = [
        {
            "consultation": c,
            "types_line": format_types_display(c.types_json) or "—",
            "service_name": (c.service.name if c.service else None) or "—",
            "conducted_by": (
                (c.created_by_user.display_name or c.created_by_user.username)
                if c.created_by_user
                else "—"
            ),
            "comment_brief": ((c.comment or "").strip()[:120] or "—"),
        }
        for c in consultations
    ]

    kit_reserves = list(
        db.scalars(
            select(KitReserve)
            .where(KitReserve.reserved_for_client_id == client_id)
            .options(
                selectinload(KitReserve.kit),
                selectinload(KitReserve.reserved_by_user),
            )
            .order_by(KitReserve.reserved_at.desc(), KitReserve.id.desc())
        ).all()
    )

    kit_stmt = (
        select(VisitKitUsage)
        .join(Visit, VisitKitUsage.visit_id == Visit.id)
        .where(Visit.client_id == client_id)
        .options(selectinload(VisitKitUsage.kit), selectinload(VisitKitUsage.visit))
        .order_by(Visit.performed_date.desc(), VisitKitUsage.id.asc())
    )
    kit_rows = list(db.scalars(kit_stmt).all())

    thermo_tpls = list(
        db.scalars(
            select(ClientThermoTemplate)
            .where(ClientThermoTemplate.client_id == client_id)
            .order_by(ClientThermoTemplate.created_at.desc(), ClientThermoTemplate.id.desc())
        ).all()
    )

    active_bookings = list(
        db.scalars(
            select(Booking)
            .where(Booking.client_id == client_id, Booking.status.in_(OPEN_BOOKING_STATUSES))
            .order_by(Booking.planned_date.asc(), Booking.id.asc())
            .options(selectinload(Booking.masters).selectinload(BookingMaster.master))
            .limit(10)
        ).all()
    )
    inactive_bookings = list(
        db.scalars(
            select(Booking)
            .where(Booking.client_id == client_id, Booking.status.in_([BookingStatus.DONE, BookingStatus.CANCELLED]))
            .order_by(Booking.planned_date.desc(), Booking.id.desc())
            .limit(2)
        ).all()
    )

    show_admin_actions = current_user.role in (UserRole.ADMIN, UserRole.ADMIN_SUPER)
    display_tz = get_display_timezone(db)
    client_status = client_display_status(db, client)
    channel_link = None
    raw_link = request.cookies.get("lb_client_channel_link")
    if raw_link:
        # channel|code|deep
        parts = raw_link.split("|", 2)
        if len(parts) >= 2:
            labels = {"vk": "VK", "max": "Max", "telegram": "Telegram"}
            channel_link = {
                "channel": parts[0],
                "label": labels.get(parts[0], parts[0]),
                "code": parts[1],
                "deep_link": parts[2] if len(parts) > 2 and parts[2] else None,
            }
    tmpl = templates.TemplateResponse(
        "admin_client_detail.html",
        _ctx(
            request,
            current_user=current_user,
            client=client,
            contact_for_clients=list(client.contact_for_clients or []),
            client_status=client_status,
            client_status_label=status_label(client_status),
            client_status_hint=status_hint(client_status),
            audit_rows=audit_rows,
            visit_rows=visit_rows,
            work_rows=work_rows,
            sale_rows=sale_rows,
            consultation_rows=consultation_rows,
            kit_reserve_rows=kit_reserves,
            kit_rows=kit_rows,
            thermo_templates=thermo_tpls,
            active_bookings=active_bookings,
            inactive_bookings=inactive_bookings,
            birth_display=format_client_birth_display(client.birth_day, client.birth_month, client.birth_year),
            age_group_label=client_age_group_label(client.age_group),
            show_admin_actions=show_admin_actions,
            confirmed_banner=confirmed == "1",
            created_banner=msg == "created",
            comment_saved_banner=msg == "comment_saved",
            display_tz=display_tz,
            no_promo_source_label=no_promo_source_label(client.no_promo_source),
            channel_link=channel_link,
            recent_messages=client_recent_messages(db, int(client.id), tz_name=display_tz),
        ),
    )
    if raw_link:
        tmpl.delete_cookie("lb_client_channel_link", path="/")
    return tmpl


@router.post("/{client_id}/channel-link")
async def admin_client_channel_link(
    client_id: int,
    request: Request,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    client = db.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    form = await request.form()
    channel = str(form.get("channel") or "").strip().lower()
    if channel not in (CHANNEL_VK, CHANNEL_MAX, CHANNEL_TELEGRAM):
        return RedirectResponse(url=f"/clients/{client_id}", status_code=303)
    plain, deep = create_client_link_token(db, client.id, channel=channel)
    db.commit()
    resp = RedirectResponse(url=f"/clients/{client_id}", status_code=303)
    cookie_val = f"{channel}|{plain}|{deep or ''}"
    resp.set_cookie(
        "lb_client_channel_link",
        cookie_val,
        max_age=15 * 60,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


@router.post("/{client_id}/comment")
@legacy_clients_admin_router.post("/{client_id}/comment")
def admin_client_comment_post(
    client_id: int,
    comment: str = Form(""),
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER, UserRole.MASTER)),
    db: Session = Depends(get_db),
):
    """Комментарий к клиенту: правка с карточки, без полного «Изменить» (доступно мастерам)."""
    client = db.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    before = SimpleNamespace(comment=client.comment)
    client.comment = strip_or_none(comment) or None
    client.updated_at = utcnow_naive()
    client.updated_by_user_id = current_user.id
    write_audit_rows(
        db,
        log_model=ClientAuditLog,
        entity_field="client_id",
        entity_id=client.id,
        changed_by_user_id=current_user.id,
        changes=diff_fields(before, client, ("comment",)),
    )
    db.commit()
    return RedirectResponse(url=f"/clients/{client_id}?msg=comment_saved", status_code=303)


@router.post("/{client_id}/confirm")
@legacy_clients_admin_router.post("/{client_id}/confirm")
def admin_client_confirm(
    client_id: int,
    current_user: AuthUser = Depends(require_role(UserRole.ADMIN, UserRole.ADMIN_SUPER)),
    db: Session = Depends(get_db),
):
    client = db.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    before = SimpleNamespace(is_confirmed=client.is_confirmed)
    client.is_confirmed = True
    client.updated_at = utcnow_naive()
    client.updated_by_user_id = current_user.id
    write_audit_rows(
        db,
        log_model=ClientAuditLog,
        entity_field="client_id",
        entity_id=client.id,
        changed_by_user_id=current_user.id,
        changes=diff_fields(before, client, ("is_confirmed",)),
    )
    db.commit()
    return RedirectResponse(url=f"/clients/{client_id}?confirmed=1", status_code=303)


# --- Старые GET-URL: /admin/clients/... -> 308 -> /clients/... (query сохраняется) ---


@legacy_clients_admin_router.get("/{client_id}/edit", response_class=HTMLResponse)
def admin_client_edit_get_legacy_redirect(
    client_id: int,
    request: Request,
    current_user: AuthUser = _CLIENTS_ADMINS,
):
    return _redirect_admin_clients_to_canon(request, suffix=f"/{int(client_id)}/edit")


@legacy_clients_admin_router.get("/suggest")
def admin_clients_suggest_legacy_redirect(
    request: Request,
    current_user: AuthUser = _CLIENTS_STAFF,
):
    return _redirect_admin_clients_to_canon(request, suffix="/suggest")


@legacy_clients_admin_router.get("/new", response_class=HTMLResponse)
def admin_client_new_get_legacy_redirect(
    request: Request,
    current_user: AuthUser = _CLIENTS_ADMINS,
):
    return _redirect_admin_clients_to_canon(request, suffix="/new")


@legacy_clients_admin_router.get("/{client_id}", response_class=HTMLResponse)
def admin_client_detail_legacy_redirect(
    client_id: int,
    request: Request,
    current_user: AuthUser = _CLIENTS_STAFF,
):
    return _redirect_admin_clients_to_canon(request, suffix=f"/{int(client_id)}")


@legacy_clients_admin_router.get("", response_class=HTMLResponse)
def admin_clients_list_legacy_redirect(
    request: Request,
    current_user: AuthUser = _CLIENTS_STAFF,
):
    return _redirect_admin_clients_to_canon(request)

