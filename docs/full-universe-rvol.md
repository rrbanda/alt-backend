# Full-universe RVOL selection (paper-aligned universe)

Flag: `ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL=true` (default **false**).
Rule: `RULE_MANIFEST["full_universe_rvol_selection"]` (`PUBLISHED_RULE`).
Code: `app/orb_full_universe.py`, hook `orb_session._apply_full_universe_selection`.
Tests: `tests/test_full_universe_rvol.py`.

## What the paper does and what the worker did

Zarattini, Barbon & Aziz (2024, SSRN 4729284) rank **every** eligible US stock
(price > $5, 14-day average volume >= 1M shares, ATR14 > $0.50) by 5-minute
opening-range relative volume (09:30–09:35 volume divided by the average 09:30–09:35
volume over the prior 14 sessions). They trade the top 20 with RVOL >= 1.

The default worker narrows to about 28 stocks at 09:25 from a premarket gap scan,
before any RVOL exists. RVOL is then computed only inside that set.

## Why the worker pre-narrows

| Constraint | Value | Does it force pre-narrowing? |
|---|---|---|
| IEX websocket symbol cap (free plan) | 30 symbols (`STREAM_SYMBOL_CAP`) | Only for **breakout detection after 09:35**. The stream is subscribed before 09:30 so it can build the OR from trades. The OR does not need the stream: `_collect_or_rest_batch` already reads it over REST at 09:35:30. |
| Market-data REST rate limit | 200 req/min per key (free plan). The repo caps itself at 180 (`ALTOGUARDA_ALPACA_DATA_RPM`) with one shared sliding-window limiter. | No. See the request counts below. |
| Bars endpoint shape | `GET /v2/stocks/bars?symbols=A,B,...`. `limit` is the page size across all symbols (max 10,000). `next_page_token` pages. The repo sends 100 symbols per request. | No. 5 one-minute bars × 100 symbols = 500 bars, so each request is one page. |
| Same-day SIP bars | Not available on the free plan (SIP queries must end more than 15 minutes ago) | Forces an **IEX** numerator, so the baseline must be IEX too. See below. |
| 14-session OR baseline | `fetch_or_baseline` costs 1 request per missing weekday per 100 symbols. Results are cached in `orb_volume_baseline` (per symbol, session and feed). | No. It is a one-time cold cost, then about 1 request per 100 symbols per day. |

Conclusion: the pre-narrowing is an artifact of the architecture, not a hard data
limit. It comes from subscribing the stream before RVOL is known. Only the 20
post-selection symbols need to be streamed.

## Request counts and latency

N is the number of eligible symbols after the floors. Expect roughly 1,500–3,000.
This is an estimate, not a measurement: the live key was not used during the investigation.
Every run logs the real `eligible`, request counts and timings.

| Phase | Requests | Wall time at 180 RPM |
|---|---|---|
| Assets list | 1 | <1 s |
| Daily bars (SIP, 45 days, about 12k active tradable `us_equity`) | about 120 | about 40 s, rate-bound |
| IEX daily bars (for the IEX share used by the liquidity cap) | ceil(N/100) = 15–30 | 5–10 s |
| OR baseline, cold cache (about 16 weekdays walked) | 16 × ceil(N/100) = 240–480 | 1.5–2.7 min |
| OR baseline, warm cache (yesterday only) | 15–30 | about 10 s |
| **09:35:30 OR fetch** | **ceil(N/100) = 15–30** | **about 1–4 s.** Concurrency is 4, RTT about 0.2–0.5 s, and the requests fit inside one rate-limit window. |

Premarket preparation therefore takes about 3–4 minutes cold and under about 1.5
minutes warm. It runs as a background task started with the premarket build (about
08:00), so it finishes well before 09:35. It shares the rate limiter, so a worker
that starts after about 09:20 on a cold cache may not finish preparation. In that
case it falls back. The 09:35 burst uses at most 30 of the 180-per-minute budget, which
leaves room for entry quotes.

Alternative considered: `/v2/stocks/snapshots?symbols=` returns a cumulative
`dailyBar`. At 09:35:30 that bar already includes 30 seconds past the OR window, so
we use exact 09:30–09:34 one-minute bars instead.

## IEX and SIP

* Numerator: today's 09:30–09:35 **IEX** volume. Same-day SIP requires Algo Trader Plus.
* Denominator: 14-session average 09:30–09:35 **IEX** volume. The `orb_volume_baseline`
  rows are keyed by feed, so feeds are never mixed. `alt_orb.rvol` documents the
  same-feed requirement.
