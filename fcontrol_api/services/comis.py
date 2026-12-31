from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from decimal import Decimal
from http import HTTPStatus
from typing import Literal

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import and_, func, inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm.attributes import set_committed_value

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.missoes import FragMis, PernoiteFrag, UserFrag
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)
from fcontrol_api.schemas.cegep.missoes import UserFragMis
from fcontrol_api.services.custos import (
    avaliar_cache,
    calcular_custos_frag_mis,
    carregar_caches_custo,
    comparar_com_calculo,
    total_combinacao,
)
from fcontrol_api.services.custos.calculo import VERSAO_FORMULA
from fcontrol_api.services.custos.congelamento import missoes_congeladas
from fcontrol_api.services.custos.formato import (
    CacheComissV2,
    CacheMissaoV2,
    ContribuicaoV2,
    q,
)
from fcontrol_api.services.custos.referencias import (
    ReferenciasAusentes,
    mensagens_faltas,
    nomes_cidades,
)
from fcontrol_api.utils.datas import listar_datas_entre

# Campos que definem o retrato de um comissionamento fechado: mexer em
# qualquer um exige reabri-lo. Os demais (documentos) seguem editáveis.
CAMPOS_FINANCEIROS_COMISS = (
    'data_ab',
    'data_fc',
    'dias_cumprir',
    'valor_aj_ab',
    'valor_aj_fc',
    'qtd_aj_ab',
    'qtd_aj_fc',
)
ROTULOS_CAMPOS_COMISS = {
    'data_ab': 'data de abertura',
    'data_fc': 'data de fechamento',
    'dias_cumprir': 'dias a cumprir',
    'valor_aj_ab': 'valor da ajuda (abertura)',
    'valor_aj_fc': 'valor da ajuda (fechamento)',
    'qtd_aj_ab': 'quantidade de ajudas (abertura)',
    'qtd_aj_fc': 'quantidade de ajudas (fechamento)',
}


type MotivoComiss = Literal['ausente', 'nao_cobre', 'fechado']


async def comiss_impeditivos(
    user_ids: Collection[int],
    afast: datetime,
    regres: datetime,
    session: AsyncSession,
    active_org: str,
) -> dict[int, tuple[MotivoComiss, int | None]]:
    """Por que cada militar não pode ir comissionado neste período, com o
    comissionamento fechado, se for o caso. Quem pode fica fora do resultado.

    A missão precisa caber inteira num comissionamento aberto da org ativa.
    """
    comiss = (
        await session.scalars(
            select(Comissionamento).where(
                Comissionamento.user_id.in_(user_ids),
                Comissionamento.uae == active_org,
            )
        )
    ).all()

    impeditivos: dict[int, tuple[MotivoComiss, int | None]] = {}
    for user_id in user_ids:
        do_militar = [c for c in comiss if c.user_id == user_id]
        cobrindo = [
            c
            for c in do_militar
            if datetime.combine(c.data_ab, time(0, 0, 0)) <= afast
            and regres <= datetime.combine(c.data_fc, time(23, 59, 59))
        ]
        if not do_militar:
            impeditivos[user_id] = ('ausente', None)
        elif not cobrindo:
            impeditivos[user_id] = ('nao_cobre', None)
        elif all(c.status == 'fechado' for c in cobrindo):
            # Comissionamento fechado está congelado: a missão não entra
            # nem muda o fechamento sem a reabertura.
            impeditivos[user_id] = ('fechado', cobrindo[0].id)
    return impeditivos


