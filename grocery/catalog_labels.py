"""Read exact product labels without refreshing trade observations."""

LABEL_SCOPES = {
    "perekrestok": {"general_product_detail", "selected_store_product_detail", "perekrestok_product_label"},
    "globus": {"globus_product_label"},
}


def apply_product_labels(runtime, offers):
    sources = {offer.source for offer in offers if offer.sales_channel == "direct"}
    if "perekrestok" in sources:
        from .perekrestok_labels import PerekrestokLabels
        offers = PerekrestokLabels(runtime).apply_offers(offers)
    if "globus" in sources:
        from .globus_label_store import GlobusLabels
        offers = GlobusLabels(runtime).apply_offers(offers)
    return offers


def verified_label_origin(offer):
    origin = offer.metrics.get("nutrition_observation")
    if (offer.sales_channel == "direct" and offer.nutrition.basis != "unknown" and isinstance(origin, dict)
            and isinstance(scope := origin.get("scope"), str) and scope in LABEL_SCOPES.get(offer.source, ())
            and origin.get("observed_at") and origin.get("source_url")):
        return origin
    return None
