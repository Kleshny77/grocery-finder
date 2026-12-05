"""Read Avokado's public branch directory without inferring retail prices."""
from __future__ import annotations

import asyncio
import csv
from dataclasses import dataclass
import hashlib
import io
import re

import httpx

from .models import now


DIRECTORY_PAGE = 'https://xn--80aafj2axd.xn--p1ai/listofstoreshtml'
DIRECTORY_URL = 'https://docs.swnn.ru/StaticFiles/AvocadoClients.csv'
DIRECTORY_SCOPE = 'published_official_branch_directory'
MAX_CSV_BYTES = 2 * 1024 * 1024
HEADERS = ('Код', 'РежимРаботы', 'Адрес')
_HOUSE = r'[0-9]+(?:\s*/\s*[0-9]+)?(?:[а-яa-z](?![0-9]))?'
_PART = re.compile(r'(корпус|корп|к|строение|стр|с)\.?\s*('+_HOUSE+r')(?=$|[\s,;кс])')
_PREMISE = re.compile(r'\b(?:ангар|павильон|пав|помещение|пом|офис|квартира|кв|этаж)\b')


def _text(value):
    return re.sub(r'\s+', ' ', value).strip()


def _compact(value):
    return re.sub(r'\s+', '', value).lower().replace('ё', 'е')


@dataclass(frozen=True)
class _Address:
    street: str
    house: str
    corpus: str | None
    structure: str | None
    premise: str

    @property
    def building(self):
        return self.street, self.house, self.corpus, self.structure


def _address(value):
    value = _text(value).lower().replace('ё', 'е')
    city = re.match(r'^(?:[0-9]{6}\s*,?\s*)?(?:(?:город|г)\.?\s*)?москва(?:\s+г\.?)?(?:\s*,\s*|\s+)', value)
    if city is None:
        return None
    rest = value[city.end():]
    marker = re.search(r'(?:^|[\s,])(?:дом|д)\.?\s*(?:№\s*)?(?=[0-9])', rest)
    if marker:
        choices = [(rest[:marker.start()],rest[marker.end():])]
    else:
        choices = [(rest[:match.start()],rest[match.end():])
                   for match in re.finditer(r'(?:,\s*|\s+)(?=[0-9])',rest)]
    for street, building in choices:
        if _PREMISE.search(street):
            continue
        street = re.sub(r'\b(?:улица|ул)\b\.?', '', street)
        street = re.sub(r'[^а-яa-z0-9]', '', street)
        if not street or not re.search(r'[а-яa-z]',street):
            continue
        house = re.match(rf'({_HOUSE})(?=$|[\s,;кс])',building)
        if house is None:
            continue
        tail = building[house.end():].strip(' ,;')
        corpus, structure = None, None
        # This literal source notation means a structure, not an unnamed corpus.
        tail = re.sub(r'^корпус\s+(?=строение\b)', '', tail)
        while tail:
            part = _PART.match(tail)
            if part is None:
                break
            kind, number = part.groups()
            number = _compact(number)
            if kind in {'корпус','корп','к'}:
                if corpus is not None and corpus != number:
                    return None
                corpus = number
            else:
                if structure is not None and structure != number:
                    return None
                structure = number
            tail = tail[part.end():].strip(' ,;')
        # Keep every additional premise/unknown qualifier; never flatten it into a house.
        premise = re.sub(r'[^а-яa-z0-9/\-]', '', tail)
        return _Address(street,_compact(house[1]),corpus,structure,premise)
    return None


def _targets(targets):
    if not isinstance(targets,list):
        raise ValueError('avokado_targets_unverified')
    checked, seen = [], set()
    for target in targets:
        if (not isinstance(target,dict) or not isinstance(ident := target.get('id'),str) or not ident
                or ident in seen or not isinstance(address := target.get('address'),str)
                or not (parsed := _address(address))):
            raise ValueError('avokado_target_address_unverified')
        checked.append((ident,address,parsed))
        seen.add(ident)
    return checked


def _distinct(rows):
    return list({(row['code'],row['address'],row['hours']):row for row in rows}.values())