async def verificar_usrs_comiss(
    users: list[UserFragMis],
    afast: datetime,
    regres: datetime,
    session: AsyncSession,
    active_org: str,
) -> None:
    """
    Recebe uma lista de usuários na missão e
    verifica se os mesmos estão comissionados e
    se a data da missão está contida na data do
    comissionamento
    """
    impeditivos = await comiss_impeditivos(
        [u.user_id for u in users], afast, regres, session, active_org
    )

    def com(motivo: MotivoComiss) -> list[UserFragMis]:
        return [
            u
            for u in users
            if impeditivos.get(u.user_id, (None,))[0] == motivo
        ]

    user_no_comiss = com('ausente')
    user_no_mis = com('nao_cobre')
    user_fechado = com('fechado')

    if user_no_mis or user_no_comiss or user_fechado:
        msg_parts = []
        if user_no_comiss:
            msg = 'Os seguintes militares não estão comissionados:'
            for uf in user_no_comiss:
                row = f'\n - {uf.user.p_g} {uf.user.nome_guerra}'.upper()
                msg += row
            msg_parts.append(msg)

        if user_no_mis:
            msg = (
                'Os seguintes militares não têm comissionamento '
                'cobrindo o período da missão:'
            )
            for uf in user_no_mis:
                msg += f'\n - {uf.user.p_g} {uf.user.nome_guerra}'.upper()
            msg_parts.append(msg)

        if user_fechado:
            msg = (
                'Os seguintes militares têm comissionamento fechado '
                'cobrindo o período da missão (reabra o comissionamento '
                'para incluir a missão):'
            )
            for uf in user_fechado:
                msg += f'\n - {uf.user.p_g} {uf.user.nome_guerra}'.upper()
            msg_parts.append(msg)

        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='\n\n'.join(msg_parts),
        )


async def verificar_conflito_comiss(
    user_id: int,
    data_ab: date,
    data_fc: date,
    session: AsyncSession,
    uae: str,
    comiss_id: int | None = None,
):
    # Benefício único global por militar. Só a validação cruza organizações;
    # a mensagem genérica não revela os registros que originaram o conflito.
    query = select(Comissionamento).where(
        and_(
            (Comissionamento.user_id == user_id),
            (Comissionamento.data_ab <= data_fc),
            (data_ab <= Comissionamento.data_fc),
        )
    )

    if comiss_id:
        query = query.where(Comissionamento.id != comiss_id)

    comiss_conflict = await session.scalar(query)
    if comiss_conflict:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Comissionamento em conflito de datas para este usuário',
        )


async def bloquear_militar_comiss(user_id: int, session: AsyncSession) -> None:
    """FOR NO KEY UPDATE serializa benefícios sem bloquear FKs de missão."""
    with session.no_autoflush:
        militar = await session.scalar(
            select(User.id)
            .where(User.id == user_id)
            .with_for_update(key_share=True)
        )
    if militar is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Militar não encontrado',
        )


async def buscar_comiss_aberto(
    user_id: int,
    session: AsyncSession,
    *,
    ignorar_id: int | None = None,
    preferir_org: str | None = None,
):
    """`(id, data_ab, uae)` de um comissionamento aberto do militar, ou None.

    Regra única de "tem aberto": vale para todas as organizações.
    `preferir_org` só decide qual volta quando há mais de um (dado legado).
    """
    query = select(
        Comissionamento.id, Comissionamento.data_ab, Comissionamento.uae
    ).where(
        Comissionamento.user_id == user_id,
        Comissionamento.status == 'aberto',
    )
    if ignorar_id is not None:
        query = query.where(Comissionamento.id != ignorar_id)
    if preferir_org is not None:
        query = query.order_by(
            (Comissionamento.uae == preferir_org).desc(),
            Comissionamento.data_ab.desc(),
        )
    return (await session.execute(query.limit(1))).first()


async def verificar_comiss_aberto(
    user_id: int,
    session: AsyncSession,
    comiss_id: int | None = None,
) -> None:
    if await buscar_comiss_aberto(user_id, session, ignorar_id=comiss_id):
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Já existe um comissionamento aberto para este usuário.',
        )


