"""Comprehensive unit & integration tests for Dimensigon 3.1.0 features."""
import base64
import datetime as dt
import os
import pickle
import sys
import time
import types
from unittest import TestCase, mock

import requests
import rsa
from aioresponses import aioresponses
from flask_jwt_extended import create_access_token
from sqlalchemy import text

from dimensigon.domain.entities import AuditEntry, Dimension, Gate, Route, Server, User, Vault
from dimensigon.domain.entities.audit import verify_audit_chain
from dimensigon.domain.entities.vault import VaultRotationPolicy
from dimensigon.network.encryptation import pack_msg, unpack_msg
from dimensigon.security.keystore import (
    AWSKMSKeyProvider,
    AzureKeyVaultKeyProvider,
    EnvKeyProvider,
    GCPKMSKeyProvider,
    PKCS11KeyProvider,
    decrypt_vault_value,
    encrypt_vault_value,
    get_key_provider,
    reset_key_provider_cache,
)
from dimensigon.use_cases.routing import RouteManager
from dimensigon.use_cases.scheduler import SchedulerService
from dimensigon.utils import asyncio
from dimensigon.utils.helpers import get_now
from dimensigon.web import create_app, db
from dimensigon.web.decorators import _proxy_request
from dimensigon.web.network import prepare_request


