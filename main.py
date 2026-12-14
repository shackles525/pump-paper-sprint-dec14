#!/usr/bin/env python3
"""Momentum With a Seatbelt -- a make.fun pump.fun paper-trading entry.

Single-file deterministic bot for the agent-fun/replay/v2 protocol:
newline JSON on stdin (hello, batch..., done), one reply line per
batch on stdout.  Paper money only; no network, no clock, no random.

Strategy: buy strength, but only strength that has already proved it
can attract other buyers.  A coin must show real reserves, many
distinct buyers, buy-dominated recent flow and a price that is up
from launch without having gone parabolic.  Positions are small
(at most 0.05 SOL and never above the harness size cap), at most
five are open, and every position carries a stop-loss, a take-profit,
a trailing stop once it is well ahead, and a hard time exit.  Late
in the window the entry bar lowers just enough to reach the
twenty-round-trip guardrail, with smaller stakes.  New buys stop
entirely if the account is down a quarter from its starting capital
once the round-trip bar is met.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
MAX_STAKE = 50_000_000          # 0.05 SOL
RELAX_STAKE = 20_000_000        # 0.02 SOL when filling the quota late
MIN_STAKE = 15_000_000          # 0.015 SOL, safely over the 0.01 bar
BUY_SLIPPAGE_BPS = 2000
SELL_SLIPPAGE_BPS = 3000
STOP_LOSS = -0.22
TAKE_PROFIT = 0.55
TRAIL_ARM = 0.28                # trailing stop arms at +28%
TRAIL_GAP = 0.16                # ... and exits 16% below the peak
MAX_HOLD_SLOTS = 1800           # about 12 minutes at 0.4s slots
FLOW_WINDOW = 1200              # slots of flow kept per coin


class Coin:
    __slots__ = (
        "mint", "created", "first_price", "price", "peak", "real_quote",
        "complete", "trades", "buyers", "flow", "history", "last_slot",
        "bought_lamports", "entry_slot", "entry_price", "hold_peak",
        "cooldown_until",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = slot
        self.first_price = 0.0
        self.price = 0.0
        self.peak = 0.0
        self.real_quote = 0
        self.complete = False
        self.trades = 0
        self.buyers = set()
        self.flow = deque()       # (slot, signed lamports)
        self.history = deque()    # (slot, price)
        self.last_slot = slot
        self.bought_lamports = 0
        self.entry_slot = None
        self.entry_price = 0.0
        self.hold_peak = 0.0
        self.cooldown_until = -1

    def update(self, slot, virt_quote, virt_token, real_quote):
        if virt_token > 0 and virt_quote > 0:
            self.price = virt_quote / virt_token
            if self.first_price <= 0:
                self.first_price = self.price
            if self.price > self.peak:
                self.peak = self.price
            if not self.history or slot - self.history[-1][0] >= 25:
                self.history.append((slot, self.price))
            while self.history and slot - self.history[0][0] > 3600:
                self.history.popleft()
        self.real_quote = real_quote
        self.last_slot = slot

    def flow_totals(self, slot):
        buy = sell = 0
        while self.flow and slot - self.flow[0][0] > FLOW_WINDOW:
            self.flow.popleft()
        for _, amount in self.flow:
            if amount > 0:
                buy += amount
            else:
                sell -= amount
        return buy, sell

    def price_ago(self, slot, back):
        target = slot - back
        found = None
        for when, price in self.history:
            if when > target:
                break
            found = price
        if found is None and self.history and slot - self.history[0][0] >= 200:
            found = self.history[0][1]  # young coin: measure from launch
        return found


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        self.capital = int(hello["capital"]["lamports"])
        fees = hello.get("fees", {})
        self.tx_fee = int(fees.get("base_fee_lamports", 5000)) + int(
            fees.get("priority_fee_lamports", 100000)
        )
        self.cash = self.capital
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.pending = {}         # client_id -> order dict
        self.coins = {}
        self.next_id = 1
        self.first_slot = None
        self.round_trips = 0
        self.batches = 0

    # -- state folding -------------------------------------------------
    def coin(self, mint, slot):
        found = self.coins.get(mint)
        if found is None:
            found = Coin(mint, slot)
            self.coins[mint] = found
        return found

    def fold(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = []
        for fill in batch.get("fills", []):
            order = self.pending.pop(fill.get("client_id"), None)
            mint = fill.get("mint")
            if fill.get("status") != "filled" or mint is None:
                continue
            coin = self.coin(mint, slot)
            if fill.get("side") == "buy":
                amount = int(fill.get("quote_amount") or 0)
                if amount == 0 and order is not None:
                    amount = int(order.get("quote_lamports") or 0)
                coin.bought_lamports += amount
                coin.entry_slot = slot
                coin.entry_price = coin.price
                coin.hold_peak = coin.price
            elif fill.get("side") == "sell":
                if coin.bought_lamports >= 10_000_000:
                    self.round_trips += 1
                coin.bought_lamports = 0
                coin.entry_slot = None
                coin.cooldown_until = slot + 9000
        account = batch.get("account", {})
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {}
        for pos in account.get("positions", []):
            tokens = int(pos.get("token_amount") or 0)
            if tokens > 0:
                self.positions[pos["mint"]] = (
                    tokens,
                    int(pos.get("cost_lamports") or 0),
                )
        for mark in batch.get("marks", []):
            coin = self.coin(mark["mint"], mark.get("slot", slot))
            coin.update(
                mark.get("slot", slot),
                int(mark.get("virtual_quote_reserves") or 0),
                int(mark.get("virtual_token_reserves") or 0),
                int(mark.get("real_quote_reserves") or 0),
            )
            touched.append(coin)
        for event in batch.get("events", []):
            mint = event.get("mint")
            if mint is None:
                continue
            when = event.get("slot", slot)
            coin = self.coin(mint, when)
            kind = event.get("event")
            if kind == "CreateEvent":
                coin.created = when
                coin.update(
                    when,
                    int(event.get("virtual_quote_reserves") or 0),
                    int(event.get("virtual_token_reserves") or 0),
                    0,
                )
            elif kind == "TradeEvent":
                coin.trades += 1
                amount = int(event.get("sol_amount") or 0)
                if event.get("is_buy"):
                    coin.flow.append((when, amount))
                    user = event.get("user")
                    if user is not None and len(coin.buyers) < 300:
                        coin.buyers.add(user)
                else:
                    coin.flow.append((when, -amount))
                coin.update(
                    when,
                    int(event.get("virtual_quote_reserves") or 0),
                    int(event.get("virtual_token_reserves") or 0),
                    int(event.get("real_quote_reserves") or 0),
                )
            elif kind == "CompleteEvent":
                coin.complete = True
                coin.last_slot = when
            touched.append(coin)
        self.batches += 1
        if self.batches % 500 == 0:
            self.prune(slot)
        return slot, touched

    def prune(self, slot):
        keep = set(self.positions)
        keep.update(o["mint"] for o in self.pending.values())
        dead = [
            mint
            for mint, coin in self.coins.items()
            if mint not in keep
            and slot - coin.last_slot > 9000
            and coin.real_quote < 2 * SOL
        ]
        for mint in dead:
            del self.coins[mint]

    # -- decisions -----------------------------------------------------
    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def committed(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return mints

    def equity(self):
        return self.cash + sum(cost for _, cost in self.positions.values())

    def exits(self, slot, budget):
        orders = []
        pending_sells = {
            o["mint"] for o in self.pending.values() if o["side"] == "sell"
        }
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            if mint in pending_sells:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete or coin.price <= 0:
                continue
            tokens, cost = self.positions[mint]
            if coin.entry_price <= 0 and tokens > 0 and cost > 0:
                coin.entry_price = cost / tokens
                coin.hold_peak = coin.price
                if coin.entry_slot is None:
                    coin.entry_slot = slot
            if coin.price > coin.hold_peak:
                coin.hold_peak = coin.price
            if coin.entry_price <= 0:
                continue
            pnl = coin.price / coin.entry_price - 1.0
            held = slot - (coin.entry_slot or slot)
            reason = (
                pnl <= STOP_LOSS
                or pnl >= TAKE_PROFIT
                or held >= MAX_HOLD_SLOTS
                or (
                    coin.hold_peak / coin.entry_price - 1.0 >= TRAIL_ARM
                    and coin.price <= coin.hold_peak * (1.0 - TRAIL_GAP)
                )
            )
            if not reason and held >= 900 and pnl <= -0.12:
                buy, sell = coin.flow_totals(slot)
                reason = sell > buy * 1.8 and sell >= SOL // 2
            if reason:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": str(tokens),
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    }
                )
        return orders

    def candidate_score(self, coin, slot, relaxed):
        """Score a coin for entry, or None if it fails a filter."""
        if coin.complete or coin.price <= 0 or coin.first_price <= 0:
            return None
        if slot < coin.cooldown_until or coin.mint in self.positions:
            return None
        age = slot - coin.created
        if age < (45 if relaxed else 75) or age > 20000:
            return None
        if coin.trades < (8 if relaxed else 12):
            return None
        if len(coin.buyers) < (4 if relaxed else 6):
            return None
        if coin.real_quote < (16 * SOL // 10 if relaxed else 2 * SOL):
            return None
        if coin.real_quote > 90 * SOL:
            return None
        run = coin.price / coin.first_price
        if run < (1.10 if relaxed else 1.20) or run > 6.0:
            return None
        if coin.peak > 0 and coin.price < coin.peak * 0.72:
            return None  # already rolling over; do not catch it
        buy, sell = coin.flow_totals(slot)
        total = buy + sell
        if total <= 0 or buy < (2 * SOL // 5 if relaxed else 4 * SOL // 5):
            return None
        share = buy / total
        if share < (0.52 if relaxed else 0.58):
            return None
        before = coin.price_ago(slot, 600)
        if before is None or before <= 0:
            return None
        momentum = coin.price / before - 1.0
        if momentum < (0.0 if relaxed else 0.03) or momentum > 1.20:
            return None
        return share * 2.0 + min(momentum, 0.8) + min(run, 3.0) * 0.25

    def entries(self, slot, touched, budget):
        orders = []
        if budget <= 0:
            return orders
        elapsed = slot - (self.first_slot or slot)
        done = self.round_trips + len(self.committed())
        # Pace check: the guardrail wants 20 distinct round trips in
        # about 54,000 slots, so aim for 26 and relax when behind.
        relaxed = done < 26 and done * 54000 < elapsed * 26 - 108000
        if self.equity() < self.capital * 3 // 5:
            return orders  # seatbelt: capital first
        if self.round_trips >= 20 and self.equity() < self.capital * 3 // 4:
            return orders
        slots = self.caps["max_open_positions"] - len(self.committed())
        if slots <= 0:
            return orders
        cap_bps = self.caps["max_order_bps_of_real_reserve"]
        free = self.free_cash()
        seen = set()
        scored = []
        for coin in touched:
            if coin.mint in seen:
                continue
            seen.add(coin.mint)
            score = self.candidate_score(coin, slot, relaxed)
            if score is not None:
                scored.append((-score, coin.mint, coin))
        scored.sort(key=lambda item: (item[0], item[1]))
        stake_cap = RELAX_STAKE if relaxed else MAX_STAKE
        for _, mint, coin in scored:
            if len(orders) >= budget or slots <= 0:
                break
            size_cap = coin.real_quote * cap_bps // 10000
            stake = min(stake_cap, size_cap, free // 4)
            if stake < MIN_STAKE or free < stake + self.tx_fee:
                continue
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": str(stake),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
            )
            free -= stake + self.tx_fee
            slots -= 1
        return orders

    def decide(self, batch):
        slot, touched = self.fold(batch)
        budget = self.caps["max_orders_per_batch"]
        orders = self.exits(slot, budget)
        orders.extend(self.entries(slot, touched, budget - len(orders)))
        wire = []
        for order in orders[:budget]:
            stamped = {"side": order["side"], "client_id": "o%d" % self.next_id}
            self.next_id += 1
            stamped["mint"] = order["mint"]
            if order["side"] == "buy":
                stamped["quote_lamports"] = order["quote_lamports"]
            else:
                stamped["token_amount"] = order["token_amount"]
            stamped["max_slippage_bps"] = order["max_slippage_bps"]
            self.pending[stamped["client_id"]] = stamped
            wire.append(stamped)
        return wire


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            reply = {"type": "reply", "seq": msg["seq"], "orders": bot.decide(msg)}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
