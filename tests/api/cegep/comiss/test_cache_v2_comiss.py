"""Cache do comissionamento em v2: retrato no fechamento, checagem completa
e regras de comissionamento fechado (Tarefa 8)."""

import asyncio
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.custos import CustoHistorico
from fcontrol_api.models.cegep.diarias import DiariaValor
from fcontrol_api.models.shared.users import User
from fcontrol_api.routers.cegep import comiss as comiss_router
from fcontrol_api.routers.cegep.comiss import (
    create_cmto,
    delete_cmto,
    update_cmto,
)
from fcontrol_api.routers.cegep.missao import delete_fragmis
from fcontrol_api.schemas.cegep.comiss import ComissSchema
from fcontrol_api.services.comis import (
    CAMPOS_FINANCEIROS_COMISS,
    bloquear_comissionamentos,
    recalcular_cache_de,
)
from fcontrol_api.services.custos.congelamento import missoes_congeladas
from fcontrol_api.services.custos.formato import CacheComissV2
from fcontrol_api.services.custos.historico import totais_resumo
from fcontrol_api.services.missao import (
    NAMESPACE_LOCK_MILITAR,
    NAMESPACE_LOCK_MISSAO,
    avaliar_missao,
    bloquear_militares,
    bloquear_missoes,
)
from tests.api.cegep.comiss.test_commission_regressions import (
    COMISS,
    auth,
    cleanup_committed,
    commission,
    mission,
    reload_mission,
    wait_for_database_lock,
)
from tests.concorrencia import encerrar
from tests.factories import ComissFactory, UserFactory

pytestmark = pytest.mark.anyio

LEGADO = {
    'dias_comp': 7,
    'diarias_comp': 6.5,
    'vals_comp': 1234.5,
    'modulo': False,
    'completude': 55.5,
    'missoes_count': 2,
    'updated_at': '2026-01-01T10:00:00',
    'cache_inconsistente': False,
}


def corpo(c, **mudancas):
    body = ComissSchema.model_validate(c).model_dump(mode='json')
    body.update(mudancas)
    return body


def para_v1(custos: dict) -> dict:
    """Reescreve o cache v2 de uma missão no formato v1 (sem `_meta`)."""
    v1: dict = {'totais_pg_sit': {}, 'total_dias': 0, 'total_diarias': 0}
    for pid, pnt in custos['pernoites'].items():
        bloco = {'grupo_cid': pnt['grupo_cid'], 'ac_desloc': 0, 'dias': 0}
        for chave, comb in pnt['combinacoes'].items():
            pg, sit = chave.split('|')
            bloco[f'pg_{pg}_sit_{sit}'] = {
                'grupo_pg': comb['grupo_pg'],
                'subtotal': float(comb['subtotal']),
                'dias': comb['dias'],
                'diarias': float(comb['diarias']),
                'vals': [{'valor': float(comb['subtotal']), 'qtd': 1}],
            }
            bloco['dias'] = comb['dias']
        v1[f'pernoite_{pid}'] = bloco
    for chave, total in custos['totais'].items():
        pg, sit = chave.split('|')
        v1['totais_pg_sit'][f'pg_{pg}_sit_{sit}'] = {
            'total_valor': float(total['total']),
            'dias': total['dias'],
            'diarias': float(total['diarias']),
        }
        v1['total_dias'] = total['dias']
        v1['total_diarias'] = float(total['diarias'])
    return v1


def adulterar_linha(custos: dict, chave='cp|c', soma=Decimal('10.00')) -> dict:
    """Soma `soma` (R$ 10 por padrão) a uma linha de diária mantendo as
    somas coerentes."""
    dez = soma
    c = deepcopy(custos)
    pnt = next(iter(c['pernoites'].values()))
    comb = pnt['combinacoes'][chave]
    linha = next(x for x in comb['linhas'] if x['tipo'] == 'diaria')
    for campo in ('base', 'valor'):
        linha[campo] = str(Decimal(linha[campo]) + dez)
    comb['subtotal'] = str(Decimal(comb['subtotal']) + dez)
    total = c['totais'][chave]
    total['total'] = str(Decimal(total['total']) + dez)
    return c


# ============================================================
# Cache v2
# ============================================================


async def test_cache_calc_v2_com_contribuicoes(session, users):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, dias_cumprir=2)

    cache = await recalcular_cache_de(c, session)

    validado = CacheComissV2.model_validate(c.cache_calc)
    assert cache == c.cache_calc
    assert validado.versao_formula == 2
    assert validado.calculado_em.tzinfo is not None
    assert validado.missoes_count == 1
    assert validado.cache_inconsistente is False
    (contrib,) = validado.contribuicoes
    assert contrib.missao_id == m.id
    assert contrib.dias == validado.dias_comp == 2
    assert contrib.valor == validado.vals_comp
    assert Decimal(m.custos['totais']['cp|c']['total']) == contrib.valor
    assert validado.completude == 100


async def test_cache_calc_v2_grava_dinheiro_e_diarias_em_texto(session, users):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, dias_cumprir=2)

    await recalcular_cache_de(c, session)

    bruto = c.cache_calc
    total = m.custos['totais']['cp|c']
    assert bruto['vals_comp'] == total['total']
    assert bruto['diarias_comp'] == total['diarias']
    (contrib,) = bruto['contribuicoes']
    assert contrib['valor'] == total['total']
    assert contrib['diarias'] == total['diarias']
    assert isinstance(bruto['dias_comp'], int)
    assert isinstance(bruto['missoes_count'], int)
    assert isinstance(contrib['dias'], int)
    assert isinstance(bruto['completude'], float)
    assert bruto['modulo'] is False
    assert bruto['cache_inconsistente'] is False


async def test_agregado_soma_em_decimal_sem_passar_por_float(session, users):
    """Valor além da precisão do float (17 dígitos) chega ao agregado sem
    perder centavo."""
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    grande = Decimal('9007199254740993.01')
    m.custos = adulterar_linha(m.custos, soma=grande)
    esperado = Decimal(m.custos['totais']['cp|c']['total'])
    assert Decimal(str(float(esperado))) != esperado  # o float perderia
    c = await commission(session, u, dias_cumprir=2)

    cache = await recalcular_cache_de(c, session)

    assert cache['vals_comp'] == str(esperado)
    (contrib,) = cache['contribuicoes']
    assert contrib['valor'] == str(esperado)


