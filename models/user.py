from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, String, func, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database.base import Base


if TYPE_CHECKING:
    from models.player_profile import PlayerProfile
    from models.role import Role


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True, nullable=False)
    email: Mapped[str | None] = mapped_column(String(120), unique=True, index=True, nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)

    # เชื่อมกับตาราง roles (1 = user, 2 = admin)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), default=1, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    role: Mapped["Role"] = relationship(back_populates="users")
    profile: Mapped["PlayerProfile"] = relationship(
        back_populates="user", uselist=False, cascade="all, delete-orphan"
    )