def analyze_avokado_directory(content: bytes, targets, *, observed_at: str, last_modified=None):
    checked = _targets(targets)
    if not isinstance(content,bytes) or len(content) > MAX_CSV_BYTES:
        raise ValueError('avokado_directory_size_invalid')
    try:
        text = content.decode('utf-8-sig',errors='strict')
        if '\0' in text:
            raise ValueError('avokado_directory_schema_unverified')
        records = list(csv.reader(io.StringIO(text,newline=''),delimiter=';',strict=True))
    except (UnicodeDecodeError,csv.Error) as error:
        raise ValueError('avokado_directory_schema_unverified') from error
    if not records or tuple(records[0]) != HEADERS:
        raise ValueError('avokado_directory_schema_unverified')
    rows, moscow, code_addresses = [], [], {}
    for record in records[1:]:
        if not record or not any(value.strip() for value in record):
            continue
        if len(record) != 3:
            raise ValueError('avokado_directory_row_unverified')
        raw_code,hours,address = record
        code = _compact(raw_code)
        if not re.fullmatch(r'[0-9]{1,12}',code) or not address.strip():
            raise ValueError('avokado_directory_row_unverified')
        row = {'code':code,'address':_text(address),'hours':_text(hours)}
        rows.append(row)
        code_addresses.setdefault(code,set()).add(_text(address).casefold())
        if re.search(r'(?<![а-я])москва(?![а-я])',address,re.I):
            moscow.append((row,_address(address)))
    checks = []
    for ident,address,target in checked:
        street = [(row,parsed) for row,parsed in moscow if parsed is not None and parsed.street == target.street]
        building = [(row,parsed) for row,parsed in street if parsed.building == target.building]
        exact = [row for row,parsed in building if parsed == target]
        candidates = _distinct(exact or [row for row,_ in building] or [row for row,_ in street])
        if exact:
            ambiguous = (len(_distinct(exact)) != 1 or any(len(code_addresses[row['code']]) != 1 for row in exact)
                         or not target.premise and len(_distinct([row for row,_ in building])) != 1)
            state = 'ambiguous' if ambiguous else 'matched'
        elif building:
            state = 'ambiguous' if len(candidates) != 1 else 'same_building_candidate'
        else:
            state = 'different_building' if street else 'not_listed'
        checks.append({'record_id':ident,'address':address,'state':state,'candidates':candidates})
    return {
        'source':'avokado','scope':DIRECTORY_SCOPE,'source_page':DIRECTORY_PAGE,'source_url':DIRECTORY_URL,
        'observed_at':observed_at,'last_modified':last_modified,'sha256':hashlib.sha256(content).hexdigest(),
        'encoding':'utf-8-sig','schema':list(HEADERS),'delimiter':';','bytes_read':len(content),
        'published_rows':len(rows),'explicit_moscow_rows':len(moscow),'invalid_rows':0,'cross_checks':checks,
        'catalog_prices_verified':False,'stock_verified':False,'full_assortment_verified':False,
        'closure_inferred_from_absence':False,
    }


async def inspect_avokado_directory(client, targets):
    _targets(targets)
    request = client.build_request('GET',DIRECTORY_URL,timeout=httpx.Timeout(15,connect=5),
        headers={'Accept':'text/csv,text/plain;q=0.9,*/*;q=0.1','Accept-Encoding':'identity','Cache-Control':'no-cache'})
    for header in ('Authorization','Proxy-Authorization','Cookie'):
        request.headers.pop(header,None)
    async with asyncio.timeout(20):
        response = await client.send(request,stream=True,follow_redirects=False,auth=None)
        try:
            if response.status_code in {401,403,429} or 'retry-after' in response.headers:
                raise httpx.HTTPStatusError('Avokado directory access stopped',request=response.request,response=response)
            response.raise_for_status()
            if response.status_code != 200 or response.headers.get('content-encoding','identity').casefold() != 'identity':
                raise ValueError('avokado_directory_response_unverified')
            length = response.headers.get('content-length','')
            if length.isascii() and length.isdecimal() and int(length) > MAX_CSV_BYTES:
                raise ValueError('avokado_directory_size_invalid')
            body = bytearray()
            if response.is_stream_consumed:
                body.extend(response.content[:MAX_CSV_BYTES+1])
            else:
                async for chunk in response.aiter_raw(chunk_size=65536):
                    if len(body)+len(chunk) > MAX_CSV_BYTES:
                        raise ValueError('avokado_directory_size_invalid')
                    body.extend(chunk)
            result = analyze_avokado_directory(bytes(body),targets,observed_at=now(),
                                               last_modified=response.headers.get('last-modified'))
            return {**result,'http_status':response.status_code,'request_count':1,'max_bytes':MAX_CSV_BYTES}
        finally:
            await response.aclose()
