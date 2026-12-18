"""Режимы расчёта визита: справочник в настройках и снимок процента салона в визите."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import FieldChange, diff_fields, write_audit_rows
from app.db.models import VisitCalcMode, VisitCalcModeAuditLog, VisitClientType
from app.forms_parse import parse_float
from app.time_utils import utcnow_naive

logger = logging.getLogger(__name__)

DEFAULT_MODES: tuple[tuple[str, str, float, str | None, bool], ...] = (
    (
        "SELF",
        "Свой",
        0.0,
        "Плетём друг друга без % салону",
        True,
    ),
)

MAX_NAME_LEN = 120
MAX_DESCRIPTION_LEN = 2000
MAX_CODE_LEN = 32


@dataclass(frozen=True)
class VisitCalcModeChoice:
    code: str
    name: str
    salon_pct: float
    description: str | None = None
    allow_zero_amount: bool = False
    deleted: bool = False


def ensure_default_visit_calc_modes(db: Session) -> bool:
    """Пустая таблица — стартовый режим SELF. Иначе False."""
    if db.scalar(select(VisitCalcMode.id).limit(1)) is not None:
        return False
    now = utcnow_naive()
    for position, (code, name, salon_pct, description, allow_zero) in enumerate(DEFAULT_MODES):
        db.add(
            VisitCalcMode(
                code=code,
                name=name,
                salon_pct=float(salon_pct),
                description=description,
                allow_zero_amount=bool(allow_zero),
                position=position,
                created_at=now,
            )
        )
    db.flush()
    return True


def list_visit_calc_modes(db: Session) -> list[VisitCalcMode]:
    ensure_default_visit_calc_modes(db)
    return list(
        db.scalars(
            select(VisitCalcMode).order_by(VisitCalcMode.position.asc(), VisitCalcMode.id.asc())
        ).all()
    )


def get_visit_calc_mode(db: Session, code: str | None) -> VisitCalcMode | None:
    raw = _normalize_code(code)
    if not raw:
        return None
    ensure_default_visit_calc_modes(db)
    return db.scalar(select(VisitCalcMode).where(VisitCalcMode.code == raw).limit(1))


def visit_calc_mode_choices(
    db: Session,
    current_code: str | None = None,
    *,
    current_salon_pct: float | None = None,
    current_allow_zero: bool | None = None,
) -> list[VisitCalcModeChoice]:
    """Варианты для формы. Удалённый код визита остаётся как «(удалён)»."""
    rows = list_visit_calc_modes(db)
    out = [
        VisitCalcModeChoice(
            code=row.code,
            name=row.name,
            salon_pct=float(row.salon_pct or 0),
            description=(row.description or "").strip() or None,
            allow_zero_amount=bool(row.allow_zero_amount),
        )
        for row in rows
    ]
    code = _normalize_code(current_code)
    if not code:
        return out
    if any(item.code == code for item in out):
        return out
    salon = float(current_salon_pct) if current_salon_pct is not None else 0.0
    allow_zero = bool(current_allow_zero) if current_allow_zero is not None else (code == "SELF")
    return [
        *out,
        VisitCalcModeChoice(
            code=code,
            name="(удалён)",
            salon_pct=salon,
            description=None,
            allow_zero_amount=allow_zero,
            deleted=True,
        ),
    ]


def visit_calc_mode_label(db: Session, code: str | None) -> str:
    raw = _normalize_code(code)
    if not raw:
        return "Обычный"
    row = get_visit_calc_mode(db, raw)
    if row is not None:
        return (row.name or "").strip() or raw
    return f"{raw} (удалён)"


def parse_visit_calc_mode_input(raw: str | None, allowed_codes: Sequence[str]) -> str | None:
    """Пустой код = обычный визит. Иначе код из allowlist (включая удалённый текущего визита)."""
    allowed = [str(c).strip() for c in allowed_codes if str(c).strip()]
    s = (raw or "").strip()
    if not s or s.upper() in ("NONE", "NO", "0", "NORMAL", "DEFAULT"):
        return None
    if s not in allowed:
        labels = ", ".join(allowed) if allowed else "—"
        raise ValueError(f"Выберите режим расчёта: Обычный визит или {labels}.")
    return s


def mode_allows_zero_amount(db: Session, code: str | None) -> bool:
    raw = _normalize_code(code)
    if not raw:
        return False
    row = get_visit_calc_mode(db, raw)
    if row is not None:
        return bool(row.allow_zero_amount)
    return raw == "SELF"


def client_type_for_calc_mode(code: str | None) -> VisitClientType:
    """Совместимость: SELF только для режима SELF."""
    return VisitClientType.SELF if _normalize_code(code) == "SELF" else VisitClientType.RETURNING


def resolve_salon_cut_pct_for_visit(
    db: Session,
    *,
    calc_mode_code: str | None,
    master_id: int | None,
    previous_code: str | None = None,
    previous_salon_pct: float | None = None,
) -> float:
    """Доля салона 0..1. Режим приоритетнее личного % и SALON_CUT_PCT.

    Если код режима не меняли — оставляем снимок визита (как у амортизации).
    """
    from app.kit_inlay_visit import get_salon_cut_pct

    code = _normalize_code(calc_mode_code)
    prev = _normalize_code(previous_code)
    if (code or "") == (prev or "") and previous_salon_pct is not None:
        return max(0.0, min(1.0, float(previous_salon_pct)))
    if code:
        row = get_visit_calc_mode(db, code)
        if row is not None:
            return max(0.0, min(1.0, float(row.salon_pct or 0)))
        logger.warning("Неизвестный режим расчёта визита: %s", code)
        if previous_salon_pct is not None:
            return max(0.0, min(1.0, float(previous_salon_pct)))
        return 0.0
    return float(get_salon_cut_pct(db, master_id))


def parse_settings_salon_pct_percent(raw: object | None) -> float:
    """UI 0..100% → доля 0..1."""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("Укажите процент салону.")
    pct = parse_float(s, field_name="salon_pct", min=0.0, max=100.0)
    return float(pct) / 100.0


def parse_settings_name(raw: object | None) -> str:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Укажите название.")
    if len(text) > MAX_NAME_LEN:
        raise ValueError(f"Название не длиннее {MAX_NAME_LEN} символов.")
    return text


def parse_settings_description(raw: object | None) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) > MAX_DESCRIPTION_LEN:
        raise ValueError(f"Описание не длиннее {MAX_DESCRIPTION_LEN} символов.")
    return text


def save_visit_calc_mode(
    db: Session,
    *,
    mode_id: int | None,
    name: str,
    salon_pct: float,
    description: str | None,
    allow_zero_amount: bool,
    user_id: int,
) -> VisitCalcMode:
    now = utcnow_naive()
    salon = max(0.0, min(1.0, float(salon_pct)))
    if mode_id is None:
        max_pos = db.scalar(select(func.max(VisitCalcMode.position))) or 0
        row = VisitCalcMode(
            code="TMP",
            name=name,
            salon_pct=salon,
            description=description,
            allow_zero_amount=bool(allow_zero_amount),
            position=int(max_pos) + 1,
            created_at=now,
            updated_at=now,
            updated_by_user_id=user_id,
        )
        db.add(row)
        db.flush()
        row.code = f"M{int(row.id)}"[:MAX_CODE_LEN]
        db.flush()
        write_audit_rows(
            db,
            log_model=VisitCalcModeAuditLog,
            entity_field="visit_calc_mode_id",
            entity_id=row.id,
            changed_by_user_id=user_id,
            changes=diff_fields(
                SimpleNamespace(
                    name=None,
                    salon_pct=None,
                    description=None,
                    allow_zero_amount=None,
                    code=None,
                ),
                row,
                ("code", "name", "salon_pct", "description", "allow_zero_amount"),
            ),
        )
        return row

    row = db.get(VisitCalcMode, int(mode_id))
    if row is None:
        raise ValueError("Режим не найден.")
    before = SimpleNamespace(
        name=row.name,
        salon_pct=row.salon_pct,
        description=row.description,
        allow_zero_amount=row.allow_zero_amount,
    )
    row.name = name
    row.salon_pct = salon
    row.description = description
    row.allow_zero_amount = bool(allow_zero_amount)
    row.updated_at = now
    row.updated_by_user_id = user_id
    write_audit_rows(
        db,
        log_model=VisitCalcModeAuditLog,
        entity_field="visit_calc_mode_id",
        entity_id=row.id,
        changed_by_user_id=user_id,
        changes=diff_fields(
            before, row, ("name", "salon_pct", "description", "allow_zero_amount")
        ),
    )
    db.flush()
    return row


def delete_visit_calc_mode(db: Session, *, mode_id: int, user_id: int) -> None:
    row = db.get(VisitCalcMode, int(mode_id))
    if row is None:
        raise ValueError("Режим не найден.")
    write_audit_rows(
        db,
        log_model=VisitCalcModeAuditLog,
        entity_field="visit_calc_mode_id",
        entity_id=row.id,
        changed_by_user_id=user_id,
        changes=[FieldChange(field_name="deleted", old_value=row.code, new_value=None)],
    )
    db.delete(row)
    db.flush()


def choices_for_template(choices: Sequence[VisitCalcModeChoice]) -> list[dict[str, object]]:
    return [
        {
            "code": c.code,
            "name": c.name,
            "salon_pct": float(c.salon_pct),
            "description": c.description or "",
            "allow_zero_amount": bool(c.allow_zero_amount),
            "deleted": bool(c.deleted),
        }
        for c in choices
    ]


def migrate_form_prefill_calc_mode(fp: dict[str, str]) -> None:
    """Старые черновики: client_is_self=on без calc_mode_code → SELF."""
    code = (fp.get("calc_mode_code") or "").strip()
    if code:
        return
    if str(fp.get("client_is_self") or "").strip().lower() in ("on", "1", "true", "yes"):
        fp["calc_mode_code"] = "SELF"


def _normalize_code(raw: object | None) -> str | None:
    if raw is None:
        return None
    if hasattr(raw, "value"):
        raw = getattr(raw, "value")
    text = str(raw or "").strip()
    if not text or text.upper() in ("NONE", "NO", "0", "NORMAL", "DEFAULT"):
        return None
    return text
