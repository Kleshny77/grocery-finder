import csv
import hashlib
import io

import httpx
import pytest

from grocery.avokado_directory import (DIRECTORY_PAGE,DIRECTORY_SCOPE,DIRECTORY_URL,HEADERS,MAX_CSV_BYTES,
                                       analyze_avokado_directory,inspect_avokado_directory)


STAMP = '2026-12-04T03:12:45+00:00'
HOURS = 'ежедневно 08:00-23:00'
TARGET = {'id':'branch-18','address':'Москва, Борисовская улица, 18'}


def document(rows, *, headers=HEADERS):
    text = io.StringIO(newline='')
    writer = csv.writer(text,delimiter=';',lineterminator='\r\n')
    writer.writerow(headers)
    writer.writerows(rows)
    return text.getvalue().encode('utf-8-sig')


def row(address, code='148\u00a0214', hours=HOURS):
    return code,hours,address


def check(rows, address=TARGET['address']):
    result = analyze_avokado_directory(document(rows),[{'id':TARGET['id'],'address':address}],observed_at=STAMP)
    item, = result['cross_checks']
    return item


def test_official_rows_keep_exact_house_structure_and_additional_premise_distinct():
    rows = [
        row('107497, Город Москва г, Монтажная ул, дом № 9, корпус строение 1, ангар 1','220\u00a0001'),
        row('105122, Город Москва г, Советская ул, дом № 80, строение 4','699\u00a0058'),
        row('105187, Москва г, Борисовская ул, дом № 18'),
        row('Казань г, Борисовская ул, дом № 18','123456'),
    ]
    targets = [{'id':'mont','address':'Москва, Монтажная улица, 9с1'},
               {'id':'sov','address':'Москва, Советская улица, 80, стр. 10'},TARGET,
               {'id':'unmatched','address':'Москва, Первомайская улица, 32/23'}]
    body = document(rows)
    result = analyze_avokado_directory(body,targets,observed_at=STAMP,last_modified='Tue, 01 Dec 2026 12:21:22 GMT')
    assert result['source'] == 'avokado' and result['scope'] == DIRECTORY_SCOPE
    assert result['source_page'] == DIRECTORY_PAGE and result['source_url'] == DIRECTORY_URL
    assert result['observed_at'] == STAMP and result['last_modified'] == 'Tue, 01 Dec 2026 12:21:22 GMT'
    assert result['published_rows'] == 4 and result['explicit_moscow_rows'] == 3
    assert result['sha256'] == hashlib.sha256(body).hexdigest()
    assert [item['state'] for item in result['cross_checks']] == [
        'same_building_candidate','different_building','matched','not_listed']
    assert [item['candidates'][0]['code'] for item in result['cross_checks'][:3]] == ['220001','699058','148214']
    assert 'ангар 1' in result['cross_checks'][0]['candidates'][0]['address']
    assert result['cross_checks'][2]['candidates'] == [{'code':'148214','address':rows[2][2],'hours':HOURS}]
    assert result['cross_checks'][3]['candidates'] == []
    for key in ('catalog_prices_verified','stock_verified','full_assortment_verified','closure_inferred_from_absence'):
        assert result[key] is False
    assert not {'prices','offers','availability','assortment'}.intersection(result)


@pytest.mark.parametrize(('published','target','state'),[
    ('Москва, Первомайская улица, 32/23','Москва, Первомайская улица, 32/23','matched'),
    ('Москва, Первомайская улица, 3223','Москва, Первомайская улица, 32/23','different_building'),
    ('Москва, Борисовская улица, 180','Москва, Борисовская улица, 18','different_building'),
    ('Москва, Борисовская улица, 18к1','Москва, Борисовская улица, 18с1','different_building'),
    ('Москва, Борисовская улица, 18, помещение 1','Москва, Борисовская улица, 18','same_building_candidate'),
    ('Москва, Борисовская улица, 18, помещение 1','Москва, Борисовская улица, 18, помещение 2','same_building_candidate'),
    ('Казань, Борисовская улица, 18','Москва, Борисовская улица, 18','not_listed'),
    ('Московская область, Борисовская улица, 18','Москва, Борисовская улица, 18','not_listed'),
])
def test_city_slash_house_and_premise_boundaries(published,target,state):
    assert check([row(published)],target)['state'] == state


