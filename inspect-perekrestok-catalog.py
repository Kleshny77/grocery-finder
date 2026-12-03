"""Local, bounded metadata read. Example: python inspect-perekrestok-catalog.py --store 998.

Uses --runtime or this checkout's private .runtime; no visible browser, paid
generation, prices, cart or checkout. Run only when a live source check is wanted.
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
                                     max_requests=args.max_requests)
    finally:
        await transport.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Один GET /catalog для выбранного Перекрёстка; общий ответ не считается деревом филиала.")
    parser.add_argument("--store", required=True, help="Один ID филиала из нативного локатора, например 998.")
    parser.add_argument("--runtime", type=Path, default=Path(__file__).resolve().parent / ".runtime",
                        help="Обычный runtime сервиса: общие lock/cooldown и сохранённая сессия; без копирования.")
    parser.add_argument("--budget-seconds", type=int, default=55, choices=range(10, 61), metavar="10..60")
    parser.add_argument("--max-requests", type=int, default=6, choices=range(1, 7), metavar="1..6")
    print(json.dumps(asyncio.run(run(parser.parse_args())), ensure_ascii=False, indent=2))
