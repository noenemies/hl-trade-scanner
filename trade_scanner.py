#!/usr/bin/env python3
"""Сканер сетапов «4H Тренд -> 1H Откат» (см. TRADING_STRATEGY.md).

Инструменты: BTC (безубыток на +1.5R), GOLD (безубыток), SILVER (стоп фиксированный).
Индексы исключены: бэктест 2024-2026 показал PF 1.01-1.04 (нет преимущества).

Запуск: python3 trade_scanner.py [--quiet]
Выход: отчёт в stdout, лог в signals.log, macOS-уведомление при активном сетапе.
"""
import json, ssl, sys, subprocess, urllib.request
import datetime as dt
from pathlib import Path

# СВИНГ-МОДУЛЬ УДАЛЁН 02.08.2026 по запросу: валидация была только на 2 годах.
# Все 2-летние валидации при полной проверке проваливались (золото-свинг, GOLD-DT, SOL, ZEC).
# Крипта теперь ведётся модулями BTC-4h/BTC-1d/ETH-4h (8.6-14 лет истории).
ASSETS = {}
ATR_SL, RR, SESSION_UTC = 2.0, 3.0, (12, 20)

# Модуль дейтрейдинга NASDAQ: mean reversion по RSI(2) с фильтром EMA200(1h).
# Бэктест 2024-2026: 119 сделок, win 65%, PF 1.44 (1.54/1.35 по половинам выборки), DD -3.6R.
# S&P 500 те же правила НЕ проходят (PF 0.92) - торгуем только NQ. Край тонкий - риск 0.15-0.2%.
NQ_SYMBOL = 'NQ=F'
NQ_RSI_LO, NQ_RSI_HI, NQ_EXIT_MID, NQ_ATR_SL = 10, 90, 50, 2.0
NQ_ENTRY_HOURS_CT = range(9, 14)   # входы 9:00-13:59 CT, выход не позже закрытия бара 14:00 CT
LOG = Path(__file__).with_name('signals.log')
TG_CONFIG = Path(__file__).with_name('telegram_config.json')
STATE = Path(__file__).with_name('scanner_state.json')  # дедупликация уже отправленных сигналов
UA = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36'}
CTX = ssl._create_unverified_context()


# Bar length in seconds for each Hyperliquid interval string.
HL_BAR_SEC = {'1m': 60, '5m': 300, '15m': 900, '30m': 1800,
              '1h': 3600, '2h': 7200, '4h': 14400, '8h': 28800,
              '12h': 43200, '1d': 86400, '1w': 604800}


def fetch_bars(symbol, days=150, interval='1h', bar_sec=3600):
    # Same trap as in fetch_hl_bars: a bar_sec shorter than the interval lets a
    # still-forming bar through as if it were closed.
    if HL_BAR_SEC.get(interval) not in (None, bar_sec):
        raise ValueError(f'bar_sec={bar_sec} does not match interval {interval!r}')
    p2 = int(dt.datetime.now().timestamp())
    p1 = p2 - days * 86400
    url = (f'https://query1.finance.yahoo.com/v8/finance/chart/'
           f'{urllib.request.quote(symbol)}?period1={p1}&period2={p2}&interval={interval}')
    req = urllib.request.Request(url, headers=UA)
    d = json.load(urllib.request.urlopen(req, timeout=30, context=CTX))
    res = d['chart']['result'][0]
    q = res['indicators']['quote'][0]
    vols = q.get('volume') or [0] * len(res['timestamp'])
    bars = [(t, o, h, l, c, float(v or 0)) for t, o, h, l, c, v in
            zip(res['timestamp'], q['open'], q['high'], q['low'], q['close'], vols)
            if None not in (o, h, l, c)]
    # последний бар может быть незакрытым - отбрасываем, работаем по закрытым
    now = dt.datetime.now().timestamp()
    if bars and now - bars[-1][0] < bar_sec:
        bars = bars[:-1]
    return bars


def fetch_1h(symbol, days=150):
    return fetch_bars(symbol, days, '1h', 3600)


def fetch_hl_bars(coin, interval='1h', days=150, bar_sec=None):
    """Свечи с Hyperliquid (HYPE, спот-металлы xyz:*), только закрытые.

    bar_sec is derived from `interval` when omitted. Passing a bar_sec that
    does not match the interval makes the closed-bar filter accept a bar that
    is still forming (the GOLD-D intrabar bug: '4h' bars with bar_sec=3600).
    """
    if bar_sec is None:
        bar_sec = HL_BAR_SEC.get(interval)
        if bar_sec is None:
            raise ValueError(f'unknown interval {interval!r}, pass bar_sec explicitly')
    elif HL_BAR_SEC.get(interval) not in (None, bar_sec):
        raise ValueError(f'bar_sec={bar_sec} does not match interval {interval!r}')
    now_ms = int(dt.datetime.now().timestamp() * 1000)
    body = json.dumps({'type': 'candleSnapshot',
                       'req': {'coin': coin, 'interval': interval,
                               'startTime': now_ms - days * 86400000, 'endTime': now_ms}}).encode()
    req = urllib.request.Request('https://api.hyperliquid.xyz/info', data=body,
                                 headers={'Content-Type': 'application/json'})
    d = json.load(urllib.request.urlopen(req, timeout=30, context=CTX))
    bars = sorted((c['t'] // 1000, float(c['o']), float(c['h']), float(c['l']), float(c['c']),
                   float(c.get('v', 0)))
                  for c in d)
    cutoff = dt.datetime.now().timestamp() - bar_sec
    return [b for b in bars if b[0] <= cutoff]


HL_COINS = {'BTC', 'HYPE', 'ETH', 'SOL', 'ZEC'}  # для fetch (HYPE/SOL/ZEC ещё нужны др. модулям/отчётам)


def fetch_any(symbol, days=150, interval='1h', bar_sec=3600):
    if symbol.startswith('xyz:') or symbol in HL_COINS:
        return fetch_hl_bars(symbol, interval, days, bar_sec)
    return fetch_bars(symbol, days, interval, bar_sec)


def ema(vals, n):
    out, k, e = [], 2 / (n + 1), None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def atr(bars, n=14):
    out, prev_c, a = [], None, None
    for b in bars:
        _, o, h, l, c = b[:5]
        tr = h - l if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
        a = tr if a is None else (a * (n - 1) + tr) / n
        out.append(a)
        prev_c = c
    return out


