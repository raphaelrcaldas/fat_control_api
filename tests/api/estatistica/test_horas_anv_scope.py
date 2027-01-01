"""Isolamento cross-org do endpoint GET /estatistica/horas-anv.

Três dimensões de escopo, todas exercitadas aqui:

- **Frota**: a org só enxerga aeronaves dos projetos que opera
  (`Aeronave.projeto ∈ TenantProjeto(uae=org)`). Nos seeds, '11gt' opera
  C8 (kc-390) e '1gt' opera C1 (c-130).
- **Horas**: as horas de uma aeronave são só as das etapas voadas em
  missões DA org (`Missao.uae == active_org`). Uma aeronave da frota da org
  voada numa missão de outra org não soma horas para ela.
- **Esforço aéreo**: etapa sem OI não soma. O quadro mede a produção
  imputada ao esforço aéreo da unidade, não o horímetro da célula — outro
  esquadrão voa a mesma frota, e essas horas não são produção daqui.
"""

from datetime import date, datetime, time, timedelta, timezone
from http import HTTPStatus

import pytest

from fcontrol_api.models.estatistica.esf_aer import EsforcoAereo
from fcontrol_api.models.estatistica.etapa import (
    Etapa,
    Missao,
    OIEtapa,
    TipoMissao,
)
from fcontrol_api.models.security.resources import UserRole
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.routers.estatistica import horas_anv

pytestmark = pytest.mark.anyio

URL = '/estatistica/horas-anv/'
ANO = 2025


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
async def refs(session):
    """EsforcoAereo + TipoMissao para compor os OIs."""
    esf = EsforcoAereo(
        tipo='AVIAO',
        modelo='C-105',
        grupo='COMPREP',
        prog='PRPO',
        sub_prog=None,
        aplicacao=None,
    )
    tipo = TipoMissao(cod='ADT', desc='Adestramento')
    session.add_all([esf, tipo])
    await session.flush()
    await session.commit()
    return esf.id, tipo.id


