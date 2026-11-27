from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Identity, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from fcontrol_api.models.shared.users import User

from .base import Base


class CustoHistorico(Base):
    """Uma linha por missão sempre que algum total por combinação muda."""

    __tablename__ = 'custo_historico'

    id: Mapped[int] = mapped_column(Identity(), init=False, primary_key=True)
    # Sem FK: o histórico sobrevive à exclusão da missão.
    missao_id: Mapped[int] = mapped_column(index=True)
    origem: Mapped[str] = mapped_column(String(20))
    versao_depois: Mapped[int]
    totais_depois: Mapped[dict] = mapped_column(JSONB)
    versao_antes: Mapped[int | None] = mapped_column(default=None)
    totais_antes: Mapped[dict | None] = mapped_column(JSONB, default=None)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey(User.id), default=None
    )
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), init=False, server_default=func.now()
    )
