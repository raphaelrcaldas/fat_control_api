"""Resumo de custos embutido no `GET /cegep/missoes/{id}` (`custos`).

O resumo lê o cache gravado (`FragMis.custos`, v2 ou v1 convertido) sem
recalcular: total, por situação (c, d, g), por militar (na ordem de
antiguidade do detalhe) e por pernoite, com as combinações e as parcelas da
memória por dia. `estrutura_invalida` nunca sai com valores parciais, e a
montagem nunca derruba o GET.

Cenário de referência (nacional, troca de cidade, preços do seed):

- missão de 08/03/2027 a 11/03/2027, com acréscimo da missão (R$ 95);
- pernoite 1 em São Paulo (grupo 1), 08 a 10/03, com acréscimo do pernoite;
- pernoite 2 em Uberlândia (sem grupo: 3), 10 a 11/03, com meia diária;
- dois 2S comissionados (grupo de P/G 3) e um 3S em gratificação.

Valores esperados:

- 2S|c, por militar: SP 2 × 425 + 95 = 945,00; Uberlândia 335 + 167,50 =
  502,50; com o acréscimo da missão, 1.542,50 (4 dias, 3,5 diárias);
- 3S|g: 2% de 4.177 = 83,54 por dia; SP 3 dias (250,62) e Uberlândia só
  11/03, porque 10/03 já foi pago no primeiro trecho (83,54) — 334,16;
- total 2 × 1.542,50 + 334,16 = 3.419,16; pernoites 2.140,62 + 1.088,54 e
  acréscimo da missão 2 × 95.
"""

from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from http import HTTPStatus

import pytest
from sqlalchemy import or_, select

from fcontrol_api.models.cegep.diarias import DiariaValor
from fcontrol_api.models.cegep.missoes import FragMis, PernoiteFrag
from fcontrol_api.models.shared.posto_grad import Soldo
from fcontrol_api.schemas.cegep.missoes import PernoiteFragMis, UserFragMis
from fcontrol_api.schemas.cidade import CidadeSchema
from fcontrol_api.schemas.posto_grad import PostoGradSchema
from fcontrol_api.schemas.users import UserPublic
from fcontrol_api.services.custos import leitura
from fcontrol_api.services.custos.formato import (
    CacheMissaoV2,
    CombinacaoPernoiteV2,
    LinhaV2,
    MetaV2,
    PernoiteV2,
    RefV2,
    TotalCombinacaoV2,
)
from fcontrol_api.services.custos.integridade import AvaliacaoCusto
from fcontrol_api.services.custos.leitura import resumo_custos_missao
from tests.factories import (
    ComissFactory,
    FragMisFactory,
    PernoiteFragFactory,
    UserFactory,
    UserFragFactory,
    UserPromoFactory,
)

pytestmark = pytest.mark.anyio

ROTA = '/cegep/missoes/'

D0 = date(2027, 3, 8)
D1, D2, D3 = (D0 + timedelta(days=n) for n in (1, 2, 3))

SP = {'codigo': 3550308, 'nome': 'São Paulo', 'uf': 'SP'}
UBERLANDIA = {'codigo': 3170206, 'nome': 'Uberlândia', 'uf': 'MG'}
CAMPINAS = 3509502

TOTAL_NOMINAL = 3419.16
INVALIDO_SEM_VALORES = {
    'total': None,
    'por_situacao': [],
    'militares': [],
    'pernoites': [],
}


def auth(token):
    return {'Authorization': f'Bearer {token}'}


def _iso(dia):
    return None if dia is None else dia.isoformat()


# ============ Montagem dos cenários ============


@pytest.fixture
async def militares(session):
    """Dois 2S comissionados (com comissionamento aberto), um 3S e um CB.

    As promoções fixam a antiguidade: o 2S de 2015 vem antes do de 2020, e
    o 3S, mesmo promovido antes, vem depois dos dois (o posto manda).
    """
    s_antigo = UserFactory(p_g='2s', ult_promo=date(2015, 1, 1))
    s_moderno = UserFactory(p_g='2s', ult_promo=date(2020, 1, 1))
    terceiro = UserFactory(p_g='3s', ult_promo=date(2012, 1, 1))
    cabo = UserFactory(p_g='cb', ult_promo=date(2018, 1, 1))
    todos = [s_antigo, s_moderno, terceiro, cabo]
    session.add_all(todos)
    await session.flush()
    session.add_all(
        UserPromoFactory(user_id=u.id, p_g=u.p_g, data_promo=u.ult_promo)
        for u in todos
    )
    for u in (s_antigo, s_moderno):
        session.add(
            ComissFactory(
                user_id=u.id,
                data_ab=D0 - timedelta(days=10),
                data_fc=D0 + timedelta(days=80),
            )
        )
    await session.commit()
    for u in todos:
        await session.refresh(u, ['posto', 'promocoes', 'antiguidade'])
    return {
        's_antigo': s_antigo,
        's_moderno': s_moderno,
        'terceiro': terceiro,
        'cabo': cabo,
    }