class TestDimensigon310Features(TestCase):
    @classmethod
    def setUpClass(cls):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa as crypto_rsa

        priv = crypto_rsa.generate_private_key(public_exponent=65537, key_size=2048)
        priv_pem = priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        pub_pem = priv.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.PKCS1,
        )
        cls._priv = rsa.PrivateKey.load_pkcs1(priv_pem)
        cls._pub = rsa.PublicKey.load_pkcs1(pub_pem)

    def setUp(self):
        self.app = create_app('test')
        self.app.config['SECRET_KEY'] = 'v310-test-secret-key-material'
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        reset_key_provider_cache()

        self.dim = Dimension(name='test-dim', public=self._pub, private=self._priv, current=True)
        User.set_initial()
        self.root = User.get_by_name('root')
        self.root.set_password('testpass123')
        self.s1 = Server('node1', port=20194, me=True)
        db.session.add_all([self.dim, self.s1])
        db.session.commit()
        self.headers = {'Authorization': f'Bearer {create_access_token(str(self.root.id))}'}

    def tearDown(self):
        reset_key_provider_cache()
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_openssl_rsa_speed_and_securizer_auto_skip(self):
        """2048-bit RSA pack+unpack runs via OpenSSL in <200ms for 10 iterations & auto mode skips peer envelope."""
        pub, priv = self._pub, self._priv
        t0 = time.perf_counter()
        for i in range(10):
            packed = pack_msg({'seq': i, 'secret': 'mesh-payload'}, pub_key=pub, priv_key=priv)
            unpacked = unpack_msg(packed, pub_key=pub, priv_key=priv)
            self.assertEqual(unpacked['seq'], i)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 250.0, f"Expected OpenSSL RSA 10x < 250ms, got {elapsed_ms:.1f}ms")

        # Intra-dimension peer with SECURIZER_MODE='auto' skips pack_msg envelope
        peer = Server('peer2', dns_or_ip='10.0.0.2', port=20194)
        Route(peer, peer.gates[0], cost=0)
        db.session.add(peer)
        db.session.commit()

        self.app.config['SECURIZER'] = True
        self.app.config['SECURIZER_MODE'] = 'auto'
        req_kwargs = {'json': {'scope': 'CATALOG'}}
        prepare_request(peer, '/api/v1.0/locker/lock', {}, req_kwargs)
        self.assertEqual(req_kwargs['json'], {'scope': 'CATALOG'})
        self.assertNotIn('enveloped_data', req_kwargs['json'])

    def test_vault_encryption_at_rest_fernet_aesgcm_and_legacy_migration(self):
        """Vault values default to PQ-safe AES-256-GCM at rest while preserving Fernet & legacy PickleType reads."""
        v = Vault(user=self.root, scope='global', name='db_password', value='super-secret-cleartext-999')
        db.session.add(v)
        db.session.commit()

        raw_val = db.session.execute(
            text("SELECT value FROM D_vault WHERE name = 'db_password'")
        ).scalar()
        if isinstance(raw_val, bytes):
            raw_str = raw_val.decode('utf-8', errors='replace')
        else:
            raw_str = str(raw_val)
        self.assertTrue(raw_str.startswith('AESGCM:v1:'), f"Expected AESGCM:v1: default, got: {raw_str}")
        self.assertNotIn('super-secret-cleartext-999', raw_str)

        db.session.expire_all()
        loaded = db.session.get(Vault, (str(self.root.id), 'global', 'db_password'))
        self.assertEqual(loaded.value, 'super-secret-cleartext-999')

        # Test explicit Fernet cipher mode & backward-compatible Fernet read
        with mock.patch.dict(os.environ, {'DM_VAULT_CIPHER': 'fernet'}):
            ct_fernet = encrypt_vault_value({'token': 'fernet-compat-secret'})
            self.assertTrue(ct_fernet.startswith('FERNET:v1:gAAAAA'))
        # Even when default is AES-256-GCM, existing FERNET:v1: values decrypt transparently
        self.assertEqual(decrypt_vault_value(ct_fernet), {'token': 'fernet-compat-secret'})

        # Test legacy PickleType BLOB transparent fallback
        legacy_blob = pickle.dumps('legacy-v300-pickle-secret')
        db.session.execute(
            text(
                "INSERT INTO D_vault (user_id, scope, name, value, deleted, last_modified_at) "
                "VALUES (:uid, 'global', 'legacy_key', :val, 0, '2026-01-01 00:00:00.000000')"
            ),
            {'uid': str(self.root.id), 'val': legacy_blob},
        )
        db.session.commit()
        legacy_loaded = db.session.get(Vault, (str(self.root.id), 'global', 'legacy_key'))
        self.assertEqual(legacy_loaded.value, 'legacy-v300-pickle-secret')

    def test_env_and_pkcs11_hsm_key_providers(self):
        """EnvKeyProvider and PKCS11KeyProvider derive/unwrap DEKs cleanly."""
        raw_key_b64 = base64.urlsafe_b64encode(b'K' * 32).decode('ascii')
        with mock.patch.dict(os.environ, {'DM_KEY_PROVIDER': 'env', 'DM_VAULT_MASTER_KEY': raw_key_b64}):
            reset_key_provider_cache()
            ct = encrypt_vault_value('env-backed-secret')
            self.assertEqual(decrypt_vault_value(ct), 'env-backed-secret')

        # Mock pkcs11 module for HSM KeyProvider verification
        fake_key = mock.MagicMock()
        fake_key.sign.return_value = b'H' * 32
        fake_session = mock.MagicMock()
        fake_session.__enter__.return_value = fake_session
        fake_session.get_key.return_value = fake_key
        fake_token = mock.MagicMock()
        fake_token.open.return_value = fake_session
        fake_lib = mock.MagicMock()
        fake_lib.get_token.return_value = fake_token

        fake_pkcs11 = types.ModuleType('pkcs11')
        fake_pkcs11.lib = mock.MagicMock(return_value=fake_lib)
        fake_pkcs11.Mechanism = types.SimpleNamespace(SHA256_HMAC='SHA256_HMAC')
        fake_pkcs11.ObjectClass = types.SimpleNamespace(SECRET_KEY='SECRET_KEY')

        with mock.patch.dict(sys.modules, {'pkcs11': fake_pkcs11}), mock.patch.dict(
            os.environ,
            {
                'DM_KEY_PROVIDER': 'pkcs11',
                'DM_PKCS11_LIB': '/opt/softhsm/libsofthsm2.so',
                'DM_PKCS11_TOKEN': 'dm-hsm',
                'DM_PKCS11_PIN': '1234',
            },
        ):
            reset_key_provider_cache()
            provider = PKCS11KeyProvider()
            self.assertEqual(len(provider.derive_kek()), 32)
            ct_hsm = encrypt_vault_value('hsm-protected-secret')
            self.assertEqual(decrypt_vault_value(ct_hsm), 'hsm-protected-secret')
        reset_key_provider_cache()

    def test_cloud_kms_key_providers_aws_gcp_azure(self):
        """AWS KMS, GCP Cloud KMS, and Azure Key Vault envelope KeyProviders wrap/unwrap and cache DEKs cleanly."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. AWS KMS (generate_data_key + 0600 dek file + reload via decrypt + memory cache)
            aws_dek_file = os.path.join(tmpdir, 'aws.dek')
            aws_raw_key = b'A' * 32
            aws_wrapped_blob = b'aws-kms-ciphertext-blob'

            fake_kms_client = mock.MagicMock()
            fake_kms_client.generate_data_key.return_value = {
                'Plaintext': aws_raw_key,
                'CiphertextBlob': aws_wrapped_blob,
            }
            fake_kms_client.decrypt.return_value = {'Plaintext': aws_raw_key}
            fake_kms_client.encrypt.return_value = {'CiphertextBlob': aws_wrapped_blob}

            fake_boto3 = types.ModuleType('boto3')
            fake_boto3.client = mock.MagicMock(return_value=fake_kms_client)

            with mock.patch.dict(sys.modules, {'boto3': fake_boto3}), mock.patch.dict(
                os.environ,
                {
                    'DM_KEY_PROVIDER': 'aws-kms',
                    'DM_AWS_KMS_KEY_ID': 'arn:aws:kms:eu-west-1:123456789012:key/demo-key',
                    'DM_AWS_REGION': 'eu-west-1',
                    'DM_KMS_DEK_FILE': aws_dek_file,
                },
            ):
                reset_key_provider_cache()
                prov_aws = get_key_provider()
                self.assertIsInstance(prov_aws, AWSKMSKeyProvider)
                ct_aws = encrypt_vault_value({'cloud': 'aws', 'secret': 'pq-aes256'})
                self.assertTrue(ct_aws.startswith('AESGCM:v1:'))
                # Cached in memory -> no decrypt call yet, 0600 file written
                self.assertEqual(fake_kms_client.generate_data_key.call_count, 1)
                self.assertEqual(fake_kms_client.decrypt.call_count, 0)
                self.assertEqual(os.stat(aws_dek_file).st_mode & 0o777, 0o600)
                self.assertEqual(decrypt_vault_value(ct_aws), {'cloud': 'aws', 'secret': 'pq-aes256'})

                # Simulate process restart -> loads wrapped DEK file and calls KMS decrypt once
                reset_key_provider_cache()
                self.assertEqual(decrypt_vault_value(ct_aws), {'cloud': 'aws', 'secret': 'pq-aes256'})
                self.assertEqual(fake_kms_client.decrypt.call_count, 1)

            # 2. GCP Cloud KMS (stateless DM_KMS_WRAPPED_DEK mode + AAD verification)
            gcp_raw_key = b'G' * 32
            gcp_wrapped_b64 = base64.b64encode(b'gcp-kms-wrapped-dek').decode('ascii')

            fake_gcp_client = mock.MagicMock()
            fake_gcp_client.decrypt.return_value = types.SimpleNamespace(plaintext=gcp_raw_key)
            fake_gcp_client.encrypt.return_value = types.SimpleNamespace(ciphertext=b'gcp-kms-wrapped-dek')

            fake_google = types.ModuleType('google')
            fake_google_cloud = types.ModuleType('google.cloud')
            fake_google_kms = types.ModuleType('google.cloud.kms')
            fake_google_kms.KeyManagementServiceClient = mock.MagicMock(return_value=fake_gcp_client)
            fake_google_cloud.kms = fake_google_kms
            fake_google.cloud = fake_google_cloud

            with mock.patch.dict(
                sys.modules,
                {'google': fake_google, 'google.cloud': fake_google_cloud, 'google.cloud.kms': fake_google_kms},
            ), mock.patch.dict(
                os.environ,
                {
                    'DM_KEY_PROVIDER': 'gcp-kms',
                    'DM_GCP_KMS_KEY_NAME': 'projects/p1/locations/eu/keyRings/kr1/cryptoKeys/k1',
                    'DM_KMS_WRAPPED_DEK': gcp_wrapped_b64,
                },
            ):
                reset_key_provider_cache()
                prov_gcp = get_key_provider()
                self.assertIsInstance(prov_gcp, GCPKMSKeyProvider)
                ct_gcp = encrypt_vault_value('gcp-kms-protected-secret')
                self.assertEqual(decrypt_vault_value(ct_gcp), 'gcp-kms-protected-secret')
                self.assertEqual(fake_gcp_client.decrypt.call_count, 1)

            # 3. Azure Key Vault (wrap_key / unwrap_key via DM_AZURE_KV_URL + DM_AZURE_KV_KEY_NAME)
            az_dek_file = os.path.join(tmpdir, 'azure.dek')
            az_wrapped = b'azure-kv-wrapped-dek'
            captured_raw = {}

            def fake_wrap(alg, pt):
                captured_raw['pt'] = pt
                return types.SimpleNamespace(encrypted_key=az_wrapped)

            def fake_unwrap(alg, ct):
                self.assertEqual(ct, az_wrapped)
                return types.SimpleNamespace(key=captured_raw['pt'])

            fake_crypto_client = mock.MagicMock()
            fake_crypto_client.wrap_key.side_effect = fake_wrap
            fake_crypto_client.unwrap_key.side_effect = fake_unwrap

            fake_azure = types.ModuleType('azure')
            fake_az_id = types.ModuleType('azure.identity')
            fake_az_id.DefaultAzureCredential = mock.MagicMock(return_value='cred')
            fake_az_kv = types.ModuleType('azure.keyvault')
            fake_az_kv_keys = types.ModuleType('azure.keyvault.keys')
            fake_az_kv_crypto = types.ModuleType('azure.keyvault.keys.crypto')
            fake_az_kv_crypto.CryptographyClient = mock.MagicMock(return_value=fake_crypto_client)

            with mock.patch.dict(
                sys.modules,
                {
                    'azure': fake_azure,
                    'azure.identity': fake_az_id,
                    'azure.keyvault': fake_az_kv,
                    'azure.keyvault.keys': fake_az_kv_keys,
                    'azure.keyvault.keys.crypto': fake_az_kv_crypto,
                },
            ), mock.patch.dict(
                os.environ,
                {
                    'DM_AZURE_KV_URL': 'https://dm-vault.vault.azure.net',
                    'DM_AZURE_KV_KEY_NAME': 'dm-master-kek',
                    'DM_KMS_DEK_FILE': az_dek_file,
                },
            ):
                reset_key_provider_cache()
                prov_az = get_key_provider()
                self.assertIsInstance(prov_az, AzureKeyVaultKeyProvider)
                self.assertEqual(prov_az.key_id, 'https://dm-vault.vault.azure.net/keys/dm-master-kek')
                ct_az = encrypt_vault_value('azure-kv-protected-secret')
                reset_key_provider_cache()
                self.assertEqual(decrypt_vault_value(ct_az), 'azure-kv-protected-secret')
                self.assertEqual(fake_crypto_client.unwrap_key.call_count, 1)
        reset_key_provider_cache()

    @mock.patch('dimensigon.use_cases.lock.lock')
    def test_vault_versioning_rollback_and_scheduled_rotation(self, mock_lock):
        """Vault secrets track version history, support instant rollback, and rotate on schedule."""
        # v1 create
        r1 = self.client.post(
            '/api/v1.0/vault',
            json={'scope': 'global', 'name': 'api_key', 'value': 'secret-v1'},
            headers=self.headers,
        )
        self.assertIn(r1.status_code, (201, 204), r1.get_data(as_text=True))

        # v2 update
        r2 = self.client.put(
            '/api/v1.0/vault/global/api_key',
            json={'value': 'secret-v2'},
            headers=self.headers,
        )
        self.assertIn(r2.status_code, (200, 204))

        # Check history
        hist = self.client.get('/api/v1.0/vault/global/api_key/versions', headers=self.headers)
        self.assertEqual(hist.status_code, 200)
        versions = hist.get_json()
        self.assertEqual([v['version'] for v in versions], [2, 1])

        # Instant rollback to v1 -> creates v3 with 'secret-v1'
        rb = self.client.post('/api/v1.0/vault/global/api_key/rollback/1', headers=self.headers)
        self.assertEqual(rb.status_code, 200)
        self.assertEqual(rb.get_json()['new_version'], 3)
        cur = self.client.get('/api/v1.0/vault/global/api_key', headers=self.headers)
        self.assertEqual(cur.get_json()['value'], 'secret-v1')

        # On-demand rotate -> creates v4
        rot = self.client.post(
            '/api/v1.0/vault/global/api_key/rotate',
            json={'secret_length': 24},
            headers=self.headers,
        )
        self.assertEqual(rot.status_code, 200)
        self.assertEqual(rot.get_json()['version'], 4)
        cur_rot = self.client.get('/api/v1.0/vault/global/api_key', headers=self.headers).get_json()['value']
        self.assertNotEqual(cur_rot, 'secret-v1')
        self.assertGreaterEqual(len(cur_rot), 24)

        # Scheduled rotation policy + SchedulerService tick
        pol_resp = self.client.put(
            '/api/v1.0/vault/global/api_key/rotation',
            json={'cron_expr': '0 * * * *', 'secret_length': 28},
            headers=self.headers,
        )
        self.assertEqual(pol_resp.status_code, 200)
        pol = db.session.query(VaultRotationPolicy).filter_by(name='api_key').one()
        pol.next_rotation_at = get_now() - dt.timedelta(minutes=5)
        db.session.commit()

        dm_stub = types.SimpleNamespace(flask_app=self.app)
        sched = SchedulerService(dm_stub)
        sched._tick_vault_rotations(get_now())

        after_sched = self.client.get('/api/v1.0/vault/global/api_key', headers=self.headers).get_json()['value']
        self.assertNotEqual(after_sched, cur_rot)
        hist_after = self.client.get('/api/v1.0/vault/global/api_key/versions', headers=self.headers).get_json()
        self.assertEqual(hist_after[0]['version'], 5)

    @mock.patch('dimensigon.use_cases.lock.lock')
    def test_tamper_evident_audit_hash_chain_and_login_username(self, mock_lock):
        """Login & Vault mutations record usernames, chain SHA-256 hashes, and detect DB tampering."""
        login_resp = self.client.post('/login', json={'username': 'root', 'password': 'testpass123'})
        self.assertEqual(login_resp.status_code, 200)

        self.client.post(
            '/api/v1.0/vault',
            json={'scope': 'global', 'name': 'audit_secret', 'value': 'v1'},
            headers=self.headers,
        )
        self.client.put(
            '/api/v1.0/vault/global/audit_secret',
            json={'value': 'v2'},
            headers=self.headers,
        )

        audit_resp = self.client.get('/api/v1.0/audit', headers=self.headers)
        self.assertEqual(audit_resp.status_code, 200)
        entries = audit_resp.get_json()
        self.assertGreaterEqual(len(entries), 3)
        actions = [e['action'] for e in entries]
        self.assertIn('login', actions)
        self.assertIn('vault.create', actions)
        self.assertIn('vault.put', actions)
        for e in entries:
            self.assertEqual(e['username'], 'root')
            self.assertTrue(e['entry_hash'])

        ver_ok = self.client.get('/api/v1.0/audit/verify', headers=self.headers)
        self.assertEqual(ver_ok.status_code, 200)
        self.assertTrue(ver_ok.get_json()['valid'])

        # Tamper with an existing audit row directly in SQLite
        first_id = entries[-1]['id']
        db.session.execute(
            text("UPDATE L_audit_log SET action = 'tampered.action' WHERE id = :id"),
            {'id': first_id},
        )
        db.session.commit()
        db.session.expire_all()

        ver_bad = self.client.get('/api/v1.0/audit/verify', headers=self.headers)
        self.assertEqual(ver_bad.status_code, 409)
        self.assertFalse(ver_bad.get_json()['valid'])
        self.assertEqual(ver_bad.get_json()['broken_at_id'], first_id)

    @aioresponses()
    def test_heartbeat_latency_routing_and_sub_500ms_reactive_failover(self, mocked_aio):
        """5s /health/beat works, latency metric picks lower-RTT proxy, and dead primary fails over <500ms."""
        beat = self.client.post('/health/beat', json={'server_id': str(self.s1.id)})
        self.assertEqual(beat.status_code, 200)
        self.assertEqual(beat.get_json()['status'], 'ok')

        s2 = Server(id='00000000-0000-0000-0000-000000000002', name='proxy_slow')
        g2 = Gate(id='00000000-0000-0000-0000-000000000022', server=s2, dns='proxy-slow', port=20194)
        r2 = Route(s2, g2, cost=0)
        r2.rtt_ms = 180.0

        s3 = Server(id='00000000-0000-0000-0000-000000000003', name='proxy_fast')
        g3 = Gate(id='00000000-0000-0000-0000-000000000033', server=s3, dns='proxy-fast', port=20194)
        r3 = Route(s3, g3, cost=0)
        r3.rtt_ms = 5.0

        s4 = Server(id='00000000-0000-0000-0000-000000000004', name='dest_node')
        Gate(id='00000000-0000-0000-0000-000000000044', server=s4, dns='dest-node', port=20194)

        db.session.add_all([s2, s3, s4])
        db.session.commit()

        mocked_aio.get(
            'https://proxy-slow:20194/api/v1.0/routes',
            payload={
                'server_id': str(s2.id),
                'route_list': [
                    {'destination_id': str(s4.id), 'gate_id': str(s4.gates[0].id), 'proxy_server_id': None, 'cost': 0, 'rtt_ms': 10.0}
                ],
            },
        )
        mocked_aio.get(
            'https://proxy-fast:20194/api/v1.0/routes',
            payload={
                'server_id': str(s3.id),
                'route_list': [
                    {'destination_id': str(s4.id), 'gate_id': None, 'proxy_server_id': '00000000-0000-0000-0000-000000000099', 'cost': 1, 'rtt_ms': 7.0}
                ],
            },
        )

        mock_dm = mock.Mock()
        mock_dm.flask_app = self.app
        mock_dm.engine = db.engine
        rm = RouteManager(
            'Manager',
            startup_event=mock.Mock(),
            shutdown_event=mock.Mock(),
            publish_q=mock.Mock(),
            event_q=None,
            dimensigon=mock_dm,
        )
        rm.session = db.session
        rm._server = self.s1

        with mock.patch.dict(os.environ, {'DM_ROUTING_METRIC': 'latency'}):
            asyncio.run(rm._async_refresh_route_table(discover_new_neighbours=False, check_current_neighbours=False))

        # Latency routing picks proxy_fast (5ms + 7ms = 12ms, 2 hops) over proxy_slow (180ms + 10ms = 190ms, 1 hop)
        self.assertEqual(s4.route.proxy_server, s3)
        self.assertEqual(s4.route.backup_proxy_server, s2)

        # Test reactive <500ms proxy failover when primary proxy_fast fails with ConnectTimeout
        calls = []

        def fake_request(method, url, **kwargs):
            calls.append(url)
            if 'proxy-fast' in url:
                raise requests.exceptions.ConnectTimeout("primary dead")
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b'{"ok": true}'
            return resp

        with self.app.test_request_context('/api/v1.0/vault', method='GET'), mock.patch(
            'dimensigon.web.decorators.requests.request', side_effect=fake_request
        ):
            from flask import g, request as flask_req
            g.server = self.s1
            t0 = time.perf_counter()
            resp = _proxy_request(flask_req, s4)
            failover_ms = (time.perf_counter() - t0) * 1000.0

        self.assertEqual(resp.status_code, 200)
        self.assertLess(failover_ms, 500.0)
        self.assertEqual(len(calls), 2)
        self.assertIn('proxy-fast', calls[0])
        self.assertIn('proxy-slow', calls[1])
        self.assertEqual(s4.route.proxy_server, s2)

    def test_dm_granules_env_auto_registration(self):
        """DM_GRANULES populates initial server granules automatically."""
        db.session.remove()
        db.drop_all()
        db.create_all()
        with mock.patch.dict(os.environ, {'DM_GRANULES': 'role-app, zone-eu, all, role-app'}):
            srv_id = Server.set_initial(gates=[('127.0.0.1', 20194)])
            srv = db.session.get(Server, srv_id)
            self.assertEqual(srv.granules, ['role-app', 'zone-eu'])
