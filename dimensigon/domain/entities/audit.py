"""Tamper-evident audit log entity for tracking user and cluster actions."""
import hashlib
import json
import threading
import uuid

from sqlalchemy import Column, String, JSON, Index, inspect as sa_inspect, select, text

from dimensigon.utils.helpers import get_now
from dimensigon.utils.typos import UUID, UtcDateTime
from dimensigon.web import db

_schema_lock = threading.Lock()
_initialized_engines = set()


class AuditEntry(db.Model):
    __tablename__ = 'L_audit_log'

    id = Column(UUID, primary_key=True, default=lambda: str(uuid.uuid4()))
    timestamp = Column(UtcDateTime, default=get_now, nullable=False)
    user_id = Column(String(36), nullable=True)
    username = Column(String(256), nullable=True)
    action = Column(String(64), nullable=False)
    resource_type = Column(String(128), nullable=True)
    resource_id = Column(String(256), nullable=True)
    details = Column(JSON, nullable=True)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(String(512), nullable=True)
    prev_hash = Column(String(64), nullable=True)
    entry_hash = Column(String(64), nullable=True)

    __table_args__ = (
        Index('ix_audit_log_timestamp', 'timestamp'),
        Index('ix_audit_log_user_id', 'user_id'),
    )

    @staticmethod
    def compute_hash(prev_hash, timestamp, user_id, username, action, resource_type, resource_id) -> str:
        ts_str = timestamp.strftime('%Y-%m-%dT%H:%M:%S.%fZ') if hasattr(timestamp, 'strftime') else str(timestamp or '')
        canonical = json.dumps([
            prev_hash or 'GENESIS',
            ts_str,
            str(user_id or ''),
            str(username or ''),
            str(action or ''),
            str(resource_type or ''),
            str(resource_id or ''),
        ], separators=(',', ':'), sort_keys=False)
        return hashlib.sha256(canonical.encode('utf-8')).hexdigest()

    def to_dict(self) -> dict:
        return {
            'id': str(self.id),
            'timestamp': self.timestamp.strftime('%Y-%m-%dT%H:%M:%SZ') if self.timestamp else None,
            'user_id': self.user_id,
            'username': self.username,
            'action': self.action,
            'resource_type': self.resource_type,
            'resource_id': self.resource_id,
            'details': self.details,
            'ip_address': self.ip_address,
            'prev_hash': self.prev_hash,
            'entry_hash': self.entry_hash,
        }

    def __repr__(self):
        return f'<AuditEntry {self.action} by {self.username} at {self.timestamp}>'


def ensure_audit_schema(engine=None) -> None:
    """Idempotently ensure L_audit_log and hash-chain columns exist on fresh or upgraded DBs."""
    eng = engine or db.engine
    if not getattr(eng.url, 'database', None) or eng.url.database == ':memory:':
        return
    eng_id = id(eng)
    if eng_id in _initialized_engines:
        return
    with _schema_lock:
        if eng_id in _initialized_engines:
            return
        try:
            insp = sa_inspect(eng)
            if not insp.has_table('L_audit_log'):
                AuditEntry.__table__.create(bind=eng, checkfirst=True)
            else:
                cols = {c['name'] for c in insp.get_columns('L_audit_log')}
                with eng.begin() as conn:
                    if 'prev_hash' not in cols:
                        conn.execute(text('ALTER TABLE L_audit_log ADD COLUMN prev_hash VARCHAR(64)'))
                    if 'entry_hash' not in cols:
                        conn.execute(text('ALTER TABLE L_audit_log ADD COLUMN entry_hash VARCHAR(64)'))
            _initialized_engines.add(eng_id)
        except Exception:
            pass


def verify_audit_chain(session=None) -> dict:
    """Verify cryptographic hash-chain integrity across all chained audit entries."""
    sess = session or db.session
    ensure_audit_schema(sess.get_bind())
    rows = sess.execute(select(AuditEntry).order_by(AuditEntry.timestamp.asc(), AuditEntry.id.asc())).scalars().all()
    expected_prev = 'GENESIS'
    checked = 0
    for row in rows:
        if row.entry_hash is None:
            # Legacy pre-3.1 entry before hash-chaining was enabled
            continue
        checked += 1
        actual_prev = row.prev_hash or 'GENESIS'
        if actual_prev != expected_prev:
            return {
                'valid': False,
                'checked': checked,
                'total': len(rows),
                'broken_at_id': str(row.id),
                'reason': 'prev_hash_mismatch',
            }
        recomputed = AuditEntry.compute_hash(
            row.prev_hash, row.timestamp, row.user_id, row.username,
            row.action, row.resource_type, row.resource_id,
        )
        if recomputed != row.entry_hash:
            return {
                'valid': False,
                'checked': checked,
                'total': len(rows),
                'broken_at_id': str(row.id),
                'reason': 'entry_hash_mismatch',
            }
        expected_prev = row.entry_hash
    return {
        'valid': True,
        'checked': checked,
        'total': len(rows),
        'head_hash': expected_prev if checked > 0 else None,
    }
