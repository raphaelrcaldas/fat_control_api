"""Função única de cálculo de horas: `services/horas_voo.py`.

Chama o serviço direto com a sessão de teste. Regras em
`docs/dominio/cadastro-horas-anteriores.md`, "Regras de cálculo". A
'11gt' opera `C8` (kc-390) e `S8` (sim kc-390); a '1gt', `C1` (c-130).
"""

from datetime import date, time

import pytest
from sqlalchemy import event, select

from fcontrol_api.models.estatistica.esf_aer import EsforcoAereo
from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    Missao,
    OIEtapa,
    TipoMissao,
    TripEtapa,
)
from fcontrol_api.models.estatistica.horas_anteriores import (
    HorasAntCadastro,
    HorasAntLinha,
)
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.models.shared.funcoes import FuncaoUae
from fcontrol_api.services.horas_voo import (
    calcular_horas,
    etapas_da_pessoa,
    horas_no_ano_por_tripulante,
    janela_do_ano,
)
from tests.factories import TripFactory, UserFactory

pytestmark = pytest.mark.anyio

REF = date(2026, 12, 10)
C8 = '2870'  # kc-390
S8 = '9970'  # sim kc-390
C1 = '2470'  # c-130


@pytest.fixture
async def refs(session):
    esf = EsforcoAereo(
        tipo='AVIAO',
        modelo='KC-390',
        grupo='COMPREP',
        prog='PRPO',
        sub_prog=None,
        aplicacao=None,
    )
    tipo = TipoMissao(cod='ADT', desc='Adestramento')
    session.add_all([
        esf,
        tipo,
        Aeronave(matricula=C8, active=True, sit='DI', obs=None),
        Aeronave(matricula=S8, active=True, sit='DI', obs=None, projeto='S8'),
        Aeronave(matricula=C1, active=True, sit='DI', obs=None, projeto='C1'),
    ])
    await session.flush()
    return esf.id, tipo.id


async def nova_pessoa(session):
    """Militar com vínculo ativo na '11gt'; devolve (user_id, trip_id)."""
    user = UserFactory(unidade='11gt')
    session.add(user)
    await session.flush()
    trip = TripFactory(user_id=user.id, uae='11gt')
    session.add(trip)
    await session.flush()
    return user.id, trip.id


@pytest.fixture
async def pessoa(session):
    return await nova_pessoa(session)


@pytest.fixture
async def vinculo_1gt(session, pessoa):
    """A mesma pessoa, também tripulante na '1gt'."""
    user_id, _ = pessoa
    trip = TripFactory(user_id=user_id, uae='1gt', proj='c-130')
    session.add(trip)
    await session.flush()
    return trip.id


async def etapa(
    session,
    refs,
    vinculos,
    *,
    data,
    anv=C8,
    org='11gt',
    dep=time(10),
    arr=time(12),
    regimes=(),
):
    """Etapa numa missão de `org`; `vinculos` = [(trip_id, func), ...].

    `TripEtapa` inserido direto: permite tripular missão de outra
    organização e a mesma etapa por dois vínculos, que a API não monta.
    """
    missao = Missao(titulo='104', obs=None, uae=org, is_simulador=anv == S8)
    session.add(missao)
    await session.flush()
    voo = Etapa(
        missao_id=missao.id,
        obs=None,
        data=data,
        origem='SBGL',
        destino='SBBR',
        dep=dep,
        arr=arr,
        anv=anv,
        pousos=1,
        tow=None,
        pax=None,
        carga=None,
        comb=None,
        lub=None,
        nivel=None,
        sagem=True,
        parte1=True,
    )
    session.add(voo)
    await session.flush()
    session.add_all([
        TripEtapa(etapa_id=voo.id, trip_id=trip_id, func=func, func_bordo='AC')
        for trip_id, func in vinculos
    ])
    esf_id, tipo_id = refs
    session.add_all([
        OIEtapa(
            etapa_id=voo.id,
            esf_aer_id=esf_id,
            tvoo=minutos,
            reg=reg,
            tipo_missao_id=tipo_id,
        )
        for reg, minutos in regimes
    ])
    await session.flush()
    return voo.id


