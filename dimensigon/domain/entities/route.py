import typing as t

from sqlalchemy import inspect as sa_inspect, text

from dimensigon.network.low_level import check_host
from dimensigon.utils.typos import UUID
from dimensigon.web import db, errors

if t.TYPE_CHECKING:
    from dimensigon.domain.entities import Server, Gate


_route_cols_checked: set = set()


def ensure_route_columns(engine=None):
    """Idempotently add v3.1 route columns (rtt_ms, backup_*) on upgraded SQLite DBs."""
    eng = engine or db.engine
    if eng.url.database in (None, ':memory:'):
        return
    eng_key = str(eng.url)
    if eng_key in _route_cols_checked:
        return
    try:
        insp = sa_inspect(eng)
        if insp.has_table('L_route'):
            existing = {c['name'] for c in insp.get_columns('L_route')}
            stmts = []
            if 'rtt_ms' not in existing:
                stmts.append("ALTER TABLE L_route ADD COLUMN rtt_ms FLOAT")
            if 'backup_proxy_server_id' not in existing:
                stmts.append("ALTER TABLE L_route ADD COLUMN backup_proxy_server_id CHAR(36)")
            if 'backup_gate_id' not in existing:
                stmts.append("ALTER TABLE L_route ADD COLUMN backup_gate_id CHAR(36)")
            if 'backup_cost' not in existing:
                stmts.append("ALTER TABLE L_route ADD COLUMN backup_cost INTEGER")
            if stmts:
                with eng.begin() as conn:
                    for sql in stmts:
                        conn.execute(text(sql))
        _route_cols_checked.add(eng_key)
    except Exception:
        pass


class RouteContainer:

    def __init__(self, proxy_server: t.Optional['Server'], gate: t.Optional['Gate'], cost: t.Optional[int],
                 rtt_ms: t.Optional[float] = None):
        self.proxy_server = proxy_server
        self.gate = gate
        self.cost = cost
        self.rtt_ms = rtt_ms

    def __str__(self):
        return f"proxy_server={getattr(self.proxy_server, 'name', None)}, gate={self.gate}, cost={self.cost}"

    def __repr__(self):
        return f"RouteContainer(proxy_server={getattr(self.proxy_server, 'id', None)}, " \
               f"gate={getattr(self.gate, 'id', None)}, cost={self.cost}"

    def __iter__(self):
        yield self.proxy_server
        yield self.gate
        yield self.cost

    def __getitem__(self, item):
        if item == 0:
            return self.proxy_server
        elif item == 1:
            return self.gate
        elif item == 2:
            return self.cost
        else:
            IndexError('list index out of range')

    def __eq__(self, other):
        return isinstance(other, self.__class__) and self.cost == other.cost and self.gate == other.gate \
               and self.proxy_server == other.proxy_server