def _participante(user, sit):
    return {
        'user_id': user.id,
        'p_g': user.p_g,
        'sit': sit,
        'user': UserPublic.model_validate(user).model_dump(mode='json'),
    }


def _pernoite(cidade, ini, fim, *, meia=False, acrec=False):
    return {
        'acrec_desloc': acrec,
        'data_ini': ini.isoformat(),
        'data_fim': fim.isoformat(),
        'meia_diaria': meia,
        'obs': '',
        'cidade_id': cidade['codigo'],
        'cidade': cidade,
    }


def _payload_nominal(militares, n_doc):
    """Missão de referência do módulo; militares fora de antiguidade."""
    return {
        'n_doc': n_doc,
        'tipo_doc': 'om',
        'indenizavel': True,
        'acrec_desloc': True,
        'afast': datetime.combine(D0, time(8)).isoformat(),
        'regres': datetime.combine(D3, time(18)).isoformat(),
        'desc': 'Missão de custos',
        'obs': '',
        'tipo': 'adm',
        'pernoites': [
            _pernoite(SP, D0, D2, acrec=True),
            _pernoite(UBERLANDIA, D2, D3, meia=True),
        ],
        # Ordem invertida de propósito: o detalhe ordena por antiguidade.
        'users': [
            _participante(militares['terceiro'], 'g'),
            _participante(militares['s_moderno'], 'c'),
            _participante(militares['s_antigo'], 'c'),
        ],
        'etiquetas': [],
    }


async def _criar(client, session, token, payload):
    response = await client.post(ROTA, headers=auth(token), json=payload)
    assert response.status_code == HTTPStatus.OK, response.text
    return await session.scalar(
        select(FragMis.id).where(
            FragMis.n_doc == str(payload['n_doc']), FragMis.uae == '11gt'
        )
    )


async def _pernoite_ids(session, mid):
    return list(
        await session.scalars(
            select(PernoiteFrag.id)
            .where(PernoiteFrag.frag_id == mid)
            .order_by(PernoiteFrag.data_ini)
        )
    )


async def _detalhe(client, session, token, mid):
    """`GET` da missão com o identity map limpo (leitura como a de produção:
    a sessão do pedido não traz objetos da escrita anterior)."""
    session.expunge_all()
    response = await client.get(f'{ROTA}{mid}', headers=auth(token))
    assert response.status_code == HTTPStatus.OK, response.text
    return response.json()['data']


async def _missao_orm(session, users_sits, pernoites, *, custos=None):
    """Missão gravada direto pelo ORM, sem passar pelo cálculo."""
    missao = FragMisFactory(
        tipo_doc='om',
        tipo='adm',
        acrec_desloc=True,
        indenizavel=True,
        afast=datetime.combine(D0, time(8)),
        regres=datetime.combine(D2, time(18)),
    )
    if custos is not None:
        missao.custos = custos
    session.add(missao)
    await session.flush()
    for cidade, ini, fim in pernoites:
        session.add(
            PernoiteFragFactory(
                frag_id=missao.id,
                cidade_id=cidade,
                data_ini=ini,
                data_fim=fim,
                acrec_desloc=False,
                meia_diaria=False,
                obs='',
            )
        )
    for user, sit in users_sits:
        session.add(
            UserFragFactory(
                frag_id=missao.id, user_id=user.id, sit=sit, p_g=user.p_g
            )
        )
    await session.commit()
    return missao.id


async def _ref_diaria(session, grupo_pg, grupo_cid):
    return await session.scalar(
        select(DiariaValor.id).where(
            DiariaValor.grupo_pg == grupo_pg,
            DiariaValor.grupo_cid == grupo_cid,
            DiariaValor.data_inicio <= D0,
            or_(DiariaValor.data_fim.is_(None), DiariaValor.data_fim >= D3),
        )
    )


async def _ref_soldo(session, pg):
    return await session.scalar(
        select(Soldo.id).where(
            Soldo.pg == pg,
            Soldo.data_inicio <= D0,
            or_(Soldo.data_fim.is_(None), Soldo.data_fim >= D3),
        )
    )