async def bloquear_comissionamentos(
    comiss_ids: list[int] | set[int], session: AsyncSession
) -> None:
    """Adquire locks em ordem crescente, antes de ler/escrever agregados.

    Ler colunas e evitar autoflush preserva campos pendentes da entidade
    pré-carregada e impede um UPDATE antes do lock.
    """
    if not comiss_ids:
        return
    with session.no_autoflush:
        rows = (
            (
                await session.execute(
                    select(Comissionamento.__table__)
                    .where(Comissionamento.id.in_(comiss_ids))
                    .order_by(Comissionamento.id)
                    .with_for_update()
                )
            )
            .mappings()
            .all()
        )
        # Depois da espera, READ COMMITTED devolve a versão atual do banco.
        # Atualiza só atributos limpos: os dados pendentes do chamador não
        # podem desaparecer, nem sofrer autoflush antes de obter o lock.
        current = {row['id']: row for row in rows}
        for entity in list(session.identity_map.values()):
            if not isinstance(entity, Comissionamento):
                continue
            state = inspect(entity)
            row = current.get(state.identity[0])
            if row is None:
                continue
            for key, value in row.items():
                if not state.attrs[key].history.has_changes():
                    set_committed_value(entity, key, value)


# ============================================================
# Funções de cache para comissionamento
# ============================================================


def filtro_missoes_periodo(uae, data_ab, data_fc):
    """Filtro canônico das missões que pertencem ao período de um
    comissionamento.

    Compara em granularidade de DATA (`afast.date()`/`regres.date()`), com
    `data_ab` e `data_fc` **inclusivos** — a mesma fronteira usada por
    `verificar_usrs_comiss` (gate ao salvar a missão) e por
    `localizar_comiss_por_missao` (gatilho de recálculo). As queries de
    agregação/leitura usavam `FragMis.regres <= data_fc`, que coage o
    `date` para 00:00 e excluía missões que regressam no próprio
    `data_fc` — divergindo dos demais pontos e fazendo a missão sumir do
    cache mesmo tendo sido validada para dentro do comissionamento.
    Centralizar a fronteira aqui evita que esses pontos voltem a divergir.

    `uae`/`data_ab`/`data_fc` aceitam valores Python ou colunas SQL (ex.:
    `Comissionamento.data_fc`), servindo tanto ao recálculo quanto aos
    joins correlacionados do update.
    """
    return and_(
        FragMis.uae == uae,
        func.date(FragMis.afast) >= data_ab,
        func.date(FragMis.regres) <= data_fc,
    )


def verificar_modulo(missoes: list[dict]) -> bool:
    """Recebe uma lista de missões e verifica
    se houve um afastamento de 16 dias ou mais
    em alguma delas.
    """
    DIAS_MODULO = 16

    datas_set: set[date] = set()
    for m in missoes:
        datas_set.update(
            listar_datas_entre(m['afast'].date(), m['regres'].date())
        )
    # Dedup obrigatório: missões encadeadas no mesmo dia (regresso de uma
    # no dia do afastamento da outra) repetem a data e, sem o set, o
    # dif == 0 resetava a contagem de dias consecutivos — módulos reais
    # de 16+ dias passavam despercebidos.
    datas = sorted(datas_set)

    dias_consec = 1
    for i, _ in enumerate(datas):
        anterior = datas[i - 1]
        atual = datas[i]

        dif = (atual - anterior).days

        if dif != 1:
            dias_consec = 1
            continue

        dias_consec += 1

        if dias_consec >= DIAS_MODULO:
            return True

    return False


async def recalcular_cache_comiss(
    comiss_id: int,
    session: AsyncSession,
) -> dict:
    """
    Recalcula o cache de um comissionamento específico.
    Retorna o dict com os valores calculados.
    """
    await bloquear_comissionamentos([comiss_id], session)
    comiss = await session.scalar(
        select(Comissionamento).where(Comissionamento.id == comiss_id)
    )
    if comiss is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Comissionamento não encontrado',
        )
    return await recalcular_cache_de(comiss, session)