class Route(db.Model):
    __tablename__ = 'L_route'

    destination_id = db.Column(UUID, db.ForeignKey('D_server.id'), primary_key=True, nullable=False)
    proxy_server_id = db.Column(UUID, db.ForeignKey('D_server.id'))
    gate_id = db.Column(UUID, db.ForeignKey('D_gate.id'))
    cost = db.Column(db.Integer)
    rtt_ms = db.Column(db.Float, nullable=True)
    backup_proxy_server_id = db.Column(UUID, db.ForeignKey('D_server.id'), nullable=True)
    backup_gate_id = db.Column(UUID, db.ForeignKey('D_gate.id'), nullable=True)
    backup_cost = db.Column(db.Integer, nullable=True)

    destination = db.relationship("Server", foreign_keys=[destination_id], back_populates="route", lazy='joined')
    proxy_server = db.relationship("Server", foreign_keys=[proxy_server_id], lazy='joined')
    gate = db.relationship("Gate", foreign_keys=[gate_id], lazy='joined')
    backup_proxy_server = db.relationship("Server", foreign_keys=[backup_proxy_server_id], lazy='joined')
    backup_gate = db.relationship("Gate", foreign_keys=[backup_gate_id], lazy='joined')

    def __init__(self, destination: 'Server', proxy_server_or_gate: t.Union['Server', 'Gate'] = None, cost: int = None):
        # avoid cycle import
        from dimensigon.domain.entities import Server
        self.destination = destination
        # SQLAlchemy 2.x defaults to cascade_backrefs=False, so assigning a new
        # Route to an already-persistent Server does not add it to that session.
        if destination is not None:
            try:
                sess = sa_inspect(destination).session
                if sess is not None:
                    sess.add(self)
            except Exception:
                pass
        if isinstance(proxy_server_or_gate, Server):
            proxy_server = proxy_server_or_gate
            gate = None
        else:
            proxy_server = None
            gate = proxy_server_or_gate
        if proxy_server:
            if proxy_server == destination:
                raise ValueError('You must specify a gate when proxy_server equals destination')
            else:
                if cost is None or cost == 0:
                    raise ValueError("Cost must be specified and greater than 0 when proxy_server")
                self.proxy_server = proxy_server
                self.cost = cost
        elif gate:
            # check if gate is from neighbour or from a proxy server
            if destination == gate.server:
                if cost is not None and cost > 0:
                    raise ValueError("Cost must be set to 0 when defining route for a neighbour")
                self.gate = gate
                self.cost = 0
            else:
                if cost is None or cost <= 0:
                    raise ValueError("Cost must be specified and greater than 0 when gate is from a proxy_server")
                else:
                    self.proxy_server = gate.server
                    self.cost = cost
        elif cost == 0:
            # find a gateway and set that gateway as default
            if len(destination.external_gates) == 1:
                self.gate = destination.external_gates[0]
                self.cost = 0
            else:
                for gate in destination.external_gates:
                    if check_host(gate.dns or str(gate.ip), gate.port, timeout=1, retry=3, delay=0.5):
                        self.gate = gate
                        self.cost = 0
                        break
        # if not (self.gate or self.proxy_server):
        #     raise ValueError('Not a valid route')

    def validate_route(self, rc: RouteContainer):
        if rc.proxy_server:
            if not (rc.gate is None and rc.cost > 0):
                raise errors.InvalidRoute(self.destination, rc)
            if rc.proxy_server._me:
                raise errors.InvalidRoute(self.destination, rc)
        elif rc.gate:
            if not rc.cost == 0:
                raise errors.InvalidRoute(self.destination, rc)
        else:
            if rc.cost is not None:
                raise errors.InvalidRoute(self.destination, rc)

    def set_route(self, rc: RouteContainer):
        self.validate_route(rc)
        self.proxy_server, self.gate, self.cost = rc
        if getattr(rc, 'rtt_ms', None) is not None:
            self.rtt_ms = rc.rtt_ms
        elif rc.cost is None:
            self.rtt_ms = None
            self.backup_proxy_server = None
            self.backup_gate = None
            self.backup_cost = None

    def has_backup(self) -> bool:
        if self.backup_gate is not None:
            return True
        if self.backup_proxy_server is not None:
            bp_route = getattr(self.backup_proxy_server, 'route', None)
            if bp_route is not None and (bp_route.gate is not None or bp_route.proxy_server is not None):
                return True
        return False

    def promote_backup(self) -> bool:
        """Promote the pre-computed backup path onto the active route for <500ms failover."""
        if self.backup_gate is not None:
            self.proxy_server = None
            self.gate = self.backup_gate
            self.cost = 0
            self.backup_gate = None
            self.backup_proxy_server = None
            self.backup_cost = None
            return True
        if self.backup_proxy_server is not None:
            self.proxy_server = self.backup_proxy_server
            self.gate = None
            self.cost = self.backup_cost if self.backup_cost and self.backup_cost > 0 else max(1, (self.cost or 1))
            self.backup_proxy_server = None
            self.backup_gate = None
            self.backup_cost = None
            return True
        return False

    def __str__(self):
        return f"{self.destination} -> " \
               f"{self.proxy_server or self.gate}, {self.cost}"

    def __repr__(self):
        return f"Route({self.to_json()})"

    def to_json(self, human=False, include_metrics=False):
        if not self.destination.id or (self.proxy_server and not self.proxy_server.id) or (
                self.gate and not self.gate.id):
            raise RuntimeError("commit object before dump to json")
        if human:
            payload = {
                'destination': str(self.destination) if self.destination else None,
                'proxy_server': str(self.proxy_server) if self.proxy_server else None,
                'gate': str(self.gate) if self.gate else None,
                'cost': self.cost,
            }
            if include_metrics:
                payload['rtt_ms'] = self.rtt_ms
                payload['backup_proxy_server'] = str(self.backup_proxy_server) if self.backup_proxy_server else None
                payload['backup_gate'] = str(self.backup_gate) if self.backup_gate else None
                payload['backup_cost'] = self.backup_cost
            return payload
        else:
            payload = {
                'destination_id': self.destination_id,
                'proxy_server_id': self.proxy_server_id,
                'gate_id': self.gate_id,
                'cost': self.cost,
            }
            if include_metrics:
                payload['rtt_ms'] = self.rtt_ms
                payload['backup_proxy_server_id'] = self.backup_proxy_server_id
                payload['backup_gate_id'] = self.backup_gate_id
                payload['backup_cost'] = self.backup_cost
            return payload
