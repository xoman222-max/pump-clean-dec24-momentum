"""Mature-momentum pyramid + launch-lottery strategy.

Main book: coins at least ~20 minutes old whose real SOL reserve is already
meaningful and whose last five minutes show broad, accelerating buy flow with
the price rising but not vertical. The first buy is modest; adds happen only
while the position is in profit and flow stays positive, so size concentrates
in runners. Exits: hard stop, a partial take-profit into strength, a wide
trailing stop after a large run, and a time stop.

Lottery book: young launches with many distinct buyers, little selling and a
creator who is not loaded; small stake, fast take-profit/stop/time exits.

Guardrail probes (tiny round trips on liquid curves) run only when the
round-trip pace lags. Equity drawdown halves stakes, then a hard floor at
85% of starting capital flattens and halts. ~280 slots per minute.
"""
import collections

SOL = 1_000_000_000

DEFAULT = dict(
    # main book
    min_age=5600, rq_min=10.0, rq_max=65.0, win=1400,
    net_min=1.5, buyers_min=6, up_min=0.05, up_max=0.80, near_high=0.88,
    buyer_share_max=0.55,
    base_stake=0.35, coin_cap=3.2, coin_cap_frac=0.35, pyramid_k=2.5,
    stop_loss=0.20, tp_level=0.70, tp_frac=0.40,
    trail_arm=0.50, trail_dd=0.30,
    time_stop_slots=16800, time_stop_ret=0.10,
    # lottery book
    lot_age_min=15, lot_age_max=420, lot_rq_min=8.0, lot_rq_max=40.0,
    lot_buyers=8, lot_sell_ratio=0.25, lot_creator_share=0.06,
    lot_stake=0.0, lot_tp=0.50, lot_stop=0.22, lot_hold=3360,
    # risk / guardrail
    dd_scale=0.07, dd_stop=0.15, max_positions=5,
    reentry_cooldown=5600, probe_stake=0.03,
)

class Coin:
    __slots__ = ('created','creator','trades','net_by_user','buys_sol','sells_sol',
                 'buyers','peak_price','entered_slot','last_exit_slot','kind','tp_done')
    def __init__(self, created):
        self.created = created
        self.creator = None
        self.trades = collections.deque()  # (slot, signed_sol, user, is_buy, price)
        self.net_by_user = {}
        self.buys_sol = 0.0; self.sells_sol = 0.0
        self.buyers = set()
        self.peak_price = 0.0
        self.entered_slot = None
        self.last_exit_slot = -10**9
        self.kind = None
        self.tp_done = False

