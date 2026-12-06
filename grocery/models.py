from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator
from .location_settings import ZONE_SETTINGS

HOME = ZONE_SETTINGS['home']

SearchLimit = Annotated[int, Field(ge=1, le=100, description="Количество разных товаров в выдаче: от 1 до 100.")]
PyaterochkaStore = Annotated[str, Field(pattern=r'^(nearby|[A-Z0-9]{4})$', description='nearby или SAP-код филиала из результата поиска')]
DixyStoreId = Annotated[str, Field(strict=True, pattern=r'^[1-9][0-9]{0,11}$',
                                   description='ID филиала из официального справочника «Дикси»')]
KB_STORE_ID_PATTERN = r'^(mobile:)?[1-9][0-9]{0,11}$'
KBStoreId = Annotated[str, Field(strict=True, pattern=KB_STORE_ID_PATTERN,
                                description='ID филиала из справочника «Красного & Белого»')]
WINELAB_STORE_ID_PATTERN = r'^[A-Z][0-9]{3}$'
WinelabStoreId = Annotated[str, Field(strict=True, pattern=WINELAB_STORE_ID_PATTERN,
                                     description='Код филиала из справочника «ВинЛаба»')]


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Location(BaseModel):
    address: str = HOME['address']
    latitude: float = Field(default=HOME['latitude'], ge=-90, le=90, validate_default=True)
    longitude: float = Field(default=HOME['longitude'], ge=-180, le=180, validate_default=True)
    source: str = HOME['source']
    radius_m: int = Field(default=HOME['radius_m'], ge=100, le=20000, validate_default=True)


class SearchRequest(BaseModel):
    query: str = Field(min_length=2, max_length=150)
    mode: Literal["price", "nutrition", "balanced"] = "balanced"
    location: Location = Field(default_factory=Location)
    limit: SearchLimit = 15
    per_source_limit: int = Field(default=40, ge=10, le=100)
    sources: list[str] | None = None
    pyaterochka_store: PyaterochkaStore | None = None
    dixy_store_id: DixyStoreId | None = None
    kb_store_id: KBStoreId | None = None
    winelab_store_id: WinelabStoreId | None = None

    @model_validator(mode="after")
    def validate_exact_store(self):
        if self.dixy_store_id and (self.pyaterochka_store or 'dixy' not in (self.sources or [])):
            raise ValueError('Для выбора филиала «Дикси» добавьте dixy в sources и уберите выбор филиала «Пятёрочки».')
        if self.kb_store_id and (self.sources != ['krasnoe_beloe'] or self.pyaterochka_store or self.dixy_store_id):
            raise ValueError('Для точного филиала К&Б укажите только krasnoe_beloe в sources.')
        if self.winelab_store_id and self.sources != ['winelab']:
            raise ValueError('Для точного филиала «ВинЛаба» укажите только winelab в sources.')
        if self.pyaterochka_store and self.sources not in (None, ["pyaterochka"]):
            raise ValueError("Для выбора конкретной Пятёрочки укажите только эту сеть.")
        if self.catalog_offset and (not self.pyaterochka_store or self.pyaterochka_store=='nearby'):
            raise ValueError('Смещение страницы допустимо только для одного филиала Пятёрочки.')
        return self
    exclude: list[str] = Field(default_factory=list)
    max_price_per_kg: float | None = Field(default=None, gt=0)
    max_kcal: float | None = Field(default=None, ge=0)
    min_protein: float | None = Field(default=None, ge=0)
    min_fiber: float | None = Field(default=None, ge=0)
    allow_loyalty: bool = False
    quantity: int = Field(default=1, ge=1, le=100)
    # Price and stock are read again unless the caller explicitly permits a cache.
    refresh: bool = True
    verified_only: bool = True
    # Compare the catalog of a selected store/address, without checkout conditions.
    catalog_only: bool = True
    # Used only by the bounded multi-category collector, never by a retailer query.
    match_queries: list[str] = Field(default_factory=list, max_length=12)
    purpose: Literal['general', 'daily', 'sweets', 'gifts'] = 'general'
    budget_seconds: int = Field(default=180, ge=10, le=300)
    max_requests: int = Field(default=300, ge=1, le=1000)
    catalog_offset: int = Field(default=0, ge=0, le=10000)

    @model_serializer(mode='wrap')
    def serialize_request(self, handler):
        payload = handler(self)
        # Keep the fingerprint of saved searches without an exact selector.
        for field in ('dixy_store_id', 'kb_store_id', 'winelab_store_id'):
            if getattr(self, field) is None:
                payload.pop(field, None)
        return payload


