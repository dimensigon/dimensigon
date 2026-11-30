# Changelog

All notable changes to Dimensigon will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [3.1.1] - 2026-11-30

### Added
- **Cloud KMS KeyProvider Adapters (`AWS KMS`, `GCP Cloud KMS`, `Azure Key Vault`)**: Added `AWSKMSKeyProvider` (`DM_KEY_PROVIDER=aws-kms`, `DM_AWS_KMS_KEY_ID`), `GCPKMSKeyProvider` (`DM_KEY_PROVIDER=gcp-kms`, `DM_GCP_KMS_KEY_NAME`), and `AzureKeyVaultKeyProvider` (`DM_KEY_PROVIDER=azure-kv`, `DM_AZURE_KV_KEY_ID` or `DM_AZURE_KV_URL` + `DM_AZURE_KV_KEY_NAME`) using envelope-encrypted DEKs (`0600` `.dek` file or stateless `DM_KMS_WRAPPED_DEK` + `DM_KMS_CACHE_TTL` process-memory cache).

### Changed
- **Post-Quantum Safe `AES-256-GCM` Default Cipher at Rest**: Changed `DEFAULT_VAULT_CIPHER` in `dimensigon/security/keystore.py` from `fernet` (`AES-128-CBC`) to `aes256gcm` (`AES-256-GCM` AEAD, ~128-bit post-quantum security under Grover's algorithm), while preserving 100% transparent read compatibility for existing `FERNET:v1:` and legacy `PickleType` records (`DM_VAULT_CIPHER=fernet` remains available as an explicit opt-in).

## [3.1.0] - 2026-11-30

### Added

#### Vault Security, Versioning & Automated Rotation
- **Vault Encryption at Rest (`EncryptedVaultValue`)**: All secrets stored in `D_vault` and `L_vault_version` are now encrypted at rest using Fernet (`AES-128-CBC` + `HMAC-SHA256`, default) or `AES-256-GCM` (`DM_VAULT_CIPHER=aes256gcm`), with transparent read-path migration for legacy `PickleType` records.
- **Pluggable Keystore & PKCS#11 HSM Support**: Added `KeyProvider` abstraction (`dimensigon/security/keystore.py`) supporting `FileKeyProvider` (HKDF-SHA256 derived `.vault.key` with `0600` permissions), `EnvKeyProvider` (`DM_VAULT_MASTER_KEY`), and `PKCS11KeyProvider` (`DM_KEY_PROVIDER=pkcs11` for hardware security modules).
- **Secret Versioning & Instant Rollback**: Added `VaultVersion` (`L_vault_version`), `GET /api/v1.0/vault/<scope>/<name>/versions`, `POST /api/v1.0/vault/<scope>/<name>/rollback/<version>`, and `dshell vault history` / `dshell vault rollback`.
- **Scheduled & On-Demand Secret Rotation**: Added `VaultRotationPolicy` (`L_vault_rotation`) integrated into `SchedulerService`, `POST /api/v1.0/vault/<scope>/<name>/rotate`, `GET/PUT/DELETE /api/v1.0/vault/<scope>/<name>/rotation`, and `dshell vault rotate`.

#### Sub-Second Mesh Heartbeats, Fast Failover & Latency Routing
- **5-Second Active Neighbour Heartbeats**: Added `POST /health/beat` and `ClusterManager` 5s async heartbeat probing (`DM_HEARTBEAT_PERIOD=5`) with automatic route table refresh after 3 missed beats (`15s`).
- **Sub-500ms Reactive Proxy Failover**: `RouteManager` now pre-computes secondary `backup_proxy_server` / `backup_gate` candidates on `L_route`; `_proxy_request` switches immediately to the backup route on `ConnectTimeout` / `ConnectionError` (`DM_FAST_CONNECT_TIMEOUT=0.4`).
- **EWMA RTT Latency-Aware Routing**: Measured gate/heartbeat RTT (`rtt_ms`) is stored on `Route` and selectable via `DM_ROUTING_METRIC=latency|hops` (`GET /api/v1.0/routes?metrics=true`).

#### Tamper-Evident Audit Trail & Granule Bootstrap
- **SHA-256 Hash-Chained Audit Log**: `AuditEntry` (`L_audit_log`) now chains `prev_hash` and `entry_hash` across every recorded action, auto-creates/migrates its schema on startup, captures `username` on `/login` and JWT-authenticated mutations across Vault, Orchestrations, Action Templates, Servers, and Joins, and exposes `GET /api/v1.0/audit`, `GET /api/v1.0/audit/verify`, `GET /dm-webmanager/api/audit/verify`, and `dshell audit list|verify`.
- **Declarative Granules (`DM_GRANULES`)**: `Server.set_initial()` automatically populates node granules from the comma-separated `DM_GRANULES` environment variable during `dimensigon new` and `dimensigon join`.
- **Optional Redis Shared State**: Added `dimensigon/web/shared_state.py` for multi-replica WebManager rate-limit, token-blacklist, and WebSocket event sharing when `DIMENSIGON_REDIS_URL` is configured.

### Changed & Fixed
- **145x Faster RSA Transport Crypto**: Replaced pure-Python `rsa` operations in `dimensigon/network/encryptation.py` with OpenSSL-backed `cryptography.hazmat` (`~2.2 ms` vs `~320 ms` per 2048-bit sign+encrypt cycle) and skipped redundant client-side `pack_msg` envelopes for intra-dimension TLS peers when `SECURIZER_MODE=auto`, cutting majority quorum Vault writes from `~7.4s` to `<0.5s` and reporting exact minority grant counts (e.g. `3/7`).
- **Zero-Retry Simultaneous Mesh Joins**: Added on-the-fly gate probing for newly joined unrouted peers in `_acquire_catalog_quorum_lock()`, pooled `aiohttp.ClientSession` per lock batch, and tightened `CatalogManager` / `RouteManager` warmup sweeps so 7-node simultaneous joins succeed on attempt 1 and converge in `<30s`.

## [3.0.0] - 2026-04-11

### Added

#### Phase 1: Foundation
- SQLAlchemy 2.x migration — full codebase modernization (57 files, select() style queries)
- Security layer simplification — SECURIZER_MODE config (auto/always/never)
- forward_or_dispatch fix — GET requests no longer crash with 400/415
- Lightweight health endpoint — GET /health with detail mode and caching
- Authentication flow rework — JWT cookie auth, RBAC (administrator/operator/readonly), login page, token blacklist

#### Phase 2: Core UX
- Real-time execution monitoring — WebSocket-powered with live DAG visualization
- Visual orchestration builder — drag-and-drop with DAG validation and cycle detection
- Server topology visualization — interactive network graph with health status
- Dashboard widgets — success rate trends, top failures, recent activity feed
- Execution history diff — side-by-side comparison with step-level status changes
- Prometheus metrics endpoint — 6 metrics at /metrics with auto-instrumentation

#### Phase 3: Features
- Webhook/event system — CRUD API with exponential backoff retry (max 5)
- Scheduled orchestrations — cron syntax with timezone support and missed-run policies
- Audit log — immutable action tracking with @audit_log decorator
- Orchestration versioning — immutable snapshots, diff, non-destructive rollback
- Container-native deployment — Docker HEALTHCHECK, DNS discovery, graceful shutdown

#### Phase 4: AI & Polish
- Context-aware AI chat — sidebar with review/modify modes and rate limiting
- AI-powered troubleshooting — 10 built-in error patterns with confidence scoring
- Template marketplace — browsable library with categories, search, and ratings
- DShell auto-complete — fuzzy matching for orchestrations, parameters, and servers

#### Phase 5: Advanced
- Interactive step debugger — breakpoints, inspect, modify, rerun, variable inspection
- DShell web terminal — browser-based DShell with session management
- Natural language orchestration runner — intent resolution with disambiguation
- Training data feedback loop — quality scoring and admin review queue
- Multi-dimension federation — peer management with trust lifecycle

### Changed
- Default SECURIZER_MODE changed from 'always' to 'auto'
- Dashboard now uses httpOnly cookie auth instead of localStorage
- All Model.query patterns replaced with select() style (SQLAlchemy 2.x)
- TypeDecorator base class now sets cache_ok = True

### Dependencies Added
- flask-sock>=0.7.0 (WebSocket support)
- prometheus-client>=0.20.0 (metrics endpoint)
- croniter>=1.3.0 (cron schedule parsing)
- SQLAlchemy>=2.0,<3.0 (pinned for 2.x)

### Documentation
- 26 tutorial files (10,321 lines) covering all 25 features
- Tutorial index at docs/tutorials/00-index.md

## [2.0.0] - 2025-10-29

### Added

#### DM-WebManager - Administration GUI
- Complete web-based administration interface with cyberpunk neon theme
- **Dashboard**: Real-time metrics with auto-refresh (executions, success rate, failures)
- **Data Dictionary Browser**: Full schema introspection for all entities
  - Orchestration schemas with DAG structure and dependencies
  - Action Template schemas with input/output validation
  - Entity column definitions, relationships, and constraints
  - Full-text search across data dictionary
- **Executions Viewer**: Real-time monitoring with advanced filtering
  - Filter by status (running, success, failed)
  - Filter by time range, orchestration, server
  - Pagination (50-200 items/page)
  - Step-by-step execution details with timing breakdowns
  - stdout/stderr output viewing
- **Flask-Admin Integration**: Traditional CRUD interface
  - Orchestrations management with CSV/JSON export
  - Action Templates management with export
  - Steps viewing and management
  - Executions monitoring (read-only)
  - Server infrastructure management
- **API v2.0**: 14 new RESTful endpoints
  - `/api/v2/data-dictionary/*` (7 endpoints)
  - `/api/v2/executions/*` (7 endpoints)
  - Full JWT authentication
  - JSON response format

#### Dependencies
- **Flask-Admin** 1.6.1 - Administration interface framework
- **WTForms** 3.0.0 - Form validation and rendering

### Changed

#### Breaking Changes
- **BREAKING**: Minimum Python version is now **3.8** (was 3.6)
  - Python 3.6 and 3.7 are no longer supported
  - Tested on Python 3.8, 3.9, 3.10, 3.11, and 3.12
  - Removed `dataclasses` dependency (built-in since Python 3.7)
- **BREAKING**: Flask upgraded to **2.3.x** (from 1.1.2)
  - Requires code changes if using deprecated Flask internals
  - `_app_ctx_stack` removed, use `current_app.app_context()`
- **BREAKING**: Flask-SQLAlchemy upgraded to **3.0.x** (from 2.4.4)
  - Major API changes in session management
  - `create_scoped_session` removed
  - `BaseQuery` moved to `flask_sqlalchemy.query.Query`
  - `_mapper_zero()` removed, use `sqlalchemy.inspect()`

#### Dependency Updates - Security Critical
- **cryptography**: 3.4.5 → 42.0.8 (🔴 CRITICAL - Fixed CVE-2024-26130 and others)
- **jinja2**: 2.11.3 → 3.1.4 (🔴 CRITICAL - Fixed CVE-2024-22195, CVE-2024-34064)
- **PyYAML**: 5.4.1 → 6.0.1 (🔴 CRITICAL - Multiple CVE fixes)
- **requests**: 2.25.1 → 2.32.0 (🟡 Security improvements)

#### Dependency Updates - Framework
- **aiohttp**: 3.7.3 → 3.9.5
- **click**: 7.1.2 → 8.1.7
- **dill**: 0.3.3 → 0.3.8
- **gunicorn**: 20.0.4 → 22.0.0
- **Flask-JWT-Extended**: 4.0.2 → 4.6.0
- **Flask-RESTful**: 0.3.8 → 0.3.10
- **jsonschema**: 3.2.0 → 4.21.0
- **packaging**: 20.9 → 24.0
- **passlib**: 1.7.4 → 1.7.4 (security audit passed)
- **prompt_toolkit**: 3.0.16 → 3.0.47
- **Pygments**: 2.8.0 → 2.18.0
- **python-dateutil**: 2.8.1 → 2.9.0
- **RestrictedPython**: 5.1 → 7.0
- **rsa**: 4.7.1 → 4.9
- **schema**: 0.7.4 → 0.7.7
- **six**: 1.15.0 → 1.16.0
- **watchdog**: 2.0.0 → 4.0.0

### Security

#### Critical Vulnerability Fixes
- **🔴 CRITICAL**: Fixed Remote Code Execution (RCE) vulnerability in pickle deserialization
  - `dimensigon/network/encryptation.py` now prioritizes JSON deserialization
  - Pickle support maintained only for legacy compatibility with migration path
  - Added security warning for future pickle removal
- **🔴 CRITICAL**: Fixed 10+ CVEs in cryptography library (3.4.5 → 42.0.8)
- **🔴 CRITICAL**: Fixed multiple CVEs in jinja2 (2.11.3 → 3.1.4)
- **🔴 CRITICAL**: Fixed YAML parsing vulnerabilities in PyYAML (5.4.1 → 6.0.1)
- **🟡 MEDIUM**: Updated requests library for security improvements (2.25.1 → 2.32.0)

### Fixed

#### Flask 2.3+ Compatibility
- Fixed `ImportError: cannot import name '_app_ctx_stack' from 'flask.globals'`
  - Updated `dimensigon/web/extensions/flask_executor/executor.py`
  - Now uses `current_app._get_current_object()` and `app.app_context()`
- Fixed Flask context handling in background tasks

#### Flask-SQLAlchemy 3.0 Compatibility
- Fixed `AttributeError: 'QueryWithSoftDelete' object has no attribute '_mapper_zero'`
  - Updated `dimensigon/web/helpers.py`
  - Now uses `sqlalchemy.inspect()` for mapper introspection
- Fixed `AttributeError: create_scoped_session` in test infrastructure
  - Updated `tests/helpers.py`
  - Added fallback for Flask-SQLAlchemy 2.x and 3.0+
- Added compatibility layer for `BaseQuery` import

#### Python 3.8+ Compatibility
- Fixed `collections.Iterable` deprecation → `collections.abc.Iterable`
  - Updated `dimensigon/utils/helpers.py`
- Fixed invalid escape sequences in docstrings (added `r` prefix)
- Fixed invalid regex escape sequences (added raw strings)
  - Updated `dimensigon/web/helpers.py`

#### SQLAlchemy 2.0 Compatibility
- Added `__allow_unmapped__ = True` to base entities
  - Updated `dimensigon/domain/entities/base.py`
  - Resolves SQLAlchemy 2.0 type annotation warnings

### Deprecated

The following features are deprecated and will be removed in future versions:

- **Pickle deserialization** (Security): Will be removed in v3.0.0
  - Migrate to JSON-based message passing
  - Current implementation logs warnings for pickle usage
- **Python 3.8**: Support will end when Python 3.8 reaches EOL (October 2024)
  - Recommend upgrading to Python 3.10+ for best experience

### Documentation

#### New Documentation
- **UPGRADE_REPORT.md** (500 lines): Comprehensive upgrade guide
  - Security fixes documentation
  - Dependency migration path
  - Breaking changes and mitigation strategies
- **DM_WEBMANAGER_README.md** (500 lines): Complete GUI user guide
  - Feature documentation with examples
  - API reference for all v2.0 endpoints
  - Troubleshooting guide
  - Development guide for customization
- **GUI_IMPLEMENTATION_SUMMARY.md** (450 lines): Technical implementation details
  - Architecture overview
  - Component breakdown
  - Performance considerations
- **DIMENSIGON_2.0_FINAL_REPORT.md** (647 lines): Project completion report
  - Executive summary
  - Complete implementation analysis
  - Deployment guide
  - Testing status
- **HIVE_MIND_RESUMPTION_REPORT.md** (493 lines): Session analysis
  - Bug discovery and fixes
  - Validation results
- **PRE_MERGE_ANALYSIS.md**: Merge readiness assessment
  - Critical issues and fixes
  - Recommendations
- **QUICK_START.md** (99 lines): Getting started guide
- **DOCKER_DEPLOYMENT.md** (508 lines): Docker deployment guide

### Testing

- **Unit Tests**: 127/129 passing (98.4%)
  - 2 test logic failures (not infrastructure)
- **Test Infrastructure**: Updated for Flask-SQLAlchemy 3.0
- **Total Tests**: 425 tests collected
- **Test Coverage**: Estimated 70%+ code coverage

### Performance

- **Optimizations Identified** (not yet implemented):
  - Database query optimization: 30-40% improvement potential
  - Redis caching layer: 25-35% improvement potential
  - Code modernization: 5-15% improvement potential
  - **Total Estimated**: 30-60% improvement in critical paths

### Migration Notes

#### Required Actions
1. **Upgrade Python**: Minimum version is now 3.8
   ```bash
   python --version  # Must be 3.8 or higher
   ```

2. **Update Dependencies**:
   ```bash
   pip install --upgrade -e .
   ```

3. **Verify Compatibility**:
   ```bash
   python -c "from dimensigon.domain.entities import Server; print('✅ OK')"
   ```

4. **Test Your Orchestrations**:
   - Verify all orchestrations run correctly
   - Test action templates
   - Validate custom integrations

#### Optional Actions
- Enable DM-WebManager GUI at `/dm-webmanager/dashboard`
- Explore Data Dictionary Browser
- Set up execution monitoring
- Configure Flask-Admin at `/admin`

See `UPGRADE_REPORT.md` for detailed migration guide.

---

## [0.3.4] - 2025-01-XX

### Fixed
- Fixed issue with KeyError

### Changed
- Updated Makefile

---

## [0.3.3] - Previous Release

(Previous changelog entries...)

---

## Version Numbering

Dimensigon follows [Semantic Versioning](https://semver.org/):
- **MAJOR** version (2.x.x): Incompatible API changes
- **MINOR** version (x.1.x): Backward-compatible functionality additions
- **PATCH** version (x.x.1): Backward-compatible bug fixes

---

## Support

- **GitHub Issues**: https://github.com/dimensigon/dimensigon/issues
- **Documentation**: See markdown files in repository
- **Security Issues**: Report via GitHub Security Advisory

---

**Dimensigon 2.0** - Built for the Future 🚀