async def cadastrar(session, user_id, data_cadastro, *linhas):
    """Cabeçalho e linhas `(projeto, min_total, min_ano, ultimo_voo)`."""
    session.add(HorasAntCadastro(user_id=user_id, data_cadastro=data_cadastro))
    await session.flush()
    session.add_all([
        HorasAntLinha(
            user_id=user_id,
            projeto=projeto,
            min_total=total,
            min_ano=ano,
            ultimo_voo=ultimo,
        )
        for projeto, total, ano, ultimo in linhas
    ])
    await session.flush()


async def horas(session, user_id, ref=REF):
    return (await calcular_horas(session, [user_id], ref))[user_id]


def por_projeto(pessoa):
    return {p.projeto: p for p in pessoa.projetos}


# ── calcular_horas ──────────────────────────────────────────────


async def test_sem_cadastro_soma_so_as_etapas(session, refs, pessoa):
    user_id, trip_id = pessoa
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2025, 5, 1))
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 3, 1))
    # Depois da referência: não entra.
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 12, 11))

    resultado = await horas(session, user_id)
    assert resultado.estado == 'sem_cadastro'
    assert resultado.data_cadastro is None
    [c8] = resultado.projetos
    assert c8.projeto == 'C8'
    assert c8.modelo.upper() == 'KC-390'
    assert c8.is_sim is False
    assert (c8.saldo_total, c8.saldo_ano) == (0, 0)
    assert c8.etapas_total == 240
    assert c8.etapas_ano == 120
    assert c8.ultimo_voo == date(2026, 3, 1)


async def test_cadastro_soma_saldo_e_etapas_a_partir_da_data(
    session, refs, pessoa
):
    user_id, trip_id = pessoa
    await cadastrar(
        session, user_id, date(2026, 1, 1), ('C8', 60000, 0, date(2025, 12, 1))
    )
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 4, 1))

    resultado = await horas(session, user_id)
    assert resultado.estado == 'disponivel'
    assert resultado.data_cadastro == date(2026, 1, 1)
    c8 = por_projeto(resultado)['C8']
    assert c8.saldo_total == 60000
    assert c8.saldo_ano == 0
    assert c8.etapas_total == 120
    assert c8.etapas_ano == 120


async def test_fronteira_no_inicio_do_dia_do_cadastro(session, refs, pessoa):
    """Foco 3: a etapa do dia do cadastro soma; a da véspera não."""
    user_id, trip_id = pessoa
    await cadastrar(session, user_id, date(2026, 7, 1))
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 6, 30))
    await etapa(
        session,
        refs,
        [(trip_id, 'pil')],
        data=date(2026, 7, 1),
        arr=time(11),
    )

    c8 = por_projeto(await horas(session, user_id))['C8']
    assert c8.etapas_total == 60
    assert c8.etapas_ano == 60
    assert c8.ultimo_voo == date(2026, 7, 1)


async def test_etapa_do_proprio_dia_de_ref_soma(session, refs, pessoa):
    """`ref` é inclusiva: a etapa do próprio dia entra; a do dia seguinte,
    não."""
    user_id, trip_id = pessoa
    await etapa(session, refs, [(trip_id, 'pil')], data=REF)
    await etapa(
        session,
        refs,
        [(trip_id, 'pil')],
        data=date(2026, 12, 11),
        arr=time(11),
    )

    c8 = por_projeto(await horas(session, user_id))['C8']
    assert c8.etapas_total == 120
    assert c8.etapas_ano == 120
    assert c8.ultimo_voo == REF


@pytest.mark.parametrize(
    ('ref', 'saldo_ano'),
    [(date(2026, 12, 10), 600), (date(2027, 2, 1), 0)],
)
async def test_saldo_ano_so_no_ano_do_cadastro(
    session, refs, pessoa, ref, saldo_ano
):
    user_id, _ = pessoa
    await cadastrar(
        session,
        user_id,
        date(2026, 7, 1),
        ('C8', 60000, 600, date(2026, 6, 1)),
    )
    c8 = por_projeto(await horas(session, user_id, ref))['C8']
    assert c8.saldo_total == 60000
    assert c8.saldo_ano == saldo_ano


