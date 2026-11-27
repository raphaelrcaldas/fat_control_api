"""Script de reconciliação do cache de custos (simular, executar, auditar e
restaurar), contra o PostgreSQL efêmero dos testes."""

import asyncio
import errno
import json
import os
import sys
from copy import deepcopy
from datetime import date, datetime, time
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update

from fcontrol_api.models.cegep.comiss import Comissionamento
from fcontrol_api.models.cegep.custos import CustoHistorico
from fcontrol_api.models.cegep.missoes import FragMis, PernoiteFrag, UserFrag
from fcontrol_api.services.custos import carregar_caches_custo
from fcontrol_api.services.custos.formato import CacheComissV2, CacheMissaoV2
from fcontrol_api.services.missao import aplicar_custos_missao
from scripts import reconciliar_custos as rc
from tests.factories import (
    ComissFactory,
    FragMisFactory,
    PernoiteFragFactory,
    UserFactory,
    UserFragFactory,
)

pytestmark = pytest.mark.anyio

INI = date(2026, 10, 10)
FIM = date(2026, 10, 12)
SEM_TARIFA = date(2024, 3, 4)  # a diária mais antiga do seed é de 2025

LEGADO_COMISS = {
    'dias_comp': 2,
    'diarias_comp': 2.0,
    'vals_comp': 100.0,
    'modulo': False,
    'completude': 100.0,
    'missoes_count': 1,
    'updated_at': '2026-01-01T10:00:00',
    'cache_inconsistente': False,
}


def para_v1(custos: dict, ajuste: Decimal = Decimal(0)) -> dict:
    """Reescreve o cache v2 de uma missão no formato v1 (sem `_meta`), com
    `ajuste` somado ao total (o v1 guardava o acréscimo dentro dele)."""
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
            'total_valor': float(Decimal(total['total']) + ajuste),
            'dias': total['dias'],
            'diarias': float(total['diarias']),
        }
        v1['total_dias'] = total['dias']
        v1['total_diarias'] = float(total['diarias'])
    return v1


async def novo_usuario(session):
    usuario = UserFactory()
    session.add(usuario)
    await session.flush()
    return usuario


async def criar_missao(
    session,
    usuarios,
    *,
    ini=INI,
    fim=FIM,
    v1=False,
    ajuste=Decimal(0),
    pernoite=True,
    calcular=True,
    uae='11gt',
):
    """Missão `usuarios=[(user, p_g, sit)]` com o cache v2 de origem
    `edicao` (ou o equivalente v1, com `ajuste` no total). Sem `calcular`,
    o cache fica vazio (para datas sem tarifa)."""
    missao = FragMisFactory(
        afast=datetime.combine(ini, time(8)),
        regres=datetime.combine(fim, time(18)),
        acrec_desloc=False,
        indenizavel=True,
        uae=uae,
    )
    session.add(missao)
    await session.flush()
    pernoites = []
    if pernoite:
        pernoites = [
            PernoiteFragFactory(frag_id=missao.id, data_ini=ini, data_fim=fim)
        ]
    militares = [
        UserFragFactory(frag_id=missao.id, user_id=u.id, p_g=pg, sit=sit)
        for u, pg, sit in usuarios
    ]
    session.add_all([*pernoites, *militares])
    await session.flush()
    if pernoite and calcular:
        aplicar_custos_missao(
            missao, militares, pernoites, await carregar_caches_custo(session)
        )
        if v1:
            missao.custos = para_v1(missao.custos, ajuste)
    await session.flush()
    return missao


async def criar_comiss(session, usuario, *, cache=None, **extra):
    comiss = ComissFactory(
        user_id=usuario.id,
        data_ab=date(2026, 10, 1),
        data_fc=date(2026, 10, 31),
        dias_cumprir=extra.pop('dias_cumprir', 2),
        **extra,
    )
    session.add(comiss)
    await session.flush()
    comiss.cache_calc = deepcopy(LEGADO_COMISS) if cache is None else cache
    await session.flush()
    return comiss


async def custos_de(session, missao_id):
    return await session.scalar(
        select(FragMis.custos)
        .where(FragMis.id == missao_id)
        .execution_options(populate_existing=True)
    )


async def cache_de(session, comiss_id):
    return await session.scalar(
        select(Comissionamento.cache_calc)
        .where(Comissionamento.id == comiss_id)
        .execution_options(populate_existing=True)
    )


async def status_de(session, comiss_id):
    return await session.scalar(
        select(Comissionamento.status)
        .where(Comissionamento.id == comiss_id)
        .execution_options(populate_existing=True)
    )


async def n_historico(session):
    return await session.scalar(select(func.count(CustoHistorico.id)))


async def fotografia(session, missoes, comissionamentos):
    return (
        {m: await custos_de(session, m) for m in missoes},
        {c: await cache_de(session, c) for c in comissionamentos},
    )


async def simular(session):
    """`rc.simular` termina com `rollback`, que expira os objetos da sessão;
    recarrega-os para o teste poder ler os atributos."""
    resultado = await rc.simular(session)
    for objeto in list(session.identity_map.values()):
        await session.refresh(objeto)
    return resultado


def linha(resultado, missao_id, chave):
    (achada,) = [
        r
        for r in resultado['missoes']
        if r['missao_id'] == missao_id and r['chave'] == chave
    ]
    return achada


def meta(custos: dict) -> dict:
    return custos['_meta']


# ============================================================
# simular
# ============================================================


async def test_simular_nao_grava_e_descreve_as_diferencas(session, tmp_path):
    u = await novo_usuario(session)
    viva = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    total_fresco = (await criar_missao(session, [(u, 'cp', 'c')])).custos[
        'totais'
    ]['cp|c']
    fresco = Decimal(total_fresco['total'])
    comiss = await criar_comiss(session, u, status='aberto')
    await session.commit()
    antes = await fotografia(session, [viva.id], [comiss.id])
    historico = await n_historico(session)

    resultado = await simular(session)

    assert await fotografia(session, [viva.id], [comiss.id]) == antes
    assert await n_historico(session) == historico
    achada = linha(resultado, viva.id, 'cp|c')
    assert achada['antes'] == str(fresco + 10)
    assert achada['depois'] == str(fresco)
    assert achada['diferenca'] == '-10.00'
    assert (
        achada['dias_antes'] == achada['dias_depois'] == total_fresco['dias']
    )
    assert achada['diarias_antes'] == total_fresco['diarias']
    assert achada['diarias_depois'] == total_fresco['diarias']
    assert achada['situacao_antes'] == 'formula_anterior'
    assert achada['congelada'] is False
    assert achada['uae'] == '11gt'
    assert achada['tipo_doc'] == viva.tipo_doc
    assert achada['n_doc'] == viva.n_doc
    assert achada['afast'] == viva.afast.isoformat()


def com_dias_v1(custos_v1: dict, dias: int) -> dict:
    """O mesmo cache v1 com outros dias, como o v1 real os guardava: em
    `total_dias`, sem `dias` no bloco do total."""
    totais = deepcopy(custos_v1['totais_pg_sit'])
    for bloco in totais.values():
        bloco.pop('dias', None)
    return {**custos_v1, 'totais_pg_sit': totais, 'total_dias': dias}


async def test_simular_mostra_dias_e_diarias_e_preve_o_historico(session):
    u = await novo_usuario(session)
    v = await novo_usuario(session)
    so_dias = await criar_missao(session, [(u, 'cp', 'c')], v1=True)
    igual = await criar_missao(session, [(v, 'cp', 'c')], v1=True)
    so_dias.custos = com_dias_v1(
        so_dias.custos, so_dias.custos['total_dias'] + 1
    )
    await session.commit()

    resultado = await simular(session)

    achada = linha(resultado, so_dias.id, 'cp|c')
    assert achada['diferenca'] == '0.00'
    assert achada['dias_antes'] == achada['dias_depois'] + 1
    assert (
        linha(resultado, igual.id, 'cp|c')['dias_antes']
        == (linha(resultado, igual.id, 'cp|c')['dias_depois'])
    )
    assert resultado['historico_previsto'] == 1
    assert 'historico_previsto: 1' in rc._resumo('simular', resultado)


def test_resumo_do_simular_trata_combinacao_ausente_como_zero():
    zerado = {
        'diferenca': '0.00',
        'dias_antes': None,
        'dias_depois': 0,
        'diarias_antes': None,
        'diarias_depois': '0.0',
    }
    novo = {**zerado, 'dias_depois': 2}
    removido = {
        **zerado,
        'dias_antes': 2,
        'dias_depois': None,
        'diarias_depois': None,
    }

    def contagem(*linhas):
        resumo = rc._resumo('simular', {'missoes': list(linhas)})
        (texto,) = [x for x in resumo if x.startswith('combinações com')]
        return texto.rsplit(': ', 1)[1]

    assert contagem(zerado) == '0'
    assert contagem(zerado, novo, removido) == '2'


