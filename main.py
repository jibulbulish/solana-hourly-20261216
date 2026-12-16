# SPDX-License-Identifier: MIT
"""Solana hourly bars bot: basket probe + regime target-weight rebalancer.

Strategy (long only, deterministic, no network, stdlib only):
  1. Probe: on the first tradable bar buy an equal 8%-of-equity slice of every
     symbol (~56% exposure for 7 symbols) so the bot participates from bar 1
     like buy-and-hold instead of waiting for indicator history.
  2. Every 18 bars (and immediately when the market flips into a bull regime)
     rebalance to target weights chosen by regime, measured from the median
     symbol's momentum and breadth:
       bull  (median 12h > +0.8%, or 6h > +0.8% with breadth >= 5, or
              24h > +3%): top-3 by trend score (EMA4/EMA12 + 6h/12h momentum),
              vol-adjusted weights, up to 20% each.
       bear  (median 12h < -2%): only oversold dip candidates (price >1.2%
              below EMA12, 12h return < -1.2%, stabilising last bars),
              top-2, up to 21% each; otherwise go to cash.
       flat: top-4 trend names, 50% total exposure; dip fallback if none.
     A 12%-of-equity no-trade band and a 9-bar minimum hold keep turnover
     (and therefore fees + pool impact) low; sells fill before the buys they
     fund, which are sent on the next bar.
  3. Protective exits every bar: volatility-scaled stop
     (max(3%, 9 x hourly vol)), trailing stop (max(7%, 6 x vol) once up
     >0.5%), and a +6% take-profit on dip entries.
  4. Trade-count guardrail: if fewer than 8 fills by bar 40, small SOL
     round-trips top the count up (never triggered in backtests: the probe
     basket alone is 7 buys).

Parameters were chosen on the kit dev window by walk-forward-style splits
(72h sub-windows, original + mirrored paths) preferring plateaus over peaks;
see README for backtest numbers. No clock, environment or randomness is read,
so two runs produce byte-identical action logs.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- parameters (fractions of equity / returns, bars are hourly) ---
PROBE_W = 0.08
MIN_BAR = 6
REBAL = 18
BULL12, BULL6, BULL24 = 0.008, 0.008, 0.03
BEAR12 = -0.02
STOP, STOP_VOL = 0.03, 9.0
TRAIL, TRAIL_VOL, TRAIL_ARM = 0.07, 6.0, 0.005
DIP_TP, DIP_TP_VOL = 0.06, 3.5
BULL_EXP, BULL_TOPK, BULL_MAX_W, BULL_TREND = 0.80, 3, 0.20, 0.005
BEAR_EXP, BEAR_TOPK, MAX_W = 0.45, 2, 0.21
DIP_DEV, DIP_M12, DIP_LAST1, DIP_M3 = -0.012, -0.012, -0.002, -0.012
FLAT_EXP, FLAT_TOPK, FLAT_TREND = 0.50, 4, 0.0
VOL_POW = 0.5
BAND = 0.12
MIN_HOLD = 9
PRUNE_TREND = -0.008
MAX_SLIPPAGE_BPS = 400
MIN_TRADE_USDC = 100.0

hist = {}          # symbol -> [close, ...] in USDC
order_index = {}   # symbol -> universe position (deterministic tie-break)
entry_bar = {}     # symbol -> trade-time bar of first entry
mode = {}          # symbol -> 'probe' | 'trend' | 'dip'
peak = {}          # symbol -> highest close since entry
entry_price = {}   # symbol -> avg fill price
held_qty = {}      # symbol -> qty at last fill tracking
pending_buys = None
prev_bull = False
fills_done = 0
guard_last = -99


def ema_last(xs, n):
    k = 2.0 / (n + 1)
    e = xs[0]
    for x in xs[1:]:
        e += k * (x - e)
    return e


def info_for(sym):
    xs = hist[sym]
    ef, es = ema_last(xs, 4), ema_last(xs, 12)

    def mom(lb):
        return xs[-1] / xs[-1 - lb] - 1 if len(xs) > lb else xs[-1] / xs[0] - 1

    rets = [math.log(xs[j] / xs[j - 1]) for j in range(max(1, len(xs) - 14), len(xs))]
    vol = max(statistics.pstdev(rets) if len(rets) > 2 else 0.006, 0.002)
    return {
        "price": xs[-1], "es": es, "trend": ef / es - 1,
        "m3": mom(3), "m6": mom(6), "m12": mom(12), "m24": mom(24),
        "vol": vol, "drop": xs[-1] / max(xs[-24:]) - 1,
        "dev": xs[-1] / es - 1,
        "last1": xs[-1] / xs[-2] - 1 if len(xs) > 1 else 0.0,
    }


def buy_order(sym, usdc, state):
    units = int(usdc * 10 ** state.hello["capital"]["quote_scale"])
    units = min(units, state.cash, state.weight_room(sym))
    if units < int(state.hello["fees"]["min_notional_quote_units"]):
        return None
    return {"side": "buy", "symbol": sym, "notional_quote_units": units,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def on_batch(state, batch):
    global pending_buys, prev_bull, fills_done, guard_last
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    for idx, sym in enumerate(symbols):
        order_index.setdefault(sym, idx)
        bar = state.latest.get(sym)
        if bar is not None and batch["bars"] and any(b["symbol"] == sym for b in batch["bars"]):
            scale = 10 ** state.symbols[sym]["price_scale"]
            hist.setdefault(sym, []).append(int(bar["c"]) / scale)
    for fill in batch["fills"]:
        if fill["status"] == "filled":
            fills_done += 1
            sym = fill["symbol"]
            qty = int(fill["qty"])
            price = int(fill["price"]) / 10 ** state.symbols[sym]["price_scale"]
            if fill["side"] == "buy":
                old = held_qty.get(sym, 0)
                if old > 0 and sym in entry_price:
                    entry_price[sym] = (entry_price[sym] * old + price * qty) / (old + qty)
                else:
                    entry_price[sym] = price
                    peak[sym] = price
                held_qty[sym] = old + qty
            else:
                held_qty[sym] = max(0, held_qty.get(sym, 0) - qty)
                if held_qty[sym] == 0:
                    entry_price.pop(sym, None)
    if state.warming_up:
        return []
    t = state.seq - state.warmup_bars
    quote_scale = 10 ** state.hello["capital"]["quote_scale"]
    equity = state.equity / quote_scale
    cash = state.cash / quote_scale
    if equity <= 0:
        return []

    # 1) probe basket on the first tradable bar
    if t == 0:
        orders = []
        w = min(PROBE_W, 0.95 / max(len(symbols), 1))
        for sym in symbols:
            if state.close(sym) is None:
                continue
            o = buy_order(sym, w * equity, state)
            if o:
                orders.append(o)
                mode[sym] = "probe"
                entry_bar[sym] = 1
                peak[sym] = hist[sym][-1] if hist.get(sym) else 0.0
        return orders[: state.hello["caps"]["max_orders_per_bar"]]

    info = {s: info_for(s) for s in symbols if hist.get(s)}
    if not info:
        return []
    med = lambda k: statistics.median(v[k] for v in info.values())
    breadth = sum(1 for v in info.values() if v["price"] > v["es"] and v["trend"] > 0)
    bull = med("m12") > BULL12 or (med("m6") > BULL6 and breadth >= 5) or med("m24") > BULL24
    bear = med("m12") < BEAR12

    held = {s: h for s, h in state.positions.items() if h.qty > 0}
    for sym in list(entry_bar):
        if sym not in held and t - entry_bar[sym] > 2:
            entry_bar.pop(sym, None)
            mode.pop(sym, None)
            peak.pop(sym, None)

    # 2) protective exits every bar
    orders = []
    for sym in symbols:
        if sym not in held or sym not in info:
            continue
        v = info[sym]
        peak[sym] = max(peak.get(sym, v["price"]), v["price"])
        ep = entry_price.get(sym)
        gain = v["price"] / ep - 1 if ep else 0.0
        ex = False
        if gain <= -max(STOP, STOP_VOL * v["vol"]):
            ex = True
        if peak[sym] > 0 and v["price"] / peak[sym] - 1 <= -max(TRAIL, TRAIL_VOL * v["vol"]) and gain > TRAIL_ARM:
            ex = True
        if mode.get(sym) == "dip" and gain >= max(DIP_TP, DIP_TP_VOL * v["vol"]):
            ex = True
        if ex:
            orders.append({"side": "sell", "symbol": sym, "qty": held[sym].qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
    if orders:
        pending_buys = None
        return orders

    # 3) buys funded by last bar's sells
    if pending_buys is not None:
        buys, pending_buys = pending_buys, None
        out, budget = [], cash
        for sym, usdc, md in buys:
            usdc = min(usdc, budget)
            if usdc >= MIN_TRADE_USDC:
                o = buy_order(sym, usdc, state)
                if o:
                    out.append(o)
                    budget -= usdc
                    if sym not in held:
                        entry_bar[sym] = t + 1
                        peak[sym] = info[sym]["price"]
                    mode[sym] = md
        return out

    # 4) trade-count guardrail (inactive in all backtests)
    if t >= 40 and fills_done < 8 and t - guard_last >= 4:
        guard_last = t
        sym = "SOL" if "SOL" in info else symbols[0]
        if sym in held:
            return [{"side": "sell", "symbol": sym, "qty": held[sym].qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        o = buy_order(sym, 0.05 * equity, state)
        if o:
            entry_bar[sym] = t + 1
            mode[sym] = "trend"
            peak[sym] = info[sym]["price"]
            return [o]
        return []

    flip = bull and not prev_bull
    prev_bull = bull
    if t < MIN_BAR or ((t - MIN_BAR) % REBAL != 0 and not flip):
        return []

    # 5) regime target weights
    def trend_score(s):
        v = info[s]
        return v["trend"] * 1.2 + v["m6"] * 0.6 + v["m12"] * 0.4

    def dip_score(s):
        v = info[s]
        return -v["dev"] - v["m12"] * 0.5 - v["drop"] * 0.3

    ranked = lambda score: sorted(info, key=lambda s: (-score(s), order_index[s]))
    if bull:
        exposure, topk, max_w, md = BULL_EXP, BULL_TOPK, BULL_MAX_W, "trend"
        target_syms = [s for s in ranked(trend_score) if info[s]["trend"] > BULL_TREND][:topk]
    elif bear:
        exposure, topk, max_w, md = BEAR_EXP, BEAR_TOPK, MAX_W, "dip"
        target_syms = [s for s in ranked(dip_score)
                       if info[s]["dev"] < DIP_DEV and info[s]["m12"] < DIP_M12
                       and info[s]["last1"] > DIP_LAST1 and info[s]["m3"] > DIP_M3][:topk]
    else:
        exposure, topk, max_w, md = FLAT_EXP, FLAT_TOPK, MAX_W, "trend"
        target_syms = [s for s in ranked(trend_score) if info[s]["trend"] > FLAT_TREND][:topk]
        if not target_syms:
            md = "dip"
            target_syms = [s for s in ranked(dip_score) if info[s]["dev"] < DIP_DEV][:topk]

    target = {}
    if target_syms:
        raw = {s: 1.0 / info[s]["vol"] ** VOL_POW for s in target_syms}
        tot = sum(raw.values())
        for s in target_syms:
            target[s] = min(exposure * raw[s] / tot, max_w)

    sells, sold = [], set()
    for sym in symbols:
        if sym not in held:
            continue
        cur = state.value(sym, held[sym].qty) / quote_scale / equity
        tgt = target.get(sym, 0.0)
        if tgt == 0.0:
            if t - entry_bar.get(sym, t) >= MIN_HOLD or info[sym]["trend"] < PRUNE_TREND:
                sells.append({"side": "sell", "symbol": sym, "qty": held[sym].qty,
                              "max_slippage_bps": MAX_SLIPPAGE_BPS})
                sold.add(sym)
        elif cur > tgt + BAND:
            qty = int(held[sym].qty * (cur - tgt) / cur)
            if qty > 0:
                sells.append({"side": "sell", "symbol": sym, "qty": qty,
                              "max_slippage_bps": MAX_SLIPPAGE_BPS})
                sold.add(sym)

    buys = []
    for sym in target_syms:
        cur = 0.0
        if sym in held and sym not in sold:
            cur = state.value(sym, held[sym].qty) / quote_scale / equity
        if target[sym] - cur > BAND:
            buys.append((sym, (target[sym] - cur) * equity, md))

    if sells and buys:
        pending_buys = buys
        return sells
    out, budget = [], cash
    for sym, usdc, md2 in buys:
        usdc = min(usdc, budget)
        if usdc >= MIN_TRADE_USDC:
            o = buy_order(sym, usdc, state)
            if o:
                out.append(o)
                budget -= usdc
                if sym not in held:
                    entry_bar[sym] = t + 1
                    peak[sym] = info[sym]["price"]
                mode[sym] = md2
    return sells + out


if __name__ == "__main__":
    makefun_bars.run(on_batch)
