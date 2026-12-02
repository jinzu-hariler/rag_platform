from __future__ import annotations

import random
from pathlib import Path

from rag_agent.catalog import LocalDocumentCatalog
from rag_agent.maintenance import MaintenancePipeline, MaintenanceStore, _knowledge_core_units


class UnderExtractingAgent:
    """Model double that returns one unit; the pipeline must retain the rest."""

    def extract_claims(self, _text: str, metadata: dict[str, object]) -> list[dict[str, object]]:
        units = metadata.get("source_units")
        if not isinstance(units, list) or not units:
            return []
        unit = units[0]
        return [{
            "subject": "文章主体",
            "predicate": "陈述",
            "object": unit["text"],
            "quote": unit["text"],
            "source_unit_id": unit["source_unit_id"],
            "confidence": 0.9,
        }]


def test_ten_real_knowledge_articles_keep_at_least_eighty_percent_core_coverage(tmp_path: Path) -> None:
    source_root = Path("/home/kali/app/original_knowledge")
    candidates = [
        path for path in source_root.glob("*.md")
        if len(_knowledge_core_units(path.read_text(encoding="utf-8"))) >= 3
    ]
    paths = random.Random(20261126).sample(candidates, 10)
    assert len(paths) == 10

    catalog = LocalDocumentCatalog(tmp_path / "knowledge", tmp_path / "catalog.sqlite3")
    store = MaintenanceStore(catalog.db_path)
    pipeline = MaintenancePipeline(catalog, store, UnderExtractingAgent())
    reports = []
    for path in paths:
        record = catalog.create(path.name, path.read_text(encoding="utf-8"))
        reports.append(pipeline.prepare_knowledge_index(record.doc_id))

    assert all(report["coverage_ratio"] >= 0.8 for report in reports)
    assert all(report["core_units_covered"] == report["core_units_total"] for report in reports)