async def test_cache_calc_v2_marca_inconsistente_sem_zerar(session, users):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    m.acrec_desloc = True  # hash diverge: dados_alterados
    c = await commission(session, u, dias_cumprir=2)

    await recalcular_cache_de(c, session)

    validado = CacheComissV2.model_validate(c.cache_calc)
    assert validado.cache_inconsistente is True
    assert validado.dias_comp == 2  # os valores gravados continuam visíveis


async def test_fechado_sem_forcar_devolve_o_cache_atual(session, users):
    u, _ = users
    await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, status='fechado')
    c.cache_calc = deepcopy(LEGADO)
    await session.flush()

    atual = await recalcular_cache_de(c, session)
    assert atual == LEGADO
    assert c.cache_calc == LEGADO

    forcado = await recalcular_cache_de(c, session, forcar=True)
    assert forcado['missoes_count'] == 1
    CacheComissV2.model_validate(c.cache_calc)


# ============================================================
# Fechado: documentos sim, financeiro não
# ============================================================


async def test_fechado_nao_recalcula_em_put_de_documento(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    # Missão com um dia legado fictício: recalcular ou revalidar falharia.
    m.custos = {'_input_hash': 'x', 'pernoite_999': {'dias': 99}}
    c = await commission(session, u, status='fechado', dias_cumprir=2)
    c.cache_calc = deepcopy(LEGADO)
    await session.flush()

    r = await client.put(
        f'/cegep/comiss/{c.id}',
        json=corpo(c, doc_aut='NOVO DOC'),
        headers=auth(token),
    )

    assert r.status_code == 200, r.text
    await session.refresh(c)
    assert c.doc_aut == 'NOVO DOC'
    assert c.cache_calc == LEGADO
    assert c.status == 'fechado'


@pytest.mark.parametrize(
    ('mudanca', 'rotulo'),
    [
        ({'dias_cumprir': 9}, 'dias a cumprir'),
        ({'valor_aj_ab': 123.45}, 'valor da ajuda (abertura)'),
        ({'valor_aj_fc': 321.0}, 'valor da ajuda (fechamento)'),
        ({'qtd_aj_ab': 1.0}, 'quantidade de ajudas (abertura)'),
        ({'qtd_aj_fc': 2.0}, 'quantidade de ajudas (fechamento)'),
        ({'data_ab': '2026-09-25'}, 'data de abertura'),
        ({'data_fc': '2026-11-02'}, 'data de fechamento'),
    ],
)
async def test_fechado_put_financeiro_409(
    client, session, users, token, mudanca, rotulo
):
    u, _ = users
    await mission(session, [(u, 'cp', 'c')])
    c = await commission(
        session,
        u,
        status='fechado',
        dias_cumprir=2,
        qtd_aj_ab=2.0,
        qtd_aj_fc=1.0,
    )
    c.cache_calc = deepcopy(LEGADO)
    await session.flush()

    r = await client.put(
        f'/cegep/comiss/{c.id}',
        json=corpo(c, **mudanca),
        headers=auth(token),
    )

    assert r.status_code == 409, r.text
    assert 'Comissionamento fechado: reabra para alterar' in r.text
    assert rotulo in r.text
    await session.refresh(c)
    assert c.cache_calc == LEGADO


def test_campos_financeiros_declarados():
    assert CAMPOS_FINANCEIROS_COMISS == (
        'data_ab',
        'data_fc',
        'dias_cumprir',
        'valor_aj_ab',
        'valor_aj_fc',
        'qtd_aj_ab',
        'qtd_aj_fc',
    )


async def test_reabrir_recalcula(client, session, users, token):
    u, _ = users
    await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, status='fechado', dias_cumprir=2)
    c.cache_calc = deepcopy(LEGADO)
    await session.flush()

    r = await client.put(
        f'/cegep/comiss/{c.id}',
        json=corpo(c, status='aberto'),
        headers=auth(token),
    )

    assert r.status_code == 200, r.text
    await session.refresh(c)
    assert c.status == 'aberto'
    validado = CacheComissV2.model_validate(c.cache_calc)
    assert validado.missoes_count == 1
    assert validado.dias_comp == 2


# ============================================================
# Fechamento: retrato e checagem completa
# ============================================================


async def test_fechamento_grava_retrato_e_congela_a_missao(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, dias_cumprir=2)

    r = await client.put(
        f'/cegep/comiss/{c.id}',
        json=corpo(c, status='fechado', data_fc=m.regres.date().isoformat()),
        headers=auth(token),
    )

    assert r.status_code == 200, r.text
    await session.refresh(c)
    validado = CacheComissV2.model_validate(c.cache_calc)
    assert validado.cache_inconsistente is False
    assert validado.completude == 100
    assert await missoes_congeladas([m.id], session) == {m.id: [c.id]}


