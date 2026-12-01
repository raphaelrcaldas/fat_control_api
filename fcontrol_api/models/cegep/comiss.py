from datetime import date
from decimal import Decimal

from sqlalchemy import ForeignKey, Identity, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from fcontrol_api.models.shared.tenant import Tenant
from fcontrol_api.models.shared.users import User

from .base import Base


class Comissionamento(Base):
    __tablename__ = 'comissionamento'

    id: Mapped[int] = mapped_column(Identity(), init=False, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey(User.id))
    status: Mapped[str]
    dep: Mapped[bool]
    # Escopo multi-tenant: FK cross-Base usa o objeto-Column
    uae: Mapped[str] = mapped_column(
        String(20),
        ForeignKey(
            Tenant.organizacao_id,
            ondelete='RESTRICT',
            onupdate='CASCADE',
        ),
    )
    cache_calc: Mapped[dict] = mapped_column(
        JSONB, server_default='{}', nullable=False, init=False
    )

    data_ab: Mapped[date]
    qtd_aj_ab: Mapped[float]
    valor_aj_ab: Mapped[Decimal] = mapped_column(Numeric(14, 2))

    data_fc: Mapped[date]
    qtd_aj_fc: Mapped[float]
    valor_aj_fc: Mapped[Decimal] = mapped_column(Numeric(14, 2))

    dias_cumprir: Mapped[int] = mapped_column(nullable=True)

    doc_prop: Mapped[str]
    doc_aut: Mapped[str]
    doc_enc: Mapped[str] = mapped_column(nullable=True)

    user = relationship(
        User, backref='comissionamento', lazy='selectin', uselist=False
    )
