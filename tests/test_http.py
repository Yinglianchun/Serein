from dataclasses import replace
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from serein.api.http import create_app
from serein.config import Settings
from serein.core import Store
from serein.recall.index import build_index


def test_startup_modules_allow_temp_configuration_before_sqlite_loads():
    source = Path(__file__).resolve().parents[1] / 'src'
    subprocess.run(
        [sys.executable, '-c',
         "import sys; from serein import launch, cli; assert 'sqlite3' not in sys.modules"],
        env={**os.environ, 'PYTHONPATH': str(source)}, check=True,
    )


@pytest.mark.parametrize('module', ['serein.launch', 'serein'])
def test_module_server_inspects_imports_in_worker(tmp_path, module):
    # AnyIO reloads the server's main file as __mp_main__ in its parser process.
    source = Path(__file__).resolve().parents[1] / 'src'
    config = tmp_path / 'config.toml'
    config.write_text('[storage]\ndatabase="memory.db"\nindex="index.db"\n[runtime]\nwritable=true\n', 'utf-8')
    env = {k: v for k, v in os.environ.items() if not k.startswith('SEREIN_')}
    env['PYTHONPATH'] = str(source)
    command = [sys.executable, '-m', module, '--config', str(config)]
    if module == 'serein.launch':
        token_file = tmp_path / 'api-token'
        token_file.write_text('synthetic-token', 'utf-8')
        env['SEREIN_HTTP_TOKEN_FILE'] = str(token_file)
    else:
        env['SEREIN_HTTP_TOKEN'] = 'synthetic-token'
        subprocess.run([*command, 'setup'], cwd=tmp_path, env=env, check=True, timeout=30)

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    address = f'http://127.0.0.1:{port}'
    headers = {'Authorization': 'Bearer synthetic-token'}
    with httpx.Client(base_url=address, headers=headers, trust_env=False, timeout=20) as client:
        with subprocess.Popen([*command, 'http', '--live', '--host', '127.0.0.1', '--port', str(port)],
                              cwd=tmp_path, env=env) as server:
            try:
                deadline = time.monotonic() + 30
                while server.poll() is None and time.monotonic() < deadline:
                    try:
                        client.get('/live').raise_for_status()
                        break
                    except httpx.ConnectError:
                        time.sleep(.1)
                else:
                    pytest.fail(f'{module} did not start')

                path = '/v1/imports/inspect'
                body = {'filename': 'chat.md', 'content': '**User:** Hello\n**Assistant:** Welcome'}
                first = client.post(path, json=body).raise_for_status().json()
                assert first['unstaged'] and first['total'] == 2 and first['format'] == 'text'
                assert client.post(path, json={'filename': 'bad.json', 'content': '{'}).status_code == 400
                assert client.post(path, json=body).raise_for_status().json()['id'] == first['id']
                assert client.get('/v1/imports').raise_for_status().json()['items'] == []
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()


def test_linux_service_uses_data_volume_when_standard_temp_dirs_are_unwritable(tmp_path, monkeypatch):
    from serein.bootstrap import prepare_sqlite_temp

    database = tmp_path / 'instance' / 'memory.db'
    directory = database.parent / 'sqlite-tmp'
    monkeypatch.delenv('TMPDIR', raising=False)
    monkeypatch.setenv('SQLITE_TMPDIR', str(tmp_path / 'missing'))
    monkeypatch.setattr(sys, 'platform', 'linux')
    access = os.access
    monkeypatch.setattr(os, 'access', lambda path, mode: path not in ('/var/tmp', '/usr/tmp', '/tmp') and access(path, mode))
    prepare_sqlite_temp(database)
    assert os.environ['SQLITE_TMPDIR'] == str(directory)
    assert directory.is_dir()
    if os.name == 'posix':
        assert directory.stat().st_mode & 0o077 == 0
    prepare_sqlite_temp(database)
    assert os.environ['SQLITE_TMPDIR'] == str(directory)


@pytest.mark.parametrize('variable', ['SQLITE_TMPDIR', 'TMPDIR'])
def test_linux_service_preserves_configured_temp_directory(tmp_path, monkeypatch, variable):
    from serein.bootstrap import prepare_sqlite_temp

    monkeypatch.delenv('SQLITE_TMPDIR', raising=False)
    monkeypatch.delenv('TMPDIR', raising=False)
    monkeypatch.setenv(variable, str(tmp_path))
    monkeypatch.setattr(sys, 'platform', 'linux')
    prepare_sqlite_temp(tmp_path / 'memory.db')
    assert os.environ.get('SQLITE_TMPDIR') == (str(tmp_path) if variable == 'SQLITE_TMPDIR' else None)
    assert not (tmp_path / 'sqlite-tmp').exists()


@pytest.fixture
def profile(tmp_path):
    settings = Settings(tmp_path / 'memory.db', tmp_path / 'index.sqlite')
    with Store(settings.database) as store:
        store.create('event_a', 'event', '归航', '雨天归航')
    build_index(settings.database, settings.index)
    return settings


def test_auth_and_read_only_boundary(profile):
    before = profile.database.read_bytes()
    with TestClient(create_app(profile, token='test-secret')) as client:
        assert client.get('/health').json()['read_only'] is True
        assert client.get('/v1/memories/event_a').status_code == 401
        assert client.get('/v1/memories/event_a', headers={'Authorization':'Bearer wrong'}).status_code == 401
        client.headers['Authorization'] = 'Bearer test-secret'
        assert client.get('/v1/memories/event_a').json()['document']['body_md'] == '雨天归航'
        assert client.get('/v1/memories/missing').json()['status'] == 'missing'
        assert client.delete('/v1/memories/event_a').status_code == 405
        assert client.post('/v1/memories/event_a', json={'body_md':'changed'}).status_code == 405
        assert client.get('/v1/capabilities').json()['records_injections'] is False
    assert profile.database.read_bytes() == before


def test_liveness_checks_storage_until_first_success_and_health_always_checks(profile, monkeypatch):
    from serein.api import http

    probes = []
    original_reader = http.Reader

    def counted_reader(database):
        probes.append(database)
        return original_reader(database)

    monkeypatch.setattr(http, 'Reader', counted_reader)
    with TestClient(create_app(profile, token='test-secret')) as client:
        moved = profile.database.with_suffix('.offline')
        profile.database.rename(moved)
        assert client.get('/live').status_code == 503
        moved.rename(profile.database)
        assert client.get('/live').status_code == 200
        profile.database.rename(moved)
        assert client.get('/live').status_code == 200
        assert len(probes) == 2
        assert client.get('/health').status_code == 503
        moved.rename(profile.database)
        assert client.get('/health').status_code == 200
        assert len(probes) == 4


def test_recall_crosses_http_boundary_without_writing(profile):
    before = profile.database.read_bytes()
    with TestClient(create_app(profile, token='test-secret'), headers={'Authorization':'Bearer test-secret'}) as client:
        response = client.post('/v1/recall', json={'query':'归航', 'method':'lexical', 'mode':'lookup'})
        assert response.status_code == 200, response.text
        assert 'event_a' in response.text
        assert client.post('/v1/recall', json={'query':'归航','record_injection':True}).status_code == 422
        assert client.post('/v1/recall', json={'query':'归航','limit':10000}).status_code == 422
    assert profile.database.read_bytes() == before


def test_writable_profile_and_missing_auth_cannot_start(profile):
    with pytest.raises(ValueError, match='writable=false'):
        create_app(replace(profile, writable=True), token='test-secret')
    with pytest.raises(ValueError, match='credential'):
        create_app(profile, token='')
