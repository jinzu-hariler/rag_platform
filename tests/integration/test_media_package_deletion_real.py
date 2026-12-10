"""Package recycling against real PDF processing output, copied outside the repository."""
import hashlib
import io
import os
import sqlite3
import tarfile
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from web.screen import create_app

ROOT = Path(__file__).resolve().parents[2]
SOURCE_DB = Path(os.environ.get('DOCFLOW_MEDIA_ACCEPTANCE_DB',
    'C:/Users/fs0066/AppData/Local/Temp/docflow-media-browser-live-20261204/platform.sqlite3'))
SAMPLES = Path(r'D:\notes_fosho\知识库文档\测试文档')


@pytest.fixture
def packages(tmp_path, monkeypatch):
    if not SOURCE_DB.is_file():
        pytest.skip('Requires the real-PDF browser acceptance database; set DOCFLOW_MEDIA_ACCEPTANCE_DB')
    db = tmp_path / 'platform.sqlite3'
    with sqlite3.connect(f'file:{SOURCE_DB.as_posix()}?mode=ro', uri=True) as source, sqlite3.connect(db) as copy:
        source.backup(copy)
    monkeypatch.setenv('TOS_ACCESS_KEY', '')
    monkeypatch.setenv('TOS_SECRET_KEY', '')
    app = create_app(tmp_path / 'unused-imports', db, ROOT / '.env')
    client = TestClient(app)  # No background cloud sync or cleanup.
    rows = client.get('/api/files/media-packages').json()['items']
    assert len(rows) == 2, 'This fixture is the two real-PDF version browser run, not generated test records'
    for row in rows:
        content = client.get(row['download_url']).content
        assert hashlib.sha256(content).hexdigest() == row['sha256']
        with tarfile.open(fileobj=io.BytesIO(content), mode='r:gz') as archive:
            member = next(m for m in archive.getmembers() if m.name.endswith('.pdf'))
            assert archive.extractfile(member).read() == (SAMPLES / row['source_filename']).read_bytes()
    yield app, client, db, rows
    client.close()


def test_package_delete_scope_persistence_and_restore(packages, tmp_path):
    app, client, db, rows = packages
    row, other = rows
    doc, version = row['document_id'], row['version_id']
    route = f'/api/files/media-packages/{doc}/{version}'
    store = app.state.docflow.store
    before_versions = store.list_versions(doc)
    before_publish = store.media_publication(doc)
    original = client.get(f'/api/library/media/{doc}/{version}/original').content
    archive = client.get(row['download_url']).content
    response = client.delete(route)
    assert response.status_code == 200, response.text
    assert response.json()['cloud_deleted'] is response.json()['original_deleted'] is False
    deleted_at = store.deleted_media_packages()[(doc, version)]
    assert client.delete(route).status_code == 200
    assert store.deleted_media_packages()[(doc, version)] == deleted_at
    remaining = client.get('/api/files/media-packages').json()
    assert remaining['total'] == 1 and remaining['items'][0]['id'] == other['id']
    assert client.get(row['download_url']).status_code == 404
    assert client.get(f"/api/docflow/jobs/{store.get_version(doc, version)['job_id']}/archive").status_code == 404
    assert client.get(other['download_url']).status_code == 200
    assert client.get(f'/api/library/media/{doc}/{version}/original').content == original
    manifest = client.get(f'/api/library/media/{doc}/{version}').json()
    assert next(a for a in manifest['assets'] if a['role'] == 'package')['available'] is False
    assert store.list_versions(doc) == before_versions
    assert store.media_publication(doc) == before_publish

    restarted = TestClient(create_app(tmp_path / 'unused-imports', db, ROOT / '.env'))
    assert restarted.get('/api/files/media-packages').json()['total'] == 1
    trash = restarted.get('/api/files/media-packages?deleted=true').json()
    assert trash['total'] == 1 and trash['items'][0]['can_restore']
    assert restarted.get(trash['items'][0]['download_url']).content == archive
    assert restarted.post(route + '/restore').status_code == 200
    assert restarted.post(route + '/restore').status_code == 200
    assert restarted.get('/api/files/media-packages?deleted=true').json()['total'] == 0
    assert restarted.get('/api/files/media-packages').json()['total'] == 2
    assert restarted.get(row['download_url']).content == archive
    assert store.list_versions(doc) == before_versions
    assert store.media_publication(doc) == before_publish
    with sqlite3.connect(db) as connection:
        assert connection.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []
    restarted.close()


def test_batch_media_package_recycle_and_restore(packages):
    _app, client, _db, rows = packages
    items = [{'document_id': row['document_id'], 'version_id': row['version_id']} for row in rows]
    removed = client.post('/api/files/media-packages/batch', json={'action': 'delete', 'items': items})
    assert removed.status_code == 200, removed.text
    assert removed.json()['succeeded'] == len(rows) and removed.json()['failed'] == 0
    assert client.get('/api/files/media-packages').json()['total'] == 0
    assert client.get('/api/files/media-packages?deleted=true').json()['total'] == len(rows)

    restored = client.post('/api/files/media-packages/batch', json={'action': 'restore', 'items': items[:1]})
    assert restored.status_code == 200, restored.text
    assert restored.json()['succeeded'] == 1 and restored.json()['failed'] == 0
    assert client.get('/api/files/media-packages').json()['total'] == 1
    assert client.get('/api/files/media-packages?deleted=true').json()['total'] == len(rows) - 1