async def test_fechamento_divergencia_nomeia_missao(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    m.custos = adulterar_linha(m.custos)
    await session.flush()
    c = await commission(session, u, dias_cumprir=2)

    r = await client.put(
        f'/cegep/comiss/{c.id}',
        json=corpo(c, status='fechado', data_fc=m.regres.date().isoformat()),
        headers=auth(token),
    )

    assert r.status_code == 400, r.text
    detalhe = r.json()['message']
    prefixo = f'- Missão {m.tipo_doc} {m.n_doc} (10/10/2026): '
    assert prefixo in detalhe
    # A combinação e o pernoite vêm da própria mensagem de comparação.
    assert f'pernoite {m.pernoites[0].id}, cp|c: linha 10/10/2026' in detalhe
    assert 'linha 10/10/2026 diverge' in detalhe
    assert '10/10/2026), cp|c:' not in detalhe


async def test_fechamento_sem_diaria_vigente_400(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, dias_cumprir=2)
    # O cache gravado continua `ok`, mas o cálculo do zero não acha diária.
    await session.execute(delete(DiariaValor))

    r = await client.put(
        f'/cegep/comiss/{c.id}',
        json=corpo(c, status='fechado', data_fc=m.regres.date().isoformat()),
        headers=auth(token),
    )

    assert r.status_code == 400, r.text
    detalhe = r.json()['message']
    assert f'- Missão {m.tipo_doc} {m.n_doc} (10/10/2026): ' in detalhe
    assert 'Não há diária vigente' in detalhe


async def test_fechamento_bloqueia_custo_fora_de_ok(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    m.acrec_desloc = True
    c = await commission(session, u, dias_cumprir=2)

    r = await client.put(
        f'/cegep/comiss/{c.id}',
        json=corpo(c, status='fechado', data_fc=m.regres.date().isoformat()),
        headers=auth(token),
    )

    assert r.status_code == 400, r.text
    detalhe = r.json()['message']
    assert (
        f'- Missão {m.tipo_doc} {m.n_doc} (10/10/2026): '
        'custo dados_alterados' in detalhe
    )
    assert 'Há missões com custos inconsistentes' not in detalhe


async def test_fechamento_bloqueia_missao_viva_em_formato_legado(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    m.custos = para_v1(m.custos)
    c = await commission(session, u, dias_cumprir=2)

    r = await client.put(
        f'/cegep/comiss/{c.id}',
        json=corpo(c, status='fechado', data_fc=m.regres.date().isoformat()),
        headers=auth(token),
    )

    assert r.status_code == 400, r.text
    assert 'custo formula_anterior' in r.json()['message']


async def test_fechamento_aceita_missao_congelada_por_outro(
    client, session, users, token
):
    u, other = users
    m = await mission(session, [(u, 'cp', 'c'), (other, 'cb', 'c')])
    m.custos = para_v1(m.custos)  # cache legado, de antes da fórmula v2
    a = await commission(session, u, status='fechado', dias_cumprir=2)
    a.cache_calc = deepcopy(LEGADO)
    b = await commission(session, other, dias_cumprir=2)
    await session.flush()

    r = await client.put(
        f'/cegep/comiss/{b.id}',
        json=corpo(b, status='fechado', data_fc=m.regres.date().isoformat()),
        headers=auth(token),
    )

    assert r.status_code == 200, r.text
    await session.refresh(b)
    validado = CacheComissV2.model_validate(b.cache_calc)
    assert validado.cache_inconsistente is False
    assert validado.missoes_count == 1
    assert validado.dias_comp == 2
    # O fechado de A não foi tocado.
    await session.refresh(a)
    assert a.cache_calc == LEGADO


async def test_fechamento_missao_congelada_por_outro_precisa_de_ok(
    client, session, users, token
):
    u, other = users
    m = await mission(session, [(u, 'cp', 'c'), (other, 'cb', 'c')])
    m.acrec_desloc = True  # dados_alterados
    await commission(session, u, status='fechado', dias_cumprir=2)
    b = await commission(session, other, dias_cumprir=2)

    r = await client.put(
        f'/cegep/comiss/{b.id}',
        json=corpo(b, status='fechado', data_fc=m.regres.date().isoformat()),
        headers=auth(token),
    )

    assert r.status_code == 400, r.text
    assert 'custo dados_alterados' in r.json()['message']


async def test_create_fechado_valida_o_fechamento(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    m.custos = adulterar_linha(m.custos)
    await session.flush()
    draft = ComissFactory(
        user_id=u.id,
        status='fechado',
        dias_cumprir=2,
        data_ab=datetime(2026, 10, 1).date(),
        data_fc=m.regres.date(),
    )
    body = ComissSchema.model_validate(draft).model_dump(mode='json')
    body.pop('id')

    r = await client.post('/cegep/comiss/', json=body, headers=auth(token))

    assert r.status_code == 400, r.text
    assert 'linha 10/10/2026 diverge' in r.json()['message']


# ============================================================
# Leitura
# ============================================================


async def test_listagem_marca_cache_calc_legado(client, session, users, token):
    u, other = users
    await mission(session, [(u, 'cp', 'c')])
    legado = await commission(session, u, dias_cumprir=2)
    legado.cache_calc = deepcopy(LEGADO)
    novo = await commission(session, other, dias_cumprir=2)
    await recalcular_cache_de(novo, session)
    await session.flush()

    for rota in ('/cegep/comiss/', '/cegep/comiss/summary?ano=2026'):
        r = await client.get(rota, headers=auth(token))
        dados = r.json()['data']
        itens = dados if isinstance(dados, list) else dados['comissionamentos']
        por_id = {i['id']: i for i in itens}
        assert por_id[legado.id]['cache_inconsistente'] is True, rota
        assert por_id[novo.id]['cache_inconsistente'] is False, rota
    r = await client.get(f'/cegep/comiss/{legado.id}', headers=auth(token))
    assert r.json()['data']['cache_inconsistente'] is True


async def test_listagem_e_detalhe_devolvem_numeros_apesar_do_texto(
    client, session, users, token
):
    """O contrato da API não muda: o texto decimal do `cache_calc` sai como
    número na listagem e no detalhe."""
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, dias_cumprir=2)
    await recalcular_cache_de(c, session)
    total = m.custos['totais']['cp|c']
    assert isinstance(c.cache_calc['vals_comp'], str)

    r = await client.get('/cegep/comiss/', headers=auth(token))
    (lista,) = [i for i in r.json()['data'] if i['id'] == c.id]
    r = await client.get(f'/cegep/comiss/{c.id}', headers=auth(token))
    detalhe = r.json()['data']

    for item in (lista, detalhe):
        assert item['vals_comp'] == float(total['total'])
        assert item['diarias_comp'] == float(total['diarias'])
        assert item['dias_comp'] == total['dias']
        assert not isinstance(item['vals_comp'], str)
        assert not isinstance(item['diarias_comp'], str)
        assert item['cache_inconsistente'] is False


async def test_agregado_com_float_fica_inconsistente_ate_o_script(
    client, session, users, token
):
    u, _ = users
    await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, dias_cumprir=2)
    await recalcular_cache_de(c, session)
    c.cache_calc = {
        **c.cache_calc,
        'vals_comp': float(c.cache_calc['vals_comp']),
    }
    await session.flush()

    r = await client.get(f'/cegep/comiss/{c.id}', headers=auth(token))

    assert r.json()['data']['cache_inconsistente'] is True


def cache_malformado(base: dict, caso: str):
    """Quatro formas de `cache_calc` que o JSONB aceita e o formato v2
    recusa; só a primeira é um dict com campo ruim."""
    return {
        'texto': {**base, 'vals_comp': 'abc'},
        'nulo': {**base, 'vals_comp': None},
        'lista': [1],
        'gigante': {**base, 'vals_comp': '1E+30'},
    }[caso]


CASOS_MALFORMADOS = ['texto', 'nulo', 'lista', 'gigante']


@pytest.mark.parametrize('caso', CASOS_MALFORMADOS)
async def test_cache_calc_malformado_devolve_zeros_inconsistentes(
    client, session, users, token, caso
):
    """Agregado que não valida não derruba a leitura: zeros e a flag, sem
    ler os campos."""
    u, _ = users
    await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, dias_cumprir=2)
    base = await recalcular_cache_de(c, session)
    c.cache_calc = cache_malformado(deepcopy(base), caso)
    await session.flush()

    lista = await client.get('/cegep/comiss/', headers=auth(token))
    resumo = await client.get(
        '/cegep/comiss/summary?ano=2026', headers=auth(token)
    )
    detalhe = await client.get(f'/cegep/comiss/{c.id}', headers=auth(token))

    assert lista.status_code == 200, lista.text
    assert resumo.status_code == 200, resumo.text
    assert detalhe.status_code == 200, detalhe.text
    (item,) = [i for i in lista.json()['data'] if i['id'] == c.id]
    dados = detalhe.json()['data']
    for visto in (item, dados):
        assert visto['cache_inconsistente'] is True
        assert visto['vals_comp'] == 0
        assert visto['diarias_comp'] == 0
        assert visto['dias_comp'] == 0
        assert visto['modulo'] is False
        assert visto['completude'] == 0
    (do_resumo,) = [
        i for i in resumo.json()['data']['comissionamentos'] if i['id'] == c.id
    ]
    assert do_resumo['cache_inconsistente'] is True


async def test_agregado_legado_v1_mostra_os_valores_antigos_com_a_flag(
    client, session, users, token
):
    """Até o script de deploy, todo agregado está no formato v1 (números
    JSON): a tela mostra os valores antigos, sinalizados como
    inconsistentes, e a ordenação SQL os lê pelo valor."""
    u, other = users
    legado = await commission(session, u, dias_cumprir=None)
    legado.cache_calc = deepcopy(LEGADO)
    menor = await commission(session, other, dias_cumprir=None)
    menor.cache_calc = {**deepcopy(LEGADO), 'vals_comp': 999.5}
    await session.commit()

    lista = await client.get('/cegep/comiss/', headers=auth(token))
    resumo = await client.get(
        '/cegep/comiss/summary?ano=2026', headers=auth(token)
    )
    detalhe = await client.get(
        f'/cegep/comiss/{legado.id}', headers=auth(token)
    )

    assert lista.status_code == 200, lista.text
    assert resumo.status_code == 200, resumo.text
    assert detalhe.status_code == 200, detalhe.text
    (item,) = [i for i in lista.json()['data'] if i['id'] == legado.id]
    for visto in (item, detalhe.json()['data']):
        assert visto['cache_inconsistente'] is True
        assert visto['vals_comp'] == 1234.5
        assert visto['diarias_comp'] == 6.5
        assert visto['dias_comp'] == 7
        assert visto['completude'] == 55.5
        assert visto['modulo'] is False
    (do_resumo,) = [
        i
        for i in resumo.json()['data']['comissionamentos']
        if i['id'] == legado.id
    ]
    assert do_resumo['cache_inconsistente'] is True
    assert do_resumo['completude'] == 55.5

    ordenada = await client.get(
        '/cegep/comiss/',
        params={'order_by': 'computado', 'direction': 'asc'},
        headers=auth(token),
    )
    ids = [i['id'] for i in ordenada.json()['data']]
    assert ids == [menor.id, legado.id]


@pytest.mark.parametrize(
    ('campo', 'valor'),
    [
        ('dias_comp', None),
        ('diarias_comp', 'abc'),
        ('completude', 'NaN'),
        ('missoes_count', 1.5),
        ('modulo', 'sim'),
        ('vals_comp', 1e30),
    ],
)
async def test_agregado_legado_com_campo_ilegivel_vira_zeros(
    client, session, users, token, campo, valor
):
    u, _ = users
    c = await commission(session, u, dias_cumprir=2)
    c.cache_calc = {**deepcopy(LEGADO), campo: valor}
    await session.commit()

    lista = await client.get('/cegep/comiss/', headers=auth(token))
    detalhe = await client.get(f'/cegep/comiss/{c.id}', headers=auth(token))

    assert lista.status_code == 200, lista.text
    assert detalhe.status_code == 200, detalhe.text
    (item,) = [i for i in lista.json()['data'] if i['id'] == c.id]
    for visto in (item, detalhe.json()['data']):
        assert visto['cache_inconsistente'] is True
        assert visto['vals_comp'] == 0
        assert visto['dias_comp'] == 0
        assert visto['completude'] == 0


@pytest.mark.parametrize('caso', CASOS_MALFORMADOS)
@pytest.mark.parametrize(
    'order_by', ['completude', 'modulo', 'computado', 'restante']
)
async def test_cache_calc_malformado_nao_derruba_a_ordenacao(
    client, session, users, token, caso, order_by
):
    u, other = users
    c = await commission(session, u, dias_cumprir=2)
    base = await recalcular_cache_de(c, session)
    c.cache_calc = cache_malformado(deepcopy(base), caso)
    d = await commission(session, other, dias_cumprir=2)
    await recalcular_cache_de(d, session)
    await session.commit()

    r = await client.get(
        '/cegep/comiss/',
        params={'order_by': order_by, 'modulo': 'nao'},
        headers=auth(token),
    )

    assert r.status_code == 200, r.text


@pytest.mark.parametrize('campo', ['vals_comp', 'completude', 'dias_comp'])
async def test_ordenacao_ignora_texto_nao_numerico_no_cache(
    client, session, users, token, campo
):
    u, _ = users
    c = await commission(session, u, dias_cumprir=2)
    c.cache_calc = {campo: 'abc', 'modulo': 'abc'}
    await session.commit()

    for order_by in ('completude', 'computado', 'restante'):
        r = await client.get(
            '/cegep/comiss/',
            params={'order_by': order_by},
            headers=auth(token),
        )
        assert r.status_code == 200, (order_by, r.text)
    r = await client.get(
        '/cegep/comiss/', params={'modulo': 'sim'}, headers=auth(token)
    )
    assert r.status_code == 200, r.text


async def test_detalhe_traz_situacao_do_custo_por_missao(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    c = await commission(session, u, dias_cumprir=2)
    await recalcular_cache_de(c, session)

    r = await client.get(f'/cegep/comiss/{c.id}', headers=auth(token))
    data = r.json()['data']
    assert data['cache_inconsistente'] is False
    (mis,) = data['missoes']
    assert mis['situacao_custo'] == 'ok'
    assert mis['valor_total'] == float(m.custos['totais']['cp|c']['total'])

    m.acrec_desloc = True
    r = await client.get(f'/cegep/comiss/{c.id}', headers=auth(token))
    data = r.json()['data']
    assert data['missoes'][0]['situacao_custo'] == 'dados_alterados'
    assert data['cache_inconsistente'] is True


async def test_detalhe_de_fechado_le_missao_legada_como_ok(
    client, session, users, token
):
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    m.custos = para_v1(m.custos)
    c = await commission(session, u, status='fechado', dias_cumprir=2)
    await recalcular_cache_de(c, session, forcar=True)

    r = await client.get(f'/cegep/comiss/{c.id}', headers=auth(token))

    data = r.json()['data']
    assert data['missoes'][0]['situacao_custo'] == 'ok'
    assert data['cache_inconsistente'] is False


# ============================================================
# Exclusão: CC-2 e E8
# ============================================================


@pytest.mark.parametrize('com_missoes', [False, True])
async def test_cc2_delete_concorrente_404(session, com_missoes):
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        c = await commission(setup, user)
        m = await mission(setup, [(user, 'cp', 'c')]) if com_missoes else None
        uid, cid = user.id, c.id
        mid = m.id if m else None
        await setup.commit()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine) as observer,
        ):
            ua = await a.get(User, uid)
            ub = await b.get(User, uid)
            if com_missoes:
                await bloquear_missoes([mid], a)
                recurso = {'advisory': (NAMESPACE_LOCK_MISSAO, mid)}
            else:
                await bloquear_comissionamentos([cid], a)
                recurso = {'tabela': COMISS}
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))
            tasks = []
            try:
                tasks.append(
                    task := asyncio.create_task(
                        delete_cmto(cid, b, '11gt', ub, True)
                    )
                )
                try:
                    await wait_for_database_lock(
                        observer, pid, task, holder, **recurso
                    )
                finally:
                    await delete_cmto(cid, a, '11gt', ua, True)
                with pytest.raises(HTTPException) as raised:
                    await task
            finally:
                await encerrar(tasks)
            assert raised.value.status_code == 404
            await b.rollback()
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