def _conferir_invariantes(custos):
    """Somas que o front não refaz: militares = total = por situação, e
    pernoites + acréscimo da missão = total; total da combinação no
    pernoite = subtotal × qtd."""
    total = custos['total']
    militares = custos['militares']
    assert sum(m['total'] for m in militares) == pytest.approx(total)
    assert sum(s['total'] for s in custos['por_situacao']) == (
        pytest.approx(total)
    )
    assert sum(s['qtd'] for s in custos['por_situacao']) == len(militares)
    assert sum(s['acrescimo'] for s in custos['por_situacao']) == (
        pytest.approx(sum(m['acrescimo_missao'] for m in militares))
    )
    soma_pernoites = sum(p['total'] for p in custos['pernoites'])
    soma_acrescimo = sum(m['acrescimo_missao'] for m in militares)
    assert soma_pernoites + soma_acrescimo == pytest.approx(total)
    for pernoite in custos['pernoites']:
        assert pernoite['total'] == pytest.approx(
            sum(c['total'] for c in pernoite['combinacoes'])
        )
        for comb in pernoite['combinacoes']:
            assert comb['total'] == pytest.approx(
                comb['subtotal'] * comb['qtd']
            )
            if comb['parcelas']:
                assert sum(p['total'] for p in comb['parcelas']) == (
                    pytest.approx(comb['subtotal'])
                )


# ============ 1 e 2: missão nacional com c + g e troca de cidade ============


async def test_resumo_nominal_c_g_troca_de_cidade(
    client, session, token, militares
):
    mid = await _criar(
        client, session, token, _payload_nominal(militares, 9701)
    )
    p1, p2 = await _pernoite_ids(session, mid)
    ref_sp = await _ref_diaria(session, 3, 1)
    ref_grupo3 = await _ref_diaria(session, 3, 3)
    ref_soldo = await _ref_soldo(session, '3s')
    assert None not in {ref_sp, ref_grupo3, ref_soldo}

    detalhe = await _detalhe(client, session, token, mid)
    custos = detalhe['custos']

    assert detalhe['situacao_custo'] == 'ok'
    assert detalhe['custo_inconsistente'] is False
    assert custos['situacao'] == 'ok'
    assert custos['legado'] is False
    assert custos['congelada'] is False
    assert custos['versao_formula'] == 2
    assert custos['calculado_em'] is not None
    datetime.fromisoformat(custos['calculado_em'])
    assert custos['total'] == TOTAL_NOMINAL

    # Por situação: só os grupos presentes, na ordem c, d, g.
    assert custos['por_situacao'] == [
        {'sit': 'c', 'qtd': 2, 'total': 3085.0, 'acrescimo': 190.0},
        {'sit': 'g', 'qtd': 1, 'total': 334.16, 'acrescimo': 0.0},
    ]

    # Militares na ordem de antiguidade do detalhe (a mesma de `users`).
    s_antigo, s_moderno, terceiro = (
        militares['s_antigo'],
        militares['s_moderno'],
        militares['terceiro'],
    )
    assert [u['user_id'] for u in detalhe['users']] == [
        s_antigo.id,
        s_moderno.id,
        terceiro.id,
    ]
    comissionado = {
        'p_g': '2s',
        'sit': 'c',
        'chave': '2s|c',
        'situacao': 'ok',
        'total': 1542.5,
        'dias': 4,
        'diarias': 3.5,
        'acrescimo_missao': 95.0,
    }
    assert custos['militares'] == [
        {
            'user_id': s_antigo.id,
            'nome_guerra': s_antigo.nome_guerra,
            **comissionado,
        },
        {
            'user_id': s_moderno.id,
            'nome_guerra': s_moderno.nome_guerra,
            **comissionado,
        },
        {
            'user_id': terceiro.id,
            'nome_guerra': terceiro.nome_guerra,
            'p_g': '3s',
            'sit': 'g',
            'chave': '3s|g',
            'situacao': 'ok',
            'total': 334.16,
            'dias': 4,
            'diarias': 0.0,
            'acrescimo_missao': 0.0,
        },
    ]

    def parcela(tipo, qtd, unit, total, ini=None, fim=None, ref=None):
        return {
            'tipo': tipo,
            'qtd': qtd,
            'valor_unit': unit,
            'total': total,
            'data_ini': _iso(ini),
            'data_fim': _iso(fim),
            'ref': ref,
        }

    diaria_sp = {'tabela': 'diaria', 'id': ref_sp}
    diaria_g3 = {'tabela': 'diaria', 'id': ref_grupo3}
    soldo = {'tabela': 'soldo', 'id': ref_soldo}

    assert custos['pernoites'] == [
        {
            'id': p1,
            'cidade': {'nome': 'São Paulo', 'uf': 'SP'},
            'data_ini': _iso(D0),
            'data_fim': _iso(D2),
            'grupo_cid': 1,
            'acrescimo': 95.0,
            'total': 2140.62,
            'combinacoes': [
                {
                    'chave': '2s|c',
                    'p_g': '2s',
                    'sit': 'c',
                    'qtd': 2,
                    'subtotal': 945.0,
                    'total': 1890.0,
                    'dias': 2,
                    'diarias': 2.0,
                    'dia_ini': _iso(D0),
                    'dia_fim': _iso(D1),
                    'parcelas': [
                        parcela('diaria', 2, 425.0, 850.0, D0, D1, diaria_sp),
                        parcela('acrescimo_pernoite', 1, 95.0, 95.0),
                    ],
                },
                {
                    'chave': '3s|g',
                    'p_g': '3s',
                    'sit': 'g',
                    'qtd': 1,
                    'subtotal': 250.62,
                    'total': 250.62,
                    'dias': 3,
                    'diarias': 0.0,
                    'dia_ini': _iso(D0),
                    'dia_fim': _iso(D2),
                    'parcelas': [
                        parcela(
                            'gratificacao', 3, 83.54, 250.62, D0, D2, soldo
                        )
                    ],
                },
            ],
        },
        {
            'id': p2,
            'cidade': {'nome': 'Uberlândia', 'uf': 'MG'},
            'data_ini': _iso(D2),
            'data_fim': _iso(D3),
            'grupo_cid': 3,
            'acrescimo': 0.0,
            'total': 1088.54,
            'combinacoes': [
                {
                    'chave': '2s|c',
                    'p_g': '2s',
                    'sit': 'c',
                    'qtd': 2,
                    'subtotal': 502.5,
                    'total': 1005.0,
                    'dias': 2,
                    'diarias': 1.5,
                    'dia_ini': _iso(D2),
                    'dia_fim': _iso(D3),
                    'parcelas': [
                        parcela('diaria', 1, 335.0, 335.0, D2, D2, diaria_g3),
                        # Meia diária em parcela própria, mesmo com a
                        # mesma referência da diária anterior.
                        parcela(
                            'meia_diaria', 1, 167.5, 167.5, D3, D3, diaria_g3
                        ),
                    ],
                },
                {
                    'chave': '3s|g',
                    'p_g': '3s',
                    'sit': 'g',
                    'qtd': 1,
                    'subtotal': 83.54,
                    'total': 83.54,
                    # 10/03 já foi pago no primeiro trecho.
                    'dias': 1,
                    'diarias': 0.0,
                    'dia_ini': _iso(D3),
                    'dia_fim': _iso(D3),
                    'parcelas': [
                        parcela('gratificacao', 1, 83.54, 83.54, D3, D3, soldo)
                    ],
                },
            ],
        },
    ]

    _conferir_invariantes(custos)


