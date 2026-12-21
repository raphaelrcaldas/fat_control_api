from datetime import date

from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from fcontrol_api.models.shared.aeronaves import ProjetoAnv
from fcontrol_api.models.shared.users import User

from .base import Base


class HorasAntCadastro(Base):
    """Saldo de horas anteriores ao FATCONTROL: cabeçalho, um por pessoa.

    Chave na pessoa (`user_id`), não no vínculo de tripulante: as horas são
    dela em qualquer organização. Quem gravou, quando e por qual
    organização ficam na auditoria (`estatistica.horas_anteriores`).
    Sem `ondelete` na FK: excluir usuário com cadastro é barrado.
    """

    __tablename__ = 'horas_ant_cadastros'

    user_id: Mapped[int] = mapped_column(
        ForeignKey(User.id, name='fk_horas_ant_cadastros_user'),
        primary_key=True,
    )
    # Data do extrato do sistema oficial: o saldo vale no início do dia.
    data_cadastro: Mapped[date]
    obs: Mapped[str | None] = mapped_column(String(500), default=None)


class HorasAntLinha(Base):
    """Saldo de um projeto no cadastro, em minutos."""

    __tablename__ = 'horas_ant_linhas'
    # O `Base` do schema define `{'schema': 'estatistica'}`; declarar
    # constraints substitui o atributo, então o dicionário vai no fim.
    __table_args__ = (
        CheckConstraint('min_total >= 0', name='ck_horas_ant_min_total_nn'),
        CheckConstraint('min_ano >= 0', name='ck_horas_ant_min_ano_nn'),
        CheckConstraint(
            'min_ano <= min_total', name='ck_horas_ant_min_ano_le_total'
        ),
        {'schema': 'estatistica'},
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey(
            HorasAntCadastro.user_id,
            ondelete='CASCADE',
            name='fk_horas_ant_linhas_cadastro',
        ),
        primary_key=True,
    )
    projeto: Mapped[str] = mapped_column(
        String(2),
        ForeignKey(
            ProjetoAnv.id_projeto,
            onupdate='CASCADE',
            name='fk_horas_ant_linhas_projeto',
        ),
        primary_key=True,
    )
    min_total: Mapped[int]
    min_ano: Mapped[int]
    ultimo_voo: Mapped[date | None] = mapped_column(default=None)
