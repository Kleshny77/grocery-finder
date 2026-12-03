"""Local, bounded metadata read. Example: python inspect-perekrestok-catalog.py --store 998.

Uses --runtime or this checkout's private .runtime and the anonymous worker.
With --category, reads the product feed for one official category.
With --product and --expected-name, diagnoses one exact PLU detail without
normalizing unknown nutrition fields or reading prices.
With --labels-from, reads up to two exact PLUs from a verified category window.
Pass the previous output using --labels-resume to continue the same window.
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
            category_summary=args.summary, product_id=args.product, expected_name=args.expected_name,
            labels_from=args.labels_from, labels_previous=args.labels_resume)
    finally:
        await transport.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Дерево, категория или точная карточка выбранного Перекрёстка.")
    parser.add_argument("--store", required=True, help="Один ID филиала из нативного локатора, например 998.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--category", help="Числовой ID категории из официальной навигации.")
    mode.add_argument("--product", help="Один числовой PLU для диагностики точной карточки.")
    mode.add_argument("--labels-from", type=Path, help="Адресный отчёт категории для чтения этикеток.")
    parser.add_argument("--labels-resume", type=Path, help="Предыдущий отчёт этикеток для того же окна категории.")
    parser.add_argument("--expected-name", help="Точное название с упаковкой из адресной товарной выдачи.")
    category_mode = parser.add_mutually_exclusive_group()
    category_mode.add_argument("--resume", type=Path, help="Предыдущий отчёт JSON по тому же магазину и категории.")
    category_mode.add_argument("--summary", action="store_true", help="Отдельный ответ с витриной и счётчиками категории.")
    parser.add_argument("--runtime", type=Path, default=Path(__file__).resolve().parent / ".runtime",
                        help="Обычный runtime сервиса: общие lock/cooldown и сохранённая сессия; без копирования.")
    parser.add_argument("--budget-seconds", type=int, default=55, choices=range(10, 61), metavar="10..60")
    parser.add_argument("--max-requests", type=int, default=6, choices=range(1, 7), metavar="1..6")
    args = parser.parse_args()
    args.previous = None
    if args.product is not None:
        if args.category is not None or args.resume is not None or args.summary or args.expected_name is None:
            parser.error("--product требует --expected-name и отдельный запуск без категории.")
    elif args.expected_name is not None:
        parser.error("--expected-name требует --product")
    if args.summary and args.category is None:
        parser.error("--summary требует --category")
    if args.resume is not None and args.category is None:
        parser.error("--resume требует --category")
    if args.labels_resume is not None and args.labels_from is None:
        parser.error("--labels-resume требует --labels-from")
    for field in ("resume", "labels_from", "labels_resume"):
        path = getattr(args, field)
        if path is None:
            continue
        try:
            report = json.loads(path.read_text())
        except (OSError, ValueError):
            parser.error(f"--{field.replace('_', '-')} требует читаемый JSON.")
        if not isinstance(report, dict):
            parser.error(f"--{field.replace('_', '-')} требует объект JSON.")
        setattr(args, "previous" if field == "resume" else field, report)
    print(json.dumps(asyncio.run(run(args)), ensure_ascii=False, indent=2))