# ============ 3: paridade com a aba Pagamentos ============


async def test_paridade_com_aba_pagamentos(client, session, token, militares):
    """Cada militar do resumo bate com a linha dele em `/financeiro/pgts`
    (que lê `custo_missao` → `total_combinacao`)."""
    mid = await _criar(
        client, session, token, _payload_nominal(militares, 9702)
    )
    custos = (await _detalhe(client, session, token, mid))['custos']

    session.expunge_all()
    response = await client.get(
        '/cegep/financeiro/pgts',
        params={'n_doc': '9702', 'limit': 100},
        headers=auth(token),
    )
    assert response.status_code == HTTPStatus.OK, response.text
    pagamentos = {
        item['user_mis']['user']['id']: item
        for item in response.json()['data']
        if item['missao']['id'] == mid
    }

    assert set(pagamentos) == {m['user_id'] for m in custos['militares']}
    for militar in custos['militares']:
        linha = pagamentos[militar['user_id']]
        assert linha['user_mis']['sit'] == militar['sit']
        assert linha['user_mis']['p_g'] == militar['p_g']
        missao = linha['missao']
        assert missao['valor_total'] == militar['total']
        assert missao['dias'] == militar['dias']
        assert missao['diarias'] == militar['diarias']
        assert missao['situacao_custo'] == militar['situacao']
        # O subtotal de cada pernoite na aba é o da combinação no resumo.
        por_id = {p['id']: p for p in custos['pernoites']}
        for pnt in missao['pernoites']:
            (comb,) = [
                c
                for c in por_id[pnt['id']]['combinacoes']
                if c['chave'] == militar['chave']
            ]
            assert pnt['custo']['subtotal'] == comb['subtotal']
            assert pnt['custo']['dias'] == comb['dias']


