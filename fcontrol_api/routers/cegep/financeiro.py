from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import raiseload, selectinload

from fcontrol_api.database import get_session
from fcontrol_api.models.cegep.missoes import (
    FragMis,
    PernoiteFrag,
    UserFrag,
)
from fcontrol_api.models.shared.users import User
from fcontrol_api.schemas.cegep.financeiro import (
    PagamentoItem,
    PagamentoTotais,
    TotalComissionados,
    TotalCustoComProblema,
    TotalDiarias,
    TotalRepresentacao,
    UserFragPublic,
)
from fcontrol_api.schemas.cegep.missoes import (
    FragMisEmbed,
    FragMisSchema,
    normalizar_n_doc,
)
from fcontrol_api.schemas.response import (
    ApiPaginatedResponse,
    ApiResponse,
)
from fcontrol_api.security import (
    ActiveOrg,
    ensure_org_permission_or_owner,
    get_current_user,
)
from fcontrol_api.services.custos import (
    AvaliacaoCusto,
    custo_missao,
    totais_combinacao,
)
from fcontrol_api.services.custos.congelamento import missoes_congeladas
from fcontrol_api.services.missao import avaliar_missao
from fcontrol_api.utils.responses import (
    paginated_response,
    success_response,
)

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]

router = APIRouter(prefix='/financeiro', tags=['CEGEP'])


@dataclass
class FiltrosPgto:
    """Filtros dos pagamentos, os mesmos na lista, na contagem e nos totais."""

    tipo_doc: Annotated[
        list[str] | None,
        Query(description='Tipos de documento da missão (om, os)'),
    ] = None
    n_doc: Annotated[
        str | None,
        Query(description='Número do documento; só dígitos, senão é ignorado'),
    ] = None
    sit: Annotated[
        list[str] | None,
        Query(
            description='Situação do militar: c (comissionado), d (diária), '
            'g (gratificação de representação)'
        ),
    ] = None
    user: Annotated[
        str | None,
        Query(description='Trecho do nome de guerra ou do nome completo'),
    ] = None
    user_id: Annotated[int | None, Query(description='Id do militar')] = None
    tipo: Annotated[list[str] | None, Query(description='Tipos de missão')] = (
        None
    )
    ini: Annotated[
        date | None, Query(description='Afastamento a partir deste dia')
    ] = None
    fim: Annotated[
        date | None, Query(description='Afastamento até este dia, inclusive')
    ] = None

    def condicoes(self, active_org: str) -> list:
        """`WHERE` sobre `UserFrag` + `FragMis` + `User`, na org ativa."""
        condicoes = [FragMis.uae == active_org]
        if self.tipo_doc:
            condicoes.append(FragMis.tipo_doc.in_(self.tipo_doc))
        if self.n_doc and self.n_doc.strip().isdigit():
            condicoes.append(FragMis.n_doc == normalizar_n_doc(self.n_doc))
        if self.sit:
            condicoes.append(UserFrag.sit.in_(self.sit))
        if self.user_id:
            condicoes.append(UserFrag.user_id == self.user_id)
        if self.user:
            termo = func.unaccent(f'%{self.user}%')
            condicoes.append(
                func.unaccent(User.nome_guerra).ilike(termo)
                | func.unaccent(User.nome_completo).ilike(termo)
            )
        if self.tipo:
            condicoes.append(FragMis.tipo.in_(self.tipo))
        if self.ini:
            condicoes.append(
                FragMis.afast >= datetime.combine(self.ini, time(0, 0, 0))
            )
        if self.fim:
            condicoes.append(
                FragMis.afast <= datetime.combine(self.fim, time(23, 59, 59))
            )
        return condicoes


Filtros = Annotated[FiltrosPgto, Depends()]