def trend_4h(bars):
    """Тренд по закрытым 4h барам: +1 лонг / -1 шорт / 0 вне рынка."""
    c4 = [bars[i:i + 4][-1][4] for i in range(0, len(bars) // 4 * 4, 4)]
    if len(c4) < 210:
        return 0, None, None
    e50, e200 = ema(c4, 50), ema(c4, 200)
    if e50[-1] > e200[-1] and c4[-1] > e50[-1]:
        return 1, e50[-1], e200[-1]
    if e50[-1] < e200[-1] and c4[-1] < e50[-1]:
        return -1, e50[-1], e200[-1]
    return 0, e50[-1], e200[-1]


def scan(name, symbol, always_open, use_be):
    bars = fetch_any(symbol, days=150, interval='1h', bar_sec=3600)
    if len(bars) < 900:
        return {'name': name, 'status': 'нет данных'}
    tr, e50, e200 = trend_4h(bars)
    closes = [b[4] for b in bars]
    e20 = ema(closes, 20)[-1]
    a = atr(bars)[-1]
    t, o, h, l, c = bars[-1][:5]  # последний ЗАКРЫТЫЙ 1h бар
    hour_utc = dt.datetime.fromtimestamp(t, dt.timezone.utc).hour
    in_session = always_open or (SESSION_UTC[0] <= hour_utc <= SESSION_UTC[1])

    out = {'name': name, 'price': c, 'trend': tr, 'ema20': e20, 'atr': a}
    if tr == 0:
        out['status'] = 'вне рынка: 4h тренда нет, сделки запрещены'
        return out
    side = 'ЛОНГ' if tr == 1 else 'ШОРТ'
    touched = (l <= e20) if tr == 1 else (h >= e20)
    closed_back = (c > e20 and c > o) if tr == 1 else (c < e20 and c < o)

    if touched and closed_back and in_session:
        entry = c  # ориентир входа = открытие следующего бара
        risk = ATR_SL * a
        sl = entry - risk if tr == 1 else entry + risk
        tp = entry + RR * risk if tr == 1 else entry - RR * risk
        be = (entry + 1.5 * risk if tr == 1 else entry - 1.5 * risk) if use_be else None
        out.update(status='СЕТАП АКТИВЕН', side=side, entry=entry, sl=sl, tp=tp, be=be, bar_ts=t)
    elif touched and not closed_back:
        out['status'] = f'{side}-режим: цена у EMA20 ({e20:.2f}), ждём закрытия обратно по тренду'
    else:
        dist = (c - e20) / a
        out['status'] = f'{side}-режим: ждём отката к EMA20 {e20:.2f} (сейчас {dist:+.1f} ATR от неё)'
    if not in_session and touched and closed_back:
        out['status'] += ' [сигнал вне сессии 12-20 UTC - пропуск]'
    return out


def rsi2(closes):
    out, au, ad = [50.0], None, None
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i-1]
        u, d = max(ch, 0), max(-ch, 0)
        au = u if au is None else (au + u) / 2
        ad = d if ad is None else (ad + d) / 2
        out.append(100.0 if ad == 0 else 100 - 100 / (1 + au / ad))
    return out


def scan_nq_daytrade():
    """Дейтрейдинг NQ: RSI(2)<10 при цене выше EMA200(1h) -> лонг (зеркально шорт).
    Выход: RSI(2) пересекает 50 против позиции, конец сессии (закрытие бара 14:00 CT)
    или стоп 2xATR. Держать через ночь ЗАПРЕЩЕНО."""
    from zoneinfo import ZoneInfo
    bars = fetch_1h(NQ_SYMBOL, days=30)
    if len(bars) < 250:
        return {'name': 'NQ-MR', 'status': 'нет данных'}
    closes = [b[4] for b in bars]
    r2 = rsi2(closes)[-1]
    e200 = ema(closes, 200)[-1]
    a = atr(bars)[-1]
    t, o, h, l, c = bars[-1][:5]
    h_ct = dt.datetime.fromtimestamp(t, ZoneInfo('America/Chicago')).hour
    out = {'name': 'NQ-MR', 'price': c, 'rsi2': r2, 'ema200': e200, 'hour_ct': h_ct}
    # базис фьючерс-индекс: пользователь торгует/смотрит индекс NASDAQ, сигнал считается по NQ
    basis = 0.0
    try:
        ndx = fetch_bars('^NDX', days=3, interval='1h')
        if ndx:
            basis = c - ndx[-1][4]
    except Exception:
        pass
    out['basis'] = basis
    in_window = h_ct in NQ_ENTRY_HOURS_CT
    if r2 < NQ_RSI_LO and c > e200 and in_window:
        risk = NQ_ATR_SL * a
        out.update(status='СЕТАП АКТИВЕН', side='ЛОНГ', entry=c, sl=c - risk, tp=None,
                   entry_idx=c - basis, sl_idx=c - risk - basis,
                   exit_rule='выход: RSI2>50 или закрытие 14:00 CT', bar_ts=t)
    elif r2 > NQ_RSI_HI and c < e200 and in_window:
        risk = NQ_ATR_SL * a
        out.update(status='СЕТАП АКТИВЕН', side='ШОРТ', entry=c, sl=c + risk, tp=None,
                   entry_idx=c - basis, sl_idx=c + risk - basis,
                   exit_rule='выход: RSI2<50 или закрытие 14:00 CT', bar_ts=t)
    else:
        bias = 'лонги' if c > e200 else 'шорты'
        out['status'] = (f'нет сигнала: RSI2={r2:.0f} (нужно <{NQ_RSI_LO} или >{NQ_RSI_HI}), '
                         f'разрешены только {bias} (EMA200 {e200:.0f})'
                         + ('' if in_window else ' [вне окна 9-14 CT]'))
    return out


# Модуль дейтрейдинга BTC/GOLD на 30m: тренд 1h (EMA50/200) + откат к EMA20(30m).
# BTC-DT: кулдаун 6ч между сигналами (18.07) - в сильном тренде каждый бар давал новый сетап.
# Бэктест: BTC (6 мес, Coinbase 15m/30m) - PF 1.19, стабилен в обеих половинах и на 15m, и на 30m.
# GOLD - PF 1.34-1.53, но выборка всего 60 дней => статус ЭКСПЕРИМЕНТАЛЬНЫЙ, риск 0.1%,
# пересмотр после 50 сделок. RSI2-MR и азиатский пробой тест НЕ прошли.
# Модуль 30m дейтрейда УДАЛЁН 02.08.2026:
# GOLD-DT - у золота нет края ниже 4h (131 конфиг за 13 лет на 1h = 0 робастных; 30m ещё шумнее).
# BTC-DT - валидация всего 6 мес, тот же класс краткосрочного шума. Оба сняты по запросу.
DAY_ASSETS = {}


def scan_day_pullback(name, symbol, always_open):
    """30m тренд+откат, закрытие в конце дня. Вход: 1h тренд + откат к EMA20(30m)."""
    bars = fetch_any(symbol, days=59, interval='30m', bar_sec=1800)
    if len(bars) < 500:
        return {'name': name, 'status': 'нет данных'}
    closes = [b[4] for b in bars]
    e20 = ema(closes, 20)[-1]
    a = atr(bars)[-1]
    # тренд по 1h, собранному из 30m
    h1 = [(bars[i][0], bars[i][1], max(b[2] for b in bars[i:i+2]),
           min(b[3] for b in bars[i:i+2]), bars[i+1][4])
          for i in range(0, len(bars)-1, 2)]
    c1 = [b[4] for b in h1]
    e50h, e200h = ema(c1, 50)[-1], ema(c1, 200)[-1]
    t, o, h, l, c = bars[-1][:5]
    if e50h > e200h and c1[-1] > e50h: tr = 1
    elif e50h < e200h and c1[-1] < e50h: tr = -1
    else: tr = 0

    hour_utc = dt.datetime.fromtimestamp(t, dt.timezone.utc).hour
    in_session = always_open or (7 <= hour_utc <= 18)
    out = {'name': name, 'price': c}
    if tr == 0:
        out['status'] = 'вне рынка: 1h тренда нет'
        return out
    side = 'ЛОНГ' if tr == 1 else 'ШОРТ'
    touched = (l <= e20) if tr == 1 else (h >= e20)
    closed_back = (c > e20 and c > o) if tr == 1 else (c < e20 and c < o)
    if touched and closed_back and in_session:
        risk = 2.0 * a
        sl = c - risk if tr == 1 else c + risk
        tp = c + 3*risk if tr == 1 else c - 3*risk
        out.update(status='СЕТАП АКТИВЕН', side=side, entry=c, sl=sl, tp=tp, bar_ts=t)
    else:
        out['status'] = f'{side}-режим: откат к EMA20(30m) {e20:.2f} не готов'
        if not in_session:
            out['status'] += ' [вне сессии]'
    return out


# Крипто-пробойный модуль: Donchian 48h + трейлинг 2.5xATR + тайм-стоп 120ч (1h).
# Одни параметры подтверждены НЕЗАВИСИМО на трёх активах (обе половины выборки прибыльны):
#   HYPE (13 мес): PF 1.20/1.17, N=92   | ETH (2 года): PF 1.18/1.68, N=339, +61R
#   SOL  (2 года): PF 1.16/1.19, N=394  | откатная свинг-система на альтах НЕ работает (PF<1)
# Риск: ETH/SOL 0.15-0.2% (2 года данных), HYPE 0.1-0.15% (13 мес).
HYPE_LOOKBACK, HYPE_ATR_TRAIL, HYPE_TIME_STOP_H = 48, 2.5, 120
# Валидация 02.08.2026 на максимальной истории (фреймворк btc_framework/):
#   ETH  8.6 лет: PF 1.31, OOS 1.32->1.27, 9/10 лет+, MC 100%  -> ОСТАВЛЕН
#   SOL  4.5 года: PF 1.01, OOS 0.83, 1/5 лет+, MC 54%         -> УБРАН (края нет)
#   ZEC  4.5 года: PF 0.99, OOS 0.81, 2/5 лет+, MC 45%         -> УБРАН (PF 2.96 на 7 мес был артефактом)
#   HYPE 0.6 года: OOS 1.32->0.64, истории для валидации нет    -> УБРАН
# ETH 48h breakout tracker switched off by the 2026-12-14 audit: 62 trades,
# +2.3R, -26.3R without its top 3, and its R is measured against 2.5*ATR(1h),
# which is not comparable with the 4h/1d modules. Open positions already in
# trade_positions.json are still trailed - only new entries stop.
CRYPTO_BREAKOUT = []

# Modules switched off by the 2026-12-14 audit (owner's decision). Kept in the
# config dicts on purpose: a module removed from a dict would also stop managing
# and journalling its OPEN position, orphaning it in scanner_state.json.
# BTCd-DONCH, BTCd-VOL and BTCd-MOM are in open shorts right now, so they must
# keep running until those close. New entries are blocked for all of them.
DISABLED_MODULES = {
    'BTC-DONCH',                            # +7.4R, but 9 of 14 entries shared with BTC-BOS/BTC-MOM
    'BTCd-VOL', 'BTCd-MOM', 'BTCd-DONCH',   # n=2/2/4, DONCH PF 0.00; VOL and DONCH enter the same bar
    'ETH-VOL', 'ETH-DONCH',                 # all 16 / 16 of 17 entries shared with other ETH modules
    'GOLD-D20', 'GOLD-D55',                 # n=2 each, share entries with GOLD-D10
    'SPX-RSI5',                             # no closed trade in 150 days
    'SPX-DIP5',                             # n=1, -1.0R
}
POSITIONS = Path(__file__).with_name('trade_positions.json')  # открытые позиции для ведения трейлинга
JOURNAL = Path(__file__).with_name('trade_journal.json')       # архив закрытых сделок для месячной статистики


def journal_trade(coin, pos, r, reason):
    try:
        j = json.load(open(JOURNAL)) if JOURNAL.exists() else []
    except Exception:
        j = []
    # ЗАЩИТА ОТ ДУБЛЕЙ: если состояние в облаке откатилось (провал git push /
    # конфликт ребейза), модуль увидит позицию открытой и закроет её повторно.
    # Сделка уникальна по (модуль, цена входа, бар входа). Старую запись не
    # пропускаем, а ЗАМЕНЯЕМ: последнее закрытие - настоящее, т.к. позиция,
    # прожившая дольше, закрылась позже. Пропуск терял бы реальный результат.
    ident = (coin, round(pos['entry'], 4), int(pos['entry_ts']))
    j = [x for x in j if (x.get('coin'), round(x.get('entry', 0), 4),
                          int(x.get('opened_ts', 0))) != ident]
    j.append({'coin': coin, 'side': pos['side'], 'entry': pos['entry'],
              'opened_ts': pos['entry_ts'], 'closed_ts': dt.datetime.now().timestamp(),
              'r': round(r, 2), 'reason': reason})
    JOURNAL.write_text(json.dumps(j, indent=1))


def tpsl_register(state, name, side, entry, sl, tp, bar_ts, daytrade=False, timestop_h=72, rr=3.0):
    """Регистрирует TP/SL позицию для учёта. Возврат False, если уже в позиции."""
    book = state.get('tpsl') or {}
    if book.get(name):
        return False
    book[name] = {'side': side, 'entry': entry, 'sl': sl, 'tp': tp, 'entry_ts': bar_ts,
                  'daytrade': daytrade, 'timestop_h': timestop_h, 'rr': rr}
    state['tpsl'] = book
    return True


def tpsl_track(state, name, price):
    """Ведёт открытую TP/SL позицию. Возвращает (строка_статуса, список_алертов)."""
    book = state.get('tpsl') or {}
    pos = book.get(name)
    if not pos or price is None:
        return None, []
    d = 1 if pos['side'] in ('ЛОНГ', 'long') else -1
    risk = abs(pos['entry'] - pos['sl'])
    if risk <= 0:
        return None, []
    r_now = d * (price - pos['entry']) / risk
    hit_sl = price <= pos['sl'] if d == 1 else price >= pos['sl']
    hit_tp = price >= pos['tp'] if d == 1 else price <= pos['tp']
    now = dt.datetime.now().timestamp()
    hours = (now - pos['entry_ts']) / 3600
    if pos.get('daytrade'):
        entry_date = dt.datetime.fromtimestamp(pos['entry_ts'], dt.timezone.utc).date()
        eod = dt.datetime.now(dt.timezone.utc).date() != entry_date
        tstop = False
    else:
        eod = False
        tstop = hours >= pos.get('timestop_h', 72)
    if hit_sl or hit_tp or eod or tstop:
        if hit_sl:
            r_fin, reason = -1.0, 'стоп'
        elif hit_tp:
            r_fin, reason = pos.get('rr', 3.0), 'тейк'
        elif eod:
            r_fin, reason = r_now, 'конец дня'
        else:
            r_fin, reason = r_now, 'тайм-стоп'
        journal_trade(name, {'side': 'long' if d == 1 else 'short',
                             'entry': pos['entry'], 'entry_ts': pos['entry_ts']}, r_fin, reason)
        book[name] = None
        state['tpsl'] = {k: v for k, v in book.items() if v}
        return (f"{name:7} позиция закрыта ({reason}): {r_fin:+.2f}R",
                [(f'{name}:close', pos['entry_ts'],
                  f"🔚 {name} ЗАКРЫТ по правилу ({reason}): {r_fin:+.2f}R. Закрой, если ещё в рынке.")])
    return (f"{name:7} в позиции {pos['side']}, {r_now:+.1f}R", [])


def monthly_report(state):
    """Отчёт за прошлый месяц - шлётся с первой утренней сводкой нового месяца."""
    today = dt.date.today()
    tag = today.strftime('%Y-%m')
    if state.get('monthly_report') == tag or not JOURNAL.exists():
        return ''
    prev_month = (today.replace(day=1) - dt.timedelta(days=1)).strftime('%Y-%m')
    try:
        j = json.load(open(JOURNAL))
    except Exception:
        return ''
    rows = [t for t in j if dt.date.fromtimestamp(t['closed_ts']).strftime('%Y-%m') == prev_month]
    state['monthly_report'] = tag
    if not rows:
        return f'\n\n📊 Отчёт за {prev_month}: закрытых сделок не было.'
    # префиксная категоризация: покрывает ЛЮБЫЕ имена модулей, включая будущие
    def category(coin):
        c = coin.upper()
        if c.startswith(('BTC', 'ETH', 'SOL', 'HYPE', 'ZEC', 'BNB')): return '🪙 Крипта'
        if c.startswith(('GOLD', 'SILVER', 'XAU', 'XAG')): return '🥇 Металлы'
        if c.startswith(('SPX', 'SP500', 'NDX', 'NASDAQ', 'NQ')): return '📈 Индексы'
        return '📦 Прочее'
    def block(rs):
        plus = sum(1 for x in rs if x > 0); w = [x for x in rs if x > 0.05]; l = [x for x in rs if x < -0.05]
        pf = (sum(w) / abs(sum(l))) if l else 99
        return plus, len(rs) - plus, sum(rs), pf
    by = {}
    for t in rows:
        by.setdefault(t['coin'], []).append(t['r'])
    cats = {}
    for c in by:
        cats.setdefault(category(c), set()).add(c)
    lines = [f'\n\n📊 ОТЧЁТ за {prev_month} ({len(rows)} сделок):']
    for cat in sorted(cats):
        members = cats[cat]
        cat_coins = [c for c in by if c in members]
        if not cat_coins:
            continue
        cat_rs = [r for c in cat_coins for r in by[c]]
        p, m, tot, pf = block(cat_rs)
        lines.append(f'{cat}: {p}+ / {m}-, {tot:+.1f}R, PF {pf:.2f}')
        for coin in sorted(cat_coins, key=lambda c: -sum(by[c])):
            cp, cm, ct, _ = block(by[coin])
            lines.append(f'   {coin}: {cp}+ / {cm}-  {ct:+.1f}R')
    allr = [t['r'] for t in rows]
    p, m, tot, pf = block(allr)
    lines.append(f'━━ ИТОГО: {p}+ / {m}-, {tot:+.1f}R, PF {pf:.2f}, win {p/len(allr):.0%}')
    # открытые на момент отчёта позиции (по всем модулям)
    live = []
    for k, v in state.items():
        if isinstance(v, dict) and 'entry' in v and v.get('entry_ts'):
            nm = k.split('_')[-1] if '_' in k else k
            side = 'лонг' if v.get('d', 1) == 1 else 'шорт'
            live.append(f"{nm} {side} от {v['entry']:,.0f}")
    for coin, pos in (load_positions() or {}).items():
        live.append(f"{coin} {'лонг' if pos.get('side')=='long' else 'шорт'} от {pos.get('entry',0):,.0f}")
    if live:
        lines.append('\n🔓 Открыто на 1-е число: ' + '; '.join(live))
    return '\n'.join(lines)


def load_positions():
    if POSITIONS.exists():
        try:
            return json.load(open(POSITIONS))
        except Exception:
            return {}
    return {}


def save_positions(p):
    POSITIONS.write_text(json.dumps(p, indent=1))


def trail_position(coin, pos):
    """Реплей трейлинга по закрытым 1h барам с момента входа.
    Возвращает dict: stop, best, r_now, hours, событие ('stop_hit'/'time_stop'/None)."""
    d = 1 if pos['side'] == 'long' else -1
    entry, entry_ts = pos['entry'], pos['entry_ts']
    days = max(2, int((dt.datetime.now().timestamp() - entry_ts) / 86400) + 2)
    bars = fetch_hl_bars(coin, '1h', days=days)
    a = atr(bars)
    # начальный стоп по ATR на баре входа (последний закрытый до entry_ts)
    i0 = max((i for i, b in enumerate(bars) if b[0] <= entry_ts), default=0)
    risk = HYPE_ATR_TRAIL * a[i0]
    stop = entry - d * risk
    best = entry
    event = None
    for i in range(i0 + 1, len(bars)):
        t, o, h, l, c = bars[i][:5]
        if (d == 1 and l <= stop) or (d == -1 and h >= stop):
            event = 'stop_hit'
            break
        if (d == 1 and c > best) or (d == -1 and c < best):
            best = c
            new_stop = c - d * HYPE_ATR_TRAIL * a[i]
            if (d == 1 and new_stop > stop) or (d == -1 and new_stop < stop):
                stop = new_stop
    hours = (dt.datetime.now().timestamp() - entry_ts) / 3600
    last_c = bars[-1][4]
    r_now = d * (last_c - entry) / risk if risk else 0
    if event is None and hours >= HYPE_TIME_STOP_H:
        event = 'time_stop'
    return {'stop': stop, 'best': best, 'r_now': r_now, 'hours': hours,
            'price': last_c, 'risk': risk, 'event': event}

# Модуль наблюдения SPACEX (шорт-план, см. раздел в TRADING_STRATEGY.md).
# Не стратегия с бэктестом, а алерты по уровням шорт-тезиса + календарь разлоков.
SPCX_SYMBOL = 'SPCX'
SPCX_LEVELS = [   # (уровень, направление пробоя, что это значит)
    (147.0,  'down', 'пробой июньского лоу - сигнал фазы 2 шорта'),
    (175.5,  'up',   'зона триггера +30% к IPO - выше разлочится доп. 10%'),
    (178.0,  'up',   'ИНВАЛИДАЦИЯ шорт-тезиса - крыть по стопу'),
]
SPCX_EVENTS = [
    ('2026-08-06', 'Первый отчёт SPCX (ожидаемая дата, не подтверждена)'),
    ('2026-08-10', 'Разлок ~20% инсайдерских акций (2 дня после отчёта)'),
    ('2026-10-24', 'Конец 7%-траншей разлока (135 дней от IPO)'),
    ('2026-11-05', 'Отчёт Q3 -> разлок ещё 28% (дата отчёта ориентировочная)'),
    ('2026-12-08', 'Полный разлок (180 дней от IPO)'),
    ('2027-06-12', 'Разлок 6.4 млрд акций Маска'),
]


# Мониторинг USD/KZT (тенге): не торговый модуль, а наблюдение по ресёрчу 04.07.2026.
# Тенге у сильного края (472); алерты на пробой 480 и 500 вверх (ослабление тенге)
# и 460 вниз (аномальное укрепление - НБ обычно начинает скупать валюту).
KZT_LEVELS = [
    (460.0, 'down', 'тенге аномально крепкий - НБ обычно скупает валюту, окно для покупки USD'),
    (480.0, 'up',   'тенге слабеет - первый уровень шорт-тезиса по тенге'),
    (500.0, 'up',   'тенге пробил психологический уровень - режим ослабления подтверждён'),
]


def scan_kzt():
    bars = fetch_bars('KZT=X', days=30, interval='1d', bar_sec=86400)
    if len(bars) < 5:
        return {'name': 'USDKZT', 'status': 'нет данных'}
    t = bars[-1][0]
    c_prev, c = bars[-2][4], bars[-1][4]
    out = {'name': 'USDKZT', 'price': c}
    for level, direction, meaning in KZT_LEVELS:
        crossed = (c_prev >= level > c) if direction == 'down' else (c_prev <= level < c)
        if crossed:
            out.update(status='УРОВЕНЬ ПРОБИТ', level=level, meaning=meaning, bar_ts=t)
            return out
    week_ago = bars[-6][4] if len(bars) >= 6 else c_prev
    out['status'] = f'наблюдение: {c:.1f} ({(c/week_ago-1)*100:+.1f}% за нед), уровни 460 / 480 / 500'
    return out


# Мониторинг PURR (Hyperliquid Strategies, Nasdaq) - DAT-компания по HYPE.
# Тезис 04.07.2026: дисконт ~28% к NAV. Константы из отчётности - ОБНОВЛЯТЬ после квартальных отчётов!
PURR_HYPE_HELD = 17_600_000   # HYPE на балансе (Q3 2026, CoinGecko/Trefis)
PURR_CASH = 103_000_000       # кэш, $ (уточнить в отчёте)
PURR_SHARES = 167_000_000     # акций ~167M (выросло с 134.6M через ATM-эмиссию; mNAV ~1.01 = паритет)
PURR_BUY_LEVEL = 7.0          # зона второй лимитки 6.5-7.0
PURR_MNAV_EXIT = 1.0          # дисконт схлопнулся - сигнал ротации в спот HYPE


# ===== БЛОК "ДОЛГОСРОК": накопление HYPE + PURR на 2-3 года под следующий бычий рынок =====
# Не трейдинг: алерты на уровни лестницы для покупок частями. См. диалог 08.07.2026.
LT_HYPE_LADDER = [55.5, 49.0, 42.5, 33.0]   # уровни докупки HYPE (коррекции Фибо волны 21->77)
LT_PURR_MNAV = [0.60, 0.50]                 # докупка PURR при расширении дисконта
LT_FNG_CAPITULATION = 15                    # Fear&Greed ниже = капитуляция
LT_THESIS_DAYS = 90                         # период напоминания о проверке тезиса


def scan_longterm(state):
    """Возвращает (список строк статуса, список alert-кортежей) для блока ДОЛГОСРОК."""
    lines, alerts = [], []
    # --- HYPE: лестница по дневным закрытиям ---
    try:
        db = fetch_hl_bars('HYPE', '1d', days=10)
        t, c_prev, c = db[-1][0], db[-2][4], db[-1][4]
        hit = next((lv for lv in LT_HYPE_LADDER if c_prev > lv >= c), None)
        if hit is not None:
            alerts.append((f'LT-HYPE:{hit}', t,
                           f"📥 ДОЛГОСРОК HYPE: цена {c:.2f} достигла уровня докупки {hit}. "
                           f"Взять транш лестницы (см. план)."))
            lines.append(f"LT-HYPE >>> уровень {hit} достигнут (цена {c:.2f})")
        else:
            nxt = next((lv for lv in LT_HYPE_LADDER if lv < c), LT_HYPE_LADDER[-1])
            lines.append(f"LT-HYPE наблюдение: {c:.2f}, следующий уровень докупки {nxt} ({(nxt/c-1)*100:+.0f}%)")
    except Exception as ex:
        lines.append(f'LT-HYPE ОШИБКА: {str(ex)[:60]}')
    # --- PURR: докупка по расширению дисконта (mNAV) ---
    try:
        pb = fetch_bars('PURR', days=5, interval='1d', bar_sec=86400)
        hype_px = fetch_hl_bars('HYPE', '1d', days=3)[-1][4]
        nav = PURR_HYPE_HELD * hype_px + PURR_CASH
        mnav = pb[-1][4] * PURR_SHARES / nav
        mnav_prev = pb[-2][4] * PURR_SHARES / nav
        hit = next((lv for lv in LT_PURR_MNAV if mnav_prev > lv >= mnav), None)
        if hit is not None:
            alerts.append((f'LT-PURR:{hit}', pb[-1][0],
                           f"📥 ДОЛГОСРОК PURR: дисконт расширился до mNAV {hit:.2f} "
                           f"(цена {pb[-1][4]:.2f}). Взять транш — сначала проверь отчёт на дилюцию/продажу HYPE."))
            lines.append(f"LT-PURR >>> mNAV {hit:.2f} достигнут (цена {pb[-1][4]:.2f})")
        else:
            lines.append(f"LT-PURR наблюдение: {pb[-1][4]:.2f}, mNAV {mnav:.2f}, докупка при 0.60/0.50")
    except Exception as ex:
        lines.append(f'LT-PURR ОШИБКА: {str(ex)[:60]}')
    # --- Триггер капитуляции: BTC фандинг < 0 И Fear&Greed < 15 ---
    try:
        fng = int(json.load(urllib.request.urlopen(
            urllib.request.Request('https://api.alternative.me/fng/', headers=UA),
            timeout=15, context=CTX))['data'][0]['value'])
        body = json.dumps({'type': 'metaAndAssetCtxs'}).encode()
        meta, ctxs = json.load(urllib.request.urlopen(urllib.request.Request(
            'https://api.hyperliquid.xyz/info', data=body,
            headers={'Content-Type': 'application/json'}), timeout=15, context=CTX))
        i = [u['name'] for u in meta['universe']].index('BTC')
        funding = float(ctxs[i]['funding']) * 100
        cap_now = funding < 0 and fng < LT_FNG_CAPITULATION
        was = state.get('lt_capitulation', False)
        if cap_now and not was:
            alerts.append(('LT-CAPITULATION', dt.date.today().isoformat(),
                           f"🩸 КАПИТУЛЯЦИЯ: F&G {fng} + BTC фандинг {funding:+.4f}%/ч. "
                           f"Лучшие точки цикла для докупки HYPE/PURR — брать транш немедленно."))
        state['lt_capitulation'] = cap_now
        lines.append(f"LT-CAPIT: F&G {fng}, фандинг {funding:+.4f}%/ч "
                     f"{'— КАПИТУЛЯЦИЯ АКТИВНА' if cap_now else '(ждём F&G<15 + отриц.фандинг)'}")
    except Exception as ex:
        lines.append(f'LT-CAPIT ОШИБКА: {str(ex)[:60]}')
    return lines, alerts


def longterm_thesis_reminder(state):
    """Квартальное напоминание проверить тезис (для утренней сводки)."""
    today = dt.date.today()
    last = state.get('lt_thesis_checked')
    due = last is None or (today - dt.date.fromisoformat(last)).days >= LT_THESIS_DAYS
    if not due:
        return ''
    state['lt_thesis_checked'] = today.isoformat()
    return ("\n\n🔍 ДОЛГОСРОК — квартальная проверка тезиса Hyperliquid:\n"
            "  1) Объёмы/доля рынка Hyperliquid не падают 2+ квартала?\n"
            "  2) Нет регуляторного удара по перп-DEX?\n"
            "  3) PURR не размывает акции эмиссией ниже NAV?\n"
            "  4) Нет доминирующего конкурента с оттоком ликвидности?\n"
            "  Если все 4 чисты — просадки это уровни докупки, а не паника.")


# ===== ЛОТЕРЕЯ: событийные алерты по хвосту Hyperliquid (230+ перпов) =====
# Бэктест 08.07.2026: системный трейдинг хвоста УБЫТОЧЕН (PF net 0.52-0.94 на 2300 сделках),
# но 30д-забеги +100-400% реальны. Поэтому НЕ сигналы входа, а "посмотри руками":
# всплеск объёма >=5x + пробой 30д максимума, либо новый листинг.
# Правила билета: 1-2% капитала, плечо 1-2x, выход трейлингом по ДНЕВНЫМ барам, max 3-5 билетов.
LOTTERY_VOL_MULT = 5.0        # всплеск: объём 4ч >= 5x среднего 4ч за 7 дней
LOTTERY_MIN_OI = 500_000      # минимальный OI $, чтобы отсеять мёртвые
LOTTERY_CORE = {'BTC', 'ETH', 'SOL', 'HYPE', 'ZEC'}   # ядро не лотерея
HLP_VAULT = '0xdfc24b077bc1425ad1dea75bcb6f8158e10df303'


def hl_info(payload):
    req = urllib.request.Request('https://api.hyperliquid.xyz/info',
                                 data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req, timeout=30, context=CTX))


