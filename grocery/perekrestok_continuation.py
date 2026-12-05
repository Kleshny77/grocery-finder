"""One saved retail feed page; SAP, address and within-page order remain guarded."""
from collections import Counter

from .perekrestok import Perekrestok,selected_store,verify_selection,parse_product,product_categories,retail_search_page
from .models import SourceResult,now


class PerekrestokContinuation(Perekrestok):
    async def read_catalog(self,req):
        state=self.continuation_state;code=state['store']['id'];page=state['next_page'];offset=state.get('next_detail_offset',0)
        rows=(await self.rpc('shop/points')).get('items',[])
        matches=[p for p in rows if str(p.get('id'))==code]
        if len(matches)!=1:raise ValueError('Branch no longer unique in directory')
        selection=await self.rpc('delivery/mode/pickup/'+code,'PUT')
        store=selected_store(selection,matches[0],req)
        sap=verify_selection(selection,store,state['sap_id'])
        async def feed(number):
            data=await self.rpc('catalog/product/feed','POST',{'filter':{'textQuery':req.query},
                'page':number,'perPage':24,'withBestProductReviews':False})
            items, has_next = retail_search_page(data, sap, number)
            return has_next, items, [str((p.get('masterData') or {}).get('plu')) for p in items]

        def unverified_pagination():
            return SourceResult(source=self.id, status='partial', error_code='pagination_unverified', stores=[store],
                read_method='native_browser', truncated=True, browser_evidence={'failure_scope':'branch'},
                message='Перекрёсток подтвердил магазин, но данных для продолжения страницы недостаточно.')

        previous = state.get('page')
        expected = state.get('product_ids')
        boundary_changed = False
        preceding_page = getattr(self,'verify_boundary',False) and previous and page == previous+1
        if (preceding_page or offset) and (not isinstance(expected,list) or not expected):
            return unverified_pagination()
        if preceding_page:
            previous_has_next, _, previous_ids = await feed(previous)
            if previous_has_next is None:
                return unverified_pagination()
            boundary_changed = previous_ids != expected or not previous_has_next
        if not boundary_changed:
            has_next, rows, ids = await feed(page)
            if has_next is None:
                return unverified_pagination()
            boundary_changed = bool(offset and ids != expected)
        if boundary_changed:
            return SourceResult(source=self.id, status='partial', error_code='page_changed', stores=[store],
                read_method='native_browser', browser_evidence={'pagination_restart_sap_id': sap},
                message='Перекрёсток подтвердил магазин, но изменил порядок товаров на сохранённой странице.')
        if offset > len(rows):
            raise ValueError('Feed returned an inconsistent page boundary')
        # A continuation already fetched the page. Consume the full verified
        # remainder so ordering changes cannot strand another saved offset.
        selected = rows[offset:]
        rejections = Counter()
        stamp = now()
        offers = [offer for row in selected if (offer := parse_product(row, store, stamp, rejections=rejections))]
        cursor={**state,'store':store.model_dump(),'page':page,'product_ids':ids,'detail_offset':offset,
                'processed_product_ids':ids[offset:],'sku_categories':product_categories(selected),
                'page_price_rejection_counts':dict(rejections),'next_detail_offset':0,
                'next_page':page+1 if has_next else None}
        cursor.pop('initial_processed_ids',None)
        cursor.pop('pages_read',None)
        return SourceResult(source=self.id,status='partial',offers=offers,stores=[store],read_method='native_browser',truncated=cursor['next_page'] is not None or bool(rejections),
            browser_evidence={'pagination':[cursor]},message='Следующая часть прямого розничного каталога выбранного Перекрёстка; полный ассортимент не подтверждён.')