def cache_calc_valido(cache_calc: dict | None) -> bool:
    """True se o `cache_calc` valida no formato v2 do agregado.

    O agregado legado (anterior ao script de deploy) não valida e deve ser
    sinalizado como inconsistente na leitura. Tipo que não é objeto JSON
    (lista, texto, `None`) também não valida.
    """
    if not isinstance(cache_calc, dict):
        return False
    try:
        CacheComissV2.model_validate(cache_calc)
    except (ValidationError, ArithmeticError):
        # Texto decimal absurdo (`1E+30`) estoura na aritmética do validador
        # com `InvalidOperation`, que não é `ValueError`.
        return False
    return True


# Acima disso o número deixa de ser dinheiro, dia ou diária: é lixo no JSONB.
_LIMITE_LEITURA = Decimal('1e15')
_CAMPOS_ZERADOS = {
    'dias_comp': 0,
    'diarias_comp': 0.0,
    'vals_comp': 0.0,
    'modulo': False,
    'completude': 0.0,
    'missoes_count': 0,
}


def _numero_legivel(valor) -> Decimal:
    """Número JSON (v1) ou texto decimal (v2) como `Decimal` finito e
    plausível; `ValueError` nos demais casos (nulo, booleano, texto, NaN,
    infinito, absurdo)."""
    if isinstance(valor, bool) or not isinstance(valor, int | float | str):
        raise ValueError(valor)
    try:
        numero = Decimal(str(valor))
    except ArithmeticError as exc:
        raise ValueError(valor) from exc
    if not numero.is_finite() or abs(numero) >= _LIMITE_LEITURA:
        raise ValueError(valor)
    return numero


def ler_cache_comiss(cache_calc) -> dict:
    """Leitura tolerante do `cache_calc` para as telas.

    Devolve `dias_comp`, `diarias_comp`, `vals_comp`, `modulo`,
    `completude`, `missoes_count` e `cache_inconsistente`. O agregado
    legado (v1, números JSON) mostra os valores antigos; qualquer cache que
    não valida como v2 sai com `cache_inconsistente=True`. Cache que não é
    objeto ou com campo ilegível (nulo, não numérico, não finito, absurdo)
    sai com zeros, sem derrubar a leitura.
    """
    valido = cache_calc_valido(cache_calc)
    if not isinstance(cache_calc, dict):
        return {**_CAMPOS_ZERADOS, 'cache_inconsistente': True}
    try:
        dias = _numero_legivel(cache_calc.get('dias_comp', 0))
        contagem = _numero_legivel(cache_calc.get('missoes_count', 0))
        if dias != dias.to_integral_value() or (
            contagem != contagem.to_integral_value()
        ):
            raise ValueError('contagem fracionária')
        modulo = cache_calc.get('modulo', False)
        if not isinstance(modulo, bool):
            raise ValueError(modulo)
        lido = {
            'dias_comp': int(dias),
            'diarias_comp': float(
                _numero_legivel(cache_calc.get('diarias_comp', 0))
            ),
            'vals_comp': float(
                _numero_legivel(cache_calc.get('vals_comp', 0))
            ),
            'modulo': modulo,
            'completude': float(
                _numero_legivel(cache_calc.get('completude', 0))
            ),
            'missoes_count': int(contagem),
        }
    except ValueError:
        return {**_CAMPOS_ZERADOS, 'cache_inconsistente': True}
    inconsistente = not valido or cache_calc.get('cache_inconsistente') is True
    return {**lido, 'cache_inconsistente': inconsistente}


@dataclass(frozen=True)
class _MissaoComiss:
    """Missão do período e os inputs locais do custo, sem hidratar ORM."""

    id: int
    tipo_doc: str
    n_doc: str
    afast: datetime
    regres: datetime
    custos: dict | None
    p_g: str
    frag: CustoFragMisInput
    users: list[CustoUserFragInput]
    pernoites: list[CustoPernoiteInput]

    @property
    def rotulo(self) -> str:
        return f'Missão {self.tipo_doc} {self.n_doc}'

    @property
    def rotulo_data(self) -> str:
        return f'{self.rotulo} ({self.afast.strftime("%d/%m/%Y")})'


