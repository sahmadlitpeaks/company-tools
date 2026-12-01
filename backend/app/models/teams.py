"""Per-user delegated Microsoft Teams connections; message bodies are never stored."""
import uuid

from sqlalchemy import ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin


class TeamsConnection(TimestampMixin, Base):
    __tablename__ = "teams_connections"
    __table_args__ = (
        UniqueConstraint("tenant_id", "object_id", name="uq_teams_connection_identity"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[str] = mapped_column(String(64))
    object_id: Mapped[str] = mapped_column(String(64))
    client_id: Mapped[str] = mapped_column(String(64))
    token_cipher: Mapped[str] = mapped_column(Text)
    token_version: Mapped[int] = mapped_column(Integer, default=1)
