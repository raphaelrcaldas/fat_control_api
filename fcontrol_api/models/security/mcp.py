import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Identity,
    SmallInteger,
    String,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from fcontrol_api.models.shared.tenant import Tenant
from fcontrol_api.models.shared.users import User

from .base import Base


class McpToken(Base):
    """Token pessoal com que o servidor MCP age em nome do usuário."""

    __tablename__ = 'mcp_tokens'

    id: Mapped[int] = mapped_column(Identity(), init=False, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(User.id))
    uae: Mapped[str] = mapped_column(
        String(20),
        ForeignKey(
            Tenant.organizacao_id,
            ondelete='RESTRICT',
            onupdate='CASCADE',
        ),
    )
    nome: Mapped[str] = mapped_column(String(80))
    # SHA-256 do valor: o token em si nunca é gravado.
    token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, repr=False
    )
    pode_cadastrar: Mapped[bool]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), init=False, nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), init=False, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), init=False, server_default=func.now()
    )


class McpPrevia(Base):
    """Etapas validadas pelo MCP, à espera da aprovação para gravar.

    `cadastrar_etapas` grava o que está em `conteudo`, nunca dados reenviados.
    A prévia usada guarda a missão criada: repetir a chamada não duplica.
    """

    __tablename__ = 'mcp_previas'

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, init=False, primary_key=True, default_factory=uuid.uuid4
    )
    token_id: Mapped[int] = mapped_column(ForeignKey(McpToken.id))
    uae: Mapped[str] = mapped_column(
        String(20),
        ForeignKey(
            Tenant.organizacao_id,
            ondelete='RESTRICT',
            onupdate='CASCADE',
        ),
    )
    conteudo: Mapped[dict] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Sem FK: a missão pode ser excluída depois
    missao_id: Mapped[int | None] = mapped_column(
        SmallInteger, init=False, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), init=False, server_default=func.now()
    )
