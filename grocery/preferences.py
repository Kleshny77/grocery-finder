"""Persistent exclusions explicitly requested by the user."""

EXCLUDED_SALES_CHANNELS = frozenset({"yandex_eda"})
EXCLUDED_SOURCES = {
    "lavka": "Лавка исключена: анонимные цены не отражают цены аккаунта пользователя.",
    "metro": "METRO пока исключён пользователем: не хочет заказывать из этой сети.",
    "buhanka": "Буханка исключена по выбору пользователя: пекарню подключать не нужно.",
}
EDA_EXCLUSION_REASON = "Канал Яндекс Еды исключён пользователем из-за стоимости доставки. Прямые цены этой сети здесь не подключены."

DEFERRED_CONNECTION_SOURCES={
    'ermolino':'Ермолино','avoska':'Авоська','coolclever':'КуулКлевер','milti':'Милти','okolo':'Около',
    'dobryninsky':'Добрынинский',
}

CATALOG_SCOPES={
    'dixy':'Подсказки и страницы сетевого индекса с перепроверкой точного артикула в выбранном филиале. Полнота магазина не доказана.',
    'vkusvill':'Для физических филиалов доказаны только отдельные товары Базовой корзины. Остальной ассортимент не подтверждён.',
    'yarche':'Официальная лента акций филиала. При ограничении доступа отдельно проверяются акции Едадила. Обычный ассортимент и полка не подтверждены.',
    'u_palycha':'Цены предзаказа требуют подтверждения выбранного магазина. Публичный список наличия отдельного SKU хранится без цены филиала.',
    'lenta':'Цены онлайн-самовывоза точного филиала. Цены полки не подтверждены.',
    'krasnoe_beloe':'Только числовые цены точного филиала. Скрытая цена «Огонь» остаётся неизвестной.',
    'bristol':'Постраничный поиск точного филиала с сохранением позиции и числовых цен. Размер выдачи относится к запросу. Полка и КБЖУ остаются неизвестными.',
    'winelab':'Поиск самовывоза с проверкой выбранного филиала до и после чтения. Сохраняются обычные цены BASE. Глубина измеряется по запросу.',
    'pyaterochka':'Прямые страницы точного филиала; акции Едадила отдельно. Непрочитанные страницы не считаются полным ассортиментом.',
    'perekrestok':'Прямой адресный каталог и отдельные акции Едадила; полнота ассортимента не доказана.',
    'chizhik':'Опубликованные акции Едадила по сопоставленным магазинам. Обычные цены и ассортимент филиала не подтверждены.',
    'avokado':'Опубликованные акции Едадила для сопоставленных магазинов. Обычный ассортимент каждого партнёра неизвестен.',
    'fasol':'Опубликованные акции ценового региона по официальному справочнику участников. Обычные цены, ассортимент и полка магазина неизвестны.',
    'ozon_fresh':'Каталог Fresh выбранного адреса; цены банка отдельно от обычных. Полнота выдачи не доказана.',
    'globus':'Цена из первой страницы поиска подтверждённого гостевого магазина. Полка, полнота ассортимента и цены других форматов неизвестны.',
    'spar':'Справочные цены нативного поиска по коду магазина. Для адресного каталога требуется подтверждённый получатель до и после чтения.',
    'monetka':'Цены относятся к витрине хаба MM при совпадении ID в товарной строке. Физические магазины и доставка на выбранный дом проверяются отдельно.',
    'samokat':'Для адресной цены нужны подтверждённые дом и витрина склада. При отказе фоновой сессии актуальные цены неизвестны.',
    'kuper':'Подключён справочник продуктовых точек. Адресный каталог товаров и цены не подтверждены.',
    'local_shops':'Отдельные точки на карте. Нужна проверка оператора, формата и источника цен каждой точки.',
}

def sales_scope_allowed(source, channel):
    return source not in EXCLUDED_SOURCES and channel not in EXCLUDED_SALES_CHANNELS


def source_policy(source, info=None):
    info = info or {}
    excluded = source in EXCLUDED_SOURCES
    closed = info.get('service_closed') is True or info.get('access_mode') == 'closed'
    redirected = bool(info.get('alias_of')) or info.get('access_mode') == 'redirect'
    deferred = source in DEFERRED_CONNECTION_SOURCES
    active = not (excluded or deferred or closed or redirected)
    searchable = not (excluded or closed or info.get('excluded_by_user'))
    scope = ('excluded' if excluded else 'closed' if closed else 'redirected' if redirected
             else 'deferred' if deferred else 'required')
    return {'search_allowed':searchable, 'connection_required':active, 'coverage_scope':scope,
            'connection_deferred':deferred,'scheduled_discovery':active and searchable,
            'catalog_scope':CATALOG_SCOPES.get(source,'Объём прочитанного каталога указан в конкретном ответе; полнота не доказана.')}


def include_in_new_deals(offer):
    """Personal discovery preference. Exact product searches and wish checks are independent."""
    if offer.get('source') != 'magnit':
        return True
    name = (offer.get('store') or {}).get('name', '')
    store_type = ((offer.get('metrics') or {}).get('catalog_read') or {}).get('store_type')
    return name not in {'М.Косметик', 'Магнит Косметик'} and str(store_type) != '3'
