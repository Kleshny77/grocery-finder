"""Local shopping workflow routes shared by chat tools and HTTP clients."""
import asyncio
import time
from math import isfinite
from typing import Annotated,Literal

import httpx
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field,StrictBool,model_serializer,model_validator
from .shopping import SaveList,TasteRequest,Need,BasketRequest,Reference,Selection,SelectionConflict,resolve,quantity_comparison,optimize
from .selected_refresh import refresh
from .alternatives import AlternativeRequest,find
from .continuation import ContinueRequest,more,options,SUPPORTED_SOURCES
from .budget import BudgetExceeded
from .magnolia import Magnolia,category_http_failure
from .models import Location,Offer,SearchRequest,SourceResult
from .jobs import AttemptKey, SearchJobs
from .lenta_catalog import MAX_BATCH_CATEGORIES as LENTA_BATCH_SIZE, SCHEDULED_PAGE_REQUESTS as LENTA_PAGE_REQUESTS
from .lenta_photos import MAX_AUDIT_ITEMS, MAX_GALLERY_ITEMS, audit_lenta_photos, photo_identity
from .lenta_category_fields import MAX_CATEGORY_FIELD_ITEMS
from .winelab_photo_audit import PHOTO_LIMIT as WINELAB_PHOTO_LIMIT
from .purchase_mode import PurchaseMode,purchase_mode_issue


class RefreshRequest(BaseModel):
    items:list[Reference]=Field(min_length=1,max_length=20)
    budget_seconds:int=Field(default=90,ge=10,le=120)


class LentaPhotoAuditRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[Reference] = Field(min_length=1,max_length=MAX_AUDIT_ITEMS)
    gallery: bool = False

    @model_validator(mode='after')
    def validate_gallery_size(self):
        if self.gallery and len(self.items)>MAX_GALLERY_ITEMS:
            raise ValueError('Для проверки галереи выберите не более двух товаров.')
        return self


class RefreshList(BaseModel):
    item_ids:list[str]|None=Field(default=None,max_length=50)
    budget_seconds:int=Field(default=90,ge=10,le=120)
    purchase_mode:PurchaseMode='store_or_pickup'


class EditList(BaseModel):
    name:str|None=Field(default=None,min_length=1,max_length=100)
    quantities:dict[str,int]=Field(default_factory=dict)
    remove_item_ids:list[str]=Field(default_factory=list,max_length=50)
    selected:dict[str,bool]=Field(default_factory=dict)
    purchased:dict[str,bool]=Field(default_factory=dict)
    versions:dict[str,int]=Field(default_factory=dict)
    priorities:dict[str,int]=Field(default_factory=dict)


class PortableFields(BaseModel):
    model_config=ConfigDict(extra='forbid')
    selected:StrictBool|None=None
    purchased:StrictBool|None=None
    quantity:int|None=Field(default=None,ge=1,le=100,strict=True)
    priority:int|None=Field(default=None,ge=1,le=3,strict=True)


class PortableChange(BaseModel):
    version:int=Field(ge=0,strict=True)
    fields:PortableFields


class PortableChoices(BaseModel):
    format:Literal['grocery-choices-v1']
    list_id:str
    changes:dict[str,PortableChange]=Field(max_length=1000)

class RefreshListJob(RefreshList):
    list_id:str
    max_requests:int=300

class UndoList(BaseModel):
    version:int=Field(ge=0)

class MagnoliaCategoryPlan(BaseModel):
    model_config=ConfigDict(extra='forbid')
    store_id:str=Field(pattern=r'^[0-9]{1,12}$')
    location:Location
    selectors:list[Annotated[str,Field(min_length=1,max_length=256)]]|None=Field(default=None,min_length=1,max_length=12)
    all_published:StrictBool=False

    @model_validator(mode='after')
    def require_selection(self):
        if self.all_published == (self.selectors is not None):
            raise ValueError('Укажите выбранные разделы или запросите всё опубликованное меню.')
        return self


class GlobusCategoryPlan(BaseModel):
    model_config=ConfigDict(extra='forbid')
    store_id:str=Field(pattern=r'^[1-9][0-9]{0,9}$')
    location:Location
    paths:list[Annotated[str,Field(min_length=1,max_length=256)]]|None=Field(default=None,min_length=1,max_length=12)


class LentaCategoryPlan(BaseModel):
    model_config=ConfigDict(extra='forbid')
    store_id:str=Field(pattern=r'^[1-9][0-9]{0,9}$')
    location:Location
    category_id:int|None=Field(default=None,strict=True,ge=1,le=999999999999)


class PerekrestokMenuRead(BaseModel):
    model_config=ConfigDict(extra='forbid')
    store_id:str=Field(pattern=r'^[1-9][0-9]{0,11}$')


class PerekrestokCategoryStart(PerekrestokMenuRead):
    category_id:int=Field(strict=True,ge=1,le=999999999999)
    refresh_completed:bool=False
    expected_generation:str|None=Field(default=None,pattern=r'^[a-f0-9]{64}$')
    expected_last_attempt:float|None=Field(default=None,gt=0,allow_inf_nan=False)

    @model_validator(mode='after')
    def require_refresh_version(self):
        if self.refresh_completed:
            if self.expected_generation is None or self.expected_last_attempt is None:
                raise ValueError('Для обновления укажите поколение и время последнего чтения раздела.')
        elif self.expected_generation is not None or self.expected_last_attempt is not None:
            raise ValueError('Поколение и время последнего чтения указываются при обновлении раздела.')
        return self

    @model_serializer(mode='wrap')
    def serialize_start(self, handler):
        result = handler(self)
        if not self.refresh_completed:
            for field in ('refresh_completed','expected_generation','expected_last_attempt'):
                result.pop(field,None)
        return result


class CategoryBatchCursor(BaseModel):
    model_config=ConfigDict(extra='forbid')
    queue_id:str=Field(pattern=r'^[a-f0-9]{24}$')
    expected_last_attempt:float=Field(gt=0,allow_inf_nan=False)