def scan_lottery(state):
    """Возвращает (строки, алерты). Новые листинги + объёмные всплески с пробоем."""
    lines, alerts = [], []
    try:
        meta, ctxs = hl_info({'type': 'metaAndAssetCtxs'})
        known = set(state.get('lottery_universe', []))
        current = {u['name'] for u in meta['universe'] if not u.get('isDelisted')}
        # --- новые листинги ---
        if known:
            for coin in sorted(current - known):
                alerts.append((f'LOTTO-NEW:{coin}', dt.date.today().isoformat(),
                               f"🎰 НОВЫЙ ЛИСТИНГ на Hyperliquid: {coin}. Первые дни - самые дикие забеги; "
                               f"смотреть руками, билет 1-2%, плечо 1-2x."))
                lines.append(f'LOTTO   новый листинг: {coin}')
        state['lottery_universe'] = sorted(current)
        # --- всплески оборота на хвосте: предфильтр БЕЗ запросов свечей ---
        # "горячесть" = дневной объём / OI; свечи качаем только для топ-8 горячих
        cand = []
        for u, c in zip(meta['universe'], ctxs):
            name = u['name']
            if name in LOTTERY_CORE or name not in current:
                continue
            try:
                oi = float(c['openInterest']) * float(c['markPx'])
                vol = float(c.get('dayNtlVlm', 0))
                if oi >= LOTTERY_MIN_OI and vol > 0:
                    heat = vol / oi
                    if heat >= 1.0 or vol >= 5e6:   # оборот за день >= OI - монета кипит
                        cand.append((heat, vol, name))
            except Exception:
                continue
        cand.sort(reverse=True)
        hot_checked = 0
        for heat, vol, name in cand[:8]:
            try:
                db = fetch_hl_bars(name, '1d', days=32, bar_sec=86400)
                hot_checked += 1
                if len(db) < 15:
                    continue
                hh30 = max(b[2] for b in db[:-1])
                c_last = db[-1][4]
                if c_last > hh30:
                    key = f'LOTTO-BRK:{name}'
                    if state.get(key) != db[-1][0]:
                        chg = c_last / db[-2][4] - 1
                        alerts.append((key, db[-1][0],
                                       f"🎰 ЛОТЕРЕЯ: {name} кипит (оборот {heat:.1f}x OI, ${vol/1e6:.1f}M/д) "
                                       f"и пробил 30-дневный максимум ({c_last:.4g}, {chg:+.0%} за день). "
                                       f"Проверить нарратив руками. Билет 1-2%, плечо 1-2x, трейлинг по дневкам."))
                        lines.append(f'LOTTO   {name}: оборот {heat:.1f}x OI + пробой 30д максимума')
            except Exception:
                continue
        if not any(l.startswith('LOTTO') for l in lines):
            lines.append(f'LOTTO   тихо: горячих {len(cand)} (проверено {hot_checked}), пробоев 30д нет')
    except Exception as ex:
        lines.append(f'LOTTO   ОШИБКА: {str(ex)[:60]}')
    return lines, alerts


def hlp_status_line():
    """Строка для утренней сводки: HLP월ный PnL и APR - когда снова начнёт зарабатывать."""
    try:
        d = hl_info({'type': 'vaultDetails', 'vaultAddress': HLP_VAULT})
        apr = float(d.get('apr', 0)) * 100
        month_pnl = None
        for period, pdata in d.get('portfolio', []):
            if period == 'month':
                ph = pdata.get('pnlHistory', [])
                if ph:
                    month_pnl = float(ph[-1][1])
        tvl = float(d.get('maxDistributable', 0))
        verdict = ('🟢 волт зарабатывает - окно для депозита' if (month_pnl or 0) > 0 and apr > 5
                   else '🔴 волт спит/в минусе - депозит не спешить')
        pnl_txt = f'{month_pnl/1e3:+,.0f}K' if month_pnl is not None else '?'
        return (f"\n\n🏦 HLP-волт: APR {apr:+.1f}%, PnL за месяц ${pnl_txt}, "
                f"TVL ${tvl/1e6:.0f}M. {verdict}")
    except Exception as ex:
        return f'\n\n🏦 HLP: данные недоступны ({str(ex)[:40]})'


# ===== CRASH-BOUNCE МОНИТОРИНГ (виртуальный, деньги НЕ участвуют) =====
# Бэктест 12.07.2026: лонг обвала -15%/24ч на лоукапах дал PF 1.81 (2024) и 1.65 (2025),
# но 0.86 в 2026 (66 сделок). Копим ЖИВУЮ статистику: >=20 закрытых сигналов,
# PF > 1.3 -> включаем реальные деньги (риск 0.1%, max 2 позиции); PF < 1.1 -> в архив.
CRASH_FILE = Path(__file__).with_name('crash_monitor.json')
CRASH_DROP = -0.15          # порог обвала за 24ч
CRASH_MIN_OI = 2_000_000    # минимальный OI
CRASH_HOLD_H = 48           # выход через 48 часов
CRASH_ATR_SL = 2.0          # стоп 2xATR(4h)
CRASH_COOLDOWN_H = 24       # не сигналить ту же монету 24ч после закрытия


def _crash_load():
    if CRASH_FILE.exists():
        try:
            return json.load(open(CRASH_FILE))
        except Exception:
            pass
    return {'signals': []}


def scan_crash_monitor():
    """Виртуальный трекинг crash-bounce. Возвращает (строки, алерты)."""
    lines, alerts = [], []
    mon = _crash_load()
    now = dt.datetime.now().timestamp()

    # --- 1. ведём открытые виртуальные сигналы ---
    for sig in mon['signals']:
        if sig.get('status') != 'open':
            continue
        try:
            bars = fetch_hl_bars(sig['coin'], '4h', days=4, bar_sec=14400)
            after = [b for b in bars if b[0] > sig['entry_ts']]
            r = None
            for b in after:
                if b[3] <= sig['stop']:
                    r = -1.0
                    break
            if r is None and after and now >= sig['entry_ts'] + CRASH_HOLD_H * 3600:
                r = (after[-1][4] - sig['entry']) / sig['risk']
            if r is not None:
                sig['status'] = 'closed'
                sig['r'] = round(r, 2)
                sig['closed_ts'] = now
                closed = [s['r'] for s in mon['signals'] if s.get('status') == 'closed']
                wins = [x for x in closed if x > 0.05]; losses = [x for x in closed if x < -0.05]
                pf = (sum(wins) / abs(sum(losses))) if losses else 99
                alerts.append((f"crash-close:{sig['coin']}", int(sig['entry_ts']),
                               f"🧪 CRASH-мониторинг: {sig['coin']} закрыт {r:+.2f}R (виртуально). "
                               f"Статистика: {len(closed)} сигналов, PF {pf:.2f}, сумма {sum(closed):+.1f}R"
                               + (f" — ГОТОВО К РЕШЕНИЮ (>=20 сигналов)" if len(closed) >= 20 else '')))
        except Exception:
            continue

    # --- 2. детект новых обвалов (без свечей: prevDayPx из meta) ---
    try:
        meta, ctxs = hl_info({'type': 'metaAndAssetCtxs'})
        open_coins = {s['coin'] for s in mon['signals'] if s.get('status') == 'open'}
        recent = {s['coin']: s.get('closed_ts', 0) for s in mon['signals'] if s.get('status') == 'closed'}
        new_cnt = 0
        for u, c in zip(meta['universe'], ctxs):
            name = u['name']
            if name in LOTTERY_CORE or name in open_coins or new_cnt >= 3:
                continue
            if now - recent.get(name, 0) < CRASH_COOLDOWN_H * 3600:
                continue
            try:
                px = float(c['markPx']); prev = float(c['prevDayPx'])
                oi = float(c['openInterest']) * px
                if oi < CRASH_MIN_OI or prev <= 0:
                    continue
                chg = px / prev - 1
                if chg <= CRASH_DROP:
                    bars = fetch_hl_bars(name, '4h', days=12, bar_sec=14400)
                    if len(bars) < 20:
                        continue
                    a = atr(bars)[-1]
                    risk = CRASH_ATR_SL * a
                    if risk <= 0:
                        continue
                    entry = bars[-1][4]
                    sig = {'coin': name, 'entry': entry, 'risk': risk,
                           'stop': entry - risk, 'entry_ts': bars[-1][0], 'status': 'open'}
                    mon['signals'].append(sig)
                    new_cnt += 1
                    alerts.append((f'crash-open:{name}', bars[-1][0],
                                   f"🧪 CRASH-сигнал (МОНИТОРИНГ, деньги не ставить): {name} {chg:+.0%} за 24ч. "
                                   f"Виртуальный лонг {entry:.4g}, стоп {entry - risk:.4g}, выход через 48ч. "
                                   f"Учёт ведётся автоматически."))
            except Exception:
                continue
    except Exception as ex:
        lines.append(f'CRASH   ОШИБКА детекта: {str(ex)[:60]}')

    CRASH_FILE.write_text(json.dumps(mon, indent=1))
    closed = [s['r'] for s in mon['signals'] if s.get('status') == 'closed']
    n_open = sum(1 for s in mon['signals'] if s.get('status') == 'open')
    if closed:
        wins = [x for x in closed if x > 0.05]; losses = [x for x in closed if x < -0.05]
        pf = (sum(wins) / abs(sum(losses))) if losses else 99
        lines.append(f"CRASH   мониторинг: {len(closed)} закрыто (PF {pf:.2f}, {sum(closed):+.1f}R), "
                     f"{n_open} открыто. Решение при 20 закрытых.")
    else:
        lines.append(f"CRASH   мониторинг: открытых виртуальных {n_open}, закрытых пока нет")
    return lines, alerts


