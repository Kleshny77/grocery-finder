import pytest

from grocery.engine import Engine
from grocery.models import SearchRequest
from grocery.models import SourceResult


@pytest.mark.asyncio
async def test_native_browser_sources_request_live_agent_read_without_launching_chrome(tmp_path):
    engine = Engine(tmp_path)
    class MustNotLaunch:
        async def search(self, request):
            raise AssertionError("A blocked Chrome must not be reopened for each search")
    engine.providers["ozon_fresh"] = MustNotLaunch()
    engine.providers["perekrestok"] = MustNotLaunch()
    try:
        result = await engine.search(SearchRequest(query="творог", sources=["ozon_fresh", "perekrestok"]))
        assert result["group_counts"]["delivery_confirmed"] == 0
        assert not engine.transport.pages
        assert {task["source"] for task in result["browser_tasks"]} == {"ozon_fresh", "perekrestok"}
        for row in result["sources"]:
            if row["checked_in_search"]:
                assert row["readiness"] == "browser_pending"
                assert row["catalog_received"] is False
                assert row["confirmed_delivery_offer_count"] is None
        checked_empty = await engine.replace_browser_source(result["search_id"], SourceResult(
            source="ozon_fresh", status="partial", offers=[], read_method="agent_browser",
            browser_evidence={"no_matches_evidence": "Подходящих товаров в просмотренной выдаче нет."}))
        assert [task["source"] for task in checked_empty["browser_tasks"]] == ["perekrestok"]
        assert checked_empty["winners"]["price"] == {}
    finally:
        await engine.transport.close()
