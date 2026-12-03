from __future__ import annotations

from pathlib import Path

from rag_agent.catalog import LocalDocumentCatalog, stable_doc_id


def test_explicit_import_add_modify_and_skip(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    source = root / "A.md"
    source.write_text("first", encoding="utf-8")
    catalog = LocalDocumentCatalog(root, tmp_path / "catalog.sqlite3")

    assert catalog.reconcile().added == ()
    first = catalog.import_directory()
    assert [r.relative_path for r in first.added] == ["A.md"]
    record = catalog.get(stable_doc_id("A.md"))
    assert record.version == 1

    second = catalog.reconcile()
    assert len(second.unchanged) == 1
    assert second.modified == ()

    source.write_text("second", encoding="utf-8")
    assert catalog.get(record.doc_id).version == 1
    third = catalog.import_directory()
    assert [r.doc_id for r in third.modified] == [record.doc_id]
    assert catalog.get(record.doc_id).version == 2


def test_crud_versions_and_explicit_delete(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("nested/article.md", "hello")
    assert catalog.read(record.doc_id) == "hello"

    updated = catalog.update(record.doc_id, "updated")
    assert updated.version == 2
    assert catalog.read(record.doc_id) == "updated"

    deleted = catalog.delete(record.doc_id)
    assert deleted.lifecycle == "deleted"
    assert not (tmp_path / "knowledge" / "nested" / "article.md").exists()
    assert catalog.list(lifecycle="deleted")[0].doc_id == record.doc_id


def test_missing_is_not_implicitly_deleted(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    source = root / "article.md"
    source.write_text("hello", encoding="utf-8")
    catalog = LocalDocumentCatalog(root, tmp_path / "catalog.sqlite3")
    record, = catalog.import_directory().added
    source.unlink()

    report = catalog.reconcile()
    assert report.missing == ()
    assert catalog.get(record.doc_id).lifecycle == "active"
    assert catalog.read(record.doc_id) == "hello"


def test_soft_delete_keeps_source_restore_and_purge_after_ttl(tmp_path: Path) -> None:
    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    record = catalog.create("article.md", "hello")
    deleted = catalog.soft_delete(record.doc_id)
    assert deleted.lifecycle == "deleted"
    assert catalog.read_version(f"{record.doc_id}:v1") == "hello"
    assert catalog.reconcile().added == ()
    restored = catalog.restore(record.doc_id)
    assert restored.lifecycle == "active"
    assert catalog.get(record.doc_id).version == 1
    catalog.soft_delete(record.doc_id)
    with catalog._connect() as connection:
        connection.execute(
            "UPDATE documents SET deleted_at = '2020-01-01T00:00:00+00:00' WHERE doc_id = ?",
            (record.doc_id,),
        )
    assert catalog.purge_deleted(30) == 1
    assert not (tmp_path / "knowledge" / "article.md").exists()
    assert catalog.list() == []


def test_path_id_is_stable_and_ark_compatible() -> None:
    doc_id = stable_doc_id("中文目录/文章.md")
    assert doc_id.startswith("doc_")
    assert len(doc_id) <= 128
    assert doc_id == stable_doc_id("中文目录\\文章.md")


def test_versions_metadata_rollback_and_reconcile_are_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    catalog = LocalDocumentCatalog(root, tmp_path / "catalog.sqlite3")
    record = catalog.create("article.md", "version one", metadata={"owner": "media"})

    updated = catalog.update(record.doc_id, "version two", metadata={"owner": "growth"})
    assert updated.version == 2
    assert catalog.get(record.doc_id).metadata["owner"] == "growth"
    assert [item["version"] for item in catalog.list_versions(record.doc_id)] == [2, 1]

    catalog.update_metadata(record.doc_id, {"owner": "growth", "review": "pending"})
    assert catalog.get(record.doc_id).metadata["review"] == "pending"
    rolled_back = catalog.rollback(record.doc_id, 1)
    assert rolled_back.version == 3
    assert catalog.read(record.doc_id) == "version one"
    assert catalog.read_version(f"{record.doc_id}:v2") == "version two"

    first = catalog.reconcile()
    second = catalog.reconcile()
    assert len(first.unchanged) == 1
    assert second.added == ()
    assert second.modified == ()
    assert len(second.unchanged) == 1


def test_explicit_revision_marks_document_for_maintenance(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    catalog = LocalDocumentCatalog(root, tmp_path / "catalog.sqlite3")
    record = catalog.create("article.md", "version one")
    catalog.update_metadata(record.doc_id, {"maintenance_version": 1})

    revised = catalog.update(record.doc_id, "version two")
    assert revised.version == 2
    assert catalog.get(record.doc_id).metadata["maintenance_needs_scan"] is True