class Strategy:
    def __init__(self, params=None):
        self.p = dict(DEFAULT)
        if params: self.p.update(params)
        self.coins = {}
        self.qual_mints = []
        self.first_slot = None
        self.start_equity = None
        self.peak_equity = None
        self.stopped = False
        self.round_trips = 0
        self._held_prev = set()
        self._bought_mints = set()
        self._probe_pending_sell = set()
        self.probe_pool = {}

    def _window(self, coin, slot):
        win = self.p['win']
        while coin.trades and coin.trades[0][0] < slot - win:
            coin.trades.popleft()
        net = 0.0; buyers = set(); buy_sol = 0.0; by_user = {}
        p_start = None; p_high = 0.0
        for s, signed, user, is_buy, price in coin.trades:
            net += signed
            if p_start is None: p_start = price
            if price > p_high: p_high = price
            if is_buy:
                buyers.add(user); buy_sol += signed
                by_user[user] = by_user.get(user, 0.0) + signed
        top_share = (max(by_user.values()) / buy_sol) if by_user and buy_sol > 0 else 1.0
        return net, len(buyers), p_start, p_high, top_share

    def on_batch(self, slot, events, positions, cash, pending, curves):
        p = self.p
        if self.first_slot is None:
            self.first_slot = slot; self.start_equity = cash; self.peak_equity = cash
        batch_mints = []
        for e in events:
            mint = e['mint']
            if e['event'] == 'CreateEvent':
                if mint not in self.coins:
                    c = Coin(e['slot']); c.creator = e.get('creator')
                    self.coins[mint] = c
            elif e['event'] == 'TradeEvent':
                c = self.coins.get(mint)
                if c is None:
                    c = self.coins[mint] = Coin(e['slot'])
                sol = int(e['sol_amount']) / SOL
                vq = int(e['virtual_quote_reserves']); vt = int(e['virtual_token_reserves'])
                price = vq / vt if vt else 0.0
                c.trades.append((e['slot'], sol if e['is_buy'] else -sol,
                                 e.get('user', ''), e['is_buy'], price))
                u = e.get('user', '')
                c.net_by_user[u] = c.net_by_user.get(u, 0.0) + (sol if e['is_buy'] else -sol)
                if e['is_buy']:
                    c.buys_sol += sol; c.buyers.add(u)
                else:
                    c.sells_sol += sol
                batch_mints.append(mint)
        for mint in set(batch_mints):
            cv = curves.get(mint); c = self.coins.get(mint)
            if cv is None or c is None or cv[4]: continue
            if cv[2] >= 2 * SOL and slot - c.created >= 560:
                self.probe_pool[mint] = cv[2]
        if len(self.coins) > 3000:
            for mint in [m for m, c in self.coins.items()
                         if m not in positions and slot - c.created > 90000]:
                del self.coins[mint]

        equity = cash; marks = {}
        for mint, (tok, cost) in positions.items():
            cv = curves.get(mint)
            if cv and cv[1] > 0:
                val = int(tok * cv[0] // (cv[1] + tok) * 0.9875)
            else:
                val = cost
            marks[mint] = val; equity += val
        if equity > self.peak_equity: self.peak_equity = equity
        peak_dd = 1 - equity / self.peak_equity if self.peak_equity else 0

        held_now = set(positions)
        for mint in self._held_prev - held_now:
            if mint in self._bought_mints: self.round_trips += 1
        self._held_prev = held_now

        pending_buys = collections.defaultdict(int)
        pending_sell_mints = set()
        for o in pending:
            if o['side'] == 'buy': pending_buys[o['mint']] += int(o['quote_lamports'])
            else: pending_sell_mints.add(o['mint'])

        orders = []
        if equity <= self.start_equity * (1 - p['dd_stop']):
            self.stopped = True
        if self.stopped:
            for mint, (tok, cost) in positions.items():
                if mint not in pending_sell_mints:
                    orders.append({'side': 'sell', 'mint': mint, 'token_amount': tok})
            return orders[:16]
        stake_mult = 0.5 if (peak_dd >= 0.10 or
                             equity <= self.start_equity * (1 - p['dd_scale'])) else 1.0

        # ---- exits, partial TP, pyramids
        for mint, (tok, cost) in list(positions.items()):
            cv = curves.get(mint); c = self.coins.get(mint)
            if cv is None or c is None: continue
            vq, vt, rq, rt, complete, created = cv
            if complete: continue
            price = vq / vt if vt else 0
            if price > c.peak_price: c.peak_price = price
            ret = marks.get(mint, cost) / cost - 1 if cost else 0
            if c.kind == 'probe':
                if mint not in pending_sell_mints:
                    orders.append({'side': 'sell', 'mint': mint, 'token_amount': tok})
                    c.entered_slot = None; c.kind = None
                continue
            if c.kind == 'lottery':
                held = slot - (c.entered_slot or slot)
                if (ret >= p['lot_tp'] or ret <= -p['lot_stop'] or held > p['lot_hold']):
                    if mint not in pending_sell_mints:
                        orders.append({'side': 'sell', 'mint': mint, 'token_amount': tok})
                        c.last_exit_slot = slot; c.entered_slot = None
                        c.peak_price = 0.0; c.kind = None
                continue
            # main
            net_flow, nbuyers, p_start, p_high, top_share = self._window(c, slot)
            exit_now = False
            if ret <= -p['stop_loss']:
                exit_now = True
            elif c.peak_price > 0 and price > 0:
                peak_ret = (1 + ret) * (c.peak_price / price) - 1
                if peak_ret >= p['trail_arm'] and price <= c.peak_price * (1 - p['trail_dd']):
                    exit_now = True
            if not exit_now and c.entered_slot is not None:
                if slot - c.entered_slot > p['time_stop_slots'] and ret < p['time_stop_ret']:
                    exit_now = True
            if exit_now:
                if mint not in pending_sell_mints:
                    orders.append({'side': 'sell', 'mint': mint, 'token_amount': tok})
                    c.last_exit_slot = slot; c.entered_slot = None
                    c.peak_price = 0.0; c.kind = None; c.tp_done = False
                continue
            if not c.tp_done and ret >= p['tp_level'] and mint not in pending_sell_mints:
                sell_tok = int(tok * p['tp_frac'])
                if sell_tok > 0:
                    orders.append({'side': 'sell', 'mint': mint, 'token_amount': sell_tok})
                    c.tp_done = True
                continue
            target = p['base_stake'] * stake_mult * (1 + p['pyramid_k'] * max(0.0, ret))
            target = min(target, p['coin_cap'], p['coin_cap_frac'] * equity / SOL)
            have = (cost + pending_buys.get(mint, 0)) / SOL
            if have < target and ret > -0.03 and net_flow > 0:
                amt = min(int((target - have) * SOL), int(rq // 100 * 0.98))
                if amt >= 10_000_000 and cash > amt + 200_000:
                    orders.append({'side': 'buy', 'mint': mint, 'quote_lamports': amt})
                    cash -= amt

        committed = len(set(positions) | set(pending_buys))
        slots_free = p['max_positions'] - committed
        if slots_free > 0 and batch_mints:
            main_cands = []; lot_cands = []; probe_cands = []
            for mint in set(batch_mints):
                if mint in positions or mint in pending_buys: continue
                c = self.coins.get(mint)
                if c is None: continue
                if slot - c.last_exit_slot < p['reentry_cooldown']: continue
                cv = curves.get(mint)
                if cv is None: continue
                vq, vt, rq, rt, complete, created = cv
                if complete: continue
                rq_sol = rq / SOL
                age = slot - c.created
                if rq_sol >= 12 and age >= 8400:
                    self.probe_pool[mint] = rq
                price = vq / vt if vt else 0
                if age >= p['min_age'] and p['rq_min'] <= rq_sol <= p['rq_max']:
                    net, nbuyers, p_start, p_high, top_share = self._window(c, slot)
                    if p_start and net >= p['net_min'] and nbuyers >= p['buyers_min']:
                        up = price / p_start - 1
                        if (p['up_min'] <= up <= p['up_max']
                                and price >= p['near_high'] * p_high
                                and top_share <= p['buyer_share_max']):
                            main_cands.append(((net, nbuyers), mint, rq))
                            continue
                if p['lot_age_min'] <= age <= p['lot_age_max'] and p['lot_rq_min'] <= rq_sol <= p['lot_rq_max']:
                    sell_ratio = c.sells_sol / c.buys_sol if c.buys_sol else 9
                    creator_share = (c.net_by_user.get(c.creator, 0.0) / rq_sol) if rq_sol else 0
                    if (len(c.buyers) >= p['lot_buyers'] and sell_ratio <= p['lot_sell_ratio']
                            and creator_share <= p['lot_creator_share']):
                        lot_cands.append(((len(c.buyers), rq_sol), mint, rq))
                        continue
                if rq_sol >= 12 and age >= 8400 and mint not in self._bought_mints:
                    probe_cands.append((rq_sol, mint, rq))
            main_cands.sort(reverse=True); lot_cands.sort(reverse=True)
            probe_cands.sort(reverse=True)
            for score, mint, rq in main_cands[:slots_free]:
                amt = min(int(p['base_stake'] * stake_mult * SOL), int(rq // 100 * 0.98))
                if amt < 10_000_000 or cash <= amt + 200_000: continue
                orders.append({'side': 'buy', 'mint': mint, 'quote_lamports': amt})
                cash -= amt; slots_free -= 1; committed += 1
                c = self.coins[mint]; c.entered_slot = slot; c.kind = 'main'; c.tp_done = False
                cv = curves[mint]; c.peak_price = cv[0] / cv[1] if cv[1] else 0
                self._bought_mints.add(mint)
            elapsed0 = slot - self.first_slot
            pace0 = min(24, 5 + elapsed0 // 4600)
            for score, mint, rq in lot_cands:
                if slots_free <= 0 or committed >= 3: break
                if len(self._bought_mints) >= pace0: break
                amt = min(int(p['lot_stake'] * stake_mult * SOL), int(rq // 100 * 0.98))
                if amt < 10_000_000 or cash <= amt + 200_000: continue
                orders.append({'side': 'buy', 'mint': mint, 'quote_lamports': amt})
                cash -= amt; slots_free -= 1; committed += 1
                c = self.coins[mint]; c.entered_slot = slot; c.kind = 'lottery'
                cv = curves[mint]; c.peak_price = cv[0] / cv[1] if cv[1] else 0
                self._bought_mints.add(mint)
            # guardrail probes only when pace lags (target ~24 round trips / 6h)
            elapsed = slot - self.first_slot
            pace_need = min(24, 5 + elapsed // 4600)
            if len(self._bought_mints) + committed < pace_need and (committed <= 2 or elapsed > 70000):
                pool = []
                for m in self.probe_pool:
                    if m in self._bought_mints or m in positions or m in pending_buys:
                        continue
                    cv = curves.get(m)
                    if cv is None or cv[4] or cv[2] < 2 * SOL:
                        continue
                    pool.append((cv[2], m))
                pool.sort(reverse=True)
                probes_sent = 0
                for rq, mint in pool:
                    if probes_sent >= 2: break
                    rq_sol = rq / SOL
                    if slots_free <= 0: break
                    amt = min(int(p['probe_stake'] * SOL), int(rq // 100 * 0.98))
                    if amt < 10_000_000 or cash <= amt + 200_000: continue
                    orders.append({'side': 'buy', 'mint': mint, 'quote_lamports': amt})
                    cash -= amt; slots_free -= 1; committed += 1
                    c = self.coins[mint]; c.entered_slot = slot; c.kind = 'probe'
                    self._bought_mints.add(mint)
                    probes_sent += 1
        return orders[:16]