async def _carregar_missoes_comiss(
    comiss: Comissionamento, session: AsyncSession
) -> list[_MissaoComiss]:
    # Só as colunas que o cálculo usa. Carregar as entidades FragMis
    # inteiras e serializá-las com Pydantic custava ~12 queries por
    # comissionamento em lazy loads (users -> posto_grad/promo_users,
    # pernoites -> cidades) — tudo descartado em seguida.
    query = (
        select(
            FragMis.id,
            FragMis.tipo_doc,
            FragMis.n_doc,
            FragMis.afast,
            FragMis.regres,
            FragMis.custos,
            FragMis.acrec_desloc,
            UserFrag.p_g,
        )
        .join(
            UserFrag,
            and_(
                UserFrag.user_id == comiss.user_id,
                UserFrag.sit == 'c',
                UserFrag.frag_id == FragMis.id,
            ),
        )
        .where(
            filtro_missoes_periodo(comiss.uae, comiss.data_ab, comiss.data_fc)
        )
        .order_by(FragMis.afast, FragMis.id)
    )
    registros = {row.id: row for row in (await session.execute(query)).all()}

    # Os inputs locais entram em duas consultas por lote, sem hidratar
    # relações ORM de usuários/cidades nem fazer uma consulta por missão.
    ids = set(registros)
    users_by_mission = defaultdict(list)
    pernoites_by_mission = defaultdict(list)
    if ids:
        user_rows = await session.execute(
            select(UserFrag.frag_id, UserFrag.p_g, UserFrag.sit).where(
                UserFrag.frag_id.in_(ids)
            )
        )
        for frag_id, pg, sit in user_rows:
            users_by_mission[frag_id].append(
                CustoUserFragInput(p_g=pg, sit=sit)
            )
        pernoite_rows = await session.execute(
            select(
                PernoiteFrag.frag_id,
                PernoiteFrag.id,
                PernoiteFrag.data_ini,
                PernoiteFrag.data_fim,
                PernoiteFrag.meia_diaria,
                PernoiteFrag.acrec_desloc,
                PernoiteFrag.cidade_id,
            ).where(PernoiteFrag.frag_id.in_(ids))
        )
        for row in pernoite_rows:
            pernoites_by_mission[row.frag_id].append(
                CustoPernoiteInput(
                    id=row.id,
                    data_ini=row.data_ini,
                    data_fim=row.data_fim,
                    meia_diaria=row.meia_diaria,
                    acrec_desloc=row.acrec_desloc,
                    cidade_codigo=row.cidade_id,
                )
            )

    return [
        _MissaoComiss(
            id=row.id,
            tipo_doc=row.tipo_doc,
            n_doc=row.n_doc,
            afast=row.afast,
            regres=row.regres,
            custos=row.custos,
            p_g=row.p_g,
            frag=CustoFragMisInput(
                acrec_desloc=row.acrec_desloc,
                afast=row.afast,
                regres=row.regres,
            ),
            users=users_by_mission[row.id],
            pernoites=pernoites_by_mission[row.id],
        )
        for row in registros.values()
    ]


def meta_cumprida(
    comiss: Comissionamento, dias_comp: int, vals_comp: Decimal | str
) -> bool:
    """Regra de meta do fechamento: dias a cumprir, ou, sem eles, o valor
    das ajudas (abertura + fechamento)."""
    if comiss.dias_cumprir:
        return dias_comp >= comiss.dias_cumprir
    meta = Decimal(str(comiss.valor_aj_ab)) + Decimal(str(comiss.valor_aj_fc))
    return Decimal(vals_comp) >= meta


