"""Real media originals, extraction services, persistent archives and parent reviews."""
import hashlib
import io
import os
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag_agent.llm import load_env_file
from web.screen import create_app

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = Path(r'D:\notes_fosho\知识库文档\测试文档')
ORIGINAL = SAMPLES / '【方案与资源推荐】爱尔兰_科技_to C_independent.ie tech_Anker Solix Proposal.pdf'
REVISION = ORIGINAL.with_stem(ORIGINAL.stem + '_加水印')


@pytest.mark.skipif(os.environ.get('DOCFLOW_MEDIA_LIVE') != '1', reason='Requires real PDFs and extraction services')
def test_real_media_parent_review_and_archive_restart(tmp_path, monkeypatch):
    assert ORIGINAL.is_file() and REVISION.is_file()
    load_env_file(ROOT / '.env')
    # Only cloud publishing is unconfigured; extraction and health use real services.
    monkeypatch.setenv('TOS_ACCESS_KEY', '')
    monkeypatch.setenv('TOS_SECRET_KEY', '')
    db = tmp_path / 'platform.sqlite3'
    app = create_app(tmp_path / 'unused-imports', db, ROOT / '.env')
    processor = app.state.docflow
    first = processor.process_bytes(ORIGINAL.read_bytes(), ORIGINAL.name, target='media')
    assert first['processing']['extraction']['status'] == 'succeeded'
    doc, v1 = first['document_id'], first['version_id']
    second = processor.process_bytes(REVISION.read_bytes(), REVISION.name, target='media', version_of_document_id=doc)
    assert second['processing']['extraction']['status'] == 'succeeded'
    v2 = second['version_id']
    candidates = processor.store.list_candidates(document_id=doc, version_id=v2, status='pending')
    parent = next(item for item in candidates if item['matched_version_id'] == v1)
    assert parent['details']['parent_version'] and parent['details']['fulltext']['diff']
    assert processor.store.get_version(doc, v2)['record_state'] == 'pending_review'
    processor.process_health_tasks()
    client = TestClient(app)
    reviews = client.get('/api/reviews').json()['items']
    assert any(item['candidate_id'] == parent['candidate_id'] for item in reviews)
    assert processor.store.media_publication(doc) is None

    # Restart and list packages without any prior upload page state.
    restarted = TestClient(create_app(tmp_path / 'unused-imports', db, ROOT / '.env'))
    packages = restarted.get('/api/files/media-packages').json()
    assert packages['total'] == 2
    assert len(restarted.get('/api/files/media-packages?page_size=1&page=2').json()['items']) == 1
    for package in packages['items']:
        assert package['storage'] == 'database'
        response = restarted.get(package['download_url'])
        assert response.status_code == 200
        assert hashlib.sha256(response.content).hexdigest() == package['sha256']
        expected = ORIGINAL if package['version_id'] == v1 else REVISION
        with tarfile.open(fileobj=io.BytesIO(response.content), mode='r:gz') as archive:
            member = next(m for m in archive.getmembers() if Path(m.name).name == expected.name)
            assert archive.extractfile(member).read() == expected.read_bytes()
    route = f"/api/docflow/health-tasks/{parent['candidate_id']}/decision"
    # The same document ID cannot distinguish its two immutable versions.
    assert restarted.post(route, json={'preferred_document_id': doc}).status_code == 400
    confirmed = restarted.post(route, json={'preferred_document_id': doc, 'preferred_version_id': v2})
    assert confirmed.status_code == 200, confirmed.text
    assert processor.store.get_version(doc, v2)['record_state'] == 'processed'
    processor.store.detect_candidates_for_version(doc, v2)
    assert processor.store.get_version(doc, v2)['record_state'] == 'processed', 'Rechecking must preserve explicit approval'
    assert len(processor.store.list_versions(doc)) == 2
    assert restarted.get('/api/files/media-packages').json()['total'] == 2
    # Actual online editing creates another immutable package and review, not a deletion.
    old_text = processor.store.get_version(doc, v2)['processed_markdown']
    edited = processor.save_processed_markdown(doc, v2, old_text + '\n\n版本验收：保留旧版报价，须复核。\n')
    processor.process_health_tasks()
    newer = next(item for item in processor.store.list_candidates(document_id=doc, version_id=edited['version_id'], status='pending')
                 if item['matched_version_id'] == v2)
    restored = restarted.post(f"/api/docflow/health-tasks/{newer['candidate_id']}/decision",
                              json={'preferred_document_id': doc, 'preferred_version_id': v2})
    assert restored.status_code == 200, restored.text
    current = processor.store.current_version(doc)
    assert current['version_number'] == 4
    snapshot = processor.store.get_version(doc, current['version_id'])
    assert snapshot['processed_markdown'] == old_text and snapshot['record_state'] == 'processed'
    assert len(processor.store.list_versions(doc)) == 4
    assert restarted.get('/api/files/media-packages').json()['total'] == 4
    duplicate = processor.process_bytes(REVISION.read_bytes(), REVISION.name, target='media')
    assert duplicate['reused_existing_version'] and len(processor.store.list_versions(doc)) == 4
    assert not (tmp_path / 'unused-imports').exists()