# ============ 4: militar em diária ============


async def test_resumo_com_militar_em_diaria(client, session, token, militares):
    """c, d e g na mesma missão: `por_situacao` sai na ordem c, d, g."""
    payload = _payload_nominal(militares, 9703)
    payload['acrec_desloc'] = False
    payload['regres'] = datetime.combine(D2, time(18)).isoformat()
    payload['pernoites'] = [_pernoite(SP, D0, D2)]
    payload['users'] = [
        _participante(militares['cabo'], 'd'),
        _participante(militares['terceiro'], 'g'),
        _participante(militares['s_antigo'], 'c'),
    ]
    mid = await _criar(client, session, token, payload)

    custos = (await _detalhe(client, session, token, mid))['custos']

    assert custos['situacao'] == 'ok'
    # 2S: 2 × 425; CB (grupo 4): 2 × 355; 3S: 3 × 83,54.
    assert custos['por_situacao'] == [
        {'sit': 'c', 'qtd': 1, 'total': 850.0, 'acrescimo': 0.0},
        {'sit': 'd', 'qtd': 1, 'total': 710.0, 'acrescimo': 0.0},
        {'sit': 'g', 'qtd': 1, 'total': 250.62, 'acrescimo': 0.0},
    ]
    assert custos['total'] == 1810.62
    # 2S, 3S e CB (antiguidade), cada um com a sua combinação.
    assert [(m['chave'], m['total']) for m in custos['militares']] == [
        ('2s|c', 850.0),
        ('3s|g', 250.62),
        ('cb|d', 710.0),
    ]
    diaria = next(m for m in custos['militares'] if m['sit'] == 'd')
    assert diaria['user_id'] == militares['cabo'].id
    assert (diaria['dias'], diaria['diarias']) == (2, 2.0)
    (pernoite,) = custos['pernoites']
    assert [c['chave'] for c in pernoite['combinacoes']] == [
        '2s|c',
        '3s|g',
        'cb|d',
    ]
    _conferir_invariantes(custos)


# ============ 5: dados alterados depois do cálculo ============


async def test_dados_alterados_mantem_valores_gravados(
    client, session, token, militares
):
    """Trocar a cidade do 2º pernoite sem recalcular: os valores são os do
    cache, a situação é `dados_alterados` e a cidade gravada, que não é mais
    a de nenhum pernoite, sai `null`."""
    mid = await _criar(
        client, session, token, _payload_nominal(militares, 9704)
    )
    antes = (await _detalhe(client, session, token, mid))['custos']
    _, p2 = await _pernoite_ids(session, mid)

    pernoite = await session.get(PernoiteFrag, p2)
    pernoite.cidade_id = CAMPINAS
    await session.commit()

    detalhe = await _detalhe(client, session, token, mid)
    depois = detalhe['custos']

    assert detalhe['situacao_custo'] == 'dados_alterados'
    assert depois['situacao'] == 'dados_alterados'
    assert depois['total'] == antes['total'] == TOTAL_NOMINAL
    assert depois['por_situacao'] == antes['por_situacao']
    assert {m['situacao'] for m in depois['militares']} == {'dados_alterados'}
    sem_situacao = [
        {k: v for k, v in m.items() if k != 'situacao'}
        for m in depois['militares']
    ]
    assert sem_situacao == [
        {k: v for k, v in m.items() if k != 'situacao'}
        for m in antes['militares']
    ]
    pnt_sp, pnt_mudado = depois['pernoites']
    assert pnt_sp == antes['pernoites'][0]
    assert pnt_mudado['cidade'] is None
    # Grupo e valores são os gravados (Uberlândia, grupo 3), não Campinas.
    assert pnt_mudado == {**antes['pernoites'][1], 'cidade': None}
    _conferir_invariantes(depois)


# ============ 6: cache legado (v1) ============