async def test_delete_409_quando_muda_combinacao_de_missao_congelada(
    client, session, users, token
):
    u, other = users
    m = await mission(session, [(u, 'cb', 'c'), (other, 'cp', 'c')])
    mid, antes = m.id, deepcopy(m.custos)
    a = await commission(session, u)
    b = await commission(session, other, status='fechado')
    b.cache_calc = deepcopy(LEGADO)
    await session.flush()
    historico_antes = await session.scalar(
        select(func.count()).select_from(CustoHistorico)
    )
    session.expire(m, ['users'])

    r = await client.delete(
        f'/cegep/comiss/{a.id}?confirm=true', headers=auth(token)
    )

    assert r.status_code == 409, r.text
    assert r.json()['message'] == (
        f'Missão {m.tipo_doc} {m.n_doc} vinculada ao comissionamento '
        f'fechado ({b.id}); reabra-o para excluir este comissionamento.'
    )
    assert await session.get(Comissionamento, a.id) is not None
    m = await reload_mission(session, mid)
    assert sorted((uf.user_id, uf.sit) for uf in m.users) == sorted([
        (u.id, 'c'),
        (other.id, 'c'),
    ])
    assert m.custos == antes
    assert await session.scalar(
        select(func.count()).select_from(CustoHistorico)
    ) == (historico_antes)
    await session.refresh(b)
    assert b.cache_calc == LEGADO


