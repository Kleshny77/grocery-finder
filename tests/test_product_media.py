import asyncio
import io
from datetime import datetime
import hashlib
import struct
import zlib

import httpx
import pytest
from PIL import Image

from grocery.budget import Budget, BudgetClient, BudgetExceeded, current_budget
from grocery.product_media import MAX_PHOTO_BYTES, verify_photo


URL = 'https://tsx.x5static.net/product.jpg'
def encoded(fmt):
    with Image.new('RGB', (1, 1), (255, 255, 255)) as image, io.BytesIO() as data:
        image.save(data, format=fmt)
        return data.getvalue()


JPEG, WEBP = encoded('JPEG'), encoded('WEBP')


@pytest.mark.asyncio
async def test_kb_list_reuses_photo_for_the_same_package_and_refetches_when_publisher_url_changes(tmp_path):
    from types import SimpleNamespace

    from grocery.list_workflow import Media
    from grocery.models import Offer
    from grocery.product_media import attach_photo

    urls = ['https://img.retail-kb.kbapp.ru/i/'+'a'*32+'/450x1200/cc/cc/'+char*32+'.jpg'
            for char in 'cd']
    calls = []

    def handle(request):
        calls.append(str(request.url))
        return httpx.Response(200, headers={'Content-Type':'image/jpeg'}, content=JPEG)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        media = Media(SimpleNamespace(transport=SimpleNamespace(runtime=tmp_path, http=http)))
        offer = Offer(id='42:mobile:32988', catalog_product_id='32988', source='krasnoe_beloe',
                      name='Мороженое Мишка на полюсе', amount=100, amount_unit='g', price_rub=59.99)
        attach_photo(offer, '32988', offer.name, urls[:1], offer.observed_at, package_measure='100 г')
        row = {'offer':offer.model_dump()}
        await media.prepare([row])
        assert row['media']['cached_image'] and row['media']['primary_url'] == urls[0]
        await media.prepare([row])
        assert calls == urls[:1]
        attach_photo(offer, '32988', offer.name, urls[1:], offer.observed_at, package_measure='100 г')
        revised = {'offer':offer.model_dump()}
        await media.prepare([revised])
    assert calls == urls and revised['media']['primary_url'] == urls[1]
    assert revised['media']['cached_image'] != row['media']['cached_image']


def png_chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind+data))


def png(scanline=b'\0\xff\xff\xff'):
    return (b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
            + png_chunk(b'IDAT', zlib.compress(scanline)) + png_chunk(b'IEND', b''))


class ImageStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks, self.read, self.closed = chunks, 0, False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize('mime,body', [('image/jpeg', JPEG), ('image/png', png()), ('image/webp', WEBP)])
async def test_verified_public_image_has_original_hash_and_consumes_one_budget_request(mime, body):
    calls, stream = [], ImageStream([body[:13], body[13:]])
    def handle(request):
        calls.append(request)
        assert request.method == 'GET' and request.headers['accept-encoding'] == 'identity'
        return httpx.Response(200, headers={'Content-Type': mime+'; charset=binary'}, stream=stream)
    budget = Budget(1)
    token = current_budget.set(budget)
    try:
        async with BudgetClient(transport=httpx.MockTransport(handle), follow_redirects=True) as http:
            result = await verify_photo(http, 'perekrestok', URL)
    finally:
        current_budget.reset(token)
    assert result == dict(state='working', checked_at=result['checked_at'], url=URL,
                          mime=mime, sha256=hashlib.sha256(body).hexdigest())
    assert datetime.fromisoformat(result['checked_at']).tzinfo is not None
    assert len(calls) == budget.used == 1 and stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('mime,body', [
    ('text/html', png()), ('image/png', b'<html>Access check</html>'), ('image/png', JPEG),
    ('image/jpeg', JPEG[:-2]), ('image/jpeg', b'\xff\xd8fake\xff\xd9'),
    ('image/png', png()[:-1]), ('image/png', png()[:29] + b'\0\0\0\0' + png()[33:]),
    ('image/png', png(b'\5\xff\xff\xff')), ('image/png', png(b'\0\xff')),
    ('image/webp', WEBP[:-1]), ('image/webp', b'RIFF\x04\0\0\0WEBP'),
])
async def test_html_mismatched_mime_and_broken_image_structure_are_not_working(mime, body):
    async with BudgetClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, headers={'Content-Type': mime}, content=body))) as http:
        result = await verify_photo(http, 'perekrestok', URL)
    assert result['state'] == 'invalid_image' and set(result) == {'state', 'checked_at'}


