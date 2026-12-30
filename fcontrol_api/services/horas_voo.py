"""Horas de voo por pessoa e projeto: saldo do cadastro + etapas.

Função única de cálculo (especificação em
`docs/dominio/cadastro-horas-anteriores.md`, "Regras de cálculo"). Devolve
as parcelas separadas — saldo do cadastro de horas anteriores e etapas
lançadas a partir dele —; quem consome soma. Nenhum consumidor lê as
tabelas do cadastro nem refaz a fronteira.

- Etapas de **todas** as organizações, por qualquer vínculo `Tripulante`
  da pessoa, deduplicadas por etapa.
- Fronteira no **início** do dia de cadastro: etapa com
  `data >= data_cadastro` soma; a anterior está absorvida no saldo.
- "Hoje" é parâmetro (`ref`, `hoje`): o serviço não lê o relógio.
"""

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from typing import Literal

from sqlalchemy import Select, case, or_, select, union_all
from sqlalchemy import func as sql_func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    Missao,
    OIEtapa,
    TripEtapa,
)
from fcontrol_api.models.estatistica.horas_anteriores import (
    HorasAntCadastro,
    HorasAntLinha,
)
from fcontrol_api.models.shared.aeronaves import Aeronave, ProjetoAnv
from fcontrol_api.models.shared.funcoes import Funcao, FuncaoUae
from fcontrol_api.models.shared.tripulantes import Tripulante

# `TripEtapa.func_bordo` que credita os pousos da etapa nos relatórios
# individuais do tripulante.
POSICOES_COM_POUSO = ('1P', 'IN', 'AL')


@dataclass(frozen=True)
class HorasProjeto:
    projeto: str  # id_projeto
    modelo: str
    is_sim: bool
    saldo_total: int  # min_total do cadastro (0 sem linha)
    saldo_ano: int  # min_ano, só se o cadastro é do ano de `ref`
    etapas_total: int  # etapas em [data_cadastro, ref]
    etapas_ano: int  # etapas no ano de `ref`, a partir do cadastro
    ultimo_voo: date | None  # o mais recente entre etapas e cadastro


@dataclass(frozen=True)
class HorasPessoa:
    estado: Literal['disponivel', 'sem_cadastro', 'indisponivel']
    data_cadastro: date | None
    projetos: list[HorasProjeto]  # vazio quando indisponível


@dataclass(frozen=True)
class SaldoAno:
    projeto: str
    modelo: str
    is_sim: bool
    min_ano: int
    ultimo_voo: date | None


@dataclass(frozen=True)
class JanelaAno:
    disponivel: bool  # False: ano anterior ao do cadastro
    data_cadastro: date | None
    inicio: date  # 01/01 do ano, ou data_cadastro no ano dele
    fim: date  # min(31/12 do ano, hoje)
    # Linhas com min_ano > 0; vazio fora do ano do cadastro.
    saldos: list[SaldoAno]


