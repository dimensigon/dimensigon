import secrets
import threading
import typing as t
import uuid

from sqlalchemy import Boolean, Column, Integer, String, Text, Index, func, inspect as sa_inspect, select
from sqlalchemy.types import TypeDecorator

from dimensigon.domain.entities import User
from dimensigon.domain.entities.base import DistributedEntityMixin, SoftDeleteMixin
from dimensigon.security.keystore import encrypt_vault_value, decrypt_vault_value
from dimensigon.utils.helpers import get_now
from dimensigon.utils.typos import UUID, Id, UtcDateTime
from dimensigon.web import db

_vault_aux_lock = threading.Lock()
_initialized_vault_engines = set()


class EncryptedVaultValue(TypeDecorator):
    """Encrypts Vault values at rest using Post-Quantum safe AES-256-GCM (default) or Fernet."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return encrypt_vault_value(value)

    def process_result_value(self, value, dialect):
        return decrypt_vault_value(value)


class Vault(DistributedEntityMixin, SoftDeleteMixin, db.Model):
    __tablename__ = 'D_vault'

    user_id = db.Column(UUID, db.ForeignKey('D_user.id'), primary_key=True)
    scope = db.Column(db.String(100), primary_key=True, default='global')
    name = db.Column(db.String(100), primary_key=True)
    _old_name = db.Column(db.String(100))
    value = db.Column(EncryptedVaultValue)

    user = db.relationship("User")

    def to_json(self, human=False, **kwargs):
        dto = super().to_json(**kwargs)
        dto.update(name=self.name, value=self.value)
        if self.scope:
            dto.update(scope=self.scope)
        if human:
            dto.update(user={'id': self.user.id, 'name': self.user.name})
        else:
            dto.update(user_id=self.user_id or getattr(self.user, 'id', None))
        return dto

    @classmethod
    def from_json(cls, kwargs):
        super().from_json(kwargs)
        from dimensigon.web.helpers import get_or_raise
        kwargs['user'] = get_or_raise(User, kwargs.pop('user_id', None))
        uid = getattr(kwargs.get('user'), 'id', None)
        sc = kwargs.get('scope', 'global')
        nm = kwargs.get('name')
        o = db.session.get(cls, (uid, sc, nm))
        if o:
            value_changed = ('value' in kwargs and o.value != kwargs['value'])
            for k, v in kwargs.items():
                if getattr(o, k) != v:
                    setattr(o, k, v)
            if value_changed and not getattr(o, 'deleted', False):
                try:
                    record_vault_version(str(uid), sc, nm, o.value, author='catalog_sync')
                except Exception:
                    pass
            return o
        else:
            return cls(**kwargs)

    @classmethod
    def get_variables_from(cls, user: t.Union[Id, User], scope='global'):
        if isinstance(user, User):
            user_id = user.id
        else:
            user_id = user
        return {
            vault.name: vault.value
            for vault in db.session.execute(
                select(cls).filter_by(user_id=user_id, scope=scope, deleted=False)
            ).scalars().all()
        }

    def __str__(self):
        return f"Vault({self.user}:{self.scope}[{self.name}=<encrypted>])"


class VaultVersion(db.Model):
    """Immutable version history of encrypted Vault secrets for auditing and rollback."""

    __tablename__ = 'L_vault_version'

    id = Column(UUID, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String(36), nullable=False)
    scope = Column(String(100), nullable=False, default='global')
    name = Column(String(100), nullable=False)
    version_number = Column(Integer, nullable=False)
    value = Column(EncryptedVaultValue, nullable=True)
    author = Column(String(128), nullable=True)
    created_at = Column(UtcDateTime(timezone=True), default=get_now, nullable=False)

    __table_args__ = (
        Index('ix_vault_version_lookup', 'user_id', 'scope', 'name', 'version_number'),
    )

    def to_dict(self, include_value: bool = False) -> dict:
        d = {
            'id': str(self.id),
            'user_id': self.user_id,
            'scope': self.scope,
            'name': self.name,
            'version': self.version_number,
            'author': self.author,
            'created_at': self.created_at.strftime('%Y-%m-%dT%H:%M:%SZ') if self.created_at else None,
        }
        if include_value:
            d['value'] = self.value
        return d


class VaultRotationPolicy(db.Model):
    """Scheduled secret rotation policy executed by SchedulerService."""

    __tablename__ = 'L_vault_rotation'

    id = Column(UUID, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String(36), nullable=False)
    scope = Column(String(100), nullable=False, default='global')
    name = Column(String(100), nullable=False)
    cron_expr = Column(String(100), nullable=False)
    secret_length = Column(Integer, nullable=False, default=32)
    orchestration_id = Column(String(36), nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    last_rotated_at = Column(UtcDateTime(timezone=True), nullable=True)
    next_rotation_at = Column(UtcDateTime(timezone=True), nullable=True)
    created_at = Column(UtcDateTime(timezone=True), default=get_now, nullable=False)

    __table_args__ = (
        Index('ix_vault_rotation_lookup', 'user_id', 'scope', 'name', unique=True),
    )

    def to_dict(self) -> dict:
        return {
            'id': str(self.id),
            'user_id': self.user_id,
            'scope': self.scope,
            'name': self.name,
            'cron_expr': self.cron_expr,
            'secret_length': self.secret_length,
            'orchestration_id': self.orchestration_id,
            'enabled': self.enabled,
            'last_rotated_at': self.last_rotated_at.strftime('%Y-%m-%dT%H:%M:%SZ') if self.last_rotated_at else None,
            'next_rotation_at': self.next_rotation_at.strftime('%Y-%m-%dT%H:%M:%SZ') if self.next_rotation_at else None,
        }


def ensure_vault_auxiliary_tables(engine=None) -> None:
    eng = engine or db.engine
    if not getattr(eng.url, 'database', None) or eng.url.database == ':memory:':
        return
    eng_id = id(eng)
    if eng_id in _initialized_vault_engines:
        return
    with _vault_aux_lock:
        if eng_id in _initialized_vault_engines:
            return
        try:
            insp = sa_inspect(eng)
            if not insp.has_table('L_vault_version'):
                VaultVersion.__table__.create(bind=eng, checkfirst=True)
            if not insp.has_table('L_vault_rotation'):
                VaultRotationPolicy.__table__.create(bind=eng, checkfirst=True)
            _initialized_vault_engines.add(eng_id)
        except Exception:
            pass


def record_vault_version(user_id: str, scope: str, name: str, value: t.Any,
                         author: t.Optional[str] = None, session=None) -> VaultVersion:
    sess = session or db.session
    ensure_vault_auxiliary_tables(sess.get_bind())
    uid_str = str(user_id)
    max_ver = sess.execute(
        select(func.max(VaultVersion.version_number)).where(
            VaultVersion.user_id == uid_str,
            VaultVersion.scope == scope,
            VaultVersion.name == name,
        )
    ).scalar() or 0
    ver = VaultVersion(
        user_id=uid_str,
        scope=scope,
        name=name,
        version_number=max_ver + 1,
        value=value,
        author=author,
    )
    sess.add(ver)
    return ver


def generate_rotated_secret(length: int = 32) -> str:
    n_bytes = max(16, min(int(length), 128))
    return secrets.token_urlsafe(n_bytes)[:max(16, int(length))]
