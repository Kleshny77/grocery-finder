"""Read the first native review page, keeping only the selected SKU's texts."""
from datetime import datetime, timezone

from .background_ozon import BackgroundOzon, selected_address
from .models import now
from .normalize import clean, number
from .ozon_fresh import BASE, widgets


def parse_reviews(data, offer, source_url):
    sku = str(offer.id)
    title = next((w for w in widgets(data, 'reviewsTitle') if str(w.get('productId')) == sku
                  and clean(w.get('productName')) == clean(offer.name)), None)
    listing = next((w for w in widgets(data, 'webListReviews') if str(w.get('itemId')) == sku), None)
    if not title or not listing:
        return {'status':'variant_not_verified', 'message':'Ozon не подтвердил выбранную карточку отзывов.'}
    product = (listing.get('products') or {}).get(sku) or {}
    if str(product.get('itemId')) != sku or clean(product.get('name')) != clean(offer.name):
        return {'status':'variant_not_verified', 'message':'Ozon не подтвердил вариант товара в списке отзывов.'}
    entries, skipped = [], 0
    rows = listing.get('reviews') or []
    if not isinstance(rows, list): rows = []
    for row in rows[:30]:
        if (not isinstance(row, dict) or str(row.get('itemId')) != sku
                or row.get('isDeleted') or row.get('isRejected') or row.get('statusId') != 5):
            skipped += 1
            continue
        content = row.get('content') or {}
        if not isinstance(content, dict): continue
        parts = [clean(content.get('comment'))]
        for key, label in [('positive','Достоинства: '), ('negative','Недостатки: ')]:
            if content.get(key): parts.append(label+clean(content[key]))
        text = '\n'.join(p for p in parts if p)
        if not text: continue
        stamp = number(row.get('publishedAt'))
        try: published = datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp else None
        except (ValueError, OverflowError, OSError): published = None
        score = number(content.get('score'))
        entries.append({'text':text[:1500], 'published_at':published,
            'rating':score if score is not None and 0 <= score <= 5 else None, 'rating_scale':5,
            'product_id':sku, 'purchase_verified':row.get('isItemPurchased') if isinstance(row.get('isItemPurchased'),bool) else None,
            'text_may_be_truncated':listing.get('isShowFullText') is not True or len(text)>1500})
        if len(entries) == 20: break
    aggregate = next(iter(widgets(data, 'webReviewProductScore')), {})
    rating, count = number(aggregate.get('totalScore')), number(aggregate.get('reviewsCount'))
    valid = rating is not None and 0 <= rating <= 5 and count is not None and count >= 0 and count.is_integer()
    return {'status':'reviews_observed' if entries else 'no_review_data', 'source':'ozon_fresh',
        'product_id':sku, 'product_name':offer.name, 'rating':None, 'rating_scale':None, 'review_count':None,
        'card_rating':{'rating':rating, 'rating_scale':5, 'review_count':int(count), 'scope':'combined_variants'} if valid else None,
        'reviews':entries, 'returned_review_count':len(entries), 'reviews_period_complete':False,
        'review_rows_read':min(len(rows),30), 'excluded_other_or_unpublished_rows':skipped,
        'published_review_dates':sorted({r['published_at'] for r in entries if r['published_at']}),
        'scope':'exact_sku_texts', 'store_specific':False, 'source_url':source_url, 'observed_at':now(),
        'note':'До 20 текстов точного артикула из первой страницы. Общий рейтинг карточки объединяет варианты и не является оценкой этой фасовки. Выборка может быть сокращена; отзыв не гарантирует качество.'}


class OzonReviews(BackgroundOzon):
    async def read_catalog(self, offer):
        sku = str(offer.id)
        if not sku.isascii() or not sku.isdigit() or not offer.catalog_verified_address or not offer.catalog_context_verified:
            return {'status':'variant_not_verified'}
        # Live-verified numeric SKU route. It does not depend on the optional
        # review link in product widgets, and requires only one catalog GET.
        path = '/product/'+sku+'/reviews/'
        page = await self.page(path+'?miniapp=supermarket')
        if not selected_address(page, offer.catalog_verified_address):
            return {'status':'variant_not_verified', 'message':'Во время чтения изменился адрес каталога.'}
        return parse_reviews(page, offer, BASE+path)


async def review(transport, offer):
    result = await OzonReviews(transport).search(offer)
    if isinstance(result, dict): return result
    return {'status':'unavailable', 'message':'Фоновая сессия Ozon не открыла отзывы.', 'error_code':result.error_code}
