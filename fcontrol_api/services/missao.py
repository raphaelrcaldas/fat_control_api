from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from http import HTTPStatus

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import and_, delete, or_, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.missoes import (
    Etiqueta,
    FragEtiqueta,
    FragMis,
    PernoiteFrag,
    UserFrag,
)
from fcontrol_api.schemas.cegep.custos import (
    CustoFragMisInput,
    CustoPernoiteInput,
    CustoUserFragInput,
)
from fcontrol_api.schemas.cegep.missoes import (
    FragMisSchema,
    PendenciaMilitarOut,
    PostoMissaoOut,
    PostosMissaoInput,
)
from fcontrol_api.services.comis import (
    bloquear_comissionamentos,
    comiss_impeditivos,
    localizar_comiss_por_footprints,
    recalcular_cache_comiss,
    recalcular_cache_de,
)
from fcontrol_api.services.custos import (
    AvaliacaoCusto,
    avaliar_cache,
    calcular_custos_frag_mis,
    carregar_caches_custo,
    comparar_com_calculo,
)
from fcontrol_api.services.custos.cobertura import (
    erros_cobertura_pernoites,
    erros_encadeamento_pernoites,
    erros_meia_diaria_mesmo_dia,
)
from fcontrol_api.services.custos.congelamento import missoes_congeladas
from fcontrol_api.services.custos.formato import CacheMissaoV2, Origem
from fcontrol_api.services.custos.historico import registrar_historico
from fcontrol_api.services.custos.referencias import (
    FaltaReferencia,
    ReferenciasAusentes,
    mensagens_faltas,
    nomes_cidades,
)
from fcontrol_api.services.posto_missao import (
    MILITAR_NAO_ENCONTRADO,
    consultar_postos,
    termina_com_meia_diaria,
)

# Namespace estável "CEGE" (CEGEP), separado de outros advisory locks.
NAMESPACE_LOCK_MISSAO = 0x43454745
NAMESPACE_LOCK_REFERENCIAS = 0x43454752
NAMESPACE_LOCK_MILITAR = 0x43454755


async def bloquear_referencias_custo(
    session: AsyncSession, *, exclusiva: bool = False
) -> None:
    """Tarifas estáveis até commit: escritores de missão compartilham lock.

    Admin diárias/soldos usa lock exclusivo antes de consultar e alterar
    referências. Este lock sempre antecede missão e comissionamento.
    """
    funcao = (
        'pg_advisory_xact_lock'
        if exclusiva
        else 'pg_advisory_xact_lock_shared'
    )
    with session.no_autoflush:
        await session.execute(
            text(f'SELECT {funcao}(:namespace, 0)'),
            {'namespace': NAMESPACE_LOCK_REFERENCIAS},
        )


async def bloquear_missoes(
    missao_ids: list[int] | set[int], session: AsyncSession
) -> None:
    """Serializa escritores antes de ler inputs, footprints ou snapshots.

    Advisory locks de transação por missão, em ordem crescente. Todo
    escritor (missão, referência e exclusão de comissão) adquire primeiro
    estes locks e depois as comissões afetadas. Leitores de fechamento só
    bloqueiam a comissão; não precisam deste lock nem introduzem ciclo.
    """
    await bloquear_referencias_custo(session)
    with session.no_autoflush:
        for missao_id in sorted(set(missao_ids)):
            await session.execute(
                text('SELECT pg_advisory_xact_lock(:namespace, :missao_id)'),
                {'namespace': NAMESPACE_LOCK_MISSAO, 'missao_id': missao_id},
            )


async def bloquear_militares(
    user_ids: list[int] | set[int], session: AsyncSession
) -> None:
    """Serializa escritores de missão por militar até o commit.

    A checagem de conflito de datas é global por militar e nada mais a
    serializava (CC-3): duas gravações concorrentes confirmariam missões
    sobrepostas. Advisory locks de transação, em ordem crescente e sem
    duplicata, depois dos locks de missão e antes dos de comissionamento.
    """
    with session.no_autoflush:
        for user_id in sorted(set(user_ids)):
            await session.execute(
                text('SELECT pg_advisory_xact_lock(:namespace, :user_id)'),
                {'namespace': NAMESPACE_LOCK_MILITAR, 'user_id': user_id},
            )


async def exigir_missao_descongelada(
    missao_id: int, session: AsyncSession
) -> None:
    """409 se a missão pertence a comissionamento fechado."""
    congeladas = await missoes_congeladas([missao_id], session)
    if missao_id in congeladas:
        ids = ', '.join(str(c) for c in congeladas[missao_id])
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                f'Missão vinculada a comissionamento fechado ({ids}); '
                'reabra o comissionamento para editar a missão.'
            ),
        )


