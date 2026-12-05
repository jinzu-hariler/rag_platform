"""Shared validity rules for cross-file and parent-version media reviews."""


def pair_is_current(store, candidate):
    new = store.get_version(candidate['new_document_id'], candidate['new_version_id'])
    old = store.get_version(candidate['matched_document_id'], candidate['matched_version_id'])
    if not new or not old or not new['is_current']:
        return False
    if any(item.get('record_state') in {'deleted', 'purged', 'pending_delete'} for item in (new, old)):
        return False
    if new['document_id'] == old['document_id']:
        return new.get('parent_version_id') == old['version_id']
    return bool(old['is_current'])
