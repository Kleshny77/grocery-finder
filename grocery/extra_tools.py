"""Identical MCP interfaces for the service and its stdio proxy."""
from typing import Literal
import httpx
from mcp.types import ToolAnnotations
from .zones import location_for
from .models import SearchLimit


def install(mcp, ensure_server=None):
    def list_key(value):
        import re
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',value):raise ValueError('Неверный ID списка')
        return value
    async def call(path, payload=None, params=None, method=None):
        if ensure_server: ensure_server()
        async with httpx.AsyncClient(timeout=140) as client:
            response = await client.request(method or ('POST' if payload is not None else 'GET'),
                'http://127.0.0.1:8847' + path, json=payload, params=params)
            if response.status_code >= 400:
                return {'status': 'rejected', 'message': 'Проверьте параметры и срок действия поиска.'}
            return response.json()

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True))
    async def search_grocery_deals(queries: list[str], sources: list[str],
        purpose: Literal['general', 'daily', 'sweets', 'gifts'] = 'general',
        zone: Literal['home', 'pokra'] = 'home', radius_m: int | None = None,
        limit: SearchLimit = 100, allow_loyalty: bool = False, quantity: int = 1,
        exclude: list[str] | None = None, budget_seconds: int = 180, max_requests: int = 300) -> dict:
        """Разнообразная подборка: до 12 категорий и 6 явно выбранных сетей последовательно.
        Только свежие адресные каталоги. Цель: general — всё; daily — на каждый день;
        sweets — сладкое; gifts — подарки. Процент продавца отдельно от цен других сетей.
        При running продолжайте get_grocery_search с тем же job_id. Это не весь рынок.
        """
        return await call('/api/deals-jobs/start', {'queries': queries, 'sources': sources,
            'purpose': purpose, 'location': location_for(zone, radius_m).model_dump(), 'limit': limit,
            'allow_loyalty': allow_loyalty, 'quantity': quantity, 'exclude': exclude or [],
            'refresh': True, 'verified_only': True, 'catalog_only': True,
            'budget_seconds':budget_seconds,'max_requests':max_requests})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True))
    async def plan_grocery_walk(search_id: str, items: list[dict],
        max_distance_m: int = 8000, return_home: bool = True,
        start_zone: Literal["home", "pokra"] = "home") -> dict:
        """Пеший маршрут по выбранным покупкам из поиска не старше пяти минут.
        items: source, offer_id, store_id, sales_channel для каждой покупки.
        До шести магазинов; все выбранные товары обязательны. Остаток не гарантирован.
        Сервис маршрутизации получает только координаты начала и магазинов.
        """
        if len(search_id) != 32 or not all(c in '0123456789abcdef' for c in search_id):
            return {'status': 'rejected', 'message': 'Нужен search_id из завершённого поиска.'}
        return await call('/api/search/' + search_id + '/walk', {'items': items,
            'max_distance_m': max_distance_m, 'return_home': return_home, 'start_zone': start_zone})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def grocery_product_details(search_id: str, source: str, offer_id: str) -> dict:
        """Состав и маркировка выбранного товара из текущего поиска; неизвестное явно отмечено.
        Не выдаёт отсутствующие отзывы за проверенные и не обращается к магазинам повторно.
        """
        if len(search_id) != 32 or not all(c in '0123456789abcdef' for c in search_id):
            return {'status': 'rejected', 'message': 'Нужен search_id из завершённого поиска.'}
        return await call('/api/search/' + search_id + '/product', params={'source': source, 'offer_id': offer_id})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True))
    async def review_grocery_product(search_id: str, source: str, offer_id: str) -> dict:
        """По отдельному запросу читает оценки и до 20 текстов отзывов выбранного товара.
        Фоновый API/официальная карточка, без окон и модели. К&Б поддерживает также
        review_reference из unpriced_products вместо offer_id. Повтор в том же поиске
        использует сохранённое чтение с исходным observed_at. При несовпадении
        вкуса/упаковки или закрытом доступе сообщает пробел, не делает вывод о качестве.
        Доступные тексты отзывов передаются отдельной ограниченной выборкой; отсутствие текстов не заменяется выводом по рейтингу.
        """
        if len(search_id) != 32 or not all(c in '0123456789abcdef' for c in search_id):
            return {'status':'rejected','message':'Нужен search_id из завершённого поиска.'}
        return await call('/api/search/' + search_id + '/review', {}, params={'source':source,'offer_id':offer_id})

    def valid_id(value):
        if len(value)!=32 or any(c not in '0123456789abcdef' for c in value):
            raise ValueError('Нужен идентификатор из ответа сервиса.')
        return value

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
    async def grocery_shopping_capabilities()->dict:
        """Возможности списков, корзины, точечного обновления, продолжения страниц и отзывов.
        Явно перечисляет подключённые операции и оставшиеся ограничения без обхода магазинов.
        """
        return await call('/api/shopping-capabilities')

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=False))
    async def cancel_grocery_search(job_id:str)->dict:
        """Остановить выбранное общее задание. Сохраняет результаты законченных источников.
        Действует для всех клиентов с тем же job_id, не останавливает другие задания.
        """
        return await call('/api/search-jobs/'+valid_id(job_id)+'/cancel',{})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=False))
    async def save_grocery_list(search_id:str,items:list[dict],name:str='Покупки')->dict:
        """По просьбе пользователя сохранить выбранные товары локально. items: source,
        offer_id, store_id, sales_channel, quantity. Старые цены не становятся свежими.
        """
        return await call('/api/shopping-lists',{'search_id':valid_id(search_id),'items':items,'name':name})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
    async def grocery_saved_lists(list_id:str|None=None)->dict:
        """Прочитать сохранённые списки. needs_refresh означает устаревшую/непрочитанную цену."""
        return await call('/api/shopping-lists'+('/'+list_key(list_id) if list_id else ''))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=False))
    async def edit_grocery_list(list_id:str,name:str|None=None,quantities:dict|None=None,
                               remove_item_ids:list[str]|None=None,delete_list:bool=False,
                               selected:dict[str,bool]|None=None,purchased:dict[str,bool]|None=None,versions:dict[str,int]|None=None)->dict:
        """По явной просьбе изменить/удалить локальный список. quantities: ID строки -> упаковки.
        Не изменяет корзины магазинов и не оформляет заказ.
        """
        path='/api/shopping-lists/'+list_key(list_id)
        if versions is None and not delete_list:
            current=await call(path)
            versions={x['id']:x.get('version',0) for x in current.get('items',[])}
        return await call(path,method='DELETE') if delete_list else await call(path,
            {'name':name,'quantities':quantities or {},'remove_item_ids':remove_item_ids or [],'selected':selected or {},'purchased':purchased or {},'versions':versions or {}},method='PATCH')

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=True))
    async def refresh_grocery_selection(search_id:str,items:list[dict],budget_seconds:int=90)->dict:
        """Перепроверить до 20 конкретных товаров/филиалов перед прогулкой. items: source,
        offer_id, store_id, sales_channel. Без общего поиска; неподдерживаемые источники явно отмечены.
        """
        return await call('/api/search/'+valid_id(search_id)+'/refresh-selected',{'items':items,'budget_seconds':budget_seconds})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=True))
    async def refresh_grocery_list(list_id:str,item_ids:list[str]|None=None,budget_seconds:int=90)->dict:
        """Обновить цены выбранных строк сохранённого списка; сохраняет изменения и исходное время.
        До 50 выбранных некупленных позиций порциями по 20. При running продолжайте get_grocery_list_refresh.
        """
        result=await call('/api/shopping-lists/'+list_key(list_id)+'/refresh',{'item_ids':item_ids,'budget_seconds':budget_seconds})
        if result.get('status')=='running':result['next_tool']='get_grocery_list_refresh'
        return result

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
    async def get_grocery_list_refresh(job_id:str)->dict:
        """Продолжить обновление сохранённого списка по тому же job_id, без повторного запуска."""
        return await call('/api/shopping-refresh-jobs/'+valid_id(job_id))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
    async def compare_grocery_quantity(search_id:str,reference:dict,amount:float,unit:Literal['g','ml','piece','package'])->dict:
        """Стоимость нужного количества той же разновидности в найденных фасовках.
        Целые упаковки, мультиакции, избыток; без нового поиска. reference: source/offer_id/store_id/sales_channel.
        """
        return await call('/api/search/'+valid_id(search_id)+'/quantity',{'reference':reference,'amount':amount,'unit':unit})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=True))
    async def optimize_grocery_basket(search_id:str,needs:list[dict],max_stores:int=3,max_distance_m:int=6000,
        max_spend_rub:float|None=None,start_zone:Literal['home','pokra']='home',return_home:bool=True)->dict:
        """Сравнить общую корзину в 1–3 магазинах с пешеходной длиной. needs: reference
        (source/offer_id/store_id/sales_channel), amount, unit (g/ml/piece/package), fixed_store.
        До 12 потребностей и 12 кандидатов-магазинов, только найденные свежие предложения.
        Дорожному сервису передаются координаты начала и магазинов. Все покупки обязательны.
        """
        return await call('/api/search/'+valid_id(search_id)+'/basket',{'needs':needs,'max_stores':max_stores,
            'max_distance_m':max_distance_m,'max_spend_rub':max_spend_rub,'start_zone':start_zone,'return_home':return_home})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=True))
    async def continue_grocery_search(search_id:str,source:str|None=None,store_id:str|None=None,max_pages:int=1,query:str|None=None,budget_seconds:int=45)->dict:
        """Без source показывает подтверждённые следующие страницы. С source/store_id читает
        1–3 новые страницы выбранного магазина. Неподдерживаемая пагинация остаётся недоступной.
        """
        path='/api/search/'+valid_id(search_id)
        return await call(path+'/continuations') if source is None else await call(path+'/continue',
            {'source':source,'store_id':store_id,'max_pages':max_pages,'query':query,'budget_seconds':budget_seconds})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
    async def grocery_alternatives(search_id:str,reference:dict,category_query:str,must_include:list[str]|None=None,
        must_exclude:list[str]|None=None,max_kcal:float|None=None,min_protein:float|None=None,min_fiber:float|None=None)->dict:
        """Замены среди уже найденных товаров: отдельный список от точных совпадений.
        Обязательные признаки проверяются буквально по названию/составу; неизвестные КБЖУ не угадываются.
        """
        return await call('/api/search/'+valid_id(search_id)+'/alternatives',{'reference':reference,'category_query':category_query,
            'must_include':must_include or [],'must_exclude':must_exclude or [],'max_kcal':max_kcal,'min_protein':min_protein,'min_fiber':min_fiber})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=False))
    async def remember_grocery_preference(search_id:str,reference:dict,verdict:Literal['like','avoid'],
        scope:Literal['product','brand']='product',purpose:Literal['self','gifts','all']='self',note:str='')->dict:
        """Только по явной просьбе запомнить понравившийся/нежелательный товар или марку.
        Раздельно для себя и подарков; хранится локально и отменяется. Не делает вывод о качестве.
        """
        return await call('/api/taste-preferences',{'search_id':valid_id(search_id),'reference':reference,
            'verdict':verdict,'scope':scope,'purpose':purpose,'note':note})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
    async def grocery_preferences()->dict:
        """Показать явно сохранённые личные предпочтения."""
        return await call('/api/taste-preferences')

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=False))
    async def forget_grocery_preference(preference_id:str)->dict:
        """По просьбе отменить указанное личное предпочтение."""
        return await call('/api/taste-preferences/'+valid_id(preference_id),method='DELETE')
