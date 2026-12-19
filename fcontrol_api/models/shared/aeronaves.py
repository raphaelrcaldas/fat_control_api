from datetime import datetime, timezone

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Identity,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base


class ProjetoAnv(Base):
    __tablename__ = 'projetos_anvs'

    id_projeto: Mapped[str] = mapped_column(String(2), primary_key=True)
    modelo: Mapped[str] = mapped_column(
        String(20), nullable=False, unique=True
    )
    # Projeto de simulador: marcado só na criação e imutável depois, porque
    # trocá-lo reclassificaria o histórico (horas por aeronave, relatórios
    # de voo) e divergiria de `Missao.is_simulador`, gravado na missão.
    is_sim: Mapped[bool] = mapped_column(default=False, server_default='false')


class TenantProjeto(Base):
    """Projetos (modelos de aeronave) operados por cada tenant.

    Associativa N:M entre `tenants` e `projetos_anvs`. As aeronaves são um
    diretório global (sem `uae`); o escopo por organização é feito por aqui:
    uma org só enxerga/cadastra a frota dos projetos que opera.
    """

    __tablename__ = 'tenant_projetos'
    __table_args__ = (
        UniqueConstraint('uae', 'projeto', name='uq_tenant_projeto'),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True, init=False)
    uae: Mapped[str] = mapped_column(
        String(20),
        ForeignKey(
            'tenants.organizacao_id',
            ondelete='CASCADE',
            onupdate='CASCADE',
            name='fk_tenant_projetos_uae',
        ),
    )
    projeto: Mapped[str] = mapped_column(
        String(2),
        ForeignKey(
            'projetos_anvs.id_projeto',
            ondelete='RESTRICT',
            onupdate='CASCADE',
            name='fk_tenant_projetos_projeto',
        ),
    )


class Aeronave(Base):
    __tablename__ = 'aeronaves'

    matricula: Mapped[str] = mapped_column(String(4), primary_key=True)
    active: Mapped[bool]
    sit: Mapped[str] = mapped_column(String(2))
    obs: Mapped[str | None]
    projeto: Mapped[str] = mapped_column(
        String(2),
        ForeignKey(
            'projetos_anvs.id_projeto',
            onupdate='CASCADE',
            name='fk_aeronaves_projeto',
        ),
        default='C8',
        server_default='C8',
    )
    # Cópia de `ProjetoAnv.is_sim`, gravada na criação. O `server_default`
    # cobre o intervalo em que a coluna deixa de ser mapeada e ainda existe.
    is_sim: Mapped[bool] = mapped_column(default=False, server_default='false')
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        init=False,
        default=None,
        onupdate=lambda: datetime.now(timezone.utc),
    )

    proj: Mapped['ProjetoAnv'] = relationship(
        'ProjetoAnv', lazy='joined', init=False
    )