async def test_simular_nao_preve_historico_quando_os_tres_sao_iguais(session):
    u = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')], v1=True)
    await session.commit()

    resultado = await simular(session)

    assert resultado['historico_previsto'] == 0


async def test_simular_comissionamentos_antes_e_depois(session):
    u = await novo_usuario(session)
    v = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    await criar_missao(session, [(v, 'cp', 'c')], v1=True)
    aberto = await criar_comiss(session, u, status='aberto')
    fechado = await criar_comiss(session, v, status='fechado')
    await session.commit()

    resultado = await simular(session)

    por_id = {c['comiss_id']: c for c in resultado['comissionamentos']}
    a, f = por_id[aberto.id], por_id[fechado.id]
    assert (a['uae'], a['user_id'], a['status']) == ('11gt', u.id, 'aberto')
    assert (f['status'], f['dias_antes'], f['dias_depois']) == (
        'fechado',
        2,
        2,
    )
    assert a['valor_antes'] == '100.00'
    assert Decimal(a['valor_depois']) > 0
    assert a['meta_cumprida_antes'] is True
    assert a['meta_cumprida_depois'] is True
    assert resultado['fechados_abaixo_da_meta'] == []
    assert resultado['sem_referencia'] == []
    assert resultado['sem_pernoite'] == []
    assert resultado['v1_estrutura_invalida'] == []


async def test_simular_lista_congelada(session):
    u = await novo_usuario(session)
    m = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    await criar_comiss(session, u, status='fechado')
    await session.commit()

    resultado = await simular(session)

    achada = linha(resultado, m.id, 'cp|c')
    assert achada['congelada'] is True
    assert achada['situacao_antes'] == 'ok'
    assert achada['diferenca'] == '-10.00'


async def test_simular_fechado_abaixo_da_meta(session):
    u = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')], v1=True)
    # A meta de 3 dias foi cumprida pelo retrato legado (3 dias), mas a
    # missão só tem 2.
    fechado = await criar_comiss(
        session,
        u,
        status='fechado',
        dias_cumprir=3,
        cache={**LEGADO_COMISS, 'dias_comp': 3},
    )
    await session.commit()

    resultado = await simular(session)

    (c,) = resultado['comissionamentos']
    assert c['meta_cumprida_antes'] is True
    assert c['meta_cumprida_depois'] is False
    assert resultado['fechados_abaixo_da_meta'] == [c]
    assert c['comiss_id'] == fechado.id


async def test_simular_separa_sem_referencia_sem_pernoite_e_v1_invalido(
    session,
):
    u = await novo_usuario(session)
    sem_tarifa = await criar_missao(
        session,
        [(u, 'cp', 'c')],
        ini=SEM_TARIFA,
        fim=SEM_TARIFA.replace(day=6),
        calcular=False,
    )
    sem_pernoite = await criar_missao(
        session, [(u, 'cp', 'c')], ini=date(2026, 11, 1), pernoite=False
    )
    quebrada = await criar_missao(
        session, [(u, 'cp', 'c')], ini=date(2026, 12, 1), fim=date(2026, 12, 3)
    )
    quebrada.custos = {'totais_pg_sit': {}}
    await session.commit()

    resultado = await simular(session)

    (falta,) = resultado['sem_referencia']
    assert falta['missao_id'] == sem_tarifa.id
    assert falta['uae'] == '11gt'
    assert falta['afast'] == sem_tarifa.afast.isoformat()
    assert falta['mensagens']
    assert [s['missao_id'] for s in resultado['sem_pernoite']] == [
        sem_pernoite.id
    ]
    (invalida,) = resultado['v1_estrutura_invalida']
    assert invalida['missao_id'] == quebrada.id
    assert invalida['motivo']
    ids_com_linha = {r['missao_id'] for r in resultado['missoes']}
    assert quebrada.id in ids_com_linha
    assert sem_tarifa.id not in ids_com_linha
    assert sem_pernoite.id not in ids_com_linha


# ============================================================
# executar
# ============================================================


async def test_executar_viva_e_congelada_viram_v2_ok_com_historico(
    session, tmp_path
):
    u = await novo_usuario(session)
    v = await novo_usuario(session)
    viva = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    congelada = await criar_missao(
        session, [(v, 'cp', 'c')], v1=True, ajuste=20
    )
    await criar_comiss(session, v, status='fechado')
    await session.commit()

    resultado = await rc.executar(session, backup=tmp_path / 'b.json')

    assert resultado['missoes_recalculadas'] == 2
    assert resultado['historico'] == 2
    for missao, ajuste in ((viva, 10), (congelada, 20)):
        custos = await custos_de(session, missao.id)
        cache = CacheMissaoV2.model_validate(custos)
        assert meta(custos)['versao_formula'] == 2
        assert meta(custos)['origem'] == 'formula'
        assert cache.totais['cp|c'].total > 0
        historico = (
            await session.scalars(
                select(CustoHistorico).where(
                    CustoHistorico.missao_id == missao.id
                )
            )
        ).one()
        assert historico.origem == 'formula'
        assert historico.user_id is None
        assert historico.versao_antes == 1
        assert historico.versao_depois == 2
        assert Decimal(historico.totais_antes['cp|c']['total']) == Decimal(
            historico.totais_depois['cp|c']['total']
        ) + Decimal(ajuste)


async def test_executar_grava_historico_quando_so_os_dias_mudam(
    session, tmp_path
):
    u = await novo_usuario(session)
    missao = await criar_missao(session, [(u, 'cp', 'c')], v1=True)
    missao.custos = com_dias_v1(missao.custos, missao.custos['total_dias'] + 1)
    await session.commit()

    resultado = await rc.executar(session, backup=tmp_path / 'b.json')

    assert resultado['historico'] == 1
    historico = (
        await session.scalars(
            select(CustoHistorico).where(CustoHistorico.missao_id == missao.id)
        )
    ).one()
    antes, depois = (
        historico.totais_antes['cp|c'],
        historico.totais_depois['cp|c'],
    )
    assert antes['total'] == depois['total']
    assert antes['dias'] == depois['dias'] + 1
    assert antes['diarias'] == depois['diarias']
    # A segunda execução não regrava nem repete o histórico.
    segunda = await rc.executar(session, backup=tmp_path / 'dois.json')
    assert segunda['historico'] == 0


async def test_executar_reagrega_fechado_sem_mudar_status(session, tmp_path):
    u = await novo_usuario(session)
    v = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')], v1=True)
    await criar_missao(session, [(v, 'cp', 'c')], v1=True)
    aberto = await criar_comiss(session, u, status='aberto')
    fechado = await criar_comiss(session, v, status='fechado')
    await session.commit()

    resultado = await rc.executar(session, backup=tmp_path / 'b.json')

    assert resultado['comissionamentos'] == 2
    assert resultado['fechados_abaixo_da_meta'] == []
    for comiss, status in ((aberto, 'aberto'), (fechado, 'fechado')):
        cache = await cache_de(session, comiss.id)
        validado = CacheComissV2.model_validate(cache)
        assert validado.versao_formula == 2
        assert validado.missoes_count == 1
        assert await status_de(session, comiss.id) == status


async def test_executar_fechado_abaixo_da_meta(session, tmp_path):
    u = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')], v1=True)
    fechado = await criar_comiss(
        session,
        u,
        status='fechado',
        dias_cumprir=3,
        cache={**LEGADO_COMISS, 'dias_comp': 3},
    )
    await session.commit()

    resultado = await rc.executar(session, backup=tmp_path / 'b.json')

    assert resultado['fechados_abaixo_da_meta'] == [fechado.id]
    assert await status_de(session, fechado.id) == 'fechado'
    cache = await cache_de(session, fechado.id)
    assert cache['dias_comp'] == 2


async def test_executar_nao_toca_sem_referencia_nem_sem_pernoite(
    session, tmp_path
):
    u = await novo_usuario(session)
    sem_tarifa = await criar_missao(
        session,
        [(u, 'cp', 'c')],
        ini=SEM_TARIFA,
        fim=SEM_TARIFA.replace(day=6),
        calcular=False,
    )
    sem_pernoite = await criar_missao(
        session, [(u, 'cp', 'c')], ini=date(2026, 11, 1), pernoite=False
    )
    viva = await criar_missao(
        session,
        [(u, 'cp', 'c')],
        ini=date(2026, 12, 1),
        fim=date(2026, 12, 3),
        v1=True,
        ajuste=5,
    )
    sem_tarifa.custos = {'legado': 'intocado'}
    await session.commit()
    antes = await fotografia(session, [sem_tarifa.id, sem_pernoite.id], [])

    resultado = await rc.executar(session, backup=tmp_path / 'b.json')

    assert await fotografia(session, [sem_tarifa.id, sem_pernoite.id], []) == (
        antes
    )
    (falta,) = resultado['sem_referencia']
    assert falta['missao_id'] == sem_tarifa.id
    assert falta['mensagens']
    assert [s['missao_id'] for s in resultado['sem_pernoite']] == [
        sem_pernoite.id
    ]
    assert resultado['missoes_recalculadas'] == 1
    assert meta(await custos_de(session, viva.id))['versao_formula'] == 2