def validar_regras_missao(
    payload: FragMisSchema, *, internacional: bool
) -> None:
    """Valida as regras estruturais do payload antes de persistir.

    Sem essas checagens, dados inconsistentes chegam ao cálculo de custos
    (ex.: pernoite com fim antes do início estoura IndexError em
    `_custo_pernoite` → 500). Levanta 400 com todos os motivos acumulados,
    no mesmo formato legível das demais validações de negócio.
    """
    erros: list[str] = []

    if payload.regres <= payload.afast:
        erros.append(
            '- A data de regresso deve ser posterior à de afastamento'
        )
    elif payload.regres - payload.afast < timedelta(hours=8):
        erros.append('- A missão deve ter duração mínima de 8 horas')

    vistos: set[int] = set()
    duplicados: set[int] = set()
    for u in payload.users:
        if u.user_id in vistos:
            duplicados.add(u.user_id)
        vistos.add(u.user_id)
    for u in payload.users:
        if u.user_id in duplicados:
            erros.append(
                f'- Militar repetido na missão: '
                f'{u.user.p_g} {u.user.nome_guerra}'.upper()
            )
            duplicados.discard(u.user_id)

    if not payload.pernoites:
        erros.append('- A missão precisa de ao menos um pernoite')

    afast_date = payload.afast.date()
    regres_date = payload.regres.date()
    for p in payload.pernoites:
        cidade = f'{p.cidade.nome}-{p.cidade.uf}'.upper()
        if p.data_fim < p.data_ini:
            erros.append(
                f'- Pernoite em {cidade}: data de fim anterior à de início'
            )
        elif p.data_ini < afast_date or p.data_fim > regres_date:
            erros.append(f'- Pernoite em {cidade}: fora do período da missão')

    tem_diarias = any(u.sit != 'g' for u in payload.users)
    erros.extend(
        erros_cobertura_pernoites(payload.pernoites, tem_diarias=tem_diarias)
    )
    # Datas, não duração: missão que atravessa a meia-noite tem duas datas.
    erros.extend(
        erros_meia_diaria_mesmo_dia(
            payload.pernoites,
            afast_date if afast_date == regres_date else None,
            tem_diarias=tem_diarias,
        )
    )
    if not internacional:
        erros.extend(
            erros_encadeamento_pernoites(
                payload.pernoites, afast_date, regres_date
            )
        )

    if erros:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Corrija os seguintes itens:\n' + '\n'.join(erros),
        )


@dataclass
class ConflitoMissao:
    user_frag: UserFrag
    missao: FragMis
    motivos: set[str] = field(default_factory=set)

    @property
    def motivo(self) -> str:
        return ' / '.join(sorted(self.motivos))


async def buscar_conflitos(
    user_ids: Collection[int],
    afast: datetime,
    regres: datetime,
    session: AsyncSession,
    *,
    meia_diaria_regresso: bool,
    missao_id: int | None,
) -> list[ConflitoMissao]:
    """Outras missões que impedem cada militar neste período.

    A busca NAO e escopada por organizacao de proposito: o militar e
    universal, e estar em missao de outra unidade no mesmo periodo e um
    conflito real, que quem cadastra precisa saber. QUAL missao da outra
    unidade nao pode vazar: quem monta a mensagem so identifica a missao
    quando ela e da org ativa.
    """
    if not user_ids:
        return []

    # Agrega por (missão, militar), acumulando os motivos para evitar
    # linhas repetidas quando a missão tem vários pernoites.
    conflitos: dict[tuple[int, int], ConflitoMissao] = {}

    def _registrar(uf: UserFrag, fm: FragMis, motivo: str):
        chave = (fm.id, uf.user_id)
        conflitos.setdefault(chave, ConflitoMissao(uf, fm)).motivos.add(motivo)

    # (1) Sobreposição de datas — independe de a missão ter pernoites.
    overlap_query = (
        select(UserFrag, FragMis)
        .join(FragMis, FragMis.id == UserFrag.frag_id)
        .options(selectinload(UserFrag.user))
        .where(
            UserFrag.user_id.in_(user_ids),
            FragMis.afast < regres,
            afast < FragMis.regres,
        )
        .order_by(FragMis.afast, FragMis.id)
    )
    if missao_id:
        overlap_query = overlap_query.where(FragMis.id != missao_id)

    for uf, fm in (await session.execute(overlap_query)).all():
        _registrar(uf, fm, 'sobreposição de datas')

    # (2) Conflitos de meia diária adjacente — dependem dos pernoites.
    afast_date = afast.date()
    regres_date = regres.date()
    md_conds = [
        and_(
            PernoiteFrag.meia_diaria,
            PernoiteFrag.data_fim == afast_date,
        )
    ]
    if meia_diaria_regresso:
        md_conds.append(PernoiteFrag.data_ini == regres_date)

    md_query = (
        select(UserFrag, FragMis, PernoiteFrag)
        .join(FragMis, FragMis.id == UserFrag.frag_id)
        .join(PernoiteFrag, PernoiteFrag.frag_id == FragMis.id)
        .options(selectinload(UserFrag.user))
        .where(
            UserFrag.user_id.in_(user_ids),
            or_(*md_conds),
        )
        .order_by(FragMis.afast, FragMis.id)
    )
    if missao_id:
        md_query = md_query.where(FragMis.id != missao_id)

    for uf, fm, pn in (await session.execute(md_query)).all():
        if pn.meia_diaria and pn.data_fim == afast_date:
            _registrar(uf, fm, 'afastamento em conflito com meia diária')
        if meia_diaria_regresso and pn.data_ini == regres_date:
            _registrar(uf, fm, 'meia diária em conflito com o afastamento')

    return list(conflitos.values())