async def test_duas_organizacoes_somam_e_etapa_dupla_conta_uma_vez(
    session, refs, pessoa, vinculo_1gt
):
    """Foco 2: cada organização conta; a etapa nos dois vínculos, uma vez."""
    user_id, trip_id = pessoa
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 3, 1))
    await etapa(
        session,
        refs,
        [(vinculo_1gt, 'pil')],
        data=date(2026, 3, 2),
        anv=C1,
        org='1gt',
    )
    await etapa(
        session,
        refs,
        [(trip_id, 'pil'), (vinculo_1gt, 'mc')],
        data=date(2026, 3, 3),
    )

    projetos = por_projeto(await horas(session, user_id))
    assert projetos['C8'].etapas_total == 240
    assert projetos['C1'].etapas_total == 120
    assert projetos['C1'].modelo.upper() == 'C-130'


async def test_tvoo_somado_passa_de_smallint(session, refs, pessoa):
    """`Etapa.tvoo` é smallint; a soma não pode estourar em 32767."""
    user_id, trip_id = pessoa
    for dia in range(1, 25):
        await etapa(
            session,
            refs,
            [(trip_id, 'pil')],
            data=date(2026, 1, dia),
            dep=time(0),
            arr=time(23, 55),
        )
    c8 = por_projeto(await horas(session, user_id))['C8']
    assert c8.etapas_total == 24 * 1435
    assert c8.etapas_total > 32767


async def test_ref_anterior_ao_cadastro_e_indisponivel(session, refs, pessoa):
    """Foco 4: estado `indisponivel`, nunca um número."""
    user_id, trip_id = pessoa
    await cadastrar(
        session,
        user_id,
        date(2026, 7, 1),
        ('C8', 60000, 600, date(2026, 6, 1)),
    )
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 6, 1))

    resultado = await horas(session, user_id, date(2026, 6, 30))
    assert resultado.estado == 'indisponivel'
    assert resultado.data_cadastro == date(2026, 7, 1)
    assert resultado.projetos == []


async def test_projeto_so_com_linha_e_projeto_so_com_etapa(
    session, refs, pessoa
):
    user_id, trip_id = pessoa
    await cadastrar(
        session, user_id, date(2026, 1, 1), ('C1', 9000, 0, date(2025, 3, 1))
    )
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 2, 1))

    resultado = await horas(session, user_id)
    projetos = por_projeto(resultado)
    assert set(projetos) == {'C1', 'C8'}
    c1, c8 = projetos['C1'], projetos['C8']
    assert (c1.saldo_total, c1.etapas_total) == (9000, 0)
    assert c1.ultimo_voo == date(2025, 3, 1)
    assert (c8.saldo_total, c8.etapas_total) == (0, 120)
    assert c8.ultimo_voo == date(2026, 2, 1)


async def test_projetos_ordenados_por_simulador_e_modelo(
    session, refs, pessoa
):
    user_id, trip_id = pessoa
    await cadastrar(session, user_id, date(2026, 1, 1))
    for anv in (S8, C8, C1):
        await etapa(
            session, refs, [(trip_id, 'pil')], data=date(2026, 2, 1), anv=anv
        )
    resultado = await horas(session, user_id)
    assert [p.projeto for p in resultado.projetos] == ['C1', 'C8', 'S8']
    assert [p.is_sim for p in resultado.projetos] == [False, False, True]