async def test_delete_409_lista_todas_as_missoes_congeladas(
    client, session, users, token
):
    """Cada missão congelada por outro fechado vira uma linha do `detail`,
    e a exclusão recusada não apaga nada."""
    u, other = users
    uid, oid = u.id, other.id
    participantes = [(u, 'cb', 'c'), (other, 'cp', 'c')]
    m1 = await mission(session, participantes)
    m2 = await mission(session, participantes, ini=date(2026, 10, 20))
    antes = {m1.id: deepcopy(m1.custos), m2.id: deepcopy(m2.custos)}
    a = await commission(session, u)
    b = await commission(session, other, status='fechado')
    b.cache_calc = deepcopy(LEGADO)
    await session.flush()
    aid, bid = a.id, b.id
    esperado = sorted(
        f'Missão {m.tipo_doc} {m.n_doc} vinculada ao comissionamento '
        f'fechado ({bid}); reabra-o para excluir este comissionamento.'
        for m in (m1, m2)
    )
    historico_antes = await session.scalar(
        select(func.count()).select_from(CustoHistorico)
    )
    session.expire_all()

    r = await client.delete(
        f'/cegep/comiss/{aid}?confirm=true', headers=auth(token)
    )

    assert r.status_code == 409, r.text
    linhas = r.json()['message'].split('\n')
    assert len(linhas) == 2
    assert sorted(linhas) == esperado
    assert await session.get(Comissionamento, aid) is not None
    for mid, custos in antes.items():
        m = await reload_mission(session, mid)
        assert sorted((uf.user_id, uf.sit) for uf in m.users) == sorted([
            (uid, 'c'),
            (oid, 'c'),
        ])
        assert m.custos == custos
    assert await session.scalar(
        select(func.count()).select_from(CustoHistorico)
    ) == (historico_antes)


async def test_delete_cascata_registra_historico_da_missao_orfa(
    client, session, users, token
):
    """A missão que fica sem participante some com o custo: o histórico
    registra a queda, com o usuário da requisição."""
    u, _ = users
    m = await mission(session, [(u, 'cp', 'c')])
    mid, antes = m.id, deepcopy(m.custos)
    c = await commission(session, u)
    session.expire(m, ['users'])

    r = await client.delete(
        f'/cegep/comiss/{c.id}?confirm=true', headers=auth(token)
    )

    assert r.status_code == 200, r.text
    assert await reload_mission(session, mid) is None
    (linha,) = (
        await session.scalars(
            select(CustoHistorico).where(CustoHistorico.missao_id == mid)
        )
    ).all()
    assert linha.origem == 'exclusao_comiss'
    assert linha.user_id == u.id
    assert linha.versao_antes == 2
    assert linha.totais_antes == totais_resumo(antes)[1]
    assert linha.versao_depois == 0
    assert linha.totais_depois == {}