def test_real_package_permanent_delete_preserves_original_and_versions(packages):
    app, client, db, rows = packages
    row = rows[0]
    doc, version = row['document_id'], row['version_id']
    original = client.get(f'/api/library/media/{doc}/{version}/original').content
    snapshot = app.state.docflow.store.get_version(doc, version)
    ref = snapshot['archive_path']
    # This real-PDF fixture has database archives, no owned TOS package copy.
    assert not snapshot.get('media_package_uri')
    route = f'/api/files/media-packages/{doc}/{version}'
    assert client.delete(route + '/permanent').status_code == 409
    assert client.delete(route).status_code == 200
    deleted = client.delete(route + '/permanent')
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()['original_deleted'] is False
    assert client.get(row['download_url'] + '?deleted=true').status_code == 404
    assert client.get(f'/api/library/media/{doc}/{version}/original').content == original
    assert len(app.state.docflow.store.list_versions(doc)) == 2
    assert app.state.docflow.store.get_version(doc, version)['media_package_status'] == 'purged'
    assert client.post(route + '/restore').status_code == 409
    assert client.delete(route + '/permanent').status_code == 200
    # An unshared archive blob is removed, rather than merely hidden in the UI.
    with sqlite3.connect(db) as connection:
        assert connection.execute('SELECT 1 FROM file_assets WHERE sha256=?', (ref.rsplit('/', 1)[-1],)).fetchone() is None
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []


def test_real_removed_source_packages_support_batch_permanent_delete(packages):
    app, client, _db, rows = packages
    store = app.state.docflow.store
    row = next(r for r in rows if r['is_current'])
    original = client.get(f"/api/library/media/{row['document_id']}/{row['version_id']}/original").content
    assert client.delete(f"/api/library/media/{row['document_id']}",
                         params={'expected_version_id': row['version_id']}).status_code == 200
    trash = client.get('/api/files/media-packages?deleted=true').json()['items']
    assert len(trash) == 2 and all(not item['can_restore'] for item in trash)
    items = [{'document_id': r['document_id'], 'version_id': r['version_id']} for r in trash]
    items.insert(1, {'document_id': 'missing', 'version_id': 'missing'})
    response = client.post('/api/files/media-packages/batch', json={'action': 'permanent_delete', 'items': items})
    assert response.status_code == 200, response.text
    assert response.json()['succeeded'] == 2 and response.json()['failed'] == 1
    assert client.get('/api/files/media-packages?deleted=true').json()['total'] == 0
    assert len(store.list_versions(row['document_id'])) == 2
    assert app.state.docflow.assets.read(store.get_version(row['document_id'], row['version_id'])['content_sha256']) == original


def test_real_file_purge_accepts_previously_retired_history(packages):
    app, client, db, rows = packages
    head = next(row for row in rows if row['is_current'])
    old = next(row for row in rows if not row['is_current'])
    store = app.state.docflow.store
    store.set_record_state(old['document_id'], old['version_id'], 'deleted', reason='健康检测淘汰历史版本')
    route = f"/api/library/media/{head['document_id']}"
    params = {'expected_version_id': head['version_id']}
    assert client.delete(route, params=params).status_code == 200
    jobs, _total = store.list_jobs(search=head['document_id'], include_terminal=True)
    assert any('健康检测淘汰' in (job.get('record_state_reason') or '') for job in jobs)
    response = client.delete(route + '/permanent', params=params)
    assert response.status_code == 200, response.text
    assert response.json()['deleted_versions'] == 2
    assert store.list_versions(head['document_id']) == []
    assert client.get('/api/files/media-packages?deleted=true').json()['total'] == 0
    with sqlite3.connect(db) as connection:
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []


def test_real_published_archive_cannot_be_permanently_deleted(packages):
    app, client, _db, rows = packages
    row = next(r for r in rows if r['is_current'])
    store = app.state.docflow.store
    store.set_record_state(row['document_id'], row['version_id'], 'active')
    # The fixture's archive is local; mark its actual document ready for delivery.
    with store._connect() as connection:
        connection.execute("UPDATE docflow_documents SET media_package_status='uploaded', extraction_status='succeeded' WHERE document_id=? AND version_id=?",
                           (row['document_id'], row['version_id']))
    store.publish_media(row['document_id'], row['version_id'])
    assert store.media_publication(row['document_id']) == row['version_id']
    route = f"/api/files/media-packages/{row['document_id']}/{row['version_id']}"
    assert client.delete(route).status_code == 200
    response = client.delete(route + '/permanent')
    assert response.status_code == 409 and '已发布' in response.json()['detail']
    assert client.get(row['download_url'] + '?deleted=true').status_code == 200