# ===== SPX-MR: дневной mean-reversion по S&P 500 (добавлен 18.07.2026) =====
# Бэктест ES дневки 2020-2026, исполнение по открытиям: PF 1.56/4.20 по половинам,
# N=132, win 77%, DD -5.5R. Вход: IBS<0.2 ИЛИ RSI2<10 при закрытии выше MA200 -> лонг
# на следующем открытии. Выход: IBS>0.8 или RSI2>70 или 5 дней -> на следующем открытии.
# Внутридневные стратегии на ES не работают (7 конфигураций PF 0.92-1.04) - край только на дневках.
SPXMR_RISK_ATR = 1.5


# Модуль GOLD-D: Donchian-20 пробой + ADX>=25 + трейлинг 2.5xATR (заменил EMA-крест 01.08.2026).
# Бэктест XAU/USD 4h, 14 ЛЕТ 2013-2026 (Dukascopy тики): PF 1.40, RF 6.0, maxDD -9R, 11/14 лет+,
# подтверждён на свежих 2021/2023 вне оптимизации. Единственное семейство, выжившее все режимы.
# EMA-крест/RSI2/Supertrend на 14 годах убыточны - удалены. Риск 0.15%.
GOLDD_LOOK, GOLDD_ADX, GOLDD_TRAIL, GOLDD_STOP, GOLDD_TSTOP = 20, 25, 2.5, 2.5, 60


def _adx(bars, n=14):
    N=len(bars); tr=[0]*N; pdm=[0]*N; ndm=[0]*N
    for i in range(1,N):
        up=bars[i][2]-bars[i-1][2]; dn=bars[i-1][3]-bars[i][3]
        pdm[i]=up if up>dn and up>0 else 0; ndm[i]=dn if dn>up and dn>0 else 0
        tr[i]=max(bars[i][2]-bars[i][3], abs(bars[i][2]-bars[i-1][4]), abs(bars[i][3]-bars[i-1][4]))
    def sm(x):
        o=[None]*N; s=None
        for i in range(N): s=x[i] if s is None else s-s/n+x[i]; o[i]=s
        return o
    st,sp,sn=sm(tr),sm(pdm),sm(ndm); dx=[0]*N
    for i in range(N):
        if st[i]: pi=100*sp[i]/st[i]; ni=100*sn[i]/st[i]; dx[i]=100*abs(pi-ni)/(pi+ni) if (pi+ni) else 0
    return ema(dx,n)[-1]


def scan_gold_donch(state):
    lines, alerts = [], []
    try:
        bars = fetch_hl_bars('xyz:GOLD', '4h', days=45)
        if len(bars) < GOLDD_LOOK+30:
            return ['GOLD-D  нет данных'], []
        a = atr(bars)[-1]; adx_now = _adx(bars)
        t,o,h,l,c = bars[-1][:5]
        hh = max(b[2] for b in bars[-GOLDD_LOOK-1:-1]); ll = min(b[3] for b in bars[-GOLDD_LOOK-1:-1])
        pos = state.get('goldd')
        if pos:
            d = pos['d']
            # ПОРЯДОК КАК В БЭКТЕСТЕ: стоп проверяется уровнем ИЗ ПРОШЛОГО бара и по low/high,
            # трейлинг подтягивается только если позиция выжила (см. ветку else ниже).
            hit=(l<=pos['stop']) if d==1 else (h>=pos['stop'])
            r_now=(c-pos['entry'])/pos['risk']*d
            tstop = t-pos['entry_ts'] >= GOLDD_TSTOP*14400
            if hit or tstop:
                reason='трейлинг-стоп' if hit else 'тайм-стоп 60 баров'
                r_fin=(pos['stop']-pos['entry'])/pos['risk']*d if hit else r_now
                journal_trade('GOLD-D',{'side':'long' if d==1 else 'short','entry':pos['entry'],'entry_ts':pos['entry_ts']},r_fin,reason)
                alerts.append(('goldd:close',pos['entry_ts'],f"🔚 GOLD-D ЗАКРЫТ ({reason}): {r_fin:+.2f}R. Закрой, если ещё в рынке."))
                lines.append(f"GOLD-D закрыт ({reason}): {r_fin:+.2f}R"); state['goldd']=None
            else:
                if (d==1 and c>pos.get('best',pos['entry'])) or (d==-1 and c<pos.get('best',pos['entry'])):
                    pos['best']=c
                    ns = c - GOLDD_TRAIL*a if d==1 else c + GOLDD_TRAIL*a
                    if (d==1 and ns>pos['stop']) or (d==-1 and ns<pos['stop']):
                        pos['stop']=ns; tk='goldd:trail'
                        if state.get(tk)!=round(ns,1):
                            alerts.append((tk,round(ns,1),f"🔁 GOLD-D: передвинь стоп на {ns:.1f} (цена {c:.1f}, {(c-pos['entry'])/pos['risk']*d:+.1f}R)"))
                lines.append(f"GOLD-D в {'лонге' if d==1 else 'шорте'} {r_now:+.1f}R, стоп {pos['stop']:.1f}")
        else:
            if adx_now < GOLDD_ADX:
                lines.append(f"GOLD-D нет тренда (ADX {adx_now:.0f}<{GOLDD_ADX}), вне рынка, цена {c:.1f}")
            else:
                d = 1 if c>hh else (-1 if c<ll else 0)
                if d:
                    risk=GOLDD_STOP*a
                    state['goldd']={'d':d,'entry':c,'stop':c-d*risk,'best':c,'risk':risk,'entry_ts':t}
                    side='ЛОНГ' if d==1 else 'ШОРТ'
                    alerts.append(('goldd:entry',t,f"🥇 GOLD-D {side} (пробой 20-бар при ADX {adx_now:.0f}): вход ~{c:.1f}, стоп {c-d*risk:.1f} (трейл 2.5ATR). Выход по трейлингу/60 баров. Риск 0.15% [14-летний бэктест PF 1.40]"))
                    lines.append(f"GOLD-D >>> {side} вход ~{c:.1f} (ADX {adx_now:.0f})")
                else:
                    lines.append(f"GOLD-D ADX {adx_now:.0f}✓ но внутри канала ({ll:.0f}-{hh:.0f}), цена {c:.1f}")
    except Exception as ex:
        lines.append(f'GOLD-D  ОШИБКА: {str(ex)[:60]}')
    return lines, alerts


# ===== GOLD-D1: дневные пробойные модули (добавлены 02.08.2026) =====
# Exhaustive-поиск: 70 дневных конфигов x 14 лет -> 27 робастных (против 0 из 131 на 1h!).
# Край золота растёт с таймфреймом: 1h нет, 4h PF 1.40, 1d PF 2.5+. Out-of-sample ЛУЧШЕ in-sample.
# Три конфига с разным горизонтом пробоя (не дубли): D10 быстрый / D20 базовый / D55 медленный.
GOLD_D1 = {
    'GOLD-D20': dict(look=20, adx=20, trail=2.0, stop=2.5),  # PF 2.52, 13/14 лет, DD -2.6R (лучшая консистентность)
    'GOLD-D55': dict(look=55, adx=20, trail=2.0, stop=2.5),  # PF 2.89, 11/14 лет (лучший PF, редкие сделки)
    'GOLD-D10': dict(look=10, adx=20, trail=2.0, stop=2.5),  # PF 2.03, 12/14 лет, N=113 (больше выборка)
}


def scan_gold_daily(state):
    """Дневные пробои золота. Проверка раз в день по закрытым дневным барам."""
    lines, alerts = [], []
    try:
        bars = fetch_hl_bars('xyz:GOLD', '1d', days=650, bar_sec=86400)
        if len(bars) < 80:
            return ['GOLD-D1 нет данных'], []
        a = atr(bars)[-1]; adx_now = _adx(bars)
        t, o, h, l, c = bars[-1][:5]
        for name, cfg in GOLD_D1.items():
            key = f'gd_{name}'
            pos = state.get(key)
            if pos:
                d = pos['d']
                # ПОРЯДОК КАК В БЭКТЕСТЕ: стоп проверяется уровнем ИЗ ПРОШЛОГО бара.
                # Трейлинг подтягивается ниже, только если позиция выжила - иначе стоп
                # поднимался бы по close и сверялся с low того же бара (look-ahead).
                hit = (l <= pos['stop']) if d == 1 else (h >= pos['stop'])
                r_now = (c - pos['entry'])/pos['risk']*d
                tstop = t - pos['entry_ts'] >= 40*86400
                if hit or tstop:
                    reason = 'трейлинг-стоп' if hit else 'тайм-стоп 40 дней'
                    r_fin = (pos['stop']-pos['entry'])/pos['risk']*d if hit else r_now
                    journal_trade(name, {'side': 'long' if d == 1 else 'short',
                                         'entry': pos['entry'], 'entry_ts': pos['entry_ts']}, r_fin, reason)
                    alerts.append((f'{key}:close', pos['entry_ts'],
                        f"🔚 {name} ЗАКРЫТ ({reason}): {r_fin:+.2f}R. Закрой, если ещё в рынке."))
                    lines.append(f"{name} закрыт ({reason}): {r_fin:+.2f}R")
                    # Помним бар выхода: на нём повторный вход запрещён. Иначе модуль,
                    # переоценивая тот же последний закрытый бар через 28 минут, снова
                    # видит сигнал и открывается по той же цене с тем же entry_ts.
                    # В бэктесте после выхода всегда идёт СЛЕДУЮЩИЙ бар.
                    state[key] = None; state[f'{key}:exit_bar'] = t
                else:
                    if (d == 1 and c > pos.get('best', pos['entry'])) or (d == -1 and c < pos.get('best', pos['entry'])):
                        pos['best'] = c
                        ns = c - cfg['trail']*a if d == 1 else c + cfg['trail']*a
                        if (d == 1 and ns > pos['stop']) or (d == -1 and ns < pos['stop']):
                            pos['stop'] = ns; tk = f'{key}:trail'
                            if state.get(tk) != round(ns, 1):
                                alerts.append((tk, round(ns, 1),
                                    f"🔁 {name}: передвинь стоп на {ns:.1f} (цена {c:.1f}, {(c-pos['entry'])/pos['risk']*d:+.1f}R)"))
                    lines.append(f"{name} в {'лонге' if d==1 else 'шорте'} {r_now:+.1f}R, стоп {pos['stop']:.1f}")
            else:
                if name in DISABLED_MODULES:
                    continue   # off by audit: manage open position, take no new one
                if adx_now < cfg['adx']:
                    lines.append(f"{name} вне рынка (ADX {adx_now:.0f}<{cfg['adx']})")
                    continue
                lk = cfg['look']
                hh = max(b[2] for b in bars[-lk-1:-1]); ll = min(b[3] for b in bars[-lk-1:-1])
                d = 1 if c > hh else (-1 if c < ll else 0)
                if d and t > state.get(f'{key}:exit_bar', 0):
                    risk = cfg['stop']*a
                    state[key] = {'d': d, 'entry': c, 'stop': c-d*risk, 'best': c, 'risk': risk, 'entry_ts': t}
                    side = 'ЛОНГ' if d == 1 else 'ШОРТ'
                    alerts.append((f'{key}:entry', t,
                        f"🥇 {name} {side} (дневной пробой {lk} баров, ADX {adx_now:.0f}): вход ~{c:.1f}, "
                        f"стоп {c-d*risk:.1f}, трейлинг {cfg['trail']}xATR. Риск 0.2% [14 лет: PF 2.0-2.9]"))
                    lines.append(f"{name} >>> {side} вход ~{c:.1f}")
                else:
                    lines.append(f"{name} внутри канала ({ll:.0f}-{hh:.0f}), цена {c:.1f}")
    except Exception as ex:
        lines.append(f'GOLD-D1 ОШИБКА: {str(ex)[:60]}')
    return lines, alerts


# ===== BTC-4H: три робастные стратегии (добавлены 02.08.2026) =====
# Фреймворк btc_framework/: 14 лет Bitstamp (120898 свечей 2012-2026), 85 конфигов -> 53 робастных.
# Валидация: OOS-split 70/30, Monte Carlo 2000 сим (P(profit)=100%), sensitivity-плато, погодовая.
# Взяты ТРИ РАЗНЫХ механизма (не клоны): структура / импульс / фильтрованный пробой.
BTC4H = {
    'BTC-BOS':  dict(kind='bos',  look=20, stop=2.0, trail=3.0, tstop=60),   # PF 2.27 OOS 1.58, 14/15 лет
    'BTC-MOM':  dict(kind='mom',  look=50, stop=2.0, trail=3.0, tstop=60),   # PF 1.87 OOS 1.49, 15/15 лет
    'BTC-DONCH':dict(kind='donch',look=40, adx=25, stop=2.5, trail=3.0, tstop=60),  # PF 2.51 OOS 1.67
}


def _btc_signal(cfg, bars, adx_now):
    """Сигнал по ПОСЛЕДНЕМУ ЗАКРЫТОМУ бару. Возвращает +1/-1/0 (без look-ahead)."""
    C = [b[4] for b in bars]; H = [b[2] for b in bars]; L = [b[3] for b in bars]
    lk = cfg['look']; i = len(bars) - 1
    if i < max(lk + 2, 210):
        return 0
    e200 = ema(C, 200)[-1]
    if cfg['kind'] == 'bos':
        hi = max(H[i-lk:i-1]); lo = min(L[i-lk:i-1])
        if C[i] > hi and C[i-1] <= hi and C[i] > e200: return 1
        if C[i] < lo and C[i-1] >= lo and C[i] < e200: return -1
        return 0
    if cfg['kind'] == 'mom':
        s200 = sum(C[-200:]) / 200
        chg = C[i] / C[i-lk] - 1
        if chg > 0 and C[i] > s200: return 1
        if chg < 0 and C[i] < s200: return -1
        return 0
    if cfg['kind'] == 'donch':
        if adx_now < cfg.get('adx', 0): return 0
        if C[i] > max(H[i-lk:i]): return 1
        if C[i] < min(L[i-lk:i]): return -1
    return 0


