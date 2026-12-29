from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from fcontrol_api.cleanup.runner import (
    ALLOWED_TASKS,
    preview_all_tasks,
    run_all_tasks,
)
from fcontrol_api.database import get_session
from fcontrol_api.schemas.cleanup import (
    CleanupPreviewResponse,
    CleanupRunResponse,
    CleanupTaskPreview,
    CleanupTaskResultOut,
)
from fcontrol_api.schemas.response import ApiResponse
from fcontrol_api.security import require_system_admin
from fcontrol_api.utils.responses import success_response

router = APIRouter(
    prefix='/admin/cleanup',
    tags=['Admin - Limpeza'],
    dependencies=[Depends(require_system_admin)],
)


@router.get(
    '/preview',
    summary='Contar registros candidatos à limpeza, sem remover',
    response_model=ApiResponse[CleanupPreviewResponse],
)
async def preview_cleanup(
    session: AsyncSession = Depends(get_session),
) -> ApiResponse[CleanupPreviewResponse]:
    """Retorna a contagem de registros candidatos para limpeza.

    Não executa nenhuma remoção.
    """
    previews = await preview_all_tasks(session)
    tasks = [CleanupTaskPreview(**p) for p in previews]
    total = sum(t.count for t in tasks)
    return success_response(
        data=CleanupPreviewResponse(tasks=tasks, total_records=total)
    )


@router.post(
    '/run',
    summary='Executar limpeza de registros',
    response_model=ApiResponse[CleanupRunResponse],
)
async def run_cleanup(
    session: AsyncSession = Depends(get_session),
    task_name: str | None = None,
) -> ApiResponse[CleanupRunResponse]:
    """Executa todas as tarefas ou apenas a indicada por task_name."""
    if task_name is not None and task_name not in ALLOWED_TASKS:
        raise HTTPException(
            status_code=422, detail='Tarefa de limpeza inválida'
        )
    results = await run_all_tasks(session, task_name=task_name)
    tasks_out = [
        CleanupTaskResultOut(
            task_name=r.task_name,
            status=r.status,
            rows_affected=r.rows_affected,
            duration_seconds=r.duration_seconds,
            errors=r.errors,
            details=r.details,
        )
        for r in results
    ]
    total_deleted = sum(t.rows_affected for t in tasks_out)
    return success_response(
        data=CleanupRunResponse(
            tasks=tasks_out,
            total_deleted=total_deleted,
            # UTC naive: o front lê horário sem fuso como UTC. `now()` local
            # só coincidia em produção (máquina em UTC).
            executed_at=datetime
            .now(timezone.utc)
            .replace(tzinfo=None)
            .isoformat(),
        )
    )
