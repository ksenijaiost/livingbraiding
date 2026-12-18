"""Списания комплектов текущего визита — кредит «доступно» при редактировании."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.db.models import Kit, Visit, VisitKitUsage, VisitService
from app.kit_blank_stock_core import (
    blank_stock_qty_map,
    kit_inventory_is_keyed,
    parse_composition_totals,
    parse_usage_breakdown_json,
    distribute_integer_by_weights,
)


def distribute_pieces_like_revert(db: Session, kit: Kit, pieces: int) -> dict[str, int]:
    """Как return_stock_to_kit / откат: разложить pieces по ключам, если breakdown пуст."""
    pieces = int(pieces or 0)
    if pieces <= 0:
        return {}
    comp = parse_composition_totals(kit) or {}
    sm = blank_stock_qty_map(db, int(kit.id))
    keys = list(sm.keys()) or list(comp.keys())
    if not keys:
        return {}
    weights = {k: int(comp.get(k, 1)) for k in keys}
    if sum(weights.values()) <= 0:
        weights = {k: 1 for k in keys}
    return distribute_integer_by_weights(weights, pieces)


def _distribute_pieces_like_revert(db: Session, kit: Kit, pieces: int) -> dict[str, int]:
    """Совместимость со старым именем."""
    return distribute_pieces_like_revert(db, kit, pieces)


def breakdown_for_usage(db: Session, u: VisitKitUsage) -> dict[str, int] | None:
    """breakdown из VisitKitUsage или синтез по pieces (как кредит/откат)."""
    bd = parse_usage_breakdown_json(getattr(u, "usage_breakdown_json", None))
    if bd:
        return {str(k): int(v) for k, v in bd.items() if int(v or 0) > 0} or None
    pieces = int(u.pieces_used or 0)
    if pieces <= 0:
        return None
    kit = db.get(Kit, int(u.kit_id))
    if not kit or not kit_inventory_is_keyed(db, int(kit.id)):
        return None
    syn = distribute_pieces_like_revert(db, kit, pieces)
    return syn or None


def visit_own_kit_usage_map(db: Session, visit_id: int) -> dict[int, dict[str, Any]]:
    """kit_id → {pieces, by_key} по неотменённым услугам визита."""
    visit = db.scalar(
        select(Visit)
        .where(Visit.id == int(visit_id))
        .options(
            selectinload(Visit.kit_usages),
            selectinload(Visit.services),
        )
    )
    if not visit or visit.is_cancelled:
        return {}
    cancelled_vs = {int(vs.id) for vs in (visit.services or []) if vs.is_cancelled}
    out: dict[int, dict[str, Any]] = {}
    for u in visit.kit_usages or []:
        if u.visit_service_id and int(u.visit_service_id) in cancelled_vs:
            continue
        pieces = int(u.pieces_used or 0)
        if pieces <= 0:
            continue
        kid = int(u.kit_id)
        entry = out.setdefault(kid, {"pieces": 0, "by_key": {}})
        entry["pieces"] = int(entry["pieces"]) + pieces
        bd = parse_usage_breakdown_json(getattr(u, "usage_breakdown_json", None))
        kit = db.get(Kit, kid)
        if kit and kit_inventory_is_keyed(db, kid):
            if not bd:
                bd = _distribute_pieces_like_revert(db, kit, pieces)
            for k, v in (bd or {}).items():
                q = int(v or 0)
                if q <= 0:
                    continue
                by_key: dict[str, int] = entry["by_key"]
                by_key[str(k)] = int(by_key.get(str(k), 0)) + q
        elif bd:
            for k, v in bd.items():
                q = int(v or 0)
                if q <= 0:
                    continue
                by_key = entry["by_key"]
                by_key[str(k)] = int(by_key.get(str(k), 0)) + q
    return out


def format_kit_usages_audit(db: Session, visit: Visit) -> str:
    """Человекочитаемо: «SKU: key=qty, …; SKU2: 5 шт.»"""
    cancelled_vs = {int(vs.id) for vs in (visit.services or []) if vs.is_cancelled}
    parts: list[str] = []
    usages = sorted(
        (visit.kit_usages or []),
        key=lambda x: (int(x.visit_service_id or 0), int(x.kit_id or 0), int(x.id or 0)),
    )
    for u in usages:
        if u.visit_service_id and int(u.visit_service_id) in cancelled_vs:
            continue
        pieces = int(u.pieces_used or 0)
        if pieces <= 0:
            continue
        kit = db.get(Kit, int(u.kit_id))
        sku = (kit.sku if kit else None) or f"#{u.kit_id}"
        bd = parse_usage_breakdown_json(getattr(u, "usage_breakdown_json", None))
        if bd:
            keys = ", ".join(f"{k}={int(v)}" for k, v in sorted(bd.items()) if int(v or 0) > 0)
            parts.append(f"{sku}: {keys}" if keys else f"{sku}: {pieces} шт.")
        else:
            parts.append(f"{sku}: {pieces} шт.")
    return "; ".join(parts)