async def calcular_horas(
    session: AsyncSession, user_ids: Collection[int], ref: date
) -> dict[int, HorasPessoa]:
    """Saldo e etapas por pessoa e projeto na data de referência `ref`.

    Uma entrada para cada `user_id` pedido (na ordem pedida), inclusive
    quem não existe em tabela nenhuma (`sem_cadastro`, sem projetos).
    Uma consulta, qualquer que seja o número de pessoas: etapas agregadas
    por pessoa e projeto, linhas e cabeçalho do cadastro, em `FULL JOIN`
    (ordenado no banco por `is_sim` e `modelo`, mesma collation do
    catálogo do cadastro). A data de cadastro que decide o estado é a
    mesma que filtrou as etapas: um `PUT` concorrente não mistura as duas.
    """
    ids = list(dict.fromkeys(user_ids))
    if not ids:
        return {}

    # Deduplicação ANTES da soma: um par (pessoa, etapa) por etapa, mesmo
    # com a pessoa na tripulação por dois vínculos ou duas funções.
    pares = (
        select(Tripulante.user_id, TripEtapa.etapa_id)
        .join(TripEtapa, TripEtapa.trip_id == Tripulante.id)
        .where(Tripulante.user_id.in_(ids))
        .distinct()
        .subquery('pares')
    )
    # `sum(smallint)` no PostgreSQL é `bigint`: o total não estoura em
    # 32767 como `Etapa.tvoo`.
    etapas = (
        select(
            pares.c.user_id,
            Aeronave.projeto,
            sql_func.sum(Etapa.tvoo).label('total'),
            sql_func
            .sum(Etapa.tvoo)
            .filter(Etapa.data >= date(ref.year, 1, 1))
            .label('ano'),
            sql_func.max(Etapa.data).label('ultimo_voo'),
        )
        .select_from(pares)
        .join(Etapa, Etapa.id == pares.c.etapa_id)
        .join(Aeronave, Aeronave.matricula == Etapa.anv)
        .outerjoin(
            HorasAntCadastro, HorasAntCadastro.user_id == pares.c.user_id
        )
        .where(
            Etapa.data <= ref,
            or_(
                HorasAntCadastro.data_cadastro.is_(None),
                Etapa.data >= HorasAntCadastro.data_cadastro,
            ),
        )
        .group_by(pares.c.user_id, Aeronave.projeto)
        .subquery('etapas')
    )
    linhas = (
        select(HorasAntLinha).where(HorasAntLinha.user_id.in_(ids)).subquery()
    )
    cadastros = (
        select(HorasAntCadastro.user_id, HorasAntCadastro.data_cadastro)
        .where(HorasAntCadastro.user_id.in_(ids))
        .subquery('cadastros')
    )
    projeto_de = sql_func.coalesce(etapas.c.user_id, linhas.c.user_id)
    # Cabeçalho sem linha nem etapa sai numa linha sem projeto.
    user_id = sql_func.coalesce(cadastros.c.user_id, projeto_de)
    rows = await session.execute(
        select(
            user_id.label('user_id'),
            cadastros.c.data_cadastro,
            ProjetoAnv.id_projeto,
            ProjetoAnv.modelo,
            ProjetoAnv.is_sim,
            sql_func.coalesce(linhas.c.min_total, 0).label('min_total'),
            sql_func.coalesce(linhas.c.min_ano, 0).label('min_ano'),
            linhas.c.ultimo_voo.label('ultimo_saldo'),
            sql_func.coalesce(etapas.c.total, 0).label('etapas_total'),
            sql_func.coalesce(etapas.c.ano, 0).label('etapas_ano'),
            etapas.c.ultimo_voo.label('ultima_etapa'),
        )
        .select_from(etapas)
        .join(
            linhas,
            (linhas.c.user_id == etapas.c.user_id)
            & (linhas.c.projeto == etapas.c.projeto),
            full=True,
        )
        .join(cadastros, cadastros.c.user_id == projeto_de, full=True)
        .outerjoin(
            ProjetoAnv,
            ProjetoAnv.id_projeto
            == sql_func.coalesce(etapas.c.projeto, linhas.c.projeto),
        )
        .order_by(user_id, ProjetoAnv.is_sim, ProjetoAnv.modelo)
    )

    datas_cadastro: dict[int, date] = {}
    projetos: dict[int, list[HorasProjeto]] = defaultdict(list)
    for r in rows:
        if r.data_cadastro is not None:
            datas_cadastro[r.user_id] = r.data_cadastro
        if r.id_projeto is None:
            continue
        datas = [d for d in (r.ultimo_saldo, r.ultima_etapa) if d is not None]
        projetos[r.user_id].append(
            HorasProjeto(
                projeto=r.id_projeto,
                modelo=r.modelo,
                is_sim=r.is_sim,
                saldo_total=r.min_total,
                saldo_ano=(
                    r.min_ano
                    if r.data_cadastro and r.data_cadastro.year == ref.year
                    else 0
                ),
                etapas_total=r.etapas_total,
                etapas_ano=r.etapas_ano,
                ultimo_voo=max(datas, default=None),
            )
        )

    resultado: dict[int, HorasPessoa] = {}
    for uid in ids:
        data_cadastro = datas_cadastro.get(uid)
        if data_cadastro is None:
            resultado[uid] = HorasPessoa('sem_cadastro', None, projetos[uid])
        elif ref < data_cadastro:
            resultado[uid] = HorasPessoa('indisponivel', data_cadastro, [])
        else:
            resultado[uid] = HorasPessoa(
                'disponivel', data_cadastro, projetos[uid]
            )
    return resultado


