"""Compute implied quarter-end prices (quarter_prices) and fundamental/dividend metrics (stock_metrics).

AGENTS.md rules:
- Compute payout ratios on a same-fiscal-year basis (DPS / EPS, DividendsPaid / NetIncome, DividendsPaid / FCF).
- Derive quarter-end prices from ETF holdings (value_usd / shares).
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import statistics
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from src.env import RAW_DIR
from src.fundamentals import (
    extract_annual_financials,
    get_cik_chain,
    load_cik_overrides,
    merge_company_facts,
)
from src.identify import is_non_common_ticker


def _effective_dps(row: sqlite3.Row | dict[str, Any]) -> tuple[float | None, bool]:
    """Return effective DPS and fallback flag from an annual row (declared > paid > dividends_paid/shares)."""
    if row["dps_declared"] is not None:
        return float(row["dps_declared"]), False
    if row["dps_paid"] is not None:
        return float(row["dps_paid"]), False
    div_paid = row["dividends_paid"]
    sh_dil = row["shares_diluted"]
    sh_out = row["shares_outstanding"]
    # For multi-class issuers (e.g. CWEN) where dividends_paid spans all classes while shares_diluted
    # covers one class, use total shares_outstanding when it substantially exceeds shares_diluted.
    if sh_dil and sh_out and float(sh_out) > float(sh_dil) * 1.3 and float(sh_out) < float(sh_dil) * 20.0:
        sh = float(sh_out)
    else:
        sh = float(sh_dil or sh_out or 0.0)
    if div_paid is not None and sh > 0:
        return round(float(div_paid) / sh, 4), True
    return None, False


def _calc_cagr(start_val: float | None, end_val: float | None, years: int) -> float | None:
    if start_val is None or end_val is None or years <= 0:
        return None
    if start_val <= 0 or end_val <= 0:
        return None
    return (end_val / start_val) ** (1.0 / years) - 1.0


def _load_cached_company_facts(raw_cf_dir: Path, cik: str) -> dict[str, Any] | None:
    """Load cached SEC CompanyFacts JSON from either .json.gz or legacy .json."""
    gz_path = raw_cf_dir / f"CIK{cik}.json.gz"
    if gz_path.is_file():
        try:
            return json.loads(gzip.decompress(gz_path.read_bytes()).decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None
    json_path = raw_cf_dir / f"CIK{cik}.json"
    if json_path.is_file():
        try:
            return json.loads(json_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
    return None


def _load_split_events_from_db(
    conn: sqlite3.Connection,
) -> dict[str, list[tuple[str, float]]] | None:
    """Load persisted split events from SQLite, returning None if the table is absent or empty."""
    tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='split_events'"
    ).fetchone()
    if tbl is None:
        return None
    rows = conn.execute(
        "SELECT security_id, filed, ratio FROM split_events ORDER BY security_id, filed ASC"
    ).fetchall()
    if not rows:
        return None
    out: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for r in rows:
        out[r["security_id"]].append((str(r["filed"]), float(r["ratio"])))
    return out


def sync_split_events_from_cache(
    conn: sqlite3.Connection,
    raw_cf_dir: Path | None = None,
) -> int:
    """Populate SQLite split_events table from cached SEC CompanyFacts JSON files."""
    cf_dir = raw_cf_dir if raw_cf_dir is not None else (RAW_DIR / "edgar" / "companyfacts")
    cik_overrides = load_cik_overrides()
    rows = conn.execute(
        "SELECT security_id, cik FROM securities WHERE cik IS NOT NULL AND cik != '' ORDER BY security_id"
    ).fetchall()

    splits_by_chain: dict[tuple[str, ...], list[tuple[str, float]]] = {}
    to_insert: list[tuple[str, str, float]] = []
    for r in rows:
        sec_id = r["security_id"]
        chain = get_cik_chain(sec_id, r["cik"], cik_overrides)
        if not chain:
            continue
        if chain not in splits_by_chain:
            payloads: list[dict[str, Any]] = []
            for c in chain:
                payload = _load_cached_company_facts(cf_dir, c)
                if payload is not None:
                    payloads.append(payload)
            if payloads:
                try:
                    _, sp = extract_annual_financials(merge_company_facts(payloads))
                    splits_by_chain[chain] = sp
                except Exception:  # noqa: BLE001
                    splits_by_chain[chain] = []
            else:
                splits_by_chain[chain] = []
        for sp_filed, sp_ratio in splits_by_chain[chain]:
            to_insert.append((sec_id, sp_filed, float(sp_ratio)))

    conn.execute("DELETE FROM split_events")
    if to_insert:
        conn.executemany(
            "INSERT OR IGNORE INTO split_events (security_id, filed, ratio) VALUES (?, ?, ?)",
            to_insert,
        )
    conn.commit()
    return len(to_insert)


def rebuild_quarter_prices(conn: sqlite3.Connection) -> int:
    """Rebuild quarter_prices from etf_holdings (value_usd / shares)."""
    conn.execute("DELETE FROM quarter_prices")
    # When multiple ETFs hold a security on the same date, use the ETF with the largest position value
    # (tie-broken deterministically by etf_id ASC)
    rows = conn.execute(
        """
        SELECT security_id, as_of, etf_id, value_usd, shares
        FROM etf_holdings
        WHERE shares > 0 AND value_usd > 0
        ORDER BY security_id, as_of, value_usd DESC, etf_id ASC
        """
    ).fetchall()

    best: dict[tuple[str, str], tuple[float, str]] = {}
    for r in rows:
        key = (r["security_id"], r["as_of"])
        if key not in best:
            price = float(r["value_usd"]) / float(r["shares"])
            best[key] = (round(price, 4), r["etf_id"])

    conn.executemany(
        """
        INSERT INTO quarter_prices (security_id, as_of, price_usd, source_etf)
        VALUES (?, ?, ?, ?)
        """,
        [(sec_id, as_of, price, etf_id) for (sec_id, as_of), (price, etf_id) in sorted(best.items())],
    )
    # Keep securities.first_seen / last_seen strictly synchronized with actual etf_holdings dates
    conn.execute(
        """
        UPDATE securities
        SET first_seen = (
                SELECT MIN(h.as_of) FROM etf_holdings h WHERE h.security_id = securities.security_id
            ),
            last_seen = (
                SELECT MAX(h.as_of) FROM etf_holdings h WHERE h.security_id = securities.security_id
            )
        WHERE EXISTS (SELECT 1 FROM etf_holdings h WHERE h.security_id = securities.security_id)
        """
    )
    conn.commit()
    return len(best)


def _compute_dividend_streak(
    annual_rows: list[sqlite3.Row],
) -> tuple[int | None, int | None, bool]:
    """Return consecutive non-cut dividend years anchored to the latest annual row, open-start flag, and est flag."""
    if not annual_rows:
        return None, None, False

    row_dps: list[tuple[float | None, bool]] = [_effective_dps(row) for row in annual_rows]
    any_paid = any(d is not None and d > 0 for d, _ in row_dps)
    if not any_paid:
        return None, None, False

    latest_dps, _ = row_dps[-1]
    used_est = any(est for d, est in row_dps if d is not None)
    if latest_dps is None or latest_dps <= 0:
        return 0, 0, used_est

    streak = 1
    reached_start = True
    cur_dps = latest_dps

    for idx in range(len(row_dps) - 2, -1, -1):
        prev_dps, _ = row_dps[idx]
        if prev_dps is None or prev_dps <= 0:
            reached_start = False
            break
        # Allow a 1.5% rounding/fx tolerance when checking for non-cut dividends
        if cur_dps >= prev_dps * 0.985:
            streak += 1
            cur_dps = prev_dps
        else:
            reached_start = False
            break

    # Mark streak as open-ended (e.g. 15+ yrs) if it runs unbroken back to the earliest fiscal year
    is_open = 1 if (reached_start and len(row_dps) >= 2) else 0
    return streak, is_open, used_est


def _find_value_n_years_ago(
    series: list[tuple[str, float]],
    latest_end: str,
    n_years: int,
) -> tuple[float | None, int]:
    """Find the value ~n_years prior to latest_end by actual date distance (handles 52/53-week calendars)."""
    try:
        d_latest = date.fromisoformat(latest_end[:10])
    except ValueError:
        return None, 0

    target_days = n_years * 365.25
    best: tuple[float, float, int] | None = None
    for end_str, val in series:
        try:
            d_cur = date.fromisoformat(end_str[:10])
        except ValueError:
            continue
        days = (d_latest - d_cur).days
        if days <= 0:
            continue
        err = abs(days - target_days)
        if err <= 120.0:
            span = max(1, round(days / 365.25))
            if best is None or err < best[0]:
                best = (err, val, span)

    if best is not None:
        return best[1], best[2]
    return None, 0


def rebuild_stock_metrics(conn: sqlite3.Connection) -> int:
    """Recompute and store stock_metrics for all securities."""
    conn.execute("DELETE FROM stock_metrics")

    sec_rows = conn.execute(
        "SELECT security_id, cik, sector_group FROM securities ORDER BY security_id"
    ).fetchall()
    sec_ids = [r["security_id"] for r in sec_rows]
    cik_by_sec = {r["security_id"]: r["cik"] for r in sec_rows}
    sector_by_sec = {r["security_id"]: r["sector_group"] for r in sec_rows}
    cik_overrides = load_cik_overrides()

    # Latest and recent quarter-end price maps (recent prices detect whether a post-10-K split already hit latest_price)
    latest_prices: dict[str, tuple[str, float]] = {}
    recent_prices: dict[str, list[float]] = {}
    for r in conn.execute(
        "SELECT security_id, as_of, price_usd FROM quarter_prices ORDER BY security_id, as_of ASC"
    ).fetchall():
        sid = r["security_id"]
        p_val = float(r["price_usd"])
        latest_prices[sid] = (r["as_of"], p_val)
        recent_prices.setdefault(sid, []).append(p_val)

    ttm_map = {
        r["security_id"]: r
        for r in conn.execute("SELECT * FROM financials_ttm").fetchall()
    }

    annual_by_sec: dict[str, list[sqlite3.Row]] = {}
    for r in conn.execute(
        "SELECT * FROM financials_annual ORDER BY security_id, fy_end ASC"
    ).fetchall():
        annual_by_sec.setdefault(r["security_id"], []).append(r)

    db_splits = _load_split_events_from_db(conn)
    records_to_insert: list[tuple[Any, ...]] = []

    for sec_id in sec_ids:
        lp = latest_prices.get(sec_id)
        latest_price_date = lp[0] if lp else None
        latest_price = lp[1] if lp else None

        if is_non_common_ticker(sec_id) or sec_id.upper().endswith(".OLD"):
            ann_rows = []
            latest_ann = None
            ttm = None
        else:
            ann_rows = annual_by_sec.get(sec_id, [])
            latest_ann = ann_rows[-1] if ann_rows else None
            ttm = ttm_map.get(sec_id)
        notes: list[str] = []

        # Headline values from TTM / latest annual row
        latest_dps_ann, latest_dps_est = _effective_dps(latest_ann) if latest_ann else (None, False)

        # Guard against one-time pre-spin / recapitalization cash distributions mistaken for regular dividends
        # (e.g. SOLS $1.5B pre-spin distribution to parent with no dps_declared/dps_paid and 0 in all prior years)
        is_one_time_capital_dist = False
        if (
            latest_ann is not None
            and latest_dps_est
            and latest_dps_ann is not None
            and latest_dps_ann > 0
            and not any(r["dps_declared"] is not None or r["dps_paid"] is not None for r in ann_rows)
            and not any(
                r["dividends_paid"] is not None and float(r["dividends_paid"]) > 0
                for r in ann_rows[:-1]
            )
            and latest_ann["dividends_paid"] is not None
            and float(latest_ann["dividends_paid"]) > max(float(latest_ann["net_income"] or 0.0), 0.0) * 3.0
        ):
            is_one_time_capital_dist = True
            latest_dps_ann = None
            notes.append("Excluded likely one-time pre-spin/capital distribution from recurring dividend metrics")

        dps_ttm = (
            None
            if is_one_time_capital_dist
            else (float(ttm["dps_ttm"]) if (ttm and ttm["dps_ttm"] is not None) else latest_dps_ann)
        )
        eps_ttm = (
            float(ttm["eps_ttm"])
            if (ttm and ttm["eps_ttm"] is not None)
            else (float(latest_ann["eps_diluted"]) if (latest_ann and latest_ann["eps_diluted"] is not None) else None)
        )

        # Guard against stale-price distortions on former holdings whose last implied price predates
        # their latest SEC financials by > 15 months (e.g. FSS 2011 price vs 2025 TTM)
        price_is_stale = False
        fund_ref_date = (
            ttm["period_end"]
            if (ttm and ttm["period_end"])
            else (latest_ann["fy_end"] if latest_ann else None)
        )
        if latest_price_date and fund_ref_date:
            try:
                gap_days = (
                    date.fromisoformat(str(fund_ref_date)[:10])
                    - date.fromisoformat(str(latest_price_date)[:10])
                ).days
                if gap_days > 460:
                    price_is_stale = True
                    notes.append("Price-based ratios omitted (latest implied price predates latest financials)")
                elif gap_days < -730:
                    price_is_stale = True
                    notes.append("Price-based ratios omitted (latest financials predate latest implied price by >2 years)")
            except ValueError:
                pass

        # Align latest_price onto the post-split share basis when a split took effect AFTER latest_price_date
        # (e.g. APH/MNST/SFBS/CRWD split after the latest ETF quarter-end, while BKNG/PIPR split before it)
        ratio_price = latest_price
        if (
            not price_is_stale
            and latest_price
            and latest_price > 0
            and latest_price_date
            and latest_ann is not None
            and latest_ann["split_factor"] is not None
            and abs(float(latest_ann["split_factor"]) - 1.0) > 0.05
        ):
            sp_events: list[tuple[str, float]] = []
            if db_splits is not None:
                sp_events = db_splits.get(sec_id, [])
            else:
                sec_cik = cik_by_sec.get(sec_id)
                if sec_cik:
                    chain = get_cik_chain(sec_id, sec_cik, cik_overrides)
                    raw_cf_dir = RAW_DIR / "edgar" / "companyfacts"
                    cf_payloads = []
                    for c in chain:
                        payload = _load_cached_company_facts(raw_cf_dir, c)
                        if payload is not None:
                            cf_payloads.append(payload)
                    if cf_payloads:
                        _, sp_events = extract_annual_financials(merge_company_facts(cf_payloads))
            if sp_events:
                post_price_factor = 1.0
                for sp_filed, sp_f in sp_events:
                    if sp_filed > latest_price_date:
                        post_price_factor *= sp_f
                if abs(post_price_factor - 1.0) > 0.05:
                    prior_ps = recent_prices.get(sec_id, [])[:-1][-4:]
                    # Only adjust if latest_price has not already shifted by ~1/post_price_factor vs recent quarters
                    # (handles multi-ETF staggered dates where the split occurred 2-3 price points before the 10-Q filing, e.g. DD)
                    already_split_in_price = any(
                        p > 0 and abs((latest_price / p) * post_price_factor - 1.0) <= 0.35
                        for p in prior_ps
                    )
                    if not already_split_in_price:
                        ratio_price = latest_price / post_price_factor
                        notes.append(
                            "Valuation/yield ratios adjusted for stock split occurring after latest ETF reporting date"
                        )

        # Dividend yield, P/E, and P/B based on split-aligned implied quarter-end price
        ttm_yield = (
            (dps_ttm / ratio_price)
            if (
                not price_is_stale
                and dps_ttm is not None
                and dps_ttm >= 0
                and ratio_price
                and ratio_price > 0
            )
            else None
        )
        if ttm_yield is not None and ttm_yield > 1.0:
            ttm_yield = None
            notes.append(
                "Dividend yield omitted (exceeds 100%, likely special/liquidating distribution or split timing)"
            )
        pe_ratio = (
            (ratio_price / eps_ttm)
            if (
                not price_is_stale
                and eps_ttm is not None
                and eps_ttm > 0
                and ratio_price
                and ratio_price > 0
            )
            else None
        )

        # Flag variable/special dividend histories (e.g. BRSL, PGR, ORI, CNA, CHRD, TLF, AD, PPC) in data_notes
        flagged_special_yield = False
        if ttm_yield is not None and not is_one_time_capital_dist and len(ann_rows) >= 2:
            recent_dps = [
                d
                for d, _ in (_effective_dps(r) for r in ann_rows[-5:])
                if d is not None and d > 0
            ]
            prev_dps_val, _ = _effective_dps(ann_rows[-2])
            is_spike = (
                ttm_yield > 0.12
                and dps_ttm is not None
                and (
                    (prev_dps_val is None or prev_dps_val <= 0)
                    or dps_ttm > prev_dps_val * 2.5
                )
            )
            has_drop = any(
                recent_dps[j] < recent_dps[j - 1] * 0.85 for j in range(1, len(recent_dps))
            )
            is_variable = (
                ttm_yield >= 0.04
                and len(recent_dps) >= 3
                and (
                    (has_drop and max(recent_dps) / min(recent_dps) >= 2.5)
                    or (
                        dps_ttm is not None
                        and dps_ttm > statistics.median(recent_dps[:-1]) * 1.8
                    )
                )
            )
            if is_spike or is_variable:
                flagged_special_yield = True
                notes.append(
                    "Variable/special dividend history — trailing yield may differ from regular quarterly rate"
                )
        if ttm_yield is not None and ttm_yield > 0.25 and not flagged_special_yield:
            notes.append(
                "Elevated trailing yield (>25%) — may reflect special/liquidating distributions or sharp price decline"
            )

        eq_latest = (
            float(ttm["total_equity"])
            if (ttm and ttm["total_equity"] is not None)
            else (float(latest_ann["total_equity"]) if (latest_ann and latest_ann["total_equity"] is not None) else None)
        )
        sh_latest = (
            float(ttm["shares_outstanding"])
            if (ttm and ttm["shares_outstanding"] is not None)
            else (
                float(latest_ann["shares_outstanding"] or latest_ann["shares_diluted"])
                if (latest_ann and (latest_ann["shares_outstanding"] or latest_ann["shares_diluted"]))
                else None
            )
        )
        pb_ratio = None
        if (
            not price_is_stale
            and eq_latest is not None
            and eq_latest > 0
            and sh_latest
            and sh_latest > 0
            and ratio_price
            and ratio_price > 0
        ):
            bps = eq_latest / sh_latest
            if bps > 0:
                pb_ratio = ratio_price / bps

        # Same-fiscal-year payout ratios (DPS / EPS and aggregate DividendsPaid / FCF)
        payout_ratio_eps = None
        payout_ratio_fcf = None
        gross_margin = None
        op_margin = None
        roe = None
        roic = None
        equity_ratio = None
        fcf_margin = None
        fcf_ex_sbc_margin = None
        net_debt_to_fcf = None
        interest_coverage = None
        current_ratio = None
        share_change_5y = None

        if latest_ann is not None:
            ann_eps = latest_ann["eps_diluted"]
            if not is_one_time_capital_dist:
                if latest_dps_ann is not None and ann_eps is not None and float(ann_eps) > 0:
                    payout_ratio_eps = latest_dps_ann / float(ann_eps)
                elif (
                    ann_eps is None
                    and latest_ann["dividends_paid"] is not None
                    and latest_ann["net_income"] is not None
                    and float(latest_ann["net_income"]) > 0
                ):
                    payout_ratio_eps = float(latest_ann["dividends_paid"]) / float(latest_ann["net_income"])

                if (
                    latest_ann["dividends_paid"] is not None
                    and latest_ann["fcf"] is not None
                    and float(latest_ann["fcf"]) > 0
                ):
                    payout_ratio_fcf = float(latest_ann["dividends_paid"]) / float(latest_ann["fcf"])

            rev = latest_ann["revenue"]
            if rev is not None and float(rev) > 0:
                rev_f = float(rev)
                if latest_ann["gross_profit"] is not None:
                    gm_raw = float(latest_ann["gross_profit"]) / rev_f
                    if -2.0 <= gm_raw <= 1.05:
                        gross_margin = gm_raw
                if latest_ann["operating_income"] is not None:
                    op_margin = float(latest_ann["operating_income"]) / rev_f
                if latest_ann["fcf"] is not None:
                    fcf_f = float(latest_ann["fcf"])
                    fcf_margin = fcf_f / rev_f
                    if latest_ann["sbc"] is not None:
                        fcf_ex_sbc_margin = (fcf_f - float(latest_ann["sbc"])) / rev_f

            tot_assets_f = (
                float(latest_ann["total_assets"])
                if latest_ann["total_assets"] is not None and float(latest_ann["total_assets"]) > 0
                else None
            )
            sector_group = sector_by_sec.get(sec_id)

            if (
                latest_ann["net_income"] is not None
                and latest_ann["total_equity"] is not None
                and float(latest_ann["total_equity"]) > 0
                and (eq_latest is None or eq_latest > 0)
            ):
                eq_f = float(latest_ann["total_equity"])
                raw_roe = float(latest_ann["net_income"]) / eq_f
                min_eq = (
                    max(tot_assets_f * 0.01, min(1_000_000.0, tot_assets_f * 0.05))
                    if tot_assets_f
                    else 0.0
                )
                if eq_f >= min_eq and abs(raw_roe) <= 5.0:
                    roe = raw_roe
                else:
                    notes.append("ROE omitted (near-zero book equity or extreme ratio)")

            if (
                latest_ann["total_equity"] is not None
                and tot_assets_f is not None
            ):
                equity_ratio = float(latest_ann["total_equity"]) / tot_assets_f

            # ROIC = NOPAT / (Total Equity + Total Debt - Cash)
            ebit = None
            if latest_ann["operating_income"] is not None:
                ebit = float(latest_ann["operating_income"])
            elif latest_ann["pretax_income"] is not None:
                ebit = float(latest_ann["pretax_income"]) + float(latest_ann["interest_expense"] or 0.0)

            if (
                ebit is not None
                and latest_ann["total_equity"] is not None
            ):
                tax_rate = 0.21
                pt = latest_ann["pretax_income"]
                tx = latest_ann["income_tax"]
                if pt is not None and float(pt) > 0 and tx is not None:
                    raw_tr = float(tx) / float(pt)
                    tax_rate = max(0.0, min(0.40, raw_tr))
                nopat = ebit * (1.0 - tax_rate)
                invested_cap = (
                    float(latest_ann["total_equity"])
                    + float(latest_ann["total_debt"] or 0.0)
                    - float(latest_ann["cash"] or 0.0)
                )
                if invested_cap > 0:
                    raw_roic = nopat / invested_cap
                    min_ic = (
                        max(tot_assets_f * 0.01, min(1_000_000.0, tot_assets_f * 0.05))
                        if tot_assets_f
                        else 0.0
                    )
                    if invested_cap >= min_ic and abs(raw_roic) <= 5.0:
                        roic = raw_roic
                    elif sector_group not in ("bank", "insurance", "asset_mgmt"):
                        notes.append("ROIC omitted (near-zero invested capital or extreme ratio)")

            # Interest Coverage = EBIT / Interest Expense
            if ebit is not None and latest_ann["interest_expense"] is not None and float(latest_ann["interest_expense"]) > 0:
                interest_coverage = ebit / float(latest_ann["interest_expense"])

            # Net Debt / FCF
            if (
                latest_ann["total_debt"] is not None
                and latest_ann["fcf"] is not None
                and float(latest_ann["fcf"]) > 0
            ):
                net_debt = float(latest_ann["total_debt"]) - float(latest_ann["cash"] or 0.0)
                net_debt_to_fcf = net_debt / float(latest_ann["fcf"])

            # Current Ratio = Current Assets / Current Liabilities
            if (
                latest_ann["current_assets"] is not None
                and latest_ann["current_liabilities"] is not None
                and float(latest_ann["current_liabilities"]) > 0
            ):
                current_ratio = float(latest_ann["current_assets"]) / float(latest_ann["current_liabilities"])

            # Sector-aware suppression of ratios distorted by specialized accounting (derived from SEC SIC)
            if sector_group == "reit":
                payout_ratio_eps = None
                payout_ratio_fcf = None
                notes.append(
                    "REIT: GAAP EPS/FCF payout ratios omitted (depreciation compresses EPS and GAAP CapEx excludes property acquisitions; FFO/AFFO is industry standard)"
                )
            elif sector_group in ("bank", "insurance"):
                roic = None
                net_debt_to_fcf = None
                fcf_margin = None
                fcf_ex_sbc_margin = None
                payout_ratio_fcf = None
                if sector_group == "insurance":
                    interest_coverage = None
                notes.append(
                    "Financials (bank/insurer): ROIC, Net Debt/FCF, and FCF ratios omitted as not meaningful for financial balance sheets"
                )
            elif sector_group == "asset_mgmt":
                roic = None
                net_debt_to_fcf = None
                notes.append(
                    "Financial / asset manager: ROIC and Net Debt/FCF omitted as not meaningful for financial balance sheets"
                )

        # 5-year share count change (negative indicates net buybacks)
        # Prefer a consistent basis (diluted-to-diluted or outstanding-to-outstanding) anchored
        # to the latest fiscal year and matched by actual fy_end date distance.
        if latest_ann is not None:
            latest_fy_end = str(latest_ann["fy_end"])
            latest_fy_yr = int(latest_fy_end[:4])
            sh_dil_series = [
                (str(r["fy_end"]), float(r["shares_diluted"]))
                for r in ann_rows
                if r["shares_diluted"] is not None and float(r["shares_diluted"]) > 0
            ]
            sh_out_series = [
                (str(r["fy_end"]), float(r["shares_outstanding"]))
                for r in ann_rows
                if r["shares_outstanding"] is not None and float(r["shares_outstanding"]) > 0
            ]
            sh_mixed_series = [
                (str(r["fy_end"]), float(r["shares_diluted"] or r["shares_outstanding"]))
                for r in ann_rows
                if (r["shares_diluted"] or r["shares_outstanding"])
                and float(r["shares_diluted"] or r["shares_outstanding"]) > 0
            ]
            for cand_series in (sh_dil_series, sh_out_series, sh_mixed_series):
                if not cand_series:
                    continue
                le_s, lv_s = cand_series[-1]
                if latest_fy_yr - int(le_s[:4]) > 1:
                    continue
                v5_s, _ = _find_value_n_years_ago(cand_series, le_s, 5)
                if v5_s is not None and v5_s > 0:
                    share_change_5y = (lv_s / v5_s) - 1.0
                    break

        # Consecutive non-cut dividend streak & dividend/revenue CAGRs
        if is_one_time_capital_dist:
            div_streak_years, div_streak_open, used_est_dps = None, None, False
        else:
            div_streak_years, div_streak_open, used_est_dps = _compute_dividend_streak(ann_rows)
        if used_est_dps or (latest_dps_est and not is_one_time_capital_dist):
            notes.append("DPS fallback (dividends_paid/shares) used for missing years")

        dps_series = [
            (str(r["fy_end"]), val)
            for r in ann_rows
            for val, _ in [_effective_dps(r)]
            if val is not None and val >= 0.01
        ]
        rev_series = [
            (str(r["fy_end"]), float(r["revenue"]))
            for r in ann_rows
            if r["revenue"] is not None and float(r["revenue"]) > 0
        ]

        div_cagr_5y = None
        div_cagr_10y = None
        if dps_series and not is_one_time_capital_dist:
            le, lv = dps_series[-1]
            v5, span5 = _find_value_n_years_ago(dps_series, le, 5)
            div_cagr_5y = _calc_cagr(v5, lv, span5)
            v10, span10 = _find_value_n_years_ago(dps_series, le, 10)
            div_cagr_10y = _calc_cagr(v10, lv, span10)

        rev_cagr_5y = None
        if rev_series:
            le, lv = rev_series[-1]
            v5, span5 = _find_value_n_years_ago(rev_series, le, 5)
            rev_cagr_5y = _calc_cagr(v5, lv, span5)

        # 5-year median ROE (requires >= 3 valid years with meaningful positive equity; skips extreme distortions)
        roe_5y_median = None
        if ann_rows:
            roe_vals: list[float] = []
            for r in ann_rows[-5:]:
                if r["net_income"] is not None and r["total_equity"] is not None and float(r["total_equity"]) > 0:
                    eq_r = float(r["total_equity"])
                    assets_r = (
                        float(r["total_assets"])
                        if (r["total_assets"] is not None and float(r["total_assets"]) > 0)
                        else 0.0
                    )
                    min_eq_r = (
                        max(assets_r * 0.01, min(1_000_000.0, assets_r * 0.05))
                        if assets_r > 0
                        else 0.0
                    )
                    if eq_r < min_eq_r:
                        continue
                    r_val = float(r["net_income"]) / eq_r
                    if abs(r_val) <= 5.0:
                        roe_vals.append(r_val)
            if len(roe_vals) >= 3:
                roe_5y_median = float(statistics.median(roe_vals))

        # 5-year FCF CAGR & consecutive positive FCF years (omitted for banks/insurers)
        sector_group_cf = sector_by_sec.get(sec_id)
        fcf_cagr_5y = None
        fcf_positive_years: int | None = None
        if ann_rows and sector_group_cf not in ("bank", "insurance"):
            fcf_series = [
                (str(r["fy_end"]), float(r["fcf"]))
                for r in ann_rows
                if r["fcf"] is not None
            ]
            if fcf_series:
                le_f, lv_f = fcf_series[-1]
                if lv_f > 0:
                    v5_f, span5_f = _find_value_n_years_ago(fcf_series, le_f, 5)
                    if v5_f is not None and v5_f > 0 and span5_f >= 3:
                        fcf_cagr_5y = _calc_cagr(v5_f, lv_f, span5_f)
                # Consecutive positive FCF years walking backward from latest annual row
                streak = 0
                for _, fv in reversed(fcf_series):
                    if fv > 0:
                        streak += 1
                    else:
                        break
                fcf_positive_years = streak

        if not ann_rows:
            if sec_id.endswith(".OLD"):
                notes.append(
                    "Legacy pre-merger/pre-reorganization issuer sharing a reused ticker; held separately from the successor entity during overlap periods"
                )
            else:
                notes.append("No SEC XBRL companyfacts available")

        records_to_insert.append(
            (
                sec_id,
                latest_price_date,
                latest_price,
                round(ttm_yield, 6) if ttm_yield is not None else None,
                round(payout_ratio_eps, 6) if payout_ratio_eps is not None else None,
                round(payout_ratio_fcf, 6) if payout_ratio_fcf is not None else None,
                div_streak_years,
                div_streak_open,
                round(div_cagr_5y, 6) if div_cagr_5y is not None else None,
                round(div_cagr_10y, 6) if div_cagr_10y is not None else None,
                round(rev_cagr_5y, 6) if rev_cagr_5y is not None else None,
                round(gross_margin, 6) if gross_margin is not None else None,
                round(op_margin, 6) if op_margin is not None else None,
                round(roe, 6) if roe is not None else None,
                round(roe_5y_median, 6) if roe_5y_median is not None else None,
                round(roic, 6) if roic is not None else None,
                round(equity_ratio, 6) if equity_ratio is not None else None,
                round(fcf_margin, 6) if fcf_margin is not None else None,
                round(fcf_ex_sbc_margin, 6) if fcf_ex_sbc_margin is not None else None,
                round(fcf_cagr_5y, 6) if fcf_cagr_5y is not None else None,
                fcf_positive_years,
                round(net_debt_to_fcf, 4) if net_debt_to_fcf is not None else None,
                round(interest_coverage, 4) if interest_coverage is not None else None,
                round(current_ratio, 4) if current_ratio is not None else None,
                round(share_change_5y, 6) if share_change_5y is not None else None,
                round(pe_ratio, 4) if pe_ratio is not None else None,
                round(pb_ratio, 4) if pb_ratio is not None else None,
                "; ".join(notes) if notes else None,
            )
        )

    conn.executemany(
        """
        INSERT INTO stock_metrics (
            security_id, latest_price_date, latest_price, ttm_yield,
            payout_ratio_eps, payout_ratio_fcf, div_streak_years, div_streak_open,
            div_cagr_5y, div_cagr_10y, rev_cagr_5y, gross_margin, op_margin, roe, roe_5y_median, roic,
            equity_ratio, fcf_margin, fcf_ex_sbc_margin, fcf_cagr_5y, fcf_positive_years, net_debt_to_fcf,
            interest_coverage, current_ratio, share_change_5y,
            pe_ratio, pb_ratio, data_notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        records_to_insert,
    )
    conn.commit()
    return len(records_to_insert)


