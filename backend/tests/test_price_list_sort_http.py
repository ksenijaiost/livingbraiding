"""3.68: сортировка прайса по цене / по названию."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import AuthUser, get_current_user
from app.db import models as _orm_models  # noqa: F401
from app.db.base import Base
from app.db.models import (
    CatalogProduct,
    Service,
    ServiceCategory,
    ServiceSubcategory,
    User,
    UserRole,
    UserRoleAssignment,
)
from app.db.session import get_db
from app.main import app


def _memory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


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
    u = User(username=username, password_hash="x", display_name=username, role=role, is_active=True)
    db.add(u)
    db.flush()
    db.add(UserRoleAssignment(user_id=u.id, role=role))
    return u


def _seed_services(db):
    cat = ServiceCategory(name="Наращивание", is_active=True)
    db.add(cat)
    db.flush()
    sub = ServiceSubcategory(category_id=cat.id, name="LED", is_active=True)
    db.add(sub)
    db.flush()
    cheap = Service(
        subcategory_id=sub.id,
        name="Яблоко",
        is_active=True,
        price_junior_from=1000,
        estimated_duration_minutes=30,
    )
    expensive = Service(
        subcategory_id=sub.id,
        name="Арбуз",
        is_active=True,
        price_junior_from=5000,
        estimated_duration_minutes=40,
    )
    db.add_all([cheap, expensive])
    db.commit()
    return sub


def test_admin_services_sort_price_and_name() -> None:
    db = _memory()
    super_u = _user(db, "super68", UserRole.ADMIN_SUPER)
    sub = _seed_services(db)
    client = _client_for(db, super_u)
    try:
        by_price = client.get(f"/admin/catalog/subcategories/{sub.id}/services")
        assert by_price.status_code == 200
        html_p = by_price.text
        assert html_p.find("Яблоко") < html_p.find("Арбуз")
        assert "По цене" in html_p and "По названию" in html_p
        assert "lb-price-svc-cards" in html_p

        by_name = client.get(f"/admin/catalog/subcategories/{sub.id}/services?sort=name")
        assert by_name.status_code == 200
        html_n = by_name.text
        assert html_n.find("Арбуз") < html_n.find("Яблоко")
    finally:
        _clear()


def test_public_service_catalog_sort() -> None:
    db = _memory()
    master = _user(db, "m68", UserRole.MASTER)
    sub = _seed_services(db)
    client = _client_for(db, master)
    try:
        r = client.get(f"/service-catalog?subcategory_id={sub.id}&sort=name")
        assert r.status_code == 200
        assert r.text.find("Арбуз") < r.text.find("Яблоко")
        r2 = client.get(f"/service-catalog?subcategory_id={sub.id}&sort=price")
        assert r2.text.find("Яблоко") < r2.text.find("Арбуз")
    finally:
        _clear()


def test_products_catalog_sort() -> None:
    db = _memory()
    super_u = _user(db, "super68p", UserRole.ADMIN_SUPER)
    db.add_all(
        [
            CatalogProduct(
                category_name="Продажа материала",
                subcategory_name="Материал",
                name="Яблоко",
                price=100,
                is_active=True,
                sort_order=0,
            ),
            CatalogProduct(
                category_name="Продажа материала",
                subcategory_name="Материал",
                name="Арбуз",
                price=900,
                is_active=True,
                sort_order=1,
            ),
        ]
    )
    db.commit()
    client = _client_for(db, super_u)
    try:
        r = client.get("/products-catalog?category=%D0%9F%D1%80%D0%BE%D0%B4%D0%B0%D0%B6%D0%B0%20%D0%BC%D0%B0%D1%82%D0%B5%D1%80%D0%B8%D0%B0%D0%BB%D0%B0&sort=price")
        assert r.status_code == 200
        assert r.text.find("Яблоко") < r.text.find("Арбуз")
        r2 = client.get("/products-catalog?category=%D0%9F%D1%80%D0%BE%D0%B4%D0%B0%D0%B6%D0%B0%20%D0%BC%D0%B0%D1%82%D0%B5%D1%80%D0%B8%D0%B0%D0%BB%D0%B0&sort=name")
        assert r2.text.find("Арбуз") < r2.text.find("Яблоко")
        assert "lb-pcat-mobile-meta" in r.text
    finally:
        _clear()
