"""One first-session reference for a newly allocated, cash-only simulation account.

Market history still ends at the preceding close. The allocation receipt and
broker observation retain their REAL timestamps; neither is backdated.
"""
from datetime import date, datetime, time
from .events import CN, stamp
from .gate.account import D, money


def check_receipt(receipt, reference_day, execute_day, observed, published):
    if (
        not isinstance(receipt, dict)
        or receipt.get("kind") != "NEW_CASH_ALLOCATION"
        or receipt.get("gateway") != "http://127.0.0.1:8001"
        or receipt.get("strategy") != "v12"
        or receipt.get("asset_type") != "ETF"
        or receipt.get("transfer_id") != "add-strategy:v12"
        or receipt.get("first_execution_date") != execute_day
        or money(receipt.get("cash"), "opening allocation") != D(500000)
    ):
        raise ValueError("Expected the approved new v12 500000-CNY simulation allocation")
    funded = stamp(receipt["funded_at"])
    prior_close = datetime.combine(date.fromisoformat(reference_day), time(17), CN)
    deadline = datetime.combine(date.fromisoformat(execute_day), time(0), CN)
    if not prior_close <= funded <= observed <= published < deadline:
        raise ValueError("Opening allocation/observation timestamps are not first-session causal")


def initial_reference(receipt, reference_day, execute_day, observed, published, account, view):
    check_receipt(receipt, reference_day, execute_day, observed, published)
    if (
        account.cash != D(500000)
        or account.available != account.cash
        or account.market_value
        or account.reserved
        or account.unsettled
        or account.receivable
        or account.blocked
        or any(account.quantities.values())
        or view.get("corporate_actions")
    ):
        raise ValueError("Initial reference requires untouched cash, no holdings/reserves/entitlements")
    return dict(allocation=receipt, observed_at=observed.isoformat(), published_at=published.isoformat())


def check_published_opening(plan):
    reference = plan["opening_reference"]
    if plan.get("reference_kind") != "INITIAL_CASH":
        raise ValueError("Unknown opening reference kind")
    check_receipt(
        reference["allocation"], plan["decision_date"], plan["execute_date"],
        stamp(reference["observed_at"]), stamp(reference["published_at"]),
    )
    if (
        plan["view_asof"] != reference["observed_at"]
        or money(plan["reference_nav"], "opening NAV") != D(500000)
        or any(plan["reference_shares"].values())
    ):
        raise ValueError("Opening plan no longer represents the new cash-only account")
