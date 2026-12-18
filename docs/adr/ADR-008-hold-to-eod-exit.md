# ADR-008: Hold to EOD — Remove the 2R Profit Target

**Status:** Accepted (owner decision)  
**Date:** 2026-12-16  
**Supersedes:** the take-profit leg of ADR-001 (the atomic stop leg is kept)

## Decision

ALT-ORB-01 exits only via the protective stop or the EOD flatten
(`eod_liquidation_min_before_close = 15`). `RULE_MANIFEST["profit_target_r"]` (2.0,
ALT_ADAPTATION) is removed and replaced by `RULE_MANIFEST["exit_rule"] = "stop_or_eod"`
(PUBLISHED_RULE).

## Rationale

Zarattini, Barbon & Aziz (2024, SSRN 4729284) hold ORB trades to the close. The
strategy has a low win rate; its edge comes from a small number of large winners.
A fixed 2R target caps exactly those trades.

## Implementation

- Entries are submitted as Alpaca **OTO** orders (`order_class=oto`, `stop_loss` only).
  The stop activates atomically on fill, preserving ADR-001's zero-unprotected-window
  property. `BuyIntent` no longer has a `take_profit_price` field, so no ORB code path
  can request a take-profit leg; `_submit_profit_target` is deleted.
- `_record_bracket_submission` records only the STOP command and marks the DB position
  PROTECTED when the stop leg ID is known.
- Legacy cleanup paths (`_eod_cancel_target_order`, `_cancel_residual_target`,
  `_adopt_bracket_legs` target handling) are kept: they only cancel/adopt TARGET legs
  of positions opened before this change and are no-ops otherwise.
- Backtest `production()` preset sets `profit_target_r=None`.

## Consequences

- The RULE_MANIFEST digest (`alt_orb.config()["digest"]`) changes, so `config_digest`
  and `candidate_snap_id` differ from sessions run by the previous image. `VERSION`
  stays `1.0.0` (F9 restore keys on it); deploy only between sessions.
- Unchanged and worth an owner review: the live stop is the OR low
  (`orb_or_collection` → `stop_at_or_low`), not `stop_atr_multiple` = 0.10×ATR as the
  manifest row suggests; and the 1R breakeven stop move (`_check_and_move_breakeven`)
  is not in the manifest and is not part of the paper's hold-to-close rule.
  *Update:* the breakeven move is now governed by `RULE_MANIFEST["breakeven_at_r"]`, which
  is `None` (off live), so the stop stays at the OR low until it fills or the EOD exit.
  See `docs/stop-loss.md` step 5.
