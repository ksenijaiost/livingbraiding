from __future__ import annotations

from collections.abc import Iterable
from typing import Any

PRICE_LIST_SORT_PRICE = "price"
PRICE_LIST_SORT_NAME = "name"


def _clean_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_price_list_sort(raw: object | None) -> str:
    """price (по умолчанию) или name."""
    s = str(raw or "").strip().lower()
    if s in (PRICE_LIST_SORT_NAME, "title", "alpha"):
        return PRICE_LIST_SORT_NAME
    return PRICE_LIST_SORT_PRICE


def service_sort_price(service: Any) -> float | None:
    """Минимальная доступная цена услуги для сортировки в прайсе."""
    prices = [
        _clean_number(getattr(service, "price_junior_from", None)),
        _clean_number(getattr(service, "price_junior_to", None)),
        _clean_number(getattr(service, "price_middle_from", None)),
        _clean_number(getattr(service, "price_middle_to", None)),
        _clean_number(getattr(service, "price_senior_from", None)),
        _clean_number(getattr(service, "price_senior_to", None)),
    ]
    present = [p for p in prices if p is not None]
    if not present:
        return None
    return min(present)


def price_sort_key(
    price: float | None,
    *,
    name: str | None = None,
    secondary: Iterable[Any] = (),
) -> tuple[Any, ...]:
    clean = _clean_number(price)
    return (
        clean is None,
        clean if clean is not None else 0.0,
        str(name or "").strip().lower(),
        *secondary,
    )


def name_sort_key(
    name: str | None,
    *,
    secondary: Iterable[Any] = (),
) -> tuple[Any, ...]:
    return (str(name or "").strip().lower(), *secondary)


def catalog_row_sort_key(
    *,
    sort: str,
    name: str | None,
    price: float | None,
    secondary: Iterable[Any] = (),
) -> tuple[Any, ...]:
    mode = normalize_price_list_sort(sort)
    if mode == PRICE_LIST_SORT_NAME:
        return name_sort_key(name, secondary=secondary)
    return price_sort_key(price, name=name, secondary=secondary)


def service_list_sort_key(
    service: Any,
    *,
    sort: str,
    inactive_last: bool = True,
    secondary: Iterable[Any] = (),
) -> tuple[Any, ...]:
    prefix: tuple[Any, ...] = ()
    if inactive_last:
        prefix = (not bool(getattr(service, "is_active", True)),)
    extra = tuple(secondary)
    mode = normalize_price_list_sort(sort)
    if mode == PRICE_LIST_SORT_NAME:
        return (*prefix, *name_sort_key(getattr(service, "name", None), secondary=extra))
    return (
        *prefix,
        *price_sort_key(
            service_sort_price(service),
            name=getattr(service, "name", None),
            secondary=extra,
        ),
    )
