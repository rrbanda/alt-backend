"""Daily panel for the ALT-SWING-01 simulator (dataset daily-sip-2015-2026 + survivorship v4).

Builds aligned date × symbol matrices from three sources:

1. the base dataset (``holdout_data``): Alpaca active and inactive assets;
2. the v4 supplement (``swing_v4``): bars of delisted tickers missing from the asset list,
   cut at their delisting date (``scripts/swing_data.py``);
3. reused tickers: an asset-list ticker with a delisting record whose series breaks at that
   date (a gap of more than 5 calendar days, or an open more than 25% from the last close).
   It is split, so the old issuer becomes ``SYM~YYYY-MM-DD`` and ends there.

Then it removes the hazards that would corrupt a stock-selection backtest:
- **ETFs/ETPs:** the asset flag, plus ``CURATED_ETPS`` for delisted products the asset list
  doesn't know.
- **Duplicate series:** one issuer served under two tickers, e.g. FB and META. The shorter
  copy is dropped, so the strategy can never hold the same company twice.
- **Never-eligible symbols:** the prefilter keeps only symbols that at some date pass the
  price and liquidity floors. That is a necessary condition of the universe rule, so it can't
  change a decision; it only saves memory.

Split dates come from the unadjusted/adjusted close ratio (Amendment 1). Benchmark total
returns (SPY, RSP, BIL) add cash dividends on ex-dates to split-adjusted closes.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from app.swing.rules import SwingRules

logger = logging.getLogger(__name__)

BENCHMARKS = ("SPY", "RSP", "BIL")
SPLIT_RATIO_TOL = 0.01
REUSE_GAP_DAYS = 5
REUSE_JUMP = 0.25
DUPLICATE_SHARE = 0.9

# Delisted exchange-traded products absent from Alpaca's asset list. They can't be flagged
# as ETFs from the asset file, so they are listed by hand after reviewing every supplement
# ticker that passes the prefilter (see build_panel's ``review`` output).
CURATED_ETPS: frozenset[str] = frozenset({
    # ETFs / ETNs / closed-end funds (renamed or delisted, so absent from the asset list)
    "SPLG", "RSX", "AMJ", "ARKB", "FNGA", "FNGB", "FBGX", "MOON", "PIN", "RYT", "BIGZ",
    "IBDR", "IBTD", "IBTE", "BSCO", "BSCP",
    # not identifiable with certainty as common stock: excluded rather than guessed
    "XXXX", "MKUL", "RKLZ", "RYZB", "IVP",
    # 4-letter non-common securities the suffix rule cannot see (equity units, depositary pfd)
    "PCGU", "BDXB",
})
# Exchange suffixes of non-common securities: warrants, rights, units, preferreds.
_NON_COMMON_SUFFIXES = (".WS", ".W", ".U", ".R", ".PR", ".P")
_NON_COMMON_FIFTH = ("W", "R", "U", "P")

_PRICE_COLS = ("open", "high", "low", "close")


@dataclass
class Panel:
    """Aligned daily matrices (rows = sessions, columns = symbols; NaN = no bar)."""

    dates: pd.DatetimeIndex
    symbols: list[str]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    raw_close: np.ndarray
    spy_close: np.ndarray
    benchmark_returns: pd.DataFrame          # daily total returns: SPY, RSP, BIL
    split_sessions: dict[int, set[int]]      # column → row indices where a split takes effect
    last_row: np.ndarray                     # last row with a bar, per column (-1 if none)
    # column → {row: cash dividend per split-adjusted share, on the ex-date row}
    dividends: dict[int, dict[int, float]] = field(default_factory=dict)
    # non-stock symbols (e.g. ETFs a strategy trades) included as columns, never in a stock universe
    instruments: tuple[str, ...] = ()
    report: dict[str, object] = field(default_factory=dict)


def _read_years(directory: Path, columns: list[str] | None = None) -> pd.DataFrame:
    files = sorted(directory.glob("*.parquet"))
    return pd.concat([pd.read_parquet(f, columns=columns) for f in files], ignore_index=True)


def _typed(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"].astype(str).str[:10])
    for col in (c for c in (*_PRICE_COLS, "volume") if c in df):
        df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    return df.drop_duplicates(["symbol", "date"], keep="first")


def split_reused_tickers(adj: pd.DataFrame, raw: pd.DataFrame,
                         reused: dict[str, str]) -> tuple[pd.DataFrame, pd.DataFrame, list[str]]:
    """Rename the old issuer's bars of each reused ticker whose series breaks at its date."""
    adj_rows = adj.groupby("symbol").indices
    raw_rows = raw.groupby("symbol").indices
    adj_sym, raw_sym = adj["symbol"].to_numpy(copy=True), raw["symbol"].to_numpy(copy=True)
    renamed: list[str] = []
    for sym, last in sorted(reused.items()):
        if sym not in adj_rows:
            continue
        cutoff = pd.Timestamp(last)
        rows = adj.iloc[adj_rows[sym]].sort_values("date")
        before, after = rows[rows["date"] <= cutoff], rows[rows["date"] > cutoff]
        if before.empty or after.empty:
            continue
        gap = (after["date"].iloc[0] - before["date"].iloc[-1]).days
        jump = abs(after["open"].iloc[0] / before["close"].iloc[-1] - 1.0)
        if gap <= REUSE_GAP_DAYS and jump <= REUSE_JUMP:
            continue
        alias = f"{sym}~{last}"
        adj_sym[before.index.to_numpy()] = alias
        if sym in raw_rows:
            idx = raw_rows[sym]
            raw_sym[idx[raw["date"].to_numpy()[idx] <= cutoff.to_datetime64()]] = alias
        renamed.append(alias)
    return adj.assign(symbol=adj_sym), raw.assign(symbol=raw_sym), renamed


