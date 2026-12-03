"""Local, bounded metadata read. Example: python inspect-perekrestok-catalog.py --store 998.

Uses --runtime or this checkout's private .runtime and the anonymous worker.
With --category, reads the product feed for one official category.
"""
import argparse
import asyncio
import json
from pathlib import Path

from grocery.perekrestok_catalog import inspect_catalog
from grocery.transport import Transport


async def run(args):
    transport = Transport(args.runtime.expanduser().resolve())
    try:
        return await inspect_catalog(transport, args.store, budget_seconds=args.budget_seconds,
            max_requests=args.max_requests, category_id=args.category, previous=args.previous,
            category_summary=args.summary)
    finally:
        await transport.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Дерево или товарная выдача одной категории выбранного Перекрёстка.")
    parser.add_argument("--store", required=True, help="Один ID филиала из нативного локатора, например 998.")
    parser.add_argument("--category", help="Числовой ID категории из официальной навигации.")
    category_mode = parser.add_mutually_exclusive_group()
    category_mode.add_argument("--resume", type=Path, help="Предыдущий отчёт JSON по тому же магазину и категории.")
    category_mode.add_argument("--summary", action="store_true", help="Отдельный ответ с витриной и счётчиками категории.")
    parser.add_argument("--runtime", type=Path, default=Path(__file__).resolve().parent / ".runtime",
                        help="Обычный runtime сервиса: общие lock/cooldown и сохранённая сессия; без копирования.")
    parser.add_argument("--budget-seconds", type=int, default=55, choices=range(10, 61), metavar="10..60")
    parser.add_argument("--max-requests", type=int, default=6, choices=range(1, 7), metavar="1..6")
    args = parser.parse_args()
    args.previous = None
    if args.summary and args.category is None:
        parser.error("--summary требует --category")
    if args.resume is not None:
        if args.category is None:
            parser.error("--resume требует --category")
        try:
            args.previous = json.loads(args.resume.read_text())
        except (OSError, ValueError):
            parser.error("Предыдущий отчёт категории должен быть читаемым JSON.")
        if not isinstance(args.previous, dict):
            parser.error("Предыдущий отчёт категории должен быть объектом JSON.")
    print(json.dumps(asyncio.run(run(args)), ensure_ascii=False, indent=2))
