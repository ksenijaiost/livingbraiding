from __future__ import annotations

from types import SimpleNamespace

from app.price_ordering import (
    catalog_row_sort_key,
    normalize_price_list_sort,
    price_sort_key,
    service_list_sort_key,
    service_sort_price,
)


def test_service_sort_price_uses_lowest_available_value() -> None:
    svc = SimpleNamespace(
        price_junior_from=None,
        price_junior_to=3200.0,
        price_middle_from=2800.0,
        price_middle_to=3500.0,
        price_senior_from=4000.0,
        price_senior_to=None,
    )
    assert service_sort_price(svc) == 2800.0


def test_price_sort_key_puts_empty_prices_last() -> None:
    rows = [
        SimpleNamespace(name="Без цены", price=None),
        SimpleNamespace(name="Дороже", price=2500.0),
        SimpleNamespace(name="Дешевле", price=1500.0),
    ]

    ordered = sorted(rows, key=lambda r: price_sort_key(r.price, name=r.name))

    assert [r.name for r in ordered] == ["Дешевле", "Дороже", "Без цены"]


def test_normalize_price_list_sort_defaults_to_price() -> None:
    assert normalize_price_list_sort(None) == "price"
    assert normalize_price_list_sort("NAME") == "name"
    assert normalize_price_list_sort("price") == "price"


def test_service_list_sort_by_name_and_price() -> None:
    cheap = SimpleNamespace(
        name="Яблоко",
        is_active=True,
        price_junior_from=1000.0,
        price_junior_to=None,
        price_middle_from=None,
        price_middle_to=None,
        price_senior_from=None,
        price_senior_to=None,
        id=1,
    )
    expensive = SimpleNamespace(
        name="Арбуз",
        is_active=True,
        price_junior_from=5000.0,
        price_junior_to=None,
        price_middle_from=None,
        price_middle_to=None,
        price_senior_from=None,
        price_senior_to=None,
        id=2,
    )
    by_price = sorted([expensive, cheap], key=lambda s: service_list_sort_key(s, sort="price"))
    by_name = sorted([expensive, cheap], key=lambda s: service_list_sort_key(s, sort="name"))
    assert [s.name for s in by_price] == ["Яблоко", "Арбуз"]
    assert [s.name for s in by_name] == ["Арбуз", "Яблоко"]


def test_catalog_row_sort_key_name_ignores_price() -> None:
    rows = [
        SimpleNamespace(name="Бета", price=100.0),
        SimpleNamespace(name="Альфа", price=900.0),
    ]
    ordered = sorted(
        rows,
        key=lambda r: catalog_row_sort_key(sort="name", name=r.name, price=r.price),
    )
    assert [r.name for r in ordered] == ["Альфа", "Бета"]

