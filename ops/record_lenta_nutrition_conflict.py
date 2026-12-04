"""Record an operator's comparison with a verified Lenta gallery photo."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3

from grocery.lenta_nutrition import LentaNutritionEvidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('runtime',type=Path,help='Existing runtime with Lenta photo proofs')
    parser.add_argument('store_id')
    parser.add_argument('sku')
    parser.add_argument('photo',type=Path,help='Original bytes of the inspected gallery photo')
    parser.add_argument('reading',type=Path,help='JSON with photo_url, pictured and published readings')
    parser.add_argument('--agreement',action='store_true',help='Require all four nutrients to agree on the same basis')
    args = parser.parse_args()
    if not (args.runtime/'lenta-photos.sqlite3').is_file():
        parser.error('Хранилище фото «Ленты» не найдено.')
    try:
        reading = json.loads(args.reading.read_text())
        with args.photo.open('rb') as image:
            digest = hashlib.file_digest(image,'sha256').hexdigest()
        evidence = LentaNutritionEvidence(args.runtime)
        record = evidence.record_agreement if args.agreement else evidence.record
        result = record(args.store_id,args.sku,reading['photo_url'],digest,reading['pictured'],reading['published'])
    except (OSError,ValueError,TypeError,KeyError,OverflowError,sqlite3.Error) as error:
        parser.error(str(error))
    print(json.dumps({'store_id':args.store_id,'sku':args.sku,**result},ensure_ascii=False))


if __name__ == '__main__':
    main()
