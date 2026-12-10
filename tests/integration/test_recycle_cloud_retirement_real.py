"""Full recycle/purge flow against real TOS and knowledge APIs, in a random scope."""
import os
import sqlite3
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_agent.catalog import DocumentNotFoundError
from rag_agent.llm import load_env_file
from web.knowledge_sync import ArkKnowledgeSyncer, KnowledgeSyncConfig, KnowledgeSyncError
from web.screen import create_app


ROOT = Path(__file__).resolve().parents[2]
SAMPLE = Path(r'D:\notes_fosho\知识库文档\新文档\original_knowledge\original_knowledge') / '广告行业标准与技术_程序化SChain验证提升供应路径可信度_26-09-15_17.md'


@pytest.mark.skipif(os.environ.get('RECYCLE_CLOUD_ACCEPTANCE') != '1', reason='Requires scoped real cloud writes')
def test_permanent_delete_retires_real_index_and_keeps_other_publication(tmp_path, monkeypatch):
    load_env_file(ROOT / '.env')
    prefix = f'docflow-kb-small/_acceptance-recycle/{uuid.uuid4().hex}'
    monkeypatch.setenv('DOCFLOW_KB_SMALL_PREFIX', prefix)
    config = KnowledgeSyncConfig.from_environment()
    database = tmp_path / 'platform.sqlite3'
    app = create_app(tmp_path / 'no-input', database, tmp_path / 'missing.env')
    client = TestClient(app)  # No periodic background tasks.
    catalog, store = app.state.context.catalog, app.state.docflow.store
    raw = SAMPLE.read_text(encoding='utf-8-sig')
    records = []
    for label in ('删除目标', '保留对照'):
        record = catalog.create(label + '.md', raw)
        # Transport/lifecycle test: health classification itself is outside scope.
        catalog.update_metadata(record.doc_id, {'ingest_source': 'docflow_knowledge_base',
            'maintenance_version': record.version, 'maintenance_needs_scan': False,
            'maintenance_gate': 'ready', 'maintenance_labels': ['normal']}, merge=True)
        records.append(record)
    syncer = ArkKnowledgeSyncer(store, catalog, config)
    remote_ids = [syncer._provider_doc_id(f'{r.doc_id}:v{r.version}') for r in records]
    cloud = syncer._tos(config)
    try:
        result = syncer.sync()
        assert result['registered'] == 2 and result['failed'] == 0, result
        target, control = records
        version = f'{target.doc_id}:v{target.version}'
        route = f'/api/library/knowledge_base/{target.doc_id}'
        # Soft deletion removes TOS but deliberately leaves a pending index withdrawal.
        deleted = client.delete(route, params={'expected_version_id': version})
        assert deleted.status_code == 200, deleted.text
        tracked = next(r for r in store.list_kb_sync_objects() if r['document_id'] == target.doc_id)
        assert tracked['status'] == 'pending_delete'
        assert syncer._knowledge_request(config, '/api/knowledge/doc/info',
            {**syncer._knowledge_target(config), 'doc_id': remote_ids[0]})
        purged = client.delete(route + '/permanent', params={'expected_version_id': version})
        deadline = time.monotonic() + 40
        while purged.status_code == 409 and '尚未消失' in purged.json().get('detail', '') and time.monotonic() < deadline:
            assert catalog.read(target.doc_id) == raw  # Retained until the provider confirms withdrawal.
            time.sleep(2)
            purged = client.delete(route + '/permanent', params={'expected_version_id': version})
        assert purged.status_code == 200, purged.text
        with pytest.raises(DocumentNotFoundError):
            catalog.get(target.doc_id)
        with pytest.raises(KnowledgeSyncError) as gone:
            syncer._knowledge_request(config, '/api/knowledge/doc/info',
                {**syncer._knowledge_target(config), 'doc_id': remote_ids[0]})
        assert gone.value.status_code == 404 or gone.value.document_missing
        history = store.get_kb_sync_object_by_key(tracked['object_key'])
        assert history['status'] == 'deleted' and history['withdrawal_json']
        assert catalog.read(control.doc_id) == raw
        assert syncer._knowledge_request(config, '/api/knowledge/doc/info',
            {**syncer._knowledge_target(config), 'doc_id': remote_ids[1]})
        with sqlite3.connect(database) as connection:
            assert connection.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        try:
            for remote_id in remote_ids:
                try:
                    syncer._knowledge_request(config, '/api/knowledge/doc/info',
                        {**syncer._knowledge_target(config), 'doc_id': remote_id})
                except KnowledgeSyncError as exc:
                    if not (exc.status_code == 404 or exc.document_missing):
                        raise
                else:
                    syncer._knowledge_request(config, '/api/knowledge/doc/delete',
                        {**syncer._knowledge_target(config), 'doc_id': remote_id})
        finally:
            for row in store.list_kb_sync_objects():
                assert row['object_key'].startswith(prefix + '/')
                cloud.delete_object(config.tos_bucket, row['object_key'])
            cloud.close()
            client.close()