async def test_delete_combinacao_compartilhada_nao_recalcula_congelada(
    client, session, users, token
):
    u, other = users
    m = await mission(session, [(u, 'cp', 'c'), (other, 'cp', 'c')])
    mid, antes = m.id, deepcopy(m.custos)
    a = await commission(session, u)
    b = await commission(session, other, status='fechado')
    b.cache_calc = deepcopy(LEGADO)
    await session.flush()
    historico_antes = await session.scalar(
        select(func.count()).select_from(CustoHistorico)
    )
    session.expire(m, ['users'])

    r = await client.delete(
        f'/cegep/comiss/{a.id}?confirm=true', headers=auth(token)
    )

    assert r.status_code == 200, r.text
    m = await reload_mission(session, mid)
    assert [(uf.user_id, uf.sit) for uf in m.users] == [(other.id, 'c')]
    assert m.custos == antes  # não foi recalculada
    assert (await avaliar_missao(m, session)).situacao == 'ok'
    assert await session.scalar(
        select(func.count()).select_from(CustoHistorico)
    ) == (historico_antes)
    await session.refresh(b)
    assert b.cache_calc == LEGADO


async def test_delete_previa_antecipa_409_de_missao_congelada(
    client, session, users, token
):
    u, other = users
    m = await mission(session, [(u, 'cb', 'c'), (other, 'cp', 'c')])
    a = await commission(session, u)
    b = await commission(session, other, status='fechado')
    b.cache_calc = deepcopy(LEGADO)
    await session.flush()
    aid, bid, mid = a.id, b.id, m.id
    esperado_409 = (
        f'Missão {m.tipo_doc} {m.n_doc} vinculada ao comissionamento '
        f'fechado ({bid}); reabra-o para excluir este comissionamento.'
    )
    session.expire_all()

    r = await client.delete(f'/cegep/comiss/{aid}', headers=auth(token))

    assert r.status_code == 200, r.text
    corpo_r = r.json()
    assert corpo_r['status'] == 'warning'
    assert corpo_r['message'] == (
        'Este comissionamento possui 1 missão(ões) vinculada(s). '
        f'A exclusão será recusada enquanto o(s) comissionamento(s) '
        f'fechado(s) ({bid}) não for(em) reaberto(s).'
    )
    (missao,) = corpo_r['data']['missoes']
    assert missao['id'] == mid
    assert missao['bloqueada_por'] == [bid]
    assert await session.get(Comissionamento, aid) is not None

    r = await client.delete(
        f'/cegep/comiss/{aid}?confirm=true', headers=auth(token)
    )

    assert r.status_code == 409, r.text
    assert r.json()['message'] == esperado_409


async def test_delete_previa_marca_so_as_missoes_que_bloqueiam(
    client, session, users, token
):
    """A prévia concorda com o 409 seguinte: cita as mesmas missões."""
    u, other = users
    exclusiva = await mission(session, [(u, 'cb', 'c'), (other, 'cp', 'c')])
    compartilhada = await mission(
        session,
        [(u, 'cp', 'c'), (other, 'cp', 'c')],
        ini=date(2026, 10, 15),
    )
    livre = await mission(session, [(u, 'cp', 'c')], ini=date(2026, 10, 20))
    a = await commission(session, u)
    b = await commission(session, other, status='fechado')
    b.cache_calc = deepcopy(LEGADO)
    await session.flush()
    aid, bid = a.id, b.id
    ids = (exclusiva.id, compartilhada.id, livre.id)
    # `livre` não é congelada: só as duas primeiras têm o outro como
    # participante.
    esperado_409 = (
        f'Missão {exclusiva.tipo_doc} {exclusiva.n_doc} vinculada ao '
        f'comissionamento fechado ({bid}); reabra-o para excluir este '
        'comissionamento.'
    )
    session.expire_all()

    r = await client.delete(f'/cegep/comiss/{aid}', headers=auth(token))

    assert r.status_code == 200, r.text
    assert r.json()['message'] == (
        'Este comissionamento possui 3 missão(ões) vinculada(s). '
        'A exclusão será recusada enquanto o(s) comissionamento(s) '
        f'fechado(s) ({bid}) não for(em) reaberto(s).'
    )
    marcadas = {
        m['id']: m['bloqueada_por'] for m in r.json()['data']['missoes']
    }
    assert set(marcadas) == set(ids)
    assert marcadas[exclusiva.id] == [bid]
    assert marcadas[compartilhada.id] == []
    assert marcadas[livre.id] == []

    r = await client.delete(
        f'/cegep/comiss/{aid}?confirm=true', headers=auth(token)
    )

    assert r.status_code == 409, r.text
    assert r.json()['message'] == esperado_409
    assert await session.get(Comissionamento, aid) is not None


async def test_delete_previa_dois_fechados_bloqueando_a_mesma_missao(
    client, session, users, token
):
    """Dois fechados congelam a mesma missão: a prévia lista os dois, em
    ordem, e o 409 seguinte devolve a mesma lista."""
    u, other = users
    terceiro = UserFactory()
    session.add(terceiro)
    await session.flush()
    m = await mission(
        session,
        [(u, 'cb', 'c'), (other, 'cp', 'c'), (terceiro, 'cp', 'c')],
    )
    a = await commission(session, u)
    b1 = await commission(session, other, status='fechado')
    b2 = await commission(session, terceiro, status='fechado')
    for b in (b1, b2):
        b.cache_calc = deepcopy(LEGADO)
    await session.flush()
    aid, mid = a.id, m.id
    fechados = sorted([b1.id, b2.id])
    ids = ', '.join(str(c) for c in fechados)
    session.expire_all()

    r = await client.delete(f'/cegep/comiss/{aid}', headers=auth(token))

    assert r.status_code == 200, r.text
    corpo_r = r.json()
    assert corpo_r['status'] == 'warning'
    assert corpo_r['message'] == (
        'Este comissionamento possui 1 missão(ões) vinculada(s). '
        'A exclusão será recusada enquanto o(s) comissionamento(s) '
        f'fechado(s) ({ids}) não for(em) reaberto(s).'
    )
    (missao,) = corpo_r['data']['missoes']
    assert missao['id'] == mid
    assert missao['bloqueada_por'] == fechados

    r = await client.delete(
        f'/cegep/comiss/{aid}?confirm=true', headers=auth(token)
    )

    assert r.status_code == 409, r.text
    m = await reload_mission(session, mid)
    assert r.json()['message'] == (
        f'Missão {m.tipo_doc} {m.n_doc} vinculada ao comissionamento '
        f'fechado ({ids}); reabra-o para excluir este comissionamento.'
    )
    assert await session.get(Comissionamento, aid) is not None


