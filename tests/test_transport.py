import httpx
import pytest

from grocery.transport import NeedsLogin, Transport


class Page:
    def __init__(self, response):
        self.response = response

    async def evaluate(self, expression, payload):
        assert "cache:'no-store'" in expression
        return self.response


@pytest.mark.asyncio
@pytest.mark.parametrize("status,data,error", [(404, {}, httpx.HTTPStatusError),
                                               (200, None, RuntimeError),
                                               (403, {"type": "captcha"}, NeedsLogin)])
async def test_browser_catalog_failures_do_not_all_request_another_login(tmp_path, status, data, error):
    transport = Transport(tmp_path)
    async def page(source):
        return Page({"status": status, "data": data})
    transport.page = page
    try:
        with pytest.raises(error) as captured:
            await transport.browser_json("lavka", "https://lavka.yandex.ru/api/read-only")
        if status == 404:
            assert captured.value.response.status_code == 404
        if status == 200:
            assert not isinstance(captured.value, NeedsLogin)
    finally:
        await transport.close()