async def horas_no_ano_por_tripulante(
    session: AsyncSession,
    trip_ids: Collection[int],
    ano: int,
    hoje: date,
    *,
    posicoes: Collection[str] | None,
    com_saldo: bool,
) -> dict[int, int]:
    """Minutos no ano da pessoa de cada vínculo, no projeto dele.

    Consumidor: Pau de Sebo. Soma as etapas reais (sem simulador) de `ano`
    até `hoje`, a partir da data do cadastro, voadas pela pessoa — por
    qualquer vínculo, em qualquer organização — em aeronave do projeto do
    tripulante pedido e numa das `posicoes` a bordo (`None` = todas). Com
    `com_saldo`, mais o `min_ano` desse projeto, se o cadastro é de `ano`.
    Uma entrada para cada `trip_id` pedido (0 quando nada), numa consulta.
    """
    ids = list(dict.fromkeys(trip_ids))
    if not ids:
        return {}

    jan1, dez31 = date(ano, 1, 1), date(ano, 12, 31)
    alvo = (
        select(
            Tripulante.id.label('trip_id'),
            Tripulante.user_id,
            ProjetoAnv.id_projeto.label('projeto'),
        )
        .join(ProjetoAnv, ProjetoAnv.modelo == Tripulante.proj)
        .where(Tripulante.id.in_(ids))
        .cte('alvo')
    )
    vinculo = aliased(Tripulante)
    filtros = [
        Etapa.data >= jan1,
        Etapa.data <= min(dez31, hoje),
        Missao.is_simulador.is_(False),
        or_(
            HorasAntCadastro.data_cadastro.is_(None),
            Etapa.data >= HorasAntCadastro.data_cadastro,
        ),
    ]
    if posicoes is not None:
        filtros.append(TripEtapa.func_bordo.in_(posicoes))
    # Deduplicação ANTES da soma, como em `calcular_horas`: a etapa com a
    # pessoa a bordo por dois vínculos é uma linha só.
    pares = (
        select(alvo.c.trip_id, Etapa.id, Etapa.tvoo)
        .select_from(alvo)
        .join(vinculo, vinculo.user_id == alvo.c.user_id)
        .join(TripEtapa, TripEtapa.trip_id == vinculo.id)
        .join(Etapa, Etapa.id == TripEtapa.etapa_id)
        .join(Missao, Missao.id == Etapa.missao_id)
        .join(
            Aeronave,
            (Aeronave.matricula == Etapa.anv)
            & (Aeronave.projeto == alvo.c.projeto),
        )
        .outerjoin(
            HorasAntCadastro, HorasAntCadastro.user_id == alvo.c.user_id
        )
        .where(*filtros)
        .distinct()
        .subquery('pares')
    )
    etapas = (
        select(pares.c.trip_id, sql_func.sum(pares.c.tvoo).label('minutos'))
        .group_by(pares.c.trip_id)
        .subquery('etapas')
    )
    minutos = sql_func.coalesce(etapas.c.minutos, 0)
    consulta = (
        select(alvo.c.trip_id)
        .select_from(alvo)
        .outerjoin(etapas, etapas.c.trip_id == alvo.c.trip_id)
    )
    if com_saldo:
        consulta = consulta.outerjoin(
            HorasAntCadastro,
            (HorasAntCadastro.user_id == alvo.c.user_id)
            & HorasAntCadastro.data_cadastro.between(jan1, dez31),
        ).outerjoin(
            HorasAntLinha,
            (HorasAntLinha.user_id == HorasAntCadastro.user_id)
            & (HorasAntLinha.projeto == alvo.c.projeto),
        )
        minutos += sql_func.coalesce(HorasAntLinha.min_ano, 0)

    horas = dict.fromkeys(ids, 0)
    rows = await session.execute(consulta.add_columns(minutos))
    horas.update(rows.tuples().all())
    return horas


