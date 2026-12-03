import httpx
import pytest
from types import SimpleNamespace

from grocery.access import access_failure
from grocery.chizhik import ChizhikPromos
from grocery.models import Location, SearchRequest
from grocery.ozon_fresh import OzonFreshAccess, FRESH_URL


@pytest.mark.parametrize("code,status", [(401, "needs_login"), (403, "network_blocked"),
                                       (429, "network_blocked"), (503, "error")])
def test_http_failure_retains_code_without_exposing_report(code, status):
    result = access_failure("test", "Магазин", httpx.Response(code, text="private incident ID"))
    assert result.status == status and result.browser_evidence["http_status"] == code
    assert "private" not in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("body,status", [("<h1>Доступ ограничен</h1>", "network_blocked"),
    ("<script>function captcha(){return 'доступ ограничен'}</script><h1>Fresh</h1>", "partial")])
async def test_ozon_background_reads_current_response(body, status):
    def respond(request):
        assert str(request.url) == FRESH_URL
        return httpx.Response(200, text=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await OzonFreshAccess(SimpleNamespace(http=client)).search(SearchRequest(query="кола"))
    assert result.status == status and result.read_method == "access_check" and not result.offers


@pytest.mark.asyncio
async def test_chizhik_does_not_fetch_outside_requested_radius(monkeypatch):
    monkeypatch.setattr('grocery.chizhik.BRANCHES', (('fixture-1','Тестовая, 1',55.76,37.62),))
    location = Location(latitude=55.7475, longitude=37.62, radius_m=1000)
    result = await ChizhikPromos(SimpleNamespace(http=None)).search(SearchRequest(query="печенье", location=location))
    assert result.status == "unsupported_region" and not result.offers
    assert 1300 < result.stores[0].distance_m < 1500


@pytest.mark.asyncio
async def test_chizhik_never_counts_failed_branch_checks_as_empty_catalogs(monkeypatch):
    monkeypatch.setattr('grocery.chizhik.BRANCHES', (('fixture-1','Тестовая, 1',55.76,37.62),))
    def refuse(request):
        return httpx.Response(403)
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        result = await ChizhikPromos(SimpleNamespace(http=client)).search(
            SearchRequest(query="печенье", location=Location(latitude=55.76, longitude=37.62, radius_m=1500)))
    assert result.status == "error" and not result.offers
    branch, = result.browser_evidence["branches"]
    assert branch['state'] == 'unavailable'