def duplicate_series(adj: pd.DataFrame) -> list[str]:
    """Symbols whose bars duplicate another symbol's on ≥ 90% of their sessions (shorter one)."""
    key = adj["date"].astype("int64").astype(str) + "|" + adj["close"].round(6).astype(str) \
        + "|" + adj["volume"].astype("int64").astype(str)
    counts = adj.groupby("symbol").size()
    shared = adj.assign(key=key).groupby("key")["symbol"].agg(list)
    shared = shared[shared.map(len) > 1]
    pair_hits: dict[tuple[str, str], int] = {}
    for syms in shared:
        for i, a in enumerate(sorted(syms)):
            for b in sorted(syms)[i + 1:]:
                pair_hits[(a, b)] = pair_hits.get((a, b), 0) + 1
    drop: set[str] = set()
    for (a, b), hits in pair_hits.items():
        shorter = a if counts[a] < counts[b] or (counts[a] == counts[b] and a > b) else b
        if hits >= DUPLICATE_SHARE * counts[shorter]:
            drop.add(shorter)
    return sorted(drop)


def non_common(symbols: set[str]) -> set[str]:
    """Warrants, rights, units and preferreds by exchange naming convention.

    A dotted suffix (``CCIV.WS``, ``NEE.PRR``), or a fifth letter W/R/U/P on a 5-letter ticker
    (``DWACW``, ``QRTEP``). Bankrupt common stock (fifth letter Q) is kept: those losses are
    real.
    """
    out = set()
    for sym in symbols:
        base = sym.partition("~")[0].upper()
        ticker, dot, suffix = base.partition(".")
        if dot and any(f".{suffix}".startswith(s) for s in _NON_COMMON_SUFFIXES):
            out.add(sym)
        elif not dot and len(ticker) == 5 and ticker[-1] in _NON_COMMON_FIFTH:
            out.add(sym)
    return out


def prefilter(adj: pd.DataFrame, raw: pd.DataFrame, rules: SwingRules) -> set[str]:
    """Symbols that pass the price floor and the dollar-volume floor on some session."""
    dv = (adj["close"] * adj["volume"]).groupby(adj["symbol"]).transform(
        lambda s: s.rolling(rules.adv_window, min_periods=rules.adv_window).mean())
    liquid = set(adj.loc[dv >= rules.min_adv_usd, "symbol"])
    priced = set(raw.loc[raw["close"] >= rules.min_price, "symbol"])
    return liquid & priced


def split_rows(adj_close: np.ndarray, raw_close: np.ndarray) -> dict[int, set[int]]:
    """Per column, the rows where raw/adjusted close changes by more than 1% (a split)."""
    out: dict[int, set[int]] = {}
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = raw_close / adj_close
    for col in range(ratio.shape[1]):
        series = pd.Series(ratio[:, col]).dropna()
        change = (series / series.shift(1) - 1.0).abs()
        rows = set(change.index[change > SPLIT_RATIO_TOL].tolist())
        if rows:
            out[col] = rows
    return out


def total_returns(adj: pd.DataFrame, dividends: pd.DataFrame,
                  dates: pd.DatetimeIndex) -> pd.DataFrame:
    """Daily total returns of the benchmarks: (close + dividend on ex-date) / prev close − 1."""
    out = {}
    for sym in BENCHMARKS:
        close = adj[adj["symbol"] == sym].set_index("date")["close"].reindex(dates).ffill()
        div = dividends[dividends["symbol"] == sym].copy()
        div["ex_date"] = pd.to_datetime(div["ex_date"])
        cash = div.groupby("ex_date")["rate"].sum().reindex(dates).fillna(0.0)
        out[sym] = ((close + cash) / close.shift(1) - 1.0).fillna(0.0)
    return pd.DataFrame(out, index=dates)


