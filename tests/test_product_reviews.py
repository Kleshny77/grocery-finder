from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
import asyncio
import json

import pytest

from grocery.engine import Engine
from grocery.kb_mobile import KBMobile, parse_reviews as kb_reviews
from grocery.models import Offer, SearchRequest, SourceResult
from grocery.ozon_reviews import parse_reviews as ozon_reviews, OzonReviews
from grocery.product_review import review


def icecream():
    return Offer(id='mobile:21126:mobile:32988', source='krasnoe_beloe',catalog_product_id='32988',
        name='Мороженое Мишка на полюсе',price_rub=59.99,amount=100,amount_unit='g')


@pytest.mark.asyncio
@pytest.mark.parametrize('change',[{'product_id':10},{'measure':'200 г'},{'name':'Мороженое Мишка шоколадное'},{}])
async def test_kb_verifies_variant_before_comment_request(tmp_path,change):
    calls=[]
    class Reader(KBMobile):
        @asynccontextmanager
        async def client(self):yield None
        async def get(self,client,route,**params):
            calls.append(route)
            if '/v2/' in route:return dict(dict(product_id=32988,name=icecream().name,measure='100 г'),**change)
            assert params=={'product_id':'32988','limit':20,'offset':0}
            return [{'name':'Private author','text':'Вкусно','date':'2026-11-02 10:37:38','rating':5}]
    r=await Reader(SimpleNamespace(runtime=tmp_path)).reviews('32988',icecream().name,100,'g')
    assert len(calls)==(1 if change else 2)
    assert r['status']==('variant_not_verified' if change else 'reviews_observed')
    assert 'Private author' not in str(r)


def test_kb_votes_are_not_text_count_and_dates_are_not_invented():
    product={'product_id':32988,'name':'Мороженое','rating':{'rating':5,'vote_count':277}}
    r=kb_reviews(product,[{'text':'<b>Вкусно</b>','rating':5}, {'text':'Так себе','rating':9,'date':'2026-10-02'}])
    assert r['rating_count']==277 and r['review_count'] is None
    assert r['returned_review_count']==2 and r['reviews'][0]['published_at'] is None
    assert r['reviews'][0]['text']=='Вкусно' and r['reviews'][1]['rating'] is None
    assert not r['store_specific'] and not r['reviews_period_complete']


@pytest.mark.asyncio
async def test_hidden_price_product_reviews_and_coalesced_snapshot_cache(tmp_path,monkeypatch):
    engine=Engine(tmp_path);calls=[]
    async def read(self,*args):
        calls.append(args);await asyncio.sleep(.01)
        return {'status':'reviews_observed','observed_at':'original','reviews':[{'text':'Текст'}]}
    monkeypatch.setattr(KBMobile,'reviews',read)
    result=SourceResult(source='krasnoe_beloe',status='partial',browser_evidence={'unpriced_products':[
        {'product_id':'29390','name':'Добрый кола','measure':'1 л','review_reference':'mobile:29390'}]})
    sid=engine._save_snapshot(SearchRequest(query='кола'),[result])
    try:
        a,b=await asyncio.gather(review(engine,sid,'krasnoe_beloe','mobile:29390'),review(engine,sid,'krasnoe_beloe','mobile:29390'))
        assert len(calls)==1 and calls[0]==('29390','Добрый кола',1000.0,'ml')
        assert a['observed_at']==b['observed_at']=='original' and b['cache_hit']
        a['reviews'][0]['text']='modified'
        assert (await review(engine,sid,'krasnoe_beloe','mobile:29390'))['reviews'][0]['text']=='Текст'
        with pytest.raises(ValueError):await review(engine,sid,'krasnoe_beloe','mobile:123')
        assert result.offers==[]
    finally:await engine.transport.close()


def ozon_fixture():
    o=Offer(id='940829178',source='ozon_fresh',name='Напиток Evervess Cola 1,5 л',price_rub=99,
        amount=1500,amount_unit='ml',catalog_context_verified=True,catalog_verified_address='Амурская ул., 1а к. 3')
    row={'itemId':o.id,'statusId':5,'publishedAt':1794480203,'content':{'comment':'Хорошая кола','score':5}}
    w={'reviewsTitle-1':{'productId':o.id,'productName':o.name},
       'webListReviews-1':{'itemId':o.id,'products':{o.id:{'itemId':o.id,'name':o.name}},
         'reviews':[row,dict(row,itemId='100'),dict(row,isDeleted=True)],'isShowFullText':False},
       'webReviewProductScore-1':{'totalScore':4.9,'reviewsCount':137813}}
    return o,{'widgetStates':w}


def test_ozon_filters_other_variants_and_never_labels_combined_score_as_exact():
    o,d=ozon_fixture();r=ozon_reviews(d,o,'https://www.ozon.ru/product/940829178/reviews/')
    assert r['returned_review_count']==1 and r['excluded_other_or_unpublished_rows']==2
    assert r['reviews'][0]['product_id']==o.id and r['reviews'][0]['published_at'].endswith('+00:00')
    assert r['rating'] is None and r['review_count'] is None
    assert r['card_rating']['scope']=='combined_variants'
    d['widgetStates']['reviewsTitle-1']['productId']='100'
    assert ozon_reviews(d,o,'url')['status']=='variant_not_verified'


@pytest.mark.asyncio
@pytest.mark.parametrize('sku',['../checkout','//evil.example','940829178?next=other','１２３'])
async def test_review_only_accepts_numeric_catalog_sku(sku):
    reader=OzonReviews(SimpleNamespace());o,_=ozon_fixture();o.id=sku
    async def never(path):raise AssertionError('Untrusted route was fetched')
    reader.page=never
    assert (await reader.read_catalog(o))['status']=='variant_not_verified'


@pytest.mark.asyncio
async def test_ozon_changed_address_stops_before_review_page():
    reader=OzonReviews(SimpleNamespace());o,d=ozon_fixture();calls=[]
    async def page(path):
        calls.append(path)
        return {'pageInfo':{'url':'/product/'+o.id+'/?miniapp=supermarket'},'widgetStates':{
            'webDetailSKU-1':{'isFresh':True},'addressBookBarWeb-1':{'customCell':{'cells':[
                {'type':'text','text':{'text':'Амурская ул., 1а к. 1'}}]}}}}
    reader.page=page
    assert (await reader.read_catalog(o))['status']=='variant_not_verified'
    assert len(calls)==1

@pytest.mark.asyncio
async def test_ozon_reads_numeric_review_route_once_without_optional_link():
    reader=OzonReviews(SimpleNamespace());o,d=ozon_fixture();calls=[]
    d['widgetStates']['addressBookBarWeb-1']={'customCell':{'cells':[{'type':'text','text':{'text':o.catalog_verified_address}}]}}
    async def page(path):
        calls.append(path);return d
    reader.page=page
    result=await reader.read_catalog(o)
    assert result['status']=='reviews_observed'
    assert calls==['/product/940829178/reviews/?miniapp=supermarket']
