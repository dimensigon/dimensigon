import base64
import functools
import ipaddress
import json
import logging
import os
import socket
import threading
import time
import typing as t

import requests
import rsa
from flask import current_app, url_for, g, request, Response
from flask_jwt_extended import get_jwt
from jsonschema import validate

from dimensigon import defaults
from sqlalchemy import select

from dimensigon.domain.entities import Server, Scope, User, Locker, State, Gate, Route
from dimensigon.network.exceptions import NotValidMessage
from dimensigon.use_cases.lock import lock_scope
from dimensigon.utils.helpers import get_now
from dimensigon.web import db, errors, network as ntwrk, executor, get_root_auth

if t.TYPE_CHECKING:
    import flask

forwarder_logger = logging.getLogger('dm.forwarder')
dm_logger = logging.getLogger('dm')


def save_if_hidden_ip(remote_addr: str, server: Server):
    """

    :param remote_addr: remote_addr to save
    :param server: server who has the remote_addr
    :return:
    """
    ip = ipaddress.ip_address(remote_addr)
    if not ip.is_loopback:
        def get_ip(dns: str):
            if dns is None:
                return
            else:
                try:
                    return ipaddress.ip_address(socket.gethostbyname(dns))
                except:
                    return

        gate = [gate for gate in server.gates if ip in (gate.ip, get_ip(gate.dns))]
        if not gate:
            try:

                with lock_scope(Scope.CATALOG):
                    for port in set([gate.port for gate in server.gates]):
                        gate = server.add_new_gate(dns_or_ip=remote_addr, port=port, hidden=True)
                        db.session.add(gate)
                    db.session.commit()
            except errors.NoServerToLock as e:
                def background_new_gate():
                    resp = None
                    gates = [dict(dns_or_ip=remote_addr, port=port, hidden=True) for port in
                             set([gate.port for gate in server.gates])]
                    for port in set([gate.port for gate in server.gates]):
                        resp = ntwrk.patch(f"{remote_addr}:{port}", 'api_1_0.serverresource',
                                           view_data=dict(server_id=server.id),
                                           json=dict(gates=gates),
                                           auth=get_root_auth(), timeout=30)
                        if resp.ok:
                            break
                    else:
                        logger.error(f"Unable to create external gate {server}->{remote_addr}."
                                     f" Reason: {resp}" if resp else "")
                    # create local to be able to contact node in case needed
                    # with bypass_datamark_update():
                    #     for g in gates:
                    #         gate = server.add_new_gate(**g)
                    #         gate.last_modified_at = defaults.INITIAL_DATEMARK
                    #     db.session.commit()

                executor.submit(background_new_gate)

            except errors.LockerError as e:
                dm_logger.error(f"Unable to lock catalog for saving {remote_addr} from {server}. Reason: {e}")
            except Exception:
                dm_logger.exception(f"Unable to save {remote_addr} from {server}")


def _proxy_request(request: 'flask.Request', destination: Server, verify=False) -> requests.Response:
    url = destination.url() + request.full_path
    req_data = request.get_json(silent=True)

    if request.path == '/ping':
        server_data = {'id': str(g.server.id), 'name': g.server.name,
                       'time': get_now().strftime(defaults.DATETIME_FORMAT)}
        if req_data:
            if 'servers' not in req_data:
                req_data['servers'] = {}
            req_data['servers'].update({len(req_data['servers']) + 1: server_data})
        else:
            req_data = dict(servers={1: server_data})
    kwargs = {
        'json': req_data,
        'allow_redirects': False
    }

    headers = {key.lower(): value for key, value in request.headers.items()}

    # Let requests reset host and content-length for us.
    headers.pop('host', None)
    headers.pop('content-length', None)

    headers['d-source'] = headers.get('d-source', '') + ':' + str(g.server.id)

    kwargs['headers'] = headers

    cookies = request.cookies

    kwargs['cookies'] = cookies

    route = getattr(destination, 'route', None)
    has_backup = bool(isinstance(route, Route) and route.has_backup())
    default_connect_timeout = float(os.environ.get('DM_PROXY_CONNECT_TIMEOUT', defaults.PROXY_CONNECT_TIMEOUT))
    fast_connect_timeout = float(os.environ.get('DM_FAST_CONNECT_TIMEOUT', defaults.FAST_CONNECT_TIMEOUT))
    primary_connect_timeout = min(default_connect_timeout, fast_connect_timeout) if has_backup else default_connect_timeout

    try:
        return requests.request(
            request.method,
            url,
            verify=verify,
            timeout=(primary_connect_timeout, defaults.TIMEOUT_REQUEST),
            **kwargs,
        )
    except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError):
        if has_backup and route.promote_backup():
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
            backup_url = destination.url() + request.full_path
            forwarder_logger.warning(
                f"Reactive failover for {destination}: primary unreachable, retrying via {destination.route}"
            )
            if getattr(current_app, 'dm', None) and getattr(current_app.dm, 'route_manager', None):
                try:
                    current_app.dm.route_manager.refresh_table(
                        discover_new_neighbours=False,
                        check_current_neighbours=True,
                        max_num_discovery=None,
                    )
                except Exception:
                    pass
            return requests.request(
                request.method,
                backup_url,
                verify=verify,
                timeout=(default_connect_timeout, defaults.TIMEOUT_REQUEST),
                **kwargs,
            )
        raise