def scan_btc_4h(state):
    """Три BTC-стратегии на 4h. Полный цикл: вход -> трейлинг -> закрытие -> журнал."""
    lines, alerts = [], []
    try:
        bars = fetch_hl_bars('BTC', '4h', days=120, bar_sec=14400)
        if len(bars) < 220:
            return ['BTC-4H  нет данных'], []
        a = atr(bars)[-1]; adx_now = _adx(bars)
        t, o, h, l, c = bars[-1][:5]
        for name, cfg in BTC4H.items():
            key = f'btc4_{name}'
            pos = state.get(key)
            if pos:
                d = pos['d']
                # ПОРЯДОК КАК В БЭКТЕСТЕ: стоп проверяется уровнем ИЗ ПРОШЛОГО бара.
                # Трейлинг подтягивается ниже, только если позиция выжила - иначе стоп
                # поднимался бы по close и сверялся с low того же бара (look-ahead).
                hit = (l <= pos['stop']) if d == 1 else (h >= pos['stop'])
                r_now = (c - pos['entry'])/pos['risk']*d
                tstop = t - pos['entry_ts'] >= cfg['tstop']*14400
                if hit or tstop:
                    reason = 'трейлинг-стоп' if hit else f"тайм-стоп {cfg['tstop']} баров"
                    r_fin = (pos['stop']-pos['entry'])/pos['risk']*d if hit else r_now
                    journal_trade(name, {'side': 'long' if d == 1 else 'short',
                                         'entry': pos['entry'], 'entry_ts': pos['entry_ts']}, r_fin, reason)
                    alerts.append((f'{key}:close', pos['entry_ts'],
                        f"🔚 {name} ЗАКРЫТ ({reason}): {r_fin:+.2f}R. Закрой, если ещё в рынке."))
                    lines.append(f"{name} закрыт ({reason}): {r_fin:+.2f}R")
                    # Помним бар выхода: на нём повторный вход запрещён. Иначе модуль,
                    # переоценивая тот же последний закрытый бар через 28 минут, снова
                    # видит сигнал и открывается по той же цене с тем же entry_ts.
                    # В бэктесте после выхода всегда идёт СЛЕДУЮЩИЙ бар.
                    state[key] = None; state[f'{key}:exit_bar'] = t
                else:
                    if (d == 1 and c > pos.get('best', pos['entry'])) or (d == -1 and c < pos.get('best', pos['entry'])):
                        pos['best'] = c
                        ns = c - cfg['trail']*a if d == 1 else c + cfg['trail']*a
                        if (d == 1 and ns > pos['stop']) or (d == -1 and ns < pos['stop']):
                            pos['stop'] = ns; tk = f'{key}:trail'
                            if state.get(tk) != round(ns, 0):
                                alerts.append((tk, round(ns, 0),
                                    f"🔁 {name}: передвинь стоп на {ns:,.0f} (цена {c:,.0f}, {(c-pos['entry'])/pos['risk']*d:+.1f}R)"))
                    lines.append(f"{name} в {'лонге' if d==1 else 'шорте'} {r_now:+.1f}R, стоп {pos['stop']:,.0f}")
            else:
                if name in DISABLED_MODULES:
                    continue   # off by audit: manage open position, take no new one
                d = _btc_signal(cfg, bars, adx_now)
                if d and t > state.get(f'{key}:exit_bar', 0):
                    risk = cfg['stop']*a
                    state[key] = {'d': d, 'entry': c, 'stop': c-d*risk, 'best': c, 'risk': risk, 'entry_ts': t}
                    side = 'ЛОНГ' if d == 1 else 'ШОРТ'
                    kindru = {'bos': 'слом структуры', 'mom': 'импульс', 'donch': 'пробой канала'}[cfg['kind']]
                    alerts.append((f'{key}:entry', t,
                        f"₿ {name} {side} ({kindru} {cfg['look']}): вход ~{c:,.0f}, стоп {c-d*risk:,.0f}, "
                        f"трейлинг {cfg['trail']}xATR. Риск 0.2% [14 лет: PF 1.9-2.5, OOS 1.5-1.7]"))
                    lines.append(f"{name} >>> {side} вход ~{c:,.0f}")
                else:
                    lines.append(f"{name} нет сигнала (цена {c:,.0f}, ADX {adx_now:.0f})")
    except Exception as ex:
        lines.append(f'BTC-4H  ОШИБКА: {str(ex)[:60]}')
    return lines, alerts


# ===== BTC-1D: три дневные стратегии (добавлены 02.08.2026) =====
# Фреймворк btc_framework/ на 14 годах (Bitstamp 2012-2026): 83 конфига -> 48 робастных.
# Все три имеют 14/14 ПРИБЫЛЬНЫХ ЛЕТ и Monte Carlo P(profit)=100%.
# Дневки мягче 4h: expectancy вдвое выше (+0.6..+0.8R), просадки вдвое меньше (-4..-8R).
BTC1D = {
    'BTCd-VOL':   dict(kind='vol',   look=40, volmult=1.5, stop=2.5, trail=3.0, tstop=60),  # PF 3.14 OOS 1.76
    'BTCd-MOM':   dict(kind='mom',   look=20,               stop=2.0, trail=3.0, tstop=60), # PF 2.70 OOS 1.44
    'BTCd-DONCH': dict(kind='donch', look=40,               stop=2.5, trail=2.5, tstop=60), # PF 2.66 OOS 1.47
}


def _btc1d_signal(cfg, bars):
    """Сигнал по последнему ЗАКРЫТОМУ дневному бару (без look-ahead)."""
    C = [b[4] for b in bars]; H = [b[2] for b in bars]; L = [b[3] for b in bars]
    V = [b[5] if len(b) > 5 else 0 for b in bars]
    lk = cfg['look']; i = len(bars) - 1
    if i < max(lk + 2, 205):
        return 0
    if cfg['kind'] == 'vol':
        vs = sum(V[i-20:i]) / 20 if V[i-20] else 0
        if vs and V[i] < cfg['volmult'] * vs: return 0
        if C[i] > max(H[i-lk:i]): return 1
        if C[i] < min(L[i-lk:i]): return -1
        return 0
    if cfg['kind'] == 'mom':
        s200 = sum(C[-200:]) / 200
        chg = C[i] / C[i-lk] - 1
        if chg > 0 and C[i] > s200: return 1
        if chg < 0 and C[i] < s200: return -1
        return 0
    if cfg['kind'] == 'donch':
        if C[i] > max(H[i-lk:i]): return 1
        if C[i] < min(L[i-lk:i]): return -1
    return 0


def scan_btc_daily(state):
    """Три дневные BTC-стратегии. Проверка раз в день, ~5-15 сделок в год."""
    lines, alerts = [], []
    try:
        bars = fetch_hl_bars('BTC', '1d', days=650, bar_sec=86400)
        if len(bars) < 210:
            return ['BTC-1D  нет данных'], []
        a = atr(bars)[-1]
        t, o, h, l, c = bars[-1][:5]
        for name, cfg in BTC1D.items():
            key = f'btc1d_{name}'
            pos = state.get(key)
            if pos:
                d = pos['d']
                # ПОРЯДОК КАК В БЭКТЕСТЕ: стоп проверяется уровнем ИЗ ПРОШЛОГО бара.
                # Трейлинг подтягивается ниже, только если позиция выжила - иначе стоп
                # поднимался бы по close и сверялся с low того же бара (look-ahead).
                hit = (l <= pos['stop']) if d == 1 else (h >= pos['stop'])
                r_now = (c - pos['entry'])/pos['risk']*d
                tstop = t - pos['entry_ts'] >= cfg['tstop']*86400
                if hit or tstop:
                    reason = 'трейлинг-стоп' if hit else f"тайм-стоп {cfg['tstop']} дней"
                    r_fin = (pos['stop']-pos['entry'])/pos['risk']*d if hit else r_now
                    journal_trade(name, {'side': 'long' if d == 1 else 'short',
                                         'entry': pos['entry'], 'entry_ts': pos['entry_ts']}, r_fin, reason)
                    alerts.append((f'{key}:close', pos['entry_ts'],
                        f"🔚 {name} ЗАКРЫТ ({reason}): {r_fin:+.2f}R. Закрой, если ещё в рынке."))
                    lines.append(f"{name} закрыт ({reason}): {r_fin:+.2f}R")
                    # Помним бар выхода: на нём повторный вход запрещён. Иначе модуль,
                    # переоценивая тот же последний закрытый бар через 28 минут, снова
                    # видит сигнал и открывается по той же цене с тем же entry_ts.
                    # В бэктесте после выхода всегда идёт СЛЕДУЮЩИЙ бар.
                    state[key] = None; state[f'{key}:exit_bar'] = t
                else:
                    if (d == 1 and c > pos.get('best', pos['entry'])) or (d == -1 and c < pos.get('best', pos['entry'])):
                        pos['best'] = c
                        ns = c - cfg['trail']*a if d == 1 else c + cfg['trail']*a
                        if (d == 1 and ns > pos['stop']) or (d == -1 and ns < pos['stop']):
                            pos['stop'] = ns; tk = f'{key}:trail'
                            if state.get(tk) != round(ns, 0):
                                alerts.append((tk, round(ns, 0),
                                    f"🔁 {name}: передвинь стоп на {ns:,.0f} (цена {c:,.0f}, {(c-pos['entry'])/pos['risk']*d:+.1f}R)"))
                    lines.append(f"{name} в {'лонге' if d==1 else 'шорте'} {r_now:+.1f}R, стоп {pos['stop']:,.0f}")
            else:
                if name in DISABLED_MODULES:
                    continue   # off by audit: manage open position, take no new one
                d = _btc1d_signal(cfg, bars)
                if d and t > state.get(f'{key}:exit_bar', 0):
                    risk = cfg['stop']*a
                    state[key] = {'d': d, 'entry': c, 'stop': c-d*risk, 'best': c, 'risk': risk, 'entry_ts': t}
                    side = 'ЛОНГ' if d == 1 else 'ШОРТ'
                    kindru = {'vol': f"пробой {cfg['look']}д + объём", 'mom': f"импульс {cfg['look']}д",
                              'donch': f"пробой канала {cfg['look']}д"}[cfg['kind']]
                    alerts.append((f'{key}:entry', t,
                        f"₿📅 {name} {side} ({kindru}): вход ~{c:,.0f}, стоп {c-d*risk:,.0f}, "
                        f"трейлинг {cfg['trail']}xATR. Риск 0.2% [14 лет: 14/14 прибыльных, MC 100%]"))
                    lines.append(f"{name} >>> {side} вход ~{c:,.0f}")
                else:
                    lines.append(f"{name} нет сигнала (цена {c:,.0f})")
    except Exception as ex:
        lines.append(f'BTC-1D  ОШИБКА: {str(ex)[:60]}')
    return lines, alerts


# ===== ETH-4H: три валидированные стратегии (добавлены 02.08.2026) =====
# Фреймворк btc_framework/: ETH 8.6 лет (Bitstamp 2017-2026), 85 конфигов -> 49 робастных.
# Все три: Monte Carlo P(profit)=100%, плато по параметрам, 8-9/9 прибыльных лет.
# Дополняют (не заменяют) существующий модуль пробоя 48ч из CRYPTO_BREAKOUT.
ETH4H = {
    'ETH-VOL':   dict(kind='vol',   look=40, volmult=1.5, stop=2.5, trail=3.0, tstop=60),  # PF 1.82 OOS 1.50, 9/9 лет
    'ETH-MOM':   dict(kind='mom',   look=50,               stop=2.0, trail=3.0, tstop=60), # PF 1.55 OOS 1.41, 9/9 лет
    'ETH-DONCH': dict(kind='donch', look=40,               stop=2.5, trail=2.5, tstop=60), # PF 1.68 OOS 1.67, 8/9 лет
}


def scan_eth_4h(state):
    """Три ETH-стратегии на 4h. Полный цикл: вход -> трейлинг -> закрытие -> журнал."""
    lines, alerts = [], []
    try:
        bars = fetch_hl_bars('ETH', '4h', days=120, bar_sec=14400)
        if len(bars) < 220:
            return ['ETH-4H  нет данных'], []
        a = atr(bars)[-1]
        t, o, h, l, c = bars[-1][:5]
        C = [b[4] for b in bars]; H = [b[2] for b in bars]; L = [b[3] for b in bars]
        V = [b[5] if len(b) > 5 else 0 for b in bars]
        i = len(bars) - 1
        for name, cfg in ETH4H.items():
            key = f'eth4_{name}'
            pos = state.get(key)
            if pos:
                d = pos['d']
                # ПОРЯДОК КАК В БЭКТЕСТЕ: стоп проверяется уровнем ИЗ ПРОШЛОГО бара.
                # Трейлинг подтягивается ниже, только если позиция выжила - иначе стоп
                # поднимался бы по close и сверялся с low того же бара (look-ahead).
                hit = (l <= pos['stop']) if d == 1 else (h >= pos['stop'])
                r_now = (c - pos['entry'])/pos['risk']*d
                tstop = t - pos['entry_ts'] >= cfg['tstop']*14400
                if hit or tstop:
                    reason = 'трейлинг-стоп' if hit else f"тайм-стоп {cfg['tstop']} баров"
                    r_fin = (pos['stop']-pos['entry'])/pos['risk']*d if hit else r_now
                    journal_trade(name, {'side': 'long' if d == 1 else 'short',
                                         'entry': pos['entry'], 'entry_ts': pos['entry_ts']}, r_fin, reason)
                    alerts.append((f'{key}:close', pos['entry_ts'],
                        f"🔚 {name} ЗАКРЫТ ({reason}): {r_fin:+.2f}R. Закрой, если ещё в рынке."))
                    lines.append(f"{name} закрыт ({reason}): {r_fin:+.2f}R")
                    # Помним бар выхода: на нём повторный вход запрещён. Иначе модуль,
                    # переоценивая тот же последний закрытый бар через 28 минут, снова
                    # видит сигнал и открывается по той же цене с тем же entry_ts.
                    # В бэктесте после выхода всегда идёт СЛЕДУЮЩИЙ бар.
                    state[key] = None; state[f'{key}:exit_bar'] = t
                else:
                    if (d == 1 and c > pos.get('best', pos['entry'])) or (d == -1 and c < pos.get('best', pos['entry'])):
                        pos['best'] = c
                        ns = c - cfg['trail']*a if d == 1 else c + cfg['trail']*a
                        if (d == 1 and ns > pos['stop']) or (d == -1 and ns < pos['stop']):
                            pos['stop'] = ns; tk = f'{key}:trail'
                            if state.get(tk) != round(ns, 1):
                                alerts.append((tk, round(ns, 1),
                                    f"🔁 {name}: передвинь стоп на {ns:,.1f} (цена {c:,.1f}, {(c-pos['entry'])/pos['risk']*d:+.1f}R)"))
                    lines.append(f"{name} в {'лонге' if d==1 else 'шорте'} {r_now:+.1f}R, стоп {pos['stop']:,.1f}")
            else:
                if name in DISABLED_MODULES:
                    continue   # off by audit: manage open position, take no new one
                lk = cfg['look']; d = 0
                if i >= max(lk + 2, 205):
                    if cfg['kind'] == 'vol':
                        vs = sum(V[i-20:i]) / 20 if V[i-20] else 0
                        if not vs or V[i] >= cfg['volmult'] * vs:
                            if C[i] > max(H[i-lk:i]): d = 1
                            elif C[i] < min(L[i-lk:i]): d = -1
                    elif cfg['kind'] == 'mom':
                        s200 = sum(C[-200:]) / 200
                        chg = C[i] / C[i-lk] - 1
                        if chg > 0 and C[i] > s200: d = 1
                        elif chg < 0 and C[i] < s200: d = -1
                    else:
                        if C[i] > max(H[i-lk:i]): d = 1
                        elif C[i] < min(L[i-lk:i]): d = -1
                if d and t > state.get(f'{key}:exit_bar', 0):
                    risk = cfg['stop']*a
                    state[key] = {'d': d, 'entry': c, 'stop': c-d*risk, 'best': c, 'risk': risk, 'entry_ts': t}
                    side = 'ЛОНГ' if d == 1 else 'ШОРТ'
                    kindru = {'vol': f'пробой {lk} + объём', 'mom': f'импульс {lk}', 'donch': f'пробой канала {lk}'}[cfg['kind']]
                    alerts.append((f'{key}:entry', t,
                        f"Ξ {name} {side} ({kindru}): вход ~{c:,.1f}, стоп {c-d*risk:,.1f}, "
                        f"трейлинг {cfg['trail']}xATR. Риск 0.2% [8.6 лет: PF 1.6-1.8, MC 100%]"))
                    lines.append(f"{name} >>> {side} вход ~{c:,.1f}")
                else:
                    lines.append(f"{name} нет сигнала (цена {c:,.1f})")
    except Exception as ex:
        lines.append(f'ETH-4H  ОШИБКА: {str(ex)[:60]}')
    return lines, alerts


# ===== SPX-MR2: три mean-reversion стратегии S&P500 (добавлены 03.08.2026) =====
# Поиск на 56 ГОДАХ (1970-2026, 14266 дневных баров): 149 конфигов -> 22 робастных.
# ВАЖНО: все трендследящие на индексе провалились (0 из 83) - работает только возврат к среднему.
# Взяты три РАЗНЫХ триггера: осциллятор / глубина просадки / календарь.
SPX_MR2 = {
    'SPX-RSI5':  dict(kind='rsi',  th=5,   rr=2.0, stop=2.0, tstop=16),  # PF 2.03 OOS 2.28, 6/6 десятилетий
    'SPX-DIP5':  dict(kind='dip',  pct=0.05, look=20, rr=2.0, stop=2.0, tstop=15),  # PF 1.94 OOS 1.94, 5/6
    'SPX-TOM':   dict(kind='tom',  rr=None, stop=2.0, tstop=5),          # PF 1.33 OOS 1.23, 6/6, N=669
}