class DealsRequest(SearchRequest):
    query: str = 'Выгодные покупки'
    queries: list[Annotated[str, Field(min_length=2, max_length=150)]] = Field(
        default_factory=lambda: ['творог', 'йогурт', 'индейка', 'тунец', 'ягоды', 'шоколад'], min_length=1, max_length=12)
    sources: list[str] = Field(default_factory=lambda: ['pyaterochka', 'magnit', 'perekrestok'], min_length=1, max_length=6)
    purpose: Literal['general', 'daily', 'sweets', 'gifts'] = 'general'
    limit: SearchLimit = 100
    per_source_limit: int = Field(default=24, ge=10, le=40)
    budget_seconds: int = Field(default=180, ge=20, le=300)


class RecompareRequest(BaseModel):
    """Only ranking preferences can change without fetching the catalog again."""
    model_config = ConfigDict(extra="forbid")
    mode: Literal["price", "nutrition", "balanced"] | None = None
    quantity: int | None = Field(default=None, ge=1, le=100)
    allow_loyalty: bool | None = None
    purpose: Literal['general', 'daily', 'sweets', 'gifts'] | None = None


class Nutrition(BaseModel):
    # All values are per 100 g OR per 100 ml, explicitly specified by basis.
    basis: Literal["100g", "100ml", "unknown"] = "unknown"
    kcal: float | None = Field(default=None, ge=0)
    protein: float | None = Field(default=None, ge=0)
    fat: float | None = Field(default=None, ge=0)
    carbs: float | None = Field(default=None, ge=0)
    fiber: float | None = Field(default=None, ge=0)
    ranges: dict[str, list[float]] = Field(default_factory=dict)
    evidence: str | None = None
    mass_scope: Literal['as_sold', 'edible', 'unknown'] = 'unknown'


class Store(BaseModel):
    id: str
    name: str
    address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    distance_m: int | None = None
    distance_kind: str = "straight_line"
    opening_hours: dict | None = None


class DeliveryQuote(BaseModel):
    # Display-only conditions from the service, not the payable shipping charge
    # for this offer/quantity. Only delivery_fee_rub enters checkout arithmetic.
    quote_context: Literal["service_conditions", "cart"] = "service_conditions"
    eta_text: str | None = Field(default=None, max_length=200)
    quoted_at: str | None = None
    quoted_cart_total_rub: float | None = Field(default=None, ge=0)
    courier_fee_rub: float | None = Field(default=None, ge=0)
    robot_fee_rub: float | None = Field(default=None, ge=0)
    robot_available: bool | None = None
    free_delivery_from_rub: float | None = Field(default=None, ge=0)


class QuantityPromotion(BaseModel):
    price_rub: float = Field(gt=0)
    minimum_quantity: int = Field(ge=2, le=100)
    condition: str
    requires_loyalty: bool = False
    bundle_total_rub: float | None = Field(default=None, gt=0)
    valid_until: str | None = None


class WeightPromotion(BaseModel):
    price_rub_per_kg: float = Field(gt=0, allow_inf_nan=False)
    minimum_weight_g: int = Field(gt=0, strict=True)
    condition: str