async def test_delete_previa_e_leitura_pura(
    client, session, users, token, monkeypatch
):
    """A prévia não toma lock nem escreve: nenhum `bloquear_*`, o
    comissionamento e os participantes seguem iguais e o histórico de custo
    não ganha linha."""
    u, other = users
    m = await mission(session, [(u, 'cb', 'c'), (other, 'cp', 'c')])
    a = await commission(session, u)
    b = await commission(session, other, status='fechado')
    b.cache_calc = deepcopy(LEGADO)
    await session.flush()
    aid, bid, mid = a.id, b.id, m.id
    participantes = sorted((uf.user_id, uf.sit, uf.p_g) for uf in m.users)
    custos = deepcopy(m.custos)
    historico_antes = await session.scalar(
        select(func.count()).select_from(CustoHistorico)
    )
    session.expire_all()

    chamadas = {'bloquear_missoes': 0, 'bloquear_comissionamentos': 0}

    def espionar(nome, real):
        async def espiao(*args, **kwargs):
            chamadas[nome] += 1
            return await real(*args, **kwargs)

        monkeypatch.setattr(comiss_router, nome, espiao)

    espionar('bloquear_missoes', comiss_router.bloquear_missoes)
    espionar(
        'bloquear_comissionamentos', comiss_router.bloquear_comissionamentos
    )

    r = await client.delete(f'/cegep/comiss/{aid}', headers=auth(token))

    assert r.status_code == 200, r.text
    assert r.json()['data']['missoes'][0]['bloqueada_por'] == [bid]
    assert chamadas == {
        'bloquear_missoes': 0,
        'bloquear_comissionamentos': 0,
    }
    assert await session.get(Comissionamento, aid) is not None
    m = await reload_mission(session, mid)
    assert (
        sorted((uf.user_id, uf.sit, uf.p_g) for uf in m.users) == participantes
    )
    assert m.custos == custos
    assert await session.scalar(
        select(func.count()).select_from(CustoHistorico)
    ) == (historico_antes)

    # Controle: o espião enxerga o caminho confirmado.
    r = await client.delete(
        f'/cegep/comiss/{aid}?confirm=true', headers=auth(token)
    )

    assert r.status_code == 409, r.text
    assert chamadas['bloquear_missoes'] >= 1


async def test_delete_previa_combinacao_compartilhada_nao_bloqueia(
    client, session, users, token
):
    u, other = users
    await mission(session, [(u, 'cp', 'c'), (other, 'cp', 'c')])
    a = await commission(session, u)
    b = await commission(session, other, status='fechado')
    b.cache_calc = deepcopy(LEGADO)
    await session.flush()
    aid = a.id
    session.expire_all()

    r = await client.delete(f'/cegep/comiss/{aid}', headers=auth(token))

    assert r.status_code == 200, r.text
    assert r.json()['status'] == 'warning'
    assert r.json()['message'] == (
        'Este comissionamento possui 1 missão(ões) vinculada(s). '
        'Confirme para prosseguir com a exclusão.'
    )
    assert r.json()['data']['missoes'][0]['bloqueada_por'] == []

    r = await client.delete(
        f'/cegep/comiss/{aid}?confirm=true', headers=auth(token)
    )

    assert r.status_code == 200, r.text
    assert await session.get(Comissionamento, aid) is None


async def test_delete_previa_sem_congelamento_mantem_mensagem(
    client, session, users, token
):
    u, other = users
    m = await mission(session, [(u, 'cb', 'c'), (other, 'cp', 'c')])
    a = await commission(session, u)
    await session.flush()
    aid, mid = a.id, m.id
    session.expire_all()

    r = await client.delete(f'/cegep/comiss/{aid}', headers=auth(token))

    assert r.status_code == 200, r.text
    corpo_r = r.json()
    assert corpo_r['status'] == 'warning'
    assert corpo_r['message'] == (
        'Este comissionamento possui 1 missão(ões) vinculada(s). '
        'Confirme para prosseguir com a exclusão.'
    )
    assert corpo_r['data']['missoes_count'] == 1
    assert corpo_r['data']['missoes'][0]['id'] == mid
    assert corpo_r['data']['missoes'][0]['bloqueada_por'] == []


def espionar_locks(monkeypatch):
    chamadas = {'bloquear_missoes': 0, 'bloquear_comissionamentos': 0}

    def espionar(nome, real):
        async def espiao(*args, **kwargs):
            chamadas[nome] += 1
            return await real(*args, **kwargs)

        monkeypatch.setattr(comiss_router, nome, espiao)

    espionar('bloquear_missoes', comiss_router.bloquear_missoes)
    espionar(
        'bloquear_comissionamentos', comiss_router.bloquear_comissionamentos
    )
    return chamadas


async def test_delete_preview_sem_missoes_nao_exclui_nem_bloqueia(
    client, session, users, token, monkeypatch
):
    u, _ = users
    a = await commission(session, u)
    await session.flush()
    aid = a.id
    session.expire_all()
    chamadas = espionar_locks(monkeypatch)

    r = await client.delete(
        f'/cegep/comiss/{aid}?preview=true', headers=auth(token)
    )

    assert r.status_code == 200, r.text
    corpo_r = r.json()
    assert corpo_r['status'] == 'success'
    assert corpo_r['data'] == {'missoes_count': 0, 'missoes': []}
    assert corpo_r['message'] == (
        'Este comissionamento não possui missões vinculadas.'
    )
    assert chamadas == {'bloquear_missoes': 0, 'bloquear_comissionamentos': 0}
    assert await session.get(Comissionamento, aid) is not None


