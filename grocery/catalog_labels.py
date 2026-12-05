"""Read exact product labels without refreshing trade observations."""
from datetime import datetime, timezone
import math
import re


X5_BASIS_URL = re.compile(r"https://5ka-cdn\.x5static\.net/_next/static/chunks/pages/product/[A-Za-z0-9_%.-]+\.js")


LABEL_SCOPES = {
    "pyaterochka": {"x5_store_product_detail"},
    "perekrestok": {"general_product_detail", "selected_store_product_detail", "perekrestok_product_label"},
    "globus": {"globus_product_label", "globus_package_photo_label"},
    "dixy": {"general_product_detail", "dixy_product_label"},
    "magnit": {"magnit_package_photo_label"},
    "magnolia": {"selected_store_product_detail", "magnolia_product_label"},
    "lenta": {"lenta_product_label", "lenta_published_product_nutrition", "lenta_public_catalog_product_label",
              "lenta_manufacturer_catalog_product_label"},
}


def supports_product_fields(source, sales_channel):
    if source == 'magnit':
        return sales_channel == 'magnit_in_store'
    if source == 'lenta':
        from .lenta import PICKUP_CHANNEL
        return sales_channel == PICKUP_CHANNEL
    return (source in LABEL_SCOPES
            and (sales_channel == 'direct' or source == 'dixy' and sales_channel == 'dixy_web_store'))


def apply_product_labels(runtime, offers):
    sources = {offer.source for offer in offers if supports_product_fields(offer.source,offer.sales_channel)}
    if "pyaterochka" in sources:
        from .x5_field_store import X5ProductFields
        offers = X5ProductFields(runtime).apply_offers(offers)
    if "perekrestok" in sources:
        from .perekrestok_labels import PerekrestokLabels
        from .perekrestok_photos import PerekrestokPhotos
        offers = PerekrestokLabels(runtime).apply_offers(offers)
        offers = PerekrestokPhotos(runtime).apply_offers(offers)
    if "globus" in sources:
        from .globus_label_store import GlobusLabels
        offers = apply_globus_image_fields(runtime, GlobusLabels(runtime).apply_offers(offers))
    if "dixy" in sources:
        from .dixy_field_store import DixyProductFields
        offers = DixyProductFields(runtime).apply_offers(offers)
    if "magnit" in sources:
        offers = apply_magnit_package_fields(runtime, offers)
    if "magnolia" in sources:
        from .magnolia_field_store import MagnoliaProductFields
        offers = MagnoliaProductFields(runtime).apply_offers(offers)
    if "lenta" in sources:
        offers = apply_lenta_fields(runtime,offers)
    return offers


def apply_globus_image_fields(runtime, offers):
    from .globus_gallery import apply_gallery_photos
    from .globus_package_labels import apply_package_labels

    return apply_gallery_photos(runtime, apply_package_labels(runtime, offers))


def apply_magnit_package_fields(runtime, offers):
    from .magnit_package_labels import apply_package_labels
    from .models import Nutrition
    from .normalize import nutrition_energy_conflicts

    result = []
    for offer in apply_package_labels(runtime, offers):
        if (offer.source == 'magnit' and offer.sales_channel == 'magnit_in_store'
                and nutrition_energy_conflicts(offer.nutrition)):
            offer = offer.model_copy(update={
                'nutrition': Nutrition(),
                'warnings': [*offer.warnings, 'В карточке Магнита противоречат друг другу калорийность и БЖУ.'],
            })
        result.append(offer)
    return result


def apply_lenta_fields(runtime, offers):
    from .lenta_nutrition import LentaNutritionEvidence
    from .lenta_photos import LentaPhotos

    return LentaNutritionEvidence(runtime).apply_offers(LentaPhotos(runtime).apply_offers(offers))


def verified_label_origin(offer):
    origin = offer.metrics.get("nutrition_observation")
    if offer.source == 'pyaterochka':
        return _x5_label_origin(offer, origin)
    if (supports_product_fields(offer.source,offer.sales_channel) and offer.nutrition.basis != "unknown"
            and isinstance(origin, dict)
            and isinstance(scope := origin.get("scope"), str) and scope in LABEL_SCOPES.get(offer.source, ())
            and origin.get("observed_at") and origin.get("source_url")):
        return origin
    return None


def _x5_label_identity(offer):
    return {'sku':offer.id, 'name':offer.name, 'amount':offer.amount,
            'amount_unit':offer.amount_unit, 'store_id':offer.store.id}


def attach_x5_label_origin(offer, basis, source_url, observed_at, *, cache_hit=False):
    """Keep provenance after the caller has matched the store and variant."""
    if not offer.store or not isinstance(basis, dict) or basis.get('basis') != '100g':
        return
    origin = {'scope':'x5_store_product_detail', 'source_url':source_url, 'observed_at':observed_at,
              'cache_hit':cache_hit, 'basis_source_url':basis.get('evidence_url'),
              'identity':_x5_label_identity(offer)}
    if _x5_label_origin(offer, origin):
        offer.metrics['nutrition_observation'] = origin


def _x5_label_origin(offer, origin):
    if (not isinstance(origin, dict) or offer.source != 'pyaterochka' or offer.sales_channel != 'direct'
            or not offer.store_context_verified or not offer.store
            or offer.catalog_product_id != offer.id or not re.fullmatch(r'[0-9]+', offer.id)
            or offer.price_basis != 'package' or not offer.amount or offer.amount <= 0
            or offer.amount_unit not in {'g', 'ml', 'piece'} or offer.nutrition.basis != '100g'
            or origin.get('scope') != 'x5_store_product_detail'):
        return None
    expected_url = f'https://5d.5ka.ru/api/catalog/v2/stores/{offer.store.id}/products/{offer.id}'
    basis_url = origin.get('basis_source_url')
    if (origin.get('identity') != _x5_label_identity(offer) or origin.get('source_url') != expected_url
            or not isinstance(basis_url, str) or not X5_BASIS_URL.fullmatch(basis_url)):
        return None
    try:
        observed = datetime.fromisoformat(origin['observed_at'])
        if observed.tzinfo is None or observed > datetime.now(timezone.utc):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    values = [getattr(offer.nutrition, field) for field in ('kcal', 'protein', 'fat', 'carbs', 'fiber')]
    if not any(value is not None for value in values) or any(
            value is not None and (not math.isfinite(value) or value < 0) for value in values):
        return None
    return origin
