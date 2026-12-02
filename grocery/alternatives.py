"""Explicit constraints over already-found offers; substitutes are labelled."""
import re
from pydantic import BaseModel,Field
from .shopping import Reference,resolve,raw_eligible,reference_key
from .market import identity,canonical_text,price_row
from .ranking import relevance,rank


class AlternativeRequest(BaseModel):
    reference:Reference
    category_query:str=Field(min_length=2,max_length=100)
    must_include:list[str]=Field(default_factory=list,max_length=10)
    must_exclude:list[str]=Field(default_factory=list,max_length=10)
    max_kcal:float|None=Field(default=None,ge=0)
    min_protein:float|None=Field(default=None,ge=0)
    min_fiber:float|None=Field(default=None,ge=0)
    limit:int=Field(default=10,ge=1,le=30)


def phrase(text,value):
    value=canonical_text(value).strip()
    return bool(value) and re.search(r'(?<!\w)'+re.escape(value)+r'(?!\w)',text) is not None


def find(engine,search_id,req):
    snapshot=engine._get_snapshot(search_id);original=resolve(snapshot,req.reference)
    query=snapshot.request.model_copy(update={'query':req.category_query,'match_queries':[],
        'max_kcal':req.max_kcal,'min_protein':req.min_protein,'min_fiber':req.min_fiber,'limit':req.limit})
    tastes=engine.shopping.read('tastes');matches=[];exact=[];unknown=0
    for offer in raw_eligible(snapshot):
        text=canonical_text(offer.name+' '+(offer.ingredients or ''))
        if not relevance(offer,query):continue
        if any(not phrase(text,v) for v in req.must_include) or any(phrase(text,v) for v in req.must_exclude):continue
        if any(v is not None for v in [req.max_kcal,req.min_protein,req.min_fiber]):
            basis='100g' if offer.amount_unit=='g' else '100ml' if offer.amount_unit=='ml' else None
            if not basis or offer.nutrition.basis!=basis:unknown+=1;continue
            if not rank([offer.model_copy(deep=True)],query)['matched_offers']:unknown+=1;continue
        pref=engine.shopping.preference(offer,snapshot.request.purpose,tastes)
        if pref and pref['verdict']=='avoid':continue
        if reference_key(original)==reference_key(offer) or identity(original) and identity(original)==identity(offer):exact.append(price_row(offer));continue
        same_basis=offer.unit_price_unit==original.unit_price_unit and offer.unit_price and original.unit_price
        comparable=offer.nutrition.basis==original.nutrition.basis and offer.nutrition.basis!='unknown'
        matches.append({'offer':price_row(offer),'nutrition':offer.nutrition.model_dump(),
            '_identity':identity(offer) or (offer.source,offer.catalog_product_id or offer.id,offer.amount,offer.amount_unit),
            'kind':'substitute','unit_price_saving_rub':round(original.unit_price-offer.unit_price,2) if same_basis else None,
            'kcal_difference':offer.nutrition.kcal-original.nutrition.kcal if comparable and offer.nutrition.kcal is not None and original.nutrition.kcal is not None else None,
            'note':'Другой товар. Сходство вкуса не установлено; обязательные признаки проверены по доступному названию/составу.'})
    matches.sort(key=lambda r:(r['unit_price_saving_rub'] is None,-(r['unit_price_saving_rub'] or 0),r['offer']['price_rub']))
    unique={}
    for row in matches:unique.setdefault(row.pop('_identity'),row)
    matches=list(unique.values())
    return {'exact_matches':exact[:req.limit],'alternatives':matches[:req.limit],'excluded_unknown_nutrition':unknown,
        'scope':'already_searched_offers','note':'Для более широкого выбора сначала выполните поиск категории. Новых запросов к магазинам не сделано.'}