* IEX carries about 2–3% of consolidated volume. Per symbol, RVOL_IEX ≈ RVOL_SIP ×
  (today's IEX share / 14-day mean IEX share), so the share cancels in the ratio.
  The noise is in the day-to-day share drift and, for thin names, in small-count
  noise. Two mitigations:
  * `ALTOGUARDA_ORB_FULL_UNIVERSE_MIN_IEX_OR_BASELINE` (default 200 IEX shares)
    drops symbols whose baseline is too thin to rank.
  * `attach_iex_volume_share` still scales IEX OR volume up to full-market volume for
    the 1% liquidity cap.
* With a SIP subscription, set the live feed to `sip`. The ranking then matches the
  paper exactly, and the websocket has no symbol cap.
* Validate offline: the backtest bridge (`docs/backtest-bridge.md`) can compare
  IEX-RVOL and SIP-RVOL top-20 overlap from historical bars.

## Runtime behaviour

1. **Premarket.** `prepare_full_universe()` builds the eligible list as follows:
   * active, tradable, non-OTC `us_equity`;
   * not an ETF or ETN by asset-name heuristic, standing in for the paper's CRSP
     share codes 10/11;
   * not SPY or QQQ;
   * price > $5, 20-day ADV >= 1M shares, ATR14 > $0.50.

   It then adds the IEX volume share and the cached 14-session IEX baselines.
   `ALTOGUARDA_ORB_FULL_UNIVERSE_PREP_TIMEOUT_SECONDS` bounds this step.
   If the worker starts at or after **09:00 ET** (late start or restart) this step is
   skipped (`full_universe_prep_skipped reason=LATE_START`): its hundreds of data
   requests would share the rate limiter with the 09:25 freeze rebuild and the OR
   baseline fetch. The session runs on the premarket universe.
2. **Fallback build.** The premarket scan and alt-agi universe are built exactly as
   before. The stream subscribes to them, so the fallback is always armed.
3. **09:35:30.** `select_full_universe()` does the following:
   * runs one batched 1-minute bars pass for every rankable symbol plus the ETF floor;
   * computes RVOL and takes the top 20 with RVOL >= 1, at most 6 per sector
     (`max_names_per_sector`, as for the scan universe). Sector comes from the
     eligibility row, else the premarket universe item, else the premarket scan, else
     the checked-in reference map `app/research/data/orb_sector_map.json` (~2,700
     liquid US stocks, same TradingView taxonomy as the scan). With the map loaded,
     the few names it lacks (new listings) share one "unknown" bucket, also capped at
     6, and are logged in `full_universe_sector_unknown`. If the map is missing they
     stay uncapped (logged `sector_map_unavailable`). Refresh it monthly with
     `python scripts/refresh_sector_map.py` and commit; older than 45 days logs
     `sector_map_stale`;
   * appends the ETF floor (SPY/QQQ, exempt from the threshold as before);
   * carries premarket-scan fields (sector, tv_rvol, ...) onto overlapping names as a
     prior or feature, and logs the overlap.

   `ALTOGUARDA_ORB_FULL_UNIVERSE_OR_TIMEOUT_SECONDS` (default 20 s) bounds this step.
4. **Apply.** The selected symbols are upserted into `orb_universe` with
   `source='full_universe_rvol'` and the selection's own ATR, ADV, prior close and
   rank; a name that was also in the premarket universe has its `scan` row replaced,
   so the F9 restore (`prior_close`) and the `/universe` export use the values that
   were traded on. `orb_sessions.session_stats.universe_source` is set to
   `full_universe_rvol`; restore puts it back into `sess.universe_source` and the
   export returns it as `payload.universe_source`.
   The stream is then re-pointed with `ORBStream.replace_symbols()`, which
   unsubscribes the old symbols first and stays on one connection. The REST bars
   that did the ranking become the finalized OR (`prefer_batch=True`). From here,
   `finalize_candidates` and the rest of the entry path are unchanged.
5. **Fallback.** Any of the following keeps the premarket universe and stream:
   * preparation not finished, failed or empty;
   * fetch timeout;
   * coverage below `ALTOGUARDA_ORB_FULL_UNIVERSE_MIN_COVERAGE` (default 0.5);
   * no stock with RVOL >= 1;
   * a persistence or stream error.

   The worker logs `full_universe_fallback reason=...`.

## Log lines

`full_universe_prepared` (counts and timings), `full_universe_selected` (request
count, coverage, selected symbols with RVOL, overlap with the premarket universe,
fetch and total seconds), `universe_source=full_universe_rvol`, and
`full_universe_fallback reason=...`.

## Fixed in passing

`_collect_or_rest_batch` used `limit=10`. That is the **page size** across all
symbols in the request, so a 30-symbol batch paged through about 18 requests (and up
to about 60 for 100 symbols) of the shared data budget at 09:35. It now uses 10,000:
one request per batch.