async def test_executar_grava_backup_antes_de_escrever(
    session, tmp_path, monkeypatch
):
    u = await novo_usuario(session)
    viva = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    comiss = await criar_comiss(session, u, status='aberto')
    await session.commit()
    original = await fotografia(session, [viva.id], [comiss.id])
    backup = tmp_path / 'backup.json'
    vistos = []
    registrar = rc.registrar_historico

    async def espiao(*args, **kwargs):
        vistos.append(json.loads(backup.read_text(encoding='utf-8')))
        return await registrar(*args, **kwargs)

    monkeypatch.setattr(rc, 'registrar_historico', espiao)

    resultado = await rc.executar(session, backup=backup)

    assert vistos, 'o histórico devia ter sido gravado'
    gravado = vistos[0]
    entrada = gravado['custos'][str(viva.id)]
    assert entrada['antes'] == original[0][viva.id]
    assert (entrada['depois'], entrada['escrito']) == (None, False)
    entrada = gravado['cache_calc'][str(comiss.id)]
    assert entrada['antes'] == original[1][comiss.id]
    assert (entrada['depois'], entrada['escrito']) == (None, False)
    assert gravado['metadados']['versao_formula'] == 2
    assert gravado['metadados']['missoes'] >= 1
    assert gravado['metadados']['comissionamentos'] >= 1
    assert gravado['metadados']['gerado_em']
    assert resultado['backup'] == str(backup)
    final = json.loads(backup.read_text(encoding='utf-8'))
    entrada = final['custos'][str(viva.id)]
    assert entrada['escrito'] is True
    assert entrada['antes'] == original[0][viva.id]
    assert entrada['depois'] == await custos_de(session, viva.id)


async def test_executar_recusa_sobrescrever_backup(session, tmp_path):
    u = await novo_usuario(session)
    viva = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    await session.commit()
    antes = await custos_de(session, viva.id)
    backup = tmp_path / 'b.json'
    escrever_diario(backup)
    intocado = backup.read_text(encoding='utf-8')

    with pytest.raises(FileExistsError, match='--retomar'):
        await rc.executar(session, backup=backup)

    assert backup.read_text(encoding='utf-8') == intocado
    assert await custos_de(session, viva.id) == antes


async def test_executar_corrige_backup_de_missao_alterada_no_meio(
    session, tmp_path, monkeypatch
):
    """Missão editada entre a fotografia e o lock: o backup é refeito com o
    valor lido sob o lock, que é o que o `executar` vai sobrescrever."""
    u = await novo_usuario(session)
    viva = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    await session.commit()
    editado = {'editado': 'depois da fotografia'}
    bloquear = rc.bloquear_missoes

    async def editar_ao_bloquear(ids, sessao):
        await bloquear(ids, sessao)
        await sessao.execute(
            update(FragMis).where(FragMis.id == viva.id).values(custos=editado)
        )

    monkeypatch.setattr(rc, 'bloquear_missoes', editar_ao_bloquear)
    backup = tmp_path / 'b.json'

    await rc.executar(session, backup=backup)

    gravado = json.loads(backup.read_text(encoding='utf-8'))
    assert gravado['custos'][str(viva.id)]['antes'] == editado


async def test_executar_e_restaurar_devolvem_o_jsonb_de_antes(
    session, tmp_path
):
    u = await novo_usuario(session)
    v = await novo_usuario(session)
    m1 = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    m2 = await criar_missao(session, [(v, 'cp', 'c')], v1=True, ajuste=20)
    c1 = await criar_comiss(session, u, status='aberto')
    c2 = await criar_comiss(session, v, status='fechado')
    await session.commit()
    ids = ([m1.id, m2.id], [c1.id, c2.id])
    antes = await fotografia(session, *ids)
    backup = tmp_path / 'b.json'

    await rc.executar(session, backup=backup)

    assert await fotografia(session, *ids) != antes
    historico = await n_historico(session)

    resultado = await rc.restaurar(session, backup=backup)

    assert await fotografia(session, *ids) == antes
    assert await status_de(session, c2.id) == 'fechado'
    assert await n_historico(session) == historico
    assert resultado['missoes_restauradas'] == 2
    assert resultado['comissionamentos_restaurados'] == 2
    assert resultado['conflitos'] == []
    assert resultado['historico_formula_desde_o_inicio'] == 2
    assert 'historico_mantido' not in resultado


async def test_restaurar_ignora_ids_que_sumiram(session, tmp_path):
    u = await novo_usuario(session)
    m = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    await session.commit()
    backup = tmp_path / 'b.json'
    await rc.executar(session, backup=backup)
    gravado = json.loads(backup.read_text(encoding='utf-8'))
    fantasma = {'antes': {'fantasma': True}, 'depois': {}, 'escrito': True}
    gravado['custos']['999999999'] = fantasma
    gravado['cache_calc']['999999999'] = fantasma
    backup.write_text(json.dumps(gravado), encoding='utf-8')

    resultado = await rc.restaurar(session, backup=backup)

    assert resultado['ausentes'] == [
        {'tipo': 'missao', 'id': 999999999},
        {'tipo': 'comissionamento', 'id': 999999999},
    ]
    assert '_meta' not in await custos_de(session, m.id)  # voltou ao v1


async def test_executar_e_idempotente(session, tmp_path):
    u = await novo_usuario(session)
    v = await novo_usuario(session)
    m1 = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    m2 = await criar_missao(session, [(v, 'cp', 'c')], v1=True, ajuste=20)
    c1 = await criar_comiss(session, u, status='aberto')
    c2 = await criar_comiss(session, v, status='fechado')
    await session.commit()
    ids = ([m1.id, m2.id], [c1.id, c2.id])
    primeira = await rc.executar(session, backup=tmp_path / 'um.json')
    depois_da_primeira = await fotografia(session, *ids)
    historico = await n_historico(session)
    assert primeira['missoes_recalculadas'] == 2

    segunda = await rc.executar(session, backup=tmp_path / 'dois.json')

    assert segunda['missoes_recalculadas'] == 0
    assert segunda['historico'] == 0
    assert segunda['comissionamentos'] == 0
    assert await n_historico(session) == historico
    assert await fotografia(session, *ids) == depois_da_primeira


# ============================================================
# auditar
# ============================================================


def adulterar_linha(custos: dict, chave='cp|c') -> dict:
    """Soma R$ 10 a uma linha de diária mantendo as somas coerentes."""
    dez = Decimal('10.00')
    c = deepcopy(custos)
    pnt = next(iter(c['pernoites'].values()))
    comb = pnt['combinacoes'][chave]
    item = next(x for x in comb['linhas'] if x['tipo'] == 'diaria')
    for campo in ('base', 'valor'):
        item[campo] = str(Decimal(item[campo]) + dez)
    comb['subtotal'] = str(Decimal(comb['subtotal']) + dez)
    total = c['totais'][chave]
    total['total'] = str(Decimal(total['total']) + dez)
    return c


async def test_auditar_limpo_depois_de_executar(session, tmp_path):
    u = await novo_usuario(session)
    v = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    await criar_missao(session, [(v, 'cp', 'c')], v1=True)
    await criar_comiss(session, u, status='aberto')
    await criar_comiss(session, v, status='fechado')
    await session.commit()
    assert await rc.auditar(session)  # v1 e agregados antigos divergem

    await rc.executar(session, backup=tmp_path / 'b.json')

    assert await rc.auditar(session) == []


async def test_auditar_acha_linha_adulterada(session, tmp_path):
    u = await novo_usuario(session)
    m = await criar_missao(session, [(u, 'cp', 'c')])
    adulterada = adulterar_linha(m.custos)
    m.custos = adulterada
    await session.commit()

    divergencias = await rc.auditar(session)

    (achada,) = [d for d in divergencias if d.get('missao_id') == m.id]
    assert achada['tipo'] == 'missao'
    assert achada['motivos']
    assert any('diverge' in motivo for motivo in achada['motivos'])
    assert await custos_de(session, m.id) == adulterada