async def verificar_conflitos(
    payload: FragMisSchema, session: AsyncSession, active_org: str
):
    """Barra o cadastro se algum militar ja esta escalado no periodo.

    `tipo_doc` e `n_doc` so entram na mensagem quando a missao conflitante
    e da org ativa. Fora dela, a mensagem identifica apenas a organizacao —
    o bastante para quem cadastra saber a quem recorrer.
    """
    conflitos = await buscar_conflitos(
        [u.user_id for u in payload.users],
        payload.afast,
        payload.regres,
        session,
        meia_diaria_regresso=termina_com_meia_diaria(payload),
        missao_id=payload.id,
    )
    if not conflitos:
        return

    msg = 'Verifique o seguinte conflito:'
    for item in conflitos:
        uf, fm = item.user_frag, item.missao
        # Missao de outra unidade: identifica a organizacao, nunca o
        # documento dela.
        origem = (
            f'{fm.tipo_doc} {fm.n_doc}'
            if fm.uae == active_org
            else f'missão da {fm.uae}'
        )
        row = (
            f'\n - {origem} '
            f'{uf.user.p_g} {uf.user.nome_guerra} -> {item.motivo}'
        ).upper()
        msg += row

    raise HTTPException(
        status_code=HTTPStatus.BAD_REQUEST,
        detail=msg,
    )


async def consultar_militares(
    payload: PostosMissaoInput, session: AsyncSession, active_org: str
) -> list[PostoMissaoOut]:
    """O que a gravação diria de cada militar: posto, outras missões no
    período e comissionamento. Não grava nada."""
    postos = await consultar_postos(payload, session, active_org)
    # De quem não é da unidade não sai nada, nem que está em missão.
    por_militar = {
        p.user_id: p for p in postos if p.aviso != MILITAR_NAO_ENCONTRADO
    }

    for conflito in await buscar_conflitos(
        list(por_militar),
        payload.afast,
        payload.regres,
        session,
        meia_diaria_regresso=payload.meia_diaria_regresso,
        missao_id=payload.missao_id,
    ):
        fm = conflito.missao
        da_org = fm.uae == active_org
        onde = (
            f'na {fm.tipo_doc.upper()} {fm.n_doc}, de {fm.afast:%d/%m/%Y} '
            f'a {fm.regres:%d/%m/%Y}'
            if da_org
            else f'em missão da {fm.uae.upper()}'
        )
        pendencia = PendenciaMilitarOut(
            texto=f'Já está {onde}: {conflito.motivo}.',
            missao_id=fm.id if da_org else None,
        )
        pendencias = por_militar[conflito.user_frag.user_id].pendencias
        # Duas missões da mesma unidade externa dariam a mesma frase.
        if pendencia not in pendencias:
            pendencias.append(pendencia)

    comissionados = [
        m.user_id
        for m in payload.militares
        if m.sit == 'c' and m.user_id in por_militar
    ]
    textos = {
        'ausente': 'Não está comissionado nesta unidade.',
        'nao_cobre': (
            'Não tem comissionamento que cubra todo o período da missão.'
        ),
        'fechado': (
            'O comissionamento que cobre o período está fechado. Reabra-o '
            'para incluir a missão.'
        ),
    }
    impeditivos = await comiss_impeditivos(
        comissionados, payload.afast, payload.regres, session, active_org
    )
    for user_id, (motivo, comiss_id) in impeditivos.items():
        por_militar[user_id].pendencias.append(
            PendenciaMilitarOut(texto=textos[motivo], comiss_id=comiss_id)
        )

    for posto in por_militar.values():
        posto.bloqueia = posto.bloqueia or bool(posto.pendencias)
    return postos


