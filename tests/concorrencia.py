"""Espera de lock nos testes concorrentes (sessões próprias, com commit).

Ver `docs/ai/notes/backend-armadilhas.md`, "`pg_stat_activity` congela dentro
da transação do observador".
"""

import asyncio

from sqlalchemy import text

_ESPERA = text(
    """
    SELECT CAST(:bloqueador AS integer) = ANY(pg_blocking_pids(:pid))
       AND (
            CAST(:ns AS bigint) IS NULL
            OR EXISTS (
                SELECT 1 FROM pg_locks l
                WHERE l.pid = :pid AND NOT l.granted
                  AND l.locktype = 'advisory'
                  AND l.classid::bigint = CAST(:ns AS bigint)
                  AND l.objid::bigint = CAST(:chave AS bigint)
                  AND l.objsubid = 2
            )
       )
       AND (
            CAST(:tabela AS text) IS NULL
            OR EXISTS (
                SELECT 1 FROM pg_locks l
                WHERE l.pid = :pid AND l.locktype = 'tuple'
                  AND l.relation = to_regclass(CAST(:tabela AS text))
            )
       )
    """
)


async def pid(session) -> int:
    return await session.scalar(text('SELECT pg_backend_pid()'))


async def aguardar_lock(
    observer,
    task,
    *,
    pid,
    bloqueador,
    advisory: tuple[int, int] | None = None,
    tabela: str | None = None,
    segundos: float = 10,
) -> bool:
    """True quando `pid` está bloqueado por `bloqueador` no recurso pedido.

    - `bloqueador`: pid que precisa constar em `pg_blocking_pids(pid)` —
      prova QUEM bloqueia, não só que há "alguma" espera.
    - `advisory=(namespace, chave)`: o lock não concedido é esse advisory de
      duas chaves (`pg_advisory_xact_lock(ns, chave)`).
    - `tabela`: a espera é por lock de linha nessa tabela (o waiter segura o
      lock `tuple` da linha e espera a transação dona dela).

    False se a tarefa terminou sem esperar ou se o tempo acabou: o chamador
    afirma o retorno e libera o bloqueador no `finally`. `pg_locks` e
    `pg_blocking_pids` são lidos ao vivo; o `rollback()` por leitura mantém o
    observador sem transação aberta (e sem o retrato congelado de
    `pg_stat_activity`, se alguém voltar a consultá-lo aqui).
    """
    ns, chave = advisory if advisory else (None, None)
    try:
        async with asyncio.timeout(segundos):
            while not task.done():
                await observer.rollback()
                if await observer.scalar(
                    _ESPERA,
                    {
                        'pid': pid,
                        'bloqueador': bloqueador,
                        'ns': ns,
                        'chave': chave,
                        'tabela': tabela,
                    },
                ):
                    return True
                await asyncio.sleep(0.02)
    except TimeoutError:
        return False
    finally:
        await observer.rollback()
    return False


async def encerrar(tarefas) -> None:
    """Cancela e aguarda as tarefas antes de as sessões delas fecharem.

    Uma tarefa que sobra (exceção entre o `create_task` e o `await`) mantém a
    transação aberta; o `DELETE` de limpeza do teste espera por ela e a suíte
    trava. Usar no `finally`, dentro do `async with` das sessões.
    """
    for tarefa in tarefas:
        tarefa.cancel()
    await asyncio.gather(*tarefas, return_exceptions=True)