class QueueRequest(BaseModel):
    queue_id:str|None=None
    magnolia_categories:MagnoliaCategoryPlan|None=None
    magnolia_batch:list[CategoryBatchCursor]|None=Field(default=None,min_length=2,max_length=3)
    globus_categories:GlobusCategoryPlan|None=None
    lenta_category:LentaCategoryPlan|None=None
    lenta_batch:list[CategoryBatchCursor]|None=Field(default=None,min_length=2,max_length=LENTA_BATCH_SIZE)
    lenta_field_limit:int|None=Field(default=None,ge=1,le=MAX_CATEGORY_FIELD_ITEMS,strict=True)
    lenta_field_sku:str|None=Field(default=None,pattern=r'^[0-9]{1,24}$')
    perekrestok_category:PerekrestokCategoryStart|None=None
    perekrestok_menu:PerekrestokMenuRead|None=None
    globus_discovery:bool=False
    magnolia_field_limit:int|None=Field(default=None,ge=1,le=12)
    magnolia_field_sku:str|None=Field(default=None,pattern=r'^[0-9]{1,24}$')
    globus_field_limit:int|None=Field(default=None,ge=1,le=4)
    globus_field_generation:str|None=Field(default=None,pattern=r'^[a-f0-9]{32}$')
    x5_field_limit:int|None=Field(default=None,ge=1,le=4)
    x5_field_generation:str|None=Field(default=None,pattern=r'^[a-f0-9]{32}$')
    perekrestok_label_limit:int|None=Field(default=None,ge=1,le=4,strict=True)
    perekrestok_label_generation:str|None=Field(default=None,pattern=r'^[a-f0-9]{64}$')
    amwine_photo_limit:int|None=Field(default=None,ge=1,le=4,strict=True)
    winelab_photo_limit:int|None=Field(default=None,ge=1,le=WINELAB_PHOTO_LIMIT,strict=True)
    amwine_photo_recover:bool=Field(default=False,strict=True)
    amwine_nutrition_limit:int|None=Field(default=None,ge=1,le=4,strict=True)
    retry_prices:bool=False
    repair_price_evidence:bool=False
    max_pages:int=Field(default=1,ge=1,le=3)
    budget_seconds:int=Field(default=45,ge=10,le=90)
    max_requests:int=150
    idle_only:bool=False
    expected_last_attempt:float|None=None

    @model_validator(mode='after')
    def validate_category_mode(self):
        field_modes = (self.magnolia_field_limit is not None, self.globus_field_limit is not None,
                       self.x5_field_limit is not None, self.perekrestok_label_limit is not None,
                       self.amwine_photo_limit is not None, self.amwine_nutrition_limit is not None,
                       self.lenta_field_limit is not None, self.winelab_photo_limit is not None)
        if self.lenta_field_limit is not None:
            if (self.expected_last_attempt is None or not isfinite(self.expected_last_attempt)
                    or self.expected_last_attempt <= 0 or self.max_pages != 1 or self.max_requests < 1):
                raise ValueError('Укажите версию прохода и бюджет для проверки полей «Ленты».')
            self.max_requests = min(self.max_requests,2*self.lenta_field_limit)
        if self.lenta_field_sku is not None:
            if self.lenta_field_limit != 1:
                raise ValueError('Для точного артикула «Ленты» укажите лимит одной карточки.')
            self.max_requests = 1
        if self.lenta_category is not None:
            if (self.queue_id is not None or self.expected_last_attempt is not None or any(field_modes)
                    or self.magnolia_batch or self.magnolia_categories or self.globus_categories or self.globus_discovery
                    or self.perekrestok_category or self.perekrestok_menu or self.retry_prices
                    or self.repair_price_evidence or self.max_pages != 1 or self.max_requests < 1):
                raise ValueError('Запустите чтение меню или первой страницы «Ленты» отдельной операцией очереди.')
            self.max_requests = min(self.max_requests,5)
        if self.magnolia_batch is not None:
            if (self.queue_id is not None or self.expected_last_attempt is not None
                    or self.magnolia_categories or self.globus_categories or self.globus_discovery
                    or self.perekrestok_category or self.perekrestok_menu or any(field_modes)
                    or self.retry_prices or self.repair_price_evidence or self.max_pages!=1 or self.max_requests<1
                    or len({entry.queue_id for entry in self.magnolia_batch})!=len(self.magnolia_batch)):
                raise ValueError('Укажите разные позиции «Магнолии» и бюджет одного пакета.')
            self.max_requests = min(self.max_requests,10)
        if self.lenta_batch is not None:
            if (self.queue_id is not None or self.expected_last_attempt is not None or self.lenta_category
                    or self.magnolia_batch or self.magnolia_categories or self.globus_categories or self.globus_discovery
                    or self.perekrestok_category or self.perekrestok_menu or any(field_modes)
                    or self.retry_prices or self.repair_price_evidence or self.max_pages!=1 or self.max_requests<1
                    or len({entry.queue_id for entry in self.lenta_batch})!=len(self.lenta_batch)):
                raise ValueError('Укажите разные разделы «Ленты» и бюджет одного задания.')
            self.max_requests = min(self.max_requests,LENTA_PAGE_REQUESTS)
        if (self.perekrestok_category or self.perekrestok_menu) and (
                self.perekrestok_category and self.perekrestok_menu
                or self.magnolia_categories or self.globus_categories or self.globus_discovery
                or self.queue_id is not None or self.retry_prices or self.repair_price_evidence
                or self.expected_last_attempt is not None or any(field_modes) or self.max_pages != 1):
            raise ValueError('Запустите чтение меню или первой страницы «Перекрёстка» отдельной операцией очереди.')
        if self.globus_discovery and (self.globus_categories or self.magnolia_categories
                or self.queue_id is not None or self.retry_prices or self.repair_price_evidence
                or self.expected_last_attempt is not None or any(field_modes)):
            raise ValueError('Автоматический поиск разделов «Глобуса» запускается отдельной операцией очереди.')
        if self.globus_categories and (self.magnolia_categories or self.queue_id is not None or self.retry_prices
                                       or self.repair_price_evidence or self.expected_last_attempt is not None
                                       or any(field_modes)):
            raise ValueError('Укажите либо категории «Глобуса», либо другую операцию очереди.')
        if self.magnolia_categories and (self.queue_id is not None or self.retry_prices
                                         or self.repair_price_evidence or self.expected_last_attempt is not None
                                         or any(field_modes)):
            raise ValueError('Укажите либо категории «Магнолии», либо продолжение или проверку цен.')
        if any(field_modes) and (sum(field_modes)>1 or not self.queue_id or self.retry_prices or self.repair_price_evidence):
            raise ValueError('Для проверки полей укажите позицию очереди и одну сеть.')
        if self.magnolia_field_sku is not None:
            if (self.magnolia_field_limit != 1 or self.expected_last_attempt is None
                    or not isfinite(self.expected_last_attempt) or self.expected_last_attempt <= 0
                    or self.max_pages != 1 or self.max_requests < 1):
                raise ValueError('Для точной карточки «Магнолии» укажите версию позиции очереди и лимит одной карточки.')
            self.max_requests = min(self.max_requests,8)
        if self.globus_field_generation is not None and self.globus_field_limit is None:
            raise ValueError('Поколение каталога указывается при проверке полей «Глобуса».')
        if (self.x5_field_limit is None) != (self.x5_field_generation is None):
            raise ValueError('Для проверки полей «Пятёрочки» укажите лимит и поколение адресной выдачи.')
        if (self.perekrestok_label_limit is None) != (self.perekrestok_label_generation is None):
            raise ValueError('Для проверки КБЖУ «Перекрёстка» укажите лимит и поколение адресной выдачи.')
        if self.amwine_photo_recover and self.amwine_photo_limit is None:
            raise ValueError('Для поиска ссылок на фото «Ароматного мира» укажите лимит карточек.')
        if self.amwine_photo_limit is not None or self.amwine_nutrition_limit is not None:
            if (self.expected_last_attempt is None or not isfinite(self.expected_last_attempt)
                    or self.expected_last_attempt <= 0 or self.max_pages != 1 or self.max_requests < 1):
                raise ValueError('Для проверки полей «Ароматного мира» укажите версию позиции очереди и бюджет чтения.')
            request_cap = 6 if self.amwine_photo_recover or self.amwine_nutrition_limit is not None else 4
            self.max_requests = min(self.max_requests, request_cap)
        if self.winelab_photo_limit is not None:
            if (self.expected_last_attempt is None or not isfinite(self.expected_last_attempt)
                    or self.expected_last_attempt<=0 or self.max_pages!=1 or self.max_requests<1):
                raise ValueError('Укажите версию прохода и бюджет проверки фото «ВинЛаба».')
            self.winelab_photo_limit = self.max_requests = min(self.max_requests,self.winelab_photo_limit)
        return self

    @model_serializer(mode='wrap')
    def serialize_request(self, handler):
        payload = handler(self)
        if not self.repair_price_evidence:
            # Keep the fingerprint of saved cursor attempts from before this mode.
            payload.pop('repair_price_evidence',None)
        if self.magnolia_categories is None:
            payload.pop('magnolia_categories',None)
        if self.magnolia_batch is None:
            payload.pop('magnolia_batch',None)
        if self.globus_categories is None:
            payload.pop('globus_categories',None)
        if self.lenta_category is None:
            payload.pop('lenta_category',None)
        if self.lenta_batch is None:
            payload.pop('lenta_batch',None)
        if self.lenta_field_limit is None:
            payload.pop('lenta_field_limit',None)
        if self.lenta_field_sku is None:
            payload.pop('lenta_field_sku',None)
        if self.perekrestok_category is None:
            payload.pop('perekrestok_category',None)
        if self.perekrestok_menu is None:
            payload.pop('perekrestok_menu',None)
        if not self.globus_discovery:
            payload.pop('globus_discovery',None)
        if self.magnolia_field_limit is None:
            payload.pop('magnolia_field_limit',None)
        if self.magnolia_field_sku is None:
            payload.pop('magnolia_field_sku',None)
        if self.globus_field_limit is None:
            payload.pop('globus_field_limit',None)
        if self.globus_field_generation is None:
            payload.pop('globus_field_generation',None)
        if self.x5_field_limit is None:
            payload.pop('x5_field_limit',None)
            payload.pop('x5_field_generation',None)
        if self.perekrestok_label_limit is None:
            payload.pop('perekrestok_label_limit',None)
            payload.pop('perekrestok_label_generation',None)
        if self.amwine_photo_limit is None:
            payload.pop('amwine_photo_limit',None)
        if self.winelab_photo_limit is None:
            payload.pop('winelab_photo_limit',None)
        if not self.amwine_photo_recover:
            payload.pop('amwine_photo_recover',None)
        if self.amwine_nutrition_limit is None:
            payload.pop('amwine_nutrition_limit',None)
        return payload


