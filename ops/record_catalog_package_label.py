"""Record an operator's reading of a previously verified catalog photo."""
import argparse
import hashlib
import json
from pathlib import Path

from grocery.deep_catalog import CatalogSnapshots


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('snapshot')
    parser.add_argument('sku')
    parser.add_argument('photo', type=Path, help='Original bytes of the inspected gallery photo')
    parser.add_argument('reading', type=Path,
                        help='JSON transcription of name, package_amount, package_unit, gtin and optional nutrition')
    parser.add_argument('--variant-conflict', action='store_true',
                        help='Record a contradiction using attribute, catalog_value and photo_value instead')
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error('snapshot database missing')
    try:
        reading = json.loads(args.reading.read_text())
        with args.photo.open('rb') as image:
            digest = hashlib.file_digest(image, 'sha256').hexdigest()
        CatalogSnapshots(args.database,read_only=True).context(args.snapshot)
        snapshots = CatalogSnapshots(args.database)
        record = snapshots.record_photo_variant_conflict if args.variant_conflict else snapshots.record_package_label
        stored = record(args.snapshot,args.sku,digest,**reading)
    except (OSError,ValueError,TypeError) as error:
        parser.error(str(error))
    print(json.dumps({'snapshot_id':args.snapshot,'sku':args.sku,'inserted':stored}))


if __name__ == '__main__':
    main()