@pytest.mark.skipif(os.environ.get('RECYCLE_CLOUD_ACCEPTANCE') != '1', reason='Requires scoped real TOS writes')
def test_real_cloud_package_permanent_delete(packages, monkeypatch):
    from rag_agent.llm import load_env_file
    from web.library_originals import _client
    app, client, db, rows = packages
    for name in ('TOS_ACCESS_KEY', 'TOS_SECRET_KEY'):
        monkeypatch.delenv(name, raising=False)
    load_env_file(ROOT / '.env')
    prefix = f'docflow-media-small/_acceptance-recycle/{uuid.uuid4().hex}'
    monkeypatch.setenv('DOCFLOW_MEDIA_SMALL_PREFIX', prefix)
    row, control = rows
    content = client.get(row['download_url']).content
    original_url = f"/api/library/media/{row['document_id']}/{row['version_id']}/original"
    original = client.get(original_url).content
    control_bytes = client.get(control['download_url']).content
    cloud, bucket = _client()
    key = prefix + '/真实媒体包.tar.gz'
    try:
        cloud.put_object(bucket, key, content=content, forbid_overwrite=True, content_type='application/gzip')
        with sqlite3.connect(db) as connection:
            connection.execute('UPDATE docflow_documents SET media_package_uri=? WHERE document_id=? AND version_id=?',
                               (f'tos://{bucket}/{key}', row['document_id'], row['version_id']))
        route = f"/api/files/media-packages/{row['document_id']}/{row['version_id']}"
        assert client.delete(route).status_code == 200
        response = client.delete(route + '/permanent')
        assert response.status_code == 200, response.text
        assert response.json()['tos_objects_deleted'] == 1
        with pytest.raises(Exception) as gone:
            cloud.head_object(bucket, key)
        assert getattr(gone.value, 'status_code', None) == 404
        assert client.get(original_url).content == original
        assert client.get(control['download_url']).content == control_bytes
        assert len(app.state.docflow.store.list_versions(row['document_id'])) == 2
    finally:
        cloud.delete_object(bucket, key)
        cloud.close()


def test_removed_head_hides_all_packages_but_keeps_recycle_evidence(packages):
    app, client, _, rows = packages
    row = next(r for r in rows if r['is_current'])
    store = app.state.docflow.store
    store.set_record_state(row['document_id'], row['version_id'], 'pending_delete', reason='真实历史记录的隔离清理队列验收')
    # The other archive remains active, but its document head is removed.
    assert client.get('/api/files/media-packages').json()['total'] == 0
    trash = client.get('/api/files/media-packages?deleted=true').json()
    assert trash['total'] == 2
    assert all(not r['can_open'] and not r['can_restore'] for r in trash['items'])
    route = f"/api/files/media-packages/{row['document_id']}/{row['version_id']}"
    assert client.post(route + '/restore').status_code == 409
    assert client.delete(route).status_code == 409


def test_file_deletion_does_not_allow_package_only_restore(packages):
    app, client, _, rows = packages
    row = next(r for r in rows if r['is_current'])
    doc, version = row['document_id'], row['version_id']
    package = f'/api/files/media-packages/{doc}/{version}'
    assert client.delete(package).status_code == 200
    assert client.delete(f'/api/library/media/{doc}', params={'expected_version_id': version}).status_code == 200
    assert client.get('/api/files/media-packages').json()['total'] == 0
    trash = client.get('/api/files/media-packages?deleted=true').json()
    assert all(not r['can_restore'] for r in trash['items'])
    assert client.post(package + '/restore').status_code == 409
    assert client.post(f'/api/library/media/{doc}/restore', params={'expected_version_id': version}).status_code == 200
    assert client.get('/api/files/media-packages').json()['total'] == 1
    assert client.post(package + '/restore').status_code == 200
    assert client.get('/api/files/media-packages').json()['total'] == 2


def test_delete_security_version_identity_search_and_pagination(packages):
    app, client, _, rows = packages
    row, other = rows
    route = f"/api/files/media-packages/{row['document_id']}/{row['version_id']}"
    assert client.delete(route, headers={'Origin': 'https://untrusted.invalid'}).status_code == 403
    assert client.post(route + '/restore', headers={'Origin': 'https://untrusted.invalid'}).status_code == 403
    assert client.delete('/api/files/media-packages/missing/missing').status_code == 404
    assert client.delete(route + '-wrong-version').status_code == 404
    assert client.delete(route).status_code == 200
    assert client.get('/api/files/media-packages?page_size=1&page=1').json()['items'][0]['id'] == other['id']
    assert client.get('/api/files/media-packages?page_size=1&page=2').json()['items'] == []
    trash = client.get('/api/files/media-packages', params={'deleted': 'true', 'search': row['source_filename'], 'page_size': 1}).json()
    assert trash['total'] == 1 and trash['items'][0]['version_id'] == row['version_id']