def compute_etf_dividend_history(
    conn: sqlite3.Connection,
    etf_id: str,
    splits_cache: dict[tuple[str, ...], list[tuple[str, float]]] | None = None,
) -> dict[str, dict[str, float | None]]:
    """Estimate annual portfolio dividends and weighted average yield across all ETF reporting dates.

    - Aligns each holding's split-adjusted SEC XBRL annual DPS back to the share basis
      on each reporting date using inferred split effective dates.
    - Excludes extreme outliers (yield > 18%) and scales the covered weighted yield to the
      ETF's full equity portfolio value.
    """
    # 1. Collect split events per security (prefer persisted SQLite table; fall back to cached JSON)
    db_splits = _load_split_events_from_db(conn)
    if db_splits is not None:
        sec_splits: dict[str, list[tuple[str, float]]] = db_splits
    else:
        raw_cf_dir = RAW_DIR / "edgar" / "companyfacts"
        cik_overrides = load_cik_overrides()
        cik_map = {
            r["security_id"]: r["cik"]
            for r in conn.execute(
                "SELECT security_id, cik FROM securities WHERE cik IS NOT NULL AND cik != ''"
            ).fetchall()
        }
        splits_by_chain: dict[tuple[str, ...], list[tuple[str, float]]] = (
            splits_cache if splits_cache is not None else {}
        )
        sec_splits = {}
        for sec_id, cik in cik_map.items():
            cik_chain = get_cik_chain(sec_id, cik, cik_overrides)
            if not cik_chain:
                continue
            if cik_chain not in splits_by_chain:
                payloads: list[dict[str, Any]] = []
                for c in cik_chain:
                    payload = _load_cached_company_facts(raw_cf_dir, c)
                    if payload is not None:
                        payloads.append(payload)
                if payloads:
                    try:
                        _, sp = extract_annual_financials(merge_company_facts(payloads))
                        splits_by_chain[cik_chain] = sp
                    except Exception:  # noqa: BLE001
                        splits_by_chain[cik_chain] = []
                else:
                    splits_by_chain[cik_chain] = []
            if splits_by_chain[cik_chain]:
                sec_splits[sec_id] = splits_by_chain[cik_chain]

    # 2. Identify the first reporting date reflecting each split via quarter_prices jumps
    prices_by_sec: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for r in conn.execute(
        "SELECT security_id, as_of, price_usd FROM quarter_prices ORDER BY security_id, as_of"
    ).fetchall():
        prices_by_sec[r["security_id"]].append((r["as_of"], float(r["price_usd"])))

    split_effective_as_of: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for sec_id, sp_list in sec_splits.items():
        plist = prices_by_sec.get(sec_id, [])
        for filed_str, ratio in sp_list:
            d_filed = date.fromisoformat(filed_str)
            win_start = (d_filed - timedelta(days=460)).isoformat()
            best_as_of: str | None = None
            best_err = 999.0
            for i in range(1, len(plist)):
                prev_d, prev_p = plist[i - 1]
                cur_d, cur_p = plist[i]
                if cur_d < win_start or prev_d > filed_str:
                    continue
                if prev_p > 0 and cur_p > 0:
                    jump = prev_p / cur_p
                    err = abs(jump / ratio - 1.0)
                    if err < 0.35 and err < best_err:
                        best_err = err
                        best_as_of = cur_d
            eff = best_as_of or (d_filed - timedelta(days=180)).isoformat()
            split_effective_as_of[sec_id].append((eff, ratio))

    def split_factor_at(sec_id: str, as_of: str) -> float:
        factor = 1.0
        for eff, ratio in split_effective_as_of.get(sec_id, ()):
            if as_of < eff:
                factor *= ratio
        return factor

    # 3. Load effective annual DPS and TTM DPS series
    ann_dps: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for r in conn.execute(
        """
        SELECT security_id, fy_end, dps_declared, dps_paid,
               dividends_paid, shares_diluted, shares_outstanding
        FROM financials_annual
        ORDER BY security_id, fy_end ASC
        """
    ).fetchall():
        dps, _ = _effective_dps(r)
        if dps is not None and dps >= 0:
            ann_dps[r["security_id"]].append((r["fy_end"], float(dps)))

    ttm_dps = {
        r["security_id"]: float(r["dps_ttm"])
        for r in conn.execute(
            "SELECT security_id, dps_ttm FROM financials_ttm WHERE dps_ttm IS NOT NULL"
        ).fetchall()
    }

    def dps_for_date(sec_id: str, as_of: str) -> float | None:
        series = ann_dps.get(sec_id)
        if not series:
            return None
        d_target = date.fromisoformat(as_of)
        best: tuple[int, float] | None = None
        for fy_end, val in series:
            d_fy = date.fromisoformat(fy_end)
            gap = (d_target - d_fy).days
            if -185 <= gap <= 420:
                score = abs(gap) if gap >= 0 else abs(gap) + 90
                if best is None or score < best[0]:
                    best = (score, val)
        if best is not None:
            return best[1]
        if as_of >= series[-1][0]:
            if sec_id in ttm_dps:
                return ttm_dps[sec_id]
            return series[-1][1]
        return None

    # 4. Aggregate portfolio dividends per reporting date
    holdings_by_date: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in conn.execute(
        """
        SELECT as_of, security_id, shares, value_usd
        FROM etf_holdings
        WHERE etf_id = ?
        ORDER BY as_of ASC
        """,
        (etf_id,),
    ).fetchall():
        holdings_by_date[r["as_of"]].append(r)

    result: dict[str, dict[str, float | None]] = {}
    for as_of, rows in sorted(holdings_by_date.items()):
        total_val = sum(float(r["value_usd"]) for r in rows if float(r["value_usd"]) > 0)
        cov_val = 0.0
        div_sum = 0.0

        for r in rows:
            sh = float(r["shares"])
            val = float(r["value_usd"])
            if sh <= 0 or val <= 0:
                continue
            sid = r["security_id"]
            dps_latest = dps_for_date(sid, as_of)
            if dps_latest is None:
                continue
            dps_at_date = dps_latest * split_factor_at(sid, as_of)
            price = val / sh
            yld = dps_at_date / price
            # Exclude extreme outliers caused by XBRL unit quirks or dual-class ratios
            if yld < 0 or yld > 0.18:
                continue
            cov_val += val
            div_sum += sh * dps_at_date

        cov_weight = (cov_val / total_val) if total_val > 0 else 0.0
        if cov_val > 0 and cov_weight >= 0.5:
            est_yield = div_sum / cov_val
            est_total_div = total_val * est_yield
            result[as_of] = {
                "est_annual_dividends_usd": round(est_total_div, 2),
                "est_yield": round(est_yield, 6),
                "div_coverage_weight": round(cov_weight, 4),
            }
        else:
            result[as_of] = {
                "est_annual_dividends_usd": None,
                "est_yield": None,
                "div_coverage_weight": round(cov_weight, 4),
            }

    return result
