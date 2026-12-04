"""Local exact-product labels, independent of price and stock observations."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
import re
import sqlite3

from .models import Nutrition
from .deep_catalog import kbju_complete
from .normalize import amount_from_name, clean
from .perekrestok import API, retail_weight_unit
from .ranking import normalized_address


LABEL_MAX_AGE = timedelta(days=30)
NUTRIENTS = ("kcal", "protein", "fat", "carbs", "fiber")
SKU = re.compile(r"[1-9][0-9]{0,13}")


def timestamp(value):
    time = datetime.fromisoformat(value)
    if time.tzinfo is None:
        raise ValueError("label_timestamp_timezone_required")
    return time.astimezone(timezone.utc)


def exact_identity(sku, title, *, weighted=False):
    if not isinstance(sku, str) or not SKU.fullmatch(sku) or not isinstance(title, str) or not 1 <= len(title) <= 500:
        return None
    title = clean(title)
    if weighted:
        # A separate storage key in the legacy non-null amount/unit columns.
        # This marker never becomes a package amount on the public offer.
        return (sku, title.casefold(), 0, "kg") if title else None
    amount, unit = amount_from_name(title)
    if amount is None or unit not in ("g", "ml", "piece"):
        return None
    return sku, title.casefold(), amount, unit


def branch_key(store_id, address):
    if not isinstance(store_id, str) or not SKU.fullmatch(store_id) or not isinstance(address, str):
        return None
    normalized = normalized_address(address)
    return json.dumps([store_id, normalized], ensure_ascii=False) if normalized else None


def observed_nutrition(value):
    label = Nutrition.model_validate(value, strict=True)
    values = [getattr(label, name) for name in NUTRIENTS]
    if label.basis == "unknown" or not any(value is not None for value in values):
        raise ValueError("label_nutrition_missing")
    if any(value is not None and not math.isfinite(value) for value in values):
        raise ValueError("label_nonfinite_nutrition")
    return label


def detail_sale_basis_verified(attempt, weighted):
    units = attempt.get("source_units")
    if weighted:
        return attempt.get("sale_basis") == "kg" and retail_weight_unit(units) and "package" not in attempt
    return attempt.get("sale_basis") != "kg" and (not isinstance(units,dict) or units.get("unitName") != "кг")


def label_record(attempt):
    if (attempt.get("source") != "perekrestok" or attempt.get("sales_channel") != "direct"
            or attempt.get("status") != "observed" or attempt.get("product_identity_verified") is not True
            or attempt.get("variant_verified") is not True or attempt.get("nutrition_verified") is not True
            or attempt.get("selected_store_verified") is not True):
        return None
    weighted = attempt.get("expected_weighted") is True
    if not detail_sale_basis_verified(attempt,weighted):
        return None
    identity = exact_identity(attempt.get("sku"), attempt.get("title"), weighted=weighted)
    if identity is None or attempt.get("requested_sku") != identity[0]:
        return None
    url = API + "catalog/product/plu" + identity[0]
    if attempt.get("source_url") != url or attempt.get("nutrition_observed_at") != attempt.get("observed_at"):
        return None
    if ("expected_name" in attempt
            and exact_identity(identity[0], attempt["expected_name"], weighted=weighted) != identity):
        return None
    checked = timestamp(attempt["context_checked_at"])
    observed = timestamp(attempt["nutrition_observed_at"])
    if observed > checked or checked > datetime.now(timezone.utc):
        return None
    label = observed_nutrition(attempt.get("nutrition"))
    if label.basis != attempt.get("nutrition_basis"):
        return None
    branch = attempt.get("selected_store")
    if not isinstance(branch, dict) or not attempt.get("selected_sap_id"):
        return None
    context = branch_key(branch.get("id"), branch.get("address"))
    if context is None:
        return None
    if attempt.get("scope") == "general_product_detail" and attempt.get("detail_branch_verified") is False:
        context = ""
    elif attempt.get("scope") != "selected_store_product_detail" or attempt.get("detail_branch_verified") is not True:
        return None
    return (*identity, context, observed.isoformat(), label.model_dump_json(exclude_none=True))


def exact_offer_identity(offer):
    if offer.source != "perekrestok" or offer.sales_channel != "direct":
        return None
    if offer.price_basis == "kg":
        if (offer.store_context_verified and offer.store and offer.amount is None and offer.amount_unit == "unknown"):
            return exact_identity(offer.catalog_product_id, offer.name, weighted=True)
        return None
    if offer.price_basis != "package":
        return None
    identity = exact_identity(offer.catalog_product_id, offer.name)
    if identity and identity[2:] == (offer.amount, offer.amount_unit):
        return identity
    return None


def offer_identity(offer):
    # Prefer the source's in-response label. Never combine fields from two labels.
    return exact_offer_identity(offer) if offer.nutrition.basis == "unknown" else None


def verified_label(found, identity, branch, read_at, *, require_complete=False):
    branch_partial = None
    for key, scope in ((branch, "selected_store_product_detail"), ("", "general_product_detail")):
        saved = found.get((*identity,key))
        if saved is None:
            continue
        try:
            observed_at, raw = saved
            if not read_at-LABEL_MAX_AGE <= timestamp(observed_at) <= read_at:
                continue
            data = json.loads(raw)
            nutrition = observed_nutrition(data)
            if require_complete and not kbju_complete(data):
                if key == branch:
                    branch_partial = nutrition
                continue
        except (TypeError, ValueError):
            continue
        if branch_partial:
            known = branch_partial.model_dump(exclude_none=True)
            candidate = nutrition.model_dump(exclude_none=True)
            if any(known[field] != candidate[field] for field in known.keys() & candidate.keys()):
                return None
        return nutrition, {"scope":scope, "observed_at":observed_at, "cache_hit":True,
                           "source_url":API + "catalog/product/plu" + identity[0]}
    return None


class PerekrestokLabels:
    def __init__(self, runtime):
        self.path = runtime / "perekrestok-labels.sqlite3"

    def publish(self, attempts):
        records = []
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            try:
                record = label_record(attempt)
            except (KeyError, TypeError, ValueError):
                continue
            if record:
                records.append(record)
        if not records:
            return 0
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            return self._write(db, records)

    @staticmethod
    def _write(db, records):
        db.execute("""CREATE TABLE IF NOT EXISTS labels(
            sku TEXT NOT NULL, title TEXT NOT NULL, amount REAL NOT NULL, unit TEXT NOT NULL,
            branch TEXT NOT NULL, observed_at TEXT NOT NULL, nutrition TEXT NOT NULL,
            PRIMARY KEY (sku,title,amount,unit,branch))""")
        return db.executemany("""INSERT INTO labels VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(sku,title,amount,unit,branch) DO UPDATE SET
                observed_at=excluded.observed_at, nutrition=excluded.nutrition
            WHERE excluded.observed_at > labels.observed_at""", records).rowcount

    def _audit_data(self, table, query, parameters):
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.1)) as db:
            if db.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?', ('table', table)).fetchone():
                return db.execute(query, parameters).fetchall()
        return []

    def audit_receipt(self, job_id):
        rows = self._audit_data('label_audit_receipts', 'SELECT data FROM label_audit_receipts WHERE id=?', (job_id,))
        return json.loads(rows[0][0]) if rows else None

    def audit_delays(self, branch, sap, now):
        return {tuple(row[:4]): row[4] for row in self._audit_data('label_audit_attempts',
            '''SELECT sku,title,amount,unit,retry_after FROM label_audit_attempts
               WHERE branch=? AND sap=? AND retry_after>?''', (branch, sap, now))}

    def save_audit(self, branch, sap, outcomes, records, job_id, result):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS label_audit_attempts(
                branch TEXT, sap TEXT, sku TEXT, title TEXT, amount REAL, unit TEXT,
                observed_at TEXT, checked_at TEXT, outcome TEXT, retry_after REAL,
                PRIMARY KEY (branch,sap,sku,title,amount,unit))''')
            db.execute('CREATE TABLE IF NOT EXISTS label_audit_receipts(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            if job_id and (found := db.execute('SELECT data FROM label_audit_receipts WHERE id=?', (job_id,)).fetchone()):
                return json.loads(found[0])
            written = self._write(db, records)
            db.executemany('''INSERT INTO label_audit_attempts VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(branch,sap,sku,title,amount,unit) DO UPDATE SET observed_at=excluded.observed_at,
                    checked_at=excluded.checked_at, outcome=excluded.outcome, retry_after=excluded.retry_after
                WHERE excluded.observed_at>label_audit_attempts.observed_at''',
                [(branch, sap, *outcome) for outcome in outcomes])
            result['field_audit']['labels_written'] = written
            if job_id:
                db.execute('INSERT INTO label_audit_receipts VALUES(?,?)', (job_id, json.dumps(result)))
            return result

    def lookup(self, identities, read_at, *, strict=False):
        skus = list(dict.fromkeys(identity[0] for identity in identities if identity))
        if not skus or not self.path.is_file():
            return {}
        lower_bound = (read_at - LABEL_MAX_AGE).isoformat()
        found = {}
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                for start in range(0, len(skus), 200):
                    window = skus[start:start + 200]
                    placeholders = ",".join("?" for _ in window)
                    rows = db.execute(f"""SELECT sku,title,amount,unit,branch,observed_at,nutrition FROM labels
                        WHERE sku IN ({placeholders}) AND observed_at >= ?""", (*window, lower_bound))
                    found.update((tuple(row[:5]), tuple(row[5:])) for row in rows)
        except (OSError, sqlite3.Error):
            if strict:
                raise
            # A missing/damaged index must not hide a currently observed offer.
            return {}
        return found

    def apply_offers(self, offers):
        identities = [offer_identity(offer) for offer in offers]
        read_at = datetime.now(timezone.utc)
        found = self.lookup(identities,read_at)
        if not found:
            return offers
        updated = []
        for offer, identity in zip(offers, identities, strict=True):
            if identity is None:
                updated.append(offer)
                continue
            branch = branch_key(offer.store.id, offer.store.address) if offer.store and offer.store_context_verified else None
            if label := verified_label(found,identity,branch,read_at):
                nutrition, evidence = label
                offer = offer.model_copy(update={"nutrition": nutrition,
                    "metrics": offer.metrics | {"nutrition_observation": evidence}})
            updated.append(offer)
        return updated

    def apply(self, offer):
        return self.apply_offers([offer])[0]
