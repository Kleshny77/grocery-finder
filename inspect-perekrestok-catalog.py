"""Local, bounded metadata read. Example: python inspect-perekrestok-catalog.py --store 998.

Uses --runtime or this checkout's private .runtime and the anonymous worker.
With --category, reads the product feed for one official category.
With --product and --expected-name, diagnoses one exact PLU detail without
normalizing unknown nutrition fields or reading prices.
With --labels-from, reads exact PLUs from a verified category window in groups.
Pass the previous output using --labels-resume to continue the same window.
With --verify-photos, check images from the same feed without opening the catalog.
With --publish-labels-to, persist verified labels in an explicit service runtime.
With --publish-photos-to, publish saved photo proofs without creating a transport.
"""
import argparse
import asyncio
import json
from pathlib import Path
import sqlite3

from grocery.perekrestok_catalog import CATALOG_INSPECTION_MAX_REQUESTS, LABEL_INSPECTION_MAX_REQUESTS, inspect_catalog
from grocery.perekrestok_labels import PerekrestokLabels
from grocery.transport import Transport


def photo_publication_error(args):
    if getattr(args, 'publish_photos_to', None) is None:
        return None
    if getattr(args, 'labels_from', None) is None or getattr(args, 'labels_resume', None) is None:
        return '--publish-photos-to требует --labels-from и --labels-resume.'
    if any(getattr(args, field, None) not in (None, False) for field in
           ('category', 'product', 'expected_name', 'resume', 'previous', 'summary',
            'verify_photos', 'publish_labels_to')):
        return '--publish-photos-to — отдельный запуск без чтения каталога, проверки фото и публикации этикеток.'
    return None


async def run(args):
    if destination := getattr(args, 'publish_photos_to', None):
        if error := photo_publication_error(args):
            raise ValueError(error)
        destination = Path(destination).expanduser().resolve()
        if not destination.is_dir():
            raise ValueError('--publish-photos-to требует существующую папку runtime')
        from grocery.perekrestok_photos import PerekrestokPhotos
        written = PerekrestokPhotos(destination).publish(args.labels_from, args.labels_resume, args.store)
        return {'source': 'perekrestok', 'store_id': args.store, 'photo_records_written': written}
    transport = Transport(args.runtime.expanduser().resolve())
    try:
        result = await inspect_catalog(transport, args.store, budget_seconds=args.budget_seconds,
            max_requests=args.max_requests, category_id=args.category, previous=args.previous,
            category_summary=args.summary, product_id=args.product, expected_name=args.expected_name,
            labels_from=args.labels_from, labels_previous=args.labels_resume, verify_photos=args.verify_photos)
    finally:
        await transport.close()
    if args.publish_labels_to is not None:
        attempts = result.get("attempts", []) if args.labels_from is not None else [result]
        try:
            result["label_records_written"] = PerekrestokLabels(args.publish_labels_to).publish(attempts)
        except (OSError, sqlite3.Error):
            result["label_publish_error"] = "label_store_write_failed"
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Дерево, категория или точная карточка выбранного Перекрёстка.")
    parser.add_argument("--store", required=True, help="Один ID филиала из нативного локатора, например 998.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--category", help="Числовой ID категории из официальной навигации.")
    mode.add_argument("--product", help="Один числовой PLU для диагностики точной карточки.")
    mode.add_argument("--labels-from", type=Path, help="Адресный отчёт категории для чтения этикеток.")
    parser.add_argument("--labels-resume", type=Path, help="Предыдущий отчёт этикеток для того же окна категории.")
    parser.add_argument("--verify-photos", action="store_true", help="Проверить изображения из отчёта --labels-from.")
    parser.add_argument("--publish-labels-to", type=Path,
                        help="Существующий runtime для сохранения проверенных этикеток обычного поиска.")
    parser.add_argument('--publish-photos-to', type=Path,
                        help='Сохранить проверенные фото из --labels-from и --labels-resume в существующий runtime. Без запросов в магазин.')
    parser.add_argument("--expected-name", help="Точное название с упаковкой из адресной товарной выдачи.")
    category_mode = parser.add_mutually_exclusive_group()
    category_mode.add_argument("--resume", type=Path, help="Предыдущий отчёт JSON по тому же магазину и категории.")
    category_mode.add_argument("--summary", action="store_true", help="Отдельный ответ с витриной и счётчиками категории.")
    parser.add_argument("--runtime", type=Path, default=Path(__file__).resolve().parent / ".runtime",
                        help="Обычный runtime сервиса: общие lock/cooldown и сохранённая сессия; без копирования.")
    parser.add_argument("--budget-seconds", type=int, default=55, choices=range(10, 61), metavar="10..60")
    parser.add_argument("--max-requests", type=int, default=CATALOG_INSPECTION_MAX_REQUESTS,
                        choices=range(1, LABEL_INSPECTION_MAX_REQUESTS + 1), metavar="1..16",
                        help="Для дерева и товаров максимум 6 запросов, для --labels-from максимум 16.")
    args = parser.parse_args()
    if error := photo_publication_error(args):
        parser.error(error)
    if args.publish_photos_to is not None:
        args.publish_photos_to = args.publish_photos_to.expanduser().resolve()
        if not args.publish_photos_to.is_dir():
            parser.error('--publish-photos-to требует существующую папку runtime')
    if args.labels_from is None and args.max_requests > CATALOG_INSPECTION_MAX_REQUESTS:
        parser.error("--max-requests больше 6 доступен только с --labels-from")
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
    if args.verify_photos and args.labels_from is None:
        parser.error("--verify-photos требует --labels-from")
    if args.publish_labels_to is not None:
        if args.labels_from is None and args.product is None:
            parser.error("--publish-labels-to требует --labels-from или --product")
        args.publish_labels_to = args.publish_labels_to.expanduser().resolve()
        if not args.publish_labels_to.is_dir():
            parser.error("--publish-labels-to требует существующую папку runtime")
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
    try:
        result = asyncio.run(run(args))
    except (OSError, sqlite3.Error, ValueError) as error:
        if args.publish_photos_to is None:
            raise
        parser.exit(1, f'Публикация фото не выполнена: {error}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