def set_source():
    # not call get_or_raise to allow make requests without D-Source header
    if not hasattr(g, 'source'):
        source_id, proxies = (request.headers.get('D-Source', '') + ':').split(':', 1)
        proxies = proxies.strip(':')
        source = None
        if source_id:
            source = db.session.get(Server, source_id)
        # check hidden ip on server
        if proxies:
            lp = proxies.split(':')
            neighbour = None
            if lp[-1]:
                neighbour = db.session.get(Server, lp[-1])
            if neighbour:
                save_if_hidden_ip(request.remote_addr, neighbour)
        if not source:
            source = request.headers.get('D-Source') or request.remote_addr
        elif not proxies:
            save_if_hidden_ip(request.remote_addr, source)

        if not isinstance(source, Server):
            servers = db.session.execute(select(Server).filter_by(deleted=False).join(Gate.server).where(
                Gate.ip == source)).scalars().all()
            if len(servers) == 1:
                source = servers[0]

        g.source = source


def forward_or_dispatch(*methods):
    def inner(func):
        from flask import request
        logger = logging.getLogger('dm.forwarder')

        @functools.wraps(func)
        def wrapper_decorator(*args, **kwargs):
            destination_id = None
            if 'D-Destination' in request.headers:
                destination_id = request.headers['D-Destination']
            else:
                # Get information from content
                # Code Compatibility. Use D-Destination header instead
                data = request.get_json(silent=True)
                if data is not None and 'destination' in data:
                    destination_id = data.get('destination')

            if destination_id and destination_id != str(g.server.id) and (not methods or request.method in methods):
                destination: Server = db.session.get(Server, destination_id)
                if destination is None:
                    return errors.format_error_response(errors.EntityNotFound('Server', destination_id))
                try:
                    if destination.route and (destination.route.proxy_server or destination.route.gate):
                        logger.debug(f"Forwarding request {request.method} {request.full_path} to {destination.route}")
                        resp = _proxy_request(request=request, destination=destination)
                    else:
                        return errors.format_error_response(errors.UnreachableDestination(destination, g.server))
                except requests.exceptions.RequestException as e:
                    return errors.format_error_response(errors.ProxyForwardingError(destination, e))
                else:
                    excluded_headers = {'content-encoding', 'content-length', 'transfer-encoding', 'connection'}
                    resp_headers = [(k, v) for k, v in resp.headers.items() if k.lower() not in excluded_headers]
                    return Response(resp.content, status=resp.status_code, headers=resp_headers)

            else:

                value = func(*args, **kwargs)
                return value

        return wrapper_decorator

    return inner


def _should_encrypt(securizer_method):
    """Determine if encryption should be applied based on SECURIZER_MODE config.

    Modes:
        'never'  - skip securizer entirely (dev/test)
        'always' - encrypt everything (legacy behavior)
        'auto'   - plain for intra-dimension, encrypted for cross-dimension
    """
    mode = current_app.config.get('SECURIZER_MODE', 'auto')

    if mode == 'never':
        dm_logger.debug("Securizer skipped: mode=never")
        return False

    if mode == 'always':
        if securizer_method == 'plain' and current_app.config.get('SECURIZER_PLAIN', False):
            return False
        return current_app.config.get('SECURIZER', False)

    # mode == 'auto': check if source is from same dimension
    if securizer_method == 'plain':
        return False

    from dimensigon.domain.entities.dimension import Dimension
    source = getattr(g, 'source', None)
    if Dimension.is_same_dimension(source):
        dm_logger.debug("Securizer skipped: intra-dimension traffic (mode=auto)")
        return False

    dm_logger.debug("Securizer applied: cross-dimension traffic (mode=auto)")
    return current_app.config.get('SECURIZER', False)


