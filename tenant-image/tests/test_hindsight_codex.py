"""The existing access-only export must bind account identity to its selected JWT."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'bin/squire-hindsight-env.sh'


def token(claim):
    payload = json.dumps({'exp': 2000000000, 'https://api.openai.com/auth': claim}).encode()
    return 'header.' + base64.urlsafe_b64encode(payload).decode().rstrip('=') + '.signature'


@pytest.mark.parametrize('access,explicit,expected', [
    (token({'chatgpt_account_id': 'jwt-account'}), None, 'jwt-account'),
    (token({'chatgpt_account_id': 'jwt-account'}), 'explicit-account', 'explicit-account'),
    (token({}), None, ''),
    (token({'chatgpt_account_id': 123}), None, ''),
    (token(None), None, ''),
    ('malformed-jwt', None, ''),
])
def test_selected_token_account_export(tmp_path, access, explicit, expected):
    (tmp_path / '.env').write_text('')
    selected = {'access_token': access, 'refresh_token': 'never-export-refresh'}
    if explicit is not None:
        selected['account_id'] = explicit
    document = {'providers': {'openai-codex': {'tokens': {'access_token': 'old', 'account_id': 'other-account'}}},
                'credential_pool': {'openai-codex': [{'tokens': selected}]}}
    # Malformed tokens tie at zero expiry; keep only this candidate for that case.
    if access == 'malformed-jwt':
        document['providers'] = {}
    source = tmp_path / 'auth.json'
    source.write_text(json.dumps(document))
    original = source.read_bytes()
    env = dict(os.environ, SQUIRE_SECRETS_TMPFS=str(tmp_path), SQUIRE_CODEX_AUTH_FILE=str(source),
               SQUIRE_CODEX_HOME_DIR=str(tmp_path / 'derived'),
               SQUIRE_HINDSIGHT_ENV_FILE=str(tmp_path / 'hindsight.env'), SQUIRE_PYTHON='python3')
    result = subprocess.run(['bash', str(SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode == 10, result.stderr
    derived = json.loads((tmp_path / 'derived/auth.json').read_text())
    assert derived == {'auth_mode': 'chatgpt', 'tokens': {'access_token': access, 'account_id': expected}}
    assert source.read_bytes() == original
    assert 'never-export-refresh' not in result.stdout + result.stderr
    assert (tmp_path / 'derived/auth.json').stat().st_mode & 0o777 == 0o600
    assert subprocess.run(['bash', str(SCRIPT)], env=env, capture_output=True).returncode == 0


def test_oauth_refresh_rewires_memory_through_secrets_sync(tmp_path):
    volume, shm, stubs = (tmp_path / name for name in ('volume', 'shm', 'stubs'))
    for directory in (volume, shm, stubs):
        directory.mkdir()
    source = shm / 'auth.json'
    original = {'providers': {'openai-codex': {'tokens': {'access_token': 'old', 'account_id': 'old-account'}}}}
    source.write_text(json.dumps(original))
    (shm / '.env').write_text('')
    restarts, ticks = tmp_path / 'restarts', tmp_path / 'ticks'
    # Observe completed real polling passes without relying on a fixed sleep.
    (stubs / 'sleep').write_text('#!/bin/sh\nprintf . >> "$SQUIRE_TEST_TICKS"\nexec /bin/sleep 0.05\n')
    (stubs / 'supervisorctl').write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SQUIRE_TEST_RESTARTS"\n')
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    env = dict(PATH=str(stubs) + os.pathsep + os.environ['PATH'], HERMES_HOME=str(volume),
               SQUIRE_SECRETS_TMPFS=str(shm), SQUIRE_PYTHON=sys.executable, SQUIRE_BIN=str(SCRIPT.parent),
               SQUIRE_DEK=base64.b64encode(os.urandom(32)).decode(),
               SQUIRE_SUPERVISORCTL=str(stubs / 'supervisorctl'),
               SQUIRE_TEST_RESTARTS=str(restarts), SQUIRE_TEST_TICKS=str(ticks))
    sync = SCRIPT.with_name('squire-secrets-sync.sh')
    subprocess.run(['bash', str(sync), '--once'], env=env, check=True, capture_output=True)
    assert not restarts.exists()
    env_digest = (shm / 'digests/.env.sha256').read_bytes()
    fresh = token({'chatgpt_account_id': 'fresh-account'})
    original['credential_pool'] = {'openai-codex': [{'tokens': {
        'access_token': fresh, 'refresh_token': 'only-hermes-refreshes'}}]}
    source.write_text(json.dumps(original))
    refreshed = source.read_bytes()
    with (tmp_path / 'sync.log').open('w+') as log:
        process = subprocess.Popen(['bash', str(sync)], env=env, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 10
            while not ticks.exists() or ticks.stat().st_size < 3:
                assert process.poll() is None, 'sync exited before completing its polling passes'
                assert time.monotonic() < deadline, 'sync polling timed out'
                time.sleep(0.02)
        finally:
            process.terminate()
            process.wait(timeout=5)
        log.seek(0)
        assert 'only-hermes-refreshes' not in log.read()
    assert restarts.read_text().splitlines() == ['-c /opt/squire/supervisord.conf restart hindsight']
    assert json.loads((shm / 'codex-home/auth.json').read_text()) == {
        'auth_mode': 'chatgpt', 'tokens': {'access_token': fresh, 'account_id': 'fresh-account'}}
    assert source.read_bytes() == refreshed
    assert (shm / '.env').read_bytes() == b''
    assert (shm / 'digests/.env.sha256').read_bytes() == env_digest
    unsealed = tmp_path / 'unsealed-auth.json'
    subprocess.run([sys.executable, str(SCRIPT.with_name('squire_secrets.py')), 'unseal',
                    str(volume / '.squire/secrets/auth.json.enc'), str(unsealed), 'auth.json'],
                   env=env, check=True, capture_output=True)
    assert unsealed.read_bytes() == refreshed
    assert all(b'only-hermes-refreshes' not in p.read_bytes() for p in volume.rglob('*') if p.is_file())
