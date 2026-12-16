"""Describe the 20 raw candle responses; agreement gates authorize scoring.

This does not score predictions or carry quotes into missing minutes.
"""

from decimal import Decimal

from kwb.schemas import HistoricalCandleResponseInput, LiveCandleResponseInput
from kwb.store import read_envelopes, strict_json


def inspect_pilot(plan, paths):
    if len(plan) != 20 or len(paths) != 20:
        raise ValueError("A pilot requires exactly twenty candle requests")
    if not any(p["is_tail"] for p in plan):
        raise ValueError("The pilot must include quiet tail brackets")
    raw, _ = read_envelopes(paths, source="kalshi_candles")
    by_request = {
        (r.envelope.request_url, tuple(sorted(r.envelope.request_params.items()))): r for r in raw
    }
    rows = []
    for spec in plan:
        env = by_request[(spec["url"], tuple(sorted(spec["params"].items())))].envelope
        if env.http_status != 200:
            raise ValueError(f"HTTP {env.http_status}")
        schema = (
            HistoricalCandleResponseInput
            if spec["tier"] == "historical"
            else LiveCandleResponseInput
        )
        response = schema.model_validate(strict_json(env.body))
        if response.ticker != spec["ticker"]:
            raise ValueError("Response ticker does not match request")
        start, end = spec["params"]["start_ts"], spec["params"]["end_ts"]
        candles = sorted(response.candlesticks, key=lambda c: c.end_period_ts)
        times = [c.end_period_ts for c in candles]
        if len(set(times)) != len(times) or any(t < start or t > end or t % 60 for t in times):
            raise ValueError("Unexpected or duplicate candle period")
        # Exclude the partial opening minute and the 18:00 candle, which is not
        # visible until 18:01. Retain the real API periods without filling gaps.
        expected = set(range((start // 60 + 1) * 60, end, 60))
        visible = [c for c in candles if c.end_period_ts + 60 <= end]
        last = visible[-1].end_period_ts if visible else None
        quiet_gaps = []

        def fields(c, tier=spec["tier"]):
            d = c.model_dump()
            suffix = "" if tier == "historical" else "_dollars"
            volume = d["volume" if tier == "historical" else "volume_fp"]
            return d, suffix, Decimal(volume)

        for a, b in zip(candles, candles[1:], strict=False):
            if b.end_period_ts - a.end_period_ts <= 60:
                continue
            da, suffix, va = fields(a)
            db, _, vb = fields(b)
            unchanged = all(
                da[side][key + suffix] == db[side][key + suffix] == da[side]["close" + suffix]
                for side in ("yes_bid", "yes_ask")
                for key in ("open", "low", "high", "close")
            )
            if unchanged and va == vb == 0:
                quiet_gaps.append(
                    {
                        "left_end_ts": a.end_period_ts,
                        "right_end_ts": b.end_period_ts,
                        "missing_minutes": (b.end_period_ts - a.end_period_ts) // 60 - 1,
                    }
                )
        rows.append(
            {
                "ticker": spec["ticker"],
                "day": spec["day"],
                "tier": spec["tier"],
                "is_tail": spec["is_tail"],
                "candles": len(candles),
                "expected_visible_minutes": len(expected),
                "missing_visible_minutes": len(expected - set(times)),
                "latest_visible_end_ts": last,
                "latest_age_minutes": (end - last) / 60 if last is not None else None,
                "no_candle_within_sixty_minutes": last is None or end - last > 3600,
                "quiet_interior_gaps": quiet_gaps,
                "body_bytes": len(env.body.encode()),
            }
        )
    missing = sum(r["no_candle_within_sixty_minutes"] for r in rows)
    omitted = sum(r["missing_visible_minutes"] for r in rows)
    quiet_gaps = sum(len(r["quiet_interior_gaps"]) for r in rows)
    # Record omissions without filling. The2026-12-16 amendment replaced the
    # original quiet-minute stop with two agreement gates and an event guard.
    return {
        "pilot_brackets": len(rows),
        "tail_brackets": sum(r["is_tail"] for r in rows),
        "without_candle_within_sixty_minutes": missing,
        "without_candle_within_sixty_minutes_share": missing / len(rows),
        "missing_visible_minutes": omitted,
        "quiet_interior_gap_count": quiet_gaps,
        "quiet_minutes_emit_candles": omitted == 0,
        "would_trigger_original_quiet_minute_stop": omitted != 0,
        "requires_agreement_gates": True,
        "rows": rows,
    }
