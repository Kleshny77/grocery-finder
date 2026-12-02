import httpx
import pytest
import asyncio

from grocery.transport import Transport
from grocery.engine import Engine
from grocery.models import SearchRequest, SourceResult


@pytest.mark.asyncio
async def test_release_frees_owned_browsers_but_keeps_auth_files_and_http_search_usable(tmp_path):
    transport = Transport(tmp_path)
    await transport.http.aclose()
    transport.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True})))
    profile = tmp_path / "profiles" / "spar"
    profile.mkdir(parents=True)
    saved_session = profile / "private-session-test"
    saved_session.write_text("local-test-session")
    closed = []
    class Context:
        async def close(self): closed.append("spar")
    class Driver:
        async def stop(self): closed.append("driver")
    transport.contexts["spar"] = Context()
    transport.pages["spar"] = object()
    transport.playwright = Driver()
    try:
        result = await transport.release_browsers()
        assert result["closed_sources"] == ["spar"]
        assert result["private_sessions_preserved"] is True
        assert closed == ["spar", "driver"]
        assert not transport.contexts and not transport.pages and transport.playwright is None
        assert saved_session.read_text() == "local-test-session"
        assert await transport.json("https://example.test/catalog") == {"ok": True}
        assert (await transport.release_browsers())["closed_sources"] == []
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_search_serializes_browser_stores_and_closes_each_before_next(tmp_path):
    engine = Engine(tmp_path)
    opened = []
    class Context:
        def __init__(self, source): self.source = source
        async def close(self): opened.remove(self.source)
    class Provider:
        def __init__(self, source): self.source = source
        async def search(self, req):
            assert not opened, "browser stores must not overlap"
            opened.append(self.source)
            engine.transport.contexts[self.source] = Context(self.source)
            await asyncio.sleep(0)
            if self.source == "spar":
                raise RuntimeError("simulated store failure")
            return SourceResult(source=self.source, status="partial")
    engine.providers = {source: Provider(source) for source in ("lavka", "metro", "spar")}
    try:
        results = await asyncio.gather(*(engine.run_source(source, SearchRequest(query="творог")) for source in engine.providers))
        assert [r.status for r in results] == ["partial", "partial", "error"]
        assert not opened and not engine.transport.contexts and not engine.transport.pages
    finally:
        await engine.transport.close()