@pytest.mark.parametrize(
    ('ultimo_cadastro', 'data_etapa', 'esperado'),
    [
        pytest.param(
            date(2025, 12, 20),
            date(2026, 3, 1),
            date(2026, 3, 1),
            id='etapa_mais_recente',
        ),
        pytest.param(
            date(2025, 12, 20),
            date(2026, 12, 11),
            date(2025, 12, 20),
            id='cadastro_mais_recente',
        ),
    ],
)
async def test_ultimo_voo_o_maior_entre_etapa_e_cadastro(
    session, refs, pessoa, ultimo_cadastro, data_etapa, esperado
):
    """Etapa depois da referência não conta: o do cadastro prevalece."""
    user_id, trip_id = pessoa
    await cadastrar(
        session, user_id, date(2026, 1, 1), ('C8', 60000, 0, ultimo_cadastro)
    )
    await etapa(session, refs, [(trip_id, 'pil')], data=data_etapa)
    c8 = por_projeto(await horas(session, user_id))['C8']
    assert c8.ultimo_voo == esperado


async def test_ultimo_voo_ignora_etapa_anterior_ao_cadastro(
    session, refs, pessoa
):
    """A etapa absorvida no saldo não concorre, mesmo mais recente que o
    `ultimo_voo` da linha."""
    user_id, trip_id = pessoa
    await cadastrar(
        session,
        user_id,
        date(2026, 7, 1),
        ('C8', 60000, 600, date(2026, 5, 1)),
    )
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 6, 15))

    c8 = por_projeto(await horas(session, user_id))['C8']
    assert c8.etapas_total == 0
    assert c8.ultimo_voo == date(2026, 5, 1)


async def test_lote_duas_pessoas_na_mesma_etapa_cada_uma_recebe_o_tvoo(
    session, refs
):
    um, um_trip = await nova_pessoa(session)
    outro, outro_trip = await nova_pessoa(session)
    await etapa(
        session,
        refs,
        [(um_trip, 'pil'), (outro_trip, 'mc')],
        data=date(2026, 2, 1),
    )

    resultado = await calcular_horas(session, [um, outro], REF)
    for user_id in (um, outro):
        [c8] = resultado[user_id].projetos
        assert c8.etapas_total == 120
        assert c8.etapas_ano == 120


async def test_lote_vazio_nao_consulta(session):
    consultas = []

    def contar(*_):
        consultas.append(1)

    motor = session.bind.engine.sync_engine
    event.listen(motor, 'before_cursor_execute', contar)
    try:
        assert await calcular_horas(session, [], REF) == {}
    finally:
        event.remove(motor, 'before_cursor_execute', contar)
    assert consultas == []


async def test_lote_cada_pessoa_no_seu_estado(session, refs):
    sem, sem_trip = await nova_pessoa(session)
    disp, _ = await nova_pessoa(session)
    indisp, _ = await nova_pessoa(session)
    inexistente = 2_000_000_000
    await etapa(session, refs, [(sem_trip, 'pil')], data=date(2026, 2, 1))
    await cadastrar(
        session, disp, date(2026, 1, 1), ('C8', 60000, 0, date(2025, 12, 1))
    )
    await cadastrar(session, indisp, date(2026, 12, 11))

    resultado = await calcular_horas(
        session, [sem, disp, indisp, inexistente], REF
    )
    assert list(resultado) == [sem, disp, indisp, inexistente]
    assert resultado[sem].estado == 'sem_cadastro'
    assert resultado[sem].projetos[0].etapas_total == 120
    assert resultado[disp].estado == 'disponivel'
    assert resultado[disp].projetos[0].saldo_total == 60000
    assert resultado[indisp].estado == 'indisponivel'
    assert resultado[indisp].projetos == []
    # Pessoa que não existe em tabela nenhuma: sem cadastro, sem projetos.
    assert resultado[inexistente].estado == 'sem_cadastro'
    assert resultado[inexistente].data_cadastro is None
    assert resultado[inexistente].projetos == []


async def test_lote_faz_numero_fixo_de_consultas(session, refs):
    """Uma pessoa ou três: mesmo número de consultas, nunca uma por pessoa."""
    pessoas = [await nova_pessoa(session) for _ in range(3)]
    for user_id, trip_id in pessoas:
        await cadastrar(
            session,
            user_id,
            date(2026, 1, 1),
            ('C8', 60000, 0, date(2025, 12, 1)),
        )
        await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 2, 1))

    consultas = []

    def contar(*_):
        consultas.append(1)

    motor = session.bind.engine.sync_engine
    event.listen(motor, 'before_cursor_execute', contar)
    try:
        await calcular_horas(session, [pessoas[0][0]], REF)
        uma = len(consultas)
        consultas.clear()
        await calcular_horas(session, [u for u, _ in pessoas], REF)
        tres = len(consultas)
    finally:
        event.remove(motor, 'before_cursor_execute', contar)
    assert uma == tres == 1