async def test_delete_preview_com_missoes_igual_a_previa_sem_confirm(
    client, session, users, token, monkeypatch
):
    u, other = users
    await mission(session, [(u, 'cb', 'c'), (other, 'cp', 'c')])
    a = await commission(session, u)
    b = await commission(session, other, status='fechado')
    b.cache_calc = deepcopy(LEGADO)
    await session.flush()
    aid, bid = a.id, b.id
    session.expire_all()
    chamadas = espionar_locks(monkeypatch)

    esperada = await client.delete(f'/cegep/comiss/{aid}', headers=auth(token))
    r = await client.delete(
        f'/cegep/comiss/{aid}?preview=true', headers=auth(token)
    )

    assert r.status_code == esperada.status_code == 200, r.text
    for campo in ('status', 'data', 'message'):
        assert r.json()[campo] == esperada.json()[campo]
    assert r.json()['status'] == 'warning'
    assert r.json()['data']['missoes'][0]['bloqueada_por'] == [bid]
    assert chamadas == {'bloquear_missoes': 0, 'bloquear_comissionamentos': 0}
    assert await session.get(Comissionamento, aid) is not None


async def test_delete_preview_e_confirm_juntos_400(
    client, session, users, token
):
    u, _ = users
    a = await commission(session, u)
    await session.flush()
    aid = a.id
    session.expire_all()

    r = await client.delete(
        f'/cegep/comiss/{aid}?preview=true&confirm=true', headers=auth(token)
    )

    assert r.status_code == 400, r.text
    assert r.json()['message'] == 'Use preview ou confirm, não os dois.'
    assert await session.get(Comissionamento, aid) is not None


async def test_create_fechado_concorrente_com_exclusao_de_missao(session):
    """A exclusão da missão e o `create` fechado em paralelo: o create trava
    a missão antes de ler, então o retrato nunca inclui missão excluída."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        m = await mission(setup, [(user, 'cp', 'c')])
        uid, mid, regres = user.id, m.id, m.regres.date()
        await setup.commit()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine) as observer,
        ):
            ua = await a.get(User, uid)
            ub = await b.get(User, uid)
            draft = ComissFactory(
                user_id=uid,
                status='fechado',
                dias_cumprir=2,
                data_ab=date(2026, 10, 1),
                data_fc=regres,
            )
            body = ComissSchema.model_validate(draft)
            # A segura o lock da missão, como quem está excluindo-a.
            await bloquear_missoes([mid], a)
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))
            tasks = []
            try:
                tasks.append(
                    task := asyncio.create_task(
                        create_cmto(b, ub, '11gt', body)
                    )
                )
                try:
                    await wait_for_database_lock(
                        observer,
                        pid,
                        task,
                        holder,
                        advisory=(NAMESPACE_LOCK_MISSAO, mid),
                    )
                finally:
                    await delete_fragmis(mid, a, ua, '11gt')
                    await a.commit()
                with pytest.raises(HTTPException) as raised:
                    await task
            finally:
                await encerrar(tasks)
            assert raised.value.status_code == 400
            assert 'Não há missões vinculadas' in raised.value.detail
            await b.rollback()
        async with AsyncSession(engine) as check:
            assert not await check.scalar(
                select(Comissionamento.id).where(
                    Comissionamento.user_id == uid
                )
            )
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


async def test_create_fechado_409_se_missao_surge_durante_a_espera(session):
    """O `create` fechado lê as missões do período, trava-as e espera o lock
    do militar; uma missão nova do período confirmada nessa espera não está
    travada: 409, e nada é gravado."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        await mission(setup, [(user, 'cp', 'c')])
        uid = user.id
        await setup.commit()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine, expire_on_commit=False) as nova,
            AsyncSession(engine) as observer,
        ):
            ub = await b.get(User, uid)
            unova = await nova.get(User, uid)
            draft = ComissFactory(
                user_id=uid,
                status='fechado',
                dias_cumprir=2,
                data_ab=date(2026, 10, 1),
                data_fc=date(2026, 10, 31),
            )
            body = ComissSchema.model_validate(draft)
            # A segura o lock do militar: o create lê o conjunto e espera.
            await bloquear_militares([uid], a)
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))
            tasks = []
            try:
                tasks.append(
                    task := asyncio.create_task(
                        create_cmto(b, ub, '11gt', body)
                    )
                )
                try:
                    await wait_for_database_lock(
                        observer,
                        pid,
                        task,
                        holder,
                        advisory=(NAMESPACE_LOCK_MILITAR, uid),
                    )
                    # Missão nova do período, confirmada durante a espera.
                    await mission(
                        nova, [(unova, 'cp', 'c')], ini=date(2026, 10, 20)
                    )
                    await nova.commit()
                finally:
                    await a.rollback()
                with pytest.raises(HTTPException) as raised:
                    await task
            finally:
                await encerrar(tasks)
            assert raised.value.status_code == 409
            assert raised.value.detail == (
                'As missões foram alteradas. Repita o cadastro.'
            )
            await b.rollback()
        async with AsyncSession(engine) as check:
            assert not await check.scalar(
                select(Comissionamento.id).where(
                    Comissionamento.user_id == uid
                )
            )
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])


async def test_fechamento_concorrente_le_a_missao_depois_do_lock(session):
    """Edição de missão e fechamento em paralelo: o fechamento espera o lock
    do comissionamento e só então lê as missões, já com a edição gravada."""
    engine = session.bind.engine
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        user = UserFactory()
        setup.add(user)
        await setup.flush()
        c = await commission(setup, user, dias_cumprir=2)
        m = await mission(setup, [(user, 'cp', 'c')])
        uid, cid, mid = user.id, c.id, m.id
        regres = m.regres.date()
        await setup.commit()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as a,
            AsyncSession(engine, expire_on_commit=False) as b,
            AsyncSession(engine) as observer,
        ):
            ub = await b.get(User, uid)
            body = ComissSchema.model_validate(
                await b.get(Comissionamento, cid)
            )
            body.status, body.data_fc = 'fechado', regres
            await bloquear_comissionamentos([cid], a)
            editada = await reload_mission(a, mid)
            editada.custos = adulterar_linha(editada.custos)
            await a.flush()
            pid = await b.scalar(text('SELECT pg_backend_pid()'))
            holder = await a.scalar(text('SELECT pg_backend_pid()'))
            tasks = []
            try:
                tasks.append(
                    task := asyncio.create_task(
                        update_cmto(cid, b, ub, '11gt', body)
                    )
                )
                try:
                    await wait_for_database_lock(
                        observer, pid, task, holder, tabela=COMISS
                    )
                finally:
                    await a.commit()
                with pytest.raises(HTTPException) as raised:
                    await task
            finally:
                await encerrar(tasks)
            assert raised.value.status_code == 400
            assert 'linha 10/10/2026 diverge' in raised.value.detail
            await b.rollback()
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup_committed(cleanup, [uid])
