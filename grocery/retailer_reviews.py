"""Read-only official product ratings and bounded published review samples."""
import httpx
from datetime import date
from .market import canonical_text
from .normalize import amount_from_name,number,clean
from .models import now


def exact_name(offer,title):
    amount,unit=amount_from_name(title)
    return (canonical_text(clean(title))==canonical_text(clean(offer.name)) and
            (amount,unit)==(offer.amount,offer.amount_unit))


def magnit_result(offer,info,data):
    obj=info.get('object_info') or {}
    if str(obj.get('id'))!=offer.id or not exact_name(offer,obj.get('title','')):
        return {'status':'variant_not_verified','message':'Источник отзывов не подтвердил название и фасовку.'}
    rating=number(obj.get('average_rating'));count=number(obj.get('count_ratings'));total=number(obj.get('count_reviews'))
    valid=rating is not None and 0<=rating<=5 and count is not None and count>=0 and count.is_integer()
    entries=[]
    for row in data.get('reviews',[])[:10]:
        if not isinstance(row,dict) or row.get('status')!='published' or row.get('isExternal') is True:continue
        body=clean(row.get('comment'));score=number(row.get('rating'))
        if not body:continue
        entries.append({'text':body[:1500],'published_at':row.get('dateCreated') if isinstance(row.get('dateCreated'),str) else None,
                        'rating':score if score is not None and 0<=score<=5 else None,'rating_scale':5})
    return {'status':'reviews_observed' if entries else 'rating_observed' if valid else 'no_review_data',
        'rating':rating if valid else None,'rating_scale':5,'rating_count':int(count) if valid else None,
        'review_count':int(total) if total is not None and total>=0 and total.is_integer() else None,
        'reviews':entries,'returned_review_count':len(entries),'reviews_period_complete':False,
        'published_review_dates':sorted({r['published_at'] for r in entries if r['published_at']}),
        'rating_scope':'Карточка этой разновидности и фасовки во всей сети; не рейтинг конкретного филиала.',
        'source_url':offer.url,'observed_at':now(),
        'note':'До 10 опубликованных собственных отзывов Магнита. Оценок и текстов может быть разное количество; выборка не гарантирует качество.'}


async def magnit(t,offer):
    if not offer.id.isascii() or not offer.id.isdigit():return {'status':'variant_not_verified'}
    params={'objectId':offer.id,'objectType':'product','service':'express'}
    try:
        info=await t.json('https://magnit.ru/webgate/v1/listing/user-reviews-and-object-info',params=params)
        # Verify identity before requesting texts, not merely after displaying them.
        obj=info.get('object_info') or {}
        if str(obj.get('id'))!=offer.id or not exact_name(offer,obj.get('title','')):
            return {'status':'variant_not_verified','message':'Карточка отзывов не подтвердила товар.'}
        data=await t.json('https://magnit.ru/webgate/v1/listing/object-reviews',params={**params,'page':0,'size':10})
        return magnit_result(offer,info,data)
    except (httpx.HTTPError,ValueError,TypeError):return {'status':'unavailable','message':'Магнит не вернул проверяемые отзывы; цены сохранены.'}


X5_REVIEWS = 'https://gw-fb5.x5.ru/api/product-review/v1/product-reviews'
X5_TENANTS = {'pyaterochka': ('TC5', 'ts5', 'Пятёрочки'),
              'perekrestok': ('TCX', 'tsx', 'Перекрёстка')}


