import asyncio
import logging
import os
import random
import threading
import time
import typing as t
from contextlib import contextmanager
from uuid import UUID

from flask import current_app, has_app_context
from flask_jwt_extended import create_access_token, get_jwt_identity
from sqlalchemy.orm import sessionmaker

from dimensigon import defaults
from dimensigon.domain.entities import Server, Catalog
from dimensigon.domain.entities.locker import Scope, Locker
from dimensigon.network.auth import HTTPBearerAuth
from dimensigon.utils.asyncio import run, create_task
from dimensigon.utils.helpers import is_iterable_not_string
from dimensigon.utils.typos import Id
from dimensigon.web import errors, db, executor, get_root_auth
from dimensigon.web import network as ntwrk
from dimensigon.web.helpers import get_servers_from_scope
from dimensigon.web.network import async_post, Response

logger = logging.getLogger('dm.lock')


def _make_auth(identity=None) -> HTTPBearerAuth:
    if identity:
        token = create_access_token(identity)
    else:
        try:
            jwt_identity = get_jwt_identity()
        except RuntimeError:
            jwt_identity = None
        token = create_access_token(jwt_identity or '00000000-0000-0000-0000-000000000001')
    return HTTPBearerAuth(token)


async def request_locker(servers: t.Union[Server, t.List[Server]], action, scope, applicant, auth=None,
                         datemark=None, timeout=None, quorum_size: t.Optional[int] = None,
                         grace_timeout: t.Optional[float] = None) -> t.List[Response]:
    it = list(servers) if is_iterable_not_string(servers) else [servers]
    if not it:
        return []

    payload = dict(scope=scope.name, applicant=applicant)
    if datemark:
        payload.update(datemark=datemark)

    req_timeout = timeout if timeout is not None else defaults.TIMEOUT_LOCK_REQUEST

    import aiohttp
    async with aiohttp.ClientSession() as shared_session:
        if quorum_size is None:
            tasks = [create_task(async_post(server, 'api_1_0.locker_' + action,
                                            session=shared_session,
                                            json=payload,
                                            auth=auth,
                                            timeout=req_timeout)) for server in it]
            return [await t_item for t_item in tasks]

        # Quorum-bounded request: once >= quorum_size peers grant (200/210), allow a
        # brief grace window for remaining fast peers, then cancel blackholed stragglers.
        if grace_timeout is None:
            grace_timeout = float(os.environ.get('DM_LOCK_GRACE_TIMEOUT', 0.25))

        task_to_idx = {}
        results: t.List[t.Optional[Response]] = [None] * len(it)
        for idx, server in enumerate(it):
            tsk = create_task(async_post(server, 'api_1_0.locker_' + action,
                                         session=shared_session,
                                         json=payload,
                                         auth=auth,
                                         timeout=req_timeout))
            task_to_idx[tsk] = idx

        pending = set(task_to_idx.keys())
        ok_count = 0

        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for d in done:
                idx = task_to_idx[d]
                try:
                    resp = d.result()
                except Exception as exc:
                    resp = Response(exception=exc, server=it[idx])
                results[idx] = resp
                if getattr(resp, 'code', None) in (200, 210):
                    ok_count += 1

            if ok_count >= quorum_size and pending:
                done_grace, pending = await asyncio.wait(pending, timeout=grace_timeout)
                for d in done_grace:
                    idx = task_to_idx[d]
                    try:
                        resp = d.result()
                    except Exception as exc:
                        resp = Response(exception=exc, server=it[idx])
                    results[idx] = resp
                for p in pending:
                    idx = task_to_idx[p]
                    p.cancel()
                    results[idx] = Response(
                        exception=TimeoutError("Peer skipped after strict majority quorum reached"),
                        server=it[idx],
                    )
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                pending = set()
                break

        return [r for r in results if r is not None]


def lock_unlock(action: str, scope: Scope, servers: t.List[Server], applicant=None, identity=None):
    assert action in 'UL'

    applicant = applicant or [str(s.id) for s in servers]
    auth = _make_auth(identity)

    if action == 'U':
        pool_responses = run(
            request_locker(servers=servers, scope=scope, action='unlock', applicant=applicant, auth=auth))

        if len(servers) == len([r for r in pool_responses if r.code in (200, 210)]):
            return
    else:
        action = 'P'
        catalog_ver = Catalog.max_catalog(str)
        pool_responses = run(
            request_locker(servers=servers, scope=scope, action='prevent', applicant=applicant, datemark=catalog_ver,
                           auth=auth))

        if len(servers) == len([r for r in pool_responses if r.code in (200, 210)]):
            action = 'L'
            pool_responses = run(
                request_locker(servers=servers, scope=scope, action='lock', applicant=applicant, auth=auth))
            if len(servers) == len([r for r in pool_responses if r.code in (200, 210)]):
                return

    raise errors.LockError(scope, action, [r for r in pool_responses if r.code not in (200, 210)])


