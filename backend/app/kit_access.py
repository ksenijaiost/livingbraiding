"""Кто может создавать/править комплекты на складе."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import AuthUser
from app.db.models import Kit, KitAuditLog, UserRole
from app.role_access import role_is_admin_staff


def kit_creator_user_id(db: Session, kit: Kit) -> int | None:
    """Автор комплекта: kits.created_by_user_id, иначе earliest kit_audit_logs.changed_by_user_id."""
    cid = getattr(kit, "created_by_user_id", None)
    if cid is not None and int(cid) > 0:
        return int(cid)
    row = db.scalar(
        select(KitAuditLog)
        .where(
            KitAuditLog.kit_id == int(kit.id),
            KitAuditLog.changed_by_user_id.is_not(None),
        )
        .order_by(KitAuditLog.changed_at.asc(), KitAuditLog.id.asc())
        .limit(1)
    )
    if row is not None and row.changed_by_user_id is not None:
        return int(row.changed_by_user_id)
    return None


def user_can_create_kit(user: AuthUser) -> bool:
    return user.role == UserRole.MASTER or role_is_admin_staff(user.role)


def user_can_edit_kit(db: Session, user: AuthUser, kit: Kit) -> bool:
    """Админы — любой комплект; мастер — только свой (создатель)."""
    if role_is_admin_staff(user.role):
        return True
    if user.role != UserRole.MASTER:
        return False
    creator = kit_creator_user_id(db, kit)
    return creator is not None and int(creator) == int(user.id)
