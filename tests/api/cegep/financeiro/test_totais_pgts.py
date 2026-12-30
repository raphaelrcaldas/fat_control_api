"""Testes de GET /cegep/financeiro/pgts/totais.

A referência é a própria lista: os totais têm de ser a soma das linhas que
`/pgts` devolve com os mesmos filtros.
"""

from datetime import date, timedelta
from http import HTTPStatus

import pytest
from sqlalchemy import delete, event

from fcontrol_api.models.cegep.missoes import FragMis, PernoiteFrag, UserFrag
from tests.api.cegep.comiss.test_cache_v2_comiss import para_v1
from tests.api.cegep.comiss.test_commission_regressions import (
    commission,
    mission,
)

pytestmark = pytest.mark.anyio

URL = '/cegep/financeiro/pgts'
TOTAIS = f'{URL}/totais'


def auth(token):
    return {'Authorization': f'Bearer {token}'}


async def totais(client, token, query=''):
    r = await client.get(f'{TOTAIS}?{query}', headers=auth(token))
    assert r.status_code == HTTPStatus.OK, r.text
    assert r.json()['status'] == 'success'
    return r.json()['data']


async def somar_lista(client, token, query=''):
    """Os totais esperados, somados em centavos a partir da lista inteira."""
    r = await client.get(f'{URL}?limit=1000&{query}', headers=auth(token))
    assert r.status_code == HTTPStatus.OK, r.text
    linhas = {'c': [], 'd': [], 'g': []}
    for item in r.json()['data']:
        linhas[item['user_mis']['sit']].append(item['missao'])
    pagas = linhas['d'] + linhas['g']

    def valor(sit):
        return sum(round(m['valor_total'] * 100) for m in linhas[sit]) / 100

    return {
        'diarias': {
            'quantidade': len(linhas['d']),
            'valor': valor('d'),
            'diarias': sum(m['diarias'] for m in linhas['d']),
        },
        'representacao': {
            'quantidade': len(linhas['g']),
            'valor': valor('g'),
        },
        'comissionados': {'quantidade': len(linhas['c'])},
        'custo': {
            'invalidos': sum(
                m['situacao_custo'] == 'estrutura_invalida' for m in pagas
            ),
            'desatualizados': sum(
                m['situacao_custo'] in {'formula_anterior', 'dados_alterados'}
                for m in pagas
            ),
        },
    }


async def cenario(session, users):
    """Duas missões com as três situações, diferentes em cada filtro."""
    um, dois = users
    a = await mission(
        session, [(um, 'cp', 'd'), (dois, '2s', 'g')], date(2026, 3, 2)
    )
    a.tipo_doc, a.n_doc, a.tipo = 'om', '101', 'adm'
    b = await mission(
        session, [(um, 'cp', 'c'), (dois, '2s', 'd')], date(2026, 6, 8)
    )
    b.tipo_doc, b.n_doc, b.tipo = 'os', '202', 'opr'
    await session.commit()
    return a, b


async def test_totais_sao_a_soma_da_lista(client, session, token, users):
    await cenario(session, users)

    data = await totais(client, token)

    assert data == await somar_lista(client, token)
    assert data['diarias']['quantidade'] == 2
    assert data['diarias']['valor'] > 0
    assert data['diarias']['diarias'] > 0
    assert data['representacao']['quantidade'] == 1
    assert data['representacao']['valor'] > 0
    assert data['comissionados'] == {'quantidade': 1}
    assert data['custo'] == {'invalidos': 0, 'desatualizados': 0}