def x5_result(offer, count, data):
    """A native PLU binds both the catalog package and every published text."""
    pid = str(offer.catalog_product_id or offer.id)
    obj = count.get('content') or {}
    if not isinstance(obj, dict) or str(obj.get('plu_id')) != pid:
        return {'status': 'variant_not_verified'}
    rating, votes, texts = number(obj.get('rating')), number(obj.get('rating_count')), number(obj.get('reviews_count'))
    valid = rating is not None and 0 <= rating <= 5 and votes is not None and votes > 0 and votes.is_integer()
    total = int(texts) if texts is not None and texts >= 0 and texts.is_integer() else None
    rows = data.get('items')
    if not isinstance(rows, list):
        rows = []
    entries, excluded = [], 0
    for row in rows[:20]:
        if not isinstance(row, dict) or str(row.get('plu_id')) != pid:
            excluded += 1
            continue
        body = clean(row.get('text'))
        if not body:
            continue
        score = number(row.get('rate'))
        entries.append({'product_id': pid, 'text': body[:1500],
                        'published_at': row.get('date') if isinstance(row.get('date'), str) else None,
                        'rating': score if score is not None and 0 <= score <= 5 else None, 'rating_scale': 5,
                        'text_may_be_truncated': len(body) > 1500})
    label = X5_TENANTS[offer.source][2]
    dates=[]
    for entry in entries:
        try:
            dates.append(date.fromisoformat((entry['published_at'] or '')[:10]))
        except ValueError:
            continue
    return {'status': 'reviews_observed' if entries else 'rating_observed' if valid else 'no_review_data',
            'source': offer.source, 'product_id': pid, 'product_name': offer.name,
            'rating': rating if valid else None, 'rating_scale': 5, 'rating_count': int(votes) if valid else None,
            'review_count': total, 'reviews': entries, 'returned_review_count': len(entries),
            'reviews_period_complete': False, 'excluded_other_product_rows': excluded,
            'has_next_page': data.get('has_next_page') if isinstance(data.get('has_next_page'), bool) else None,
            'published_review_dates': sorted({r['published_at'] for r in entries if r['published_at']}),
            'sample_latest_date':max(dates).isoformat() if dates else None,
            'sample_earliest_date':min(dates).isoformat() if dates else None,
            'scope': 'exact_native_plu', 'store_specific': False,
            'rating_scope': f'Подтверждённый PLU и фасовка прямого каталога {label}; отзывы сети, не филиала.',
            'source_url': (offer.url.rstrip('/') + '/reviews' if offer.url and offer.source == 'perekrestok'
                           else offer.url or X5_REVIEWS + '?plu_id=' + pid),
            'evidence_urls': [X5_REVIEWS + '/count?plu_id=' + pid, X5_REVIEWS + '?plu_id=' + pid],
            'observed_at': now(),
            'note': ('До 20 текстов первой страницы по полезности. Оценки и тексты посчитаны отдельно; выборка не гарантирует качество.'
                     if entries else 'Источник сообщил 0 текстовых отзывов к этому товару; доступны только числовые оценки.'
                     if total == 0 else 'Проверяемые тексты в ответе не найдены; числовые оценки не заменяют отзывы.')}


async def x5_reviews(t, offer):
    pid = str(offer.catalog_product_id or offer.id)
    if offer.sales_channel != 'direct' or not pid.isascii() or not pid.isdigit():
        return {'status': 'not_supported', 'message': 'Нужен подтверждённый PLU прямого каталога X5; идентификатор Едадила не подходит.'}
    tenant, capabilities, _ = X5_TENANTS[offer.source]
    # Official shared frontend sends both headers. Missing x-capabilities can
    # silently return a different tenant's empty dataset with HTTP 200.
    headers = {'X-Tenant-Id': tenant, 'X-Platform': 'webapp', 'X-App-Version': '0.0.1',
               'X-Capabilities': f'tenant={capabilities};clientVersion=0.0.1;timezone=+3;OS=webapp/;teamId=x5m;'}
    try:
        response = await t.http.get(X5_REVIEWS + '/count', params={'plu_id': pid}, headers=headers)
        response.raise_for_status()
        count = response.json()
        if not isinstance(count, dict) or str((count.get('content') or {}).get('plu_id')) != pid:
            return {'status': 'variant_not_verified'}
        # Count zero is an actual source response, not a connection failure.
        if (count.get('content') or {}).get('reviews_count') == 0:
            return x5_result(offer, count, {'items': [], 'has_next_page': False})
        response = await t.http.get(X5_REVIEWS, params={'plu_id': pid, 'page': 1, 'page_size': 20, 'sort': 'useful'}, headers=headers)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get('items'), list):
            raise ValueError('Malformed reviews')
        return x5_result(offer, count, data)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return {'status': 'unavailable', 'message': 'API отзывов X5 не вернул проверяемые данные; цены сохранены.'}


async def pyaterochka(t, offer):
    return await x5_reviews(t, offer)


async def perekrestok(t, offer):
    return await x5_reviews(t, offer)