def test_duplicates_conflicts_and_multiple_premises_never_choose_an_arbitrary_code():
    address = 'Москва, Борисовская улица, 18'
    assert check([row(address),row(address)])['state'] == 'matched'
    assert check([row(address),row(address,'148215')])['state'] == 'ambiguous'
    assert check([row(address),row('Казань, Другая улица, 12')])['state'] == 'ambiguous'
    assert check([row(address),row(address,hours='08:00-21:00')])['state'] == 'ambiguous'
    assert check([row(address+', помещение 1'),row(address+', помещение 2','148215')])['state'] == 'ambiguous'
    exact = check([row(address+', помещение 1'),row(address+', помещение 2','148215')],address+', помещение 1')
    assert exact['state'] == 'matched' and [r['code'] for r in exact['candidates']] == ['148214']


@pytest.mark.parametrize('content',[
    b'\xff',document([],headers=('Код','Адрес','РежимРаботы')),
    document([],headers=(*HEADERS,'Цена')),'\ufeffКод;РежимРаботы;Адрес\0\n'.encode('utf-8'),
    document([('1','hours')]),document([row('Москва, Борисовская улица, 18','not-a-code')]),
    document([row('Москва, Борисовская улица, 18','1234567890123')]),
    ('Код;РежимРаботы;Адрес\n1;"unterminated').encode('utf-8'),b'X'*(MAX_CSV_BYTES+1),
])
def test_schema_encoding_and_size_are_strict(content):
    with pytest.raises(ValueError):
        analyze_avokado_directory(content,[TARGET],observed_at=STAMP)


@pytest.mark.parametrize('targets',[
    [{'id':'foreign','address':'Казань, Борисовская улица, 18'}],
    [{'id':'unknown','address':'Адрес не указан'}],[TARGET,TARGET],
])
def test_unverified_target_addresses_are_not_reported_as_missing_branches(targets):
    with pytest.raises(ValueError):
        analyze_avokado_directory(document([row(TARGET['address'])]),targets,observed_at=STAMP)


class Stream(httpx.AsyncByteStream):
    def __init__(self,chunks):
        self.chunks,self.read,self.closed = chunks,0,False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_public_fetch_is_one_fixed_auth_free_request_and_preserves_metadata():
    body = document([row('105187, Москва г, Борисовская ул, дом № 18')])
    stream,calls = Stream([body[:20],body[20:]]),[]

    def handle(request):
        calls.append(request)
        assert str(request.url) == DIRECTORY_URL and request.method == 'GET'
        assert not {'authorization','proxy-authorization','cookie'}.intersection(request.headers)
        assert request.headers['accept-encoding'] == 'identity'
        return httpx.Response(200,headers={'Content-Type':'application/octet-stream','Last-Modified':'public-date'},stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle),follow_redirects=True,
            auth=('do-not','send'),cookies={'account':'private'},headers={
                'Authorization':'Bearer private','Proxy-Authorization':'private','Cookie':'private'}) as client:
        result = await inspect_avokado_directory(client,[TARGET])
    assert len(calls) == 1 and stream.closed
    assert result['request_count'] == 1 and result['http_status'] == 200 and result['last_modified'] == 'public-date'
    assert result['sha256'] == hashlib.sha256(body).hexdigest()
    assert result['cross_checks'][0]['state'] == 'matched'


@pytest.mark.asyncio
@pytest.mark.parametrize(('status','headers'),[
    (401,{}),(403,{}),(429,{}),(302,{'Location':'https://foreign.invalid/'}),
    (200,{'Retry-After':'60'}),(503,{'Retry-After':'60'}),
])
async def test_refusal_or_redirect_propagates_before_body_without_retry(status,headers):
    calls,stream = [],Stream([b'private refusal body'])

    def handle(request):
        calls.append(request)
        return httpx.Response(status,headers=headers,stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle),follow_redirects=True) as client:
        with pytest.raises(httpx.HTTPStatusError) as failure:
            await inspect_avokado_directory(client,[TARGET])
    assert failure.value.response.status_code == status
    assert len(calls) == 1 and stream.read == 0 and stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize('declared_size',[True,False])
async def test_body_limit_is_enforced_and_stream_closed(declared_size):
    stream = Stream([b'X'*65536]*(MAX_CSV_BYTES//65536+1))
    headers = {'Content-Length':str(MAX_CSV_BYTES+1)} if declared_size else {}
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200,headers=headers,stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError,match='avokado_directory_size_invalid'):
            await inspect_avokado_directory(client,[TARGET])
    assert len(calls) == 1 and stream.closed
    assert stream.read == (0 if declared_size else MAX_CSV_BYTES//65536+1)
