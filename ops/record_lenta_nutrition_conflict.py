"""Record a reviewed nutrition observation for an exact Lenta product."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3

from grocery.lenta_nutrition import LentaNutritionEvidence


def category_reading(args):
    from grocery.catalog_progress import CatalogProgress
    from grocery.lenta import PICKUP_CHANNEL
    from grocery.lenta_catalog import SCOPE
    from grocery.lenta_category_fields import photo_targets

    if not (args.runtime/'catalog-progress.sqlite3').is_file():
        raise ValueError('Хранилище адресных разделов «Ленты» не найдено.')
    category = args.public_category if args.public_category is not None else args.manufacturer_category
    row = CatalogProgress(args.runtime).saved_pass(
        'lenta', args.store_id, PICKUP_CHANNEL, f'раздел {category}', str(category))
    if (not row or row.get('scope') != SCOPE or not row.get('complete')
            or row.get('published_category',{}).get('head_verified') is not True):
        raise ValueError('Нужен проверенный адресный раздел «Ленты».')
    target = next((target for target in photo_targets(row).values() if target.id == args.sku),None)
    if target is None:
        raise ValueError('Раздел не подтверждает точный вариант артикула.')
    reading = json.loads(args.reading.read_text())
    ledger = LentaNutritionEvidence(args.runtime)
    record = ledger.record_public_card if args.public_category is not None else ledger.record_manufacturer_card
    return record(target,reading)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime',type=Path,help='Existing runtime with Lenta photo proofs')
    parser.add_argument('store_id')
    parser.add_argument('sku')
    parser.add_argument('photo',type=Path,nargs='?',help='Original bytes of the inspected gallery photo')
    parser.add_argument('reading',type=Path,help='JSON with photo_url, pictured and published readings')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--agreement',action='store_true',help='Require all four nutrients to agree on the same basis')
    modes.add_argument('--published-agreement',action='store_true',
                       help='Require a gallery panel and matching retailer and manufacturer readings')
    modes.add_argument('--published-conflict',action='store_true',
                       help='Record a disagreement between a gallery panel and retailer or manufacturer readings')
    modes.add_argument('--public-category',type=int,metavar='ID',
                       help='Use a public product reading and match it to this completed pickup category')
    modes.add_argument('--manufacturer-category',type=int,metavar='ID',
                       help='Use a reviewed manufacturer reading anchored to the exact packaging photo')
    args = parser.parse_args()
    if args.public_category is not None or args.manufacturer_category is not None:
        if args.photo:
            parser.error('Для публичной карточки укажите JSON без файла фотографии.')
        try:
            result = category_reading(args)
        except (OSError,ValueError,TypeError,KeyError,OverflowError,sqlite3.Error) as error:
            parser.error(str(error))
        print(json.dumps({'store_id':args.store_id,**result},ensure_ascii=False))
        return
    if not args.photo or not (args.runtime/'lenta-photos.sqlite3').is_file():
        parser.error('Хранилище фото «Ленты» не найдено.')
    try:
        reading = json.loads(args.reading.read_text())
        with args.photo.open('rb') as image:
            digest = hashlib.file_digest(image,'sha256').hexdigest()
        evidence = LentaNutritionEvidence(args.runtime)
        observation = (args.store_id,args.sku,reading['photo_url'],digest,reading['pictured'],reading['published'])
        if args.published_agreement:
            result = evidence.record_published_agreement(*observation,reading['manufacturer'])
        elif args.published_conflict:
            result = evidence.record_published_conflict(*observation,reading['manufacturer'])
        else:
            record = evidence.record_agreement if args.agreement else evidence.record
            result = record(*observation)
    except (OSError,ValueError,TypeError,KeyError,OverflowError,sqlite3.Error) as error:
        parser.error(str(error))
    print(json.dumps({'store_id':args.store_id,'sku':args.sku,**result},ensure_ascii=False))


if __name__ == '__main__':
    main()