async def adicionar_missao(
    payload: FragMisSchema, session: AsyncSession, active_org: str
) -> FragMis:
    if payload.id:
        # Atualização (escopada: missão de outra org -> 404)
        missao: FragMis = await session.scalar(
            select(FragMis)
            .options(selectinload(FragMis.etiquetas))
            .filter(FragMis.id == payload.id, FragMis.uae == active_org)
        )
        if not missao:
            raise HTTPException(
                status_code=404, detail='Missão não encontrada'
            )

        missao.desc = payload.desc
        missao.tipo = payload.tipo
        missao.afast = payload.afast
        missao.regres = payload.regres
        missao.indenizavel = payload.indenizavel
        missao.n_doc = payload.n_doc
        missao.tipo_doc = payload.tipo_doc
        missao.obs = payload.obs
        missao.acrec_desloc = payload.acrec_desloc
        # Cliente antigo não envia o campo: sem isso zeraria o valor gravado.
        if 'internacional' in payload.model_fields_set:
            missao.internacional = payload.internacional
        if 'status' in payload.model_fields_set:
            missao.status = payload.status

        await session.execute(
            delete(PernoiteFrag).where(PernoiteFrag.frag_id == missao.id)
        )
        await session.execute(
            delete(UserFrag).where(UserFrag.frag_id == missao.id)
        )
        await session.execute(
            delete(FragEtiqueta).where(FragEtiqueta.frag_id == missao.id)
        )
        # Expira apenas relacionamentos (não colunas escalares como id),
        # para evitar lazy-load síncrono em contexto async ao acessar
        # missao.id mais adiante, mas garantindo que o ORM descarte as
        # coleções obsoletas (cascade delete-orphan) antes do commit.
        session.expire(missao, ['pernoites', 'users', 'etiquetas'])

    else:
        # Criação
        missao = FragMis(
            desc=payload.desc,
            tipo=payload.tipo,
            afast=payload.afast,
            regres=payload.regres,
            indenizavel=payload.indenizavel,
            n_doc=payload.n_doc,
            tipo_doc=payload.tipo_doc,
            obs=payload.obs,
            acrec_desloc=payload.acrec_desloc,
            uae=active_org,
            internacional=payload.internacional,
            status=payload.status,
        )
        session.add(missao)
        await session.flush()

    # Processar etiquetas via tabela de associacao
    # Evita lazy load que causa MissingGreenlet em contexto async
    if payload.etiquetas:
        etiqueta_ids = [e.id for e in payload.etiquetas if e.id]
        if etiqueta_ids:
            # Verifica se etiquetas existem (somente da org ativa)
            db_etiquetas = (
                await session.scalars(
                    select(Etiqueta).where(
                        Etiqueta.id.in_(etiqueta_ids),
                        Etiqueta.uae == active_org,
                    )
                )
            ).all()
            # Insere diretamente na tabela de associacao
            for etiqueta in db_etiquetas:
                session.add(
                    FragEtiqueta(
                        frag_id=missao.id,
                        etiqueta_id=etiqueta.id,
                    )
                )

    return missao


def _inputs_custo(
    missao: FragMis,
    users_frag: list[UserFrag],
    pernoites: list[PernoiteFrag],
) -> tuple[
    CustoFragMisInput,
    list[CustoUserFragInput],
    list[CustoPernoiteInput],
]:
    """Converte os objetos ORM da missão nos schemas validados de input de
    custo. Fonte única usada tanto pelo cálculo/gravação do cache quanto
    pela verificação de integridade — assim ambos derivam o hash da mesma
    representação canônica e não divergem."""
    frag_mis_input = CustoFragMisInput(
        acrec_desloc=missao.acrec_desloc,
        afast=missao.afast,
        regres=missao.regres,
    )
    users_input = [
        CustoUserFragInput(p_g=uf.p_g, sit=uf.sit) for uf in users_frag
    ]
    pernoites_input = [
        CustoPernoiteInput(
            id=pnt.id,
            data_ini=pnt.data_ini,
            data_fim=pnt.data_fim,
            meia_diaria=pnt.meia_diaria,
            acrec_desloc=pnt.acrec_desloc,
            cidade_codigo=pnt.cidade_id,
        )
        for pnt in pernoites
    ]
    return frag_mis_input, users_input, pernoites_input