def stock_dividends(path: Path, symbols: list[str], dates: pd.DatetimeIndex,
                    adj_close: np.ndarray, raw_close: np.ndarray,
                    extra: Path | None = None) -> dict[int, dict[int, float]]:
    """Cash dividends per split-adjusted share, keyed by column and ex-date row.

    Alpaca rates are per share on the ex-date. The panel's share counts are split-adjusted,
    so each rate is scaled by adjusted/unadjusted close on that row. An alias ``SYM~cutoff``
    takes ``SYM``'s dividends up to its cutoff.
    """
    frames = [pd.read_parquet(f) for f in (path, extra) if f is not None and f.exists()]
    if not frames:
        return {}
    div = pd.concat(frames, ignore_index=True).drop_duplicates(["symbol", "ex_date", "rate"])
    div["ex_date"] = pd.to_datetime(div["ex_date"])
    by_symbol = {s: g for s, g in div.groupby("symbol")}
    row_of = {d: i for i, d in enumerate(dates)}
    out: dict[int, dict[int, float]] = {}
    for col, sym in enumerate(symbols):
        ticker, _, cutoff = sym.partition("~")
        rows = by_symbol.get(ticker)
        if rows is None:
            continue
        if cutoff:
            rows = rows[rows["ex_date"] <= pd.Timestamp(cutoff)]
        for ex, rate in zip(rows["ex_date"], rows["rate"], strict=True):
            r = row_of.get(ex)
            if r is None or np.isnan(adj_close[r, col]) or np.isnan(raw_close[r, col]):
                continue
            scale = adj_close[r, col] / raw_close[r, col] if raw_close[r, col] > 0 else 1.0
            out.setdefault(col, {})[r] = out.get(col, {}).get(r, 0.0) + float(float(rate) * scale)
    return out


def _supplement(swing_dir: Path) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, str]]:
    rows = json.loads((swing_dir / "supplement.json").read_text())
    reused = {r["symbol"]: r["last_date"] for r in rows
              if r["in_asset_list"] and r["last_date"] < "9999"}
    adj = pd.read_parquet(swing_dir / "supplement_daily.parquet")
    raw = pd.read_parquet(swing_dir / "supplement_daily_raw.parquet")[["symbol", "date", "close"]]
    return adj, raw, reused


def _pivot(df: pd.DataFrame, value: str, dates: pd.DatetimeIndex,
           symbols: list[str]) -> np.ndarray:
    wide = df.pivot(index="date", columns="symbol", values=value)
    out: np.ndarray = wide.reindex(index=dates, columns=symbols).to_numpy(dtype=float)
    return out