async def test_auditar_acha_agregado_de_comissionamento_adulterado(
    session, tmp_path
):
    u = await novo_usuario(session)
    v = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')])
    await criar_missao(session, [(v, 'cp', 'c')])
    valido = await criar_comiss(session, u, status='aberto')
    adulterado = await criar_comiss(session, v, status='fechado')
    await session.commit()
    await rc.executar(session, backup=tmp_path / 'b.json')
    assert await rc.auditar(session) == []
    cache = await cache_de(session, valido.id)
    cache['modulo'] = not cache['modulo']  # válido no formato, mas errado
    valido.cache_calc = cache
    invalido = await cache_de(session, adulterado.id)
    # Não bate com as contribuições.
    invalido['vals_comp'] = str(Decimal(invalido['vals_comp']) + 1)
    adulterado.cache_calc = invalido
    await session.commit()

    divergencias = await rc.auditar(session)

    por_id = {d['comiss_id']: d for d in divergencias}
    assert set(por_id) == {valido.id, adulterado.id}
    assert por_id[valido.id]['tipo'] == 'comissionamento'
    assert any('modulo' in m for m in por_id[valido.id]['motivos'])
    assert por_id[adulterado.id]['status'] == 'fechado'
    assert any('inválido' in m for m in por_id[adulterado.id]['motivos'])


async def test_auditar_trata_agregado_com_float_como_invalido(
    session, tmp_path
):
    u = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')])
    comiss = await criar_comiss(session, u, status='aberto')
    await session.commit()
    await rc.executar(session, backup=tmp_path / 'b.json')
    cache = await cache_de(session, comiss.id)
    comiss.cache_calc = {**cache, 'vals_comp': float(cache['vals_comp'])}
    await session.commit()

    (divergencia,) = await rc.auditar(session)

    assert divergencia['comiss_id'] == comiss.id
    assert any('inválido' in m for m in divergencia['motivos'])


async def test_auditar_lista_agregado_com_numero_absurdo(session, tmp_path):
    u = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')])
    comiss = await criar_comiss(session, u, status='aberto')
    await session.commit()
    await rc.executar(session, backup=tmp_path / 'b.json')
    cache = await cache_de(session, comiss.id)
    comiss.cache_calc = {**cache, 'vals_comp': '1E+30'}
    await session.commit()

    (divergencia,) = await rc.auditar(session)

    assert divergencia['comiss_id'] == comiss.id
    assert any('inválido' in m for m in divergencia['motivos'])


async def test_simular_le_o_agregado_v2_em_texto(session, tmp_path):
    u = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')])
    comiss = await criar_comiss(session, u, status='aberto')
    await session.commit()
    await rc.executar(session, backup=tmp_path / 'b.json')

    resultado = await simular(session)

    (item,) = resultado['comissionamentos']
    assert item['comiss_id'] == comiss.id
    assert Decimal(item['valor_depois']) > 0
    assert item['valor_antes'] == item['valor_depois']
    assert item['dias_antes'] == item['dias_depois']
    assert item['meta_cumprida_antes'] == item['meta_cumprida_depois']


async def test_auditar_nao_grava(session):
    u = await novo_usuario(session)
    m = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    c = await criar_comiss(session, u, status='aberto')
    await session.commit()
    antes = await fotografia(session, [m.id], [c.id])
    historico = await n_historico(session)

    await rc.auditar(session)

    assert await fotografia(session, [m.id], [c.id]) == antes
    assert await n_historico(session) == historico


# ============================================================
# CLI
# ============================================================


def test_descrever_banco_mostra_host_e_banco_sem_credenciais():
    texto = rc.descrever_banco(
        'postgresql+asyncpg://usuario:segredo@db.exemplo.com:6543/fcontrol'
    )

    assert 'db.exemplo.com' in texto
    assert 'fcontrol' in texto
    assert 'segredo' not in texto
    assert 'usuario' not in texto


@pytest.mark.parametrize(
    ('acao', 'palavra'), [('executar', 'EXECUTAR'), ('restaurar', 'RESTAURAR')]
)
def test_confirmar_exige_a_palavra(acao, palavra, capsys):
    perguntas = []

    def responder(resposta):
        def ler(pergunta):
            perguntas.append(pergunta)
            return resposta

        return ler

    assert rc.confirmar(acao, 'host:5432/banco', ler=responder(palavra))
    assert not rc.confirmar(acao, 'host:5432/banco', ler=responder('sim'))
    assert not rc.confirmar(acao, 'host:5432/banco', ler=responder(''))
    assert palavra in perguntas[0]
    assert 'host:5432/banco' in capsys.readouterr().out


def test_confirmar_sim_pula_a_pergunta(capsys):
    def nao_deve_ler(_):
        raise AssertionError('não devia perguntar')

    assert rc.confirmar(
        'executar', 'host:5432/banco', sim=True, ler=nao_deve_ler
    )
    assert 'host:5432/banco' in capsys.readouterr().out


def test_parser_executar_e_restaurar_exigem_backup():
    parser = rc.criar_parser()
    for acao in ('executar', 'restaurar'):
        with pytest.raises(SystemExit):
            parser.parse_args([acao])
    args = parser.parse_args(['executar', '--backup', 'b.json', '--sim'])
    assert (args.acao, str(args.backup), args.sim) == (
        'executar',
        'b.json',
        True,
    )
    args = parser.parse_args(['simular', '--saida', 'x.csv'])
    assert (args.acao, str(args.saida)) == ('simular', 'x.csv')
    assert parser.parse_args(['auditar']).saida is None
    with pytest.raises(SystemExit):
        parser.parse_args(['simular', '--sim'])


@pytest.mark.parametrize('acao', ['executar', 'restaurar'])
def test_parser_lote_padrao_e_valor_informado(acao):
    parser = rc.criar_parser()
    base = [acao, '--backup', 'b.json']

    assert parser.parse_args(base).lote == rc.LOTE_PADRAO
    assert parser.parse_args([*base, '--lote', '7']).lote == 7


@pytest.mark.parametrize('acao', ['executar', 'restaurar'])
@pytest.mark.parametrize('lote', ['0', '-3', 'abc', '1.5'])
def test_parser_recusa_lote_invalido(acao, lote, capsys):
    parser = rc.criar_parser()

    with pytest.raises(SystemExit) as saida:
        parser.parse_args([acao, '--backup', 'b.json', '--lote', lote])

    assert saida.value.code == 2
    assert 'inteiro maior que zero' in capsys.readouterr().err


@pytest.mark.parametrize('acao', ['simular', 'auditar'])
def test_parser_lote_so_nas_acoes_que_gravam(acao):
    with pytest.raises(SystemExit):
        rc.criar_parser().parse_args([acao, '--lote', '5'])


@pytest.mark.parametrize('acao', ['executar', 'restaurar'])
def test_main_repassa_o_lote_para_a_acao(acao, monkeypatch, tmp_path):
    monkeypatch.setenv(
        'DATABASE_URL', 'postgresql+asyncpg://u:s@db.exemplo.com:5432/fcontrol'
    )
    recebidos = []

    async def captura(session, **kwargs):
        recebidos.append(kwargs)
        return {'missoes_restauradas': 0, 'conflitos': [], 'ausentes': []}

    monkeypatch.setattr(rc, acao, captura)
    backup = tmp_path / 'b.json'
    if acao == 'restaurar':
        escrever_diario(backup)

    for extra, esperado in (([], rc.LOTE_PADRAO), (['--lote', '3'], 3)):
        recebidos.clear()
        argv = [acao, '--backup', str(backup), '--sim', *extra]
        if acao == 'executar':
            backup.unlink(missing_ok=True)
        rc.main(argv)
        assert [r['lote'] for r in recebidos] == [esperado]


async def test_restaurar_recusa_lote_menor_que_um(session, tmp_path):
    backup = tmp_path / 'b.json'
    escrever_diario(backup)

    with pytest.raises(ValueError, match='ao menos uma missão'):
        await rc.restaurar(session, backup=backup, lote=0)


def test_main_recusa_backup_existente_sem_tocar_o_banco(tmp_path, capsys):
    backup = tmp_path / 'b.json'
    escrever_diario(backup)
    antes = backup.read_text(encoding='utf-8')

    codigo = rc.main(['executar', '--backup', str(backup), '--sim'])

    assert codigo != 0
    assert 'já existe' in capsys.readouterr().err
    assert backup.read_text(encoding='utf-8') == antes


def test_main_restaurar_exige_backup_existente(tmp_path, capsys):
    codigo = rc.main([
        'restaurar',
        '--backup',
        str(tmp_path / 'nao_existe.json'),
        '--sim',
    ])

    assert codigo != 0
    assert 'não encontrado' in capsys.readouterr().err