def calcular_custos_missao(
    missao: FragMis,
    users_frag: list[UserFrag],
    pernoites: list[PernoiteFrag],
    caches: tuple,
    origem: Origem = 'edicao',
) -> dict:
    """Calcula o JSONB de custos da missão sem gravá-lo.

    Levanta `ReferenciasAusentes` quando falta diária ou soldo vigente."""
    valores_cache, soldos_cache, grupos_pg, grupos_cidade = caches

    frag_mis_input, users_input, pernoites_input = _inputs_custo(
        missao, users_frag, pernoites
    )

    return calcular_custos_frag_mis(
        frag_mis_input,
        users_input,
        pernoites_input,
        grupos_pg,
        grupos_cidade,
        valores_cache,
        soldos_cache,
        origem=origem,
    )


def aplicar_custos_missao(
    missao: FragMis,
    users_frag: list[UserFrag],
    pernoites: list[PernoiteFrag],
    caches: tuple,
    origem: Origem = 'edicao',
) -> None:
    """Calcula e grava o JSONB `custos` da missão a partir de seus
    militares e pernoites (objetos ORM) e dos caches de referência.

    Levanta `ReferenciasAusentes` quando falta diária ou soldo vigente."""
    missao.custos = calcular_custos_missao(
        missao, users_frag, pernoites, caches, origem
    )


async def avaliar_missao(
    missao: FragMis,
    session: AsyncSession,
    *,
    congelada: bool | None = None,
) -> AvaliacaoCusto:
    """Avalia o cache de custos da missão frente aos seus militares e
    pernoites atuais (ver `custos.integridade.avaliar_cache`).

    Requer `missao.users` e `missao.pernoites` já carregados na instância.
    Com `congelada=None`, consulta se a missão pertence a comissionamento
    fechado; quem avalia várias missões pode passar o valor já calculado.
    """
    if congelada is None:
        congelada = missao.id in await missoes_congeladas([missao.id], session)
    frag_mis_input, users_input, pernoites_input = _inputs_custo(
        missao, missao.users, missao.pernoites
    )
    return avaliar_cache(
        missao.custos,
        frag_mis_input,
        users_input,
        pernoites_input,
        congelada=congelada,
    )


async def sincronizar_custos_missao(
    missao: FragMis,
    users_frag: list[UserFrag],
    pernoites: list[PernoiteFrag],
    session: AsyncSession,
    active_org: str,
    *,
    comiss_travados: set[int],
    user_id: int | None,
    origem: Origem = 'edicao',
    footprints_antigos: tuple[tuple[int, date, date], ...] = (),
) -> None:
    """Ponto único de invalidação após criar/atualizar uma missão.

    Recalcula o cache de custos da missão e, em seguida, o cache dos
    comissionamentos **abertos** afetados, tanto pela situação nova
    (militares sit='c' com as datas atuais) quanto pelos footprints antigos
    informados (militares/datas removidos numa edição). Fechado nunca é
    recalculado aqui.

    `comiss_travados` é o conjunto que o chamador já travou. O conjunto
    relocalizado aqui precisa estar contido nele: travar mais agora
    inverteria a ordem global de locks (CC-1), então a transação é
    revertida com 409 e uma nova tentativa lê o conjunto atual.

    O cache anterior (`missao.custos` ao entrar) vai para o histórico.
    Sem diária ou soldo vigente a missão não é gravada: 400 com a lista
    das faltas.
    """
    await bloquear_referencias_custo(session)
    custos_antes = missao.custos
    afast = missao.afast.date()
    regres = missao.regres.date()

    footprints: list[tuple[int, date, date]] = list(footprints_antigos)
    footprints.extend(
        (uf.user_id, afast, regres) for uf in users_frag if uf.sit == 'c'
    )

    with session.no_autoflush:
        comiss_ids = await localizar_comiss_por_footprints(
            [(uid, active_org, ini, fim) for uid, ini, fim in footprints],
            session,
        )
    if not comiss_ids.issubset(comiss_travados):
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'Os comissionamentos afetados mudaram durante a gravação; '
                'tente novamente.'
            ),
        )

    caches = await carregar_caches_custo(session)
    try:
        aplicar_custos_missao(missao, users_frag, pernoites, caches, origem)
    except ReferenciasAusentes as exc:
        nomes = await nomes_cidades(
            [f.cidade_codigo for f in exc.faltas], session
        )
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Não há valores vigentes para registrar a missão:\n'
            + '\n'.join(mensagens_faltas(exc.faltas, nomes)),
        ) from exc

    await registrar_historico(
        session, missao.id, custos_antes, missao.custos, origem, user_id
    )

    abertos = await session.scalars(
        select(Comissionamento.id)
        .where(
            Comissionamento.id.in_(comiss_ids),
            Comissionamento.status == 'aberto',
        )
        .order_by(Comissionamento.id)
    )
    for comiss_id in abertos.all():
        await recalcular_cache_comiss(comiss_id, session)


