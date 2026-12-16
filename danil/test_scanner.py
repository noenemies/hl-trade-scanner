"""python test_scanner.py"""
import copy, json, random, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

import journal, scan
from strategy import MODULES, TF, Module, Series, replay

CFG = {'capital_usd': 1000, 'base_risk_pct': 0.35}
T0, H = 1_700_006_400, 3600
no_fund = lambda *a: 0.0


def walk(n=1500, seed=1, sec=4 * H):
    r, p, out = random.Random(seed), 100.0, []
    for i in range(n):
        o = p; path = [o := p] + [p := p * (1 + r.gauss(0.0002, .006)) for _ in range(4)]
        out.append((T0 + i * sec, o, max(path), min(path), p, r.uniform(1, 5)))
    return out


def pos(module='BTC-MOM', ts=T0, side=1, entry=100.0, stop=90.0, **kw):
    return dict(module=module, coin=module[:3], side=side, bar=ts - 4 * H, signal_ts=ts, entry=entry, risk=abs(entry - stop), stop=stop, best=entry, **kw)


def res(*ps):
    out = {m.name: ([], None, False) for m in MODULES}
    for p in ps:
        done, cur, _ = out[p['module']]
        out[p['module']] = ([*done, p], cur, False) if 'exit' in p else (done, p, False)
    return out


def fresh(**kw):
    return {'start': T0 - 60, 'trades': {}, 'events': [], 'unsent': [], 'fails': 0, **kw}


class Strategy(unittest.TestCase):
    def test_future_does_not_change_past(self):
        bars = walk()
        for m in MODULES:
            sec = TF[m.tf]; b = [(T0 + i * sec, *x[1:]) for i, x in enumerate(bars)]
            full, _, _ = replay(Series(b, sec), m)
            part, _, _ = replay(Series(b[:1000], sec), m)
            self.assertEqual(part, full[:len(part)])

    def test_stop_inside_bar_equals_stop_after_close(self):
        bars, n = walk(), 0
        for m in (m for m in MODULES if m.tf == '4h'):
            for k in range(400, 1400, 3):
                early = replay(Series(bars[:k], 4 * H), m, bars[k])[0]
                late = replay(Series(bars[:k + 1], 4 * H), m)[0]
                stops = [p for p in late if p['exit_ts'] == bars[k][0] + 4 * H and p['reason'] == 'стоп']
                self.assertEqual([p for p in early if p['exit_ts'] == bars[k][0] + 4 * H], stops); n += len(stops)
        self.assertGreater(n, 20)


class Journal(unittest.TestCase):
    def go(self, st, r, price=100.0, now=T0 + 60, fund=no_fund):
        return [e['text'] for e in scan.sync(st, r, {'BTC': price, 'ETH': price}, now, CFG, fund)]

    def test_entry_size_and_no_duplicates(self):
        st = fresh(); ev = self.go(st, res(pos()))
        self.assertEqual(len(ev), 1); self.assertIn('ВХОД BTC-MOM ЛОНГ', ev[0])
        t = st['trades'][f'BTC-MOM@{T0}']
        self.assertAlmostEqual(t['qty'] * 10, 3.5)          # 0.35% от 1000$ при стопе в 10$
        self.assertEqual(self.go(st, res(pos())), [])       # повторный запуск молчит

    def test_worse_fill_does_not_raise_risk(self):
        st = fresh(); self.go(st, res(pos()), price=105)
        t = st['trades'][f'BTC-MOM@{T0}']
        self.assertAlmostEqual(t['qty'] * (105 - 90), 3.5)

    def test_second_same_side_is_smaller_opposite_is_not(self):
        st = fresh(); self.go(st, res(pos(), pos('BTC-BOS'), pos('ETH-MOM', side=-1, stop=110.0)))
        r = [round(t['risk_pct'], 4) for t in st['trades'].values()]
        self.assertEqual(sorted(r), [round(.35 / 2 ** .5, 4), .35, .35])

    def test_trail_then_stop(self):
        st = fresh(); self.go(st, res(pos()))
        ev = self.go(st, res({**pos(), 'stop': 110.0}), price=120)
        self.assertEqual(len(ev), 1); self.assertIn('передвинь на 110', ev[0])
        done = {**pos(), 'stop': 110.0, 'exit': 110.0, 'exit_ts': T0 + 8 * H, 'reason': 'стоп'}
        ev = self.go(st, res(done), price=109, now=T0 + 8 * H, fund=lambda *a: 0.001)
        t = st['trades'][f'BTC-MOM@{T0}']
        self.assertIn('ЗАКРЫТЬ', ev[0]); self.assertEqual(t['exit'], 110.0)
        self.assertAlmostEqual(t['pnl'], .35 * 10 - .0002 * .35 * 210 - .001 * .35 * 100)
        self.assertEqual(self.go(st, res(done)), [])
        self.assertAlmostEqual(scan.equity(st, CFG), 1000 + t['pnl'])

    def test_short_receives_funding_and_time_exit_uses_market_price(self):
        st = fresh(); p = pos(side=-1, stop=110.0); self.go(st, res(p))
        self.go(st, res({**p, 'exit': 95.0, 'exit_ts': T0 + H, 'reason': 'время вышло'}), price=94, now=T0 + H, fund=lambda *a: .01)
        t = st['trades'][f'BTC-MOM@{T0}']
        self.assertEqual(t['exit'], 94); self.assertGreater(t['pnl'], .35 * 6)

    def test_old_and_prestart_signals_are_not_traded(self):
        st = fresh(); ev = self.go(st, res(pos()), now=T0 + 5 * H)
        self.assertIn('ПРОПУЩЕНО', ev[0]); self.assertEqual(st['trades'][f'BTC-MOM@{T0}']['status'], 'missed')
        self.assertEqual(self.go(st, res(pos()), now=T0 + 6 * H), [])
        st = fresh(start=T0 + 1); self.assertEqual(self.go(st, res(pos())), []); self.assertEqual(st['trades'], {})

    def test_lost_trade_is_an_error(self):
        st = fresh(); self.go(st, res(pos()))
        with self.assertRaises(RuntimeError):
            self.go(st, res())