@pytest.mark.asyncio
@pytest.mark.parametrize('status,headers', [(401, {}), (403, {}), (429, {}),
                                          (200, {'Retry-After': '60'}), (503, {'Retry-After': '60'})])
async def test_access_refusal_is_raised_before_reading_any_image(status, headers):
    stream = ImageStream([b'private refusal body'])
    async with BudgetClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(status, headers=headers, stream=stream))) as http:
        with pytest.raises(httpx.HTTPStatusError) as failure:
            await verify_photo(http, 'perekrestok', URL)
    assert failure.value.response.status_code == status and stream.read == 0 and stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('status,state', [(404, 'not_found'), (410, 'not_found'),
                                         (302, 'unverified'), (500, 'unverified')])
async def test_missing_redirect_and_server_error_do_not_trigger_fallback_requests(status, state):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(status, headers={'Location': 'https://example.com/image.jpg'})
    async with BudgetClient(transport=httpx.MockTransport(handle), follow_redirects=True) as http:
        result = await verify_photo(http, 'perekrestok', URL)
    assert result['state'] == state and len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('declared_size', [True, False])
async def test_oversized_image_stops_bounded_stream_and_closes_it(declared_size):
    stream = ImageStream([b'X'*65536] * (MAX_PHOTO_BYTES//65536+2))
    headers = {'Content-Type': 'image/jpeg'}
    if declared_size:
        headers['Content-Length'] = str(MAX_PHOTO_BYTES+1)
    async with BudgetClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, headers=headers, stream=stream))) as http:
        result = await verify_photo(http, 'perekrestok', URL)
    assert result['state'] == 'invalid_image' and stream.closed
    assert stream.read == (0 if declared_size else MAX_PHOTO_BYTES//65536+1)


@pytest.mark.asyncio
async def test_unlisted_image_host_is_rejected_without_using_request_budget():
    async with BudgetClient(transport=httpx.MockTransport(lambda request: pytest.fail('Unexpected request'))) as http:
        result = await verify_photo(http, 'perekrestok', 'https://example.com/product.jpg')
    assert result['state'] == 'invalid_image'


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['too_many_pixels', 'animated'])
async def test_valid_but_oversized_or_animated_image_is_not_a_verified_product_photo(kind):
    with io.BytesIO() as data:
        if kind == 'too_many_pixels':
            with Image.new('L', (3000, 3000)) as image:
                image.save(data, format='PNG')
        else:
            with Image.new('RGB', (1, 1), 'white') as first, Image.new('RGB', (1, 1), 'black') as second:
                first.save(data, format='PNG', save_all=True, append_images=[second])
        body = data.getvalue()
    assert len(body) < MAX_PHOTO_BYTES
    async with BudgetClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, headers={'Content-Type': 'image/png'}, content=body))) as http:
        assert (await verify_photo(http, 'perekrestok', URL))['state'] == 'invalid_image'


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [httpx.ReadTimeout, httpx.ConnectError, BudgetExceeded])
async def test_timeout_and_budget_stop_propagate_but_other_transport_errors_are_unknown(error):
    def handle(request):
        raise error('fixture transport error')
    async with BudgetClient(transport=httpx.MockTransport(handle)) as http:
        if error is httpx.ConnectError:
            assert (await verify_photo(http, 'perekrestok', URL))['state'] == 'unverified'
        else:
            with pytest.raises(error):
                await verify_photo(http, 'perekrestok', URL)


@pytest.mark.asyncio
async def test_overall_stream_timeout_propagates_and_closes_the_response(monkeypatch):
    class HangingStream(ImageStream):
        async def __aiter__(self):
            await asyncio.sleep(10)
            yield b''
    stream = HangingStream([])
    monkeypatch.setattr('grocery.product_media.PHOTO_TIMEOUT_SECONDS', .01)
    async with BudgetClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, headers={'Content-Type': 'image/jpeg'}, stream=stream))) as http:
        with pytest.raises(TimeoutError):
            await verify_photo(http, 'perekrestok', URL)
    assert stream.closed
