"""Permanent deletion of recycled archives, independent of their source documents."""
from __future__ import annotations

import hashlib
import os
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException

from web.library_originals import (LibraryOriginalError, OriginalObject, delete_originals,
                                   document_original_lock, restore_originals)


def purge_package(request, document_id: str, version_id: str) -> dict:
    with document_original_lock('media', document_id):
        processor = request.app.state.docflow
        store = processor.store
        snapshot = store.get_version(document_id, version_id)
        if not snapshot or 'media' not in snapshot.get('route', {}).get('targets', []):
            raise HTTPException(404, '媒体版本不存在')
        if snapshot.get('media_package_status') == 'purged':
            return {'status': 'purged', 'document_id': document_id, 'version_id': version_id}
        head = store.current_version(document_id)
        current = store.get_version(document_id, head['version_id']) if head else None
        terminal = {'deleted', 'pending_delete', 'purged'}
        recycled = ((document_id, version_id) in store.deleted_media_packages()
                    or snapshot['record_state'] in terminal
                    or (current and current['record_state'] in terminal))
        if not recycled:
            raise HTTPException(409, '只能永久删除媒体包回收站中的包')
        if store.media_publication(document_id) == version_id:
            raise HTTPException(409, '该媒体包仍是已发布交付版本，请先撤回发布再永久删除')
        objects = []
        uri = snapshot.get('media_package_uri')
        if uri and not store.media_package_shared(uri, document_id, version_id):
            parsed = urlsplit(uri)
            key = unquote(parsed.path.lstrip('/'))
            prefix = os.environ.get('DOCFLOW_MEDIA_SMALL_PREFIX', 'docflow-media-small').strip('/')
            if (parsed.scheme != 'tos' or parsed.netloc != os.environ.get('TOS_BUCKET', '').strip()
                    or not prefix or not key.startswith(prefix + '/') or '\\' in key
                    or any(part in {'', '.', '..'} for part in key.split('/'))):
                raise HTTPException(409, '媒体包不属于当前配置的桶及媒体小桶前缀，请恢复对应 TOS 配置后重试')
            reference = snapshot.get('archive_path') or ''
            if not reference.startswith('db://assets/'):
                raise HTTPException(409, '缺少可校验的数据库媒体包，已保留云端对象')
            try:
                content = processor.assets.read(reference)
            except (FileNotFoundError, ValueError) as exc:
                raise HTTPException(409, '媒体包内容缺失或校验失败，已保留云端对象') from exc
            objects.append(OriginalObject(uri, parsed.netloc, key, hashlib.sha256(content).hexdigest(), content,
                                          content_type='application/gzip', role='media_package'))
        try:
            cloud_deleted, removed = delete_originals(objects)
        except LibraryOriginalError as exc:
            raise HTTPException(502, str(exc)) from exc
        try:
            assets_deleted = store.purge_media_package(document_id, version_id)
        except Exception:
            restore_originals(removed)
            raise
        return {'status': 'purged', 'document_id': document_id, 'version_id': version_id,
                'package_assets_deleted': assets_deleted, 'tos_objects_deleted': cloud_deleted,
                'original_deleted': False}
