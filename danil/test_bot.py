"""python test_bot.py - бот на имитации биржи. Сети и SDK не требует."""
import copy, random, unittest

import scan
from bot import Bot, new_state
from strategy import MODULES, Series, replay
from test_scanner import CFG, T0, H, fresh, no_fund, pos, res, walk


class Fake:
    """Биржа: одна позиция на монету, стопы только на закрытие."""
    def __init__(self, equity=1000.0, price=100.0):
        self.eq, self.p, self.book, self.gone, self.n = equity, {'BTC': 0.0, 'ETH': 0.0}, [], {}, 0
        self.px, self.reject_stop, self.reject_market, self.silent = {'BTC': price, 'ETH': price}, False, False, False

    def markets(self):
        return {c: dict(id=i, mark=p, size_dec=5, price_dec=2, min_base=0.0001, min_quote=1.0) for i, (c, p) in enumerate(self.px.items())}

    def account(self):
        return dict(equity=self.eq, pos=dict(self.p))

    def orders(self):
        return [dict(o) for o in self.book]

    def filled(self, cids):
        return {c for c in cids if self.gone.get(c, 0) > 0}

    def market(self, coin, qty, reduce_only, cid):
        if self.reject_market:
            raise RuntimeError('отказ')
        if self.silent:
            return
        if reduce_only:
            assert qty * self.p[coin] < 0, 'reduce-only в сторону увеличения'
            qty = max(-abs(self.p[coin]), min(abs(self.p[coin]), qty))
        self.p[coin] = round(self.p[coin] + qty, 9)

    def stop(self, coin, side, qty, trigger, cid):
        if self.reject_stop:
            raise RuntimeError('стоп не принят')
        self.n += 1
        self.book.append(dict(cid=cid, index=self.n, coin=coin, qty=qty, trigger=trigger, is_ask=side == 1, reduce_only=True, expiry=9e12))

    def cancel(self, order):
        self.book = [o for o in self.book if o['index'] != order['index']]

    def pause(self):
        pass

    def move(self, coin, price):
        """Цена дошла до уровня: срабатывают стопы."""
        self.px[coin] = price
        for o in [o for o in self.book if o['coin'] == coin]:
            side = 1 if o['is_ask'] else -1
            if (price - o['trigger']) * side <= 0:
                q = min(o['qty'], max(0, self.p[coin] * side))
                self.p[coin] = round(self.p[coin] - side * q, 9); self.gone[o['cid']] = q; self.cancel(o)


def js(*trades, now=T0 + 60, price=100.0):
    st = fresh(); scan.sync(st, res(*trades), {'BTC': price, 'ETH': price}, now, CFG, no_fund)
    st.update(last_ok=now, error=None, prices={'BTC': price, 'ETH': price}); return st


def go(ex, st, bs, now=T0 + 120, **cfg):
    b = Bot(ex, st, bs, now, cfg); b.sync(); return b.texts