def securizer(func):
    from flask import request
    @functools.wraps(func)
    def wrapper_decorator(*args, **kwargs):

        cipher_key = None
        securizer_method = None
        temp_pub_key = None

        if 'D-Securizer' in request.headers:
            securizer_method = request.headers.get('D-Securizer')
            mode = current_app.config.get('SECURIZER_MODE', 'auto')
            if securizer_method == 'plain' and mode == 'always' and not current_app.config.get('SECURIZER_PLAIN', False):
                return {'error': 'plain data is not allowed'}, 406

        should_encrypt = _should_encrypt(securizer_method)

        # Whether the inbound body arrived wrapped in a transport envelope
        # (pack_msg output). The client (web/network.py:prepare_request) ALWAYS
        # envelopes the payload whenever SECURIZER is on, regardless of the
        # securizer mode. The envelope and the encryption layer are SEPARATE
        # concerns: `enveloped_data` may be plain base64 (no key/signature) for
        # intra-dimension/plain traffic, or encrypted+signed for cross-dimension
        # traffic. We must therefore UN-ENVELOPE any request that looks like an
        # envelope, gated only by SECURIZER (the transport switch), not by
        # _should_encrypt (which only governs the ENCRYPTION layer + responses).
        # unpack_msg handles both shapes transparently (it base64-decodes when
        # there is no key, and decrypts+verifies when there is). This keeps
        # pack/unpack symmetric and is the root-cause fix for peers failing to
        # join with "'scope' is a required property" on the locker endpoints.
        was_enveloped = False

        if request.method != 'GET':
            if request.is_json:
                body = request.get_json(silent=True)
                is_envelope = isinstance(body, dict) and 'enveloped_data' in body
                securizer_on = current_app.config.get('SECURIZER', False)
                # The join endpoint carries a one-time temp public key and uses
                # the dedicated pack_msg2/unpack_msg2 handshake; it must keep its
                # special handling and must never be treated as a plain envelope.
                is_join = request.path == url_for('api_1_0.join')

                if securizer_on and is_envelope and (should_encrypt or not is_join):
                    g.original_json = body
                    cipher_key = base64.b64decode(body.get('key')) if 'key' in body else cipher_key

                    try:
                        if is_join:
                            temp_pub_key = rsa.PublicKey.load_pkcs1(
                                body.pop('my_pub_key').encode('ascii'))
                            data = ntwrk.unpack_msg2(data=body,
                                                     pub_key=temp_pub_key,
                                                     priv_key=getattr(getattr(g, 'dimension', None), 'private', None),
                                                     cipher_key=cipher_key)
                        else:
                            data = ntwrk.unpack_msg(data=body)
                    except (rsa.pkcs1.VerificationError, NotValidMessage) as e:
                        return {'error': str(e),
                                'message': body}, 400

                    was_enveloped = True
                    request._cached_data = json.dumps(data)
                    request._cached_json = (data, data)

            else:
                if request.data:
                    return {'error': 'Content Type must be application/json'}, 400

        rest = tuple()
        rv = func(*args, **kwargs)
        if isinstance(rv, tuple):
            len_rv = len(rv)

            if len_rv >= 2:
                rest = rv[1:]
                rv = rv[0]

        if rv is None:
            return rv

        # Symmetric response handling: envelope the response whenever we
        # un-enveloped the request (was_enveloped), so the client's unpack_msg
        # on the response round-trips correctly. should_encrypt still drives
        # whether pack_msg additionally ENCRYPTS (cross-dimension); for plain
        # intra-dimension traffic pack_msg produces a plain base64 envelope that
        # the client transparently base64-decodes back.
        is_public_healthcheck = (
            request.path == '/healthcheck'
            and request.method == 'GET'
            and not was_enveloped
            and not isinstance(getattr(g, 'source', None), Server)
        )

        if isinstance(rv, dict):
            if request.path == url_for('api_1_0.join') and temp_pub_key:
                rv = ntwrk.pack_msg2(data=rv, pub_key=temp_pub_key,
                                     priv_key=getattr(getattr(g, 'dimension', None), 'private', None),
                                     cipher_key=cipher_key)
            elif (should_encrypt or was_enveloped) and not is_public_healthcheck:
                rv = ntwrk.pack_msg(data=rv)

        if isinstance(rv, list):
            if (should_encrypt or was_enveloped) and not is_public_healthcheck:
                rv = ntwrk.pack_msg(data=rv)

        if rest:
            rv = (rv,) + rest
        return rv

    return wrapper_decorator


def validate_schema(schema_name=None, **methods):
    from flask import request
    def decorator(f):
        @functools.wraps(f)
        def wrapper(*args, **kw):
            schema = methods.get(request.method.upper()) or methods.get(request.method.lower()) or schema_name
            if schema:
                validate(request.get_json(silent=True), schema)
            return f(*args, **kw)

        return wrapper

    return decorator


_catalog_local_mutex = threading.RLock()


