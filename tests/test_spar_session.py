import json
import shutil
import subprocess

import pytest

from grocery.metro import READ_CONTEXT
from grocery.models import SearchRequest
from grocery.spar_session import READ_SELECTED_RECIPIENT, selected_context


@pytest.mark.skipif(shutil.which('node') is None,reason='JavaScript runtime is optional')
def test_spar_native_reader_only_exports_selected_building_and_no_account_values():
    prefix=r"""
    global.location={href:'https://myspar.ru/',origin:'https://myspar.ru'};
    global.appState={ajaxAction:'https://myspar.ru/'};
    global.BX={bitrix_sessid:()=> 'SECRET_CSRF_FIXTURE'};
    const button={dataset:{deliverytype:'delivery',addressid:'PRIVATE_ID_FIXTURE'}};
    global.document={querySelector:s=>s==='.js-open-auth'?null:s.includes('.main-delivery-btn')?button:s.includes('.js-location')?{dataset:{shopCode:'1554'}}:null};
    global.fetch=async()=>({ok:true,status:200,json:async()=>({result:true,data:{addresses_data:{delivery:[
      {id:'OTHER_PRIVATE_ID',inCart:false,address:'OTHER_PRIVATE_BUILDING',lat:0,lon:0},
      {id:'PRIVATE_ID_FIXTURE',inCart:true,address:'Москва, Амурская улица, 1Ак3, кв. 42, подъезд 2',lat:55.808306,lon:37.760054,label:'PRIVATE_NICKNAME',phone:'PRIVATE_PHONE',intercom:'PRIVATE_INTERCOM'}]}}})});
    """
    result=subprocess.run(['node','-e',prefix+'('+READ_SELECTED_RECIPIENT+')().then(x=>process.stdout.write(JSON.stringify(x)))'],text=True,capture_output=True,check=True)
    raw=json.loads(result.stdout)
    assert raw['address']=='Москва, Амурская улица, 1Ак3'
    assert raw['selection_verified'] is True and raw['shop_code']=='1554'
    assert all(secret not in result.stdout for secret in ['SECRET_CSRF_FIXTURE','PRIVATE_ID_FIXTURE','OTHER_PRIVATE_BUILDING','PRIVATE_NICKNAME','PRIVATE_PHONE','PRIVATE_INTERCOM','кв. 42','подъезд 2'])
    assert selected_context(raw,SearchRequest(query='творог'))['shop_code']=='1554'


@pytest.mark.skipif(shutil.which('node') is None,reason='JavaScript runtime is optional')
def test_metro_reader_strips_cyrillic_apartment_and_entrance_before_page_return():
    prefix=r"""
    global.window={$nuxt:{$store:{state:{tradecenter:{id:18},user:{isAuth:true},order:{receiptType:'DELIVERY',orderType:'b2c',buyer:{address:'Москва, Амурская улица, 1Ак3, квартира 42, подъезд 2',geoCoords:[55.808306,37.760054]},isFinishedRequestDeliveryLogistic:true,deliveryLogistic:{code:'min_order',title:'Заказ от 2000 ₽'}}}}}};
    global.document={querySelector:()=>({innerText:'Доставка:\nМосква, Амурская улица, 1Ак3, кв. 42'})};
    """
    result=subprocess.run(['node','-e',prefix+'process.stdout.write(JSON.stringify(('+READ_CONTEXT+')()))'],text=True,capture_output=True,check=True)
    raw=json.loads(result.stdout)
    assert raw['address']=='Москва, Амурская улица, 1Ак3'
    assert raw['header_address']=='Москва, Амурская улица, 1Ак3'
    assert 'квартира' not in result.stdout and 'подъезд' not in result.stdout and 'кв.' not in result.stdout


def test_spar_readback_cannot_prove_wrong_house_pickup_or_coordinate_echo_without_selection():
    req=SearchRequest(query='творог')
    base={'auth_required':False,'selection_verified':True,'delivery_type':'delivery','shop_code':'1554',
          'address':'Москва, Амурская улица, 1Ак3','latitude':55.808306,'longitude':37.760054}
    assert selected_context(base,req)
    for patch in [{'address':'Москва, Амурская улица, 1Ак2'}, {'delivery_type':'pickup'},
                  {'selection_verified':False}, {'auth_required':True}, {'latitude':55.7}, {'shop_code':None}]:
        assert selected_context({**base,**patch},req) is None
