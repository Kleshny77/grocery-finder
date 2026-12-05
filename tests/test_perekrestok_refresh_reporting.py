from datetime import timedelta

import pytest

from grocery.engine import Engine
from tests.test_magnolia_category import category_api, continue_category
from tests.test_perekrestok_category_cursor import only_category, raw_category
from tests.test_perekrestok_category_progress import block_external_http
from tests.test_perekrestok_category_refresh import (
    category_report,
    clock,
    explicit_refresh,
    fresh_windows,
    mock_windows,
    public_pass,
    refresh_request,
    seed_completed,
)


@pytest.mark.asyncio
async def test_catalog_progress_hides_discarded_refresh_until_new_head(tmp_path, monkeypatch, clock):
    completed, original = await seed_completed(tmp_path, monkeypatch, clock - timedelta(minutes=10))
    first, _ = fresh_windows(await category_report(monkeypatch, clock - timedelta(minutes=1)))
    changed = {'status': 'partial', 'error_code': 'category_page_changed'}
    calls = mock_windows(monkeypatch, first, changed)

    engine = Engine(tmp_path)
    try:
        async with category_api(engine) as api:
            await explicit_refresh(api, 'reporting-stage-refresh', refresh_request(completed))
            staged = await public_pass(api)
            assert staged['refresh_pending']['generation'] == first['category_head']['generation']
            assert staged['refresh_pending']['next_offset'] == 48

            restarted = await continue_category(api, only_category(engine.catalog_queue))
            assert restarted['status'] == 'index_restarted' and restarted['next_position'] == 0
            assert calls == [6, 7]
            after_restart = await public_pass(api)
            assert 'refresh_pending' not in after_restart and 'previous_pass' not in after_restart
            assert after_restart['published_category'] == staged['published_category']
            assert after_restart['last_observed_at'] == original['last_observed_at']
            assert raw_category(tmp_path) == original

            second, tail = fresh_windows(await category_report(monkeypatch, clock))
            calls = mock_windows(monkeypatch, second, tail)
            retry = await continue_category(api, only_category(engine.catalog_queue))
            assert retry['status'] == 'continued' and retry['next_position'] == 48
            readback = await public_pass(api)
            assert readback['refresh_pending']['generation'] == second['category_head']['generation']
            assert readback['refresh_pending']['next_offset'] == 48
            assert readback['published_category'] == staged['published_category']
            assert readback['last_observed_at'] == original['last_observed_at']
            assert raw_category(tmp_path) == original and calls == [6]
    finally:
        await engine.transport.close()