def _best_effort_unlock(scope: Scope, servers: t.List[Server], applicant, auth: HTTPBearerAuth):
    if not servers:
        return
    try:
        run(request_locker(servers=servers, scope=scope, action='unlock', applicant=applicant,
                           auth=auth, timeout=min(2.0, defaults.TIMEOUT_LOCK_REQUEST)))
    except Exception as exc:
        logger.debug(f"Best-effort unlock ignored error: {exc}")


def _rebind_servers(servers: t.List[Server]) -> t.List[Server]:
    from sqlalchemy import inspect as sa_inspect
    rebound = []
    for srv in servers:
        try:
            state = sa_inspect(srv)
            if state.detached:
                fresh = db.session.get(Server, srv.id)
                rebound.append(fresh if fresh is not None else srv)
            else:
                rebound.append(srv)
        except Exception:
            rebound.append(srv)
    return rebound


def _probe_unrouted_candidates(servers: t.List[Server]) -> None:
    """Discover direct gates on-the-fly for newly joined peers that lack a route yet."""
    if not has_app_context() or current_app.testing or getattr(current_app, 'dm', None) is None:
        return
    try:
        from dimensigon.use_cases.routing import check_gates
        from dimensigon.domain.entities.route import RouteContainer
        dirty = False
        for srv in servers:
            if getattr(srv, '_me', False):
                continue
            r = getattr(srv, 'route', None)
            if r is None or (r.gate is None and r.proxy_server is None):
                rc = check_gates(srv, timeout=1.0, retries=1, delay=0)
                if isinstance(rc, RouteContainer):
                    srv.set_route(rc)
                    dirty = True
        if dirty:
            db.session.commit()
    except Exception:
        db.session.rollback()


