#!/usr/bin/env python3
"""Print a fresh first-party Avokado address audit for the known cohort."""
import asyncio
import json
from pathlib import Path
import sys

import httpx

from grocery.avokado_directory import inspect_avokado_directory


async def run():
    config = Path(__file__).with_name('grocery') / 'retail-promotions-stores.json'
    rows = json.loads(config.read_text())['avokado']['stores']
    targets = [{'id':row['id'],'address':row['address']} for row in rows if row.get('shop_uuid')]
    async with httpx.AsyncClient(timeout=15,follow_redirects=False) as client:
        return await inspect_avokado_directory(client,targets)


if __name__ == '__main__':
    try:
        print(json.dumps(asyncio.run(run()),ensure_ascii=False,indent=2))
    except httpx.HTTPStatusError as error:
        print(f'Справочник «Авокадо» ответил HTTP {error.response.status_code}.',file=sys.stderr)
        raise SystemExit(1) from None
    except (httpx.RequestError,ValueError):
        print('Не удалось подтвердить ответ официального справочника «Авокадо».',file=sys.stderr)
        raise SystemExit(1) from None