# ── janela_do_ano ───────────────────────────────────────────────

HOJE = date(2026, 12, 21)


async def test_janela_sem_cadastro(session, pessoa):
    user_id, _ = pessoa
    janela = await janela_do_ano(session, user_id, 2025, HOJE)
    assert janela.disponivel is True
    assert janela.data_cadastro is None
    assert (janela.inicio, janela.fim) == (
        date(2025, 1, 1),
        date(2025, 12, 31),
    )
    assert janela.saldos == []


async def test_janela_no_ano_do_cadastro(session, pessoa):
    user_id, _ = pessoa
    await cadastrar(
        session,
        user_id,
        date(2026, 7, 1),
        ('C8', 60000, 600, date(2026, 6, 1)),
        ('S8', 3000, 0, date(2025, 11, 3)),
        ('C1', 9000, 300, date(2026, 2, 1)),
    )
    janela = await janela_do_ano(session, user_id, 2026, HOJE)
    assert janela.disponivel is True
    assert janela.data_cadastro == date(2026, 7, 1)
    # `fim` limitado por hoje.
    assert (janela.inicio, janela.fim) == (date(2026, 7, 1), HOJE)
    assert [
        (s.projeto, s.min_ano, s.ultimo_voo, s.is_sim) for s in janela.saldos
    ] == [
        ('C1', 300, date(2026, 2, 1), False),
        ('C8', 600, date(2026, 6, 1), False),
    ]
    assert janela.saldos[1].modelo.upper() == 'KC-390'


async def test_janela_em_ano_posterior_ao_cadastro(session, pessoa):
    user_id, _ = pessoa
    await cadastrar(
        session,
        user_id,
        date(2025, 7, 1),
        ('C8', 60000, 600, date(2025, 6, 1)),
    )
    janela = await janela_do_ano(session, user_id, 2026, HOJE)
    assert janela.disponivel is True
    assert janela.data_cadastro == date(2025, 7, 1)
    assert (janela.inicio, janela.fim) == (date(2026, 1, 1), HOJE)
    assert janela.saldos == []


async def test_janela_em_ano_anterior_ao_cadastro(session, pessoa):
    user_id, _ = pessoa
    await cadastrar(
        session,
        user_id,
        date(2026, 7, 1),
        ('C8', 60000, 600, date(2026, 6, 1)),
    )
    janela = await janela_do_ano(session, user_id, 2025, HOJE)
    assert janela.disponivel is False
    assert janela.data_cadastro == date(2026, 7, 1)
    assert (janela.inicio, janela.fim) == (
        date(2025, 1, 1),
        date(2025, 12, 31),
    )
    assert janela.saldos == []


async def test_janela_em_ano_futuro_fica_com_inicio_depois_do_fim(
    session, pessoa
):
    """Sem regra inventada: `fim` é hoje e fica antes de `inicio`."""
    user_id, _ = pessoa
    janela = await janela_do_ano(session, user_id, 2027, HOJE)
    assert janela.disponivel is True
    assert (janela.inicio, janela.fim) == (date(2027, 1, 1), HOJE)
    assert janela.inicio > janela.fim


# ── etapas_da_pessoa ────────────────────────────────────────────


