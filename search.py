#!/usr/bin/env python3
"""Local CLI used by agents when MCP tools have not refreshed yet."""
import argparse
import json

import httpx

from grocery.proxy import BASE, ensure_server
from grocery.zones import location_for

p = argparse.ArgumentParser()
p.add_argument("query")
p.add_argument("--mode", choices=["price", "nutrition", "balanced"], default="balanced")
p.add_argument("--pyaterochka-store", help="SAP code from a previous search, or nearby")
p.add_argument("--dixy-store-id", help="Official Dixy branch ID within the radius; include dixy in --sources")
p.add_argument("--sources", help="Comma-separated source IDs")
p.add_argument("--limit", type=int, default=10)
p.add_argument("--radius", type=int, default=None, help="Override selected zone radius")
p.add_argument("--zone", choices=['home','pokra'], default='home')
p.add_argument("--refresh", action="store_true", default=True, help="Fetch current prices (default)")
p.add_argument("--cached", action="store_true", help="Explicitly allow results cached for up to 10 minutes")
p.add_argument("--exploratory", action="store_true", help="Allow unverified candidates in winner selection")
p.add_argument("--full", action="store_true", help="Include all result groups instead of compact summary")
p.add_argument('--budget-seconds', type=int, default=180)
p.add_argument('--max-requests', type=int, default=300)
args = p.parse_args()
sources = args.sources.split(",") if args.sources else None
if args.dixy_store_id is not None and (args.pyaterochka_store or 'dixy' not in (sources or [])):
    p.error('--dixy-store-id requires dixy in --sources and cannot be combined with --pyaterochka-store')
ensure_server()
payload = {"query": args.query, "mode": args.mode, "limit": args.limit, "location": location_for(args.zone, args.radius).model_dump(),
           "pyaterochka_store": args.pyaterochka_store, "sources": sources, "refresh": not args.cached,
           "verified_only": not args.exploratory, 'budget_seconds': args.budget_seconds, 'max_requests': args.max_requests}
if args.dixy_store_id is not None:
    payload['dixy_store_id'] = args.dixy_store_id
r = httpx.post(BASE + "/api/search-jobs/start", json=payload, timeout=25)
r.raise_for_status()
d = r.json()
while d.get('status') == 'running':
    r = httpx.get(BASE + '/api/search-jobs/' + d['job_id'], params={'wait_seconds':20}, timeout=25)
    r.raise_for_status()
    d = r.json()
if not args.full and not d.get('status'):
    d = {k: d[k] for k in ["search_id", "pyaterochka_branches", "pyaterochka_same_products", "coverage_summary", "browser_tasks", "query", "generated_at", "freshness", "preferred_group", "winners", "group_counts", "sources", "comparison_scope", "delivery_note", "nutrition_note"] if k in d}
print(json.dumps(d, ensure_ascii=False, indent=2))