class Offer(BaseModel):
    id: str
    source: str
    sales_channel: str = "direct"
    catalog_product_id: str | None = None
    name: str
    gtin: str | None = Field(default=None, pattern=r'^\d{8,14}$')
    gtin_verified: bool = False
    package_revision: str | None = None
    brand: str | None = None
    edible_amount_g: float | None = Field(default=None, gt=0)
    edible_amount_evidence: str | None = None
    ingredients: str | None = None
    ingredients_observed_at: str | None = None
    bank_price_rub: float | None = Field(default=None, gt=0)
    bank_price_condition: str | None = None
    url: str | None = None
    live_catalog_url: str | None = Field(default=None, description='Карточка с фото и описанием товара; сравнение свежих цен филиалов по отдельной кнопке.')
    price_rub: float = Field(gt=0)
    regular_price_rub: float | None = None
    # A crossed-out reference is not a verified current payable price.
    price_is_reference_only: bool = False
    price_audience: Literal["public", "personal"] = "public"
    price_valid_until: str | None = None
    price_condition: str | None = None
    requires_loyalty: bool = False
    quantity_promotion: QuantityPromotion | None = None
    weight_promotion: WeightPromotion | None = None
    applied_min_quantity: int | None = Field(default=None, ge=2)
    single_price_rub: float | None = Field(default=None, gt=0)
    single_requires_loyalty: bool | None = None
    amount: float | None = Field(default=None, gt=0)
    amount_unit: Literal["g", "ml", "piece", "unknown"] = "unknown"
    price_basis: Literal["package", "kg", "liter", "piece"] = "package"
    unit_price: float | None = None
    unit_price_unit: Literal["kg", "liter", "piece"] | None = None
    nutrition: Nutrition = Field(default_factory=Nutrition)
    store: Store | None = None
    # A nearby map marker alone does not verify the product's store context.
    store_context_verified: bool = False
    price_context_method: str | None = None
    catalog_context_verified: bool = False
    catalog_verified_address: str | None = None
    evidence_urls: list[str] = Field(default_factory=list)
    fulfillment: Literal["pickup", "delivery", "delivery_candidate", "catalog"] = "catalog"
    stock: float | None = None
    stock_observed_at: str | None = None
    stock_evidence: str | None = None
    availability: Literal["confirmed", "unavailable", "unknown"] = "unknown"
    delivery_address_verified: bool = False
    delivery_verified_address: str | None = None
    delivery_fee_rub: float | None = Field(default=None, ge=0)
    minimum_order_rub: float | None = Field(default=None, ge=0)
    delivery_quote: DeliveryQuote | None = None
    observed_at: str = Field(default_factory=now)
    cache_hit: bool = False
    warnings: list[str] = Field(default_factory=list)
    metrics: dict = Field(default_factory=dict)

    @model_validator(mode='after')
    def restore_magnit_multipack_size(self):
        if (self.source == 'magnit' and self.sales_channel == 'magnit_in_store'
                and self.price_basis == 'package' and self.amount is not None):
            from .normalize import legacy_multipack_total

            if total := legacy_multipack_total(self.name,self.amount,self.amount_unit):
                self.amount = total
                self.unit_price = round(self.price_rub * 1000 / total,2)
                self.unit_price_unit = 'kg' if self.amount_unit == 'g' else 'liter'
        return self


class SourceResult(BaseModel):
    source: str
    error_code: str | None = None
    status: Literal["ok", "partial", "error", "needs_login", "network_blocked", "disabled", "unsupported_region"]
    offers: list[Offer] = Field(default_factory=list)
    # Addressed prices read from an exact card but outside the visible query results.
    catalog_price_evidence: list[Offer] = Field(default_factory=list, exclude=True)
    stores: list[Store] = Field(default_factory=list)
    price_conflicts: list[dict] = Field(default_factory=list)
    message: str = ""
    truncated: bool = False
    observed_at: str = Field(default_factory=now)
    elapsed_ms: int = 0
    cache_hit: bool = False
    data_age_seconds: float | None = None
    read_method: Literal["api", "native_browser", "agent_browser", "pomerado", "access_check"] = "api"
    # Filled only by the browser-observation validator; no cookies or account data.
    browser_evidence: dict = Field(default_factory=dict)