def _acquire_catalog_quorum_lock(scope: Scope, candidate_servers: t.List[Server],
                                 applicant=None, retries: int = 0, delay: float = 0.5,
                                 identity=None) -> t.Tuple[t.Any, t.List[Server]]:
    total = len(candidate_servers)
    if total == 0:
        raise errors.NoServerToLock(scope)

    quorum_required = (total // 2) + 1
    applicant = applicant if applicant is not None else [str(s.id) for s in candidate_servers]
    auth = _make_auth(identity)
    quorum_timeout = float(os.environ.get('DM_LOCK_TIMEOUT', 2.0))
    max_attempts = max(retries + 1, 6)

    for attempt in range(1, max_attempts + 1):
        candidate_servers = _rebind_servers(candidate_servers)
        _probe_unrouted_candidates(candidate_servers)
        catalog_ver = Catalog.max_catalog(str)
        prevent_responses = run(
            request_locker(
                servers=candidate_servers,
                scope=scope,
                action='prevent',
                applicant=applicant,
                datemark=catalog_ver,
                auth=auth,
                timeout=quorum_timeout,
                quorum_size=quorum_required,
            )
        )

        prevent_ok = [s for s, r in zip(candidate_servers, prevent_responses) if r.code in (200, 210)]
        prevent_err = [r for r in prevent_responses if r.code not in (200, 210)]

        if len(prevent_ok) >= quorum_required:
            prevent_ok = _rebind_servers(prevent_ok)
            lock_responses = run(
                request_locker(
                    servers=prevent_ok,
                    scope=scope,
                    action='lock',
                    applicant=applicant,
                    auth=auth,
                    timeout=quorum_timeout,
                )
            )
            lock_ok = [s for s, r in zip(prevent_ok, lock_responses) if r.code in (200, 210)]
            lock_err = [r for r in lock_responses if r.code not in (200, 210)]

            if len(lock_ok) >= quorum_required:
                failed_after_prevent = [s for s in prevent_ok if s not in lock_ok]
                if failed_after_prevent:
                    _best_effort_unlock(scope, failed_after_prevent, applicant, auth)
                return applicant, lock_ok

            _best_effort_unlock(scope, prevent_ok, applicant, auth)
            prevent_err = lock_err

        else:
            _best_effort_unlock(scope, prevent_ok, applicant, auth)

        contention_responses = [r for r in prevent_err if r.code == 409]
        if any('ObsoleteCatalog' in str(getattr(r, 'msg', '')) for r in contention_responses):
            try:
                if has_app_context() and getattr(getattr(current_app, 'dm', None), 'catalog_manager', None):
                    current_app.dm.catalog_manager.force_catalog_update()
            except Exception:
                pass

        # Only retry if reachable + momentarily-contended peers can still satisfy quorum
        if len(prevent_ok) + len(contention_responses) >= quorum_required and attempt < max_attempts:
            sleep_for = delay if retries > 0 else (0.35 + random.uniform(0.05, 0.25))
            logger.debug(f"Lock contention on {scope.name} ({len(contention_responses)} busy), "
                         f"retrying in {sleep_for:.2f}s ({attempt}/{max_attempts})")
            time.sleep(sleep_for)
            continue

        if len(prevent_ok) + len(contention_responses) < quorum_required:
            raise errors.QuorumNotReached(
                scope=scope,
                granted=len(prevent_ok),
                required=quorum_required,
                total=total,
                responses=prevent_err,
            )

        raise errors.LockError(scope, 'P', prevent_err)

    raise errors.QuorumNotReached(scope=scope, granted=0, required=quorum_required, total=total)


def locker_scope_enabled(scope: Scope):
    return not getattr(db.session.get(Locker, scope), 'disabled', None)


_lock_tls = threading.local()


def lock(scope: Scope, servers: t.List[Server] = None, applicant=None, retries=0, delay=3,
         identity=None, bypass: t.Union[t.List[Server], Server] = None) -> UUID:
    explicit_servers = servers is not None
    if servers is not None:
        servers = list(servers) if is_iterable_not_string(servers) else [servers]
        if len(servers) == 0:
            servers = None
            explicit_servers = False

    if not explicit_servers and scope == Scope.CATALOG:
        candidates = get_servers_from_scope(scope, bypass)
        acquired_applicant, locked_srvs = _acquire_catalog_quorum_lock(
            scope, candidates, applicant=applicant, retries=retries, delay=delay, identity=identity
        )
        _lock_tls.locked_servers = locked_srvs
        return acquired_applicant

    servers = servers or get_servers_from_scope(scope)

    if len(servers) == 0:
        raise errors.NoServerToLock(scope)

    applicant = applicant if applicant is not None else [str(s.id) for s in servers]

    _try = 1
    while True:
        try:
            lock_unlock(action='L', scope=scope, servers=servers, applicant=applicant, identity=identity)
        except errors.LockError as e:
            if _try < retries:
                _try += 1
                logger.debug(f"Retrying to lock on {scope.name} in {delay} seconds")
                time.sleep(delay)
            else:
                error_servers = [r.server for r in e.responses]
                locked_servers = [server for server in servers if server not in error_servers]
                if locked_servers:
                    _best_effort_unlock(scope, locked_servers, applicant, _make_auth(identity))
                raise e
        else:
            break

    return applicant


def unlock(scope: Scope, applicant, servers: t.Union[t.List[Server], t.List[Id]] = None, identity=None):
    if scope.ORCHESTRATION == scope and servers is None:
        raise ValueError('servers must be set')

    s = None
    if servers:
        if isinstance(servers[0], (str, UUID)):
            engine = db.engine
            Session = sessionmaker(bind=engine)
            s = Session()
            servers = [s.get(Server, srv_id) for srv_id in servers]
    servers = servers or get_servers_from_scope(scope)

    if not servers:
        if s:
            s.close()
        raise RuntimeError('no server to unlock')

    try:
        lock_unlock(action='U', scope=scope, servers=servers, applicant=applicant, identity=identity)
    except errors.LockError as e:
        logger.debug(f"Unable to unlock: {e}")
    if s:
        s.close()


def _notify_peers_catalog_changed(peer_ids: t.List[str]):
    if not peer_ids or not has_app_context():
        return
    app = current_app._get_current_object()
    if app.testing or getattr(getattr(app, 'dm', None), 'catalog_manager', None) is None:
        return

    def _push():
        with app.app_context():
            try:
                auth = get_root_auth()
                for pid in peer_ids:
                    srv = db.session.get(Server, pid)
                    if srv is not None and not getattr(srv, '_me', False):
                        try:
                            ntwrk.post(srv, 'api_1_0.catalog_update', json={}, auth=auth, timeout=5)
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                db.session.remove()

    try:
        executor.submit(_push)
    except Exception:
        pass


@contextmanager
def lock_scope(scope: Scope, servers: t.Union[t.List[Server], Server] = None,
               bypass: t.Union[t.List[Server], Server] = None, retries=0, delay=3, applicant=None, identity=None):

    if not locker_scope_enabled(scope):
        yield None
        return

    explicit_servers = servers is not None
    if servers is not None:
        servers = list(servers) if is_iterable_not_string(servers) else [servers]
        if len(servers) == 0:
            servers = None
            explicit_servers = False

    if not explicit_servers and scope == Scope.CATALOG:
        _lock_tls.locked_servers = None
        acquired_applicant = lock(
            scope, servers=None, applicant=applicant, retries=retries, delay=delay,
            identity=identity, bypass=bypass,
        )
        locked_servers = getattr(_lock_tls, 'locked_servers', None) or get_servers_from_scope(scope, bypass)
        peer_ids = [str(s.id) for s in locked_servers if not getattr(s, '_me', False)]
        committed = False
        try:
            yield acquired_applicant
            committed = True
        finally:
            locked_servers = _rebind_servers(locked_servers)
            unlock(scope, servers=locked_servers, applicant=acquired_applicant, identity=identity)
            if committed and peer_ids:
                _notify_peers_catalog_changed(peer_ids)
        return

    servers = servers or get_servers_from_scope(scope, bypass)

    logger.debug(f"Requesting Lock on {scope.name} to the following servers: {[s.name for s in servers]}")

    acquired_applicant = lock(scope, servers=servers, applicant=applicant, retries=retries, delay=delay,
                              identity=identity)
    try:
        yield acquired_applicant
    finally:
        unlock(scope, servers=servers, applicant=acquired_applicant, identity=identity)