async def ultimo_voo_por_tripulante(
    session: AsyncSession,
    trip_ids: Collection[int],
    *,
    posicoes: Collection[str] | None,
    com_cadastro: bool,
    intervalo: tuple[date, date] | None,
) -> dict[int, date | None]:
    """Último voo da pessoa de cada vínculo, no projeto dele.

    Consumidor: Pau de Sebo (último voo e DSV). O mais recente entre as
    etapas reais (sem simulador) da pessoa — por qualquer vínculo, em
    qualquer organização — em aeronave do projeto do tripulante pedido, e o
    `ultimo_voo` da linha desse projeto no cadastro de horas anteriores.
    Diferente das horas, **não há fronteira em `data_cadastro`**: a etapa
    anterior a ela também é voo (é o máximo, não soma).

    Etapas só nas `posicoes` a bordo (`None` = todas). O cadastro não tem
    posição: `com_cadastro=False` o deixa de fora.
    `intervalo` (inclusivo) recorta etapas e cadastro. Uma entrada para cada
    `trip_id` pedido (`None` quando nunca voou), numa consulta.
    """
    ids = list(dict.fromkeys(trip_ids))
    if not ids:
        return {}

    alvo = (
        select(
            Tripulante.id.label('trip_id'),
            Tripulante.user_id,
            ProjetoAnv.id_projeto.label('projeto'),
        )
        .join(ProjetoAnv, ProjetoAnv.modelo == Tripulante.proj)
        .where(Tripulante.id.in_(ids))
        .cte('alvo')
    )
    vinculo = aliased(Tripulante)
    filtros = [Missao.is_simulador.is_(False)]
    if posicoes is not None:
        filtros.append(TripEtapa.func_bordo.in_(posicoes))
    voos = (
        select(alvo.c.trip_id, Etapa.data.label('data'))
        .select_from(alvo)
        .join(vinculo, vinculo.user_id == alvo.c.user_id)
        .join(TripEtapa, TripEtapa.trip_id == vinculo.id)
        .join(Etapa, Etapa.id == TripEtapa.etapa_id)
        .join(Missao, Missao.id == Etapa.missao_id)
        .join(
            Aeronave,
            (Aeronave.matricula == Etapa.anv)
            & (Aeronave.projeto == alvo.c.projeto),
        )
        .where(*filtros)
    )
    if com_cadastro:
        voos = union_all(
            voos,
            select(alvo.c.trip_id, HorasAntLinha.ultimo_voo)
            .select_from(alvo)
            .join(
                HorasAntLinha,
                (HorasAntLinha.user_id == alvo.c.user_id)
                & (HorasAntLinha.projeto == alvo.c.projeto),
            ),
        )
    datas = voos.subquery('datas')
    consulta = select(datas.c.trip_id, sql_func.max(datas.c.data)).group_by(
        datas.c.trip_id
    )
    if intervalo is not None:
        consulta = consulta.where(datas.c.data.between(*intervalo))

    ultimos: dict[int, date | None] = dict.fromkeys(ids)
    rows = await session.execute(consulta)
    ultimos.update(rows.tuples().all())
    return ultimos