async def test_cache_legado_sem_parcelas(client, session, token, militares):
    """Cache v1 (sem `_meta`): `legado`, sem `calculado_em`, parcelas e
    faixa de dias vazias, total preservado (com o acréscimo da missão)."""
    user = militares['s_antigo']
    mid = await _missao_orm(session, [(user, 'd')], [(SP['codigo'], D0, D2)])
    (pid,) = await _pernoite_ids(session, mid)
    missao = await session.get(FragMis, mid)
    missao.custos = {
        'acrec_desloc_missao': 95,
        f'pernoite_{pid}': {
            'ac_desloc': 0,
            'dias': 2,
            'grupo_cid': 1,
            'pg_2s_sit_d': {
                'diarias': 2,
                'dias': 2,
                'grupo_pg': 3,
                'referencia_ausente': False,
                'subtotal': 850.0,
                'vals': [{'qtd': 2, 'valor': 425.0}],
            },
        },
        'totais_pg_sit': {
            'pg_2s_sit_d': {
                'diarias': 2,
                'dias': 2,
                'referencia_ausente': False,
                'total_valor': 945.0,
            },
        },
        'total_diarias': 2,
        'total_dias': 2,
    }
    await session.commit()

    custos = (await _detalhe(client, session, token, mid))['custos']

    # Sem `_input_hash`, o v1 confere; vivo, é da fórmula anterior.
    assert custos['situacao'] == 'formula_anterior'
    assert custos['legado'] is True
    assert custos['calculado_em'] is None
    assert custos['versao_formula'] == 1
    assert custos['total'] == 945.0
    (militar,) = custos['militares']
    assert militar['total'] == 945.0
    assert militar['acrescimo_missao'] == 95.0
    (pernoite,) = custos['pernoites']
    assert pernoite['cidade'] == {'nome': 'São Paulo', 'uf': 'SP'}
    (comb,) = pernoite['combinacoes']
    assert comb['subtotal'] == 850.0
    assert comb['dias'] == 2
    assert comb['parcelas'] == []
    assert comb['dia_ini'] is None
    assert comb['dia_fim'] is None
    _conferir_invariantes(custos)


# ============ 7: estrutura inválida, nunca parcial ============


async def test_cache_ausente_com_pernoites_e_invalido(
    client, session, token, militares
):
    mid = await _missao_orm(
        session, [(militares['s_antigo'], 'd')], [(SP['codigo'], D0, D2)]
    )

    detalhe = await _detalhe(client, session, token, mid)

    assert detalhe['situacao_custo'] == 'estrutura_invalida'
    custos = detalhe['custos']
    assert custos['situacao'] == 'estrutura_invalida'
    assert {k: custos[k] for k in INVALIDO_SEM_VALORES} == INVALIDO_SEM_VALORES
    assert custos['calculado_em'] is None


async def test_cache_v2_adulterado_e_invalido(
    client, session, token, militares
):
    mid = await _criar(
        client, session, token, _payload_nominal(militares, 9705)
    )
    missao = await session.get(FragMis, mid)
    custos = deepcopy(missao.custos)
    custos['totais']['2s|c']['total'] = '1.00'  # não fecha com os pernoites
    missao.custos = custos
    await session.commit()

    resumo = (await _detalhe(client, session, token, mid))['custos']

    assert resumo['situacao'] == 'estrutura_invalida'
    assert {k: resumo[k] for k in INVALIDO_SEM_VALORES} == INVALIDO_SEM_VALORES


async def test_combinacao_ausente_no_cache_e_invalido(
    client, session, token, militares
):
    """Um militar de combinação nova entra sem recálculo: a combinação não
    está no cache e o resumo inteiro sai sem valores (não só ela)."""
    mid = await _criar(
        client, session, token, _payload_nominal(militares, 9706)
    )
    session.add(
        UserFragFactory(
            frag_id=mid, user_id=militares['cabo'].id, sit='d', p_g='cb'
        )
    )
    await session.commit()

    detalhe = await _detalhe(client, session, token, mid)

    resumo = detalhe['custos']
    assert resumo['situacao'] == 'estrutura_invalida'
    assert {k: resumo[k] for k in INVALIDO_SEM_VALORES} == INVALIDO_SEM_VALORES
    # O detalhe da missão continua inteiro.
    assert len(detalhe['users']) == 4
    assert len(detalhe['pernoites']) == 2


# ============ 8: missão sem pernoites ============


async def test_missao_sem_pernoites_total_zero(
    client, session, token, militares
):
    mid = await _missao_orm(session, [(militares['s_antigo'], 'd')], [])

    detalhe = await _detalhe(client, session, token, mid)

    assert detalhe['situacao_custo'] == 'ok'
    custos = detalhe['custos']
    assert custos['situacao'] == 'ok'
    assert custos['total'] == 0.0
    assert custos['pernoites'] == []
    assert custos['legado'] is False
    assert custos['calculado_em'] is None
    # Implementado: o militar e o grupo aparecem, zerados.
    (militar,) = custos['militares']
    assert (militar['total'], militar['dias'], militar['diarias']) == (
        0.0,
        0,
        0.0,
    )
    assert custos['por_situacao'] == [
        {'sit': 'd', 'qtd': 1, 'total': 0.0, 'acrescimo': 0.0}
    ]


