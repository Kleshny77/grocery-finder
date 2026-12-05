"""One saved retail feed page; SAP, address and within-page order remain guarded."""
from collections import Counter

from .perekrestok import Perekrestok,selected_store,verify_selection,parse_product,product_categories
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
            pager=data.get('paginator') or {};items=data.get('items')
            if (str(data.get('sapId'))!=sap or not isinstance(pager,dict) or pager.get('current')!=number
                    or not isinstance(items,list) or not all(isinstance(item,dict) for item in items)):
                raise ValueError('Feed context mismatch')
            return pager, items, [str((p.get('masterData') or {}).get('plu')) for p in items]
        previous = state.get('page')
        expected = state.get('product_ids')
        boundary_changed = False
        if getattr(self,'verify_boundary',False) and previous and page == previous+1 and expected:
            previous_pager, _, previous_ids = await feed(previous)
            boundary_changed = previous_ids != expected or not previous_pager.get('nextPageExists')
        if not boundary_changed:
            pager, rows, ids = await feed(page)
            boundary_changed = bool(offset and ids != expected)
        if boundary_changed:
            return SourceResult(source=self.id, status='partial', error_code='page_changed', stores=[store],
                read_method='native_browser', browser_evidence={'pagination_restart_sap_id': sap},
                message='Перекрёсток подтвердил магазин, но изменил порядок товаров на сохранённой странице.')
        if offset > len(rows) or not rows and pager.get('nextPageExists'):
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
                'next_page':page+1 if pager.get('nextPageExists') else None}
        cursor.pop('initial_processed_ids',None)
        cursor.pop('pages_read',None)
        return SourceResult(source=self.id,status='partial',offers=offers,stores=[store],read_method='native_browser',truncated=cursor['next_page'] is not None or bool(rejections),
            browser_evidence={'pagination':[cursor]},message='Следующая часть прямого розничного каталога выбранного Перекрёстка; полный ассортимент не подтверждён.')