@router.get(
    '/pgts',
    summary='Listar pagamentos de missões por militar',
    response_model=ApiPaginatedResponse[PagamentoItem],
)
async def get_pgto(
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
    filtros: Filtros,
    page: int = Query(1, ge=1, description='Número da página'),
    limit: int = Query(20, ge=1, le=1000, description='Itens por página'),
):
    """Uma linha por militar em cada missão da org ativa, da mais recente à
    mais antiga, com o custo dele. Exige `cegep.missoes.view`, dispensada
    quando `user_id` é o próprio usuário.
    """
    # Leitura financeira de missões CEGEP. O próprio militar vê seus
    # pagamentos (user_id == ele) sem a permissão — usado pelo portal
    # FatBird. Qualquer consulta mais ampla exige 'cegep.missoes.view'.
    await ensure_org_permission_or_owner(
        current_user,
        session,
        active_org,
        'cegep.missoes',
        'view',
        filtros.user_id,
    )

    condicoes = filtros.condicoes(active_org)

    # Query base com joins
    base_query = (
        select(UserFrag, FragMis)
        .join(FragMis, (FragMis.id == UserFrag.frag_id))
        .join(User, (User.id == UserFrag.user_id))
        .where(*condicoes)
        .options(selectinload(FragMis.users))
    )

    # Query para contagem
    count_query = (
        select(func.count())
        .select_from(UserFrag)
        .join(FragMis, (FragMis.id == UserFrag.frag_id))
        .join(User, (User.id == UserFrag.user_id))
        .where(*condicoes)
    )

    # Executar contagem total
    total_result = await session.execute(count_query)
    total = total_result.scalar()

    # Aplicar ordenação e paginação
    # Ordenação determinística: afast > frag_id > user_frag_id
    # Garante consistência na paginação quando múltiplos usuários
    # estão na mesma missão (mesmo afast)
    offset = (page - 1) * limit
    stmt = (
        base_query
        .order_by(
            FragMis.afast.desc(),
            FragMis.id.desc(),
            UserFrag.id,
        )
        .offset(offset)
        .limit(limit)
    )

    result = await session.execute(stmt)
    result: list[tuple[UserFrag, FragMis]] = result.all()

    # Congelamento das missões da página numa query só; a avaliação do cache
    # é por missão (várias linhas da página podem ser da mesma missão).
    congeladas = await missoes_congeladas(
        list({missao.id for _, missao in result}), session
    )
    avaliacoes: dict[int, AvaliacaoCusto] = {}

    items = []
    for usr_frg, missao in result:
        if missao.id not in avaliacoes:
            avaliacoes[missao.id] = await avaliar_missao(
                missao, session, congelada=missao.id in congeladas
            )
        mis_dict = FragMisSchema.model_validate(missao).model_dump(
            exclude={'users'}
        )
        mis_dict = custo_missao(
            usr_frg.p_g, usr_frg.sit, mis_dict, avaliacoes[missao.id]
        )

        items.append(
            PagamentoItem(
                user_mis=UserFragPublic.model_validate(usr_frg),
                missao=FragMisEmbed.model_validate(mis_dict),
            )
        )

    return paginated_response(
        items=items,
        total=total,
        page=page,
        per_page=limit,
    )


@router.get(
    '/pgts/totais',
    summary='Totalizar diárias e gratificação dos pagamentos filtrados',
    response_model=ApiResponse[PagamentoTotais],
)
async def get_totais_pgto(
    session: Session,
    active_org: ActiveOrg,
    current_user: CurrentUser,
    filtros: Filtros,
):
    """Totais de TODAS as linhas que `/pgts` devolveria com os mesmos
    filtros, sem paginação, separados em diárias (sit d) e gratificação de
    representação (sit g). Os dois não se somam: são relatórios distintos.
    Comissionados (sit c) só são contados. Missão não indenizável entra, como
    na lista. Mesma permissão de `/pgts`.
    """
    await ensure_org_permission_or_owner(
        current_user,
        session,
        active_org,
        'cegep.missoes',
        'view',
        filtros.user_id,
    )

    linhas = (
        await session.execute(
            select(UserFrag.frag_id, UserFrag.p_g, UserFrag.sit)
            .join(FragMis, (FragMis.id == UserFrag.frag_id))
            .join(User, (User.id == UserFrag.user_id))
            .where(*filtros.condicoes(active_org))
        )
    ).all()
    pagas = [linha for linha in linhas if linha.sit != 'c']
    comissionados = len(linhas) - len(pagas)

    # Só o que o custo lê: militares (todos os da missão, pelo hash) e
    # pernoites, sem os relacionamentos deles.
    ids = list({linha.frag_id for linha in pagas})
    missoes: dict[int, FragMis] = {}
    if ids:
        missoes = {
            missao.id: missao
            for missao in await session.scalars(
                select(FragMis)
                .where(FragMis.id.in_(ids))
                .options(
                    selectinload(FragMis.users).options(
                        raiseload(UserFrag.user), raiseload(UserFrag.posto)
                    ),
                    selectinload(FragMis.pernoites).raiseload(
                        PernoiteFrag.cidade
                    ),
                    raiseload(FragMis.etiquetas),
                )
            )
        }
    # Missão excluída entre as duas leituras: a linha dela sai da conta.
    pagas = [linha for linha in pagas if linha.frag_id in missoes]
    congeladas = await missoes_congeladas(ids, session)
    avaliacoes = {
        missao_id: await avaliar_missao(
            missao, session, congelada=missao_id in congeladas
        )
        for missao_id, missao in missoes.items()
    }

    quantidade = {'d': 0, 'g': 0}
    centavos = {'d': 0, 'g': 0}
    diarias = Decimal(0)
    invalidos = desatualizados = 0
    for frag_id, p_g, sit in pagas:
        missao = missoes[frag_id]
        totais = totais_combinacao(
            avaliacoes[frag_id],
            p_g,
            sit,
            missao_id=frag_id,
            n_doc=missao.n_doc,
        )
        quantidade[sit] += 1
        centavos[sit] += round(totais['valor_total'] * 100)
        if sit == 'd':
            diarias += Decimal(str(totais['diarias']))
        if totais['situacao_custo'] == 'estrutura_invalida':
            invalidos += 1
        elif totais['situacao_custo'] != 'ok':
            desatualizados += 1

    return success_response(
        data=PagamentoTotais(
            diarias=TotalDiarias(
                quantidade=quantidade['d'],
                valor=centavos['d'] / 100,
                diarias=float(diarias),
            ),
            representacao=TotalRepresentacao(
                quantidade=quantidade['g'], valor=centavos['g'] / 100
            ),
            comissionados=TotalComissionados(quantidade=comissionados),
            custo=TotalCustoComProblema(
                invalidos=invalidos, desatualizados=desatualizados
            ),
        )
    )
