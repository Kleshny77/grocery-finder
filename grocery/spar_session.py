"""Prepared SPAR post-login readers; no account/address/cart writes.

These known field names come from the current official changeAddressWidget JS.
An authenticated positive observation is still required before the catalog
reader can promote an offer to confirmed home delivery.
"""
from .normalize import clean, distance, number
from .ranking import normalized_address

READ_SELECTED_RECIPIENT = r"""async () => {
 const safeBuilding=x=>{
  if(typeof x!=='string')return null;
  const value=x.split(/(?:,\s*|\s+)(?:кв(?:артира)?\.?\s*[:№]?\s*\d|подъезд\s*[:№]?\s*\d|этаж\s*[:№]?\s*\d|домофон)/i)[0].trim();
  return /квартира|подъезд|этаж|домофон|кв\s*[.:№]/i.test(value)?null:value;
 };
 const authRequired=!!document.querySelector('.js-open-auth');
 if(authRequired)return {auth_required:true};
 const button=document.querySelector('.header-main__get .main-delivery-btn:not([data-orderid])')
  ||document.querySelector('.main-delivery-btn:not([data-orderid])');
 const shop=document.querySelector('.js-location[data-shop-code]')?.dataset.shopCode;
 if(!button)return {auth_required:false,widget_present:false,shop_code:shop||null};
 const kind=button.dataset.deliverytype;
 if(kind!=='delivery'||!button.dataset.addressid)return {auth_required:false,widget_present:true,delivery_type:kind||null,shop_code:shop||null};
 const action=typeof appState==='object'?appState.ajaxAction:location.href;
 const url=new URL(action||location.href,location.href);
 if(url.origin!==location.origin)return {auth_required:false,context_error:true};
 const r=await fetch(url,{method:'POST',credentials:'include',cache:'no-store',signal:AbortSignal.timeout(12000),
  headers:{'Content-Type':'application/x-www-form-urlencoded;charset=UTF-8'},
  body:new URLSearchParams({CHANGE_ADRESS_WIDGET_AJAX_CALL:'Y',GET_DATA:'Y',sessid:BX.bitrix_sessid()})});
 if(!r.ok)return {auth_required:r.status===401,blocked:[403,429].includes(r.status)};
 let d;try{d=await r.json()}catch{return {context_error:true}};
 const rows=d?.data?.addresses_data?.delivery;
 if(d?.result!==true||!Array.isArray(rows))return {context_error:true,auth_required:false};
 const selected=rows.filter(x=>x.inCart===true&&String(x.id)===String(button.dataset.addressid));
 if(selected.length!==1)return {selection_verified:false,shop_code:shop||null};
 const a=selected[0],address=safeBuilding(a.address),
  lat=a.lat==null||String(a.lat).trim()===''?NaN:Number(a.lat),
  lon=a.lon==null||String(a.lon).trim()===''?NaN:Number(a.lon);
 // No labels/nicknames, IDs, apartment, entrance, comments or full account data.
 return {auth_required:false,widget_present:true,selection_verified:true,delivery_type:kind,
  shop_code:shop||null,address,latitude:Number.isFinite(lat)?lat:null,longitude:Number.isFinite(lon)?lon:null,
  observed_at:new Date().toISOString(),row_keys:Object.keys(a)};
}"""

READ_PRODUCT_STATE = r"""() => {
 const root=document.querySelector('.js-element-detail'),shop=document.querySelector('.js-location[data-shop-code]');
 const button=root?.querySelector('.js-add-to-basket'),price=root?.querySelector('.js-item-price');
 const block=root?.querySelector('.energy-block')||document.querySelector('.energy-block');
 return {article:root?.dataset.article||null,shop_code:shop?.dataset.shopCode||null,
  price:price?.textContent||null,unit:root?.querySelector('.js-unit.active')?.dataset.unit||null,
  login_required:!!document.querySelector('.js-open-auth'),button_present:!!button,
  button_enabled:button?button.disabled===false:null,other_shop_price:button?!!button.dataset.otherShopPrice:null,
  nutrition_title:block?.querySelector('.energy-block__title')?.textContent||null,
  rows:[...(block?.querySelectorAll('.energy-item')||[])].map(x=>({label:x.querySelector('.energy-item__title')?.textContent,value:x.querySelector('.energy-item__val')?.textContent})),
  read_kind:'hydrated_page',observed_at:new Date().toISOString()};
}"""


def selected_context(raw,req):
    if not isinstance(raw,dict) or raw.get("auth_required") is not False or raw.get("selection_verified") is not True or raw.get("delivery_type")!="delivery":
        return None
    if normalized_address(raw.get("address"))!=normalized_address(req.location.address):
        return None
    lat,lon=number(raw.get("latitude")),number(raw.get("longitude"))
    if lat is None or lon is None or distance(req.location.latitude,req.location.longitude,lat,lon)>80:
        return None
    ident=clean(raw.get("shop_code"))
    if not ident.isdigit():
        return None
    return {"address":clean(raw["address"]),"latitude":lat,"longitude":lon,"shop_code":ident,
            "observed_at":raw.get("observed_at")}
