"""Parse a real Word directory without importing, publishing, or altering files."""

import argparse
import hashlib
import json
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from web.knowledge_input import knowledge_text
from web.word_conversion import word_format


def check_source(source):
    raw = source.read_bytes()
    row = {"file": str(source), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    timer = time.monotonic()
    try:
        row["format"] = word_format(raw)
        text = knowledge_text(source.name, raw)
        row.update(status="passed", characters=len(text), markdown_sha256=hashlib.sha256(text.encode()).hexdigest())
    except Exception as exc:
        row.update(status="failed", error=str(exc))
    row["source_unchanged"] = hashlib.sha256(source.read_bytes()).hexdigest() == row["sha256"]
    if not row["source_unchanged"]:
        row.update(status="failed", error="Source changed during validation")
    row["seconds"] = round(time.monotonic() - timer, 3)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=range(1, 17), default=1,
                        help="Independent validation processes; each converter remains serial")
    parser.add_argument("--resume", action="store_true", help="Reuse passed rows only if the source hash still matches")
    args = parser.parse_args()
    files = sorted(p for p in args.source.iterdir() if p.suffix.lower() in {".doc", ".docx"} and p.is_file())
    counts = Counter()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    if args.resume and args.report.exists():
        passed = {row["file"]: row for line in args.report.read_text(encoding="utf-8").splitlines()
                  if (row := json.loads(line))["status"] == "passed"}
        remaining = []
        for source in files:
            row = passed.get(str(source))
            if row and hashlib.sha256(source.read_bytes()).hexdigest() == row["sha256"]:
                counts["passed"] += 1
                counts[f"{source.suffix}:{row['format']}"] += 1
            else:
                remaining.append(source)
        files = remaining
    started = time.monotonic()
    with args.report.open("a" if args.resume else "x", encoding="utf-8") as report, ProcessPoolExecutor(max_workers=args.workers) as pool:
        for index, row in enumerate(pool.map(check_source, files), 1):
            counts[row["status"]] += 1
            counts[f"{Path(row['file']).suffix}:{row.get('format', 'unknown')}"] += 1
            report.write(json.dumps(row, ensure_ascii=False) + "\n")
            report.flush()
            if index % 20 == 0 or row["status"] != "passed" or index == len(files):
                print(json.dumps({"processed": index, "total": len(files), "counts": dict(counts),
                                  "seconds": round(time.monotonic() - started, 1)}), flush=True)
    return bool(counts["failed"])


if __name__ == "__main__":
    raise SystemExit(main())
