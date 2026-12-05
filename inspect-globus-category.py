"""Inspect one public Globus category under a verified guest store selection."""
import argparse
import asyncio
import json
from pathlib import Path
import sqlite3
import tempfile

from grocery.globus_catalog import MAX_REQUESTS, inspect_category, inspect_navigation
from grocery.globus_nutrition import LABEL_REQUEST_LIMIT, inspect_labels
from grocery.transport import Transport


async def run(args, previous, seed):
    with tempfile.TemporaryDirectory(prefix="grocery-globus-category-") as directory:
        transport = Transport(Path(directory))
        try:
            if args.navigation:
                return await inspect_navigation(transport, args.store)
            if seed is not None:
                report = await inspect_labels(transport, args.store, args.category, seed=seed, previous=previous,
                                              max_requests=args.max_requests)
                if args.publish_labels_to is not None:
                    from grocery.globus_label_store import GlobusLabels
                    try:
                        report["label_records_written"] = GlobusLabels(args.publish_labels_to).publish(report.get("attempts", []))
                    except (OSError, sqlite3.Error):
                        report["label_publish_error"] = "label_store_write_failed"
                return report
            return await inspect_category(transport, args.store, args.category,
                                          max_requests=args.max_requests, previous=previous)
        finally:
            await transport.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Проверить навигацию или категорию конкретного «Глобуса».")
    parser.add_argument("--store", required=True, help="Один код из справочника «Глобуса».")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--category", help="Путь официальной категории от /catalog/.")
    scope.add_argument("--navigation", action="store_true", help="Меню категорий выбранного магазина, до 6 запросов.")
    parser.add_argument("--resume", type=Path, help="Предыдущий отчёт JSON того же прохода.")
    parser.add_argument("--labels-from", type=Path, help="Отчёт категории для чтения КБЖУ точных SKU.")
    parser.add_argument("--publish-labels-to", type=Path, help="Существующая папка runtime для сохранения этикеток.")
    parser.add_argument("--max-requests", type=int, default=MAX_REQUESTS, choices=range(6, LABEL_REQUEST_LIMIT + 1))
    args = parser.parse_args()
    if args.navigation and any((args.resume, args.labels_from, args.publish_labels_to)):
        parser.error("--navigation выполняется без --resume, --labels-from и --publish-labels-to")
    try:
        previous = json.loads(args.resume.read_text()) if args.resume is not None else None
        seed = json.loads(args.labels_from.read_text()) if args.labels_from is not None else None
        if args.labels_from is not None and not isinstance(seed, dict):
            parser.error("--labels-from требует объект JSON")
        if seed is None and args.max_requests > MAX_REQUESTS:
            parser.error("Для лимита больше 8 запросов передайте --labels-from")
        if args.publish_labels_to is not None and (seed is None or not args.publish_labels_to.is_dir()):
            parser.error("--publish-labels-to требует --labels-from и существующую папку runtime")
        report = asyncio.run(run(args, previous, seed))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