async def test_etapas_da_pessoa_todas_as_organizacoes_uma_linha_por_etapa(
    session, refs, pessoa, vinculo_1gt
):
    user_id, trip_id = pessoa
    sim = await etapa(
        session,
        refs,
        [(trip_id, 'pil'), (vinculo_1gt, 'mc')],
        data=date(2026, 3, 1),
        anv=S8,
        regimes=(('d', 60), ('n', 30), ('v', 30)),
    )
    outra = await etapa(
        session,
        refs,
        [(vinculo_1gt, 'pil')],
        data=date(2026, 3, 2),
        anv=C1,
        org='1gt',
    )
    # Fora da janela.
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 2, 28))

    rows = (
        await session.execute(
            etapas_da_pessoa(user_id, date(2026, 3, 1), date(2026, 3, 31))
        )
    ).all()
    por_id = {r.id: r for r in rows}
    assert len(rows) == 2
    assert set(por_id) == {sim, outra}
    linha = por_id[sim]
    assert linha.tvoo == 120
    assert linha.is_simulador is True
    assert linha.projeto == 'S8'
    assert linha.proj_is_sim is True
    assert (linha.diurno, linha.noturno, linha.nvg) == (60, 30, 30)
    assert por_id[outra].projeto == 'C1'
    assert (por_id[outra].diurno, por_id[outra].nvg) == (0, 0)
    assert 'func' not in rows[0]._fields


async def test_etapas_da_pessoa_sem_piso(session, refs, pessoa):
    user_id, trip_id = pessoa
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2024, 1, 1))
    rows = (await session.execute(etapas_da_pessoa(user_id, None, REF))).all()
    assert [r.data for r in rows] == [date(2024, 1, 1)]


async def test_etapas_da_pessoa_com_funcoes(
    session, refs, pessoa, vinculo_1gt
):
    """Uma linha por etapa e função; nome personalizado da '11gt'."""
    user_id, trip_id = pessoa
    local = await session.scalar(
        select(FuncaoUae).where(
            FuncaoUae.uae == '11gt', FuncaoUae.func_cod == 'lm'
        )
    )
    local.nome_custom = 'Mestre de cargas local'
    outra = await session.scalar(
        select(FuncaoUae).where(
            FuncaoUae.uae == '1gt', FuncaoUae.func_cod == 'pil'
        )
    )
    outra.nome_custom = 'Nome de outra unidade'
    # Duas funções na mesma etapa (pelo mesmo vínculo).
    duas = await etapa(
        session,
        refs,
        [(trip_id, 'lm'), (trip_id, 'pil')],
        data=date(2026, 3, 1),
    )
    # Mesma função pelos dois vínculos: uma linha só.
    dupla = await etapa(
        session,
        refs,
        [(trip_id, 'pil'), (vinculo_1gt, 'pil')],
        data=date(2026, 3, 2),
    )

    rows = (
        await session.execute(
            etapas_da_pessoa(user_id, None, REF, funcoes_de='11gt')
        )
    ).all()
    assert sorted((r.id, r.func, r.nome) for r in rows) == sorted([
        (duas, 'lm', 'Mestre de cargas local'),
        (duas, 'pil', 'Piloto'),
        (dupla, 'pil', 'Piloto'),
    ])


async def test_etapas_da_pessoa_funcao_que_a_organizacao_nao_opera(
    session, refs, pessoa, vinculo_1gt
):
    """Função sem `FuncaoUae` na organização pedida: a linha aparece com o
    nome padrão; código fora do catálogo, com o próprio código."""
    user_id, trip_id = pessoa
    await session.delete(
        await session.scalar(
            select(FuncaoUae).where(
                FuncaoUae.uae == '11gt', FuncaoUae.func_cod == 'mc'
            )
        )
    )
    await session.flush()
    voo = await etapa(
        session,
        refs,
        [(vinculo_1gt, 'mc'), (trip_id, 'zz')],
        data=date(2026, 3, 1),
    )

    rows = (
        await session.execute(
            etapas_da_pessoa(user_id, None, REF, funcoes_de='11gt')
        )
    ).all()
    assert sorted((r.id, r.func, r.nome) for r in rows) == [
        (voo, 'mc', 'Mecânico'),
        (voo, 'zz', 'zz'),
    ]