def etapas_da_pessoa(
    user_id: int,
    inicio: date | None,
    fim: date,
    *,
    funcoes_de: str | None = None,
) -> Select:
    """Etapas da pessoa em `[inicio, fim]`, de qualquer organização.

    Por qualquer vínculo `Tripulante` dela; `inicio=None` = sem piso. Uma
    linha por etapa: as colunas de `consultar_etapas` sem vínculos mais
    `projeto` e `proj_is_sim` (marca do projeto; `is_simulador` continua a
    da missão). Com `funcoes_de=<org>`, uma linha por etapa e função
    exercida (`DISTINCT`), com `func` e `nome` (personalizado dessa
    organização, senão o padrão, senão o código): a mesma função por dois
    vínculos na mesma etapa sai uma vez só. Consulta nova:
    `consultar_etapas` filtra uma organização e um vínculo.

    `pousos` é o da etapa se a pessoa ocupou, por qualquer vínculo, uma das
    `POSICOES_COM_POUSO`; senão 0, igual em todas as linhas da etapa.
    """
    vinculos = select(Tripulante.id).where(Tripulante.user_id == user_id)
    filtros = [
        Etapa.data <= fim,
        Etapa.id.in_(
            select(TripEtapa.etapa_id).where(TripEtapa.trip_id.in_(vinculos))
        ),
    ]
    if inicio is not None:
        filtros.append(Etapa.data >= inicio)
    regimes = (
        select(
            OIEtapa.etapa_id,
            sql_func
            .sum(OIEtapa.tvoo)
            .filter(OIEtapa.reg == 'd')
            .label('diurno'),
            sql_func
            .sum(OIEtapa.tvoo)
            .filter(OIEtapa.reg.in_(('n', 'v')))
            .label('noturno'),
            sql_func.sum(OIEtapa.tvoo).filter(OIEtapa.reg == 'v').label('nvg'),
        )
        .join(Etapa, Etapa.id == OIEtapa.etapa_id)
        .where(*filtros)
        .group_by(OIEtapa.etapa_id)
        .subquery()
    )
    consulta = (
        select(
            Etapa.id,
            Etapa.data,
            Etapa.tvoo,
            case(
                (
                    Etapa.id.in_(
                        select(TripEtapa.etapa_id).where(
                            TripEtapa.trip_id.in_(vinculos),
                            TripEtapa.func_bordo.in_(POSICOES_COM_POUSO),
                        )
                    ),
                    Etapa.pousos,
                ),
                else_=0,
            ).label('pousos'),
            Missao.is_simulador,
            ProjetoAnv.modelo,
            sql_func.coalesce(regimes.c.diurno, 0).label('diurno'),
            sql_func.coalesce(regimes.c.noturno, 0).label('noturno'),
            sql_func.coalesce(regimes.c.nvg, 0).label('nvg'),
            ProjetoAnv.id_projeto.label('projeto'),
            ProjetoAnv.is_sim.label('proj_is_sim'),
        )
        .select_from(Etapa)
        .join(Missao, Missao.id == Etapa.missao_id)
        .join(Aeronave, Aeronave.matricula == Etapa.anv)
        .join(ProjetoAnv, ProjetoAnv.id_projeto == Aeronave.projeto)
        .outerjoin(regimes, regimes.c.etapa_id == Etapa.id)
        .where(*filtros)
    )
    if funcoes_de is not None:
        consulta = (
            consulta
            .join(
                TripEtapa,
                (TripEtapa.etapa_id == Etapa.id)
                & TripEtapa.trip_id.in_(vinculos),
            )
            .outerjoin(Funcao, Funcao.cod == TripEtapa.func)
            .outerjoin(
                FuncaoUae,
                (FuncaoUae.func_cod == TripEtapa.func)
                & (FuncaoUae.uae == funcoes_de),
            )
            .add_columns(
                TripEtapa.func,
                sql_func.coalesce(
                    FuncaoUae.nome_custom, Funcao.nome, TripEtapa.func
                ).label('nome'),
            )
            .distinct()
        )
    return consulta


async def janela_do_ano(
    session: AsyncSession, user_id: int, ano: int, hoje: date
) -> JanelaAno:
    """Fronteira do ano `ano` para relatórios anuais da pessoa.

    Única fonte da regra para relatórios por ano: sem cadastro ou em ano
    posterior ao dele, o ano inteiro; no ano do cadastro, a partir da data
    e com os saldos de `min_ano > 0`; em ano anterior, `disponivel=False`
    (o total por projeto não existe) e o ano inteiro para o resto. `fim` é
    limitado por `hoje`; em ano futuro fica antes de `inicio`, e quem
    consome recebe a janela vazia como está.
    """
    data_cadastro = await session.scalar(
        select(HorasAntCadastro.data_cadastro).where(
            HorasAntCadastro.user_id == user_id
        )
    )
    inicio = date(ano, 1, 1)
    fim = min(date(ano, 12, 31), hoje)
    if data_cadastro is None or ano != data_cadastro.year:
        return JanelaAno(
            disponivel=data_cadastro is None or ano > data_cadastro.year,
            data_cadastro=data_cadastro,
            inicio=inicio,
            fim=fim,
            saldos=[],
        )
    saldos = await session.execute(
        select(
            HorasAntLinha.projeto,
            ProjetoAnv.modelo,
            ProjetoAnv.is_sim,
            HorasAntLinha.min_ano,
            HorasAntLinha.ultimo_voo,
        )
        .join(ProjetoAnv, ProjetoAnv.id_projeto == HorasAntLinha.projeto)
        .where(HorasAntLinha.user_id == user_id, HorasAntLinha.min_ano > 0)
        .order_by(ProjetoAnv.is_sim, ProjetoAnv.modelo)
    )
    return JanelaAno(
        disponivel=True,
        data_cadastro=data_cadastro,
        inicio=data_cadastro,
        fim=fim,
        saldos=[SaldoAno(**r._mapping) for r in saldos],
    )
