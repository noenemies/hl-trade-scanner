"""Стратегия: 9 трендовых модулей на BTC и ETH. Только расчёт, без сети и файлов.

Каждый запуск проигрывает всю историю свечей заново, тем же кодом, что и в проверке на прошлом.
Поэтому пропущенный запуск ничего не портит: следующий сам всё досчитает.
"""
from collections import namedtuple

H, D = 3600, 86400
TF = {'4h': 4 * H, '1d': D}
Module = namedtuple('Module', 'name coin tf kind look stop trail adx volmult', defaults=(0, 0))
MODULES = [
    Module('BTC-BOS', 'BTC', '4h', 'bos', 20, 2.0, 3.0),
    Module('BTC-MOM', 'BTC', '4h', 'mom', 50, 2.0, 3.0),
    Module('BTC-DONCH', 'BTC', '4h', 'donch', 40, 2.5, 3.0, adx=25),
    Module('BTCd-VOL', 'BTC', '1d', 'vol', 40, 2.5, 3.0, volmult=1.5),
    Module('BTCd-MOM', 'BTC', '1d', 'mom', 20, 2.0, 3.0),
    Module('BTCd-DONCH', 'BTC', '1d', 'donch', 40, 2.5, 2.5),
    Module('ETH-VOL', 'ETH', '4h', 'vol', 40, 2.5, 3.0, volmult=1.5),
    Module('ETH-MOM', 'ETH', '4h', 'mom', 50, 2.0, 3.0),
    Module('ETH-DONCH', 'ETH', '4h', 'donch', 40, 2.5, 2.5),
]
KIND_RU = {'bos': 'слом структуры', 'mom': 'импульс', 'donch': 'пробой канала', 'vol': 'пробой с объёмом'}
TIME_STOP_BARS = 60
VOL_CUT = 0.80     # не входим, если ATR/цена выше 80% значений за последний год
WARM = 220         # баров на разгон индикаторов


def ema(vals, n):
    out, k, e = [], 2 / (n + 1), None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def atr(bars, n=14):
    out, pc, a = [], None, None
    for _, _, h, l, c, _ in bars:
        tr = h - l if pc is None else max(h - l, abs(h - pc), abs(l - pc))
        a = tr if a is None else (a * (n - 1) + tr) / n
        out.append(a); pc = c
    return out


def adx(bars, n=14):
    st = sp = sn = 0.0
    dx = [0.0]
    for p, b in zip(bars, bars[1:]):
        up, dn = b[2] - p[2], p[3] - b[3]
        st += max(b[2] - b[3], abs(b[2] - p[4]), abs(b[3] - p[4])) - st / n
        sp += (up if up > dn and up > 0 else 0) - sp / n
        sn += (dn if dn > up and dn > 0 else 0) - sn / n
        pi, ni = (sp / st, sn / st) if st else (0, 0)
        dx.append(100 * abs(pi - ni) / (pi + ni) if pi + ni else 0)
    return ema(dx, n)


class Series:
    """Закрытые бары (t, o, h, l, c, v) с индикаторами. t - начало бара, UTC."""
    def __init__(self, bars, sec):
        self.bars, self.sec = bars, sec
        self.H, self.L, self.C, self.V = ([b[k] for b in bars] for k in (2, 3, 4, 5))
        self.atr, self.adx, self.e200 = atr(bars), adx(bars), ema(self.C, 200)
        self.rel = [a / c for a, c in zip(self.atr, self.C)]

    def too_volatile(self, i):
        w = self.rel[max(0, i - 365 * D // self.sec):i]
        return sum(v < self.rel[i] for v in w) > VOL_CUT * len(w)

    def signal(self, m, i):
        """+1 лонг, -1 шорт, 0 нет - по закрытому бару i."""
        c, n = self.C[i], m.look
        if m.adx and self.adx[i] < m.adx:
            return 0
        if m.kind == 'mom':
            mean, past = sum(self.C[i - 199:i + 1]) / 200, self.C[i - n]
            return 1 if c > past and c > mean else -1 if c < past and c < mean else 0
        if m.kind == 'bos':
            hi, lo, p = max(self.H[i - n:i - 1]), min(self.L[i - n:i - 1]), self.C[i - 1]
            return (1 if c > hi >= p and c > self.e200[i] else
                    -1 if c < lo <= p and c < self.e200[i] else 0)
        if m.volmult:
            v = sum(self.V[i - 20:i]) / 20
            if v and self.V[i] < m.volmult * v:
                return 0
        return 1 if c > max(self.H[i - n:i]) else -1 if c < min(self.L[i - n:i]) else 0


def replay(s, m, forming=None):
    """-> (закрытые сделки, открытая сделка или None, пропущен ли сигнал последнего бара из-за волатильности).

    forming - текущий незакрытый бар: по нему проверяется только стоп. Уровень стопа внутри бара не
    меняется, поэтому результат тот же, что после закрытия, но узнаём о нём раньше."""
    done, pos, exit_i, skipped = [], None, -1, False

    def close(ts, price, reason):
        nonlocal pos
        pos.update(exit_ts=ts, exit=price, reason=reason)
        done.append(pos); pos = None

    def stop_hit(b):
        d, o = pos['side'], b[1]
        if (b[3] <= pos['stop']) if d == 1 else (b[2] >= pos['stop']):
            return min(o, pos['stop']) if d == 1 else max(o, pos['stop'])   # открылись за стопом - хуже стопа

    for i in range(WARM, len(s.bars)):
        b = s.bars[i]
        t, c, end = b[0], b[4], b[0] + s.sec
        if pos:
            px, d = stop_hit(b), pos['side']
            if px is not None:
                close(end, px, 'стоп'); exit_i = i
            elif t - pos['bar'] >= TIME_STOP_BARS * s.sec:
                close(end, c, 'время вышло'); exit_i = i
            elif (c - pos['best']) * d > 0:
                pos['best'] = c
                ns = c - d * m.trail * s.atr[i]
                if (ns - pos['stop']) * d > 0:
                    pos['stop'] = ns
        skipped = False
        if not pos and i > exit_i:
            d = s.signal(m, i)
            if d and s.too_volatile(i):
                skipped = True
            elif d:
                risk = m.stop * s.atr[i]
                pos = dict(module=m.name, coin=m.coin, side=d, bar=t, signal_ts=end, entry=c, risk=risk,
                           stop=c - d * risk, best=c)
    if pos and forming:
        px = stop_hit(forming)
        if px is not None:
            close(forming[0] + s.sec, px, 'стоп')
    return done, pos, skipped
