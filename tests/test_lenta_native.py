import copy,json
from pathlib import Path
from grocery.lenta_native import match_native_store,parse_native_product
from grocery.models import Store

STORE=Store(id='1515',name='Лента',address='Москва, 9-я Парковая улица, 68к5',latitude=55.808247,longitude=37.799324)
NATIVE=dict(id=6303,alias='0516',addressFull=STORE.address,coordinates={'latitude':STORE.latitude,'longitude':STORE.longitude},features=['PICKUP','OFFLINE'])

def test_native_identity_requires_same_branch_not_similar_address():
 assert match_native_store([NATIVE],STORE,['1371','0516'])==NATIVE
 for change in ({'alias':'0517'},{'addressFull':'Москва, 9-я Парковая улица, 68к4'},{'features':['OFFLINE']},{'coordinates':{'latitude':55.8,'longitude':37.7}}):
  assert match_native_store([{**NATIVE,**change}],STORE,['0516']) is None
 assert match_native_store([NATIVE,NATIVE],STORE,['0516']) is None

def test_native_product_keeps_price_loyalty_and_alias_bound_to_canonical_branch():
 raw=json.loads(Path('tests/fixtures/lenta-native-item.json').read_text())
 offer=parse_native_product(raw,STORE,NATIVE,'2026-11-16T09:00:00Z','молоко')
 assert offer.store.id=='1515' and offer.price_rub==139.99
 assert offer.store_context_verified and offer.stock is None
 assert offer.sales_channel=='lenta_online_pickup'
 raw['storeId']=517
 assert parse_native_product(raw,STORE,NATIVE,'2026-11-16T09:00:00Z','молоко') is None

def test_unknown_personal_quantity_and_weight_prices_cannot_become_single_price():
 raw=json.loads(Path('tests/fixtures/lenta-native-item.json').read_text())
 for field,key,value in [('features','isPersonalPrice',True),('features','isWeight',True),('prices','isQuantPrice',True),('prices','isSubscriptionPrice',True),('saleLimit','minSaleQuantity',2),('units','saleUnit','кг')]:
  candidate=copy.deepcopy(raw);candidate[field][key]=value
  assert parse_native_product(candidate,STORE,NATIVE,'2026-11-16T09:00:00Z','молоко') is None