def lock_catalog(f):
    @functools.wraps(f)
    def wrapper(*args, **kw):
        # check if applicant in jwt
        claims = get_jwt()
        if claims:
            if claims.get('applicant'):
                locker = db.session.get(Locker, Scope.CATALOG)
                if locker.state == State.LOCKED and locker.applicant == claims.get('applicant'):
                    try:
                        ret = f(*args, **kw)
                    except Exception as e:
                        db.session.rollback()
                        raise
                    return ret

        with _catalog_local_mutex:
            with lock_scope(Scope.CATALOG):
                try:
                    ret = f(*args, **kw)
                except Exception as e:
                    db.session.rollback()
                    raise
        return ret

    return wrapper


def rollback_on_error(f):
    @functools.wraps(f)
    def wrapper(*args, **kw):
        try:
            return f(*args, **kw)
        except Exception:
            db.session.rollback()
            raise

    return wrapper


def run_as(username: str):
    from flask import Flask
    def decorator(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            # app resolution
            app = None
            if 'app' in kwargs:
                app = kwargs['app']
            else:
                for a in args:
                    if isinstance(a, Flask):
                        app = a
                        break
                else:
                    app = current_app
            if app:
                ctx = app.app_context()
                ctx.push()
            try:
                user = User.get_by_name(username)
                if user is None:
                    raise errors.EntityNotFound("User", username, ['name'])
                from flask_jwt_extended.utils import ctx_stack
                ctx_stack.top.jwt_user = user
                jwt = {'identity': str(user.id)}
                ctx_stack.top.jwt = jwt
                return f(*args, **kwargs)
            finally:
                db.session.close()
                if app:
                    ctx.pop()

        return wrapper

    return decorator


def audit_log(action, resource_type=None):
    """Decorator to log user actions to the tamper-evident audit trail."""
    def decorator(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            result = f(*args, **kwargs)
            try:
                status_code = 200
                if isinstance(result, Response):
                    status_code = result.status_code
                elif isinstance(result, tuple) and len(result) >= 2 and isinstance(result[1], int):
                    status_code = result[1]
                # Do not record rejected/unauthenticated 4xx/5xx attempts as successful actions
                if status_code >= 400:
                    return result

                from dimensigon.domain.entities.audit import AuditEntry, ensure_audit_schema
                from flask_jwt_extended import get_jwt_identity

                ensure_audit_schema(db.engine)

                user_id = None
                current_user = getattr(g, 'current_user', None)
                if current_user is not None and getattr(current_user, 'id', None):
                    user_id = str(current_user.id)
                else:
                    try:
                        identity = get_jwt_identity()
                        if identity:
                            user_id = str(identity)
                    except Exception:
                        pass

                username = getattr(current_user, 'name', None)
                if not username and user_id:
                    try:
                        u_obj = db.session.get(User, user_id)
                        if u_obj is not None:
                            username = u_obj.name
                    except Exception:
                        pass
                req_json = request.get_json(silent=True)
                if not username and isinstance(req_json, dict):
                    username = req_json.get('username')

                res_id = (
                    kwargs.get('orchestration_id')
                    or kwargs.get('action_template_id')
                    or kwargs.get('server_id')
                    or kwargs.get('user_id')
                )
                if not res_id and 'name' in kwargs:
                    res_id = f"{kwargs.get('scope', 'global')}/{kwargs['name']}"
                elif not res_id and isinstance(req_json, dict) and req_json.get('name'):
                    scope_prefix = f"{req_json['scope']}/" if 'scope' in req_json else ''
                    res_id = f"{scope_prefix}{req_json['name']}"

                now_ts = get_now()
                last_entry = db.session.execute(
                    select(AuditEntry).order_by(AuditEntry.timestamp.desc(), AuditEntry.id.desc()).limit(1)
                ).scalars().first()
                prev_hash = getattr(last_entry, 'entry_hash', None) or 'GENESIS'
                entry_hash = AuditEntry.compute_hash(
                    prev_hash, now_ts, user_id, username, action, resource_type, res_id
                )

                entry = AuditEntry(
                    timestamp=now_ts,
                    user_id=user_id,
                    username=username,
                    action=action,
                    resource_type=resource_type,
                    resource_id=str(res_id) if res_id is not None else None,
                    details={'method': request.method, 'path': request.path},
                    ip_address=request.remote_addr,
                    user_agent=str(request.user_agent),
                    prev_hash=prev_hash,
                    entry_hash=entry_hash,
                )
                db.session.add(entry)
                db.session.commit()
            except Exception:
                db.session.rollback()  # Rollback to clean session state
            return result
        return wrapper
    return decorator


logger = logging.getLogger('dm.time')


def log_time(tag=''):
    def decorator(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            start = time.time()
            r = f(*args, **kwargs)
            elapsed = time.time() - start
            logger.debug(
                f"{getattr(f, '__name__', '')}{f' ({tag}) ' if tag else ' '}took {elapsed} seconds to complete")
            return r

        return wrapper

    return decorator