def test_gravar_saida_json_e_csv(tmp_path):
    resultado = {
        'missoes': [{'missao_id': 1, 'chave': 'cp|c', 'antes': '1.00'}],
        'comissionamentos': [{'comiss_id': 2, 'valor_antes': '5.00'}],
    }
    rc.gravar_saida('simular', resultado, tmp_path / 'saida.json')
    assert (
        json.loads((tmp_path / 'saida.json').read_text(encoding='utf-8'))
        == resultado
    )

    rc.gravar_saida('simular', resultado, tmp_path / 'saida.csv')
    csv_missoes = (tmp_path / 'saida.csv').read_text(encoding='utf-8')
    assert csv_missoes.splitlines()[0] == 'missao_id,chave,antes'
    csv_comiss = (tmp_path / 'saida-comissionamentos.csv').read_text(
        encoding='utf-8'
    )
    assert csv_comiss.splitlines()[0] == 'comiss_id,valor_antes'

    with pytest.raises(ValueError, match='json'):
        rc.gravar_saida('executar', {}, tmp_path / 'saida2.csv')
    with pytest.raises(ValueError, match='json ou csv'):
        rc.gravar_saida('simular', resultado, tmp_path / 'saida.txt')


# ============================================================
# diário: retomada, conflitos e durabilidade
# ============================================================


async def montar_tres_missoes(session):
    """Três missões v1 (uma por militar) e um comissionamento aberto e um
    fechado; devolve os ids e a fotografia de antes."""
    usuarios = [await novo_usuario(session) for _ in range(3)]
    missoes = [
        await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
        for u in usuarios
    ]
    comiss = [
        await criar_comiss(session, usuarios[0], status='aberto'),
        await criar_comiss(session, usuarios[1], status='fechado'),
    ]
    await session.commit()
    ids = ([m.id for m in missoes], [c.id for c in comiss])
    return ids, await fotografia(session, *ids)


def morrer_na_chamada(monkeypatch, nome, numero):
    """Faz `rc.<nome>` levantar na `numero`-ésima chamada."""
    original = getattr(rc, nome)
    chamadas = []

    async def morre(*args, **kwargs):
        chamadas.append(args)
        if len(chamadas) == numero:
            raise RuntimeError('morreu')
        return await original(*args, **kwargs)

    monkeypatch.setattr(rc, nome, morre)
    return original


async def test_morte_no_lote_2_de_3_retoma_e_restaura_tudo(
    session, tmp_path, monkeypatch
):
    ids, antes = await montar_tres_missoes(session)
    backup = tmp_path / 'b.json'
    original = morrer_na_chamada(monkeypatch, '_travar_lote', 2)

    with pytest.raises(RuntimeError, match='morreu') as erro:
        await rc.executar(session, backup=backup, lote=1)
    assert any('--retomar' in nota for nota in erro.value.__notes__)

    monkeypatch.setattr(rc, '_travar_lote', original)
    parcial = await fotografia(session, *ids)
    assert meta(parcial[0][ids[0][0]])['versao_formula'] == 2
    assert '_meta' not in parcial[0][ids[0][1]]
    diario = json.loads(backup.read_text(encoding='utf-8'))
    assert diario['custos'][str(ids[0][0])]['escrito'] is True
    assert diario['custos'][str(ids[0][1])]['escrito'] is False

    with pytest.raises(FileExistsError, match='--retomar'):
        await rc.executar(session, backup=backup)
    resultado = await rc.executar(session, backup=backup, retomar=True)

    assert resultado['missoes_recalculadas'] == 2
    assert resultado['missoes_inalteradas'] == 1
    assert await rc.auditar(session) == []

    await rc.restaurar(session, backup=backup)

    assert await fotografia(session, *ids) == antes


async def test_morte_na_fase_dos_comissionamentos_retoma_e_restaura(
    session, tmp_path, monkeypatch
):
    ids, antes = await montar_tres_missoes(session)
    backup = tmp_path / 'b.json'
    original = morrer_na_chamada(monkeypatch, 'calcular_cache_comiss', 2)

    with pytest.raises(RuntimeError, match='morreu'):
        await rc.executar(session, backup=backup, lote=1)

    monkeypatch.setattr(rc, 'calcular_cache_comiss', original)
    resultado = await rc.executar(session, backup=backup, retomar=True)

    assert resultado['missoes_recalculadas'] == 0
    assert await rc.auditar(session) == []
    await rc.restaurar(session, backup=backup)
    assert await fotografia(session, *ids) == antes


async def test_morte_entre_persistir_o_diario_e_o_commit(
    session, tmp_path, monkeypatch
):
    ids, antes = await montar_tres_missoes(session)
    backup = tmp_path / 'b.json'
    commit = session.commit
    chamadas = []

    async def commit_que_morre():
        chamadas.append(1)
        if len(chamadas) == 2:  # lote 2: o diário já foi persistido
            raise RuntimeError('morreu no commit')
        await commit()

    monkeypatch.setattr(session, 'commit', commit_que_morre)

    with pytest.raises(RuntimeError, match='no commit'):
        await rc.executar(session, backup=backup, lote=1)

    monkeypatch.setattr(session, 'commit', commit)
    diario = json.loads(backup.read_text(encoding='utf-8'))
    segunda = diario['custos'][str(ids[0][1])]
    assert segunda['pendente'] is True  # o diário disse que ia escrever...
    assert segunda['escrito'] is False
    assert await custos_de(session, ids[0][1]) == segunda['antes']  # ...e não
    resultado = await rc.executar(session, backup=backup, retomar=True)

    assert resultado['missoes_recalculadas'] == 2
    diario = json.loads(backup.read_text(encoding='utf-8'))
    assert diario['custos'][str(ids[0][1])]['antes'] == segunda['antes']
    assert await rc.auditar(session) == []
    await rc.restaurar(session, backup=backup)
    assert await fotografia(session, *ids) == antes


async def test_retomar_com_commit_que_passou_nao_regrava(session, tmp_path):
    """O commit passou, mas o processo morreu antes de seguir: a retomada vê
    o `depois` no banco e não mexe nem no `antes` do diário."""
    ids, antes = await montar_tres_missoes(session)
    backup = tmp_path / 'b.json'
    await rc.executar(session, backup=backup)
    diario = json.loads(backup.read_text(encoding='utf-8'))

    resultado = await rc.executar(session, backup=backup, retomar=True)

    assert resultado['missoes_recalculadas'] == 0
    assert resultado['historico'] == 0
    assert (
        json.loads(backup.read_text(encoding='utf-8'))['custos']
        == (diario['custos'])
    )
    await rc.restaurar(session, backup=backup)
    assert await fotografia(session, *ids) == antes


async def test_retomar_inclui_missao_e_comissionamento_novos(
    session, tmp_path, monkeypatch
):
    ids, _ = await montar_tres_missoes(session)
    backup = tmp_path / 'b.json'
    original = morrer_na_chamada(monkeypatch, '_travar_lote', 2)
    with pytest.raises(RuntimeError):
        await rc.executar(session, backup=backup, lote=1)
    monkeypatch.setattr(rc, '_travar_lote', original)
    u = await novo_usuario(session)
    nova = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=3)
    comiss_nova = await criar_comiss(session, u, status='aberto')
    await session.commit()
    antes_nova = await custos_de(session, nova.id)

    await rc.executar(session, backup=backup, retomar=True)

    diario = json.loads(backup.read_text(encoding='utf-8'))
    assert diario['custos'][str(nova.id)]['antes'] == antes_nova
    assert diario['custos'][str(nova.id)]['escrito'] is True
    assert str(comiss_nova.id) in diario['cache_calc']
    assert diario['cache_calc'][str(comiss_nova.id)]['escrito'] is True


async def test_comissionamento_criado_durante_a_execucao_entra_na_fase_2(
    session, tmp_path, monkeypatch
):
    u = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    await session.commit()
    criado = []
    travar = rc._travar_lote

    async def cria_comiss_no_ultimo_lote(sessao, lote_ids):
        missoes = await travar(sessao, lote_ids)
        if not criado:
            comiss = await criar_comiss(sessao, u, status='aberto')
            criado.append(comiss.id)
        return missoes

    monkeypatch.setattr(rc, '_travar_lote', cria_comiss_no_ultimo_lote)
    backup = tmp_path / 'b.json'

    resultado = await rc.executar(session, backup=backup)

    assert resultado['comissionamentos'] == 1
    diario = json.loads(backup.read_text(encoding='utf-8'))
    entrada = diario['cache_calc'][str(criado[0])]
    assert entrada['escrito'] is True
    assert entrada['antes'] == LEGADO_COMISS
    assert (await cache_de(session, criado[0]))['versao_formula'] == 2