LIMITE_MISSOES_NA_RECUSA = 20


def _item_missao(missao: FragMis, mensagens: list[str]) -> dict:
    """Missão e suas mensagens de falta, como o admin precisa lê-las.

    A org vai junto: a rota de tarifa é do admin de sistema, que enxerga
    todas as organizações."""
    return {
        'missao_id': missao.id,
        'uae': missao.uae,
        'tipo_doc': missao.tipo_doc,
        'n_doc': missao.n_doc,
        'afast': missao.afast,
        'mensagens': mensagens,
    }


def _linhas_missoes(itens: list[dict]) -> str:
    """`- 11GT OM 123 (10/10/2026): msg; msg`, até o limite, com o
    excedente."""
    linhas = [
        f'- {item["uae"]} {item["tipo_doc"]} {item["n_doc"]} '.upper()
        + f'({item["afast"]:%d/%m/%Y}): '
        + '; '.join(msg.removeprefix('- ') for msg in item['mensagens'])
        for item in itens[:LIMITE_MISSOES_NA_RECUSA]
    ]
    excedente = len(itens) - LIMITE_MISSOES_NA_RECUSA
    if excedente > 0:
        linhas.append(f'- … e mais {excedente} missões')
    return '\n'.join(linhas)


def _faltas_da_missao(
    missao: FragMis,
    users_frag: list[UserFrag],
    caches: tuple | None,
) -> set[FaltaReferencia]:
    """Faltas de referência da missão frente aos caches; vazio sem caches."""
    if caches is None:
        return set()
    try:
        calcular_custos_missao(
            missao, users_frag, missao.pernoites, caches, 'tarifa'
        )
    except ReferenciasAusentes as exc:
        return set(exc.faltas)
    return set()


