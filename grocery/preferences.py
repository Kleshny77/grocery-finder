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
}

CATALOG_SCOPES={
    'dixy':'Подсказки и страницы сетевого индекса с перепроверкой точного артикула в выбранном филиале. Полнота магазина не доказана.',
    'vkusvill':'Для физических филиалов доказаны только отдельные товары Базовой корзины. Остальной ассортимент не подтверждён.',
    'yarche':'Официальная лента акций филиала. При ограничении доступа отдельно проверяются акции Едадила. Обычный ассортимент и полка не подтверждены.',
    'u_palycha':'Цены предзаказа требуют подтверждения выбранного магазина. Публичный список наличия отдельного SKU хранится без цены филиала.',
    'lenta':'Цены онлайн-самовывоза точного филиала. Цены полки не подтверждены.',
    'krasnoe_beloe':'Только числовые цены точного филиала. Скрытая цена «Огонь» остаётся неизвестной.',
    'pyaterochka':'Прямые страницы точного филиала; акции Едадила отдельно. Непрочитанные страницы не считаются полным ассортиментом.',
    'perekrestok':'Прямой адресный каталог и отдельные акции Едадила; полнота ассортимента не доказана.',
    'chizhik':'Опубликованные акции Едадила по сопоставленным магазинам. Обычные цены и ассортимент филиала не подтверждены.',
    'avokado':'Опубликованные акции Едадила для сопоставленных магазинов. Обычный ассортимент каждого партнёра неизвестен.',
    'fasol':'Опубликованные акции ценового региона по официальному справочнику участников. Обычные цены, ассортимент и полка магазина неизвестны.',
    'ozon_fresh':'Каталог Fresh выбранного адреса; цены банка отдельно от обычных. Полнота выдачи не доказана.',
}

def source_policy(source):
    return {'search_allowed':source not in EXCLUDED_SOURCES,'connection_required':source not in EXCLUDED_SOURCES and source not in DEFERRED_CONNECTION_SOURCES,
            'connection_deferred':source in DEFERRED_CONNECTION_SOURCES,'scheduled_discovery':source not in EXCLUDED_SOURCES and source not in DEFERRED_CONNECTION_SOURCES,
            'catalog_scope':CATALOG_SCOPES.get(source,'Объём прочитанного каталога указан в конкретном ответе; полнота не доказана.')}


def include_in_new_deals(offer):
    """Personal discovery preference. Exact product searches and wish checks are independent."""
    if offer.get('source') != 'magnit':
        return True
    name = (offer.get('store') or {}).get('name', '')
    store_type = ((offer.get('metrics') or {}).get('catalog_read') or {}).get('store_type')
    return name not in {'М.Косметик', 'Магнит Косметик'} and str(store_type) != '3'
