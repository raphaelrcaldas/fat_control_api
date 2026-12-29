from datetime import datetime, timezone

import pytest

from fcontrol_api.models.security.resources import (
    Permissions,
    Resources,
    RolePermissions,
    Roles,
    UserRole,
)
from fcontrol_api.models.shared.aeronaves import Aeronave
from fcontrol_api.models.shared.om import OrdemTripulacao
from tests.factories import (
    OrdemEtapaFactory,
    TripFactory,
    UserFactory,
)


@pytest.fixture(autouse=True)
async def seed_aeronaves(session):
    """Cria aeronaves necessárias para FK de matricula_anv."""
    aeros = [
        Aeronave(
            matricula='2850',
            active=True,
            sit='DI',
            obs=None,
        ),
        Aeronave(
            matricula='2851',
            active=True,
            sit='DI',
            obs=None,
        ),
        Aeronave(
            matricula='2852',
            active=True,
            sit='DI',
            obs=None,
        ),
    ]
    session.add_all(aeros)
    await session.commit()


@pytest.fixture
async def om_editor_token(users, session, make_org_token):
    """Token de editor de OM: pode criar/editar, mas não transitar status.

    Monta uma role não-admin vinculada à '11gt' com os grants
    `ops.ordem_missao.create` e `ops.ordem_missao.update`, deliberadamente sem
    `ops.ordem_missao.status.update`. Serve para provar que `update_ordem`
    aplica o gate granular de status (aprovar/cancelar) além do
    `ops.ordem_missao.update` herdado pelo `Depends`.
    """
    user, _ = users

    res_om = Resources(name='ops.ordem_missao', description='OM')
    res_status = Resources(
        name='ops.ordem_missao.status', description='OM status'
    )
    session.add_all([res_om, res_status])
    await session.flush()

    perm_create = Permissions(
        resource_id=res_om.id, name='create', description='criar OM'
    )
    perm_update = Permissions(
        resource_id=res_om.id, name='update', description='editar OM'
    )
    # Existe no banco, mas NÃO é concedida a esta role de propósito.
    perm_status = Permissions(
        resource_id=res_status.id, name='update', description='status OM'
    )
    session.add_all([perm_create, perm_update, perm_status])
    await session.flush()

    role = Roles(name='om_editor', description='Editor de OM sem status')
    session.add(role)
    await session.flush()

    session.add_all([
        RolePermissions(role_id=role.id, permission_id=perm_create.id),
        RolePermissions(role_id=role.id, permission_id=perm_update.id),
    ])
    session.add(
        UserRole(user_id=user.id, role_id=role.id, organizacao_id='11gt')
    )
    await session.commit()

    return await make_org_token(user)


@pytest.fixture
async def tripulacao_minima(session):
    """Tripulação que satisfaz os obrigatórios de uma OM aprovada."""
    militar = UserFactory()
    session.add(militar)
    await session.flush()

    trip = TripFactory(user_id=militar.id)
    session.add(trip)
    await session.commit()
    await session.refresh(trip)

    return {'pil': [trip.id], 'mc': [trip.id], 'lm': [trip.id]}


@pytest.fixture
def completar_om(session, tripulacao_minima):
    """Grava etapa e tripulação mínima numa OM criada pela factory."""

    async def _completar(ordem):
        ordem.esf_aer = 600  # cobre o tempo de voo da etapa
        # minutos múltiplos de 5: a resposta valida a etapa gravada
        dt_dep = datetime(2025, 6, 15, 10, tzinfo=timezone.utc)
        session.add(OrdemEtapaFactory(ordem_id=ordem.id, dt_dep=dt_dep))
        session.add_all([
            OrdemTripulacao(
                ordem_id=ordem.id,
                tripulante_id=ids[0],
                funcao=funcao,
                p_g='cb',
            )
            for funcao, ids in tripulacao_minima.items()
        ])
        await session.commit()
        await session.refresh(ordem, ['etapas', 'tripulacao'])

    return _completar