class Cases(unittest.TestCase):
    def setUp(self):
        self.ex, self.bs = Fake(), new_state()

    def test_entry_with_stop_and_repeat_is_silent(self):
        st = js(pos()); go(self.ex, st, self.bs)
        self.assertAlmostEqual(self.ex.p['BTC'], 0.35, 5)
        self.assertEqual([(o['trigger'], o['reduce_only'], o['is_ask']) for o in self.ex.book], [(90.0, True, True)])
        before = copy.deepcopy((self.ex.p, self.ex.book)); self.assertEqual(go(self.ex, st, self.bs), [])
        self.assertEqual(before, (self.ex.p, self.ex.book))

    def test_size_follows_account_not_journal(self):
        self.ex.eq = 500; go(self.ex, js(pos()), self.bs); self.assertAlmostEqual(self.ex.p['BTC'], 0.175, 5)

    def test_trailing_moves_stop_without_gap(self):
        st = js(pos()); go(self.ex, st, self.bs)
        st['trades'][f'BTC-MOM@{T0}']['stop'] = 95.0; self.ex.px['BTC'] = 110; go(self.ex, st, self.bs)
        self.assertEqual([o['trigger'] for o in self.ex.book], [95.0])
        self.ex.reject_stop = True; st['trades'][f'BTC-MOM@{T0}']['stop'] = 97.0; go(self.ex, st, self.bs)
        self.assertEqual([o['trigger'] for o in self.ex.book], [95.0]); self.assertGreater(self.ex.p['BTC'], 0)
        self.ex.reject_stop = False; go(self.ex, st, self.bs); self.assertEqual([o['trigger'] for o in self.ex.book], [97.0])

    def test_stop_fired_on_exchange_is_not_reentered(self):
        st = js(pos()); go(self.ex, st, self.bs); self.ex.move('BTC', 89); self.assertEqual(self.ex.p['BTC'], 0)
        self.ex.px['BTC'] = 100; t = go(self.ex, st, self.bs)
        self.assertIn('стоп сработал на бирже', t[0]); self.assertEqual((self.ex.p['BTC'], self.ex.book), (0, []))

    def test_opposite_modules_are_netted(self):
        st = js(pos(), pos('BTC-BOS', side=-1, stop=120.0)); go(self.ex, st, self.bs)
        self.assertAlmostEqual(self.ex.p['BTC'], 0.35 - 0.175, 5); self.assertEqual([o['trigger'] for o in self.ex.book], [90.0])
        self.ex.move('BTC', 89); self.assertEqual(self.ex.p['BTC'], 0)          # стоп лонга сам шорт не открывает
        go(self.ex, st, self.bs); self.assertAlmostEqual(self.ex.p['BTC'], -0.175, 5)
        self.assertEqual([(o['trigger'], o['is_ask']) for o in self.ex.book], [(120.0, False)])

    def test_no_stop_means_no_position(self):
        self.ex.reject_stop = True; t = go(self.ex, js(pos()), self.bs)
        self.assertEqual(self.ex.p['BTC'], 0); self.assertIn('не приняла стоп', ' '.join(t))

    def test_lost_stop_is_restored(self):
        st = js(pos()); go(self.ex, st, self.bs); self.ex.book.clear(); go(self.ex, st, self.bs)
        self.assertEqual(len(self.ex.book), 1); self.assertAlmostEqual(self.ex.p['BTC'], 0.35, 5)

    def test_rejected_or_silent_order(self):
        st = js(pos()); self.ex.silent = True; t = go(self.ex, st, self.bs)
        self.assertIn('Не удалось довести', t[-1]); self.assertEqual(self.ex.book, [])
        self.ex.silent = False; go(self.ex, st, self.bs); self.assertAlmostEqual(self.ex.p['BTC'], 0.35, 5); self.assertEqual(len(self.ex.book), 1)
        self.ex.reject_market = True; self.ex.book.clear(); go(self.ex, js(pos(), pos('ETH-MOM')), self.bs)
        self.assertEqual(len(self.ex.book), 1)      # ордер по ETH не прошёл, но стоп BTC восстановлен

    def test_stale_old_paused_and_far_price_do_not_open(self):
        go(self.ex, js(pos()), self.bs, now=T0 + 2 * H); self.assertEqual(self.ex.p['BTC'], 0)                      # журнал устарел
        st = js(pos()); st['last_ok'] = T0 + 5 * H; go(self.ex, st, new_state(), now=T0 + 5 * H); self.assertEqual(self.ex.p['BTC'], 0)
        self.ex.px['BTC'] = 102; go(self.ex, js(pos()), new_state()); self.assertEqual(self.ex.p['BTC'], 0)
        self.ex.px['BTC'] = 100; go(self.ex, js(pos(stop=99.9)), new_state()); self.assertEqual(self.ex.p['BTC'], 0)  # плечо выше лимита

    def test_drawdown_pauses_entries_but_keeps_stops(self):
        st = js(pos()); go(self.ex, st, self.bs); self.ex.eq = 840
        st2 = js(pos(), pos('ETH-MOM')); t = go(self.ex, st2, self.bs)
        self.assertIn('Просадка', t[0]); self.assertEqual(self.ex.p['ETH'], 0); self.assertGreater(self.ex.p['BTC'], 0); self.assertEqual(len(self.ex.book), 1)

    def test_halt_closes_everything_and_resume_waits_for_new_signal(self):
        st = js(pos(), pos('ETH-MOM', side=-1, stop=110.0)); go(self.ex, st, self.bs); self.bs['halt'] = True; go(self.ex, st, self.bs)
        self.assertEqual((self.ex.p, self.ex.book), ({'BTC': 0, 'ETH': 0}, []))
        self.bs['halt'] = False; go(self.ex, st, self.bs); self.assertEqual(self.ex.p, {'BTC': 0, 'ETH': 0})

    def test_refuses_account_in_use(self):
        self.ex.p['ETH'] = 1.0
        with self.assertRaises(RuntimeError):
            go(self.ex, js(pos()), self.bs)
        self.assertEqual(self.ex.p['ETH'], 1.0)