def scan_spx_mr2(state):
    """Три MR-стратегии S&P500 на дневках. ТОЛЬКО ЛОНГИ (шорты на индексе не работают)."""
    lines, alerts = [], []
    try:
        bars = fetch_bars('^GSPC', days=700, interval='1d', bar_sec=86400)
        if len(bars) < 220:
            return ['SPX-MR2 нет данных'], []
        C = [b[4] for b in bars]; H = [b[2] for b in bars]; L = [b[3] for b in bars]
        a = atr(bars)[-1]; t, o, h, l, c = bars[-1][:5]
        i = len(bars) - 1
        s200 = sum(C[-200:]) / 200
        e200 = ema(C, 200)[-1]
        r2 = rsi2(C)[-1]
        import datetime as _dt
        d_now = _dt.date.fromtimestamp(t)
        for name, cfg in SPX_MR2.items():
            key = f'spx2_{name}'
            pos = state.get(key)
            if pos:
                r_now = (c - pos['entry']) / pos['risk']
                hit = l <= pos['stop']
                tp_hit = cfg['rr'] and h >= pos['entry'] + cfg['rr'] * pos['risk']
                tstop = (t - pos['entry_ts']) >= cfg['tstop'] * 86400
                if hit or tp_hit or tstop:
                    reason = 'стоп' if hit else ('тейк ' + str(cfg['rr']) + 'R' if tp_hit else f"тайм-стоп {cfg['tstop']}д")
                    r_fin = -1.0 if hit else (cfg['rr'] if tp_hit else r_now)
                    journal_trade(name, {'side': 'long', 'entry': pos['entry'], 'entry_ts': pos['entry_ts']}, r_fin, reason)
                    alerts.append((f'{key}:close', pos['entry_ts'],
                        f"🔚 {name} ЗАКРЫТ ({reason}): {r_fin:+.2f}R. Закрой лонг, если ещё в рынке."))
                    lines.append(f"{name} закрыт ({reason}): {r_fin:+.2f}R")
                    # Помним бар выхода: на нём повторный вход запрещён. Иначе модуль,
                    # переоценивая тот же последний закрытый бар через 28 минут, снова
                    # видит сигнал и открывается по той же цене с тем же entry_ts.
                    # В бэктесте после выхода всегда идёт СЛЕДУЮЩИЙ бар.
                    state[key] = None; state[f'{key}:exit_bar'] = t
                else:
                    lines.append(f"{name} в лонге {r_now:+.1f}R, стоп {pos['stop']:,.0f}")
            else:
                if name in DISABLED_MODULES:
                    continue   # off by audit: manage open position, take no new one
                sig = 0
                if cfg['kind'] == 'rsi':
                    if r2 < cfg['th'] and c > e200: sig = 1
                elif cfg['kind'] == 'dip':
                    hh = max(H[i-cfg['look']:i])
                    if c > s200 and c < hh * (1 - cfg['pct']): sig = 1
                else:  # turn-of-month: последний торговый день месяца
                    nxt = d_now + _dt.timedelta(days=1)
                    while nxt.weekday() >= 5: nxt += _dt.timedelta(days=1)
                    if nxt.month != d_now.month: sig = 1
                if sig and t > state.get(f'{key}:exit_bar', 0):
                    risk = cfg['stop'] * a
                    state[key] = {'entry': c, 'stop': c - risk, 'risk': risk, 'entry_ts': t}
                    kindru = {'rsi': f"RSI2<{cfg.get('th')} выше EMA200",
                              'dip': f"просадка {cfg.get('pct',0):.0%} от 20-дн максимума",
                              'tom': 'поворот месяца'}[cfg['kind']]
                    tp_txt = f", тейк {c + cfg['rr']*risk:,.0f} ({cfg['rr']}R)" if cfg['rr'] else ''
                    alerts.append((f'{key}:entry', t,
                        f"📈 {name} ЛОНГ ({kindru}): вход ~{c:,.0f}, стоп {c-risk:,.0f}{tp_txt}. "
                        f"Риск 0.2% [56 лет: PF {1.33 if cfg['kind']=='tom' else 2.0:.1f}, 6/6 десятилетий]"))
                    lines.append(f"{name} >>> ЛОНГ вход ~{c:,.0f}")
                else:
                    lines.append(f"{name} нет сигнала (RSI2 {r2:.0f}, цена {c:,.0f})")
    except Exception as ex:
        lines.append(f'SPX-MR2 ОШИБКА: {str(ex)[:60]}')
    return lines, alerts


def scan_spxmr(state):
    """Состояния: нет -> pending (сигнал, ждём открытия) -> open -> closing -> журнал."""
    lines, alerts = [], []
    try:
        bars = fetch_bars('ES=F', days=420, interval='1d', bar_sec=86400)
        if len(bars) < 220:
            return ['SPX-MR  нет данных'], []
        closes = [b[4] for b in bars]
        ma200 = sum(closes[-200:]) / 200
        r2 = rsi2(closes[-30:])[-1]
        a14 = atr(bars)[-1]
        t, o, h, l, c = bars[-1][:5]
        ibs = (c - l) / (h - l) if h > l else 0.5
        basis = 0.0
        try:
            spx = fetch_bars('^GSPC', days=7, interval='1d', bar_sec=86400)
            if spx:
                basis = c - spx[-1][4]
        except Exception:
            pass
        pos = state.get('spxmr')
        if pos and pos.get('status') == 'pending':
            if t > pos['signal_bar']:
                pos.update(status='open', entry=o, entry_bar=t, days=0)
                lines.append(f"SPX-MR  позиция открыта по ~{o - basis:.0f} (открытие сессии)")
            else:
                lines.append('SPX-MR  ждём открытия сессии для входа')
        elif pos and pos.get('status') == 'open':
            if t > pos['entry_bar']:
                pos['days'] = pos.get('days', 0) + 1
                pos['entry_bar'] = t
            r_now = (c - pos['entry']) / pos['risk']
            if ibs > 0.8 or r2 > 70 or pos['days'] >= 5:
                reason = 'IBS>0.8' if ibs > 0.8 else ('RSI2>70' if r2 > 70 else '5 дней')
                pos.update(status='closing', exit_signal_bar=t)
                alerts.append(('SPXMR:exit', t,
                               f"📉 SP500-MR: сигнал выхода ({reason}) — закрыть лонг на СЛЕДУЮЩЕМ открытии "
                               f"(сейчас {r_now:+.1f}R)"))
                lines.append(f"SPX-MR  выход по {reason}, закрытие на следующем открытии ({r_now:+.1f}R)")
            else:
                lines.append(f"SPX-MR  в лонге, {r_now:+.1f}R, день {pos['days']}/5, IBS {ibs:.2f}, RSI2 {r2:.0f}")
        elif pos and pos.get('status') == 'closing':
            if t > pos['exit_signal_bar']:
                r_fin = (o - pos['entry']) / pos['risk']
                journal_trade('SP500', {'side': 'long', 'entry': pos['entry'],
                                        'entry_ts': pos.get('entry_ts', t)}, r_fin, 'spxmr')
                alerts.append(('SPXMR:done', t,
                               f"📊 SP500-MR закрыта: {r_fin:+.2f}R (записано в журнал)"))
                state['spxmr'] = None
                lines.append(f"SPX-MR  сделка закрыта {r_fin:+.2f}R")
            else:
                lines.append('SPX-MR  закрытие на ближайшем открытии')
        else:
            if (ibs < 0.2 or r2 < 10) and c > ma200:
                key = 'SPXMR:ЛОНГ'
                if state.get(key) != t:
                    trigger = 'IBS<0.2' if ibs < 0.2 else 'RSI2<10'
                    risk = SPXMR_RISK_ATR * a14
                    state['spxmr'] = {'status': 'pending', 'signal_bar': t, 'risk': risk,
                                      'entry_ts': dt.datetime.now().timestamp()}
                    alerts.append((key, t,
                                   f"📈 SP500-MR ЛОНГ ({trigger}, выше MA200): купить на СЛЕДУЮЩЕМ открытии "
                                   f"(~{c - basis:.0f} в ценах SP500). Ориентир риска {risk:.0f} п. ES "
                                   f"(1.5xATR). Выход по сигналу, обычно 1-3 дня. Риск 0.2-0.25%"))
                    lines.append(f"SPX-MR  >>> ЛОНГ на следующем открытии ({trigger})")
            else:
                lines.append(f"SPX-MR  нет сигнала: IBS {ibs:.2f} (<0.2), RSI2 {r2:.0f} (<10), "
                             f"{'выше' if c > ma200 else 'НИЖЕ'} MA200")
    except Exception as ex:
        lines.append(f'SPX-MR  ОШИБКА: {str(ex)[:60]}')
    return lines, alerts


def scan_purr():
    bars = fetch_bars('PURR', days=10, interval='1d', bar_sec=86400)
    if len(bars) < 3:
        return {'name': 'PURR', 'status': 'нет данных'}
    t = bars[-1][0]
    c_prev, c = bars[-2][4], bars[-1][4]
    hype_px = None
    try:
        hype_px = fetch_hype_1h(days=3)[-1][4]
    except Exception:
        pass
    out = {'name': 'PURR', 'price': c}
    if hype_px:
        nav = PURR_HYPE_HELD * hype_px + PURR_CASH
        mnav = (c * PURR_SHARES) / nav
        out['mnav'] = mnav
        prev_mnav = (c_prev * PURR_SHARES) / nav
        if prev_mnav < PURR_MNAV_EXIT <= mnav:
            out.update(status='СИГНАЛ', side='РОТАЦИЯ',
                       meaning=f'mNAV {mnav:.2f} - дисконт схлопнулся, апсайд к HYPE исчерпан, думать о фиксации',
                       bar_ts=t)
            return out
    if c_prev >= PURR_BUY_LEVEL > c:
        out.update(status='СИГНАЛ', side='ЗОНА ПОКУПКИ',
                   meaning=f'цена {c:.2f} вошла в зону второй лимитки 6.5-7.0', bar_ts=t)
        return out
    mnav_txt = f', mNAV {out["mnav"]:.2f} (дисконт {(1-out["mnav"])*100:.0f}%)' if 'mnav' in out else ''
    out['status'] = f'наблюдение: {c:.2f}{mnav_txt}, лимитка 7.0, ротация при mNAV 1.0'
    return out


def sentiment_block():
    """Сантимент-блок для утренней сводки: крипта + акции + ставки. Каждый пункт опционален."""
    lines = ['\n\n🌡 Сантимент:']

    def rsi14_last(closes):
        au = ad = None
        for i in range(1, len(closes)):
            ch = closes[i] - closes[i-1]
            u, d = max(ch, 0), max(-ch, 0)
            au = u if au is None else (au*13 + u)/14
            ad = d if ad is None else (ad*13 + d)/14
        return 100.0 if not ad else 100 - 100/(1 + au/ad)

    try:  # Crypto Fear & Greed
        req = urllib.request.Request('https://api.alternative.me/fng/', headers=UA)
        v = json.load(urllib.request.urlopen(req, timeout=15, context=CTX))['data'][0]
        ru = {'Extreme Fear': 'экстремальный страх', 'Fear': 'страх', 'Neutral': 'нейтрально',
              'Greed': 'жадность', 'Extreme Greed': 'экстремальная жадность'}
        lines.append(f"• Крипто Fear&Greed: {v['value']}/100 — {ru.get(v['value_classification'], v['value_classification'])}")
    except Exception:
        pass
    try:  # BTC: 24h + funding с Hyperliquid
        bars = fetch_hl_bars('BTC', '1h', days=3)
        chg = bars[-1][4]/bars[-25][4] - 1
        body = json.dumps({'type': 'metaAndAssetCtxs'}).encode()
        req = urllib.request.Request('https://api.hyperliquid.xyz/info', data=body,
                                     headers={'Content-Type': 'application/json'})
        meta, ctxs = json.load(urllib.request.urlopen(req, timeout=15, context=CTX))
        i = [u['name'] for u in meta['universe']].index('BTC')
        f = float(ctxs[i]['funding']) * 100
        f_txt = 'лонги платят шортам' if f > 0 else 'шорты платят лонгам'
        lines.append(f'• BTC: {bars[-1][4]:,.0f} ({chg:+.1%} за 24ч), фандинг {f:+.4f}%/ч ({f_txt})')
    except Exception:
        pass
    try:  # S&P 500: VIX + RSI + от максимума
        vix = fetch_bars('^VIX', days=10, interval='1d', bar_sec=86400)[-1][4]
        v_txt = ('самоуспокоенность' if vix < 15 else 'спокойно' if vix < 20
                 else 'нервозность' if vix < 30 else 'ПАНИКА')
        spx = fetch_bars('^GSPC', days=380, interval='1d', bar_sec=86400)
        closes = [b[4] for b in spx]
        rsi = rsi14_last(closes[-60:])
        r_txt = 'перекуплен' if rsi > 70 else 'перепродан' if rsi < 30 else 'нейтрален'
        hi52 = max(b[2] for b in spx[-252:])
        lines.append(f'• S&P500: {closes[-1]:,.0f} ({(closes[-1]/hi52-1)*100:+.1f}% от 52н максимума), '
                     f'RSI(14) {rsi:.0f} — {r_txt}, VIX {vix:.1f} — {v_txt}')
    except Exception:
        pass
    try:  # доллар и ставки
        dxy = fetch_bars('DX-Y.NYB', days=10, interval='1d', bar_sec=86400)[-1][4]
        tnx = fetch_bars('^TNX', days=10, interval='1d', bar_sec=86400)[-1][4]
        lines.append(f'• DXY {dxy:.1f}, US 10Y {tnx:.2f}%')
    except Exception:
        pass
    return '\n'.join(lines) if len(lines) > 1 else ''


SENTI_HISTORY = Path(__file__).with_name('sentiment_history.json')


def collect_sentiment_metrics():
    """Числовые метрики сантимента для истории и суждений. Всё опционально."""
    m = {}
    try:
        req = urllib.request.Request('https://api.alternative.me/fng/', headers=UA)
        m['fng'] = int(json.load(urllib.request.urlopen(req, timeout=15, context=CTX))['data'][0]['value'])
    except Exception:
        pass
    try:
        bars = fetch_hl_bars('BTC', '1h', days=3)
        m['btc'] = bars[-1][4]
        m['btc_chg'] = bars[-1][4]/bars[-25][4] - 1
        body = json.dumps({'type': 'metaAndAssetCtxs'}).encode()
        req = urllib.request.Request('https://api.hyperliquid.xyz/info', data=body,
                                     headers={'Content-Type': 'application/json'})
        meta, ctxs = json.load(urllib.request.urlopen(req, timeout=15, context=CTX))
        i = [u['name'] for u in meta['universe']].index('BTC')
        m['funding'] = float(ctxs[i]['funding']) * 100
    except Exception:
        pass
    try:
        m['vix'] = fetch_bars('^VIX', days=10, interval='1d', bar_sec=86400)[-1][4]
        spx = fetch_bars('^GSPC', days=380, interval='1d', bar_sec=86400)
        closes = [b[4] for b in spx]
        au = ad = None
        for i in range(1, len(closes[-60:])):
            ch = closes[-60:][i] - closes[-60:][i-1]
            u, d = max(ch, 0), max(-ch, 0)
            au = u if au is None else (au*13+u)/14
            ad = d if ad is None else (ad*13+d)/14
        m['spx'] = closes[-1]
        m['spx_rsi'] = 100.0 if not ad else 100 - 100/(1+au/ad)
        m['spx_from_hi'] = closes[-1]/max(b[2] for b in spx[-252:]) - 1
    except Exception:
        pass
    try:
        m['dxy'] = fetch_bars('DX-Y.NYB', days=10, interval='1d', bar_sec=86400)[-1][4]
        m['tnx'] = fetch_bars('^TNX', days=10, interval='1d', bar_sec=86400)[-1][4]
    except Exception:
        pass
    return m


