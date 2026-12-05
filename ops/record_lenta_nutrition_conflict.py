"""Record a reviewed nutrition observation for an exact Lenta product."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3

from grocery.lenta_nutrition import LentaNutritionEvidence


def category_targets(runtime, store_id, category):
    from grocery.catalog_progress import CatalogProgress
    from grocery.lenta import PICKUP_CHANNEL
    from grocery.lenta_catalog import SCOPE
    from grocery.lenta_category_fields import photo_targets

    if not (runtime/'catalog-progress.sqlite3').is_file():
        raise ValueError('Хранилище адресных разделов «Ленты» не найдено.')
    row = CatalogProgress(runtime).saved_pass('lenta',store_id,PICKUP_CHANNEL,f'раздел {category}',str(category))
    if (not row or row.get('scope') != SCOPE or not row.get('complete')
            or row.get('published_category',{}).get('head_verified') is not True):
        raise ValueError('Нужен проверенный адресный раздел «Ленты».')
    return {target.id:target for target in photo_targets(row).values()}


def category_reading(args):
    category = args.public_category if args.public_category is not None else args.manufacturer_category
    target = category_targets(args.runtime,args.store_id,category).get(args.sku)
    if target is None:
        raise ValueError('Раздел не подтверждает точный вариант артикула.')
    reading = json.loads(args.reading.read_text())
    ledger = LentaNutritionEvidence(args.runtime)
    record = ledger.record_public_card if args.public_category is not None else ledger.record_manufacturer_card
    return record(target,reading)


def public_category_batch(args):
    targets = category_targets(args.runtime,args.store_id,args.public_category_batch)
    readings = json.loads(args.reading.read_text())
    if not isinstance(readings,list) or not readings:
        raise ValueError('Укажите непустой список опубликованных карточек в JSON.')
    cards = []
    for number,reading in enumerate(readings,1):
        sku = reading.get('sku') if isinstance(reading,dict) else None
        if not isinstance(sku,str) or sku not in targets:
            raise ValueError(f'Строка {number}. Раздел не подтверждает точный вариант артикула {sku!r}.')
        cards.append((targets[sku],reading))
    results = LentaNutritionEvidence(args.runtime).record_public_cards(cards)
    return {'store_id':args.store_id,'category_id':args.public_category_batch,
            'received':len(results),'inserted':sum(row['inserted'] for row in results),'items':results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime',type=Path,help='Existing runtime with Lenta photo proofs')
    parser.add_argument('store_id')
    parser.add_argument('sku',nargs='?',help='SKU for single-card modes')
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
    modes.add_argument('--public-category-batch',type=int,metavar='ID',
                       help='Import a JSON array with SKU and public nutrition for this completed pickup category')
    modes.add_argument('--manufacturer-category',type=int,metavar='ID',
                       help='Use a reviewed manufacturer reading anchored to the exact packaging photo')
    args = parser.parse_args()
    if args.public_category_batch is not None:
        if args.sku or args.photo:
            parser.error('Для пакета укажите филиал и JSON с артикулами внутри файла.')
        try:
            result = public_category_batch(args)
        except (OSError,ValueError,TypeError,KeyError,OverflowError,sqlite3.Error) as error:
            parser.error(str(error))
        print(json.dumps(result,ensure_ascii=False))
        return
    if not args.sku:
        parser.error('Для проверки одной карточки укажите её артикул.')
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