async def _mk_etapa(session, missao_id, *, anv, tvoo_min, oi=None, ano=ANO):
    """Cria uma etapa; tvoo é coluna computada de (arr - dep).

    `oi` é o par `(esf_aer_id, tipo_missao_id)`. Passar `None` cria a
    etapa SEM esforço aéreo imputado — que o endpoint ignora.
    """
    etapa = Etapa(
        missao_id=missao_id,
        obs=None,
        data=date(ano, 1, 1),
        origem='SBGL',
        destino='SBGL',
        dep=time(10, 0),
        arr=time(10 + tvoo_min // 60, tvoo_min % 60),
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
    session.add(etapa)
    await session.flush()

    if oi is not None:
        esf_id, tipo_id = oi
        session.add(
            OIEtapa(
                etapa_id=etapa.id,
                esf_aer_id=esf_id,
                tvoo=tvoo_min,
                reg='d',
                tipo_missao_id=tipo_id,
            )
        )
        await session.flush()
    return etapa


@pytest.fixture
async def cenario(session, refs):
    """Frota e etapas das duas orgs, todas com esforço aéreo imputado.

    - '2850' (projeto C8) → frota da '11gt'.
    - '2860' (projeto C1) → frota da '1gt'.
    - '2850' é voada por uma missão '11gt' (60 min) E por uma '1gt'
      (120 min) — cenário de vazamento de horas.
    - '2860' é voada por uma missão '1gt' (90 min).
    """
    session.add_all([
        Aeronave(matricula='2850', active=True, sit='DI', obs=None),
        Aeronave(
            matricula='2860', active=True, sit='DI', obs=None, projeto='C1'
        ),
    ])

    mis_11 = Missao(titulo=None, obs=None, uae='11gt')
    mis_1a = Missao(titulo=None, obs=None, uae='1gt')
    mis_1b = Missao(titulo=None, obs=None, uae='1gt')
    session.add_all([mis_11, mis_1a, mis_1b])
    await session.flush()

    await _mk_etapa(session, mis_11.id, anv='2850', tvoo_min=60, oi=refs)
    await _mk_etapa(session, mis_1a.id, anv='2850', tvoo_min=120, oi=refs)
    await _mk_etapa(session, mis_1b.id, anv='2860', tvoo_min=90, oi=refs)
    await session.commit()


async def test_sem_org_ativa_retorna_400(client, token_sistema):
    """Sem org ativa no token_sistema (contexto sem lente) → 400."""
    resp = await client.get(
        URL, params={'ano_ref': ANO}, headers=_auth(token_sistema)
    )
    assert resp.status_code == HTTPStatus.BAD_REQUEST


async def test_org_ve_so_frota_e_horas_da_propria_org(client, cenario, token):
    """'11gt' vê só a '2850' (C8) e só as horas da própria missão (60)."""
    resp = await client.get(URL, params={'ano_ref': ANO}, headers=_auth(token))
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']

    matriculas = {item['matricula'] for item in data['items']}
    assert matriculas == {'2850'}  # '2860' (C1) é da frota da '1gt'

    row = next(i for i in data['items'] if i['matricula'] == '2850')
    # 60 (missão '11gt') e NÃO 180 — a etapa de 120 min é de missão '1gt'.
    assert row['total_tvoo'] == 60
    assert data['total_tvoo'] == 60


async def test_outra_org_nao_ve_frota_nem_horas_alheias(
    client, session, cenario, users, make_org_token
):
    """'1gt' vê só a '2860'; '2850' (C8) fica fora mesmo tendo voado p/ ela."""
    _, other = users
    # Admin da '1gt': o vínculo sem org que o factory cria não passa no gate.
    session.add(UserRole(user_id=other.id, role_id=1, organizacao_id='1gt'))
    await session.commit()
    token_1gt = await make_org_token(other, active_org='1gt')

    resp = await client.get(
        URL, params={'ano_ref': ANO}, headers=_auth(token_1gt)
    )
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']

    matriculas = {item['matricula'] for item in data['items']}
    assert matriculas == {'2860'}

    row = next(i for i in data['items'] if i['matricula'] == '2860')
    assert row['total_tvoo'] == 90
    assert data['total_tvoo'] == 90


async def test_etapa_sem_oi_nao_soma_horas(client, session, refs, token):
    """Etapa sem esforço aéreo imputado fica fora do quadro.

    Outro esquadrão voa a mesma frota: essas horas existem na célula,
    mas não são produção desta unidade. Aeronave só com etapa sem OI
    não conta como quem voou (ver o teste do ano anterior).
    """
    session.add(Aeronave(matricula='2850', active=True, sit='DI', obs=None))
    missao = Missao(titulo=None, obs=None, uae='11gt')
    session.add(missao)
    await session.flush()

    await _mk_etapa(session, missao.id, anv='2850', tvoo_min=60, oi=refs)
    await _mk_etapa(session, missao.id, anv='2850', tvoo_min=120, oi=None)
    await session.commit()

    resp = await client.get(URL, params={'ano_ref': ANO}, headers=_auth(token))
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']

    row = next(i for i in data['items'] if i['matricula'] == '2850')
    # 60, e não 180: a etapa de 120 min não tem OI.
    assert row['total_tvoo'] == 60
    assert row['total_pousos'] == 1
    assert data['total_tvoo'] == 60


async def test_ano_corrente_lista_ativas_e_inativa_que_voou(
    client, session, refs, token
):
    """No ano corrente a frota ativa aparece mesmo zerada; a inativa, só
    se voou — senão o ano perderia a produção dela."""
    ano = datetime.now(timezone.utc).year
    session.add_all([
        Aeronave(matricula='2850', active=True, sit='DI', obs=None),
        Aeronave(matricula='2851', active=False, sit='DI', obs=None),
        Aeronave(matricula='2852', active=False, sit='DI', obs=None),
    ])
    missao = Missao(titulo=None, obs=None, uae='11gt')
    session.add(missao)
    await session.flush()

    # A '2851' voou no ano; a '2852' não voou nada.
    await _mk_etapa(
        session, missao.id, anv='2851', tvoo_min=60, oi=refs, ano=ano
    )
    await session.commit()

    resp = await client.get(URL, params={'ano_ref': ano}, headers=_auth(token))
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']

    horas = {i['matricula']: i['total_tvoo'] for i in data['items']}
    assert horas == {'2850': 0, '2851': 60}  # a '2852' fica de fora


async def test_ano_anterior_so_lista_quem_voou_naquele_ano(
    client, session, refs, token
):
    """Num ano anterior só tem linha quem voou nele, ativa ou não. Ativa
    sem voo fica fora, e não contam etapa sem OI, de outro ano ou de
    missão de outra org."""
    session.add_all([
        Aeronave(matricula='2850', active=True, sit='DI', obs=None),
        Aeronave(matricula='2851', active=False, sit='DI', obs=None),
        Aeronave(matricula='2852', active=True, sit='DI', obs=None),
        Aeronave(matricula='2853', active=True, sit='DI', obs=None),
        Aeronave(matricula='2854', active=True, sit='DI', obs=None),
        Aeronave(matricula='2855', active=True, sit='DI', obs=None),
    ])
    missao = Missao(titulo=None, obs=None, uae='11gt')
    missao_1gt = Missao(titulo=None, obs=None, uae='1gt')
    session.add_all([missao, missao_1gt])
    await session.flush()

    await _mk_etapa(session, missao.id, anv='2850', tvoo_min=90, oi=refs)
    await _mk_etapa(session, missao.id, anv='2851', tvoo_min=60, oi=refs)
    await _mk_etapa(session, missao.id, anv='2853', tvoo_min=60, oi=None)
    await _mk_etapa(
        session, missao.id, anv='2854', tvoo_min=60, oi=refs, ano=ANO - 1
    )
    await _mk_etapa(session, missao_1gt.id, anv='2855', tvoo_min=60, oi=refs)
    # A '2850' voou também no ano antes: essas horas não somam neste.
    await _mk_etapa(
        session, missao.id, anv='2850', tvoo_min=30, oi=refs, ano=ANO - 1
    )
    await session.commit()

    resp = await client.get(URL, params={'ano_ref': ANO}, headers=_auth(token))
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']

    horas = {i['matricula']: i['total_tvoo'] for i in data['items']}
    assert horas == {'2850': 90, '2851': 60}


async def test_virada_do_ano_segue_o_dia_zulu(
    client, session, token, monkeypatch
):
    """21h36 de 31/12 em Brasília já é o ano seguinte em Zulu: o ano que
    acabou é anterior, e a ativa sem voo sai dele."""
    session.add(Aeronave(matricula='2850', active=True, sit='DI', obs=None))
    await session.commit()

    class Relogio(datetime):
        """Servidor em Brasília. O `tz_offset` do freezegun não serve:
        desloca também o `now(timezone.utc)`."""

        @classmethod
        def now(cls, tz=None):
            agora = datetime(ANO + 1, 1, 1, 0, 36, tzinfo=timezone.utc)
            brasilia = timezone(timedelta(hours=-3))
            return agora.astimezone(tz or brasilia)

    monkeypatch.setattr(horas_anv, 'datetime', Relogio)

    async def matriculas(ano):
        resp = await client.get(
            URL, params={'ano_ref': ano}, headers=_auth(token)
        )
        return [i['matricula'] for i in resp.json()['data']['items']]

    assert await matriculas(ANO) == []
    assert await matriculas(ANO + 1) == ['2850']


async def test_ano_futuro_lista_a_frota_ativa(client, session, token):
    session.add(Aeronave(matricula='2850', active=True, sit='DI', obs=None))
    await session.commit()

    resp = await client.get(
        URL,
        params={'ano_ref': datetime.now(timezone.utc).year + 1},
        headers=_auth(token),
    )

    assert [i['matricula'] for i in resp.json()['data']['items']] == ['2850']


async def test_ano_fora_da_faixa_responde_422(client, token):
    resp = await client.get(
        URL, params={'ano_ref': 2_147_483_648}, headers=_auth(token)
    )
    assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test_aeronave_de_projeto_simulador_fica_fora(
    client, session, refs, token
):
    """O simulador é do projeto S8, que a '11gt' também opera: a '2859'
    é da frota dela, mas não é aeronave e não entra no quadro."""
    session.add_all([
        Aeronave(matricula='2850', active=True, sit='DI', obs=None),
        Aeronave(
            matricula='2859', active=True, sit='DI', obs=None, projeto='S8'
        ),
    ])
    missao = Missao(titulo=None, obs=None, uae='11gt')
    session.add(missao)
    await session.flush()

    await _mk_etapa(session, missao.id, anv='2850', tvoo_min=60, oi=refs)
    await _mk_etapa(session, missao.id, anv='2859', tvoo_min=120, oi=refs)
    await session.commit()

    resp = await client.get(URL, params={'ano_ref': ANO}, headers=_auth(token))
    assert resp.status_code == HTTPStatus.OK
    data = resp.json()['data']

    assert {i['matricula'] for i in data['items']} == {'2850'}
    assert data['total_tvoo'] == 60
