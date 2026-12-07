"""`ActiveOrg` revalida a org ativa do token a cada requisição.

O token carrega a org por até `ACCESS_TOKEN_EXPIRE_MINUTES`; se o vínculo
(ou, no FatBird, a lotação) some nesse intervalo, a rota escopada por org
responde 403 `ORG_ACCESS_REVOKED` — código de contrato com os fronts, que se
recuperam com `POST /auth/refresh_token`.

As rotas de prova da revalidação em si só têm `ActiveOrg`:
`GET /config/funcoes` e `GET /ops/aeronaves/`. Quando o gate de permissão
vem antes do `ActiveOrg` (`dependencies=[...]` no decorator), é o
`permission_checker` que, ao negar, confere a org e responde o mesmo código:
`GET /ops/om/{id}/logs` (gate no decorator) e `GET /users/`
(`ActiveOrgOptional`). Os testes afirmam sempre a `message`, nunca só o
status.
"""

import base64
from http import HTTPStatus

import pytest
from jwt import decode
from sqlalchemy import delete

from fcontrol_api.enums.notificacao import NotifAudiencia, NotifEscopo
from fcontrol_api.models.security.resources import UserRole
from fcontrol_api.models.shared.notificacao import Notificacao
from fcontrol_api.security import settings
from tests.factories import TripFactory

pytestmark = pytest.mark.anyio

REVOGADO = 'ORG_ACCESS_REVOKED'
NEGADO_OM = 'Permissão negada: ops.ordem_missao.view'
URL_OM_LOGS = '/ops/om/1/logs'
URL_SISTEMA = '/admin/cleanup/preview'


def _auth(token: str) -> dict:
    return {'Authorization': f'Bearer {token}'}


async def _vinculos(session, user, *orgs):
    """Vínculo não-admin (role 2) do usuário em cada org."""
    session.add_all([
        UserRole(user_id=user.id, role_id=2, organizacao_id=org)
        for org in orgs
    ])
    await session.commit()


async def _revogado(client, token, url='/config/funcoes'):
    response = await client.get(url, headers=_auth(token))
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == REVOGADO


async def test_rota_sem_gate_nega_org_sem_vinculo(
    client, users, session, make_org_token
):
    _, other = users
    await _vinculos(session, other, '1gt')

    token_11gt = await make_org_token(other, ensure_role=False)
    await _revogado(client, token_11gt)

    # Controle positivo: a mesma rota, na org em que o vínculo existe.
    token_1gt = await make_org_token(
        other, active_org='1gt', ensure_role=False
    )
    response = await client.get('/config/funcoes', headers=_auth(token_1gt))
    assert response.status_code == HTTPStatus.OK


async def test_vinculo_removido_depois_da_emissao(
    client, users, session, make_org_token
):
    _, other = users
    await _vinculos(session, other, '11gt', '1gt')
    token = await make_org_token(other, ensure_role=False)

    response = await client.get('/ops/aeronaves/', headers=_auth(token))
    assert response.status_code == HTTPStatus.OK

    await session.execute(
        delete(UserRole).where(
            UserRole.user_id == other.id, UserRole.organizacao_id == '11gt'
        )
    )
    await session.commit()

    await _revogado(client, token, '/ops/aeronaves/')


async def test_gate_de_permissao_segue_com_vinculo_sem_grant(
    client, token_sem_perm
):
    """Prova que `token_sem_perm` passa do `ActiveOrg` e morre no gate."""
    response = await client.get('/ops/om/', headers=_auth(token_sem_perm))

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'].startswith('Permissão negada')


async def test_fatbird_lotacao_desativada(
    client, users, session, make_org_token
):
    _, other = users
    trip_11gt = TripFactory(user_id=other.id, uae='11gt', active=True)
    session.add_all([trip_11gt, TripFactory(user_id=other.id, uae='1gt')])
    await session.commit()

    token_11gt = await make_org_token(
        other, client_id='fatbird', ensure_role=False
    )
    response = await client.get('/config/funcoes', headers=_auth(token_11gt))
    assert response.status_code == HTTPStatus.OK

    trip_11gt.active = False
    await session.commit()

    await _revogado(client, token_11gt)

    token_1gt = await make_org_token(
        other, active_org='1gt', client_id='fatbird', ensure_role=False
    )
    response = await client.get('/config/funcoes', headers=_auth(token_1gt))
    assert response.status_code == HTTPStatus.OK


async def test_fatbird_nao_aceita_userrole_como_lotacao(
    client, users, session, make_org_token
):
    _, other = users
    await _vinculos(session, other, '11gt')
    session.add(TripFactory(user_id=other.id, uae='1gt', active=True))
    await session.commit()

    token = await make_org_token(other, client_id='fatbird', ensure_role=False)

    await _revogado(client, token)