def install(app,engine,jobs):
    router=APIRouter(prefix='/api')
    lenta_photo_lock = asyncio.Lock()
    @router.get('/source-policies')
    async def policies():
        from .preferences import source_policy,EXCLUDED_SALES_CHANNELS
        return {'sources':{s['id']:source_policy(s['id'], s) for s in engine.sources()},
                'excluded_sales_channels':sorted(EXCLUDED_SALES_CHANNELS)}
    @router.get('/shopping-capabilities')
    async def capabilities():
        return {'saved_lists':True,'quantity_comparison':True,'basket_max_stores':3,'basket_max_candidates':12,
            'personal_preferences':True,'alternatives':'Только уже найденные товары с явными обязательными признаками',
            'selected_refresh':{'krasnoe_beloe':'native_mobile','pyaterochka':'direct','perekrestok':'exact_sku_selected_store_search','magnit':'magnit_in_store','ozon_fresh':'selected_address','dixy':'exact_article_selected_store','lenta':'exact_sku_pickup','magnolia':'exact_product_selected_pickup','globus':'exact_sku_selected_store'},
            'selected_refresh_max_items':50,'selected_refresh_async':True,'notification_delivery':'durable_outbox_with_user_receipt',
            'pagination':list(SUPPORTED_SOURCES),'review_texts':['krasnoe_beloe','ozon_fresh','magnit','perekrestok'],
            'rating_only':['pyaterochka'],
            'review_texts_when_published':['pyaterochka'],
            'catalog_scopes':{'dixy':'Страницы поискового индекса сети, затем свежие цены точных артикулов выбранного магазина. Неподтверждённые артикулы видны отдельно; полнота ассортимента филиала не гарантируется.',
                'fixprice':'Запрос «категория Кондитерские изделия» выбирает раздел по названию из проверенного меню филиала. Путь раздела также подходит. /api/catalog-progress?fixprice_store_id=… показывает дочитанные разделы текущего меню. Цены, КБЖУ и наличие по данным продавца учитываются отдельно.',
                'bristol':'Запрос «категория 135» или точное название выбирает раздел из меню филиала. «Категория 367» читает детское питание, «категория 477» — сладости из раздела «Для детей». Сводка по меню доступна в /api/catalog-progress?bristol_store_id=…. Если размер выдачи не опубликован, достижение её конца не даёт процента покрытия.',
                'amwine':'Запросы «категория шоколада», «категория снеки», «категория продукты» и «категория безалкогольные напитки» читают официальные разделы выбранных филиалов. Очередь дочитывает список и отдельно сохраняет числовую цену и статус наличия, опубликованный в карточке. Физический остаток неизвестен.',
                'lenta':'Очередь читает официальное меню и адресные списки категорий самовывоза. Итог категории относится к опубликованным страницам выбранного филиала.',
                'magnolia':'Запрос «категория Молоко» или путь раздела выбирает опубликованную категорию. Очередь читает страницы самовывоза выбранного филиала. Конец списка фиксируется отдельно. Процент рассчитывается только при опубликованном числе товаров.',
                'globus':'Очередь читает опубликованные разделы выбранного филиала. Сводка меню доступна в /api/catalog-progress?globus_store_id=…. Онлайн-статусы и физическое наличие учитываются отдельно.'},
            'remaining_gaps':{'pyaterochka_review_texts':'Чтение API подключено; у шести проверенных творогов/напитков источник сообщает reviews_count=0. Тексты самой Пятёрочки пока не наблюдались.',
                'dixy_store_assortment':'В контрольном проходе раздела чтение списка товаров получило HTTP 403. Постраничный поиск сверяет индекс сети с адресными карточками.',
                'other_selected_refresh':'Точечное обновление остальных источников пока не подключено'},
            'budgets':{'time_seconds':[10,300],'adapter_requests':[1,1000],'cancellation_preserves_completed_sources':True,
                'note':'Автоматическая загрузка ресурсов страницы изолированным браузером не входит в счётчик HTTP/API-запросов адаптера'},
            'catalog_category_queue':{'magnit':{'endpoint':'/api/promotion-scan-jobs/start',
                                               'request_field':'snapshot_next_categories',
                                               'field_audit_mode':'snapshot_automatic_details',
                                               'max_batch_categories':8},
                                      'pyaterochka':{'endpoint':'/api/catalog-queue/continue',
                                                     'field_audit_limit':'x5_field_limit',
                                                     'field_generation':'x5_field_generation'},
                                      'perekrestok':{'endpoint':'/api/catalog-queue/continue',
                                                     'request_field':'perekrestok_category',
                                                     'menu_field':'perekrestok_menu',
                                                     'refresh_completed_field':'refresh_completed',
                                                     'field_audit_limit':'perekrestok_label_limit',
                                                     'field_generation':'perekrestok_label_generation'},
                                      'lenta':{'endpoint':'/api/catalog-queue/continue','request_field':'lenta_category',
                                               'menu_when_category_id_omitted':True,'field_audit_limit':'lenta_field_limit',
                                               'field_audit_sku':'lenta_field_sku',
                                               'category_batch':'lenta_batch','max_batch_categories':LENTA_BATCH_SIZE},
                                      'amwine':{'endpoint':'/api/catalog-queue/continue',
                                                'field_audit_limit':'amwine_photo_limit',
                                                'field_audit_recover':'amwine_photo_recover',
                                                'nutrition_audit_limit':'amwine_nutrition_limit'},
                                      'winelab':{'endpoint':'/api/catalog-queue/continue',
                                                 'field_audit_limit':'winelab_photo_limit'},
                                      'magnolia':{'endpoint':'/api/catalog-queue/continue','request_field':'magnolia_categories',
                                                   'max_selectors':12,'all_published_field':'all_published',
                                                   'category_batch':'magnolia_batch','max_batch_categories':3,
                                                   'field_audit_limit':'magnolia_field_limit'},
                                      'globus':{'endpoint':'/api/catalog-queue/continue','request_field':'globus_categories',
                                                'discovery_field':'globus_discovery',
                                                'max_explicit_paths':12,'omitted_paths':'all_supported_menu_paths',
                                                'read_scopes':['category_path','promotion_group'],
                                                'field_audit_limit':'globus_field_limit'}},
            'background_only':True,'model_calls_on_search':False}

    async def checked(call):
        try:
            result=call()
            return await result if hasattr(result,'__await__') else result
        except SelectionConflict as e:raise HTTPException(409,str(e)) from None
        except ValueError as e:raise HTTPException(400,str(e)) from None

    @router.post('/search-jobs/{job_id}/cancel')
    async def cancel(job_id:str):return await jobs.cancel(job_id)

    @router.post('/shopping-lists')
    async def save(request:SaveList):return await checked(lambda:engine.shopping.save_list(engine,request))

    @router.get('/shopping-lists')
    async def lists():return {'lists':[engine.shopping.list_view(r['id']) for r in engine.shopping.read('lists')]}

    @router.get('/shopping-lists/{list_id}')
    async def get_list(list_id:str):return await checked(lambda:engine.shopping.list_view(list_id))

    @router.delete('/shopping-lists/{list_id}')
    async def delete_list(list_id:str):return engine.shopping.delete('lists',list_id)

    @router.patch('/shopping-lists/{list_id}')
    async def edit_list(list_id:str,request:EditList):
        return await checked(lambda:engine.shopping.edit_list(list_id,request))

    @router.post('/shopping-lists/{list_id}/import-choices')
    async def import_choices(list_id:str,request:PortableChoices):
        if request.list_id!=list_id:
            raise HTTPException(400,'Это отметки другого списка')
        try:
            current=engine.shopping.read('lists',list_id)
        except ValueError as exc:
            raise HTTPException(404,str(exc)) from None
        by_id={row['id']:row for row in current['items']}
        defaults={'selected':True,'purchased':False,'quantity':1,'priority':2}
        names={'selected':'selected','purchased':'purchased','quantity':'quantities','priority':'priorities'}
        edit=EditList()
        skipped={}
        unchanged=[]
        for key,change in request.changes.items():
            row=by_id.get(key)
            fields=change.fields.model_dump(exclude_none=True)
            if row is None:
                skipped[key]='removed'
            elif all(value==row.get(name,defaults[name]) for name,value in fields.items()):
                unchanged.append(key)
            elif change.version!=row.get('version',0):
                skipped[key]='newer_choice_on_mac'
            else:
                edit.versions[key]=change.version
                for name,value in fields.items():
                    getattr(edit,names[name])[key]=value
        if edit.versions:
            await checked(lambda:engine.shopping.edit_list(list_id,edit))
        return {'applied':list(edit.versions),'unchanged':unchanged,'skipped':skipped}

    @router.post('/shopping-lists/{list_id}/undo')
    async def undo_list(list_id:str,request:UndoList):
        return await checked(lambda:engine.shopping.undo_list(list_id,request.version))

    async def run_refresh(request):
        data=engine.shopping.read('lists',request.list_id);known={x['id'] for x in data['items']}
        if request.item_ids is not None and not set(request.item_ids).issubset(known):raise ValueError('Нет такой позиции в списке')
        selected=[x for x in data['items'] if x.get('selected',True) and not x.get('purchased',False) and (request.item_ids is None or x['id'] in request.item_ids)]
        skipped=[{'id':x['id'],'reason':reason} for x in selected
                 if (reason:=purchase_mode_issue(x['offer'],request.purchase_mode))]
        skip_ids={x['id'] for x in skipped}
        selected=[x for x in selected if x['id'] not in skip_ids]
        if not selected:return {'status':'no_matching_channel' if skipped else 'empty_selection','items':[],'skipped':skipped,'list':engine.shopping.list_view(request.list_id)}
        persisted=False
        def persist(offset,rows):
            nonlocal persisted
            def change(latest):
                by_id={x['id']:x for x in latest['items']}
                for original,row in zip(selected[offset:],rows):
                    item=by_id.get(original['id'])
                    if item is None:continue
                    item.setdefault('original_offer',item['offer'])
                    item['refresh_status']=row['status'];item['last_refresh_at']=row['checked_at']
                    if row['current']:item['offer']=row['current']
                latest['route_stale']=True
            engine.shopping.mutate_list(request.list_id,change)
            persisted=True
        result=await refresh(engine,[Offer.model_validate(x['offer']) for x in selected],SearchRequest.model_validate(data['request']),budget_seconds=max(1,request.budget_seconds-2),on_batch=persist)
        # Also supports readers returning a completed batch without callbacks.
        if not persisted:persist(0,result['items'])
        good=[Offer.model_validate(r['current']) for r in result['items'] if r['current'] and r['status']=='refreshed']
        result['search_id']=save_refresh_snapshot(data['request'],good)
        result['list']=engine.shopping.list_view(request.list_id)
        result['skipped']=skipped
        return result

    list_jobs=SearchJobs(run_refresh,capacity=2,storage_path=engine.transport.runtime/'shopping-jobs.sqlite3')
    app.state.shopping_refresh_jobs=list_jobs

    @router.post('/shopping-lists/{list_id}/refresh')
    async def refresh_list(list_id:str,request:RefreshList):
        engine.shopping.read('lists',list_id)
        return await checked(lambda:list_jobs.start(RefreshListJob(list_id=list_id,**request.model_dump()),wait_seconds=0))

    @router.get('/shopping-refresh-jobs/{job_id}')
    async def poll_refresh(job_id:str):return await list_jobs.poll(job_id,wait_seconds=5)

    @router.get('/background-status')
    async def background_status():
        managers={'search':jobs,'selected':list_jobs,'continuations':app.state.cursor_jobs}
        for name,attribute in {'wishlist':'wishlist_jobs','promotions':'promotion_jobs',
                               'fallbacks':'fallback_jobs','reviews':'item_review_jobs'}.items():
            if manager:=getattr(app.state,attribute,None):
                managers[name]=manager
        return {'background_only':True,'headless_workers_limit':1,'running_jobs':{name:sum(not j.task.done() for j in manager.jobs.values()) for name,manager in managers.items()},
                'resumed_jobs':{name:sum(not j.task.done() and bool(j.progress.get('resumed')) for j in manager.jobs.values())
                                for name,manager in managers.items()},
                'job_results_retained_days':7,'selected_priority':'ahead_of_queued_discovery_without_interrupting_running_work'}

    def save_refresh_snapshot(request,offers):
        if not offers:return None
        sources=list(dict.fromkeys(o.source for o in offers))
        req=SearchRequest.model_validate(request).model_copy(update={'sources':sources,'pyaterochka_store':None})
        rows=[SourceResult(source=s,status='partial',offers=[o for o in offers if o.source==s],stores=[o.store for o in offers if o.source==s and o.store],message='Только выбранные позиции') for s in sources]
        return engine._save_snapshot(req,rows)

    @router.post('/search/{search_id}/refresh-selected')
    async def refresh_selected(search_id:str,request:RefreshRequest):
        async def run():
            snapshot=engine._get_snapshot(search_id)
            old=[resolve(snapshot,r) for r in request.items]
            result=await refresh(engine,old,snapshot.request,budget_seconds=request.budget_seconds)
            good=[Offer.model_validate(r['current']) for r in result['items'] if r['current'] and r['status']=='refreshed']
            result['search_id']=save_refresh_snapshot(snapshot.request.model_dump(),good)
            return result
        return await checked(run)

    @router.post('/search/{search_id}/lenta-photo-audits')
    async def lenta_photo_audit(search_id: str, request: LentaPhotoAuditRequest):
        async def run():
            snapshot = engine._get_snapshot(search_id)
            offers = [resolve(snapshot, reference) for reference in request.items]
            if (not all(photo_identity(offer) for offer in offers)
                    or len({offer.store.id for offer in offers}) != 1
                    or len({offer.id for offer in offers}) != len(offers)):
                raise ValueError('Выберите разные точные товары из одного филиала самовывоза «Ленты».')
            if lenta_photo_lock.locked():
                return {'status':'busy','retailer_requests':0,'items':{}}
            async with lenta_photo_lock:
                return await audit_lenta_photos(engine,offers,gallery=request.gallery)
        return await checked(run)

    @router.post('/search/{search_id}/quantity')
    async def quantity(search_id:str,request:Need):return await checked(lambda:quantity_comparison(engine,search_id,request))

    @router.post('/search/{search_id}/basket')
    async def basket(search_id:str,request:BasketRequest):return await checked(lambda:optimize(engine,search_id,request))

    @router.post('/search/{search_id}/alternatives')
    async def alternatives(search_id:str,request:AlternativeRequest):return await checked(lambda:find(engine,search_id,request))

    @router.get('/search/{search_id}/continuations')
    async def continuations(search_id:str):return await checked(lambda:{'pages':options(engine._get_snapshot(search_id)),'supported_sources':list(SUPPORTED_SOURCES)})

    @router.post('/search/{search_id}/continue')
    async def continuation(search_id:str,request:ContinueRequest):return await checked(lambda:more(engine,search_id,request))

    async def queue_magnolia_categories(plan):
        from .background_maintenance import read_status
        from .catalog_queue import CURSOR_FAILURE_COOLDOWN
        from .preferences import sales_scope_allowed

        if not sales_scope_allowed('magnolia','direct'):
            return {'status':'excluded_channel'}
        req=SearchRequest(query='категория',location=plan.location,sources=['magnolia'])
        async with engine.search_lock:
            runtime=engine.transport.runtime
            pause=max(read_status(runtime).get('source_paused_until',{}).get('magnolia',0),
                      engine.catalog_queue.source_retry_after('magnolia'))
            if pause>time.time():
                return {'status':'backoff','retry_after':pause}
            try:
                store, categories, menu=await Magnolia(engine.transport).plan_categories(req,plan.store_id,plan.selectors)
                queued=engine.catalog_queue.register_magnolia_categories(req,store,categories,menu)
            except BudgetExceeded:
                return {'status':'request_budget'}
            except httpx.HTTPStatusError as error:
                reason, evidence=category_http_failure(error,'category_menu_unavailable')
                if reason=='rate_limited':
                    pause=max(time.time()+CURSOR_FAILURE_COOLDOWN,evidence['read_failure'].get('retry_after',0))
                    engine.catalog_queue.pause_source('magnolia',pause)
                return {'status':reason,**evidence}
            except (httpx.RequestError,ValueError) as error:
                reason=str(error) if isinstance(error,ValueError) else ''
                if reason not in {'category_not_in_published_menu','category_title_ambiguous','category_branch_changed',
                                   'category_menu_unverified','category_menu_hierarchy_unverified','category_menu_changed'}:
                    reason='context_unverified'
                return {'status':reason}
        return {'status':'categories_queued','store_id':store.id,'categories':queued,
                'published_navigation_count':len(menu),'full_assortment_verified':False}

    async def queue_globus_categories(plan):
        from .background_maintenance import read_status
        from .budget import current_budget
        from .catalog_queue import CURSOR_FAILURE_COOLDOWN
        from .globus_catalog import NAVIGATION_REQUESTS, inspect_navigation
        from .preferences import sales_scope_allowed
        from .providers import store_model

        if not sales_scope_allowed('globus','direct'):
            return {'status':'excluded_channel'}
        req=SearchRequest(query='категория',location=plan.location,sources=['globus'])
        async with engine.search_lock:
            queue=engine.catalog_queue
            pause=max(read_status(engine.transport.runtime).get('source_paused_until',{}).get('globus',0),
                      queue.source_retry_after('globus'))
            if pause>time.time():
                return {'status':'backoff','retry_after':pause}
            if (budget := current_budget.get()) and budget.remaining() < NAVIGATION_REQUESTS:
                return {'status':'request_budget'}
            report=await inspect_navigation(engine.transport,plan.store_id,charge_parent=True)
            if report.get('status')!='observed':
                reason=report.get('error_code') or 'globus_navigation_unverified'
                evidence={key:report[key] for key in ('http_status','retry_after','request_budget') if key in report}
                if reason in {'http_forbidden','rate_limited','network_blocked','needs_login'}:
                    pause=max(time.time()+CURSOR_FAILURE_COOLDOWN,evidence.get('retry_after',0))
                    queue.pause_source('globus',pause)
                    evidence['retry_after']=pause
                return {'status':reason,**evidence}
            store=store_model(plan.store_id,report['store_name'],report.get('store_address'),
                              report.get('store_latitude'),report.get('store_longitude'),req)
            if not store.address or store.distance_m is None:
                return {'status':'globus_store_not_verified'}
            try:
                categories=queue.register_globus_categories(req,store,report,plan.paths)
            except ValueError as error:
                return {'status':str(error)}
        return {'status':'categories_queued','store_id':store.id,'categories':categories,
                'menu':queue.globus_menu_progress(store.id),'request_budget':report['request_budget']}

    async def run_cursor(request):
        from .continuation import retry_prices
        from .progress import current_progress
        if request.magnolia_batch:
            from .magnolia_batch import read_category_batch
            return await read_category_batch(engine,request.magnolia_batch,request.budget_seconds)
        if request.perekrestok_category:
            from .perekrestok_progress import start_category
            return await start_category(engine,request.perekrestok_category,request.budget_seconds)
        if request.perekrestok_menu:
            from .perekrestok_menu import discover_categories
            return await discover_categories(engine,request.perekrestok_menu,request.budget_seconds)
        if request.globus_discovery:
            from .globus_discovery import discover_globus_categories
            return await discover_globus_categories(engine,idle_only=request.idle_only)
        if request.magnolia_categories:
            return await queue_magnolia_categories(request.magnolia_categories)
        if request.globus_categories:
            return await queue_globus_categories(request.globus_categories)
        if request.lenta_category:
            from .lenta_catalog import start
            return await start(engine,request.lenta_category,request.budget_seconds)
        if request.lenta_batch:
            from .lenta_batch import read_category_batch
            return await read_category_batch(engine,request.lenta_batch,request.budget_seconds)
        if request.lenta_field_limit is not None:
            from .lenta_category_fields import audit_fields
            if lenta_photo_lock.locked():
                return {'status':'busy','retailer_requests':0}
            async with lenta_photo_lock:
                return await audit_fields(engine,request.queue_id,request.lenta_field_limit,
                                          expected_last_attempt=request.expected_last_attempt,
                                          target_sku=request.lenta_field_sku)
        if request.magnolia_field_limit is not None:
            from .magnolia_fields import audit_fields
            return await audit_fields(engine,request.queue_id,request.magnolia_field_limit,
                expected_last_attempt=request.expected_last_attempt,idle_only=request.idle_only,
                target_sku=request.magnolia_field_sku)
        if request.globus_field_limit is not None:
            from .globus_fields import audit_fields
            return await audit_fields(engine,request.queue_id,request.globus_field_limit,
                expected_last_attempt=request.expected_last_attempt,expected_generation=request.globus_field_generation,
                idle_only=request.idle_only)
        if request.x5_field_limit is not None:
            from .x5_fields import audit_fields
            return await audit_fields(engine,request.queue_id,request.x5_field_limit,
                expected_last_attempt=request.expected_last_attempt,expected_generation=request.x5_field_generation,
                budget_seconds=request.budget_seconds,idle_only=request.idle_only)
        if request.perekrestok_label_limit is not None:
            from .perekrestok_field_audit import audit_labels
            return await audit_labels(engine,request.queue_id,request.perekrestok_label_limit,request.budget_seconds,
                expected_last_attempt=request.expected_last_attempt,expected_generation=request.perekrestok_label_generation,
                idle_only=request.idle_only)
        if request.amwine_photo_limit is not None:
            from .amwine_photo_audit import audit_photos
            recovery = {'recover': True} if request.amwine_photo_recover else {}
            return await audit_photos(engine,request.queue_id,request.amwine_photo_limit,request.budget_seconds,
                expected_last_attempt=request.expected_last_attempt,idle_only=request.idle_only,**recovery)
        if request.amwine_nutrition_limit is not None:
            from .amwine_photo_audit import audit_nutrition
            return await audit_nutrition(engine,request.queue_id,request.amwine_nutrition_limit,request.budget_seconds,
                expected_last_attempt=request.expected_last_attempt,idle_only=request.idle_only)
        if request.winelab_photo_limit is not None:
            from .winelab_photo_audit import audit_photos
            return await audit_photos(engine,request.queue_id,request.winelab_photo_limit,request.budget_seconds,
                                      expected_last_attempt=request.expected_last_attempt,idle_only=request.idle_only)
        if request.queue_id and request.expected_last_attempt is not None and not (current_progress.get() or {}).get('resumed'):
            try:
                expected = engine.catalog_queue.get(request.queue_id)
            except ValueError:
                return {'status':'cursor_expired'}
            if expected['last_attempt'] != request.expected_last_attempt:
                return {'status':'cursor_already_advanced'}
        if request.retry_prices and request.repair_price_evidence:
            return {'status':'price_check_modes_conflict'}
        if request.retry_prices or request.repair_price_evidence:
            if request.queue_id is None:
                return {'status':'price_retry_requires_cursor'}
            return await retry_prices(engine,request.queue_id,request.budget_seconds,
                                      repair_evidence=request.repair_price_evidence,
                                      expected_last_attempt=request.expected_last_attempt)
        from .wishlist import Wishlist
        from .catalog_queue import (cursor_in_sales_scope, cursor_position, lenta_refresh_due, magnolia_refresh_due,
                                    magnolia_refresh_work, perekrestok_cursor_eligible, perekrestok_refresh_due)
        from .perekrestok_progress import menu_candidate_cursor_scope, refresh_completed_cursor, start_menu_candidate
        from .background_maintenance import read_status
        from .progress import save_progress
        progress=current_progress.get()
        origin=(progress or {}).get('catalog_origin')
        queue=engine.catalog_queue
        if origin:
            row = None
            for key in dict.fromkeys((origin['id'],origin['canonical_id'])):
                try:
                    row = queue.get(key)
                    break
                except ValueError:
                    continue
            if row is None:
                return {'status':'cursor_expired'}
            following=cursor_position(row['state'],following=True)
            origin_attempt = origin.get('last_attempt',origin.get('category_last_attempt'))
            if (following!=origin['position'] or (origin.get('globus_generation') is not None
                    and row['state'].get('globus_generation') != origin['globus_generation'])
                    or (origin_attempt is not None and row['last_attempt'] != origin_attempt)):
                queue.project_depth()
                return {'status':'cursor_already_advanced','next_position':following,
                        'message':'Версия прохода изменилась. Очередь продолжится с сохранённой позиции.'}
        elif request.queue_id:
            row=queue.get(request.queue_id)
        else:
            wanted={(x['original']['source'],str((x['original'].get('store') or {}).get('id')))
                    for x in Wishlist(engine.transport.runtime).selected()}
            row=queue.next(wanted,read_status(engine.transport.runtime))
        if not row:return {'status':'no_pending_pages'}
        if not cursor_in_sales_scope(row):
            return {'status':'excluded_channel', 'message':'Канал сохранён в истории и исключён из чтения.'}
        if not perekrestok_cursor_eligible(row['state']):
            return {'status':'category_not_in_latest_menu'}
        if row.get('retry_after',0)>time.time():return {'status':'backoff','retry_after':row['retry_after']}
        req=SearchRequest.model_validate(row['request']);state=row['state']
        candidate = menu_candidate_cursor_scope(state)
        if progress is not None and not origin:
            progress['catalog_origin']={'id':row['id'],'canonical_id':queue.key(state,req),
                                        'position':cursor_position(state,following=True),'last_attempt':row['last_attempt']}
            if row['source']=='globus':
                progress['catalog_origin']['globus_generation'] = state['globus_generation']
            if save:=save_progress.get():
                save()
        if candidate:
            return await start_menu_candidate(engine,row,request.budget_seconds)
        if (refresh := perekrestok_refresh_due(row)) is not None and refresh <= time.time():
            return await refresh_completed_cursor(engine,row,request.budget_seconds)
        magnolia_due = magnolia_refresh_due(row)
        continuation_options = {'expected_last_attempt':row['last_attempt']}
        if magnolia_due is not None and magnolia_due<=time.time():
            continuation_options['refresh_magnolia'] = True
        if (lenta_due := lenta_refresh_due(row)) is not None and lenta_due<=time.time():
            continuation_options['refresh_lenta'] = True
        sid=engine._save_snapshot(req,[SourceResult(source=row['source'],status='partial',browser_evidence={'pagination':[state]})])
        return await more(engine,sid,ContinueRequest(source=row['source'],store_id=(state.get('store') or {}).get('id'),query=state['query'],
            max_pages=1 if magnolia_refresh_work(row) else request.max_pages,
            budget_seconds=max(10,request.budget_seconds-2),yield_at_page_boundary=True),
            **continuation_options)
    cursor_jobs=SearchJobs(run_cursor,capacity=1,storage_path=engine.transport.runtime/'cursor-jobs.sqlite3',
                           resume_model=QueueRequest,diagnostics_path=engine.transport.runtime/'cursor-job-errors.json')
    app.state.cursor_jobs=cursor_jobs
    @app.get('/catalog-progress')
    async def progress_page():
        from fastapi.responses import HTMLResponse
        from pathlib import Path
        return HTMLResponse(Path(__file__).with_name('catalog_progress.html').read_text(),headers={'Cache-Control':'no-store'})

    @router.get('/catalog-progress')
    async def catalog_progress(fixprice_store_id: str | None = None, bristol_store_id: str | None = None,
                               globus_store_id: str | None = None, dixy_store_id: str | None = None,
                               pyaterochka_store_id: str | None = None, perekrestok_store_id: str | None = None,
                               magnolia_store_id: str | None = None, lenta_store_id: str | None = None):
        from collections import Counter
        import time
        from .background_maintenance import INTERVAL_SECONDS, read_status
        from .coverage_journal import load_journal
        from .catalog_progress import CatalogProgress, pass_key
        from .catalog_queue import (DIXY_STORE_CHANNELS, can_retry_prices, cursor_channel, cursor_in_sales_scope,
                                    cursor_position, perekrestok_cursor_eligible, price_retry_backoff, queue_by_source,
                                    queue_status as count_queue, scheduled_at)
        from .deep_catalog import branch_matches
        from .lenta_catalog import category_id as lenta_category_id
        from .perekrestok_progress import category_cursor_scope, menu_candidate_cursor_scope, refresh_anchor
        from .preferences import sales_scope_allowed
        saved_rows=engine.catalog_queue.rows()
        rows=[row for row in saved_rows if cursor_in_sales_scope(row)]
        runtime = engine.transport.runtime
        background = read_status(runtime)
        branches = load_journal(runtime / 'coverage-observations.json')['branches']
        pending=[]
        perekrestok_refreshes={}
        protected_refreshes={}
        for row in rows:
            saved=row['state']
            if cursor_channel(saved)=='direct' and saved.get('magnolia_refresh'):
                path = saved['magnolia_category']['path']
                protected_refreshes[pass_key(row['source'],saved['store']['id'],'direct',saved['query'],path)] = row
            if saved.get('lenta_refresh') and (category := lenta_category_id(saved)) is not None:
                key = pass_key('lenta',saved['store']['id'],cursor_channel(saved),saved['query'],str(category))
                protected_refreshes[key] = row
            finished = (row['status']=='complete' and not row.get('unresolved_ids')
                        and not saved.get('am_article_resolution_failures'))
            if saved.get('globus_in_menu') is False or not perekrestok_cursor_eligible(saved) or finished:
                continue
            retry=row.get('price_retry')
            if retry:
                retry={**retry,'retry_after':price_retry_backoff(retry)}
            store_id = (saved.get('store') or {}).get('id')
            branch = branches.get(f"{row['source']}:{store_id}", {})
            channel = cursor_channel(saved)
            if (channel=='direct' and row['status'] in {'pending','paused'} and saved.get('perekrestok_refresh_from')
                    and (scope := category_cursor_scope(saved))):
                perekrestok_refreshes[pass_key(row['source'],store_id,channel,'',scope)] = row
            price = branch.get('last_price_example') or {}
            if row['source'] == 'dixy' and channel in DIXY_STORE_CHANNELS:
                price_channel = 'direct' if channel == 'dixy_http_store' else channel
                price = ((branch.get('last_prices_by_channel') or {}).get(price_channel)
                         or (price if price.get('sales_channel') == price_channel else {}))
            if not sales_scope_allowed(row['source'], price.get('sales_channel')):
                price = {}
            next_attempt = scheduled_at(row, background, retry_prices=row['status']=='complete')
            candidate = saved['perekrestok_category'] if menu_candidate_cursor_scope(saved) else None
            pending.append({'source':row['source'],'store':saved.get('store'),
                'selected_address':saved.get('selected_address'),'channel':channel,
                'query':saved['query'],'next_position':cursor_position(saved,following=True),
                **({'published_category':saved['magnolia_category']} if saved.get('magnolia_category') else {}),
                **({'amwine_next_listing_page':saved['am_listing_next_page']}
                   if row['source']=='amwine' and saved.get('am_listing_next_page') is not None else {}),
                **({'amwine_unresolved_articles':len(saved['am_article_resolution_failures'])}
                   if saved.get('am_article_resolution_failures') else {}),
                **({'category_candidate':candidate,'menu_observed_at':saved['menu_observed_at']} if candidate else {}),
                'remaining_rows':row.get('remaining_rows'),'unresolved_products':len(row.get('unresolved_ids',[])),
                'unresolved_products_from_prior_days':row['unresolved_products_from_prior_days'],
                'unresolved_price_reasons':dict(Counter(row['unresolved_reasons'].get(sku,'reason_not_recorded')
                                                        for sku in row.get('unresolved_ids',[]))),
                'queue_id':row['id'],'can_retry_prices':can_retry_prices(row),'price_retry':retry,
                'status':row['status'],'last_error':row.get('last_error'),'last_attempt':row['last_attempt'],
                'last_stop_reason':row.get('last_error') or saved.get('stop_reason'),
                'last_read_failure':saved.get('read_failure'),
                'last_price_at':None if candidate else price.get('observed_at'),'next_attempt_after':next_attempt or None})
        last_tick = background.get('last_tick_at')
        progress=CatalogProgress(runtime)
        saved_passes=progress.rows()
        passes=[p for p in saved_passes if sales_scope_allowed(p['source'], p['channel'])]
        for observed in passes:
            if (refresh_pending := observed.get('refresh_pending')) is None:
                continue
            if observed['source'] in {'magnolia','lenta'}:
                cursor = protected_refreshes.get(observed['key'])
                saved = cursor['state'] if cursor else {}
                refresh = saved.get(f"{observed['source']}_refresh") or {}
                if (not cursor or refresh['from_started_at']!=observed['started_at']
                        or refresh['generation']!=refresh_pending['generation']
                        or cursor_position(saved,following=True)!=refresh_pending['next_offset']
                        or saved['read_at']!=refresh_pending['observed_at']
                        or cursor['unique_products_read']!=refresh_pending['observed_skus']
                        or not branch_matches(saved['store'],observed['store'])):
                    observed.pop('refresh_pending')
                elif cursor['status']=='complete':
                    refresh_pending['ended_without_publication'] = True
                continue
            cursor = perekrestok_refreshes.get(observed['key'])
            saved = cursor['state'] if cursor else {}
            if (not cursor or saved.get('perekrestok_refresh_from') != refresh_anchor(observed['published_category'])
                    or saved['perekrestok_category'].get('generation') != refresh_pending['generation']
                    or saved['next_offset'] != refresh_pending['next_offset']
                    or saved['read_at'] != refresh_pending['observed_at']
                    or cursor['unique_products_read'] != refresh_pending['observed_skus']
                    or not branch_matches(saved['store'],observed['store'])):
                observed.pop('refresh_pending')
        x5_rows = [row for row in rows if row['source']=='pyaterochka' and
                   (pyaterochka_store_id is None or (row['state'].get('store') or {}).get('id')==pyaterochka_store_id)]
        x5_details = engine.catalog_queue.x5_detail_progress(x5_rows,include_records=pyaterochka_store_id is not None)
        result={'passes':passes,'pending_reads':pending,'x5_details':x5_details,
                'excluded_history':{'passes':len(saved_passes)-len(passes),'cursors':len(saved_rows)-len(rows)},
                'sources':queue_by_source(rows),'target_age_hours':24,
                'queue_counters':count_queue(rows,background,time.time()),
                'background_maintenance':background,
                'maintenance_overdue': bool(last_tick and time.time()-last_tick>3*INTERVAL_SECONDS),
                'note':'Процент показывает глубину прочитанной выдачи. Неподтверждённые цены сохраняются в очереди после смены дня.'}
        if fixprice_store_id is not None:
            result['fixprice_menu']=progress.fixprice_menu_progress(fixprice_store_id) if sales_scope_allowed('fixprice','direct') else None
        if bristol_store_id is not None:
            result['bristol_menu']=progress.bristol_menu_progress(bristol_store_id) if sales_scope_allowed('bristol','direct') else None
        if globus_store_id is not None:
            result['globus_menu']=(engine.catalog_queue.globus_menu_progress(globus_store_id,passes=passes)
                                   if sales_scope_allowed('globus','direct') else None)
        if magnolia_store_id is not None:
            result['magnolia_menu']=(engine.catalog_queue.magnolia_menu_progress(magnolia_store_id,rows,passes)
                                     if sales_scope_allowed('magnolia','direct') else None)
        if lenta_store_id is not None:
            from .lenta import PICKUP_CHANNEL
            from .lenta_catalog import menu_progress
            result['lenta_menu'] = (menu_progress(engine.catalog_queue.path,lenta_store_id,passes,time.time())
                                    if sales_scope_allowed('lenta',PICKUP_CHANNEL) else None)
        if perekrestok_store_id is not None:
            result['perekrestok_menu']=(engine.catalog_queue.perekrestok_menu_progress(perekrestok_store_id)
                                      if sales_scope_allowed('perekrestok','direct') else None)
        if dixy_store_id is not None:
            from .dixy_category_access import CHANNEL, category_access_signals
            result['dixy_category_access'] = (category_access_signals(progress.path,dixy_store_id)
                                             if sales_scope_allowed('dixy',CHANNEL) else [])
            result['dixy_branch_coverage'] = [row for row in progress.dixy_branch_coverage(dixy_store_id)
                                              if sales_scope_allowed('dixy',row['channel'])]
            result['dixy_price_retries'] = [row for row in progress.dixy_price_retries(dixy_store_id)
                                            if sales_scope_allowed('dixy',row['channel'])]
            result['dixy_card_retries'] = [row for row in progress.dixy_card_retries(dixy_store_id)
                                           if sales_scope_allowed('dixy',row['channel'])]
        return result

    @router.get('/catalog-queue')
    async def queue_status(summary_only:bool=False):
        import time
        from .background_maintenance import read_status
        from .catalog_queue import cursor_in_sales_scope,queue_by_source,queue_status as count_queue
        saved_rows=engine.catalog_queue.rows()
        rows=[row for row in saved_rows if cursor_in_sales_scope(row)]
        counts=count_queue(rows,read_status(engine.transport.runtime),time.time())
        return {**counts,'full_assortment_verified':False,'excluded_cursor_count':len(saved_rows)-len(rows),
                **({} if summary_only else {'cursors':rows,'sources':queue_by_source(rows)}),
                'note':'Страницы и артикулы считаются за текущий день по Москве. Позиции продолжения и неподтверждённые цены сохраняются между днями.'}
    @router.post('/catalog-queue/continue')
    async def continue_queue(request:QueueRequest, attempt_key:AttemptKey=None):
        try:
            existing = cursor_jobs.attempt_job(request, attempt_key)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        if request.idle_only and not existing:
            managers=(jobs, list_jobs, cursor_jobs, getattr(app.state,'wishlist_jobs',None),
                      getattr(app.state,'promotion_jobs',None))
            if engine.search_lock.busy or any(
                not job.task.done() for manager in managers if manager is not None for job in manager.jobs.values()
            ):
                return {'status':'busy'}
        return await cursor_jobs.start_http(request,attempt_key=attempt_key)
    @router.get('/catalog-queue/jobs/{job_id}')
    async def queue_poll(job_id:str):return await cursor_jobs.poll(job_id,wait_seconds=5)

    @router.get('/taste-preferences')
    async def tastes():return {'preferences':engine.shopping.read('tastes')}

    @router.post('/taste-preferences')
    async def save_taste(request:TasteRequest):return await checked(lambda:engine.shopping.save_taste(engine,request))

    @router.delete('/taste-preferences/{preference_id}')
    async def delete_taste(preference_id:str):return engine.shopping.delete('tastes',preference_id)

    app.include_router(router)
