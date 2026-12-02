"""Address/store catalog evidence without courier, checkout or stock guarantees."""
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .browser_results import BrowserProduct, safe_url
from .models import Offer, SourceResult, Store
from .normalize import clean, distance, finalize_offer
from .ranking import normalized_address


class CatalogObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str
    query: str
    scope: Literal["delivery", "store"]
    selected_address: str | None = None
    selected_store: Store | None = None
    store_identity_basis: Literal["native", "mapped_address"] = "native"
    page_url: str
    captured_at: datetime
    context_evidence: str = Field(min_length=3, max_length=800)
    products: list[BrowserProduct] = Field(max_length=100)
    no_matches_evidence: str | None = None
    truncated: bool = True


def validate_catalog(observation: CatalogObservation, req):
    if clean(observation.query).casefold() != clean(req.query).casefold():
        raise ValueError("Wrong catalog query")
    captured = observation.captured_at
    if captured.tzinfo is None or not -30 <= (datetime.now(timezone.utc) - captured).total_seconds() <= 300:
        raise ValueError("Catalog observation is not current")
    page = safe_url(observation.page_url, observation.source)
    if observation.source == "ozon_fresh":
        from urllib.parse import parse_qs, urlparse
        if parse_qs(urlparse(page).query).get("miniapp") != ["supermarket"]:
            raise ValueError("Ozon Fresh scope required")
    store = observation.selected_store
    if observation.scope == "delivery":
        if normalized_address(observation.selected_address) != normalized_address(req.location.address):
            raise ValueError("Selected catalog address differs from the requested building")
    else:
        if not store or not store.id or not store.address or store.latitude is None or store.longitude is None:
            raise ValueError("Selected store requires its identifier, address and coordinates")
        if observation.store_identity_basis == "mapped_address":
            from .nearby import nearby_inventory
            mapped = next((row for row in nearby_inventory()["stores"]
                           if row["source"] == observation.source and row["id"] == store.id), None)
            if not mapped or normalized_address(mapped.get("address")) != normalized_address(store.address):
                raise ValueError("Selected address does not match the mapped branch")
            if distance(mapped["latitude"], mapped["longitude"], store.latitude, store.longitude) > 30:
                raise ValueError("Store coordinates do not match the mapped branch")
        store.distance_m = distance(req.location.latitude, req.location.longitude, store.latitude, store.longitude)
    if not observation.products and not clean(observation.no_matches_evidence):
        raise ValueError("Empty catalog needs an explicit no-match observation")
    offers, ids = [], set()
    for row in observation.products:
        if row.id in ids:
            raise ValueError("Duplicate product")
        ids.add(row.id)
        url = safe_url(row.url, observation.source)
        # Catalog membership is sufficient; do not turn it into a stock promise.
        availability = "unavailable" if row.available is False else "unknown"
        offer = Offer(id=row.id, source=observation.source, name=clean(row.name), url=url,
            price_rub=row.price_rub, amount=row.amount, amount_unit=row.amount_unit,
            price_basis=row.price_basis, requires_loyalty=row.requires_loyalty, nutrition=row.nutrition,
            store=store, store_context_verified=observation.scope == "store",
            catalog_context_verified=True,
            catalog_verified_address=clean(observation.selected_address) if observation.scope == "delivery" else None,
            fulfillment="delivery_candidate" if observation.scope == "delivery" else "pickup",
            availability=availability, observed_at=captured.astimezone(timezone.utc).isoformat(),
            evidence_urls=[page, url], warnings=row.notes + ["Цена из выбранного каталога; наличие и условия оформления заказа не проверялись."])
        if observation.scope == "store" and observation.store_identity_basis == "mapped_address":
            offer.evidence_urls += mapped["evidence_urls"]
            offer.warnings.append("Адрес выбран на официальном сайте; идентификатор и координаты точки взяты из районного реестра карты, не из внутреннего API магазина.")
        offers.append(finalize_offer(offer))
    return SourceResult(source=observation.source, status="partial", read_method="pomerado", offers=offers,
        stores=[store] if store else [], truncated=observation.truncated,
        observed_at=captured.astimezone(timezone.utc).isoformat(),
        message="Каталог выбранного магазина/адреса. Без проверки тарифа, срока доставки и оформления заказа.",
        browser_evidence={"page_url": page, "selected_address": observation.selected_address,
                          "scope": observation.scope, "store_identity_basis": observation.store_identity_basis, "context_evidence": clean(observation.context_evidence)})