# ============ 9: falha inesperada não derruba o GET ============


async def test_falha_na_montagem_nao_derruba_o_get(
    client, session, token, militares, monkeypatch
):
    mid = await _criar(
        client, session, token, _payload_nominal(militares, 9707)
    )

    def quebra(*args, **kwargs):
        raise KeyError('chave inesperada')

    monkeypatch.setattr(leitura, '_resumo', quebra)

    detalhe = await _detalhe(client, session, token, mid)

    custos = detalhe['custos']
    assert custos['situacao'] == 'estrutura_invalida'
    assert {k: custos[k] for k in INVALIDO_SEM_VALORES} == INVALIDO_SEM_VALORES
    # A avaliação do cache não depende do resumo.
    assert detalhe['situacao_custo'] == 'ok'


# ============ 12: `custos` no corpo do POST é ignorado ============


async def test_post_ignora_custos_no_corpo(client, session, token, militares):
    payload = _payload_nominal(militares, 9708)
    payload['custos'] = {
        'situacao': 'ok',
        'total': 'lixo',
        'militares': 'não é lista',
    }

    mid = await _criar(client, session, token, payload)

    missao = await session.get(FragMis, mid)
    gravado = CacheMissaoV2.model_validate(missao.custos)
    assert gravado.meta.origem == 'edicao'
    assert 'situacao' not in missao.custos
    assert 'militares' not in missao.custos
    custos = (await _detalhe(client, session, token, mid))['custos']
    assert custos['total'] == TOTAL_NOMINAL

    # Também na edição.
    payload['id'] = mid
    payload['custos'] = {'total': 1.0}
    response = await client.post(ROTA, headers=auth(token), json=payload)
    assert response.status_code == HTTPStatus.OK, response.text
    custos = (await _detalhe(client, session, token, mid))['custos']
    assert custos['total'] == TOTAL_NOMINAL


# ============ 11: isolamento e permissão ============