def falta_para_meta(
    comiss: Comissionamento, dias_comp: int, vals_comp: Decimal | str
) -> str:
    """O que falta para a meta do fechamento, no texto da recusa."""
    if comiss.dias_cumprir:
        dias = comiss.dias_cumprir - dias_comp
        return f'faltam {dias} dia(s) de {comiss.dias_cumprir}'
    meta = Decimal(str(comiss.valor_aj_ab)) + Decimal(str(comiss.valor_aj_fc))

    def reais(valor: Decimal) -> str:
        texto = f'{valor:,.2f}'
        return 'R$ ' + texto.translate(str.maketrans(',.', '.,'))

    return f'faltam {reais(meta - Decimal(vals_comp))} de {reais(meta)}'


async def calcular_cache_comiss(
    comiss: Comissionamento,
    session: AsyncSession,
    *,
    custos_missoes: Mapping[int, dict] | None = None,
) -> dict:
    """Agrega o `cache_calc` v2 do comissionamento, sem gravar nem travar.

    `custos_missoes` substitui, por id de missão, o `custos` lido do banco:
    permite simular o agregado de caches que ainda não foram gravados (ver
    `scripts/reconciliar_custos.py`).
    """
    missoes = await _carregar_missoes_comiss(comiss, session)
    if custos_missoes:
        missoes = [
            replace(m, custos=custos_missoes.get(m.id, m.custos))
            for m in missoes
        ]
    congeladas = await missoes_congeladas([m.id for m in missoes], session)

    contribuicoes: list[ContribuicaoV2] = []
    cache_inconsistente = False
    for mis in missoes:
        avaliacao = avaliar_cache(
            mis.custos,
            mis.frag,
            mis.users,
            mis.pernoites,
            congelada=mis.id in congeladas,
        )
        # Direto do cache da missão, em Decimal: sem `float` no agregado.
        total, _ = total_combinacao(
            avaliacao, mis.p_g, 'c', missao_id=mis.id, n_doc=mis.n_doc
        )
        contribuicoes.append(
            ContribuicaoV2(
                missao_id=mis.id,
                dias=total.dias if total else 0,
                diarias=total.diarias if total else Decimal(0),
                valor=total.total if total else Decimal(0),
            )
        )
        cache_inconsistente |= avaliacao.situacao != 'ok'

    dias_comp = sum(c.dias for c in contribuicoes)
    diarias_comp = sum((c.diarias for c in contribuicoes), Decimal(0))
    vals_comp = q(sum((c.valor for c in contribuicoes), Decimal(0)))

    # `verificar_modulo` só olha as datas.
    modulo = (
        verificar_modulo([
            {'afast': m.afast, 'regres': m.regres} for m in missoes
        ])
        if missoes
        else False
    )

    # Calcular completude
    if comiss.dias_cumprir:
        completude = (
            dias_comp / comiss.dias_cumprir if comiss.dias_cumprir else 0
        )
    else:
        soma_cumprir = Decimal(str(comiss.valor_aj_ab)) + Decimal(
            str(comiss.valor_aj_fc)
        )
        completude = vals_comp / soma_cumprir if soma_cumprir else 0

    completude = min(completude, 1)
    completude = round(completude * 100, 1)  # Retorna já em percentual (0-100)

    return CacheComissV2(
        versao_formula=VERSAO_FORMULA,
        calculado_em=datetime.now(UTC),
        dias_comp=dias_comp,
        diarias_comp=diarias_comp,
        vals_comp=vals_comp,
        modulo=modulo,
        completude=float(completude),
        missoes_count=len(contribuicoes),
        cache_inconsistente=cache_inconsistente,
        contribuicoes=contribuicoes,
    ).model_dump(mode='json')


