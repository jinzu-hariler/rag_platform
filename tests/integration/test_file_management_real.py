"""Regression checks with real files, copied real ledgers, and real TOS reads.

No dependency/network mocks. All mutations stay in pytest's temporary database.
"""
import hashlib
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_agent.document_match import compare_bodies
from rag_agent.llm import load_env_file
from web.docflow_store import DocFlowStore
from web.knowledge_sync import ArkKnowledgeSyncer

ROOT = Path(__file__).resolve().parents[2]
KNOWLEDGE = Path(r"D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge") / "广告行业标准与技术_程序化SChain验证提升供应路径可信度_26-09-15_17.md"
MEDIA_ID = "doc_0ca6709da5b2fa87710efd2d123b04e0"
MEDIA_VERSION = "version_42db9b45da740b80a81807e3c11fc22f"


def backup(source, target):
    with sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True) as original, sqlite3.connect(target) as copied:
        original.backup(copied)


@pytest.fixture
def platform(tmp_path):
    load_env_file(ROOT / ".env")
    backup(ROOT / "catalog.sqlite3", tmp_path / "catalog.sqlite3")
    backup(ROOT / "output/docflow-local.sqlite3", tmp_path / "docflow.sqlite3")
    shutil.copytree(ROOT / "knowledge", tmp_path / "knowledge")
    saved = {key: os.environ.get(key) for key in ("DOCFLOW_DATABASE_URL", "DOCFLOW_OUTPUT_DIR", "RAG_DATABASE_URL", "SCREEN_CATALOG_DB", "RAG_SOURCE_ROOT")}
    output = tempfile.TemporaryDirectory(prefix='rag-files-')
    os.environ.update(DOCFLOW_DATABASE_URL=str(tmp_path / "docflow.sqlite3"),
                      DOCFLOW_OUTPUT_DIR=output.name, RAG_DATABASE_URL=str(tmp_path / "catalog.sqlite3"),
                      SCREEN_CATALOG_DB=str(tmp_path / "catalog.sqlite3"), RAG_SOURCE_ROOT=str(tmp_path / "knowledge"))
    from web.screen import create_app
    app = create_app(tmp_path / "knowledge", tmp_path / "catalog.sqlite3", ROOT / ".env")
    # Do not enter lifespan: background cleanup/publishing is not part of these tests.
    client = TestClient(app)
    try:
        yield app, client
    finally:
        client.close()
        output.cleanup()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_global_sort_pagination_and_filters(platform):
    app, client = platform
    all_rows = client.get('/api/files?page_size=100').json()['items']
    times = [datetime.fromisoformat(row['created_at']).timestamp() for row in all_rows]
    assert times == sorted(times, reverse=True)
    pages = [client.get('/api/files', params={'page': page, 'page_size': 2}).json()
             for page in range(1, (len(all_rows) + 1) // 2 + 1)]
    assert [row['id'] for page in pages for row in page['items']] == [row['id'] for row in all_rows]
    for kind in ('media', 'knowledge_base'):
        rows = client.get('/api/files', params={'kind': kind, 'page_size': 100}).json()['items']
        assert rows and all(row['kind'] == kind for row in rows)
    assert client.get('/api/files?created_from=not-a-date').status_code == 400
    assert client.get('/api/files?created_from=2099-01-01').json()['total'] == 0


def test_publication_status_checks_real_cloud_without_changing_ledger(platform):
    import uuid
    app, client = platform
    store = app.state.docflow.store
    before = store.list_kb_sync_objects()
    assert client.get('/api/docflow/knowledge-sync?verify_cloud=true', headers={'Origin': 'https://untrusted.invalid'}).status_code == 403
    ordinary = client.get('/api/docflow/knowledge-sync').json()['objects']
    assert ordinary and all(row['tos_state'] in {'unknown', 'not_recorded'} for row in ordinary)
    checked = client.get('/api/docflow/knowledge-sync?verify_cloud=true').json()['objects']
    local = [row for row in checked if row['recorded_status'] == 'awaiting_extraction']
    assert local and all(row['status'] != 'tos_only' for row in local)
    assert any(row['tos_state'] == 'missing' for row in local), 'Actual deleted historical TOS objects must be reported missing'
    assert all(row['knowledge_state'] == 'not_registered' for row in local)
    published = next(row for row in checked if row['status'] == 'succeeded' and row['is_current'])
    assert published['tos_state'] == published['knowledge_state'] == 'present'
    assert store.list_kb_sync_objects() == before, 'Read-only diagnostics must not mutate publication history'
    # Change only the copied ledger to references proven absent by live APIs.
    missing = dict(next(row for row in before if row['version_id'] == published['version_id']))
    missing.update(object_key=f'docflow-status-acceptance/{uuid.uuid4().hex}.md',
                   remote_document_id=f'status_acceptance_{uuid.uuid4().hex}')
    store.upsert_kb_sync_object(missing)
    checked = client.get('/api/docflow/knowledge-sync?verify_cloud=true').json()['objects']
    row = next(row for row in checked if row['version_id'] == published['version_id'])
    assert row['status'] == 'cloud_missing' and row['recorded_status'] == 'succeeded'
    assert row['tos_state'] == row['knowledge_state'] == 'missing'
    assert next(row for row in store.list_kb_sync_objects() if row['version_id'] == published['version_id'])['status'] == 'succeeded'


def test_tos_forbidden_is_unknown_not_missing(platform):
    from web.knowledge_status import _tos_state
    saved_key = os.environ['TOS_ACCESS_KEY']
    try:
        os.environ['TOS_ACCESS_KEY'] = 'invalid-status-check-key'
        state, error = _tos_state('docflow-kb-small/not-authorized.md')
        assert state == 'unknown' and error, 'A real rejected cloud request cannot prove object absence'
    finally:
        os.environ['TOS_ACCESS_KEY'] = saved_key
    assert _tos_state('tos://unconfigured-bucket/document.md')[0] == 'unknown'


def test_cloud_version_download_without_local_archive(platform):
    app, client = platform
    # Output root is empty: the real cloud object must supply these bytes.
    assert not list(app.state.docflow.output_dir.rglob('*.tar.gz'))
    snapshot = app.state.docflow.store.get_version(MEDIA_ID, MEDIA_VERSION)
    current = client.get(f'/api/files/media/{MEDIA_ID}/{MEDIA_VERSION}/download')
    legacy = client.get(f"/api/docflow/jobs/{snapshot['job_id']}/archive")
    assert current.status_code == legacy.status_code == 200
    assert current.content == legacy.content
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(current.content), mode='r:gz') as archive:
        original = next(member for member in archive.getmembers() if member.name.endswith('.pdf'))
        assert hashlib.sha256(archive.extractfile(original).read()).hexdigest() == snapshot['content_sha256']
    assert client.get(f'/api/files/media/{MEDIA_ID}/missing/download').status_code == 404


def test_knowledge_edit_and_rollback_invalidate_gate(platform):
    app, client = platform
    catalog = app.state.context.catalog
    record = next(row for row in catalog.list() if row.metadata.get('maintenance_gate') == 'ready')
    source = catalog.read(record.doc_id)
    changed = client.put(f'/api/documents/{record.doc_id}', json={'content': source + '\n\n验收：追加版本测试。\n'})
    assert changed.status_code == 200, changed.text
    assert changed.json()['version'] == record.version + 1
    metadata = catalog.get(record.doc_id).metadata
    assert metadata['maintenance_gate'] == 'blocked' and metadata['maintenance_needs_scan']
    assert record.doc_id not in {row['document_id'] for row in ArkKnowledgeSyncer(app.state.docflow.store, catalog)._eligible_documents()}
    rolled = client.post(f'/api/documents/{record.doc_id}/rollback', json={'version': record.version})
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()['version'] == record.version + 2
    assert catalog.read(record.doc_id) == source
    assert catalog.get(record.doc_id).metadata['restored_from_version_id'] == f'{record.doc_id}:v{record.version}'
    assert catalog.get(record.doc_id).metadata['maintenance_gate'] == 'blocked'
    # The previously successful publication remains untouched.
    previous = [r for r in app.state.docflow.store.list_kb_sync_objects() if r['document_id'] == record.doc_id and r['status'] == 'succeeded']
    assert previous
    # Restrict the copied publication ledger to this one real document before
    # running sync: no unrelated remote retirement is permitted in this test.
    with app.state.docflow.store._connect() as connection:
        connection.execute('DELETE FROM docflow_kb_sync_version_objects WHERE document_id<>?', (record.doc_id,))
    summary = ArkKnowledgeSyncer(app.state.docflow.store, catalog).sync()
    assert summary['eligible'] == summary['removed'] == 0
    assert app.state.docflow.store.list_kb_sync_objects()[0]['status'] == 'succeeded'


def test_body_recall_from_real_text_even_without_fields(platform):
    app, client = platform
    store = app.state.docflow.store
    snapshot = store.get_version(MEDIA_ID, MEDIA_VERSION)
    body = snapshot['processed_markdown']
    match = compare_bodies(body, body.replace('\n', '\n\n'))
    assert match['relation'] == 'content_duplicate'
    changed = body.replace('250', '275')
    assert changed != body
    match = compare_bodies(body, changed)
    assert match['score'] >= .35 and match['relation'] == 'similar' and match['numeric_difference']
    # Materialize another real parsed body as a different MD source, with no fields.
    document_id, version_id = 'real-body-regression', 'real-body-regression-v1'
    store.save_document({**snapshot, 'document_id': document_id, 'version_id': version_id,
                         'filename': '真实媒体处理稿-格式调整.md', 'content_sha256': hashlib.sha256(changed.encode()).hexdigest(),
                         'route_targets': ['media'], 'created_at': '2026-12-03T00:00:00+00:00'})
    store.save_version(document_id, version_id, parent_version_id=None, restored_from_version_id=None,
                       created_at='2026-12-03T00:00:00+00:00', make_current=True, expected_current_version_id=None)
    store.save_job({**snapshot, 'job_id': 'real-body-regression-job', 'document_id': document_id,
                    'version_id': version_id, 'extraction_fields': [], 'web_supplement_fields': [],
                    'processed_markdown': changed, 'created_at': '2026-12-03T00:00:00+00:00'})
    candidates = store.detect_candidates_for_version(document_id, version_id)
    assert any(item['details'].get('fulltext') and item['matched_document_id'] == MEDIA_ID for item in candidates)
    assert not store.media_publication(document_id)
    app.state.docflow.health_check_document(document_id, version_id)
    assert store.get_version(document_id, version_id)['record_state'] == 'pending_review'
    assert not store.media_publication(document_id)

    # Disagreeing with a fuzzy match must not force either source into deletion.
    pending = [item for item in store.list_health_tasks(limit=500)
               if item['new_document_id'] == document_id and item['status'] == 'pending_review']
    assert pending
    for item in pending:
        result = client.post(f"/api/docflow/health-tasks/{item['candidate_id']}/decision", json={'decision': 'keep_both'})
        assert result.status_code == 200 and result.json()['status'] == 'kept_both', result.text
    assert store.get_version(MEDIA_ID, MEDIA_VERSION)['record_state'] not in ('pending_delete', 'deleted', 'purged')
    assert store.get_version(document_id, version_id)['record_state'] == 'processed'


def test_general_knowledge_body_recall_and_keep_both(platform):
    from rag_agent.knowledge_health import recall_body_reviews
    from rag_agent.workflow import refresh_document_labels
    app, client = platform
    catalog, store = app.state.context.catalog, app.state.context.store
    original = next(row for row in catalog.list() if 'SChain' in row.name)
    body = catalog.read(original.doc_id)
    changed = body.replace('OpenRTB 2.6', 'OpenRTB 2.7')
    assert changed != body
    record = catalog.create('真实SChain修订-普通格式.txt', changed)
    assert recall_body_reviews(catalog, store, record, changed) >= 1
    evidence = catalog.get(record.doc_id).metadata['body_match_evidence']
    assert any(row['document_id'] == original.doc_id and row['numeric_difference'] for row in evidence)
    catalog.update_metadata(record.doc_id, {**catalog.get(record.doc_id).metadata,
                            'maintenance_version': record.version, 'maintenance_needs_scan': False})
    refresh_document_labels(catalog, store, {record.doc_id})
    reviews = client.get('/api/reviews').json()['items']
    target = next(row for row in reviews if row.get('new_doc_id') == record.doc_id and row.get('old_doc_id') == original.doc_id)
    kept = client.post(f"/api/reviews/{target['case_id']}/decision", json={'decision': 'keep_both'})
    assert kept.status_code == 200, kept.text
    assert catalog.get(original.doc_id).lifecycle == catalog.get(record.doc_id).lifecycle == 'active'
    assert not [row for row in client.get('/api/reviews').json()['items'] if row.get('case_id') == target['case_id']]


def test_small_bucket_preflight_boundaries_etag_and_reuse(platform):
    app, client = platform
    objects = client.get('/api/knowledge/import').json()
    assert objects['items'] and all(item['key'].startswith(objects['prefix'] + '/') for item in objects['items'])
    assert client.post('/api/knowledge/import/preflight', json={'key': 'docflow-kb-small-evil/doc.md'}).status_code == 400
    assert client.post('/api/knowledge/import/preflight', json={'key': 'docflow-media-small/doc.md'}).status_code == 400
    assert client.post('/api/knowledge/import/preflight', json={'key': objects['prefix'] + '/test.pdf'}).status_code == 415
    row = next(item for item in objects['items'] if item.get('tracked_status') == 'succeeded')
    checked = client.post('/api/knowledge/import/preflight', json={'key': row['key']})
    assert checked.status_code == 200, checked.text
    assert client.post('/api/knowledge/import', json={'key': row['key'], 'etag': 'outdated-real-object-identity'}).status_code == 412
    before = len(app.state.context.catalog.list())
    for _ in range(2):
        reused = client.post('/api/knowledge/import', json={'key': row['key'], 'etag': checked.json()['etag']})
        assert reused.status_code == 200 and reused.json()['reused'], reused.text
    assert len(app.state.context.catalog.list()) == before
    assert client.get('/api/files', headers={'Origin': 'https://untrusted.invalid'}).status_code == 403


@pytest.mark.skipif(os.environ.get('TOS_WRITE_ACCEPTANCE') != '1', reason='Explicit scoped real-cloud acceptance switch')
def test_real_readable_publication_and_cloud_retry(platform, tmp_path):
    from dataclasses import replace
    from rag_agent.catalog import LocalDocumentCatalog
    from web.knowledge_sync import KnowledgeSyncConfig
    app, _ = platform
    approved = next(row for row in app.state.context.catalog.list() if row.metadata.get('maintenance_gate') == 'ready')
    # Transport test: reuse actual, already-approved source content and approval
    # metadata in a separate real catalogue. This does not replace a parser/LLM.
    catalog = LocalDocumentCatalog(tmp_path / 'publish-source', tmp_path / 'publish-catalog.sqlite3')
    record = catalog.create('验收-真实SChain知识发布.md', app.state.context.catalog.read(approved.doc_id),
                            metadata={**approved.metadata, 'maintenance_needs_scan': False, 'maintenance_version': 1})
    catalog.update_metadata(record.doc_id, {**approved.metadata, 'maintenance_needs_scan': False, 'maintenance_version': 1}, expected_version=1)
    store = DocFlowStore(str(tmp_path / 'publish-store.sqlite3'))
    config = replace(KnowledgeSyncConfig.from_environment(), tos_prefix='docflow-kb-small/_acceptance-2026-12-03')
    syncer = ArkKnowledgeSyncer(store, catalog, config)
    remote_id = syncer._provider_doc_id(f'{record.doc_id}:v1')
    remote_created = False
    keys = []
    tos_client = syncer._tos(config)
    before = syncer._knowledge_request(config, '/api/knowledge/doc/list', {**syncer._knowledge_target(config), 'offset': 0, 'limit': 100})['data']['doc_list']
    original_ids = {row['doc_id'] for row in before}
    assert remote_id not in original_ids
    try:
        result = syncer.sync()
        keys = [row['object_key'] for row in store.list_kb_sync_objects()]
        # Record the deterministic identity even if an add succeeded but polling failed.
        remote_created = bool(keys)
        assert result['registered'] == 1 and result['failed'] == 0, result
        tracked = store.list_kb_sync_objects()[0]
        assert tracked['object_key'] == config.tos_prefix + '/验收-真实SChain知识发布/v1/验收-真实SChain知识发布.md'
        head = tos_client.head_object(config.tos_bucket, tracked['object_key'])
        assert head.meta['version_id'] == f'{record.doc_id}:v1'
        assert tos_client.get_object(config.tos_bucket, tracked['object_key']).read().decode('utf-8') == catalog.read(record.doc_id)
        assert syncer.sync()['unchanged'] == 1
        # Persist an interrupted local state while the real remote document is
        # present; retry must reconcile it, not create a duplicate remote object.
        store.upsert_kb_sync_object({**tracked, 'status': 'failed', 'reason': '验收：已注册后中断'})
        retried = syncer.sync()
        assert retried['registered'] == 1 and retried['uploaded'] == retried['failed'] == 0, retried
        after = syncer._knowledge_request(config, '/api/knowledge/doc/list', {**syncer._knowledge_target(config), 'offset': 0, 'limit': 100})['data']['doc_list']
        assert {row['doc_id'] for row in after} == original_ids | {remote_id}
        print('Readable TOS key, real Ark parsing, repeat and interrupted-state reconciliation passed')
    finally:
        if remote_created:
            syncer._knowledge_request(config, '/api/knowledge/doc/delete', {**syncer._knowledge_target(config), 'doc_id': remote_id})
        for key in keys:
            assert key.startswith(config.tos_prefix + '/')
            tos_client.delete_object(config.tos_bucket, key)
        tos_client.close()


@pytest.mark.skipif(os.environ.get('TOS_WRITE_ACCEPTANCE') != '1', reason='Explicit scoped real-cloud acceptance switch')
def test_real_media_revision_publication_and_old_version_protection(platform):
    from urllib.parse import unquote, urlsplit
    from web.tos_storage import storage
    app, client = platform
    processor = app.state.docflow
    store = processor.store
    original = store.get_version(MEDIA_ID, MEDIA_VERSION)
    store.publish_media(MEDIA_ID, MEDIA_VERSION)
    assert store.media_publication(MEDIA_ID) == MEDIA_VERSION
    before = client.get(f"/api/docflow/media/{original['media_id']}/download")
    assert before.status_code == 200
    saved_prefix = os.environ.get('DOCFLOW_MEDIA_SMALL_PREFIX')
    prefix = 'docflow-media-small/_acceptance-2026-12-03'
    os.environ['DOCFLOW_MEDIA_SMALL_PREFIX'] = prefix
    key = None
    try:
        revised = processor.save_processed_markdown(MEDIA_ID, MEDIA_VERSION,
                    original['processed_markdown'] + '\n\n验收版本：报价以原件为准，测试修订稿。\n')
        assert revised['media_package_upload']['status'] == 'uploaded', revised['media_package_upload']
        key = unquote(urlsplit(revised['media_package_uri']).path.lstrip('/'))
        assert key.startswith(prefix + '/') and '/v002/' in key
        assert 'version_' not in key and 'doc_' not in key
        assert store.get_version(MEDIA_ID, revised['version_id'])['record_state'] == 'pending_review'
        store.publish_media(MEDIA_ID, revised['version_id'])
        assert store.media_publication(MEDIA_ID) == MEDIA_VERSION
        assert client.get(f"/api/docflow/media/{original['media_id']}/download").content == before.content
        version_path = f"/api/files/media/{MEDIA_ID}/{revised['version_id']}"
        new_package = client.get(version_path + '/download')
        assert new_package.status_code == 200 and new_package.content != before.content
        diff = client.get(version_path + '/compare', params={'other_version_id': MEDIA_VERSION})
        assert diff.status_code == 200 and '测试修订稿' in diff.json()['diff']
        confirmed = client.post(version_path + '/approve')
        assert confirmed.status_code == 200, confirmed.text
        assert store.media_publication(MEDIA_ID) == revised['version_id']
        assert client.get(f"/api/docflow/media/{original['media_id']}/download").content == new_package.content
        assert client.get(f'/api/files/media/{MEDIA_ID}/{MEDIA_VERSION}/download').content == before.content
        with storage() as (cloud, bucket):
            meta = cloud.head_object(bucket, key).meta
            assert meta['document_id'] == MEDIA_ID and meta['version_id'] == revised['version_id']
        print('Real media archive v1/v2, readable v002 key, pending protection and explicit promotion passed')
    finally:
        if saved_prefix is None:
            os.environ.pop('DOCFLOW_MEDIA_SMALL_PREFIX', None)
        else:
            os.environ['DOCFLOW_MEDIA_SMALL_PREFIX'] = saved_prefix
        if key:
            assert key.startswith(prefix + '/')
            with storage() as (cloud, bucket):
                cloud.delete_object(bucket, key)


@pytest.mark.skipif(os.environ.get('TOS_WRITE_ACCEPTANCE') != '1', reason='Explicit scoped real-cloud acceptance switch')
def test_external_tos_object_real_scan_and_knowledge_publish(platform, tmp_path):
    import time
    from dataclasses import replace
    from web.screen import create_app
    from web.knowledge_sync import KnowledgeSyncConfig
    from web.tos_storage import storage
    # A separate empty catalogue makes the real import/scanning isolated from
    # the user's existing documents; no extracted claims or model responses are seeded.
    app = create_app(tmp_path / 'external-knowledge', tmp_path / 'external-catalog.sqlite3', ROOT / '.env')
    client = TestClient(app)
    config = replace(KnowledgeSyncConfig.from_environment(), tos_prefix='docflow-kb-small/_acceptance-2026-12-03/import-managed')
    source_key = 'docflow-kb-small/_acceptance-2026-12-03/external-SChain.md'
    body = KNOWLEDGE.read_bytes()
    syncer = ArkKnowledgeSyncer(DocFlowStore(str(tmp_path / 'external-publish.sqlite3')), app.state.context.catalog, config)
    remote_id = None
    publication_keys = []
    source_created = False
    try:
        with storage() as (cloud, bucket):
            cloud.put_object(bucket, source_key, content=body, forbid_overwrite=True, content_type='text/markdown; charset=utf-8')
        source_created = True
        checked = client.post('/api/knowledge/import/preflight', json={'key': source_key})
        assert checked.status_code == 200, checked.text
        imported = client.post('/api/knowledge/import', json={'key': source_key, 'etag': checked.json()['etag']})
        assert imported.status_code == 200, imported.text
        document_id = imported.json()['document_id']
        deadline = time.monotonic() + 180
        while app.state.context.scan_running and time.monotonic() < deadline:
            time.sleep(1)
        assert not app.state.context.scan_running, 'Real model scan timed out'
        record = app.state.context.catalog.get(document_id)
        assert record.metadata.get('maintenance_gate') == 'ready', record.metadata.get('maintenance_error') or record.metadata.get('maintenance_status')
        assert record.metadata['tos_import_source']['key'] == source_key
        assert app.state.context.store.list_claims(doc_id=document_id, limit=100), 'Actual model extraction must persist claims'
        remote_id = syncer._provider_doc_id(f'{document_id}:v{record.version}')
        result = syncer.sync()
        publication_keys = [row['object_key'] for row in syncer.store.list_kb_sync_objects()]
        assert result['registered'] == 1 and result['failed'] == 0, result
        assert syncer.sync()['unchanged'] == 1
        with storage() as (cloud, bucket):
            assert cloud.get_object(bucket, source_key).read() == body, 'External source must remain unchanged'
            # Replace only this disposable source to verify the real ETag race.
            revised_body = body.decode('utf-8').replace('OpenRTB 2.6', 'OpenRTB 2.7').encode('utf-8')
            assert revised_body != body
            cloud.put_object(bucket, source_key, content=revised_body)
        assert client.post('/api/knowledge/import', json={'key': source_key, 'etag': checked.json()['etag']}).status_code == 412
        revised_check = client.post('/api/knowledge/import/preflight', json={'key': source_key}).json()
        revised_import = client.post('/api/knowledge/import', json={'key': source_key, 'etag': revised_check['etag']})
        assert revised_import.status_code == 200, revised_import.text
        deadline = time.monotonic() + 180
        while app.state.context.scan_running and time.monotonic() < deadline:
            time.sleep(1)
        revised = app.state.context.catalog.get(revised_import.json()['document_id'])
        assert revised.metadata.get('maintenance_status') == 'pending_review', revised.metadata.get('maintenance_error') or revised.metadata.get('maintenance_status')
        assert revised.metadata.get('body_match_evidence'), 'Changed number must have full-text evidence'
        assert syncer.sync()['removed'] == 0, 'Unapproved revised text must not withdraw a published version'
        print('External TOS selection -> actual model scan -> actual Ark parsing -> repeat passed')
    finally:
        if remote_id:
            syncer._knowledge_request(config, '/api/knowledge/doc/delete', {**syncer._knowledge_target(config), 'doc_id': remote_id})
        with storage() as (cloud, bucket):
            for key in publication_keys:
                assert key.startswith(config.tos_prefix + '/')
                cloud.delete_object(bucket, key)
            if source_created:
                cloud.delete_object(bucket, source_key)
        client.close()


@pytest.mark.skipif(os.environ.get('TOS_WRITE_ACCEPTANCE') != '1', reason='Explicit scoped real-cloud acceptance switch')
def test_real_readable_name_collision_is_immutable(platform):
    from web.object_naming import allocate_key
    from web.tos_storage import storage
    prefix = 'docflow-kb-small/_acceptance-2026-12-03/collision'
    content = KNOWLEDGE.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    keys = []
    with storage() as (cloud, bucket):
        try:
            for identity in ('acceptance-first-file', 'acceptance-second-file'):
                version_id = identity + ':v1'
                key, exists = allocate_key(cloud, bucket, prefix, '同名真实文档.md', identity, 'v1', version_id, digest)
                assert not exists
                cloud.put_object(bucket, key, content=content, forbid_overwrite=True,
                                 meta={'document_id': identity, 'version_id': version_id, 'content_sha256': digest})
                keys.append(key)
                assert allocate_key(cloud, bucket, prefix, '同名真实文档.md', identity, 'v1', version_id, digest) == (key, True)
            assert keys[0] != keys[1]
            assert all(cloud.get_object(bucket, key).read() == content for key in keys)
        finally:
            for key in keys:
                assert key.startswith(prefix + '/')
                cloud.delete_object(bucket, key)
