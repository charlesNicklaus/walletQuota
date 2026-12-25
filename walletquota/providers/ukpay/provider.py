from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import time

from walletquota.models import Order, ProviderResult
from .client import PoolError, UKPayClient


TABS = ("For You", "Small", "Medium", "Large")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _money(value):
    try:
        money = Decimal(str(value))
    except InvalidOperation:
        raise PoolError("data", "Invalid UKPAY amount") from None
    if not money.is_finite() or money < 0:
        raise PoolError("data", "Invalid UKPAY amount")
    return money


def _parse_row(row):
    if not isinstance(row, dict):
        raise PoolError("data", "Invalid UKPAY row")
    key, status = row.get("id"), row.get("payStatus")
    if (type(key) not in (int, str) or not str(key).strip()
            or not str(status).isascii() or not str(status).isdigit()):
        raise PoolError("data", "Missing UKPAY order ID or payment status")
    key = str(key).strip()
    if str(status) != "0":
        return key, None
    commission = row.get("commissionAmount")
    return key, Order(
        provider="ukpay", order_id=key, amount=_money(row.get("orderAmount")),
        income=None if commission in (None, "") else _money(commission),
        attributes={k: row[k] for k in ("orderAmountRange", "payChannel", "commissionRate",
                                        "commissionAmountAdd", "isRepurchase")
                    if k in row and isinstance(row[k], (str, int, Decimal))},
    )


class UKPayProvider:
    name = "ukpay"

    def __init__(self, values, overrides=None):
        self._values = {k: v for k, v in values.items() if k.startswith("UKPAY_")}
        for key, value in (overrides or {}).items():
            self._values["UKPAY_" + key.upper()] = value

    def run(self):
        try:
            client = UKPayClient(self._values)
        except PoolError as exc:
            return ProviderResult.failure(self.name, exc.category, str(exc))

        snapshots = []
        seen = {}
        conflicts = set()
        duplicates = 0
        errors = []
        started = _now()
        for tab, name in enumerate(TABS):
            if tab and client.delay:
                time.sleep(client.delay)
            snapshot = {"order_type": tab, "name": name, "started_at": _now()}
            try:
                # Validate the whole tab before merging it into this observation.
                rows = [_parse_row(row) for row in client.fetch(tab)]
            except PoolError as exc:
                errors.append(exc)
                snapshot.update(complete=False, error=exc.category, finished_at=_now())
                snapshots.append(snapshot)
                if exc.category in ("authentication", "upgrade", "access"):
                    break
                continue

            visible = set()
            for key, order in rows:
                previous = seen.get(key)
                if key in seen:
                    if previous and order:
                        duplicates += 1
                    if previous != order:
                        conflicts.add(key)
                # An order that is no longer available must leave the pool.
                seen[key] = order
                if order is not None:
                    visible.add(key)
            snapshot.update(complete=True, finished_at=_now(), row_count=len(rows),
                            order_count=len(visible))
            snapshots.append(snapshot)

        if errors and not any(s["complete"] for s in snapshots):
            return ProviderResult.failure(self.name, errors[-1].category, str(errors[-1]))

        orders = tuple(order for order in seen.values() if order is not None)
        metadata = {
            "started_at": started, "finished_at": _now(),
            "order_types": list(range(len(TABS))), "pool_snapshots": snapshots,
            "duplicate_count": duplicates, "conflicting_order_count": len(conflicts),
            "retry_count": client.retry_count,
            "scope": "visible_orders_across_tabs", "server_total_known": False,
        }
        if errors or conflicts:
            reasons = sorted({error.category for error in errors})
            if conflicts:
                reasons.append("conflicting orders")
            return ProviderResult.partial(
                self.name, orders, metadata, "UKPAY incomplete: " + ", ".join(reasons)
            )
        return ProviderResult.success(self.name, orders, metadata)
