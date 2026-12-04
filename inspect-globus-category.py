"""Inspect one public Globus category under a verified guest store selection."""
import argparse
import asyncio
import json
from pathlib import Path
import tempfile

from grocery.globus_catalog import MAX_REQUESTS, inspect_category
from grocery.transport import Transport


async def run(args, previous):
    with tempfile.TemporaryDirectory(prefix="grocery-globus-category-") as directory:
        transport = Transport(Path(directory))
        try:
            return await inspect_category(transport, args.store, args.category,
                                          max_requests=args.max_requests, previous=previous)
        finally:
            await transport.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Проверить опубликованную категорию конкретного «Глобуса».")
    parser.add_argument("--store", required=True, help="Один код из справочника «Глобуса».")
    parser.add_argument("--category", required=True, help="Путь официальной категории от /catalog/.")
    parser.add_argument("--resume", type=Path, help="Предыдущий отчёт JSON по тому же магазину и категории.")
    parser.add_argument("--max-requests", type=int, default=MAX_REQUESTS, choices=range(6, MAX_REQUESTS + 1))
    args = parser.parse_args()
    try:
        previous = json.loads(args.resume.read_text()) if args.resume is not None else None
        report = asyncio.run(run(args, previous))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
