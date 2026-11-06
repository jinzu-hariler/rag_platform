from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .catalog import DocumentNotFoundError, LocalDocumentCatalog


def _catalog(args: argparse.Namespace) -> LocalDocumentCatalog:
    return LocalDocumentCatalog(args.root, args.db)


def _record_json(record: object) -> str:
    return json.dumps(record.__dict__, ensure_ascii=False, indent=2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Maintain local RAG source documents")
    parser.add_argument("--root", type=Path, required=True, help="local document directory")
    parser.add_argument("--db", type=Path, help="SQLite catalog path")
    commands = parser.add_subparsers(dest="command", required=True)

    scan = commands.add_parser("scan", help="reconcile files and update the catalog")
    scan.set_defaults(handler=_scan)

    listing = commands.add_parser("list", help="list catalog entries")
    listing.add_argument("--lifecycle", choices=("active", "missing", "deleted"))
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


def _list(args: argparse.Namespace) -> int:
    for record in _catalog(args).list(lifecycle=args.lifecycle):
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
    print(_record_json(_catalog(args).delete(args.doc_id, remove_file=not args.keep_file)))
    return 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.handler(args)
    except (DocumentNotFoundError, FileNotFoundError, ValueError, OSError) as exc:
        parser.error(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