async def test_restaurar_nao_sobrescreve_missao_editada_depois(
    session, tmp_path
):
    u = await novo_usuario(session)
    v = await novo_usuario(session)
    editada = await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    intacta = await criar_missao(session, [(v, 'cp', 'c')], v1=True, ajuste=10)
    await session.commit()
    original_intacta = await custos_de(session, intacta.id)
    backup = tmp_path / 'b.json'
    await rc.executar(session, backup=backup)
    # Edição legítima depois do executar: muda os dados e regrava o cache.
    await session.refresh(editada)
    editada.acrec_desloc = True
    militares = (
        await session.scalars(
            select(UserFrag).where(UserFrag.frag_id == editada.id)
        )
    ).all()
    pernoites = (
        await session.scalars(
            select(PernoiteFrag).where(PernoiteFrag.frag_id == editada.id)
        )
    ).all()
    aplicar_custos_missao(
        editada,
        list(militares),
        list(pernoites),
        await carregar_caches_custo(session),
    )
    await session.commit()
    depois_da_edicao = await custos_de(session, editada.id)
    assert meta(depois_da_edicao)['origem'] == 'edicao'

    resultado = await rc.restaurar(session, backup=backup)

    assert await custos_de(session, editada.id) == depois_da_edicao
    assert await custos_de(session, intacta.id) == original_intacta
    (conflito,) = resultado['conflitos']
    assert conflito['tipo'] == 'missao'
    assert conflito['id'] == editada.id
    assert editada.n_doc in conflito['identificacao']
    assert conflito['status'] == 'viva'
    assert resultado['missoes_restauradas'] == 1

    forcado = await rc.restaurar(session, backup=backup, forcar_conflitos=True)

    assert '_meta' not in await custos_de(session, editada.id)
    assert [c['id'] for c in forcado['conflitos']] == [editada.id]
    assert forcado['conflitos'][0]['forcado'] is True


async def test_restaurar_nao_sobrescreve_comissionamento_fechado_depois(
    session, tmp_path
):
    u = await novo_usuario(session)
    await criar_missao(session, [(u, 'cp', 'c')], v1=True, ajuste=10)
    comiss = await criar_comiss(session, u, status='aberto')
    await session.commit()
    backup = tmp_path / 'b.json'
    await rc.executar(session, backup=backup)
    # Fechado depois do executar, com retrato próprio (novo `calculado_em`).
    await session.refresh(comiss)
    comiss.status = 'fechado'
    comiss.cache_calc = await rc.calcular_cache_comiss(comiss, session)
    await session.commit()
    retrato = await cache_de(session, comiss.id)

    resultado = await rc.restaurar(session, backup=backup)

    assert await cache_de(session, comiss.id) == retrato
    assert await status_de(session, comiss.id) == 'fechado'
    (conflito,) = resultado['conflitos']
    assert conflito['tipo'] == 'comissionamento'
    assert conflito['id'] == comiss.id
    assert conflito['status'] == 'fechado'
    assert resultado['comissionamentos_restaurados'] == 0

    await rc.restaurar(session, backup=backup, forcar_conflitos=True)

    assert await cache_de(session, comiss.id) == LEGADO_COMISS


async def test_restaurar_ignora_o_que_o_executar_nao_escreveu(
    session, tmp_path
):
    u = await novo_usuario(session)
    ja_v2 = await criar_missao(session, [(u, 'cp', 'c')])  # já está em dia
    await session.commit()
    backup = tmp_path / 'b.json'
    await rc.executar(session, backup=backup)
    diario = json.loads(backup.read_text(encoding='utf-8'))
    assert diario['custos'][str(ja_v2.id)]['escrito'] is False
    editado = {'editado': 'depois'}
    await session.execute(
        update(FragMis).where(FragMis.id == ja_v2.id).values(custos=editado)
    )
    await session.commit()

    resultado = await rc.restaurar(session, backup=backup)

    assert await custos_de(session, ja_v2.id) == editado
    assert resultado['conflitos'] == []


async def test_diario_e_persistido_com_fsync_antes_do_primeiro_commit(
    session, tmp_path, monkeypatch
):
    await montar_tres_missoes(session)
    eventos = []
    fsync = os.fsync
    commit = session.commit

    def espiao_fsync(fd):
        eventos.append('fsync')
        fsync(fd)

    async def espiao_commit():
        eventos.append('commit')
        await commit()

    monkeypatch.setattr(rc.os, 'fsync', espiao_fsync)
    monkeypatch.setattr(session, 'commit', espiao_commit)

    await rc.executar(session, backup=tmp_path / 'b.json')

    primeiro_commit = eventos.index('commit')
    # arquivo e diretório, na criação e de novo antes do commit do lote
    assert eventos[:primeiro_commit].count('fsync') >= 4
    assert eventos[primeiro_commit - 1] == 'fsync'
    assert not list(tmp_path.glob('*.tmp'))


def escrever_diario(caminho, banco=None, custos=None, cache_calc=None):
    metadados = {'inicio_banco': '2026-01-01T00:00:00+00:00'}
    if banco is not None:
        metadados['banco'] = banco
    caminho.write_text(
        json.dumps({
            'metadados': metadados,
            'custos': custos or {},
            'cache_calc': cache_calc or {},
        }),
        encoding='utf-8',
    )


def test_main_somente_leitura_no_banco_de_teste(
    database_url, run_migrations, seed_data, monkeypatch, tmp_path
):
    """`simular` e `auditar` só leem: seguros contra o banco compartilhado
    do teste. `executar` e `restaurar` ficam nos testes com SAVEPOINT."""
    monkeypatch.setenv(
        'DATABASE_URL', database_url.replace('psycopg2', 'asyncpg')
    )
    saida = tmp_path / 'simulacao.json'

    assert rc.main(['simular', '--saida', str(saida)]) == 0
    assert set(json.loads(saida.read_text(encoding='utf-8'))) == {
        'missoes',
        'historico_previsto',
        'comissionamentos',
        'fechados_abaixo_da_meta',
        'sem_referencia',
        'sem_pernoite',
        'v1_estrutura_invalida',
    }
    assert rc.main(['auditar']) == 0