async def test_missao_de_outra_org_404(client, token, missao_outra_org):
    response = await client.get(
        f'{ROTA}{missao_outra_org.id}', headers=auth(token)
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert 'custos' not in response.text


async def test_sem_permissao_view_403(
    client, token_sem_perm, missao_existente
):
    response = await client.get(
        f'{ROTA}{missao_existente.id}', headers=auth(token_sem_perm)
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test_view_basta_para_ler_o_resumo(
    client, session, users, conceder, make_org_token, missao_existente
):
    """Só `cegep.missoes view`, sem admin: o resumo vem (sem permissão
    nova)."""
    _, outro = users
    await conceder(outro, 'cegep.missoes', 'view')
    tok = await make_org_token(outro, active_org='11gt')

    response = await client.get(
        f'{ROTA}{missao_existente.id}', headers=auth(tok)
    )

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json()['data']['custos'] is not None


# ============ Função pura: 7, 9 e 10 ============


def _posto(p_g):
    return PostoGradSchema(
        ant=13, short=p_g, mid=p_g, long=p_g, circulo='grad'
    )


def _uf(user_id, p_g, sit):
    return UserFragMis(
        user_id=user_id,
        p_g=p_g,
        sit=sit,
        user=UserPublic(
            id=user_id,
            p_g=p_g,
            posto=_posto(p_g),
            id_fab=None,
            nome_guerra=f'militar{user_id}',
            saram='1234567',
            active=True,
            unidade='11gt',
        ),
    )


def _pnt_schema(pid, ini, fim):
    return PernoiteFragMis(
        id=pid,
        acrec_desloc=False,
        data_ini=ini,
        data_fim=fim,
        meia_diaria=False,
        obs='',
        cidade_id=SP['codigo'],
        cidade=CidadeSchema(**SP),
    )


def _linha_diaria(dia, ref_id, base='425.00'):
    return LinhaV2(
        data=dia,
        tipo='diaria',
        base=Decimal(base),
        fator=Decimal(1),
        valor=Decimal(base),
        ref=RefV2(tabela='diaria', id=ref_id),
    )


def _cache(linhas, ini, fim, chave='2s|c', pid='1'):
    """Cache v2 válido de um pernoite e uma combinação."""
    subtotal = sum((linha.valor for linha in linhas), Decimal(0))
    dias = len({linha.data for linha in linhas if linha.data})
    diarias = Decimal(len(linhas))
    return CacheMissaoV2(
        meta=MetaV2(
            versao_formula=2,
            input_hash='x',
            calculado_em=datetime(2027, 1, 1, 12),
            origem='edicao',
        ),
        pernoites={
            pid: PernoiteV2(
                cidade=SP['codigo'],
                grupo_cid=1,
                grupo_cid_padrao=False,
                data_ini=ini,
                data_fim=fim,
                meia_diaria=False,
                acrescimo=Decimal(0),
                combinacoes={
                    chave: CombinacaoPernoiteV2(
                        grupo_pg=3,
                        linhas=linhas,
                        subtotal=subtotal,
                        dias=dias,
                        diarias=diarias,
                    )
                },
            )
        },
        totais={
            chave: TotalCombinacaoV2(
                total=subtotal,
                dias=dias,
                diarias=diarias,
                acrescimo_missao=Decimal(0),
            )
        },
    )


def test_parcelas_com_ref_diferente_nao_se_fundem():
    """Mesmo tipo e mesmo valor, `ref` diferente (vigência nova com o mesmo
    valor): parcelas separadas. Mesma `ref` em seguida: uma só."""
    linhas = [
        _linha_diaria(D0, 1),
        _linha_diaria(D1, 2),
        _linha_diaria(D2, 2),
    ]
    cache = _cache(linhas, D0, D3)
    avaliacao = AvaliacaoCusto(cache, 'ok', {'2s|c': 'ok'})

    resumo = resumo_custos_missao(
        avaliacao,
        [_uf(1, '2s', 'c')],
        [_pnt_schema(1, D0, D3)],
        congelada=False,
    )

    (pernoite,) = resumo.pernoites
    (comb,) = pernoite.combinacoes
    assert [
        (
            p.tipo,
            p.qtd,
            p.valor_unit,
            p.total,
            p.data_ini,
            p.data_fim,
            p.ref.id,
        )
        for p in comb.parcelas
    ] == [
        ('diaria', 1, 425.0, 425.0, D0, D0, 1),
        ('diaria', 2, 425.0, 850.0, D1, D2, 2),
    ]
    assert resumo.total == 1275.0


def test_combinacao_ausente_com_situacao_geral_ok_e_invalido():
    """Mesmo com a avaliação geral `ok`, uma combinação atual fora de
    `totais` derruba o resumo inteiro para `estrutura_invalida`."""
    cache = _cache([_linha_diaria(D0, 1)], D0, D1)
    avaliacao = AvaliacaoCusto(cache, 'ok', {'2s|c': 'ok'})

    resumo = resumo_custos_missao(
        avaliacao,
        [_uf(1, '2s', 'c'), _uf(2, 'cb', 'd')],
        [_pnt_schema(1, D0, D1)],
        congelada=True,
    )

    assert resumo.situacao == 'estrutura_invalida'
    assert resumo.total is None
    assert resumo.por_situacao == resumo.militares == resumo.pernoites == []
    # Metadados do cache seguem visíveis.
    assert resumo.congelada is True
    assert resumo.versao_formula == 2


def test_entrada_quebrada_vira_estrutura_invalida():
    """Cache que escapou da validação (pernoite sem a combinação que está
    nos totais): a montagem não levanta, sai `estrutura_invalida` vazio."""
    cache = _cache([_linha_diaria(D0, 1)], D0, D1)
    pernoite = cache.pernoites['1'].model_copy(update={'combinacoes': {}})
    quebrado = cache.model_copy(update={'pernoites': {'1': pernoite}})
    avaliacao = AvaliacaoCusto(quebrado, 'ok', {'2s|c': 'ok'})

    resumo = resumo_custos_missao(
        avaliacao,
        [_uf(1, '2s', 'c')],
        [_pnt_schema(1, D0, D1)],
        congelada=False,
        missao_id=1,
    )

    assert resumo.situacao == 'estrutura_invalida'
    assert resumo.total is None
    assert resumo.por_situacao == resumo.militares == resumo.pernoites == []


def test_falha_de_atributo_tambem_nao_levanta():
    """Qualquer exceção, não só as de dado (KeyError, ValueError...): um
    AttributeError na montagem também vira `estrutura_invalida`."""
    cache = _cache([_linha_diaria(D0, 1)], D0, D1)
    # Cache sem `_meta` utilizável: `cache.meta.origem` não existe.
    quebrado = cache.model_copy(update={'meta': None})
    avaliacao = AvaliacaoCusto(quebrado, 'ok', {'2s|c': 'ok'})

    resumo = resumo_custos_missao(
        avaliacao,
        [_uf(1, '2s', 'c')],
        [_pnt_schema(1, D0, D1)],
        congelada=False,
    )

    assert resumo.situacao == 'estrutura_invalida'
    assert resumo.total is None
    assert resumo.por_situacao == resumo.militares == resumo.pernoites == []