async def recalcular_cache_de(
    comiss: Comissionamento,
    session: AsyncSession,
    *,
    forcar: bool = False,
) -> dict:
    """Idem, para quem já tem o comissionamento em mãos.

    Evita reler do banco um por um quando o chamador já os carregou em
    lote (ver `recalcular_custos_missoes`).

    Comissionamento `fechado` é um retrato: sem `forcar` devolve o
    `cache_calc` atual sem reescrever. Só o fechamento e o script de
    reconciliação passam `forcar=True`.
    """
    await bloquear_comissionamentos([comiss.id], session)
    if comiss.status == 'fechado' and not forcar:
        return comiss.cache_calc

    cache_data = await calcular_cache_comiss(comiss, session)

    # Atualizar no banco
    comiss.cache_calc = cache_data
    await session.flush()

    return cache_data


async def _erros_das_missoes(
    comiss: Comissionamento, session: AsyncSession
) -> list[str]:
    """Checagem completa do fechamento, missão a missão.

    Missão congelada por OUTRO comissionamento fechado só precisa estar
    `ok`: o cache dela é o retrato daquele fechamento e não se compara com
    o cálculo fresco. As demais são recalculadas do zero e comparadas.
    """
    missoes = await _carregar_missoes_comiss(comiss, session)
    congeladas = await missoes_congeladas([m.id for m in missoes], session)
    caches = await carregar_caches_custo(session)
    valores_cache, soldos_cache, grupos_pg, grupos_cidade = caches

    erros: list[str] = []
    for mis in missoes:
        por_outro = any(c != comiss.id for c in congeladas.get(mis.id, []))
        avaliacao = avaliar_cache(
            mis.custos,
            mis.frag,
            mis.users,
            mis.pernoites,
            congelada=por_outro,
        )
        if avaliacao.situacao != 'ok':
            erros.append(f'- {mis.rotulo_data}: custo {avaliacao.situacao}')
        if (
            por_outro
            or avaliacao.cache is None
            or avaliacao.situacao not in {'ok', 'dados_alterados'}
        ):
            continue

        prefixo = f'- {mis.rotulo_data}'
        try:
            fresco = CacheMissaoV2.model_validate(
                calcular_custos_frag_mis(
                    mis.frag,
                    mis.users,
                    mis.pernoites,
                    grupos_pg,
                    grupos_cidade,
                    valores_cache,
                    soldos_cache,
                    origem='edicao',
                )
            )
        except ReferenciasAusentes as exc:
            nomes = await nomes_cidades(
                [f.cidade_codigo for f in exc.faltas], session
            )
            erros.extend(
                f'{prefixo}: {msg.removeprefix("- ")}'
                for msg in mensagens_faltas(exc.faltas, nomes)
            )
            continue
        erros.extend(
            f'{prefixo}: {msg}'
            for msg in comparar_com_calculo(avaliacao.cache, fresco)
        )
    return erros