async def recalcular_custos_missoes(
    data_inicio: date,
    data_fim: date | None,
    session: AsyncSession,
    *,
    user_id: int | None = None,
    referencias_antes: tuple | None = None,
) -> dict:
    """Recalcula o cache das missões vivas com pernoite na janela, depois
    de uma alteração nas tabelas de diária ou soldo.

    `data_fim=None` vai até o infinito. A alteração já foi aplicada na
    sessão (sem commit) pelo chamador, que travou as referências em modo
    exclusivo. Ordem de locks: referências, missões e comissionamentos
    (todos os que os footprints `c` das missões da janela localizam, abertos
    ou fechados). Só depois disso se consulta quem está congelado (E2): um
    fechamento concorrente não deixa a missão ser recalculada depois do
    retrato. Missão congelada (de comissionamento fechado) não é tocada.

    `referencias_antes` são os caches de referência fotografados ANTES da
    alteração (`fotografar_caches_custo`). Sem valor vigente depois da
    alteração:

    - falta nova (ausente nas referências de antes): 400, e nada é gravado,
      nem as referências, que o chamador não commitou;
    - falta que a missão já tinha antes: a missão fica como está, sem
      recalcular, e entra em `sem_referencia`.

    Sem `referencias_antes`, toda falta é nova.

    Grava os caches com histórico (origem `tarifa`) e recalcula os
    comissionamentos abertos afetados. Retorna a contagem de missões e de
    comissionamentos recalculados e a lista `sem_referencia`; cada item traz
    `missao_id, uae, tipo_doc, n_doc, afast, mensagens`.
    """
    await bloquear_referencias_custo(session)
    query = (
        select(FragMis.id)
        .join(PernoiteFrag, PernoiteFrag.frag_id == FragMis.id)
        .where(PernoiteFrag.data_fim >= data_inicio)
    )
    if data_fim is not None:
        query = query.where(PernoiteFrag.data_ini <= data_fim)
    missao_ids = list(await session.scalars(query.distinct()))
    await bloquear_missoes(missao_ids, session)

    if not missao_ids:
        return {'missoes': 0, 'comissionamentos': 0, 'sem_referencia': []}

    # Só as missões travadas: inputs lidos depois do lock, uma query para
    # todos os militares (lazy='noload' exige carga explícita).
    missoes: list[FragMis] = list(
        await session.scalars(
            select(FragMis)
            .where(FragMis.id.in_(missao_ids))
            .order_by(FragMis.id)
            .execution_options(populate_existing=True)
        )
    )
    users_por_missao: dict[int, list[UserFrag]] = {}
    for uf in await session.scalars(
        select(UserFrag).where(UserFrag.frag_id.in_(missao_ids))
    ):
        users_por_missao.setdefault(uf.frag_id, []).append(uf)

    footprints = [
        (uf.user_id, m.uae, m.afast.date(), m.regres.date())
        for m in missoes
        for uf in users_por_missao.get(m.id, [])
        if uf.sit == 'c'
    ]
    comiss_ids = await localizar_comiss_por_footprints(footprints, session)
    await bloquear_comissionamentos(comiss_ids, session)

    congeladas = await missoes_congeladas(missao_ids, session)
    vivas = [m for m in missoes if m.id not in congeladas]

    caches = await carregar_caches_custo(session)
    novos_custos: dict[int, dict] = {}
    faltas_novas: dict[int, set[FaltaReferencia]] = {}
    sem_referencia: dict[int, set[FaltaReferencia]] = {}
    for missao in vivas:
        users_frag = users_por_missao.get(missao.id, [])
        try:
            novos_custos[missao.id] = calcular_custos_missao(
                missao, users_frag, missao.pernoites, caches, 'tarifa'
            )
        except ReferenciasAusentes as exc:
            faltas = set(exc.faltas)
            novas = faltas - _faltas_da_missao(
                missao, users_frag, referencias_antes
            )
            if novas:
                faltas_novas[missao.id] = novas
            else:
                sem_referencia[missao.id] = faltas

    por_id = {m.id: m for m in vivas}
    todas_faltas = [
        f
        for faltas in (*faltas_novas.values(), *sem_referencia.values())
        for f in faltas
    ]
    nomes = await nomes_cidades(
        [f.cidade_codigo for f in todas_faltas], session
    )

    if faltas_novas:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=(
                'A alteração deixaria missões sem valor vigente:\n'
                + _linhas_missoes([
                    _item_missao(
                        por_id[missao_id],
                        mensagens_faltas(faltas_novas[missao_id], nomes),
                    )
                    for missao_id in sorted(faltas_novas)
                ])
            ),
        )

    # Histórico pendente e um único flush no fim do laço: o lock exclusivo
    # das referências segue seguro enquanto isso, e a reagregação abaixo lê
    # os caches novos.
    for missao_id, novo in novos_custos.items():
        missao = por_id[missao_id]
        custos_antes = missao.custos
        missao.custos = novo
        await registrar_historico(
            session,
            missao.id,
            custos_antes,
            novo,
            'tarifa',
            user_id,
            flush=False,
        )
    await session.flush()

    abertos: list[Comissionamento] = []
    if comiss_ids:
        abertos = list(
            await session.scalars(
                select(Comissionamento)
                .where(
                    Comissionamento.id.in_(comiss_ids),
                    Comissionamento.status == 'aberto',
                )
                .order_by(Comissionamento.id)
                .execution_options(populate_existing=True)
            )
        )
    for comiss in abertos:
        await recalcular_cache_de(comiss, session)

    await session.flush()

    return {
        'missoes': len(novos_custos),
        'comissionamentos': len(abertos),
        'sem_referencia': [
            _item_missao(por_id[missao_id], mensagens_faltas(faltas, nomes))
            for missao_id, faltas in sorted(sem_referencia.items())
        ],
    }


async def comiss_afetados_por_missoes(
    missao_ids: list[int] | set[int], session: AsyncSession
) -> set[int]:
    """Ids de todos os comissionamentos (abertos e fechados) que cobrem as
    missões, pelas pegadas dos militares `c` de cada uma."""
    if not missao_ids:
        return set()
    with session.no_autoflush:
        linhas = await session.execute(
            select(
                UserFrag.user_id, FragMis.uae, FragMis.afast, FragMis.regres
            )
            .join(FragMis, FragMis.id == UserFrag.frag_id)
            .where(UserFrag.sit == 'c', FragMis.id.in_(missao_ids))
        )
        footprints = [
            (user_id, uae, afast.date(), regres.date())
            for user_id, uae, afast, regres in linhas
        ]
        return await localizar_comiss_por_footprints(footprints, session)


