from flask import request
from flask_jwt_extended import jwt_required, get_jwt_identity
from flask_restful import Resource
from sqlalchemy import distinct, select

from dimensigon.domain.entities import User, Vault
from dimensigon.domain.entities.vault import record_vault_version
from dimensigon.web import errors, db
from dimensigon.web.decorators import forward_or_dispatch, securizer, lock_catalog, validate_schema, audit_log
from dimensigon.web.helpers import filter_query, check_param_in_uri, get_or_raise
from dimensigon.web.json_schemas import vault_post, vaults_post, vault_put


def _current_author() -> str:
    uid = get_jwt_identity()
    if uid:
        u = db.session.get(User, uid)
        if u is not None:
            return u.name
    return str(uid or 'unknown')


class VaultList(Resource):

    @forward_or_dispatch()
    @jwt_required()
    @securizer
    def get(self):
        if check_param_in_uri('scopes'):
            stmt = select(distinct(Vault.scope)).where(
                Vault.user_id == get_jwt_identity(), Vault.deleted == False
            )
            return [r[0] for r in db.session.execute(stmt).all()]
        elif check_param_in_uri('vars'):
            stmt = select(distinct(Vault.name)).where(
                Vault.user_id == get_jwt_identity(), Vault.deleted == False
            )
            if 'scope' in request.args:
                stmt = stmt.where(Vault.scope == request.args.get('scope'))
            stmt = stmt.order_by(Vault.name)
            return [r[0] for r in db.session.execute(stmt).all()]
        else:
            stmt = filter_query(Vault, request.args, exclude=["user_id", "value"]).where(
                Vault.user_id == get_jwt_identity())
            return [vault.to_json(no_delete=True, human=check_param_in_uri('human'))
                    for vault in db.session.execute(stmt).scalars().all()]

    @forward_or_dispatch()
    @jwt_required()
    @securizer
    @validate_schema(vaults_post)
    @lock_catalog
    @audit_log('vault.create', 'Vault')
    def post(self):
        data = request.get_json()
        scope = data.get('scope', 'global')
        uid = get_jwt_identity()
        v = db.session.get(Vault, (uid, scope, data['name']))
        if v and not v.deleted:
            raise errors.EntityAlreadyExists("Vault", (scope, data['name']), ("scope", "name"))

        if v and v.deleted:
            v.deleted = False
            v.value = data['value']
        else:
            v = Vault(user_id=uid, scope=scope, name=data['name'], value=data['value'])
            db.session.add(v)
        record_vault_version(uid, scope, data['name'], data['value'], author=_current_author())
        db.session.commit()
        return {}, 204


class VaultResource(Resource):

    @forward_or_dispatch()
    @jwt_required()
    @securizer
    def get(self, name, scope='global'):
        return get_or_raise(Vault, (get_jwt_identity(), scope, name)).to_json(human=check_param_in_uri('human'),
                                                                              no_delete=True)

    @forward_or_dispatch()
    @jwt_required()
    @securizer
    @validate_schema(vault_post)
    @lock_catalog
    @audit_log('vault.update', 'Vault')
    def post(self, name, scope='global'):
        data = request.get_json()
        uid = get_jwt_identity()
        v = get_or_raise(Vault, (uid, scope, name))

        v.value = data['value']
        record_vault_version(uid, scope, name, data['value'], author=_current_author())
        db.session.commit()
        return {}, 204

    @forward_or_dispatch()
    @jwt_required()
    @securizer
    @validate_schema(vault_put)
    @lock_catalog
    @audit_log('vault.put', 'Vault')
    def put(self, name, scope='global'):
        data = request.get_json()
        uid = get_jwt_identity()
        v = db.session.get(Vault, (uid, scope, name))
        if v is None:
            v = Vault(user_id=uid, scope=scope, name=name)
            db.session.add(v)
        elif v.deleted:
            v.deleted = False
        v.value = data['value']
        record_vault_version(uid, scope, name, data['value'], author=_current_author())
        db.session.commit()
        return {}, 204

    @forward_or_dispatch()
    @jwt_required()
    @securizer
    @lock_catalog
    @audit_log('vault.delete', 'Vault')
    def delete(self, name, scope='global'):
        v = get_or_raise(Vault, (get_jwt_identity(), scope, name))
        v.delete()
        db.session.commit()
        return {}, 204