async def test_rotas_de_recuperacao_isentas(
    client, users, session, make_org_token
):
    """Revogada a org, as rotas de recuperação seguem respondendo 200."""
    _, other = users
    # O refresh reemite `first_login` do usuário; no primeiro login o
    # middleware barra tudo com PASSWORD_CHANGE_REQUIRED.
    other.first_login = False
    await _vinculos(session, other, '11gt', '1gt')
    token = await make_org_token(other, ensure_role=False)
    await session.execute(
        delete(UserRole).where(
            UserRole.user_id == other.id, UserRole.organizacao_id == '11gt'
        )
    )
    await session.commit()
    await _revogado(client, token, '/ops/aeronaves/')

    me = await client.get('/users/me', headers=_auth(token))
    assert me.status_code == HTTPStatus.OK
    data = me.json()['data']
    assert data['active_org'] == '11gt'
    assert '11gt' not in [o['organizacao_id'] for o in data['orgs']]

    contador = await client.get('/notificacoes/contador', headers=_auth(token))
    assert contador.status_code == HTTPStatus.OK

    switch = await client.post(
        '/auth/switch-org',
        headers=_auth(token),
        json={'organizacao_id': '1gt'},
    )
    assert switch.status_code == HTTPStatus.OK

    refresh = await client.post('/auth/refresh_token', headers=_auth(token))
    assert refresh.status_code == HTTPStatus.OK
    novo = refresh.json()['data']['access_token']
    payload = decode(
        novo,
        base64.urlsafe_b64decode(settings.SECRET_KEY + '========'),
        algorithms=[settings.ALGORITHM],
    )
    assert payload['active_org'] == '1gt'

    response = await client.get('/ops/aeronaves/', headers=_auth(novo))
    assert response.status_code == HTTPStatus.OK


