"""Local product-bound Globus labels; never a source of prices or stock."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3

from .globus_nutrition import label_title, validated_nutrition
from .models import Nutrition
from .normalize import amount_from_name, assorted_product, clean


LABEL_SCOPE = "globus_product_label"
LABEL_SOURCE_URL = "https://digitalone.globus.ru/d1-front-bff/api-web/v1/catalog/pdp"
LABEL_MAX_AGE = timedelta(days=30)
SKU = re.compile(r"[A-Za-z0-9_]{1,48}")


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("globus_label_timestamp_required")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("globus_label_timestamp_timezone_required")
    return result.astimezone(timezone.utc)


def _time_key(value):
    return value.isoformat(timespec="microseconds")


def _identity(sku, name, path):
    from .product_links import globus_product_path
    if (not isinstance(sku, str) or not SKU.fullmatch(sku) or not sku.strip("0")
            or not isinstance(name, str) or not 1 <= len(name) <= 500):
        return None
    name = clean(name)
    canonical = globus_product_path(path)
    if name and canonical and not assorted_product(name):
        return sku, name.casefold(), canonical
    return None


def verified_detail_identity(attempt, read_at):
    if (not isinstance(attempt, dict) or attempt.get("source") != "globus"
            or attempt.get("sales_channel") != "direct" or attempt.get("scope") != LABEL_SCOPE
            or attempt.get("source_url") != LABEL_SOURCE_URL or attempt.get("status") not in {"observed","label_missing"}
            or attempt.get("selected_store_verified") is not True
            or not isinstance(store := attempt.get("selected_store_id"), str)
            or not re.fullmatch(r"[1-9][0-9]{0,11}", store)):
        return None
    identity = _identity(attempt.get("sku"), attempt.get("name"), attempt.get("product_path"))
    if (identity is None or attempt.get("returned_sku") != attempt.get("sku")
            or attempt.get("returned_product_path") != attempt.get("product_path")):
        return None
    if "returned_name" in attempt:
        if not isinstance(attempt["returned_name"], str) or label_title(attempt["returned_name"]) != label_title(attempt["name"]):
            return None
    observed = _timestamp(attempt["observed_at"])
    checked = _timestamp(attempt["context_checked_at"])
    if not observed <= checked <= read_at:
        return None
    return identity, observed


def label_record(attempt, read_at):
    if not isinstance(attempt, dict) or attempt.get("status") != "observed":
        return None
    if not (proof := verified_detail_identity(attempt, read_at)):
        return None
    identity, observed = proof
    label = validated_nutrition(attempt.get("nutrition"))
    return (*identity, attempt["observed_at"], _time_key(observed), label.model_dump_json(exclude_none=True))


def _offer_identity(offer):
    if offer.source != "globus" or offer.sales_channel != "direct" or offer.nutrition.basis != "unknown":
        return None
    identity = _identity(offer.catalog_product_id or offer.id, offer.name, offer.url)
    if identity is None:
        return None
    # A contradictory parsed package is not repaired by a cached label.
    amount, unit = amount_from_name(offer.name)
    if (amount is not None and offer.amount is not None
            and (amount, unit) != (offer.amount, offer.amount_unit)):
        return None
    return identity


def _without_unresolved_variant_fields(offer):
    if offer.source != "globus" or offer.sales_channel != "direct" or not assorted_product(offer.name):
        return offer
    fields = {"product_photo", "nutrition_observation"}
    if offer.nutrition == Nutrition() and fields.isdisjoint(offer.metrics):
        return offer
    return offer.model_copy(update={"nutrition": Nutrition(),
        "metrics": {key: value for key, value in offer.metrics.items() if key not in fields}})


class GlobusLabels:
    def __init__(self, runtime):
        self.path = Path(runtime) / "globus-labels.sqlite3"
        self.progress_path = self.path.with_name("catalog-progress.sqlite3")

    def publish(self, attempts):
        if not isinstance(attempts, (list, tuple)):
            return 0
        read_at = datetime.now(timezone.utc)
        records = []
        for attempt in attempts:
            try:
                record = label_record(attempt, read_at)
            except (KeyError, TypeError, ValueError):
                continue
            if record:
                records.append(record)
        if not records:
            return 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=0.1)) as db, db:
                self.path.chmod(0o600)
                db.execute("""CREATE TABLE IF NOT EXISTS labels(
                    sku TEXT NOT NULL, title TEXT NOT NULL, product_path TEXT NOT NULL,
                    observed_at TEXT NOT NULL, observed_utc TEXT NOT NULL, nutrition TEXT NOT NULL,
                    PRIMARY KEY(sku,title,product_path))""")
                return db.executemany("""INSERT INTO labels VALUES(?,?,?,?,?,?)
                    ON CONFLICT(sku,title,product_path) DO UPDATE SET
                        observed_at=excluded.observed_at, observed_utc=excluded.observed_utc,
                        nutrition=excluded.nutrition
                    WHERE excluded.observed_utc > labels.observed_utc""", records).rowcount
        except (OSError, sqlite3.Error):
            return 0

    def _queued_labels(self, skus, lower_key, read_at):
        labels = {}
        if not self.progress_path.is_file():
            return labels
        try:
            with closing(sqlite3.connect(self.progress_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                for start in range(0, len(skus), 200):
                    window = skus[start:start + 200]
                    placeholders = ",".join("?" for _ in window)
                    rows = db.execute(f"""SELECT f.sku,f.data FROM globus_field_observations f
                        JOIN passes p ON f.pass_key=p.key
                        AND f.generation=json_extract(p.data,'$.published_category.generation')
                        WHERE f.sku IN ({placeholders}) AND json_extract(p.data,'$.source')='globus'""",window)
                    for sku, data in rows:
                        try:
                            record = label_record(json.loads(data)["detail"], read_at)
                        except (KeyError, TypeError, ValueError):
                            continue
                        if record and record[0] == sku and record[4] >= lower_key:
                            identity, label = record[:3], record[3:]
                            if label[1] > (labels.get(identity) or ("", ""))[1]:
                                labels[identity] = label
        except (OSError, sqlite3.Error):
            pass
        return labels

    def apply_offers(self, offers):
        offers = [_without_unresolved_variant_fields(offer) for offer in offers]
        identities = [_offer_identity(offer) for offer in offers]
        skus = list(dict.fromkeys(identity[0] for identity in identities if identity))
        if not skus:
            return offers
        read_at = datetime.now(timezone.utc)
        lower = read_at - LABEL_MAX_AGE
        lower_key = _time_key(lower)
        found = self._queued_labels(skus, lower_key, read_at)
        if self.path.is_file():
            try:
                with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                    for start in range(0, len(skus), 200):
                        window = skus[start:start + 200]
                        placeholders = ",".join("?" for _ in window)
                        rows = db.execute(f"""SELECT sku,title,product_path,observed_at,observed_utc,nutrition
                            FROM labels WHERE sku IN ({placeholders}) AND observed_utc >= ? AND observed_utc <= ?""",
                            (*window, lower_key, _time_key(read_at)))
                        for row in rows:
                            identity, label = tuple(row[:3]), tuple(row[3:])
                            if label[1] > (found.get(identity) or ("", ""))[1]:
                                found[identity] = label
            except (OSError, sqlite3.Error):
                pass
        updated = []
        for offer, identity in zip(offers, identities, strict=True):
            saved = found.get(identity)
            if saved is not None:
                try:
                    observed_at, observed_utc, raw = saved
                    observed = _timestamp(observed_at)
                    if not lower <= observed <= read_at or _time_key(observed) != observed_utc:
                        raise ValueError("globus_label_timestamp_unverified")
                    label = validated_nutrition(json.loads(raw))
                except (TypeError, ValueError):
                    updated.append(offer)
                    continue
                evidence = {"scope": LABEL_SCOPE, "source_url": LABEL_SOURCE_URL,
                            "observed_at": observed_at, "cache_hit": True}
                offer = offer.model_copy(update={"nutrition": label,
                    "metrics": offer.metrics | {"nutrition_observation": evidence}})
            updated.append(offer)
        return updated

    def apply(self, offer):
        return self.apply_offers([offer])[0]