@pytest.mark.parametrize(
    ('query', 'linhas'),
    [
        ('tipo_doc=om', 2),
        ('tipo_doc=om&tipo_doc=os', 4),
        ('n_doc=202', 2),
        ('n_doc=abc', 4),
        ('sit=d', 2),
        ('sit=d&sit=g', 3),
        ('sit=c', 1),
        ('user={nome}', 2),
        ('user_id={id}', 2),
        ('tipo=adm', 2),
        ('ini=2026-06-01', 2),
        ('fim=2026-03-02', 2),
        ('ini=2026-03-02&fim=2026-06-08', 4),
    ],
)
async def test_totais_seguem_cada_filtro(
    client, session, token, users, query, linhas
):
    await cenario(session, users)
    um, _ = users
    query = query.format(nome=um.nome_guerra, id=um.id)

    data = await totais(client, token, query)

    assert data == await somar_lista(client, token, query)
    assert (
        data['diarias']['quantidade']
        + data['representacao']['quantidade']
        + data['comissionados']['quantidade']
    ) == linhas


async def test_totais_ignoram_a_paginacao(client, session, token, users):
    """Mais linhas que uma página da lista: os totais contam todas."""
    um, _ = users
    for dia in range(1, 24):
        await mission(session, [(um, 'cp', 'd')], date(2026, 5, dia))
    await session.commit()

    data = await totais(client, token, 'page=2&limit=5')

    assert data['diarias']['quantidade'] == 23
    assert data == await somar_lista(client, token)


async def test_totais_so_de_comissionados(client, session, token, users):
    um, dois = users
    await mission(session, [(um, 'cp', 'c'), (dois, '2s', 'c')])

    data = await totais(client, token)

    assert data == {
        'diarias': {'quantidade': 0, 'valor': 0, 'diarias': 0},
        'representacao': {'quantidade': 0, 'valor': 0},
        'comissionados': {'quantidade': 2},
        'custo': {'invalidos': 0, 'desatualizados': 0},
    }


async def test_totais_sem_registros(client, token):
    data = await totais(client, token)

    assert data['diarias'] == {'quantidade': 0, 'valor': 0, 'diarias': 0}
    assert data['representacao'] == {'quantidade': 0, 'valor': 0}
    assert data['comissionados'] == {'quantidade': 0}


async def test_totais_contam_custo_invalido_e_desatualizado(
    client, session, token, users
):
    um, dois = users
    invalida = await mission(session, [(um, 'cp', 'd'), (dois, '2s', 'c')])
    invalida.custos = {}
    alterada = await mission(session, [(dois, '2s', 'g')], date(2026, 8, 3))
    gravado = float(alterada.custos['totais']['2s|g']['total'])
    alterada.afast -= timedelta(days=1)
    await session.commit()

    data = await totais(client, token)

    assert data == await somar_lista(client, token)
    # O comissionado da missão inválida não entra na contagem do custo.
    assert data['custo'] == {'invalidos': 1, 'desatualizados': 1}
    assert data['diarias'] == {'quantidade': 1, 'valor': 0, 'diarias': 0}
    assert data['representacao']['valor'] == gravado > 0


@pytest.mark.parametrize(
    ('fechado', 'desatualizados'), [(False, 1), (True, 0)]
)
async def test_totais_respeitam_o_congelamento(
    client, session, token, users, fechado, desatualizados
):
    um, dois = users
    m = await mission(session, [(um, 'cp', 'c'), (dois, '2s', 'd')])
    m.custos = para_v1(m.custos)
    if fechado:
        await commission(session, um, status='fechado')
    await session.commit()

    data = await totais(client, token)

    assert data['custo']['desatualizados'] == desatualizados
    assert data == await somar_lista(client, token)


async def test_totais_somam_centavos_sem_erro(client, session, token, users):
    um, _ = users
    # Cache v1, que aceita um total qualquer sem as linhas por dia.
    for dia, valor in ((1, 0.1), (5, 0.2), (9, 0.4)):
        m = await mission(session, [(um, 'cp', 'd')], date(2026, 7, dia))
        custos = para_v1(m.custos)
        custos['totais_pg_sit']['pg_cp_sit_d']['total_valor'] = valor
        # O total não pode ser menor que a soma dos pernoites.
        for chave, pernoite in custos.items():
            if chave.startswith('pernoite_'):
                pernoite['pg_cp_sit_d']['subtotal'] = 0.0
        m.custos = custos
    await session.commit()

    data = await totais(client, token)

    # Em float, 0.1 + 0.2 + 0.4 dá 0.7000000000000001.
    assert data['diarias']['valor'] == 0.7