async def test_cadastro_sem_linha_nem_etapa_fica_disponivel(session, pessoa):
    """Cabeçalho sozinho: saldo zero em tudo, mas não `sem_cadastro`."""
    user_id, _ = pessoa
    await cadastrar(session, user_id, date(2026, 1, 1))

    resultado = await horas(session, user_id)
    assert resultado.estado == 'disponivel'
    assert resultado.data_cadastro == date(2026, 1, 1)
    assert resultado.projetos == []


# ── horas_no_ano_por_tripulante ─────────────────────────────────


async def no_ano(session, trip_ids, ano=2026, hoje=REF, **kwargs):
    opcoes = {'posicoes': None, 'com_saldo': True, **kwargs}
    return await horas_no_ano_por_tripulante(
        session, trip_ids, ano, hoje, **opcoes
    )


async def test_no_ano_dois_vinculos_contam_a_etapa_uma_vez(
    session, refs, pessoa, vinculo_1gt
):
    """A etapa com os dois vínculos a bordo conta uma vez; cada vínculo
    pedido recebe as horas da pessoa no SEU projeto (kc-390 e c-130)."""
    _, trip_id = pessoa
    await etapa(
        session,
        refs,
        [(trip_id, 'pil'), (vinculo_1gt, 'mc')],
        data=date(2026, 3, 1),
    )
    await etapa(
        session,
        refs,
        [(vinculo_1gt, 'pil')],
        data=date(2026, 3, 2),
        anv=C1,
        org='1gt',
        arr=time(11),
    )

    assert await no_ano(session, [trip_id, vinculo_1gt]) == {
        trip_id: 120,
        vinculo_1gt: 60,
    }


async def test_no_ano_para_em_hoje_e_no_fim_do_ano(session, refs, pessoa):
    _, trip_id = pessoa
    for data in (date(2025, 12, 31), date(2026, 12, 10), date(2026, 12, 11)):
        await etapa(session, refs, [(trip_id, 'pil')], data=data)

    assert await no_ano(session, [trip_id]) == {trip_id: 120}
    assert await no_ano(session, [trip_id], ano=2025) == {trip_id: 120}


async def test_no_ano_posicoes_e_saldo_sao_opcoes(session, refs, pessoa):
    user_id, trip_id = pessoa
    await cadastrar(session, user_id, date(2026, 1, 1), ('C8', 600, 600, None))
    # `etapa` grava `func_bordo='AC'`.
    await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 3, 1))

    assert await no_ano(session, [trip_id], posicoes=['AC']) == {trip_id: 720}
    assert await no_ano(session, [trip_id], posicoes=['1P']) == {trip_id: 600}
    assert await no_ano(session, [trip_id], com_saldo=False) == {trip_id: 120}


async def test_no_ano_lote_faz_numero_fixo_de_consultas(session, refs):
    pessoas = [await nova_pessoa(session) for _ in range(3)]
    trips = [trip_id for _, trip_id in pessoas]
    for user_id, trip_id in pessoas:
        await cadastrar(
            session, user_id, date(2026, 1, 1), ('C8', 600, 600, None)
        )
        await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 2, 1))

    consultas = []

    def contar(*_):
        consultas.append(1)

    motor = session.bind.engine.sync_engine
    event.listen(motor, 'before_cursor_execute', contar)
    try:
        assert await no_ano(session, []) == {}
        assert consultas == []
        await no_ano(session, trips[:1])
        uma = len(consultas)
        consultas.clear()
        resultado = await no_ano(session, [*trips, 2_000_000_000])
        tres = len(consultas)
    finally:
        event.remove(motor, 'before_cursor_execute', contar)
    assert uma == tres == 1
    assert resultado == {**dict.fromkeys(trips, 720), 2_000_000_000: 0}


async def test_no_ano_etapas_de_mesma_duracao_contam_cada_uma(
    session, refs, pessoa
):
    """A deduplicação é por etapa: `tvoo` igual não funde duas etapas."""
    _, trip_id = pessoa
    for dia in (1, 2):
        await etapa(session, refs, [(trip_id, 'pil')], data=date(2026, 3, dia))

    assert await no_ano(session, [trip_id]) == {trip_id: 240}