@pytest.mark.parametrize('acao', ['executar', 'restaurar'])
def test_main_mostra_host_banco_e_env_sem_a_senha(
    acao, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv(
        'DATABASE_URL',
        'postgresql+asyncpg://operador:SenhaSecreta123@db.exemplo.com:5432/'
        'fcontrol',
    )
    monkeypatch.setenv('ENV', 'production')
    chamadas = []

    async def sem_banco(args, url):
        chamadas.append(args.acao)
        return {'missoes_restauradas': 0, 'conflitos': [], 'ausentes': []}

    monkeypatch.setattr(rc, '_rodar', sem_banco)
    backup = tmp_path / 'b.json'
    if acao == 'restaurar':
        escrever_diario(backup, banco='db.exemplo.com:5432/fcontrol')
    perguntas = []

    def responder(pergunta):
        perguntas.append(pergunta)
        return acao.upper()

    monkeypatch.setattr('builtins.input', responder)

    assert rc.main([acao, '--backup', str(backup)]) == 0

    saida = capsys.readouterr()
    texto = saida.out + saida.err
    assert 'db.exemplo.com' in texto
    assert 'fcontrol' in texto
    assert 'ENV=production' in texto
    assert 'SenhaSecreta123' not in texto
    assert 'operador' not in texto
    assert chamadas == [acao]
    assert perguntas


def test_main_cancelado_nao_executa(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rc, 'confirmar', lambda *args, **kwargs: False)
    backup = tmp_path / 'b.json'

    assert rc.main(['executar', '--backup', str(backup)]) == 1

    assert not backup.exists()
    assert 'Cancelado' in capsys.readouterr().out


def test_main_retomar_exige_arquivo_existente(tmp_path, capsys):
    codigo = rc.main([
        'executar',
        '--backup',
        str(tmp_path / 'nao_existe.json'),
        '--retomar',
        '--sim',
    ])

    assert codigo != 0
    assert 'não encontrado' in capsys.readouterr().err


def test_main_backup_existente_orienta_a_retomar(tmp_path, capsys):
    backup = tmp_path / 'b.json'
    escrever_diario(backup)

    assert rc.main(['executar', '--backup', str(backup), '--sim']) != 0

    assert (
        'já existe; para continuar uma execução interrompida use --retomar '
        'com o mesmo arquivo'
    ) in capsys.readouterr().err


def test_main_erro_no_meio_diz_como_retomar(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(
        'DATABASE_URL', 'postgresql+asyncpg://u:SenhaSecreta123@h:5432/d'
    )

    async def morre(args, url):
        erro = RuntimeError('caiu a conexão')
        erro.add_note('1 de 3 lote(s) concluído(s); use --retomar')
        raise erro

    monkeypatch.setattr(rc, '_rodar', morre)

    codigo = rc.main([
        'executar',
        '--backup',
        str(tmp_path / 'b.json'),
        '--sim',
    ])

    erro = capsys.readouterr().err
    assert codigo != 0
    assert 'caiu a conexão' in erro
    assert '1 de 3 lote(s) concluído(s); use --retomar' in erro
    assert 'SenhaSecreta123' not in erro


# ============================================================
# rodada 2: três estados, interrupção, hard link, banco do diário
# ============================================================


async def morrer_no_commit_do_lote_2(session, backup, monkeypatch):
    commit = session.commit
    chamadas = []

    async def morre():
        chamadas.append(1)
        if len(chamadas) == 2:
            raise RuntimeError('morreu no commit')
        await commit()

    monkeypatch.setattr(session, 'commit', morre)
    with pytest.raises(RuntimeError, match='no commit'):
        await rc.executar(session, backup=backup, lote=1)
    monkeypatch.setattr(session, 'commit', commit)


async def test_valor_de_terceiro_em_entrada_pendente_nao_se_perde(
    session, tmp_path, monkeypatch
):
    """Morte entre persistir e commit; antes da retomada a missão daquele
    lote recebe um valor que não é o `antes` nem o `depois`."""
    (mids, cids), antes = await montar_tres_missoes(session)
    m2 = mids[1]
    backup = tmp_path / 'b.json'
    await morrer_no_commit_do_lote_2(session, backup, monkeypatch)
    editado = {'escrito_por_outro': True}
    await session.execute(
        update(FragMis).where(FragMis.id == m2).values(custos=editado)
    )
    await session.commit()

    resultado = await rc.executar(session, backup=backup, retomar=True)

    assert resultado['missoes_recalculadas'] == 2
    entrada = json.loads(backup.read_text(encoding='utf-8'))['custos'][str(m2)]
    assert entrada['incerto'] is True
    assert entrada['antes'] == editado
    assert entrada['escrito'] is True
    assert entrada['pendente'] is False

    devolvido = await rc.restaurar(session, backup=backup)

    assert await custos_de(session, m2) == editado  # nunca T0
    assert devolvido['incertos'] == [{'tipo': 'missao', 'id': m2}]
    assert devolvido['conflitos'] == []
    foto = await fotografia(session, mids, cids)
    assert foto[0][mids[0]] == antes[0][mids[0]]
    assert foto[0][mids[2]] == antes[0][mids[2]]
    assert foto[1] == antes[1]


async def test_edicao_pela_formula_em_entrada_pendente_nao_se_perde(
    session, tmp_path, monkeypatch
):
    (mids, cids), antes = await montar_tres_missoes(session)
    m2 = mids[1]
    backup = tmp_path / 'b.json'
    await morrer_no_commit_do_lote_2(session, backup, monkeypatch)
    missao = await session.get(FragMis, m2)
    await session.refresh(missao)
    missao.acrec_desloc = True
    militares = list(
        await session.scalars(select(UserFrag).where(UserFrag.frag_id == m2))
    )
    pernoites = list(
        await session.scalars(
            select(PernoiteFrag).where(PernoiteFrag.frag_id == m2)
        )
    )
    aplicar_custos_missao(
        missao, militares, pernoites, await carregar_caches_custo(session)
    )
    await session.commit()
    editado = await custos_de(session, m2)

    await rc.executar(session, backup=backup, retomar=True)
    devolvido = await rc.restaurar(session, backup=backup)

    assert await custos_de(session, m2) == editado
    assert devolvido['incertos'] == [{'tipo': 'missao', 'id': m2}]
    forcado = await rc.restaurar(session, backup=backup, forcar_conflitos=True)
    assert await custos_de(session, m2) == editado
    assert forcado['incertos'] == devolvido['incertos']
    foto = await fotografia(session, mids, cids)
    assert foto[0][mids[0]] == antes[0][mids[0]]
    assert foto[0][mids[2]] == antes[0][mids[2]]


async def test_morte_depois_do_commit_e_antes_de_promover(
    session, tmp_path, monkeypatch
):
    """Entrada `pendente` cujo banco já tem o `depois`: o commit aconteceu."""
    ids, antes = await montar_tres_missoes(session)
    backup = tmp_path / 'b.json'
    promover = rc._Diario.promover
    chamadas = []

    def promove_e_morre(self, tabela, item_ids):
        chamadas.append(tabela)
        if len(chamadas) == 2:
            raise RuntimeError('morreu antes de promover')
        promover(self, tabela, item_ids)

    monkeypatch.setattr(rc._Diario, 'promover', promove_e_morre)
    with pytest.raises(RuntimeError, match='antes de promover'):
        await rc.executar(session, backup=backup, lote=1)
    monkeypatch.setattr(rc._Diario, 'promover', promover)
    entrada = json.loads(backup.read_text(encoding='utf-8'))['custos'][
        str(ids[0][1])
    ]
    assert (entrada['pendente'], entrada['escrito']) == (True, False)
    assert await custos_de(session, ids[0][1]) == entrada['depois']

    # Sem retomar: o `restaurar` já enxerga o commit que aconteceu.
    await rc.restaurar(session, backup=backup)
    assert await fotografia(session, *ids) == antes

    await rc.executar(session, backup=backup, retomar=True)
    entrada = json.loads(backup.read_text(encoding='utf-8'))['custos'][
        str(ids[0][1])
    ]
    assert (entrada['pendente'], entrada['escrito']) == (False, True)
    assert await rc.auditar(session) == []


def diario_com(caminho, **entrada):
    padrao = {
        'antes': {'v': 'antes'},
        'depois': None,
        'escrito': False,
        'pendente': False,
        'incerto': False,
    }
    escrever_diario(
        caminho,
        custos={'7': {**padrao, **entrada}},
    )
    return rc._Diario.abrir(caminho)


def test_conferir_pendente_com_o_depois_no_banco_promove(tmp_path):
    diario = diario_com(
        tmp_path / 'd.json', depois={'v': 'depois'}, pendente=True
    )

    diario.conferir('custos', {7: {'v': 'depois'}})

    entrada = rc._Diario.abrir(tmp_path / 'd.json').dados['custos'][7]
    assert (entrada['pendente'], entrada['escrito']) == (False, True)
    assert entrada['antes'] == {'v': 'antes'}


def test_conferir_pendente_com_o_antes_no_banco_volta_a_nao_escrita(tmp_path):
    diario = diario_com(
        tmp_path / 'd.json', depois={'v': 'depois'}, pendente=True
    )

    diario.conferir('custos', {7: {'v': 'antes'}})

    entrada = rc._Diario.abrir(tmp_path / 'd.json').dados['custos'][7]
    assert entrada['pendente'] is False
    assert entrada['escrito'] is False
    assert entrada['depois'] is None
    assert entrada['incerto'] is False


@pytest.mark.parametrize('estado', ['pendente', 'escrito'])
def test_conferir_valor_de_terceiro_marca_incerto(tmp_path, estado):
    diario = diario_com(
        tmp_path / 'd.json', depois={'v': 'depois'}, **{estado: True}
    )

    diario.conferir('custos', {7: {'v': 'terceiro'}})

    entrada = rc._Diario.abrir(tmp_path / 'd.json').dados['custos'][7]
    assert entrada['incerto'] is True
    assert entrada['antes'] == {'v': 'terceiro'}
    assert (entrada['pendente'], entrada['escrito']) == (False, False)
    assert entrada['depois'] is None


async def test_executar_interrompido_por_cancelamento_e_ctrl_c(
    session, tmp_path, monkeypatch
):
    await montar_tres_missoes(session)
    travar = rc._travar_lote
    for numero, interrupcao in enumerate(
        (asyncio.CancelledError, KeyboardInterrupt), start=1
    ):
        chamadas = []

        async def interrompe(sessao, ids, interrupcao=interrupcao):
            chamadas.append(1)
            if len(chamadas) == 2:
                raise interrupcao
            return await travar(sessao, ids)

        monkeypatch.setattr(rc, '_travar_lote', interrompe)
        backup = tmp_path / f'b{numero}.json'

        with pytest.raises(interrupcao) as erro:
            await rc.executar(session, backup=backup, lote=1)

        notas = ' '.join(erro.value.__notes__)
        assert '1 lote(s) de missões' in notas
        assert '--retomar' in notas
        assert str(backup) in notas
        monkeypatch.setattr(rc, '_travar_lote', travar)
        await rc.executar(session, backup=backup, retomar=True)
        await rc.restaurar(session, backup=backup)


async def test_rollback_que_falha_nao_perde_a_nota_de_retomada(
    session, tmp_path, monkeypatch
):
    """A nota entra ANTES do rollback; se a conexão quebrou e o rollback
    levanta, o erro original sai com a nota."""
    await montar_tres_missoes(session)
    backup = tmp_path / 'b.json'
    morrer_na_chamada(monkeypatch, '_travar_lote', 2)
    notas_ao_reverter = []

    async def rollback_quebrado():
        notas_ao_reverter.append(list(sys.exception().__notes__))
        raise ConnectionError('conexão perdida')

    monkeypatch.setattr(session, 'rollback', rollback_quebrado)

    with pytest.raises(RuntimeError, match='morreu') as erro:
        await rc.executar(session, backup=backup, lote=1)

    notas = ' '.join(erro.value.__notes__)
    assert '1 lote(s) de missões' in notas
    assert '--retomar' in notas
    assert str(backup) in notas
    assert 'rollback' in notas
    assert len(notas_ao_reverter) == 1
    assert '--retomar' in ' '.join(notas_ao_reverter[0])


async def test_nota_conta_o_lote_cujo_commit_passou_se_promover_falha(
    session, tmp_path, monkeypatch
):
    await montar_tres_missoes(session)

    def promove_e_morre(self, tabela, item_ids):
        raise RuntimeError('morreu ao promover')

    monkeypatch.setattr(rc._Diario, 'promover', promove_e_morre)

    with pytest.raises(RuntimeError, match='ao promover') as erro:
        await rc.executar(session, backup=tmp_path / 'b.json', lote=1)

    notas = ' '.join(erro.value.__notes__)
    assert '1 lote(s) de missões e 0 de comissionamentos concluídos' in notas


def test_diario_incompleto_e_recusado_dizendo_que_pode_ser_apagado(
    tmp_path, capsys
):
    """Criação interrompida (plano B, sem hard link): o arquivo existe mas
    não é um diário válido."""
    backup = tmp_path / 'b.json'
    backup.write_text('{"metadados": {"gerado_em": "2026-', encoding='utf-8')

    assert rc.main(['executar', '--backup', str(backup), '--sim']) != 0

    erro = capsys.readouterr().err
    assert 'já existe e não é um diário de reconciliação válido' in erro
    assert 'nenhuma escrita no banco' in erro
    assert 'pode ser apagado' in erro
    assert 'saída do simular' in erro
    assert 'outro caminho em --backup' in erro
    assert '--retomar' not in erro
    assert backup.read_text(encoding='utf-8').startswith('{"metadados"')


async def test_executar_recusa_diario_incompleto_com_a_mesma_orientacao(
    session, tmp_path
):
    backup = tmp_path / 'b.json'
    backup.write_text('{', encoding='utf-8')

    with pytest.raises(FileExistsError, match='pode ser apagado'):
        await rc.executar(session, backup=backup)

    assert backup.read_text(encoding='utf-8') == '{'


@pytest.mark.parametrize('acao', ['retomar', 'restaurar'])
def test_abrir_diario_invalido_nao_manda_apagar(acao, tmp_path, capsys):
    backup = tmp_path / 'b.json'
    backup.write_text('{', encoding='utf-8')
    argv = ['restaurar'] if acao == 'restaurar' else ['executar', '--retomar']

    assert rc.main([*argv, '--backup', str(backup), '--sim']) != 0

    erro = capsys.readouterr().err
    assert 'não é um diário de reconciliação válido' in erro
    assert 'JSON incompleto ou sem as chaves esperadas' in erro
    assert 'Não o apague nem o edite' in erro
    assert 'valores anteriores' in erro
    assert 'outro arquivo' in erro
    assert 'pode ser apagado' not in erro
    assert backup.read_text(encoding='utf-8') == '{'


def test_backup_que_e_pasta_sai_com_erro_de_argumento(tmp_path, capsys):
    codigo = rc.main(['executar', '--backup', str(tmp_path), '--sim'])

    assert codigo == 2
    erro = capsys.readouterr().err
    assert erro.startswith('erro:')
    assert 'Traceback' not in erro


@pytest.mark.parametrize('retomar', [False, True])
def test_backup_sem_leitura_sai_com_erro_de_argumento(
    retomar, tmp_path, monkeypatch, capsys
):
    backup = tmp_path / 'b.json'
    backup.write_text('{}', encoding='utf-8')

    def sem_leitura(self, *args, **kwargs):
        raise PermissionError(13, 'Permissão negada')

    monkeypatch.setattr(rc.Path, 'read_text', sem_leitura)
    argv = ['executar', '--backup', str(backup), '--sim']

    codigo = rc.main([*argv, '--retomar'] if retomar else argv)

    assert codigo == 2
    erro = capsys.readouterr().err
    assert erro.startswith('erro:')
    assert 'Permissão negada' in erro


def test_diario_valido_continua_orientando_a_retomar(tmp_path, capsys):
    backup = tmp_path / 'b.json'
    escrever_diario(backup)

    assert rc.main(['executar', '--backup', str(backup), '--sim']) != 0

    erro = capsys.readouterr().err
    assert '--retomar' in erro
    assert 'incompleto' not in erro


def test_cli_imprime_instrucao_ao_ser_cancelado(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(
        'DATABASE_URL', 'postgresql+asyncpg://u:SenhaSecreta123@h:5432/d'
    )

    async def cancelado(args, url):
        erro = asyncio.CancelledError()
        erro.add_note('1 lote(s) de missões concluído(s); use --retomar')
        raise erro

    monkeypatch.setattr(rc, '_rodar', cancelado)

    codigo = rc.main([
        'executar',
        '--backup',
        str(tmp_path / 'b.json'),
        '--sim',
    ])

    erro = capsys.readouterr().err
    assert codigo != 0
    assert '1 lote(s) de missões concluído(s); use --retomar' in erro


def test_criacao_sem_hard_link_cai_na_criacao_exclusiva(tmp_path, monkeypatch):
    def sem_link(origem, destino):
        raise OSError(errno.EPERM, 'sem hard link')

    monkeypatch.setattr(rc.os, 'link', sem_link)
    novo = tmp_path / 'novo.json'

    rc._gravar_duravel(novo, '{"ok": true}', novo=True)

    assert novo.read_text(encoding='utf-8') == '{"ok": true}'
    assert not list(tmp_path.glob('*.tmp'))
    existente = tmp_path / 'existente.json'
    existente.write_text('intocado', encoding='utf-8')
    with pytest.raises(FileExistsError):
        rc._gravar_duravel(existente, '{"ok": true}', novo=True)
    assert existente.read_text(encoding='utf-8') == 'intocado'
    assert not list(tmp_path.glob('*.tmp'))


async def test_diario_registra_o_banco_quando_informado(session, tmp_path):
    await montar_tres_missoes(session)
    backup = tmp_path / 'b.json'

    await rc.executar(session, backup=backup, banco='db.exemplo.com:5432/x')

    metadados = json.loads(backup.read_text(encoding='utf-8'))['metadados']
    assert metadados['banco'] == 'db.exemplo.com:5432/x'
    sem_banco = tmp_path / 'c.json'
    await rc.executar(session, backup=sem_banco)
    assert (
        'banco'
        not in json.loads(sem_banco.read_text(encoding='utf-8'))['metadados']
    )


@pytest.mark.parametrize('acao', ['restaurar', 'executar'])
def test_cli_recusa_diario_de_outro_banco(acao, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(
        'DATABASE_URL',
        'postgresql+asyncpg://u:SenhaSecreta123@db-atual.com:5432/fcontrol',
    )
    backup = tmp_path / 'b.json'
    escrever_diario(backup, banco='db-antigo.com:5432/fcontrol')

    async def nao_deve_rodar(args, url):
        raise AssertionError('não devia tocar o banco')

    monkeypatch.setattr(rc, '_rodar', nao_deve_rodar)
    argumentos = [acao, '--backup', str(backup), '--sim']
    if acao == 'executar':
        argumentos.append('--retomar')

    assert rc.main(argumentos) != 0

    erro = capsys.readouterr().err
    assert 'db-antigo.com:5432/fcontrol' in erro
    assert 'db-atual.com:5432/fcontrol' in erro
    assert 'SenhaSecreta123' not in erro


def test_cli_aceita_diario_do_mesmo_banco_ou_sem_registro(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv(
        'DATABASE_URL', 'postgresql+asyncpg://u:s@db-atual.com:5432/fcontrol'
    )
    chamadas = []

    async def sem_banco(args, url):
        chamadas.append(args.acao)
        return {'conflitos': [], 'ausentes': []}

    monkeypatch.setattr(rc, '_rodar', sem_banco)
    mesmo = tmp_path / 'mesmo.json'
    escrever_diario(mesmo, banco='db-atual.com:5432/fcontrol')
    sem_registro = tmp_path / 'sem.json'
    escrever_diario(sem_registro)

    for backup in (mesmo, sem_registro):
        argumentos = ['restaurar', '--backup', str(backup), '--sim']
        assert rc.main(argumentos) == 0
    assert chamadas == ['restaurar', 'restaurar']
    capsys.readouterr()


def test_cli_passa_o_banco_para_o_executar(tmp_path, monkeypatch):
    monkeypatch.setenv(
        'DATABASE_URL', 'postgresql+asyncpg://u:s@db-atual.com:5432/fcontrol'
    )
    recebido = {}

    async def executar_falso(session, **kwargs):
        recebido.update(kwargs)
        return {}

    monkeypatch.setattr(rc, 'executar', executar_falso)

    assert (
        rc.main(['executar', '--backup', str(tmp_path / 'b.json'), '--sim'])
        == 0
    )

    assert recebido['banco'] == 'db-atual.com:5432/fcontrol'