def _cache_igual_ao_calculo(gravado: dict | None, novo: dict) -> bool:
    """Se o cache gravado já é o cálculo novo (ignora instante e origem).

    Cache que não valida como v2 (legado, adulterado) nunca é igual."""
    try:
        return not comparar_com_calculo(
            CacheMissaoV2.model_validate(gravado),
            CacheMissaoV2.model_validate(novo),
        )
    except (ValidationError, ArithmeticError):
        return False


async def recalcular_missoes_descongeladas(
    missao_ids: list[int] | set[int],
    session: AsyncSession,
    *,
    user_id: int | None,
    comiss_travados: set[int],
    comiss_reaberto: int,
) -> dict:
    """Recalcula as missões que a reabertura de um comissionamento deixou
    de congelar, com as referências vigentes (origem `reabertura`).

    O chamador já travou, nesta ordem, referências, as missões, o militar
    e os comissionamentos (`comiss_travados`, que inclui o reaberto): aqui
    não se adquire lock novo. Cache que já é o cálculo novo não é
    regravado (sem histórico). Missão sem valor vigente fica como está e
    entra em `sem_referencia` (a reabertura não é bloqueada por ela). Os
    comissionamentos abertos afetados, exceto o reaberto (o chamador o
    reagrega), são reagregados; fechado nunca é.

    Retorna `missoes`, `comissionamentos` (contagens) e `sem_referencia`,
    no formato de `recalcular_custos_missoes`.
    """
    resultado: dict = {
        'missoes': 0,
        'comissionamentos': 0,
        'sem_referencia': [],
    }
    if not missao_ids:
        return resultado

    missoes: list[FragMis] = list(
        await session.scalars(
            select(FragMis)
            .where(FragMis.id.in_(missao_ids))
            .order_by(FragMis.id)
            .execution_options(populate_existing=True)
        )
    )
    users_por_missao: dict[int, list[UserFrag]] = {}
    for uf in await session.scalars(
        select(UserFrag).where(UserFrag.frag_id.in_(missao_ids))
    ):
        users_por_missao.setdefault(uf.frag_id, []).append(uf)

    caches = await carregar_caches_custo(session)
    novos_custos: dict[int, dict] = {}
    sem_referencia: dict[int, set[FaltaReferencia]] = {}
    for missao in missoes:
        try:
            novo = calcular_custos_missao(
                missao,
                users_por_missao.get(missao.id, []),
                missao.pernoites,
                caches,
                'reabertura',
            )
        except ReferenciasAusentes as exc:
            sem_referencia[missao.id] = set(exc.faltas)
            continue
        if not _cache_igual_ao_calculo(missao.custos, novo):
            novos_custos[missao.id] = novo

    nomes = await nomes_cidades(
        [
            f.cidade_codigo
            for faltas in sem_referencia.values()
            for f in faltas
        ],
        session,
    )
    por_id = {m.id: m for m in missoes}
    resultado['sem_referencia'] = [
        _item_missao(por_id[missao_id], mensagens_faltas(faltas, nomes))
        for missao_id, faltas in sorted(sem_referencia.items())
    ]

    comiss_ids = await comiss_afetados_por_missoes(list(novos_custos), session)
    if not comiss_ids <= comiss_travados:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=(
                'Os comissionamentos afetados mudaram durante a '
                'reabertura; tente novamente.'
            ),
        )

    for missao_id, novo in novos_custos.items():
        missao = por_id[missao_id]
        custos_antes = missao.custos
        missao.custos = novo
        await registrar_historico(
            session,
            missao.id,
            custos_antes,
            novo,
            'reabertura',
            user_id,
            flush=False,
        )
    await session.flush()

    abertos = list(
        await session.scalars(
            select(Comissionamento)
            .where(
                Comissionamento.id.in_(comiss_ids - {comiss_reaberto}),
                Comissionamento.status == 'aberto',
            )
            .order_by(Comissionamento.id)
            .execution_options(populate_existing=True)
        )
    )
    for comiss in abertos:
        await recalcular_cache_de(comiss, session)
    await session.flush()

    resultado['missoes'] = len(novos_custos)
    resultado['comissionamentos'] = len(abertos)
    return resultado


def mensagem_sem_referencia(resultado: dict) -> str:
    """Trecho a anexar à mensagem de sucesso da rota de admin quando há
    missões que continuam sem valor vigente (vazio se não há)."""
    itens = resultado.get('sem_referencia') or []
    if not itens:
        return ''
    return (
        '\nMissões que continuam sem valor vigente (não recalculadas):\n'
        + _linhas_missoes(itens)
    )