class Long(unittest.TestCase):
    def test_hundreds_of_bars(self):
        """1000 баров подряд: позиция равна сумме сделок, всегда под стопом, стопы сами ничего не открывают."""
        mods = [m for m in MODULES if m.tf == '4h']; bars = {'BTC': walk(1700, 3), 'ETH': walk(1700, 4)}
        full = {m.name: replay(Series(bars[m.coin], 4 * H), m)[0] for m in mods}
        ex, bs, st, rnd = Fake(), new_state(), fresh(start=bars['BTC'][600][0]), random.Random(2)
        entries = flips = 0
        for i in range(601, 1600):
            now = bars['BTC'][i][0] + 60
            r = res()
            for n, all_ in full.items():
                seen = [p for p in all_ if p['signal_ts'] <= now]
                done = [p for p in seen if p['exit_ts'] <= now]; cur = [p for p in seen if p['exit_ts'] > now]
                opened = None
                if cur:      # стоп на этот момент, без знания будущего
                    m = next(m for m in mods if m.name == n)
                    key = f"{n}@{cur[0]['signal_ts']}"
                    s = ser[m.coin]
                    d, best, stop = cur[0]['side'], cur[0]['entry'], cur[0]['entry'] - cur[0]['side'] * cur[0]['risk']
                    for k in range((cur[0]['signal_ts'] - T0) // (4 * H), i):
                        c = s.C[k]
                        if (c - best) * d > 0:
                            best = c; ns = c - d * m.trail * s.atr[k]
                            stop = max(stop, ns) if d == 1 else min(stop, ns)
                    opened = {k: v for k, v in cur[0].items() if k not in ('exit', 'exit_ts', 'reason')} | {'stop': stop}
                r[n] = (done, opened, False)
            px = {c: bars[c][i][1] for c in bars}
            scan.sync(st, r, px, now, CFG, no_fund); st.update(last_ok=now, error=None, prices=px); ex.px.update(px)
            ex.silent = rnd.random() < .03
            t = go(ex, st, bs, now=now, max_leverage=9, max_drawdown_pct=99); entries += sum('вхожу' in x for x in t)
            if not ex.silent:
                for c in px:
                    want = sum(x['side'] * x['qty'] for x in bs['trades'].values() if x['coin'] == c)
                    self.assertLess(abs(want - ex.p[c]), 1.02 / px[c] + 2e-5)
                    cover = sum(o['qty'] for o in ex.book if o['coin'] == c and o['is_ask'] == (ex.p[c] > 0))
                    self.assertGreaterEqual(cover + 1.02 / px[c] + 2e-5, abs(ex.p[c]))
            self.assertEqual({o['cid'] for o in ex.book}, {x['cid'] for x in bs['trades'].values() if x['cid']})
            for c in px:
                before = ex.p[c]
                for p in (bars[c][i][3], bars[c][i][2]):
                    ex.move(c, p)
                self.assertLessEqual(abs(ex.p[c]), abs(before)); self.assertGreaterEqual(ex.p[c] * before, 0)
        self.assertGreater(entries, 60)
        print('входов:', entries)


ser = {'BTC': Series(walk(1700, 3), 4 * H), 'ETH': Series(walk(1700, 4), 4 * H)}

if __name__ == '__main__':
    unittest.main()
