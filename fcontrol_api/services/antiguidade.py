"""Ordem de antiguidade militar: a única definição da regra na API.

As consultas ordenam por `User.antiguidade`, que publica este cálculo no
model; as telas ordenam pelo mesmo número. Critério novo entra só aqui.
"""

from datetime import date

from sqlalchemy import ARRAY, Date, Table, cast, func, literal, select
from sqlalchemy.dialects.postgresql import aggregate_order_by, array


def posicao_por_antiguidade(users: Table, promos: Table, postos: Table):
    """Posição do militar entre todos os usuários; 1 é o mais antigo.

    Critérios, nesta ordem (dado ausente fica depois de dado presente):

    1. posto atual (`posto_grad.ant`);
    2. histórico de promoções, da última para trás, data a data; sem
       histórico, a `ult_promo` do cadastro;
    3. antiguidade no quadro (`ant_rel`);
    4. data de praça (`data_praca`);
    5. id do usuário.

    Recebe as tabelas, e não os models, porque é o model que a importa. A
    consulta precisa ter `User` no FROM: `select(User.antiguidade)` sozinho
    pede `.select_from(User)`.
    """
    u = users.alias('ant_u')
    promo = promos.alias('ant_promo')
    posto = postos.alias('ant_posto')

    # Os vetores se comparam data a data. A data máxima no fim faz o histórico
    # mais curto, igual até ali, ficar depois do mais longo.
    sem_data = literal(date.max, Date)
    historico = (
        select(
            promo.c.user_id,
            func.array_append(
                func.array_agg(
                    aggregate_order_by(
                        promo.c.data_promo, promo.c.data_promo.desc()
                    )
                ),
                sem_data,
            ).label('datas'),
        )
        .group_by(promo.c.user_id)
        .subquery('ant_historico')
    )
    datas = func.coalesce(
        cast(historico.c.datas, ARRAY(Date)),
        array([func.coalesce(u.c.ult_promo, sem_data), sem_data]),
    )
    # MATERIALIZED: a posição de todos é calculada uma vez por consulta, e não
    # uma vez por linha.
    ranking = (
        select(
            u.c.id,
            func
            .row_number()
            .over(
                order_by=[
                    posto.c.ant,
                    datas,
                    u.c.ant_rel.asc().nulls_last(),
                    u.c.data_praca.asc().nulls_last(),
                    u.c.id,
                ]
            )
            .label('posicao'),
        )
        .join_from(u, posto, posto.c.short == u.c.p_g)
        .outerjoin(historico, historico.c.user_id == u.c.id)
        .cte('antiguidade')
        .prefix_with('MATERIALIZED')
    )
    return (
        select(ranking.c.posicao)
        .where(ranking.c.id == users.c.id)
        .correlate_except(ranking)
        .scalar_subquery()
    )
