"""Referências vigentes (diária e soldo) e faltas com mensagem clara.

Decisão D5/D6 (`docs/ai/playbooks/cegep-cache/design.md`): sem valor
vigente não se grava missão nem se altera tabela que descubra missão
viva. O cálculo coleta as faltas e levanta `ReferenciasAusentes`; quem
chama converte em 400 com `mensagens_faltas`.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import astuple, dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.shared.estados_cidades import Cidade


@dataclass(frozen=True)
class ReferenciaVigente:
    id: int
    valor: Decimal


def resolver_referencia(data: date, lista) -> ReferenciaVigente | None:
    """Linha vigente na data (vigência inclusiva; fim nulo = aberta)."""
    for item in lista:
        if item.data_inicio <= data and (
            item.data_fim is None or data <= item.data_fim
        ):
            return ReferenciaVigente(id=item.id, valor=Decimal(item.valor))
    return None


@dataclass(frozen=True, order=True)
class FaltaReferencia:
    p_g: str
    sit: str
    tabela: Literal['diaria', 'soldo']
    data: date
    cidade_codigo: int | None = None
    grupo_pg: int | None = None
    grupo_cid: int | None = None


def _chave_ordem(campos: tuple) -> tuple:
    # `None` não compara com `int`/`str`: ele vem antes de qualquer valor.
    return tuple((x is not None, x) for x in campos)


class ReferenciasAusentes(Exception):
    def __init__(self, faltas: Iterable[FaltaReferencia]):
        self.faltas = sorted(
            set(faltas), key=lambda f: _chave_ordem(astuple(f))
        )
        super().__init__(f'{len(self.faltas)} referência(s) ausente(s)')


def _periodos(datas: list[date]) -> str:
    trechos: list[tuple[date, date]] = []
    for d in sorted(set(datas)):
        if trechos and d == trechos[-1][1] + timedelta(days=1):
            trechos[-1] = (trechos[-1][0], d)
        else:
            trechos.append((d, d))
    fmt = '%d/%m/%Y'
    return ', '.join(
        ini.strftime(fmt)
        if ini == fim
        else f'{ini.strftime(fmt)} a {fim.strftime(fmt)}'
        for ini, fim in trechos
    )


def mensagens_faltas(
    faltas: Iterable[FaltaReferencia], nomes_cidade: Mapping[int, str]
) -> list[str]:
    sem_grupo: set[str] = set()
    grupos: dict[tuple, list[date]] = defaultdict(list)
    for f in faltas:
        if f.tabela == 'diaria' and f.grupo_pg is None:
            sem_grupo.add(f.p_g)
            continue
        chave = (
            0 if f.tabela == 'diaria' else 1,
            f.p_g,
            f.grupo_pg,
            f.grupo_cid,
            f.cidade_codigo if f.tabela == 'diaria' else None,
        )
        grupos[chave].append(f.data)
    msgs = [
        f'- O posto {pg.upper()} não tem grupo de diária cadastrado'
        for pg in sorted(sem_grupo)
    ]
    for (tab, pg, gpg, gcid, cid), datas in sorted(
        grupos.items(), key=lambda kv: _chave_ordem(kv[0])
    ):
        periodo = _periodos(datas)
        if tab == 1:
            msgs.append(
                f'- Não há soldo vigente para {pg.upper()} em {periodo}'
            )
        else:
            cidade = nomes_cidade.get(cid, str(cid))
            msgs.append(
                f'- Não há diária vigente para {pg.upper()} (grupo {gpg}) '
                f'em {cidade} (grupo de cidade {gcid}) em {periodo}'
            )
    return msgs


async def nomes_cidades(
    codigos: Iterable[int], session: AsyncSession
) -> dict[int, str]:
    codigos = {c for c in codigos if c is not None}
    if not codigos:
        return {}
    rows = await session.execute(
        select(Cidade.codigo, Cidade.nome, Cidade.uf).where(
            Cidade.codigo.in_(codigos)
        )
    )
    return {cod: f'{nome}-{uf}'.upper() for cod, nome, uf in rows}