def judgment_block(m):
    """Суждение по правилам: динамика метрик + вывод, куда смотрит рынок.
    Это эвристики, не аналитик - глубокий разбор спрашивать у Claude."""
    hist = {}
    if SENTI_HISTORY.exists():
        try:
            hist = json.load(open(SENTI_HISTORY))
        except Exception:
            hist = {}
    today = dt.date.today().isoformat()
    prev = None
    for d0 in sorted(hist, reverse=True):
        if d0 < today and isinstance(hist[d0], dict):
            prev = hist[d0]
            break
    hist[today] = m
    hist = {k: hist[k] for k in sorted(hist)[-30:]}   # храним месяц
    SENTI_HISTORY.write_text(json.dumps(hist))

    obs, score = [], 0   # score: + = risk-on, - = risk-off
    fng = m.get('fng')
    if fng is not None:
        d_txt = ''
        if prev and prev.get('fng') is not None:
            df = fng - prev['fng']
            d_txt = f' ({df:+d} за день)'
            if df <= -5: obs.append(f'страх в крипте углубляется{d_txt}'); score -= 1
            elif df >= 5 and fng < 35: obs.append(f'страх отпускает{d_txt} - разворотный намёк'); score += 1
        if fng <= 24:
            obs.append(f'F&G {fng} - зона капитуляции: исторически ближе к дну, чем к вершине; свежие шорты не наращивать')
        elif fng >= 75:
            obs.append(f'F&G {fng} - жадность: не догонять лонги'); score -= 1
    if m.get('funding') is not None and m.get('btc_chg') is not None:
        f, chg = m['funding'], m['btc_chg']
        if chg < -0.005 and f > 0:
            obs.append('BTC падает, а лонги всё платят - капитуляции не было, вниз ещё есть топливо'); score -= 1
        elif chg < 0 and f < 0:
            obs.append('шорты BTC переполнены (отриц. фандинг) - топливо для сквиза вверх'); score += 1
        elif chg > 0.01 and f > 0.004:
            obs.append('рост BTC на перегретом фандинге - хрупкий'); score -= 1
    vix = m.get('vix')
    if vix is not None:
        if prev and prev.get('vix') and vix - prev['vix'] > 2:
            obs.append(f'VIX прыгнул {prev["vix"]:.0f} -> {vix:.0f} - институционалы страхуются'); score -= 2
        elif vix < 15 and (m.get('spx_from_hi') or 0) > -0.03:
            obs.append('VIX <15 у максимумов - самоуспокоенность, страховка дешёвая (пут-хедж почти бесплатен)')
    rsi = m.get('spx_rsi')
    if rsi is not None:
        if rsi > 70: obs.append(f'S&P перекуплен (RSI {rsi:.0f}) - откат зреет'); score -= 1
        elif rsi < 30: obs.append(f'S&P перепродан (RSI {rsi:.0f}) - отскок зреет'); score += 1
    if prev and m.get('dxy') and prev.get('dxy') and m.get('tnx') and prev.get('tnx'):
        d_up, t_up = m['dxy'] > prev['dxy'], m['tnx'] > prev['tnx']
        if d_up and t_up:
            obs.append('доллар и доходности растут вместе - встречный ветер золоту/серебру/крипте'); score -= 1
        elif not d_up and not t_up:
            obs.append('доллар и доходности снижаются - попутный ветер металлам и крипте'); score += 1

    if not obs:
        return ''
    verdict = ('рынок смотрит ВНИЗ (risk-off): приоритет шорт-сетапам, лонги полразмера' if score <= -2 else
               'рынок смотрит ВВЕРХ (risk-on): приоритет лонг-сетапам' if score >= 2 else
               'рынок в нерешительности: без приоритета, торговать только чистые сетапы')
    out = ['\n\n🧭 Суждение (эвристики по динамике):']
    out += [f'• {o}' for o in obs[:5]]
    out.append(f'=> {verdict}')
    if not prev:
        out.append('(первая запись истории - динамика день-к-дню появится завтра)')
    return '\n'.join(out)


def spacex_events_block(horizon_days=45):
    today = dt.date.today()
    lines = []
    for ds, label in SPCX_EVENTS:
        d0 = dt.date.fromisoformat(ds)
        left = (d0 - today).days
        if 0 <= left <= horizon_days:
            lines.append(f'  - через {left} дн ({d0:%d.%m}): {label}')
    return ('\n\n🚀 SPACEX - календарь шорт-плана:\n' + '\n'.join(lines)) if lines else ''


def scan_spacex():
    bars = fetch_1h(SPCX_SYMBOL, days=10)
    if len(bars) < 10:
        return {'name': 'SPCX', 'status': 'нет данных'}
    t = bars[-1][0]
    c_prev, c = bars[-2][4], bars[-1][4]
    out = {'name': 'SPCX', 'price': c}
    for level, direction, meaning in SPCX_LEVELS:
        crossed = (c_prev >= level > c) if direction == 'down' else (c_prev <= level < c)
        if crossed:
            out.update(status='УРОВЕНЬ ПРОБИТ', level=level, meaning=meaning, bar_ts=t)
            return out
    dists = ', '.join(f'{lv:g} ({(lv/c-1)*100:+.1f}%)' for lv, _, _ in SPCX_LEVELS)
    out['status'] = f'наблюдение: уровни {dists}'
    return out


def fetch_hype_1h(days=15):
    return fetch_hl_bars('HYPE', '1h', days, 3600)


def scan_breakout(coin):
    bars = fetch_hl_bars(coin, '1h', days=15)
    if len(bars) < HYPE_LOOKBACK + 20:
        return {'name': coin, 'status': 'нет данных'}
    a = atr(bars)[-1]
    t, o, h, l, c = bars[-1][:5]
    hh = max(b[2] for b in bars[-HYPE_LOOKBACK-1:-1])
    ll = min(b[3] for b in bars[-HYPE_LOOKBACK-1:-1])
    out = {'name': coin, 'price': c}
    trail_txt = f'трейлинг {HYPE_ATR_TRAIL}xATR за ценой, тайм-стоп {HYPE_TIME_STOP_H}ч'
    if c > hh:
        out.update(status='СЕТАП АКТИВЕН', side='ЛОНГ', entry=c, sl=c - HYPE_ATR_TRAIL * a,
                   tp=None, exit_rule=trail_txt, bar_ts=t)
    elif c < ll:
        out.update(status='СЕТАП АКТИВЕН', side='ШОРТ', entry=c, sl=c + HYPE_ATR_TRAIL * a,
                   tp=None, exit_rule=trail_txt, bar_ts=t)
    else:
        out['status'] = (f'внутри канала: пробой вверх > {hh:.2f} (+{(hh/c-1)*100:.1f}%), '
                         f'вниз < {ll:.2f} ({(ll/c-1)*100:.1f}%)')
    return out


# Активы для вечернего отчёта (что торгуем по TRADING_STRATEGY.md)
RECAP_ASSETS = {'BTC': 'BTC', 'ETH': 'ETH', 'SOL': 'SOL', 'GOLD': 'xyz:GOLD', 'SILVER': 'xyz:SILVER', 'NASDAQ': 'NQ=F', 'SPACEX': 'SPCX'}
CT = None  # ленивая инициализация ZoneInfo


def _ct():
    global CT
    if CT is None:
        from zoneinfo import ZoneInfo
        CT = ZoneInfo('America/Chicago')
    return CT


def fetch_calendar():
    """События ForexFactory на сегодня (CT): USD, импакт High/Medium."""
    url = 'https://nfs.faireconomy.media/ff_calendar_thisweek.json'
    req = urllib.request.Request(url, headers=UA)
    events = json.load(urllib.request.urlopen(req, timeout=20, context=CTX))
    today = dt.datetime.now(_ct()).date()
    out = []
    for e in events:
        if e.get('country') != 'USD' or e.get('impact') not in ('High', 'Medium'):
            continue
        try:
            when = dt.datetime.fromisoformat(e['date']).astimezone(_ct())
        except ValueError:
            continue
        if when.date() != today:
            continue
        out.append((when, e['impact'], e['title'], e.get('forecast', ''), e.get('previous', '')))
    out.sort()
    return out


def format_calendar(events):
    if not events:
        return '\n\n📅 Календарь: значимых событий по USD сегодня нет.'
    lines = ['\n\n📅 События сегодня (время CT):']
    for when, impact, title, fc, prev in events:
        mark = '🔴' if impact == 'High' else '🟡'
        extra = f' (прогноз {fc}, пред. {prev})' if fc or prev else ''
        lines.append(f'{mark} {when:%H:%M} {title}{extra}')
    lines.append('⚠️ За 30 мин до 🔴 не входить (металлы/NQ), стопы держать.')
    return '\n'.join(lines)


def build_recap():
    """Итоги дня: изменение цен торгуемых активов + события, вышедшие за день."""
    now_ct = dt.datetime.now(_ct())
    today = now_ct.date()
    lines = [f'🌇 Итоги дня {today:%d.%m.%Y}']
    for name, sym in {**RECAP_ASSETS, 'HYPE': None}.items():
        try:
            bars = fetch_any(sym or 'HYPE', days=7, interval='1h', bar_sec=3600)
            byday = {}
            for b in bars:
                d0 = dt.datetime.fromtimestamp(b[0], _ct()).date()
                byday.setdefault(d0, []).append(b)
            days = sorted(byday)
            if today not in byday or len(days) < 2:
                lines.append(f'{name}: сегодня торгов нет')
                continue
            tb = byday[today]
            prev_close = byday[days[days.index(today) - 1]][-1][4]
            last = tb[-1][4]
            hi = max(b[2] for b in tb); lo = min(b[3] for b in tb)
            chg = last / prev_close - 1
            arrow = '🟢' if chg >= 0 else '🔴'
            lines.append(f'{arrow} {name}: {last:,.2f} ({chg:+.2%}) | диапазон {lo:,.2f}–{hi:,.2f}')
        except Exception as ex:
            lines.append(f'{name}: ошибка данных ({str(ex)[:40]})')
    try:
        done = [e for e in fetch_calendar() if e[0] <= now_ct]
        if done:
            lines.append('\nВышло сегодня:')
            for when, impact, title, fc, prev in done:
                mark = '🔴' if impact == 'High' else '🟡'
                lines.append(f'{mark} {when:%H:%M} {title}')
    except Exception:
        pass
    return '\n'.join(lines)


def send_telegram(text):
    """Отправка в Telegram с ретраями (сеть после пробуждения поднимается не сразу).
    Молча пропускает, если telegram_config.json не настроен."""
    import os
    import time as _time
    if os.environ.get('TELEGRAM_BOT_TOKEN') and os.environ.get('TELEGRAM_CHAT_ID'):
        cfg = {'bot_token': os.environ['TELEGRAM_BOT_TOKEN'], 'chat_id': os.environ['TELEGRAM_CHAT_ID']}
    elif TG_CONFIG.exists():
        cfg = json.load(open(TG_CONFIG))
    else:
        return False
    url = f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage"
    payload = json.dumps({'chat_id': cfg['chat_id'], 'text': text}).encode()
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=payload,
                                         headers={**UA, 'Content-Type': 'application/json'})
            resp = json.load(urllib.request.urlopen(req, timeout=15, context=CTX))
            if resp.get('ok'):
                return True
        except Exception as ex:
            with open(LOG, 'a') as f:
                f.write(f'[telegram] попытка {attempt+1}/3 не прошла: {str(ex)[:100]}\n')
        if attempt < 2:
            _time.sleep(15)
    return False


def handle_position_cli():
    """--open COIN long|short ENTRY | --close COIN | --positions"""
    if '--open' in sys.argv:
        i = sys.argv.index('--open')
        coin, side, entry = sys.argv[i+1].upper(), sys.argv[i+2].lower(), float(sys.argv[i+3])
        p = load_positions()
        p[coin] = {'side': side, 'entry': entry, 'entry_ts': dt.datetime.now().timestamp()}
        save_positions(p)
        st = trail_position(coin, p[coin])
        print(f'{coin} {side} @ {entry} записан. Начальный стоп: {st["stop"]:.2f} (2.5xATR). '
              f'Трейлинг будет вестись автоматически, алерты в Telegram.')
        sys.exit(0)
    if '--close' in sys.argv:
        coin = sys.argv[sys.argv.index('--close')+1].upper()
        p = load_positions()
        if coin in p:
            try:
                st = trail_position(coin, p[coin])
                journal_trade(coin, p[coin], st['r_now'], 'manual')
                print(f'записано в журнал: {st["r_now"]:+.1f}R')
            except Exception:
                pass
            del p[coin]; save_positions(p)
            print(f'{coin} закрыт, трейлинг остановлен.')
        else:
            print(f'{coin} не найден. Открыты: {list(p) or "нет"}')
        sys.exit(0)
    if '--positions' in sys.argv:
        p = load_positions()
        for coin, pos in p.items():
            st = trail_position(coin, pos)
            print(f'{coin} {pos["side"]} @ {pos["entry"]} | стоп {st["stop"]:.2f} | '
                  f'{st["r_now"]:+.1f}R | {st["hours"]:.0f}ч')
        if not p:
            print('Открытых позиций нет. Добавить: --open SOL long 83.76')
        sys.exit(0)