class Run(unittest.TestCase):
    """Запуск целиком: сеть и уведомления подменены, файлы во временной папке."""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(); d = Path(self.dir.name); (d / 'data').mkdir()
        (d / 'config.json').write_text(json.dumps(CFG))
        self.bars, self.toasts, self.down = walk(), [], False
        self.day = [(T0 + i * 86400, *b[1:]) for i, b in enumerate(walk(900, 5))]
        for k, v in dict(HERE=d, DATA=d / 'data', STATE=d / 'data/state.json', LOG=d / 'data/scan.log', post=self.post, toast=self.toasts.append).items():
            p = mock.patch.object(scan, k, v); p.start(); self.addCleanup(p.stop)
        self.addCleanup(self.dir.cleanup); self.d = d

    def post(self, url, body, tries=3):
        if self.down:
            raise OSError('нет сети')
        if body['type'] == 'fundingHistory':
            return []
        q = body['req']; sec = TF[q['interval']]
        if q['interval'] == '1d':   # дневные бары сдвигаем так, чтобы последний был свежим
            last = self.now // sec * sec; src = [(last - (len(self.day) - 1 - i) * sec, *b[1:]) for i, b in enumerate(self.day)]
            src = [b for b in src if b[0] >= q['startTime'] / 1000]
        else:
            src = [b for b in self.bars if q['startTime'] / 1000 <= b[0] <= self.now]
        return [dict(t=b[0] * 1000, **dict(zip('ohlcv', map(str, b[1:])))) for b in src]

    def run_at(self, i):
        self.now = self.bars[i][0] + 60
        with mock.patch.object(scan, 'MODULES', [m for m in MODULES if m.tf == '4h']):
            with mock.patch.object(journal, 'MODULES', [m for m in MODULES if m.tf == '4h']):
                return scan.run(self.now)

    def test_bar_by_bar_equals_replay_and_outage_is_safe(self):
        self.run_at(600)
        for i in range(601, 900):
            if i == 700:
                before = json.loads(scan.STATE.read_text(encoding='utf-8'))['trades']
                self.down = True
                for _ in range(4):
                    st, ev = self.run_at(i)
                self.assertEqual(st['trades'], before); self.assertIn('4 раза подряд', self.toasts[-1])
                self.assertIn('Ошибка', (self.d / 'journal.html').read_text(encoding='utf-8')); self.down = False
            st, _ = self.run_at(i)
        got = {k: t for k, t in st['trades'].items() if t['status'] == 'closed'}
        want = {}
        for m in (m for m in MODULES if m.tf == '4h'):
            for p in replay(Series([b for b in self.bars[:899]], 4 * H), m, self.bars[899])[0]:
                if p['signal_ts'] >= st['start']:
                    want[f"{m.name}@{p['signal_ts']}"] = p
        self.assertGreater(len(got), 10); self.assertEqual(set(got), set(want))
        self.assertNotIn('missed', {t['status'] for t in st['trades'].values()})
        html = (self.d / 'journal.html').read_text(encoding='utf-8')
        self.assertNotRegex(html, r'%[A-Z]{4,}%'); self.assertIn('закрыта', (self.d / 'trades.csv').read_text(encoding='utf-8-sig'))

    def test_gap_in_candles_stops_trading(self):
        self.run_at(600); del self.bars[601]
        st, _ = self.run_at(602)
        self.assertIn('дыра', st['error'])


if __name__ == '__main__':
    unittest.main()
