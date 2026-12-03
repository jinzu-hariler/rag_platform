from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from .acceptance import format_report, run_acceptance
from .catalog import DocumentNotFoundError, LocalDocumentCatalog
from .llm import ModelConfigurationError, ModelRequestError, OpenAICompatibleClient, load_env_file
from .maintenance import MaintenancePipeline, MaintenanceStore, ranked_claim_json
from .migration import migrate_sqlite
from .volcengine import KnowledgeBaseConfig, KnowledgeBaseOperationPlanner
from .workflow import process_changed_documents, refresh_document_labels


def _catalog(args: argparse.Namespace) -> LocalDocumentCatalog:
    return LocalDocumentCatalog(args.root, args.db)


def _record_json(record: object) -> str:
    return json.dumps(record.__dict__, ensure_ascii=False, indent=2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Maintain database-backed RAG documents")
    parser.add_argument("--root", type=Path, required=True, help="namespace and explicit directory import source")
    parser.add_argument("--db", help="SQLite path or PostgreSQL URL; defaults to RAG_DATABASE_URL or local SQLite")
    parser.add_argument("--env-file", type=Path, default=Path(".env"), help="model API environment file")
    commands = parser.add_subparsers(dest="command", required=True)

    scan = commands.add_parser("scan", help="verify managed database documents")
    scan.set_defaults(handler=_scan)
    directory_import = commands.add_parser("import-directory", help="explicitly import files into the database")
    directory_import.set_defaults(handler=_import_directory)

    listing = commands.add_parser("list", help="list catalog entries")
    listing.add_argument("--lifecycle", choices=("active", "missing", "deleted"))
    listing.add_argument("--label", help="filter persisted maintenance labels")
    listing.set_defaults(handler=_list)

    get = commands.add_parser("get", help="show one document")
    get.add_argument("doc_id")
    get.set_defaults(handler=_get)

    read = commands.add_parser("read", help="print document content")
    read.add_argument("doc_id")
    read.set_defaults(handler=_read)

    add = commands.add_parser("add", help="create a local document")
    add.add_argument("path", help="path relative to --root")
    add.add_argument("--content-file", type=Path, required=True)
    add.set_defaults(handler=_add)

    update = commands.add_parser("update", help="replace a local document")
    update.add_argument("doc_id")
    update.add_argument("--content-file", type=Path, required=True)
    update.set_defaults(handler=_update)

    delete = commands.add_parser("delete", help="explicitly delete a local document")
    delete.add_argument("doc_id")
    delete.add_argument("--keep-file", action="store_true")
    delete.set_defaults(handler=_delete)

    llm_test = commands.add_parser("llm-test", help="test the configured OpenAI-compatible model API")
    llm_test.set_defaults(handler=_llm_test)

    claims = commands.add_parser("claims", help="extract, inspect, and query factual claims")
    claim_commands = claims.add_subparsers(dest="claims_command", required=True)
    extract = claim_commands.add_parser("extract", help="extract claims for the current document version")
    extract.add_argument("doc_id")
    extract.set_defaults(handler=_claims_extract)
    extract_all = claim_commands.add_parser("extract-all", help="extract claims from a bounded number of active documents")
    extract_all.add_argument("--limit", type=int, default=10)
    extract_all.set_defaults(handler=_claims_extract_all)
    claim_list = claim_commands.add_parser("list", help="list extracted claims")
    claim_list.add_argument("--doc-id")
    claim_list.add_argument("--lifecycle-status", choices=("active", "historical", "superseded", "retracted"))
    claim_list.add_argument("--verification-status", choices=("verified", "unverified", "contested"))
    claim_list.add_argument("--limit", type=int, default=100)
    claim_list.set_defaults(handler=_claims_list)
    query = claim_commands.add_parser("query", help="filter and rank ledger claims locally")
    query.add_argument("text")
    query.add_argument("--intent", choices=("current", "historical", "compare", "conflict"), default="current")
    query.add_argument("--as-of", type=date.fromisoformat)
    query.add_argument("--market")
    query.add_argument("--platform")
    query.add_argument("--objective")
    query.add_argument("--half-life-days", type=int, default=365)
    query.add_argument("--limit", type=int, default=10)
    query.set_defaults(handler=_claims_query)

    reviews = commands.add_parser("review", help="inspect and resolve maintenance review tasks")
    review_commands = reviews.add_subparsers(dest="review_command", required=True)
    review_list = review_commands.add_parser("list", help="list pending tasks with source evidence")
    review_list.add_argument("--limit", type=int, default=100)
    review_list.set_defaults(handler=_review_list)
    review_enqueue = review_commands.add_parser("enqueue", help="send a claim to manual verification")
    review_enqueue.add_argument("claim_id")
    review_enqueue.add_argument("--reason", default="manual review requested")
    review_enqueue.set_defaults(handler=_review_enqueue)
    review_decide = review_commands.add_parser("decide", help="resolve a pending review task")
    review_decide.add_argument("task_id")
    review_decide.add_argument("--decision", required=True, choices=("verify", "reject", "confirm", "dismiss"))
    review_decide.set_defaults(handler=_review_decide)

    expire = commands.add_parser("expire", help="mark claims past valid_to as historical")
    expire.add_argument("--as-of", type=date.fromisoformat)
    expire.set_defaults(handler=_expire)

    migration = commands.add_parser("migrate-sqlite", help="copy an SQLite catalog into an empty PostgreSQL database")
    migration.add_argument("--source", type=Path, required=True, help="source SQLite database file")
    migration.set_defaults(handler=_migrate_sqlite)

    acceptance = commands.add_parser("acceptance-demo", help="run deterministic maintenance acceptance scenarios")
    acceptance.set_defaults(handler=_acceptance_demo)

    process = commands.add_parser(
        "process", aliases=("ingest", "sync"),
        help="scan changed documents, maintain claims, and plan knowledge-base operations",
    )
    process.add_argument("--kb-project", default=None)
    process.add_argument("--kb-collection", default=None)
    process.add_argument("--tos-bucket", default=None)
    process.add_argument("--tos-prefix", default=None)
    process.set_defaults(handler=_process)
    return parser


def _scan(args: argparse.Namespace) -> int:
    report = _catalog(args).reconcile()
    print(json.dumps({
        "added": len(report.added),
        "modified": len(report.modified),
        "unchanged": len(report.unchanged),
        "missing": len(report.missing),
    }, ensure_ascii=False, indent=2))
    return 0


def _import_directory(args: argparse.Namespace) -> int:
    report = _catalog(args).import_directory()
    print(json.dumps({"added": len(report.added), "modified": len(report.modified),
                      "unchanged": len(report.unchanged)}, ensure_ascii=False))
    return 0


def _list(args: argparse.Namespace) -> int:
    for record in _catalog(args).list(lifecycle=args.lifecycle, label=args.label):
        print(_record_json(record))
    return 0


def _get(args: argparse.Namespace) -> int:
    print(_record_json(_catalog(args).get(args.doc_id)))
    return 0


def _read(args: argparse.Namespace) -> int:
    sys.stdout.write(_catalog(args).read(args.doc_id))
    return 0


def _add(args: argparse.Namespace) -> int:
    content = args.content_file.read_text(encoding="utf-8")
    print(_record_json(_catalog(args).create(args.path, content)))
    return 0


def _update(args: argparse.Namespace) -> int:
    content = args.content_file.read_text(encoding="utf-8")
    print(_record_json(_catalog(args).update(args.doc_id, content)))
    return 0


def _delete(args: argparse.Namespace) -> int:
    catalog = _catalog(args)
    deleted = catalog.delete(args.doc_id, remove_file=not args.keep_file)
    operation = KnowledgeBaseOperationPlanner().plan_delete(deleted)
    print(json.dumps({
        "local_document": deleted.__dict__,
        "knowledge_base_operation": operation.as_dict(),
    }, ensure_ascii=False, indent=2))
    return 0


def _maintenance_store(args: argparse.Namespace) -> MaintenanceStore:
    catalog = _catalog(args)
    return MaintenanceStore(catalog.database)


def _llm_test(args: argparse.Namespace) -> int:
    client = OpenAICompatibleClient.from_environment(args.env_file)
    print(json.dumps({"ok": True, "model": client.settings.model,
                      "response": client.test_connection()}, ensure_ascii=False, indent=2))
    return 0


def _claims_extract(args: argparse.Namespace) -> int:
    catalog = _catalog(args)
    store = MaintenanceStore(catalog.database)
    agent = OpenAICompatibleClient.from_environment(args.env_file)
    result = MaintenancePipeline(catalog, store, agent).extract_document(args.doc_id)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _claims_extract_all(args: argparse.Namespace) -> int:
    if args.limit < 1:
        raise ValueError("--limit must be positive")
    catalog = _catalog(args)
    store = MaintenanceStore(catalog.database)
    agent = OpenAICompatibleClient.from_environment(args.env_file)
    pipeline = MaintenancePipeline(catalog, store, agent)
    results = [
        pipeline.extract_document(record.doc_id)
        for record in catalog.list(lifecycle="active")[:args.limit]
    ]
    print(json.dumps({
        "processed": len(results),
        "created_claims": sum(result["created"] for result in results),
        "pending_reviews": sum(result["pending_reviews"] for result in results),
        "documents": results,
    }, ensure_ascii=False, indent=2))
    return 0


def _claims_list(args: argparse.Namespace) -> int:
    store = _maintenance_store(args)
    claims = store.list_claims(
        doc_id=args.doc_id,
        lifecycle_status=args.lifecycle_status,
        verification_status=args.verification_status,
        limit=args.limit,
    )
    print(json.dumps([claim.__dict__ for claim in claims], ensure_ascii=False, indent=2))
    return 0


def _claims_query(args: argparse.Namespace) -> int:
    store = _maintenance_store(args)
    ranked = store.rank_claims(
        args.text,
        intent=args.intent,
        as_of=args.as_of,
        market=args.market,
        platform=args.platform,
        objective=args.objective,
        half_life_days=args.half_life_days,
        limit=args.limit,
    )
    print(json.dumps([ranked_claim_json(item, store) for item in ranked], ensure_ascii=False, indent=2))
    return 0


def _review_list(args: argparse.Namespace) -> int:
    store = _maintenance_store(args)
    print(json.dumps(store.pending_review_details(limit=args.limit), ensure_ascii=False, indent=2))
    return 0


def _review_enqueue(args: argparse.Namespace) -> int:
    task = _maintenance_store(args).enqueue_claim_review(args.claim_id, args.reason)
    print(json.dumps(task.__dict__, ensure_ascii=False, indent=2))
    return 0


def _review_decide(args: argparse.Namespace) -> int:
    catalog = _catalog(args)
    store = MaintenanceStore(catalog.database)
    task = store.decide_review(args.task_id, args.decision)
    claim_ids = {task.claim_id}
    if task.other_claim_id:
        claim_ids.add(task.other_claim_id)
    refresh_document_labels(catalog, store, store.document_ids_for_claims(claim_ids))
    print(json.dumps(task.__dict__, ensure_ascii=False, indent=2))
    return 0


def _expire(args: argparse.Namespace) -> int:
    store = _maintenance_store(args)
    print(json.dumps({"as_of": (args.as_of or date.today()).isoformat(),
                      "expired_claims": store.expire_claims(args.as_of)}, ensure_ascii=False, indent=2))
    return 0


def _migrate_sqlite(args: argparse.Namespace) -> int:
    catalog = _catalog(args)
    if catalog.database.dialect != "postgresql":
        raise ValueError("set RAG_DATABASE_URL or pass --db with a PostgreSQL URL as the migration target")
    counts = migrate_sqlite(args.source, catalog.database, args.root)
    print(json.dumps({"migrated": counts, "total_rows": sum(counts.values())}, ensure_ascii=False, indent=2))
    return 0


def _acceptance_demo(args: argparse.Namespace) -> int:
    root, results = run_acceptance(args.db)
    print(format_report(root, results))
    return 0 if all(result.passed for result in results) else 1


def _process(args: argparse.Namespace) -> int:
    catalog = _catalog(args)
    store = MaintenanceStore(catalog.database)
    agent = OpenAICompatibleClient.from_environment(args.env_file)
    defaults = KnowledgeBaseConfig()
    config = KnowledgeBaseConfig(
        project=args.kb_project or defaults.project,
        collection=args.kb_collection or defaults.collection,
        endpoint=defaults.endpoint,
        tos_bucket=args.tos_bucket or defaults.tos_bucket,
        tos_prefix=args.tos_prefix or defaults.tos_prefix,
        api_key_env=defaults.api_key_env,
    )
    report = process_changed_documents(
        catalog,
        store,
        agent,
        KnowledgeBaseOperationPlanner(config),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        load_env_file(args.env_file)
        return args.handler(args)
    except (DocumentNotFoundError, FileNotFoundError, ModelConfigurationError,
            ModelRequestError, KeyError, ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