def main():
    handle_position_cli()
    quiet = '--quiet' in sys.argv
    btc_only = '--btc-only' in sys.argv
    daily = '--daily' in sys.argv
    recap = '--recap' in sys.argv
    now = dt.datetime.now()
    state = {}
    if STATE.exists():
        try:
            state = json.load(open(STATE))
        except Exception:
            state = {}
    today_iso = now.date().isoformat()
    if '--auto' in sys.argv:
        # будни 7:15-14:59 локального (CT) - полный скан, иначе только BTC.
        # Сводка/итоги - догоняющие: шлём при ПЕРВОМ запуске после нужного времени,
        # если сегодня ещё не отправляли (переживает сон/разряженный ноут).
        in_session = now.weekday() < 5 and (7, 15) <= (now.hour, now.minute) and now.hour < 15
        btc_only = not in_session
        if now.weekday() < 5:
            if (now.hour, now.minute) >= (7, 15) and state.get('daily_sent') != today_iso:
                daily = True
                btc_only = False
            if (now.hour, now.minute) >= (14, 15) and state.get('recap_sent') != today_iso:
                recap = True
                btc_only = False
    lines = [f'=== Сканер сетапов | {now:%Y-%m-%d %H:%M} (локальное) ===']
    alerts = []
    for name, (symbol, always_open, use_be) in ASSETS.items():
        if btc_only and name != 'BTC':
            continue
        try:
            r = scan(name, symbol, always_open, use_be)
        except Exception as ex:
            lines.append(f'{name:7} ОШИБКА: {str(ex)[:80]}')
            continue
        tline, talerts = tpsl_track(state, name, r.get('price'))
        alerts.extend(talerts)
        if tline:
            lines.append(tline)
        elif r.get('status') == 'СЕТАП АКТИВЕН':
            if tpsl_register(state, name, r['side'], r['entry'], r['sl'], r['tp'],
                             r['bar_ts'], daytrade=False, timestop_h=72, rr=3.0):
                alerts.append((f"{name}:{r['side']}", r['bar_ts'],
                               f"{name} {r['side']}: вход {r['entry']:.2f}, SL {r['sl']:.2f}, TP {r['tp']:.2f}. Учёт R ведётся."))
            msg = (f"{name:7} >>> {r['side']} | вход ~{r['entry']:.2f} | "
                   f"стоп {r['sl']:.2f} | тейк {r['tp']:.2f}"
                   + (f" | безубыток от {r['be']:.2f}" if r['be'] else '')
                   + ' | риск 0.25-0.3%')
            lines.append(msg)
        else:
            lines.append(f"{name:7} {r.get('status', '?')}" + (f" | цена {r['price']:.2f}" if 'price' in r else ''))
    try:
        raise StopIteration   # NQ-MR УДАЛЁН 02.08.2026: валидация только 2 года
        r = scan_nq_daytrade()
        nqpos = state.get('nqmr')
        c_nq, r2_nq, h_nq = r.get('price'), r.get('rsi2'), r.get('hour_ct')
        bs = r.get('basis', 0.0)
        if nqpos and c_nq is not None:
            d = 1 if nqpos['side'] == 'ЛОНГ' else -1
            r_now = d * (c_nq - nqpos['entry']) / nqpos['risk']
            hit_stop = (c_nq <= nqpos['stop']) if d == 1 else (c_nq >= nqpos['stop'])
            rsi_exit = (r2_nq >= 50) if d == 1 else (r2_nq <= 50)
            eod = h_nq is not None and h_nq >= 14
            if hit_stop or rsi_exit or eod:
                reason = 'стоп' if hit_stop else ('RSI2' if rsi_exit else 'закрытие 14:00 CT')
                r_fin = -1.0 if hit_stop else r_now
                journal_trade('NASDAQ', {'side': nqpos['side'].lower().replace('лонг','long').replace('шорт','short'),
                                         'entry': nqpos['entry'], 'entry_ts': nqpos['entry_ts']},
                              r_fin, f'nqmr-{reason}')
                alerts.append(('NQ-MR:close', nqpos['entry_ts'],
                               f"🔚 NASDAQ дейтрейд ЗАКРЫТ по правилу ({reason}): {r_fin:+.2f}R "
                               f"(цена ~{c_nq - bs:.0f}). Закрой позицию, если ещё в рынке."))
                lines.append(f"NQ-MR   позиция закрыта ({reason}): {r_fin:+.2f}R")
                state['nqmr'] = None
            else:
                lines.append(f"NQ-MR   в позиции {nqpos['side']}, {r_now:+.1f}R, "
                             f"RSI2 {r2_nq:.0f}, до 14:00 CT")
        elif r.get('status') == 'СЕТАП АКТИВЕН':
            ei, si = r.get('entry_idx', r['entry']), r.get('sl_idx', r['sl'])
            atr_third = abs(r['sl'] - r['entry']) / NQ_ATR_SL / 3
            valid = ei - atr_third if r['side'] == 'ШОРТ' else ei + atr_third
            v_txt = f"годен при цене {'выше' if r['side']=='ШОРТ' else 'ниже'} {valid:.0f}, иначе ПРОПУСК"
            if state.get(f"NQ-MR:{r['side']}") != r['bar_ts']:
                state['nqmr'] = {'side': r['side'], 'entry': r['entry'], 'stop': r['sl'],
                                 'risk': r['sl'] - r['entry'] if r['side']=='ШОРТ' else r['entry']-r['sl'],
                                 'entry_ts': r['bar_ts']}
                state['nqmr']['risk'] = abs(state['nqmr']['risk'])
                late = ''
                if r.get('hour_ct', 0) >= 13:
                    late = ' ⚠️ ПОЗДНИЙ сигнал: выход в 14:00 CT, отработка <1ч - можно пропустить.'
                alerts.append((f"NQ-MR:{r['side']}", r['bar_ts'],
                               f"NASDAQ дейтрейд {r['side']}: вход ~{ei:.0f}, SL {si:.0f}. "
                               f"⏳ {v_txt.capitalize()}. Учёт ведётся, алерт о закрытии придёт.{late} "
                               f"(по фьючерсу NQ: {r['entry']:.0f}/{r['sl']:.0f})"))
            msg = (f"NQ-MR   >>> {r['side']} | вход ~{ei:.0f} | стоп {si:.0f} (цены NASDAQ) | "
                   f"{v_txt} | {r['exit_rule']} | риск 0.15-0.2%")
            lines.append(msg)
        else:
            msg = f"NQ-MR   {r.get('status', '?')}" + (f" | цена {r['price']:.2f}" if 'price' in r else '')
            lines.append(msg)
    except StopIteration:
        pass
    except Exception as ex:
        lines.append(f'NQ-MR   ОШИБКА: {str(ex)[:80]}')
    for dname, (dsym, dopen) in DAY_ASSETS.items():
        if btc_only and dname != 'BTC-DT':
            continue
        try:
            r = scan_day_pullback(dname, dsym, dopen)
            tline, talerts = tpsl_track(state, dname, r.get('price'))
            alerts.extend(talerts)
            if tline:
                lines.append(tline)
            elif r.get('status') == 'СЕТАП АКТИВЕН':
                exp = ' [ЭКСПЕРИМЕНТ, риск 0.1%]' if dname == 'GOLD-DT' else ' | риск 0.15-0.2%'
                cd_key = f'{dname}:last_signal'
                last = state.get(cd_key, 0)
                if dname == 'BTC-DT' and r['bar_ts'] - last < 6 * 3600:
                    left = (6 * 3600 - (r['bar_ts'] - last)) / 3600
                    lines.append(f"{dname:7} сетап {r['side']}, но кулдаун ещё {left:.1f}ч - подавлен")
                else:
                    state[cd_key] = r['bar_ts']
                    tpsl_register(state, dname, r['side'], r['entry'], r['sl'], r['tp'],
                                  r['bar_ts'], daytrade=True, rr=3.0)
                    alerts.append((f"{dname}:{r['side']}", r['bar_ts'],
                                   f"{dname} {r['side']}: вход {r['entry']:.2f}, SL {r['sl']:.2f}, TP {r['tp']:.2f}. Учёт R ведётся."))
                    lines.append(f"{dname:7} >>> {r['side']} | вход ~{r['entry']:.2f} | стоп {r['sl']:.2f} | "
                                 f"тейк {r['tp']:.2f} | выход не позже конца дня{exp}")
            else:
                lines.append(f"{dname:7} {r.get('status', '?')}" + (f" | цена {r['price']:.2f}" if 'price' in r else ''))
        except Exception as ex:
            lines.append(f'{dname:7} ОШИБКА: {str(ex)[:80]}')
    positions = load_positions()
    for coin in CRYPTO_BREAKOUT:
        try:
            r = scan_breakout(coin)
            risk_txt = {'HYPE': '0.1-0.15%', 'ZEC': '0.1% (эксперимент)'}.get(coin, '0.15-0.2%')
            if r.get('status') == 'СЕТАП АКТИВЕН':
                sig_side = 'long' if r['side'] == 'ЛОНГ' else 'short'
                pos = positions.get(coin)
                if pos and pos['side'] == sig_side:
                    # уже в позиции в ту же сторону: повторный пробой = подтверждение, НЕ доливка
                    msg = f"{coin:7} в позиции ({r['side']}), повторный пробой подавлен - ведём трейлинг"
                elif pos and pos['side'] != sig_side:
                    # пробой ПРОТИВ открытой позиции - трейлинг скорее всего уже задет, но предупредим
                    msg = f"{coin:7} !!! пробой ПРОТИВ позиции ({r['side']}) - проверь стоп немедленно"
                    alerts.append((f"{coin}:reverse", r['bar_ts'],
                                   f"⚠️ {coin}: пробой 48h ПРОТИВ твоей позиции ({pos['side']}). "
                                   f"Трейлинг-стоп должен был сработать - проверь и закрой, если ещё нет."))
                else:
                    atr1 = abs(r['sl'] - r['entry']) / HYPE_ATR_TRAIL
                    valid = r['entry'] + atr1 if r['side'] == 'ЛОНГ' else r['entry'] - atr1
                    v_txt = f"годен при цене {'ниже' if r['side']=='ЛОНГ' else 'выше'} {valid:.4g}"
                    msg = (f"{coin:7} >>> {r['side']} | вход ~{r['entry']:.2f} | стоп {r['sl']:.2f} | "
                           f"{v_txt} | {r['exit_rule']} | риск {risk_txt}")
                    auto = f' ⏳ {v_txt.capitalize()}, иначе пропуск.'
                    if state.get(f"{coin}:{r['side']}") != r['bar_ts']:
                        positions[coin] = {'side': sig_side,
                                           'entry': r['entry'], 'entry_ts': r['bar_ts']}
                        save_positions(positions)
                        auto = ' Позиция взята на сопровождение (трейлинг автоматически).'
                    alerts.append((f"{coin}:{r['side']}", r['bar_ts'],
                                   f"{coin} {r['side']} (пробой 48h): вход {r['entry']:.2f}, SL {r['sl']:.2f}, дальше трейлинг.{auto}"))
            else:
                msg = f"{coin:7} {r.get('status', '?')}" + (f" | цена {r['price']:.2f}" if 'price' in r else '')
            lines.append(msg)
        except Exception as ex:
            lines.append(f'{coin:7} ОШИБКА: {str(ex)[:80]}')
    try:
        e4_lines, e4_alerts = scan_eth_4h(state)
        lines.extend(e4_lines); alerts.extend(e4_alerts)
    except Exception as ex:
        lines.append(f'ETH-4H  ОШИБКА: {str(ex)[:60]}')
    try:
        bd_lines, bd_alerts = scan_btc_daily(state)
        lines.extend(bd_lines); alerts.extend(bd_alerts)
    except Exception as ex:
        lines.append(f'BTC-1D  ОШИБКА: {str(ex)[:60]}')
    try:
        b4_lines, b4_alerts = scan_btc_4h(state)
        lines.extend(b4_lines); alerts.extend(b4_alerts)
    except Exception as ex:
        lines.append(f'BTC-4H  ОШИБКА: {str(ex)[:60]}')
    try:
        gd_lines, gd_alerts = scan_gold_daily(state)
        lines.extend(gd_lines); alerts.extend(gd_alerts)
    except Exception as ex:
        lines.append(f'GOLD-D1 ОШИБКА: {str(ex)[:60]}')
    try:
        g4_lines, g4_alerts = scan_gold_donch(state)
        lines.extend(g4_lines); alerts.extend(g4_alerts)
    except Exception as ex:
        lines.append(f'GOLD-4H ОШИБКА: {str(ex)[:60]}')
    if not btc_only:
        try:
            s2_lines, s2_alerts = scan_spx_mr2(state)
            lines.extend(s2_lines); alerts.extend(s2_alerts)
        except Exception as ex:
            lines.append(f'SPX-MR2 ОШИБКА: {str(ex)[:60]}')
        try:
            sx_lines, sx_alerts = scan_spxmr(state)
            lines.extend(sx_lines)
            alerts.extend(sx_alerts)
        except Exception as ex:
            lines.append(f'SPX-MR  ОШИБКА: {str(ex)[:60]}')
    try:
        lo_lines, lo_alerts = scan_lottery(state)
        lines.extend(lo_lines)
        alerts.extend(lo_alerts)
    except Exception as ex:
        lines.append(f'LOTTO   ОШИБКА: {str(ex)[:60]}')
    for coin, pos in list(positions.items()):
        try:
            st = trail_position(coin, pos)
            side_ru = 'лонг' if pos['side'] == 'long' else 'шорт'
            if st['event'] == 'stop_hit':
                msg = f"TRAIL   {coin} {side_ru}: СТОП ЗАДЕТ на {st['stop']:.2f} — ЗАКРЫВАЙ (было {st['r_now']:+.1f}R)"
                alerts.append((f'trail-hit:{coin}', round(st['stop'], 4),
                               f"⛔ {coin} {side_ru}: стоп {st['stop']:.2f} задет — закрывай позицию. "
                               f"Снята со слежения автоматически."))
                d = 1 if pos['side'] == 'long' else -1
                journal_trade(coin, pos, d * (st['stop'] - pos['entry']) / st['risk'], 'stop')
                del positions[coin]; save_positions(positions)
            elif st['event'] == 'time_stop':
                msg = f"TRAIL   {coin} {side_ru}: ТАЙМ-СТОП {st['hours']:.0f}ч — закрыть по рынку ({st['r_now']:+.1f}R)"
                alerts.append((f'trail-time:{coin}', int(st['hours'] // 24),
                               f"⏰ {coin} {side_ru}: 5 суток в позиции ({st['r_now']:+.1f}R) — тайм-стоп, закрывай по рынку. "
                               f"Снята со слежения автоматически."))
                journal_trade(coin, pos, st['r_now'], 'time_stop')
                del positions[coin]; save_positions(positions)
            else:
                msg = (f"TRAIL   {coin} {side_ru} @ {pos['entry']:.2f} | стоп -> {st['stop']:.2f} | "
                       f"{st['r_now']:+.1f}R | {st['hours']:.0f}ч из 120")
                key = f'trail-move:{coin}'
                val = round(st['stop'], 4)
                if state.get(key) != val:
                    alerts.append((key, val,
                                   f"🔁 {coin} {side_ru}: передвинь стоп на {st['stop']:.2f} "
                                   f"(цена {st['price']:.2f}, {st['r_now']:+.1f}R)"))
            lines.append(msg)
        except Exception as ex:
            lines.append(f'TRAIL   {coin} ОШИБКА: {str(ex)[:80]}')
    if DISABLED_MODULES:
        # One compact line instead of a per-module notice on every scan.
        lines.append('OFF     новых входов нет: ' + ', '.join(sorted(DISABLED_MODULES))
                     + ' (аудит 2026-12-14; открытые позиции ведутся до закрытия)')
    report = '\n'.join(lines)
    if not quiet:
        print(report)
    with open(LOG, 'a') as f:
        f.write(report + '\n\n')
    try:
        if LOG.stat().st_size > 400_000:
            tail = LOG.read_text().splitlines()[-3000:]
            LOG.write_text('\n'.join(tail) + '\n')
    except Exception:
        pass
    # дедупликация: не слать повторно тот же сигнал (актив+направление) по тому же бару
    fresh_items = [(key, ts, txt) for key, ts, txt in alerts if state.get(key) != ts]
    fresh = [t for _, _, t in fresh_items]
    if fresh:
        import os as _os
        text = '; '.join(fresh).replace('"', "'")
        if sys.platform == 'darwin' and not _os.environ.get('CI'):
            subprocess.run(['osascript', '-e',
                            f'display notification "{text}" with title "Сетап сканера" sound name "Glass"'],
                           check=False)
        delivered = send_telegram('🎯 СЕТАП\n' + '\n'.join(fresh))
        # ВАЖНО: метим как отправленное ТОЛЬКО после успешной доставки,
        # иначе неудачная отправка (нет конфига / сеть) теряет алерт навсегда.
        if delivered:
            for key, ts, _ in fresh_items:
                state[key] = ts
        else:
            with open(LOG, 'a') as f:
                f.write(f'[alerts] НЕ ДОСТАВЛЕНО {len(fresh)} шт, повтор в следующем прогоне\n')
    # повторы (не fresh) всегда считаем обработанными
    for key, ts, _ in alerts:
        if state.get(key) is None and not any(k == key for k, _, _ in fresh_items):
            state[key] = ts
    if daily:
        try:
            cal = format_calendar(fetch_calendar())
        except Exception as ex:
            cal = f'\n\n📅 Календарь недоступен: {str(ex)[:60]}'
        late = ' (догоняющая - ноут спал)' if now.hour != 7 else ''
        senti = ''
        try:
            senti = sentiment_block()
            senti += judgment_block(collect_sentiment_metrics())
        except Exception:
            pass
        ok = send_telegram(f'📋 Утренняя сводка{late}\n' + report + cal + senti + monthly_report(state))
        if ok:
            state['daily_sent'] = today_iso
    if recap:
        ok = send_telegram(build_recap())
        if ok:
            state['recap_sent'] = today_iso
    STATE.write_text(json.dumps(state))


if __name__ == '__main__':
    main()