async def test_totais_isolados_por_organizacao(client, session, token, users):
    um, _ = users
    await mission(session, [(um, 'cp', 'd')])
    alheia = await mission(session, [(um, 'cp', 'd')], date(2026, 9, 1))
    alheia.uae = '1gt'
    await session.commit()

    data = await totais(client, token)

    assert data['diarias']['quantidade'] == 1


async def test_totais_pulam_missao_excluida_durante_a_leitura(
    client, session, token, users, monkeypatch
):
    """Exclusão entre a leitura das linhas e a das missões: a linha sai, com
    a quantidade e o valor dela."""
    um, _ = users
    fica = await mission(session, [(um, 'cp', 'd')], date(2026, 4, 1))
    sai = await mission(session, [(um, 'cp', 'd')], date(2026, 4, 6))
    esperado = float(fica.custos['totais']['cp|d']['total'])
    sai_id = sai.id
    await session.commit()
    session.expunge_all()
    ler = session.scalars

    async def excluir_antes(consulta, *args, **kwargs):
        if consulta.column_descriptions[0]['entity'] is FragMis:
            monkeypatch.setattr(session, 'scalars', ler)
            for tabela, coluna in (
                (UserFrag, UserFrag.frag_id),
                (PernoiteFrag, PernoiteFrag.frag_id),
                (FragMis, FragMis.id),
            ):
                await session.execute(delete(tabela).where(coluna == sai_id))
        return await ler(consulta, *args, **kwargs)

    monkeypatch.setattr(session, 'scalars', excluir_antes)

    data = await totais(client, token)

    assert data['diarias']['quantidade'] == 1
    assert data['diarias']['valor'] == esperado


async def test_totais_sem_permissao(client, token_sem_perm):
    r = await client.get(TOTAIS, headers=auth(token_sem_perm))

    assert r.status_code == HTTPStatus.FORBIDDEN


async def test_totais_do_proprio_militar(
    client, session, users, make_org_token, vincular_sem_permissao
):
    um, dois = users
    await mission(session, [(um, 'cp', 'd'), (dois, '2s', 'd')])
    await vincular_sem_permissao(dois)
    proprio = await make_org_token(dois, ensure_role=False)

    data = await totais(client, proprio, f'user_id={dois.id}')
    alheio = await client.get(
        f'{TOTAIS}?user_id={um.id}', headers=auth(proprio)
    )
    amplo = await client.get(TOTAIS, headers=auth(proprio))

    assert data['diarias']['quantidade'] == 1
    assert alheio.status_code == HTTPStatus.FORBIDDEN
    assert amplo.status_code == HTTPStatus.FORBIDDEN


async def test_totais_nao_fazem_consulta_por_missao(
    client, session, token, users
):
    """Sem N+1: o número de consultas não cresce com o de missões. A sessão é
    esvaziada para o endpoint carregar tudo do banco."""
    um, dois = users
    militares = [(um, 'cp', 'd'), (dois, '2s', 'g')]
    consultas = []

    async def contar():
        await session.commit()
        session.expunge_all()
        motor = session.bind.sync_engine
        sqls = []

        def anotar(conn, cursor, sql, *resto):
            sqls.append(sql)

        event.listen(motor, 'before_cursor_execute', anotar)
        try:
            data = await totais(client, token)
        finally:
            event.remove(motor, 'before_cursor_execute', anotar)
        consultas.append(len(sqls))
        return data

    await mission(session, militares, date(2026, 4, 1))
    await contar()
    for dia in (6, 11, 16):
        await mission(session, militares, date(2026, 4, dia))
    data = await contar()

    assert data['diarias']['quantidade'] == 4
    assert consultas[0] == consultas[1]
    # Carregado do zero, o custo confere: o hash não muda por faltar os
    # relacionamentos que o endpoint não carrega.
    assert data['custo'] == {'invalidos': 0, 'desatualizados': 0}
    assert data['diarias']['valor'] > 0
    assert data['representacao']['valor'] > 0
