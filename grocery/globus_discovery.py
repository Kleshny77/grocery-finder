"""Register one due native Globus menu inside explicitly configured local zones."""

import asyncio
import json
from math import isfinite
from pathlib import Path
import re
import time
from uuid import uuid4

import httpx

from .budget import Budget, BudgetExceeded, current_budget
from .catalog_queue import CURSOR_FAILURE_COOLDOWN
from .continuation import same_branch
from .globus_catalog import (category_http_error, directory_store_from_response,
                             inspect_navigation)
from .models import Location, SearchRequest, now
from .normalize import clean, distance
from .preferences import sales_scope_allowed, source_policy
from .providers import Globus, store_model
from .transport import NeedsLogin, NetworkBlocked


MENU_MAX_AGE = 24 * 3600
DISCOVERY_REQUESTS = 7
SCOPE = 'selected_store_navigation_discovery'
ACCESS_STOPS = {'http_forbidden', 'rate_limited', 'network_blocked', 'needs_login'}


def _configured_zones(runtime):
    """Never turn the clean-checkout sample locations into a discovery target."""
    try:
        data = json.loads((Path(runtime) / 'location.json').read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError
        zones = {}
        for name in ('home', 'pokra'):
            raw = data[name]
            if (not isinstance(raw, dict) or not isinstance(raw.get('address'), str)
                    or not clean(raw['address']) or type(raw.get('radius_m')) is not int
                    or any(type(raw.get(key)) not in (int, float) or not isfinite(raw[key])
                           for key in ('latitude', 'longitude'))):
                raise ValueError
            zones[name] = Location.model_validate({'source': 'local_configuration', **raw})
        return zones
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _scoped_stores(response, zones):
    if (not isinstance(response, dict) or response.get('errors')
            or not isinstance(response.get('data'), dict)
            or not isinstance(response['data'].get('stores'), list) or not response['data']['stores']):
        raise ValueError('globus_directory_unverified')
    scoped, seen = [], set()
    for row in response['data']['stores']:
        raw_id = row.get('id') if isinstance(row, dict) else None
        store_id = str(raw_id) if type(raw_id) in (int, str) else ''
        if not re.fullmatch(r'[1-9][0-9]{0,9}', store_id) or store_id in seen:
            raise ValueError('globus_directory_unverified')
        seen.add(store_id)
        position = row.get('location')
        if (not isinstance(position, dict)
                or any(type(position.get(key)) not in (int, float) or not isfinite(position[key])
                       for key in ('latitude', 'longitude'))):
            raise ValueError('globus_directory_unverified')
        directory = directory_store_from_response(response, store_id)
        if not directory.get('store_address') or any(
                directory.get(key) is None for key in ('store_latitude', 'store_longitude')):
            raise ValueError('globus_directory_unverified')
        matches = [(name, location, distance(location.latitude, location.longitude,
                     directory['store_latitude'], directory['store_longitude']))
                   for name, location in zones.items()]
        matches = [match for match in matches if match[2] <= match[1].radius_m]
        if matches:
            matches.sort(key=lambda match: (match[2], match[0]))
            scoped.append({'id': store_id, 'directory': directory, 'location': matches[0][1],
                           'distance_m': matches[0][2], 'matched_zones': sorted(match[0] for match in matches)})
    return scoped


def _fresh_stamp(value, clock):
    return (value if type(value) in (int, float) and isfinite(value)
            and 0 <= clock - value < MENU_MAX_AGE else None)


async def discover_globus_categories(engine, *, idle_only=False):
    """Read one directory and at most one menu, never product pages or checkout."""
    budget = Budget(DISCOVERY_REQUESTS, parent=current_budget.get())
    result = {'source': 'globus', 'scope': SCOPE, 'scoped_branch_count': 0,
              'remaining_due': 0, 'directory_checked': False}

    def finish(status, **extra):
        if ('store_id' in result and status.startswith('globus_')
                and status != 'globus_source_unavailable'):
            extra.setdefault('failure_scope', 'branch')
        return {**result, 'status': status, **extra,
                'request_budget': {'used': budget.used, 'limit': budget.limit}}

    info = next((entry for entry in getattr(engine, 'catalog', ()) if entry.get('id') == 'globus'), None)
    policy = source_policy('globus', info)
    if not policy['search_allowed'] or not policy['scheduled_discovery']:
        return finish('excluded_source')
    if not sales_scope_allowed('globus', 'direct'):
        return finish('excluded_channel')
    zones = _configured_zones(engine.transport.runtime)
    if zones is None:
        return finish('zones_not_configured')
    if idle_only and (engine.search_lock.busy or engine.search_lock.has_waiters):
        return finish('busy')
    token = current_budget.set(budget)
    try:
        async with engine.search_lock:
            from .background_maintenance import read_status

            queue = engine.catalog_queue
            maintenance = read_status(engine.transport.runtime)
            pause = max(queue.source_retry_after('globus'),
                        maintenance.get('source_paused_until', {}).get('globus', 0))
            if pause > time.time():
                return finish('backoff', retry_after=pause)
            if budget.remaining() < 1:
                return finish('request_budget')
            async with asyncio.timeout(40):
                response = await engine.transport.json(Globus.base + 'directories/stores',
                    headers={'X-App-Id': str(uuid4())}, follow_redirects=False)
                scoped = _scoped_stores(response, zones)
                clock = time.time()
                stamps = queue.globus_menu_timestamps()
                due = [branch for branch in scoped if _fresh_stamp(stamps.get(branch['id']), clock) is None]
                result.update(directory_checked=True, directory_observed_at=now(),
                              scoped_branch_count=len(scoped), remaining_due=len(due))
                if not scoped:
                    return finish('no_nearby_stores')
                if not due:
                    return finish('discovery_current', next_due_at=min(stamps[b['id']] + MENU_MAX_AGE for b in scoped))
                branch_pauses = maintenance.get('branch_paused_until', {})
                eligible = [branch for branch in due if branch_pauses.get('globus:' + branch['id'], 0) <= clock]
                if not eligible:
                    return finish('backoff', retry_after=min(branch_pauses['globus:' + b['id']] for b in due))
                def due_order(branch):
                    stamp = stamps.get(branch['id'])
                    known = type(stamp) in (int, float) and isfinite(stamp) and 0 <= stamp <= clock
                    return known, stamp if known else 0, branch['distance_m'], int(branch['id'])

                eligible.sort(key=due_order)
                selected = eligible[0]
                store_id = selected['id']
                result.update(store_id=store_id, matched_zones=selected['matched_zones'])
                # The menu reader reuses this very response, then verifies the
                # retailer's actual selected context after reading its menu.
                if budget.remaining() < 5:
                    return finish('request_budget')
                report = await inspect_navigation(engine.transport, store_id, charge_parent=True,
                                                  directory_response=response)
                if report.get('status') != 'observed':
                    reason = report.get('error_code') or 'globus_navigation_unverified'
                    evidence = {key: report[key] for key in ('http_status', 'retry_after') if key in report}
                    if reason in ACCESS_STOPS:
                        pause = max(time.time() + CURSOR_FAILURE_COOLDOWN, evidence.get('retry_after', 0))
                        queue.pause_source('globus', pause)
                        evidence['retry_after'] = pause
                    return finish(reason, **evidence)
                request = SearchRequest(query='категория', location=selected['location'], sources=['globus'])
                expected = selected['directory']
                expected_store = store_model(store_id, expected['store_name'], expected['store_address'],
                    expected['store_latitude'], expected['store_longitude'], request)
                actual_store = store_model(report.get('store_id'), report.get('store_name'),
                    report.get('store_address'), report.get('store_latitude'), report.get('store_longitude'), request)
                if _configured_zones(engine.transport.runtime) != zones:
                    return finish('zones_changed')
                if (report.get('selected_context_verified') is not True or not same_branch(actual_store, expected_store)
                        or actual_store.distance_m is None or actual_store.distance_m > request.location.radius_m):
                    return finish('globus_navigation_context_changed')
                categories = queue.register_globus_categories(request, actual_store, report, refresh_completed=False)
                return finish('categories_queued', categories=categories, observed_at=report['observed_at'],
                              remaining_due=len(due)-1, menu=queue.globus_menu_progress(store_id))
    except httpx.HTTPStatusError as error:
        evidence = category_http_error(error)
        reason = evidence.pop('error_code')
        if reason in ACCESS_STOPS:
            pause = max(time.time() + CURSOR_FAILURE_COOLDOWN, evidence.get('retry_after', 0))
            engine.catalog_queue.pause_source('globus', pause)
            evidence['retry_after'] = pause
        return finish(reason, **evidence)
    except (NeedsLogin, NetworkBlocked) as error:
        reason = 'needs_login' if isinstance(error, NeedsLogin) else 'network_blocked'
        pause = time.time() + CURSOR_FAILURE_COOLDOWN
        engine.catalog_queue.pause_source('globus', pause)
        return finish(reason, retry_after=pause)
    except BudgetExceeded:
        return finish('request_budget')
    except (TimeoutError, httpx.RequestError):
        return finish('globus_source_unavailable')
    except (ValueError, TypeError) as error:
        reason = str(error)
        return finish(reason if re.fullmatch(r'globus_[a-z_]+', reason) else 'globus_navigation_unverified')
    finally:
        current_budget.reset(token)
