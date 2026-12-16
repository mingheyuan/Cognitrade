"""Controller-specific pledge observations and separately qualified zero status.

``stock_basic`` supplies a current controller identity, not historical ownership
proof. ``pledge_detail`` supplies cumulative quantities at a disclosed date, not
an automatically maintained current balance. Both limitations travel with every
derived result, including a result whose cumulative pledged quantity is zero.
Company statistics may prove or support a dated no-outstanding status, but never
supply a positive controller ratio or a fabricated personal holding denominator.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import hashlib
import json
import math
import re
import unicodedata

from research_system.common.records import parse_optional_record
from research_system.common.timeutil import parse_date_object
from research_system.common.numbers import parse_bounded_float


INTERFACE = "stock_basic+pledge_detail"
METHOD = "controller_cumulative_pledge_ratio"
SCOPE = "controller_personal"
POLICY = "controller-pledge-v2"
STATUS_SCOPE = "controller_outstanding_status"
_MAX_STAT_AGE_DAYS = 14
_IDENTITY_STATUS = "current_profile_not_historically_verified"
_INPUTS = [
    "stock_basic.ts_code", "stock_basic.act_name", "pledge_detail.ts_code",
    "pledge_detail.holder_name", "pledge_detail.ann_date", "pledge_detail.start_date",
    "pledge_detail.holding_amount", "pledge_detail.pledged_amount",
]
_ABSENT_IDENTITIES = {
    "", "无", "无实际控制人", "无实控人", "不存在实际控制人", "无控股股东及实际控制人",
    "无控股股东、无实际控制人", "不适用", "未知", "未披露", "--", "-", "—",
    "none", "null", "nan", "n/a",
}


def _name(value):
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))


def _controller_names(value):
    name = _name(value)
    if name.lower() in _ABSENT_IDENTITIES or any(
        label in name for label in ("无实际控制人", "无实控人", "不存在实际控制人")
    ):
        return []
    # Explicit delimiters only: do not guess corporate relationships, abbreviate
    # names, or split names on ordinary words such as 和 / 及 / and.
    names = [_name(part) for part in re.split(r"[,;、\n]+", unicodedata.normalize("NFKC", value))]
    return sorted(set(name for name in names if name))


def parse_pledge_day(value: object) -> date | None:
    if not isinstance(value, str):
        return parse_date_object(value)
    text = value.strip()
    try:
        if re.fullmatch(r"\d{8}", text):
            day = datetime.strptime(text, "%Y%m%d").date()
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            day = date.fromisoformat(text)
        else:
            day = None
    except ValueError:
        # Invalid calendar days cannot establish a pledge disclosure date.
        day = None
    return day


def _totals(row):
    held, pledged = parse_bounded_float(row.get("holding_amount")), parse_bounded_float(row.get("pledged_amount"))
    if held is None or pledged is None or held <= 0 or pledged < 0 or pledged > held:
        return None
    return held, pledged


def _same_ticker(row, ticker):
    return isinstance(row, dict) and str(row.get("ts_code") or "").strip().upper() == ticker


def derive_controller_pledge(basic_rows, detail_rows, *, ticker: str, cutoff: date) -> dict:
    """Match explicit controller names and use latest visible cumulative totals.

    An incomplete multi-controller match is diagnostic only. Each matched person
    or legal entity has its own denominator; cumulative observations are never
    summed, even if the API returns several pledge events from one announcement.
    """
    cutoff_day = parse_pledge_day(cutoff)
    if cutoff_day is None:
        raise ValueError("controller pledge cutoff must be a valid date")
    cutoff = cutoff_day
    ticker = str(ticker).strip().upper()
    coverage = {
        "policy": POLICY,
        "status": "missing",
        "reason": "controller_identity_missing",
        "scope": SCOPE,
        "source_interface": INTERFACE,
        "target_cutoff": cutoff.isoformat(),
        "identity_verification": _IDENTITY_STATUS,
        "identity_source": "stock_basic.act_name (current profile)",
        "historical_identity_verified": False,
        "observation_basis": "latest_disclosed_cumulative_totals_not_current_balance",
        "complete_controller_match": False,
        "controller_names": [],
        "matched_controllers": [],
        "missing_controllers": [],
    }
    result = {"controller_pledge_coverage": coverage}
    details, unresolved_details = [], 0
    for row in detail_rows or []:
        if not _same_ticker(row, ticker):
            continue
        announced, started = parse_pledge_day(row.get("ann_date")), parse_pledge_day(row.get("start_date"))
        if announced is None:
            unresolved_details += 1
            continue
        if announced > cutoff:
            continue
        if row.get("start_date") not in (None, "") and started is None:
            unresolved_details += 1
            continue
        if started is not None and started > cutoff:
            continue
        details.append((announced, row))
    coverage["detail_visible_row_count"] = len(details)
    coverage["detail_unresolved_row_count"] = unresolved_details
    profiles = [row for row in basic_rows or [] if _same_ticker(row, ticker)]
    names_by_profile = {tuple(_controller_names(row.get("act_name"))) for row in profiles}
    if len(names_by_profile) != 1:
        if names_by_profile:
            coverage["reason"] = "conflicting_controller_identities"
        return result
    names = list(next(iter(names_by_profile)))
    if not names:
        return result
    result["actual_controller"] = str(profiles[0]["act_name"]).strip()
    result["controller"] = result["actual_controller"]
    coverage["controller_names"] = names
    records, missing = [], []
    problems = {}
    for controller in names:
        visible = []
        for announced, row in details:
            if _name(row.get("holder_name")) != controller:
                continue
            visible.append((announced, row))
        if not visible:
            missing.append(controller)
            problems[controller] = "no_visible_matching_pledge_detail"
            continue
        latest = max(announced for announced, _ in visible)
        latest_rows = [row for announced, row in visible if announced == latest]
        totals = {_totals(row) for row in latest_rows}
        if None in totals or len(totals) != 1:
            missing.append(controller)
            problems[controller] = (
                "latest_disclosure_missing_or_invalid_cumulative_totals"
                if None in totals else "conflicting_latest_disclosure_cumulative_totals"
            )
            continue
        held, pledged = next(iter(totals))
        ratio = pledged / held * 100
        records.append({
            "ts_code": ticker,
            "controller_name": controller,
            "holder_name": controller,
            "holding_amount": held,
            "pledged_amount": pledged,
            "amount_unit": "万股",
            "pledge_ratio": ratio,
            "质押比例": ratio,
            "ratio_unit": "%",
            "scope": SCOPE,
            "source_interface": INTERFACE,
            "calculation_method": METHOD,
            "ann_date": latest.isoformat(),
            "as_of": latest.isoformat(),
            "target_cutoff": cutoff.isoformat(),
            "identity_verification": _IDENTITY_STATUS,
            "historical_identity_verified": False,
            "observation_basis": "cumulative_totals_at_disclosure_not_current_balance",
        })
    coverage["matched_controllers"] = [record["controller_name"] for record in records]
    coverage["missing_controllers"] = missing
    if missing:
        coverage["reason"] = "incomplete_controller_match"
        coverage["controller_problems"] = problems
        return result
    coverage.update(status="available", reason="matched_disclosed_cumulative_totals",
                    complete_controller_match=True)
    result["pledge"] = records
    result["_field_provenance"] = {"pledge": {
        "origin": "derived", "source_interface": INTERFACE,
        "source_fields": list(_INPUTS), "method": METHOD,
    }}
    return result


def _verified_record(row):
    if not isinstance(row, dict) or (
        row.get("scope") != SCOPE
        or row.get("source_interface") != INTERFACE
        or row.get("calculation_method") != METHOD
        or row.get("amount_unit") != "万股"
        or row.get("ratio_unit") != "%"
        or row.get("identity_verification") != _IDENTITY_STATUS
    ):
        return False
    name = _name(row.get("controller_name"))
    if not name or _controller_names(name) != [name] or _name(row.get("holder_name")) != name:
        return False
    announced, cutoff = parse_pledge_day(row.get("ann_date")), parse_pledge_day(row.get("target_cutoff"))
    if announced is None or cutoff is None or announced > cutoff or parse_pledge_day(row.get("as_of")) != announced:
        return False
    totals = _totals(row)
    if totals is None:
        return False
    held, pledged = totals
    expected = pledged / held * 100
    return all(
        parse_bounded_float(row.get(key)) is not None
        and math.isclose(parse_bounded_float(row[key]), expected, rel_tol=1e-9, abs_tol=1e-9)
        for key in ("pledge_ratio", "质押比例")
    )


def _statistic(row, ticker=None):
    """A typed company statistic; absent numeric cells never mean zero."""
    row = parse_optional_record(row)
    if row is None or (ticker and not _same_ticker(row, ticker)):
        return None
    day = parse_pledge_day(row.get("end_date"))
    code = str(row.get("ts_code") or "").strip().upper()
    count = parse_bounded_float(row.get("pledge_count"))
    unrest, rest = parse_bounded_float(row.get("unrest_pledge")), parse_bounded_float(row.get("rest_pledge"))
    if not code or day is None or any(value is None or value < 0 for value in (count, unrest, rest)):
        return None
    if not count.is_integer() or (count == 0 and (unrest != 0 or rest != 0)):
        return None
    ratio = parse_bounded_float(row.get("pledge_ratio"))
    if "pledge_ratio" in row and (ratio is None or ratio < 0 or (count == 0 and ratio != 0)):
        return None
    return {
        "ts_code": code, "end_date": day.isoformat(), "pledge_count": int(count),
        "unrest_pledge": unrest, "rest_pledge": rest,
    }


def _zero_statistic(row):
    return bool(row) and all(row[key] == 0 for key in ("pledge_count", "unrest_pledge", "rest_pledge"))


def _market_proof(rows, market_date, query_status, evidence, *, ticker, cutoff):
    """Accept only a caller-confirmed complete, recent all-market response."""
    day = parse_pledge_day(market_date)
    evidence = evidence if isinstance(evidence, dict) else {}
    if (query_status != "success" or day is None or not 0 <= (cutoff - day).days <= _MAX_STAT_AGE_DAYS
            or evidence.get("complete") is not True or evidence.get("scope") != "all_market"
            or not evidence.get("source_provider") or not evidence.get("source_endpoint")
            or not isinstance(rows, (list, tuple)) or not rows):
        return None, []
    stats = [_statistic(row) for row in rows]
    if any(row is None or parse_pledge_day(row["end_date"]) != day for row in stats):
        return None, []
    codes = [row["ts_code"] for row in stats]
    if len(codes) != len(set(codes)):
        return None, []  # repeated pages or conflicting rows are not a complete universe
    canonical = sorted(stats, key=lambda row: row["ts_code"])
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()
    return {
        "query_status": "success", "complete": True, "scope": "all_market",
        "statistics_date": day.isoformat(), "row_count": len(stats), "sha256": digest,
        "target_absent": ticker not in codes,
        "all_rows_have_positive_pledge_count": all(row["pledge_count"] > 0 for row in stats),
        "source_provider": str(evidence["source_provider"]),
        "source_endpoint": str(evidence["source_endpoint"]),
    }, stats


def apply_pledge_status(data, *, ticker, cutoff, detail_query_status, stat_history,
                        stat_query_status, market_rows=(), market_date=None,
                        market_query_status="not_queried", market_evidence=None):
    """Use successful, dated statistics to distinguish no records from failure.

    A company's explicit zero at the target date supports a zero *status*. An
    older explicit zero requires absence from a complete recent active-pledge
    universe. Neither observation supplies the controller's personal holding
    denominator. Empty detail results or failed requests alone never imply zero.
    Existing valid personal cumulative ratios remain authoritative.
    """
    cutoff = parse_pledge_day(cutoff)
    if cutoff is None:
        raise ValueError("controller pledge cutoff must be a valid date")
    ticker = str(ticker).strip().upper()
    result = sanitize_governance_pledge(data)
    coverage = result.setdefault("controller_pledge_coverage", {})
    coverage.update(policy=POLICY, detail_query_status=detail_query_status,
                    stat_query_status=stat_query_status, market_query_status=market_query_status)
    coverage.pop("failed_queries", None)
    coverage.pop("market_date_checks", None)
    if isinstance(market_evidence, dict) and isinstance(market_evidence.get("date_checks"), list):
        coverage["market_date_checks"] = deepcopy(market_evidence["date_checks"])
    if result.get("pledge"):
        return result
    coverage.update(status="missing", complete_controller_match=False,
                    no_outstanding_records=False, target_cutoff=cutoff.isoformat())
    failed_queries = [name for name, status in (("pledge_detail", detail_query_status),
        ("pledge_stat", stat_query_status), ("pledge_stat_market", market_query_status)) if status == "failed"]
    if not failed_queries and (coverage.get("detail_visible_row_count") != 0
                               or coverage.get("detail_unresolved_row_count") != 0):
        # A missing denominator, a name mismatch, or a partially matched group
        # is not an empty detail query. Do not let an older market zero hide
        # potentially newer positive/conflicting disclosures.
        coverage.update(status_category="unconfirmed",
                        status_inference_blocked_reason="visible_pledge_details_require_resolution")
        return result
    if detail_query_status != "success" or stat_query_status != "success":
        if failed_queries:
            coverage.update(reason="pledge_query_failed", status_category="query_failed",
                            failed_queries=failed_queries)
        else:
            coverage.update(reason="pledge_queries_not_completed", status_category="unconfirmed")
        return result
    visible = [
        (day, row)
        for row in stat_history or []
        if _same_ticker(row, ticker)
        and (day := parse_pledge_day(row.get("end_date"))) is not None and day <= cutoff
    ]
    latest = max((day for day, _ in visible), default=None)
    latest_rows = [_statistic(row, ticker) for day, row in visible if day == latest]
    latest_stat = None
    if latest_rows:
        if any(row is None for row in latest_rows) or any(row != latest_rows[0] for row in latest_rows):
            if failed_queries:
                coverage.update(reason="market_pledge_stat_query_failed", status_category="query_failed",
                                failed_queries=failed_queries)
            else:
                coverage.update(reason="invalid_or_conflicting_company_statistics", status_category="unconfirmed")
            return result
        latest_stat = latest_rows[0]
        coverage["latest_company_statistic"] = latest_stat
    if failed_queries:
        coverage.update(reason="market_pledge_stat_query_failed", status_category="query_failed",
                        failed_queries=failed_queries)
        if latest_stat and _zero_statistic(latest_stat):
            coverage["last_explicit_zero_date"] = latest_stat["end_date"]
        return result
    proof, market_stats = _market_proof(market_rows, market_date, market_query_status, market_evidence,
                                       ticker=ticker, cutoff=cutoff)
    current_stat = next((row for row in market_stats if row["ts_code"] == ticker), None)
    zero_stat, method = None, None
    if current_stat and _zero_statistic(current_stat):
        # _statistic and _market_proof emit canonical ISO calendar days.
        if latest_stat and (date.fromisoformat(latest_stat["end_date"]) > date.fromisoformat(current_stat["end_date"])
                            or (latest_stat["end_date"] == current_stat["end_date"] and latest_stat != current_stat)):
            coverage.update(reason="newer_company_statistic_conflicts_with_market_period", status_category="unconfirmed")
            return result
        zero_stat, method = current_stat, "direct_stat_zero"
    elif latest_stat and _zero_statistic(latest_stat) and latest == cutoff:
        if current_stat and parse_pledge_day(current_stat["end_date"]) == cutoff and not _zero_statistic(current_stat):
            coverage.update(reason="conflicting_company_statistics", status_category="unconfirmed")
            return result
        zero_stat, method = latest_stat, "direct_stat_zero"
    elif (latest_stat and _zero_statistic(latest_stat) and proof and proof["target_absent"]
          and proof["all_rows_have_positive_pledge_count"] and date.fromisoformat(proof["statistics_date"]) >= date.fromisoformat(latest_stat["end_date"])):
        zero_stat, method = latest_stat, "inferred_zero"
    if zero_stat is None:
        coverage.update(reason="query_succeeded_no_controller_pledge_status_confirmed", status_category="unconfirmed")
        if latest_stat and _zero_statistic(latest_stat):
            coverage["last_explicit_zero_date"] = latest_stat["end_date"]
            coverage["reason"] = "historical_zero_without_recent_complete_market_evidence"
        if current_stat and not _zero_statistic(current_stat):
            coverage["reason"] = "company_has_pledges_controller_share_unconfirmed"
            coverage["latest_company_statistic"] = current_stat
        return result
    statistics_date = proof["statistics_date"] if method == "inferred_zero" else zero_stat["end_date"]
    evidence = {
        "detail_query_status": "success", "stat_query_status": "success",
        "detail_visible_row_count": 0,
        "detail_unresolved_row_count": 0,
        "explicit_zero_statistic": zero_stat,
    }
    if proof:
        evidence["market_universe"] = proof
    row = {
        "ts_code": ticker, "scope": STATUS_SCOPE, "source_interface": "pledge_stat",
        "status": "no_outstanding_records", "calculation_method": method,
        "pledge_ratio": 0.0, "质押比例": 0.0, "ratio_unit": "%", "inference": True,
        "ratio_semantics": "zero_outstanding_status_not_personal_holding_ratio",
        "statistics_date": statistics_date, "as_of": statistics_date,
        "last_explicit_zero_date": zero_stat["end_date"], "target_cutoff": cutoff.isoformat(),
        "observation_basis": ("explicit_company_zero_at_statistics_date" if method == "direct_stat_zero"
                              else "prior_explicit_company_zero_and_absence_from_complete_active_pledge_universe"),
        "evidence": evidence,
    }
    coverage.update(status="available", reason="no_outstanding_records", status_category="no_outstanding_records",
                    scope=STATUS_SCOPE, source_interface="pledge_stat", inference=True,
                    no_outstanding_records=True, statistics_date=statistics_date,
                    last_explicit_zero_date=zero_stat["end_date"], calculation_method=method,
                    observation_basis=row["observation_basis"])
    result["pledge"] = [row]
    result.setdefault("_field_provenance", {})["pledge"] = {
        "origin": "derived", "source_interface": "pledge_stat", "method": method,
        "source_fields": ["pledge_stat.ts_code", "pledge_stat.end_date", "pledge_stat.pledge_count",
                          "pledge_stat.unrest_pledge", "pledge_stat.rest_pledge"],
    }
    return result


def _verified_zero_record(row):
    if not isinstance(row, dict) or (
        row.get("scope") != STATUS_SCOPE or row.get("source_interface") != "pledge_stat"
        or row.get("status") != "no_outstanding_records" or row.get("inference") is not True
        or row.get("ratio_unit") != "%"
        or row.get("ratio_semantics") != "zero_outstanding_status_not_personal_holding_ratio"
        or "holding_amount" in row or "pledged_amount" in row
        or any(parse_bounded_float(row.get(key)) != 0 for key in ("pledge_ratio", "质押比例"))
    ):
        return False
    cutoff, day = parse_pledge_day(row.get("target_cutoff")), parse_pledge_day(row.get("statistics_date"))
    zero_day = parse_pledge_day(row.get("last_explicit_zero_date"))
    if cutoff is None or day is None or zero_day is None or not zero_day <= day <= cutoff:
        return False
    if parse_pledge_day(row.get("as_of")) != day or (cutoff - day).days > _MAX_STAT_AGE_DAYS:
        return False
    evidence = row.get("evidence")
    if not isinstance(evidence, dict) or any(evidence.get(key) != "success" for key in
                                           ("detail_query_status", "stat_query_status")):
        return False
    if any(type(evidence.get(key)) is not int or evidence[key] != 0 for key in
           ("detail_visible_row_count", "detail_unresolved_row_count")):
        return False
    zero = _statistic(evidence.get("explicit_zero_statistic"), str(row.get("ts_code") or "").upper())
    if not row.get("ts_code") or not _zero_statistic(zero) or parse_pledge_day(zero["end_date"]) != zero_day:
        return False
    proof = evidence.get("market_universe")
    verified_market = isinstance(proof, dict) and (
        proof.get("query_status") == "success" and proof.get("complete") is True
        and proof.get("scope") == "all_market" and parse_pledge_day(proof.get("statistics_date")) == day
        and isinstance(proof.get("row_count"), int) and not isinstance(proof.get("row_count"), bool)
        and proof["row_count"] > 0 and bool(re.fullmatch(r"[0-9a-f]{64}", str(proof.get("sha256") or "")))
        and bool(proof.get("source_provider")) and bool(proof.get("source_endpoint"))
    )
    if row.get("calculation_method") == "direct_stat_zero":
        return row.get("observation_basis") == "explicit_company_zero_at_statistics_date" and (
            zero_day == day and (day == cutoff or verified_market)
        )
    return (row.get("calculation_method") == "inferred_zero" and row.get("observation_basis") ==
            "prior_explicit_company_zero_and_absence_from_complete_active_pledge_universe") and verified_market and (
        proof.get("target_absent") is True and proof.get("all_rows_have_positive_pledge_count") is True
    )


def _company_statistic(row):
    return isinstance(row, dict) and (
        any(key in row for key in ("质押股数", "质押笔数", "pledge_count", "unrest_pledge", "rest_pledge"))
        or ("holder_name" not in row and any(key in row for key in ("质押比例", "pledge_ratio")))
    )


def _append_unique(data, key, value):
    existing = data.setdefault(key, [])
    if not isinstance(existing, list):
        existing = data[key] = [existing]
    if value not in existing:
        existing.append(value)


def sanitize_governance_pledge(data: dict) -> dict:
    """Separate unqualified company statistics/raw disclosures from pledge.

    A successful controller derivation remains authoritative when a fallback also
    supplies company statistics. The latter can remain available for diagnostics
    but must never satisfy the controller field as an unqualified personal ratio.
    Qualified zero statuses carry a distinct scope and self-contained evidence.
    """
    result = deepcopy(data)
    candidates = []
    for field in ("pledge", "pledges"):
        raw = result.pop(field, None)
        if raw is None:
            continue
        candidates.extend(raw if isinstance(raw, list) else [raw])
    valid, status_records = [], []
    for row in candidates:
        if _verified_record(row):
            if row not in valid:
                valid.append(row)
        elif _verified_zero_record(row):
            if row not in status_records:
                status_records.append(row)
        else:
            _append_unique(result, "company_pledge_statistics" if _company_statistic(row) else "pledge_observations", row)
    expected = _controller_names(result.get("actual_controller"))
    by_name = {}
    for row in valid:
        by_name.setdefault(_name(row["controller_name"]), []).append(row)
    # A multi-source merge must not turn conflicting values or an incomplete
    # multi-controller result into a field-level successful observation.
    complete = bool(valid) and all(len(rows) == 1 for rows in by_name.values())
    if expected and set(expected) != set(by_name):
        complete = False
    if complete:
        result["pledge"] = valid
        for row in status_records:
            _append_unique(result, "pledge_observations", row)
    elif not valid and len(status_records) == 1:
        row = status_records[0]
        result["pledge"] = [row]
        result["controller_pledge_coverage"] = {
            **(result.get("controller_pledge_coverage") or {}),
            "policy": POLICY, "status": "available", "reason": "no_outstanding_records",
            "status_category": "no_outstanding_records", "scope": STATUS_SCOPE,
            "source_interface": "pledge_stat", "inference": True, "no_outstanding_records": True,
            "complete_controller_match": False, "statistics_date": row["statistics_date"],
            "last_explicit_zero_date": row["last_explicit_zero_date"],
            "target_cutoff": row["target_cutoff"], "calculation_method": row["calculation_method"],
            "observation_basis": row["observation_basis"],
        }
    else:
        for row in valid + status_records:
            _append_unique(result, "pledge_observations", row)
        for provenance_key in ("_field_provenance", "field_provenance"):
            provenance = result.get(provenance_key)
            if isinstance(provenance, dict):
                provenance.pop("pledge", None)
                provenance.pop("pledges", None)
        if candidates:
            result["controller_pledge_coverage"] = {
                **(result.get("controller_pledge_coverage") or {}),
                "policy": POLICY,
                "status": "missing", "complete_controller_match": False,
                "reason": "no_verified_controller_pledge_observation",
            }
    return result