def build_panel(base_dir: Path, swing_dir: Path, rules: SwingRules,
                instruments: tuple[str, ...] = ()) -> Panel:
    """Load, clean and align everything the simulator needs (see module docstring)."""
    assets = pd.read_parquet(base_dir / "assets.parquet")
    etfs = set(assets.loc[assets["is_etf"].astype(bool), "symbol"])
    base_adj = _typed(_read_years(base_dir / "daily",
                                  ["symbol", "date", "open", "high", "low", "close", "volume"]))
    base_raw = _typed(_read_years(base_dir / "daily_raw", ["symbol", "date", "close"]))
    sup_adj, sup_raw, reused = _supplement(swing_dir)
    sup_adj, sup_raw = _typed(sup_adj), _typed(sup_raw)
    sup_adj = sup_adj[~sup_adj["symbol"].isin(base_adj["symbol"].unique())]
    sup_raw = sup_raw[sup_raw["symbol"].isin(sup_adj["symbol"].unique())]
    adj = pd.concat([base_adj, sup_adj], ignore_index=True)
    raw = pd.concat([base_raw, sup_raw], ignore_index=True)
    adj, raw, renamed = split_reused_tickers(adj, raw, reused)

    dates = pd.DatetimeIndex(sorted(adj.loc[adj["symbol"] == "SPY", "date"].unique()))
    bench = total_returns(adj, pd.read_parquet(swing_dir / "dividends.parquet"), dates)
    spy_close = adj[adj["symbol"] == "SPY"].set_index("date")["close"].reindex(dates).to_numpy()

    excluded = etfs | CURATED_ETPS | non_common(set(adj["symbol"].unique()))
    stocks = adj[~adj["symbol"].isin(excluded)]
    keep = prefilter(stocks, raw, rules)
    stocks = stocks[stocks["symbol"].isin(keep)]
    dups = duplicate_series(stocks)
    stocks = stocks[~stocks["symbol"].isin(dups)]
    extra = adj[adj["symbol"].isin(instruments)]
    stocks = pd.concat([stocks[~stocks["symbol"].isin(instruments)], extra], ignore_index=True)
    stocks = stocks[stocks["date"].isin(dates)]
    raw = raw[raw["symbol"].isin(stocks["symbol"].unique()) & raw["date"].isin(dates)]

    symbols = sorted(stocks["symbol"].unique())
    mats = {c: _pivot(stocks, c, dates, symbols) for c in (*_PRICE_COLS, "volume")}
    raw_close = _pivot(raw, "close", dates, symbols)
    has_bar = ~np.isnan(mats["close"])
    last_row = np.where(has_bar.any(axis=0),
                        len(dates) - 1 - np.argmax(has_bar[::-1], axis=0), -1)
    kept_supplement = sorted(set(sup_adj["symbol"].unique()) & set(symbols))
    report: dict[str, object] = {
        "sessions": len(dates), "symbols": len(symbols),
        "supplement_symbols_kept": kept_supplement,
        "reused_tickers_split": renamed, "duplicates_dropped": dups,
        "stock_dividends": (swing_dir / "stock_dividends.parquet").exists(),
    }
    logger.info("panel: %d sessions × %d symbols (%d from the v4 supplement, %d reused splits, "
                "%d duplicates dropped)", len(dates), len(symbols), len(kept_supplement),
                len(renamed), len(dups))
    return Panel(dates=dates, symbols=symbols, open=mats["open"], high=mats["high"],
                 low=mats["low"], close=mats["close"], volume=mats["volume"],
                 raw_close=raw_close, spy_close=spy_close, benchmark_returns=bench,
                 split_sessions=split_rows(mats["close"], raw_close), last_row=last_row,
                 dividends=stock_dividends(swing_dir / "stock_dividends.parquet", symbols, dates,
                                           mats["close"], raw_close,
                                           extra=swing_dir / "dividends.parquet"),
                 instruments=tuple(s for s in instruments if s in symbols),
                 report=report)


def build_instrument_panel(base_dir: Path, swing_dir: Path,
                           instruments: tuple[str, ...]) -> Panel:
    """A panel of only ``instruments`` (plus SPY and the benchmarks), for strategies with no
    stock universe (ETF allocators). Same cleaning, returns and dividends as ``build_panel``,
    but it reads only those symbols' rows, so it needs a fraction of the memory."""
    want = sorted(set(instruments) | {"SPY"} | set(BENCHMARKS))
    flt = [("symbol", "in", want)]

    def read(directory: Path, columns: list[str]) -> pd.DataFrame:
        files = sorted(directory.glob("*.parquet"))
        return pd.concat([pd.read_parquet(f, columns=columns, filters=flt) for f in files],
                         ignore_index=True)

    adj = _typed(read(base_dir / "daily", ["symbol", "date", "open", "high", "low", "close",
                                           "volume"]))
    raw = _typed(read(base_dir / "daily_raw", ["symbol", "date", "close"]))
    dates = pd.DatetimeIndex(sorted(adj.loc[adj["symbol"] == "SPY", "date"].unique()))
    bench = total_returns(adj, pd.read_parquet(swing_dir / "dividends.parquet"), dates)
    spy_close = adj[adj["symbol"] == "SPY"].set_index("date")["close"].reindex(dates).to_numpy()
    held = adj[adj["symbol"].isin(instruments) & adj["date"].isin(dates)]
    raw = raw[raw["symbol"].isin(instruments) & raw["date"].isin(dates)]
    symbols = sorted(held["symbol"].unique())
    mats = {c: _pivot(held, c, dates, symbols) for c in (*_PRICE_COLS, "volume")}
    raw_close = _pivot(raw, "close", dates, symbols)
    has_bar = ~np.isnan(mats["close"])
    last_row = np.where(has_bar.any(axis=0),
                        len(dates) - 1 - np.argmax(has_bar[::-1], axis=0), -1)
    return Panel(dates=dates, symbols=symbols, open=mats["open"], high=mats["high"],
                 low=mats["low"], close=mats["close"], volume=mats["volume"],
                 raw_close=raw_close, spy_close=spy_close, benchmark_returns=bench,
                 split_sessions=split_rows(mats["close"], raw_close), last_row=last_row,
                 dividends=stock_dividends(swing_dir / "stock_dividends.parquet", symbols, dates,
                                           mats["close"], raw_close,
                                           extra=swing_dir / "dividends.parquet"),
                 instruments=tuple(symbols),
                 report={"sessions": len(dates), "symbols": len(symbols),
                         "instrument_only": True})