async def test_contexto_sistema_continua_400(client, token_sistema):
    response = await client.get(
        '/config/funcoes', headers=_auth(token_sistema)
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()['message'] != REVOGADO


async def test_usuario_inativo_prevalece_sobre_org(
    client, users, session, make_org_token
):
    _, other = users
    await _vinculos(session, other, '1gt')
    token = await make_org_token(other, ensure_role=False)
    other.active = False
    await session.commit()

    response = await client.get('/config/funcoes', headers=_auth(token))

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'Usuário inativo'


async def test_rota_antes_sem_get_current_user_barra_inativo(
    client, users, session, make_org_token
):
    """Efeito colateral: rota só com `ActiveOrg` passa a barrar inativo."""
    _, other = users
    await _vinculos(session, other, '11gt')
    token = await make_org_token(other, ensure_role=False)
    other.active = False
    await session.commit()

    response = await client.get('/config/funcoes', headers=_auth(token))

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'Usuário inativo'


async def _remover_vinculo(session, user, org='11gt'):
    await session.execute(
        delete(UserRole).where(
            UserRole.user_id == user.id, UserRole.organizacao_id == org
        )
    )
    await session.commit()


async def _negado(client, token, url, mensagem):
    response = await client.get(url, headers=_auth(token))
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == mensagem


async def test_gate_no_decorator_sinaliza_org_revogada(
    client, users, session, make_org_token
):
    """Gate roda antes do `ActiveOrg`: ele mesmo responde o código."""
    _, other = users
    await _vinculos(session, other, '11gt')
    token = await make_org_token(other, ensure_role=False)
    await _negado(client, token, URL_OM_LOGS, NEGADO_OM)

    await _remover_vinculo(session, other)

    await _revogado(client, token, URL_OM_LOGS)


async def test_gate_com_vinculo_sem_permissao_nao_vira_revogado(
    client, token_sem_perm
):
    """Falso positivo: o vínculo existe, só falta o grant."""
    await _negado(client, token_sem_perm, URL_OM_LOGS, NEGADO_OM)


async def test_gate_active_org_optional_sinaliza_org_revogada(
    client, users, session, make_org_token
):
    _, other = users
    await _vinculos(session, other, '11gt')
    token = await make_org_token(other, ensure_role=False)
    await _negado(client, token, '/users/', 'Permissão negada: users.view')

    await _remover_vinculo(session, other)

    await _revogado(client, token, '/users/')


async def test_gate_de_admin_sinaliza_org_revogada(
    client, users, session, make_org_token
):
    """`require_admin`: com vínculo não-admin é escopo; sem vínculo, org."""
    _, other = users
    await _vinculos(session, other, '11gt')
    token = await make_org_token(other, ensure_role=False)
    await _negado(client, token, '/security/roles/', 'SCOPE_FORBIDDEN')

    await _remover_vinculo(session, other)

    await _revogado(client, token, '/security/roles/')


async def test_gate_de_admin_fatbird_sinaliza_lotacao_desativada(
    client, users, session, make_org_token
):
    """No FatBird o acesso é a lotação: ativa, a negação é de escopo.

    A segunda lotação mantém o acesso ao app, que é conferido antes.
    """
    _, other = users
    trip = TripFactory(user_id=other.id, uae='11gt', active=True)
    session.add_all([trip, TripFactory(user_id=other.id, uae='1gt')])
    await session.commit()
    token = await make_org_token(other, client_id='fatbird', ensure_role=False)
    await _negado(client, token, '/security/roles/', 'SCOPE_FORBIDDEN')

    trip.active = False
    await session.commit()

    await _revogado(client, token, '/security/roles/')


async def test_update_e_promocoes_de_usuario_sinalizam_org_revogada(
    client, users, session, make_org_token
):
    """`PUT /users/{id}` e `GET /users/{id}/promocoes` (`ActiveOrgOptional`)
    negam por `ensure_org_permission_or_owner`, com `request=`."""
    me, other = users
    await _vinculos(session, me, '11gt')
    token = await make_org_token(me, ensure_role=False)
    url_alvo = f'/users/{other.id}'

    response = await client.put(url_alvo, headers=_auth(token), json={})
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'Permissão negada: users.update'
    await _negado(
        client, token, f'{url_alvo}/promocoes', 'Permissão negada: users.view'
    )

    await _remover_vinculo(session, me)

    response = await client.put(url_alvo, headers=_auth(token), json={})
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == REVOGADO
    await _revogado(client, token, f'{url_alvo}/promocoes')


async def test_gate_de_admin_de_sistema_sinaliza_org_revogada(
    client, users, session, make_org_token
):
    """`require_system_admin`: com vínculo na org é escopo; sem, org."""
    _, other = users
    await _vinculos(session, other, '11gt')
    token = await make_org_token(other, ensure_role=False)
    await _negado(client, token, URL_SISTEMA, 'SCOPE_FORBIDDEN')
    # Listagem global de logs: mesma negação, inline no handler.
    await _negado(client, token, '/logs/user-actions', 'SCOPE_FORBIDDEN')

    await _remover_vinculo(session, other)

    await _revogado(client, token, URL_SISTEMA)
    await _revogado(client, token, '/logs/user-actions')


async def test_contexto_sistema_sem_vinculo_segue_negado(
    client, users, session, make_token
):
    """Org nula nunca gera o código: segue 'Permissão negada'."""
    _, other = users
    await _vinculos(session, other, '11gt')
    token = await make_token(other, ensure_role=False)

    await _negado(client, token, '/users/', 'Permissão negada: users.view')


async def test_fatbird_com_lotacao_ativa_sem_gate_segue_negado(
    client, users, session, make_org_token
):
    """Lotação ativa na sigla do token: a negação é de permissão."""
    _, other = users
    session.add(TripFactory(user_id=other.id, uae='11gt', active=True))
    await session.commit()
    token = await make_org_token(other, client_id='fatbird', ensure_role=False)

    await _negado(client, token, URL_OM_LOGS, NEGADO_OM)


async def test_fatbird_gate_sinaliza_lotacao_desativada_ou_outra_sigla(
    client, users, session, make_org_token
):
    _, other = users
    trip_11gt = TripFactory(user_id=other.id, uae='11gt', active=True)
    session.add_all([trip_11gt, TripFactory(user_id=other.id, uae='1gt')])
    await session.commit()
    token_11gt = await make_org_token(
        other, client_id='fatbird', ensure_role=False
    )
    await _negado(client, token_11gt, URL_OM_LOGS, NEGADO_OM)

    trip_11gt.active = False
    await session.commit()

    await _revogado(client, token_11gt, URL_OM_LOGS)

    # Sigla do token sem lotação alguma do usuário.
    token_12gt = await make_org_token(
        other, active_org='12gt', client_id='fatbird', ensure_role=False
    )
    await _revogado(client, token_12gt, URL_OM_LOGS)


async def test_has_org_permission_em_active_org_optional_sinaliza_revogada(
    client, users, session, make_org_token
):
    """`GET /users/{id}` (`ActiveOrgOptional`) não tem gate de decorator: a
    negação vem de `ensure_org_permission_or_owner`, que também confere a org.
    O dono segue lendo o próprio dado."""
    me, other = users
    await _vinculos(session, me, '11gt')
    token = await make_org_token(me, ensure_role=False)
    url_alvo = f'/users/{other.id}'
    await _negado(client, token, url_alvo, 'Permissão negada: users.view')

    await _remover_vinculo(session, me)

    await _revogado(client, token, url_alvo)

    proprio = await client.get(f'/users/{me.id}', headers=_auth(token))
    assert proprio.status_code == HTTPStatus.OK


async def test_resolver_tarefa_sinaliza_org_revogada(
    client, users, session, make_org_token
):
    _, other = users
    await _vinculos(session, other, '11gt')
    token = await make_org_token(other, ensure_role=False)
    tarefa = Notificacao(
        uae='11gt',
        escopo=NotifEscopo.TAREFA.value,
        audiencia=NotifAudiencia.GESTOR.value,
        tipo='cadastro.incompleto',
        titulo='Complete o cadastro de um militar',
        recurso='users',
        req_resource='users',
        req_action='update',
        chave_dedupe='user:1',
    )
    session.add(tarefa)
    await session.commit()
    url = f'/notificacoes/{tarefa.id}/resolver'

    response = await client.post(url, headers=_auth(token))
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == 'Permissão negada: users.update'

    await _remover_vinculo(session, other)

    response = await client.post(url, headers=_auth(token))
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['message'] == REVOGADO