async def validar_fechamento_comiss(
    comiss: Comissionamento,
    session: AsyncSession,
) -> None:
    """
    Valida as regras de fechamento de um comissionamento. Deve ser chamada
    sempre que o status passar a 'fechado'. Recalcula o cache (garantindo
    valores frescos, e é ele o retrato que fica) e levanta HTTPException
    400 com todos os motivos acumulados se alguma regra não for satisfeita.

    Regras:
    - deve haver ao menos uma missão vinculada;
    - completude deve estar em 100%;
    - cada missão confere com o cálculo do zero (ver `_erros_das_missoes`);
    - data_fc deve ser o dia de regresso da última missão (maior regres).
    """
    cache = await recalcular_cache_de(comiss, session, forcar=True)

    if cache['missoes_count'] == 0:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=(
                'Não há missões vinculadas para fechar o comissionamento.'
            ),
        )

    errors: list[str] = []

    if not meta_cumprida(comiss, cache['dias_comp'], cache['vals_comp']):
        # A completude é arredondada a uma casa e pode mostrar 100.0% com a
        # meta ainda não cumprida: a mensagem diz também o que falta.
        falta = falta_para_meta(comiss, cache['dias_comp'], cache['vals_comp'])
        errors.append(
            f'- Completude está em {cache["completude"]}%; '
            f'o fechamento exige 100% ({falta})'
        )

    errors.extend(await _erros_das_missoes(comiss, session))

    # Última missão = maior regresso entre as vinculadas (sit='c', no
    # período). data_fc deve ser o próprio dia do regresso — não o
    # seguinte: o dia extra não pertence a nenhuma missão, encostava a
    # janela no comissionamento seguinte (`verificar_conflito_comiss` é
    # inclusivo nas duas pontas) e ainda abria a porta para uma missão
    # afastar/regressar nele, empurrando a "última missão" adiante.
    ultima_regres = await session.scalar(
        select(func.max(FragMis.regres))
        .join(
            UserFrag,
            and_(
                UserFrag.frag_id == FragMis.id,
                UserFrag.user_id == comiss.user_id,
                UserFrag.sit == 'c',
            ),
        )
        .where(
            filtro_missoes_periodo(comiss.uae, comiss.data_ab, comiss.data_fc)
        )
    )
    esperada = ultima_regres.date()
    if comiss.data_fc != esperada:
        errors.append(
            f'- Data de fechamento deve ser {esperada.strftime("%d/%m/%Y")} '
            '(dia de regresso da última missão)'
        )

    if errors:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='\n'.join(errors),
        )


async def localizar_comiss_por_missao(
    user_id: int,
    data_afast: date,
    data_regres: date,
    session: AsyncSession,
    uae: str,
) -> list[int]:
    """
    Localiza IDs de comissionamentos afetados por uma missão.

    Escopado por `uae`: missão de uma org só afeta comissionamentos
    da mesma org.
    """
    query = select(Comissionamento.id).where(
        and_(
            Comissionamento.user_id == user_id,
            Comissionamento.uae == uae,
            Comissionamento.data_ab <= data_afast,
            Comissionamento.data_fc >= data_regres,
        )
    )

    result = await session.execute(query)
    return [id for (id,) in result.all()]


async def localizar_comiss_por_footprints(
    footprints: list[tuple[int, str, date, date]],
    session: AsyncSession,
) -> set[int]:
    """Versão em lote de `localizar_comiss_por_missao`, em UMA query.

    Recebe as pegadas `(user_id, uae, afast, regres)` de todas as missões
    de um recálculo. Chamar a versão unitária num laço custa um
    round-trip por militar comissionado — contra banco remoto isso domina
    o tempo do request (ver `recalcular_custos_missoes`).

    O SQL pré-filtra pelo envelope das pegadas (mesmos users/orgs, e o
    período que engloba todas) e o casamento exato — `data_ab <= afast` e
    `data_fc >= regres`, idêntico ao da versão unitária — é feito em
    memória sobre esse conjunto pequeno.
    """
    if not footprints:
        return set()

    rows = await session.execute(
        select(
            Comissionamento.id,
            Comissionamento.user_id,
            Comissionamento.uae,
            Comissionamento.data_ab,
            Comissionamento.data_fc,
        ).where(
            and_(
                Comissionamento.user_id.in_({f[0] for f in footprints}),
                Comissionamento.uae.in_({f[1] for f in footprints}),
                Comissionamento.data_ab <= max(f[3] for f in footprints),
                Comissionamento.data_fc >= min(f[2] for f in footprints),
            )
        )
    )

    candidatos: dict[tuple[int, str], list[tuple[int, date, date]]] = {}
    for comiss_id, user_id, uae, data_ab, data_fc in rows:
        candidatos.setdefault((user_id, uae), []).append((
            comiss_id,
            data_ab,
            data_fc,
        ))

    return {
        comiss_id
        for user_id, uae, afast, regres in footprints
        for comiss_id, data_ab, data_fc in candidatos.get((user_id, uae), ())
        if data_ab <= afast and data_fc >= regres
    }
