"""Data pipeline. Run by GitHub Actions; can also be run by hand.

    python pipeline.py weekly            # full screen of the liquid universe
    python pipeline.py weekly --rebuild  # also re-check all US stocks for liquidity
    python pipeline.py daily             # check the watchlist against its pivots
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import time
from datetime import date, datetime, timezone

import pandas as pd

import config as C
from screener import alerts as A
from screener import fundamentals as F
from screener import journal as J
from screener import market as M
from screener.indicators import (EMPTY_VCP, detect_vcp, entry_status, leadership, market_correction,
                                 rs_raw, rs_rating, trend_template)
from screener.td_client import TwelveDataClient

log = logging.getLogger("pipeline")

UNIVERSE_PATH = C.DATA_DIR / "universe.csv"
SCREEN_PATH = C.DATA_DIR / "screen.csv"
WATCH_PATH = C.DATA_DIR / "watchlist.csv"
MARKET_PATH = C.DATA_DIR / "market.json"
META_PATH = C.DATA_DIR / "run_meta.json"
SIGNALS_PATH = C.DATA_DIR / "signals_log.csv"
ALERT_STATE_PATH = C.DATA_DIR / "alerts_state.json"

MARKET_SYMBOLS = list(C.BENCHMARKS) + list(C.SECTOR_ETFS)
WATCH_STATUSES = {"Forming", "Ready", "Breakout", "Breakout (weak volume)", "Extended"}
SYMBOL_OK = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            pass
    return default


def save_json(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    def clean(o):
        if isinstance(o, float) and not math.isfinite(o):
            return None
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, list):
            return [clean(v) for v in o]
        return o

    path.write_text(json.dumps(clean(data), indent=1, default=str))


def fetch_prices(client, symbols: list[str]) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    size = max(1, min(C.BATCH_SIZE, client.credits_per_min))
    batches = [symbols[i:i + size] for i in range(0, len(symbols), size)]
    t0 = time.time()
    for k, batch in enumerate(batches, 1):
        got = client.time_series(batch, outputsize=C.HISTORY_BARS)
        out.update(got)
        if k % 5 == 0 or k == len(batches):
            mins = (time.time() - t0) / 60
            log.info("prices: batch %d/%d, %d symbols ok, %.1f min", k, len(batches), len(out), mins)
    missing = len(symbols) - len(out)
    if missing:
        log.info("prices: %d symbols returned no data", missing)
    return out


def last_bar_date(prices: dict[str, pd.DataFrame]) -> str | None:
    spy = prices.get("SPY")
    if spy is not None and len(spy):
        return spy.index[-1].strftime("%Y-%m-%d")
    dates = [df.index[-1] for df in prices.values() if len(df)]
    return max(dates).strftime("%Y-%m-%d") if dates else None


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def drop_duplicate_tickers(client, prices: dict[str, pd.DataFrame], symbols: list[str]) -> set[str]:
    """Old tickers of renamed or merged companies (e.g. CDEV -> PR) can still
    be listed and return the same price history as the new ticker. Group
    symbols with identical recent bars and keep one per group: the one whose
    company profile has a sector, then the shorter / alphabetically first."""
    groups: dict[tuple, list[str]] = {}
    for sym in symbols:
        df = prices.get(sym)
        if df is None or len(df) < 30:
            continue
        tail = df.tail(30)
        key = (tail.index[-1], tuple(tail["close"].round(4)))
        groups.setdefault(key, []).append(sym)
    dupes = [g for g in groups.values() if len(g) > 1]
    if not dupes:
        return set()
    profs = F.profiles_for(client, sorted({s for g in dupes for s in g}))
    dropped: set[str] = set()
    for g in dupes:
        keep = sorted(g, key=lambda s: (not profs.get(s, {}).get("sector"), len(s), s))[0]
        gone = [s for s in g if s != keep]
        dropped.update(gone)
        log.info("duplicate price history: keeping %s, dropping %s", keep, ", ".join(gone))
    return dropped


# ---------------------------------------------------------------------------
# universe
# ---------------------------------------------------------------------------
def universe_candidates(client, rebuild: bool, meta: dict) -> tuple[pd.DataFrame, bool]:
    built = meta.get("universe_built")
    stale = (not built) or (date.today() - date.fromisoformat(built)).days >= C.UNIVERSE_REBUILD_DAYS
    if UNIVERSE_PATH.exists() and not (rebuild or stale):
        cached = pd.read_csv(UNIVERSE_PATH)
        return cached[~cached["symbol"].isin(C.EXCLUDE_SYMBOLS)].reset_index(drop=True), False

    log.info("rebuilding universe from all US common stocks")
    raw = client.stocks()
    if raw.empty:
        raise RuntimeError("/stocks returned nothing; check the API key")
    raw = raw[raw["exchange"].isin(C.EXCHANGES)]
    raw = raw[raw["symbol"].astype(str).str.match(SYMBOL_OK)]
    raw = raw[~raw["symbol"].isin(C.EXCLUDE_SYMBOLS)]
    raw = raw.drop_duplicates("symbol")[["symbol", "name", "exchange"]]
    log.info("universe candidates: %d", len(raw))
    return raw.reset_index(drop=True), True


# ---------------------------------------------------------------------------
# weekly
# ---------------------------------------------------------------------------
def run_weekly(client, rebuild: bool = False) -> None:
    C.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    meta = load_json(META_PATH, {})
    cands, rebuilding = universe_candidates(client, rebuild, meta)
    names = cands.set_index("symbol")[["name", "exchange"]].to_dict("index")

    syms = cands["symbol"].tolist()
    prices = fetch_prices(client, syms + [s for s in MARKET_SYMBOLS if s not in names])
    as_of = last_bar_date(prices)

    # --- trend template + liquidity + leadership ------------------------
    spy = prices.get("SPY")
    mkt_corr = market_correction(spy)
    rows = []
    for sym in syms:
        df = prices.get(sym)
        if df is None or len(df) < 60:
            continue
        tt = trend_template(df)
        if not tt["liquid"]:
            continue
        tt["symbol"] = sym
        tt["rs_raw"] = rs_raw(df["close"])
        tt.update(leadership(df, spy, mkt_corr))
        rows.append(tt)
    screen = pd.DataFrame(rows)
    if screen.empty:
        raise RuntimeError("no liquid stocks scored; aborting without overwriting data")
    dropped = drop_duplicate_tickers(client, prices, screen["symbol"].tolist())
    if dropped:
        screen = screen[~screen["symbol"].isin(dropped)]
    log.info("liquid stocks scored: %d", len(screen))

    if rebuilding:
        liquid = cands[cands["symbol"].isin(screen["symbol"])]
        liquid.to_csv(UNIVERSE_PATH, index=False)
        meta["universe_built"] = date.today().isoformat()
        log.info("universe saved: %d liquid stocks", len(liquid))

    screen["rs_rating"] = rs_rating(screen["rs_raw"])
    screen["c8"] = screen["rs_rating"] >= C.MIN_RS_RATING
    crit = [f"c{i}" for i in range(1, 9)]
    screen[crit] = screen[crit].fillna(False).astype(bool)
    screen["tt_score"] = screen[crit].sum(axis=1)
    screen["tt_pass"] = screen["tt_score"] == 8
    log.info("Trend Template passes: %d", int(screen["tt_pass"].sum()))

    # --- VCP on Trend Template passes -----------------------------------
    vcp_rows = []
    for sym in screen.loc[screen["tt_pass"], "symbol"]:
        v = detect_vcp(prices[sym])
        v["symbol"] = sym
        vcp_rows.append(v)
    vcp = pd.DataFrame(vcp_rows) if vcp_rows else pd.DataFrame(columns=["symbol", *EMPTY_VCP])
    screen = screen.merge(vcp, on="symbol", how="left")
    screen["vcp"] = screen["vcp"].fillna(False).astype(bool)

    # --- fundamentals for passes: VCP setups first, then by RS ------------
    passes = screen[screen["tt_pass"]].sort_values(["vcp", "rs_rating"], ascending=[False, False])
    earn, prof, spent = F.refresh(client, passes["symbol"].tolist(), C.FUNDAMENTAL_CREDIT_BUDGET)
    log.info("fundamentals: %d credits", spent)

    eps_cache = {s: F.metrics_for(earn.get(s)) for s in screen["symbol"]}
    eps = pd.DataFrame([{"symbol": s, **m} for s, m in eps_cache.items()])
    screen = screen.merge(eps, on="symbol", how="left")
    screen["eps_pass"] = [F.eps_pass(m) if m else None for m in eps_cache.values()]
    screen["sector"] = [F.normalize_sector(prof.get(s, {}).get("sector")) for s in screen["symbol"]]
    screen["industry"] = [prof.get(s, {}).get("industry", "") for s in screen["symbol"]]
    screen["name"] = [names.get(s, {}).get("name", "") for s in screen["symbol"]]
    screen["exchange"] = [names.get(s, {}).get("exchange", "") for s in screen["symbol"]]
    screen["as_of"] = as_of

    screen = screen.sort_values(["tt_pass", "vcp", "rs_rating"], ascending=False)
    screen.to_csv(SCREEN_PATH, index=False, float_format="%.6g")

    # --- watchlist --------------------------------------------------------
    old = pd.read_csv(WATCH_PATH) if WATCH_PATH.exists() else pd.DataFrame()
    wl = screen[screen["vcp"] & screen["vcp_status"].isin(WATCH_STATUSES)].copy()
    for col in ("eps_note", "eps_pass", "next_report"):
        if col not in wl:
            wl[col] = None
    wl = wl[["symbol", "name", "sector", "rs_rating", "pivot", "pivot_date", "stop", "risk_pct",
             "close", "dist_to_pivot", "entry_risk", "vcp_status", "breakout_date", "breakout_vol_ratio",
             "contractions", "depths", "eps_pass", "eps_note", "next_report",
             "corr_depth", "corr_ratio", "held_up", "rs_line_high", "rs_line_leads"]].copy()
    wl["added"] = as_of
    if not old.empty and "added" in old:
        keep_added = old.set_index("symbol")["added"].to_dict()
        wl["added"] = [keep_added.get(s, as_of) for s in wl["symbol"]]
    wl["tt_ok"] = True
    wl["updated"] = as_of
    _log_new_breakouts(old, wl, as_of)
    wl.to_csv(WATCH_PATH, index=False, float_format="%.6g")
    log.info("watchlist: %d names", len(wl))

    # --- market context ---------------------------------------------------
    mk = M.build(prices)
    passers = screen[screen["tt_pass"]]
    mk["breadth"] = {
        "liquid": int(len(screen)),
        "tt_pass": int(screen["tt_pass"].sum()),
        "pct_above_200": float((screen["close"] > screen["sma200"]).mean()),
        "pct_above_50": float((screen["close"] > screen["sma50"]).mean()),
        "vcp_setups": int(len(wl)),
        "tt_pass_by_sector": passers["sector"].replace("", "Unknown").value_counts().to_dict(),
    }
    mk["correction"] = _corr_json(mkt_corr)
    mk["as_of"] = as_of
    mk["weekly_scan_at"] = now_utc()
    mk["daily_check_at"] = None
    save_json(MARKET_PATH, mk)

    if A.configured():
        state = load_json(ALERT_STATE_PATH, {})
        state["market"] = A.market_state(mk)
        save_json(ALERT_STATE_PATH, state)
        A.send(A.weekly_summary(mk, wl, as_of))

    meta.update(last_weekly=now_utc(), last_weekly_credits=client.credits_used, as_of=as_of)
    save_json(META_PATH, meta)
    log.info("weekly done: %d credits", client.credits_used)


# ---------------------------------------------------------------------------
# daily
# ---------------------------------------------------------------------------
def journal_avg_gain(trades, exits):
    """Average winner from the journal, once there are at least 5 closed trades."""
    if trades is None or trades.empty:
        return None
    t = J.enrich(trades, exits)
    perf = J.performance(t[t["status"] == "closed"]) if not t.empty else {}
    if perf and perf["trades"] >= 5 and perf["avg_gain"] == perf["avg_gain"]:
        return perf["avg_gain"]
    return None


def sample_breakout(avg_gain=None) -> str | None:
    """A sample breakout alert built from a real watchlist stock (no API calls)."""
    if not WATCH_PATH.exists():
        return None
    wl = pd.read_csv(WATCH_PATH)
    if wl.empty or "stop" not in wl:
        return None
    order = {"Breakout": 0, "Breakout (weak volume)": 1, "Ready": 2}
    wl = wl[wl["vcp_status"].isin(order) & (wl["stop"] > 0)].copy()
    if wl.empty:
        return None
    wl["_o"] = wl["vcp_status"].map(order)
    r = wl.sort_values(["_o", "rs_rating"], ascending=[True, False]).iloc[0].to_dict()
    r["close"] = A.plan_entry(r)
    return ("🧪 <b>Sample breakout alert</b> (format test, not a signal):\n"
            + A.breakout_message(r, avg_gain))


def run_daily(client) -> None:
    C.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    wl = pd.read_csv(WATCH_PATH) if WATCH_PATH.exists() else pd.DataFrame()
    if not wl.empty:
        wl = wl[~wl["symbol"].isin(C.EXCLUDE_SYMBOLS)].reset_index(drop=True)
    syms = wl["symbol"].tolist() if not wl.empty else []
    trades, exits = load_open_journal()
    held = sorted(set(trades.loc[trades["status"] == "open", "symbol"])) if not trades.empty else []
    fetch = list(dict.fromkeys(syms + held + MARKET_SYMBOLS))
    prices = fetch_prices(client, fetch)
    as_of = last_bar_date(prices)

    spy = prices.get("SPY")
    mkt_corr = market_correction(spy)
    old = wl.copy()
    if not wl.empty:
        for col in ("corr_depth", "corr_ratio"):
            if col not in wl:
                wl[col] = float("nan")
        for col in ("held_up", "rs_line_high", "rs_line_leads"):
            wl[col] = wl[col].astype(object) if col in wl else None
        if "entry_risk" not in wl:
            wl["entry_risk"] = float("nan")
        for col in ("vcp_status", "breakout_date", "updated"):
            wl[col] = wl[col].astype(object)
        for i, r in wl.iterrows():
            df = prices.get(r["symbol"])
            if df is None or not len(df):
                continue
            pdate = r.get("pivot_date") if isinstance(r.get("pivot_date"), str) else None
            st = entry_status(df, float(r["pivot"]), float(r["stop"]), pdate)
            tt = trend_template(df)
            wl.at[i, "close"] = float(df["close"].iloc[-1])
            wl.at[i, "dist_to_pivot"] = st["dist_to_pivot"]
            wl.at[i, "entry_risk"] = st["entry_risk"]
            wl.at[i, "vcp_status"] = st["vcp_status"]
            wl.at[i, "breakout_date"] = st["breakout_date"]
            wl.at[i, "breakout_vol_ratio"] = st["breakout_vol_ratio"]
            wl.at[i, "tt_ok"] = bool(all(tt.get(f"c{k}") for k in range(1, 8)))
            for k, v in leadership(df, spy, mkt_corr).items():
                if k in ("corr_depth", "corr_ratio", "held_up", "rs_line_high", "rs_line_leads"):
                    wl.at[i, k] = v
            wl.at[i, "updated"] = df.index[-1].strftime("%Y-%m-%d")
        _log_new_breakouts(old, wl, as_of)
        wl.to_csv(WATCH_PATH, index=False, float_format="%.6g")

    mk = load_json(MARKET_PATH, {})
    fresh = M.build(prices)
    mk["indexes"], mk["sectors"] = fresh["indexes"], fresh["sectors"]
    mk["correction"] = _corr_json(mkt_corr)
    mk["daily_as_of"] = as_of
    mk["daily_check_at"] = now_utc()
    save_json(MARKET_PATH, mk)

    # --- alerts -----------------------------------------------------------
    state = load_json(ALERT_STATE_PATH, {})
    sc = pd.read_csv(SCREEN_PATH) if SCREEN_PATH.exists() else pd.DataFrame()
    next_reports = sc.set_index("symbol")["next_report"].to_dict() if "next_report" in sc else {}
    msgs = A.market_alert(mk, state)
    msgs += A.position_alerts(trades, exits, prices, next_reports, state, date.today())
    msgs += A.watchlist_alerts(old, wl, state, journal_avg_gain(trades, exits))
    send_alerts(msgs, f"<b>SEPA daily check</b> · close of {as_of}")
    save_json(ALERT_STATE_PATH, state)

    meta = load_json(META_PATH, {})
    meta.update(last_daily=now_utc(), last_daily_credits=client.credits_used)
    save_json(META_PATH, meta)
    log.info("daily done: %d symbols, %d credits", len(syms), client.credits_used)


def load_open_journal():
    """(trades, exits) from Supabase, or empty frames if not configured / unreachable."""
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        return pd.DataFrame(), pd.DataFrame()
    try:
        j = J.SupabaseJournal(url, key)
        return j.trades(), j.exits()
    except Exception as e:  # never let the journal break the data run
        log.warning("journal unavailable: %s", e)
        return pd.DataFrame(), pd.DataFrame()


def send_alerts(messages: list[str], header: str) -> None:
    if not messages:
        log.info("no new alerts")
        return
    A.send(header + "\n\n" + "\n\n".join(messages))


def _corr_json(c: dict) -> dict:
    start = c.get("start")
    return {"since": start.strftime("%Y-%m-%d") if start is not None else None, "spy_depth": c.get("depth")}


def _log_new_breakouts(old: pd.DataFrame, new: pd.DataFrame, as_of: str | None) -> None:
    prev = old.set_index("symbol")["vcp_status"].to_dict() if not old.empty else {}
    hits = new[new["vcp_status"].astype(str).str.startswith("Breakout")]
    hits = hits[[not str(prev.get(s, "")).startswith("Breakout") for s in hits["symbol"]]]
    if hits.empty:
        return
    rec = hits[["symbol", "vcp_status", "pivot", "close", "breakout_vol_ratio", "stop"]].copy()
    rec.insert(0, "date", as_of)
    rec.to_csv(SIGNALS_PATH, mode="a", header=not SIGNALS_PATH.exists(), index=False, float_format="%.6g")
    log.info("new breakouts: %s", ", ".join(rec["symbol"]))


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["weekly", "daily", "test-alert"])
    p.add_argument("--rebuild", action="store_true", help="re-check all US stocks for liquidity")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    C.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if a.mode == "test-alert":
        trades, exits = load_open_journal()
        n_open = int((trades["status"] == "open").sum()) if not trades.empty else 0
        journal = (f"Journal connected: {n_open} open trade(s)." if os.environ.get("SUPABASE_URL")
                   else "Journal not connected (SUPABASE_URL / SUPABASE_SERVICE_KEY secrets missing).")
        ok = A.send(f"✅ <b>SEPA alerts are working.</b>\n{journal}")
        if not ok:
            log.error("test alert failed: check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
            return 1
        sample = sample_breakout(journal_avg_gain(trades, exits))
        if sample:
            A.send(sample)
        return 0
    client = TwelveDataClient(C.API_KEY, C.CREDITS_PER_MIN)
    if a.mode == "weekly":
        run_weekly(client, a.rebuild)
    else:
        run_daily(client)
    return 0


if __name__ == "__main__":
    sys.exit(main())
