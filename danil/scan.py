"""Сканер и личный журнал. Запуск: python scan.py (обычно это делает Планировщик Windows каждые 15 минут).

Журнал ведёт сделки по цене, которая была в момент оповещения, а не по идеальной цене сигнала.
Ордеров на биржу не отправляет.
"""
import json, msvcrt, os, subprocess, sys, time, traceback, urllib.request
import datetime as dt
from pathlib import Path

import journal
from strategy import KIND_RU, MODULES, TF, Series, replay

HERE = Path(__file__).resolve().parent
DATA = HERE / 'data'
STATE, LOG = DATA / 'state.json', DATA / 'scan.log'
HL = 'https://api.hyperliquid.xyz/info'
SLIP = journal.SLIP    # проскальзывание на сторону; комиссия Lighter Standard = 0
MAX_LATE = 4 * 3600    # сигнал старше 4 часов не берём: более позднее опоздание не проверялось


# ---------- файлы и сеть ----------
def write(path, text, encoding='utf-8'):
    """Через временный файл: сбой посреди записи не испортит старый."""
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text, encoding=encoding, newline='')
    os.replace(tmp, path)


def read_json(path, default):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def log(text):
    with open(LOG, 'a', encoding='utf-8') as f:
        f.write(f'{dt.datetime.now():%Y-%m-%d %H:%M:%S} {text}\n')
    if LOG.stat().st_size > 500_000:
        write(LOG, '\n'.join(LOG.read_text(encoding='utf-8').splitlines()[-2000:]) + '\n')


def post(url, body, tries=3):
    for k in range(tries):
        try:
            req = urllib.request.Request(url, json.dumps(body).encode(), {'Content-Type': 'application/json'})
            return json.load(urllib.request.urlopen(req, timeout=30))
        except Exception:
            if k == tries - 1:
                raise
            time.sleep(3 * (k + 1))


def candles(coin, tf, now):
    """Закрытые бары (копятся в data/, прошлое не перезапрашивается) и текущий незакрытый."""
    sec, path = TF[tf], DATA / f'candles_{coin}_{tf}.json'
    bars = [tuple(b) for b in read_json(path, [])]
    start = bars[-1][0] + sec if bars else 0
    raw = post(HL, {'type': 'candleSnapshot', 'req': {'coin': coin, 'interval': tf, 'startTime': start * 1000, 'endTime': int(now * 1000)}})
    new = sorted((c['t'] // 1000, *(float(c[k]) for k in 'ohlcv')) for c in raw)
    new = [b for b in new if b[0] >= start]
    closed = [b for b in new if b[0] + sec + 10 <= now]
    bars += closed
    if any(b[0] - a[0] != sec for a, b in zip(bars, bars[1:])):
        raise RuntimeError(f'{coin} {tf}: в свечах дыра')
    if now - bars[-1][0] > 2 * sec + 900:
        raise RuntimeError(f'{coin} {tf}: биржа отдаёт устаревшие свечи')
    if closed:
        write(path, json.dumps(bars))
    return bars, next((b for b in new if b[0] + sec + 10 > now), None)


def funding(coin, a, b):
    """Сумма часовых ставок за (a, b]: лонг платит, шорт получает."""
    total, start = 0.0, int(a * 1000) + 1
    while start < b * 1000:
        d = post(HL, {'type': 'fundingHistory', 'coin': coin, 'startTime': start, 'endTime': int(b * 1000)})
        total += sum(float(x['fundingRate']) for x in d)
        if len(d) < 500:
            break
        start = d[-1]['time'] + 1
    return total


# ---------- журнал ----------
def closed_pnl(tr, exit_price, fund):
    return (tr['qty'] * tr['side'] * (exit_price - tr['entry'])
            - SLIP * tr['qty'] * (tr['entry'] + exit_price) - tr['side'] * fund * tr['qty'] * tr['entry'])


def equity(state, cfg):
    return cfg['capital_usd'] + sum(t['pnl'] for t in state['trades'].values() if t['status'] == 'closed')


def sync(state, results, prices, now, cfg, funding=funding):
    """Сверяет журнал с расчётом стратегии. results: {модуль: (закрытые, открытая, пропуск)}. -> оповещения"""
    trades, events = state['trades'], []
    say = lambda text: events.append({'ts': now, 'text': text})
    calc = {f"{n}@{p['signal_ts']}": p for n, (done, pos, _) in results.items() for p in [*done, *([pos] if pos else [])]
            if p['signal_ts'] >= state['start']}
    usd = lambda x: f'{x:,.0f}'.replace(',', ' ')
    side = lambda d: 'ЛОНГ' if d == 1 else 'ШОРТ'

    for k, tr in trades.items():   # сначала выходы и стопы: они освобождают риск для новых входов
        if tr['status'] != 'open':
            continue
        p = calc.get(k)
        if not p:
            raise RuntimeError(f'{k}: сделка есть в журнале, но не в расчёте. Проверь data/')
        if 'exit' in p:
            px = p['exit'] if p['reason'] == 'стоп' else prices[tr['coin']]
            end = min(now, p['exit_ts'])
            tr['fund'] = funding(tr['coin'], tr['ts'], end)
            tr.update(status='closed', exit=px, exit_ts=end, reason=p['reason'], stop=p['stop'])
            tr['pnl'] = closed_pnl(tr, px, tr['fund']); tr['r'] = tr['pnl'] / tr['risk_usd']
            todo = 'Стоп на бирже должен был сработать, проверь.' if p['reason'] == 'стоп' else 'Закрой по рынку.'
            say(f"ЗАКРЫТЬ {k.split('@')[0]} {side(tr['side'])}: {p['reason']}, {tr['r']:+.2f}R ({tr['pnl']:+.2f}$). {todo}")
        elif round(p['stop'], 1) != round(tr['stop'], 1):
            tr['stop'] = p['stop']
            say(f"СТОП {k.split('@')[0]} {side(tr['side'])}: передвинь на {usd(p['stop'])}")

    for k, p in sorted(calc.items(), key=lambda x: x[1]['signal_ts']):
        if k in trades:
            continue
        name, late = k.split('@')[0], now - p['signal_ts']
        base = dict(module=name, coin=p['coin'], side=p['side'], signal_ts=p['signal_ts'], signal_price=p['entry'])
        if 'exit' in p or late > MAX_LATE:
            trades[k] = {**base, 'status': 'missed', 'ts': now}
            why = f'сигнал был {late / 3600:.0f} ч назад' if late > MAX_LATE else 'сделка уже закрылась раньше, чем её увидел сканер'
            say(f'ПРОПУЩЕНО {name} {side(p["side"])}: {why}. Не входить.')
            continue
        px = prices[p['coin']]
        same = sum(t['status'] == 'open' and t['side'] == p['side'] for t in trades.values())
        pct = cfg['base_risk_pct'] / (1 + same) ** 0.5
        risk_usd = equity(state, cfg) * pct / 100
        qty = risk_usd / max(p['risk'], abs(px - p['stop']))
        trades[k] = {**base, 'status': 'open', 'ts': now, 'entry': px, 'stop': p['stop'], 'stop0': p['stop'],
                     'qty': qty, 'risk_usd': risk_usd, 'risk_pct': pct}
        kind = next(KIND_RU[m.kind] for m in MODULES if m.name == name)
        say(f"ВХОД {name} {side(p['side'])} ({kind}): цена {usd(px)}, стоп {usd(p['stop'])}, "
            f"размер {qty:.5f} {p['coin']} = {usd(qty * px)}$, риск {risk_usd:.2f}$ ({pct:.2f}%)")
    state['events'] = [*events, *state['events']][:200]
    return events


# ---------- оповещения ----------
def toast(text):
    """Уведомление Windows. Текст передаётся через переменную окружения, а не в тексте команды."""
    ps = ("[void][Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime];"
          "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02');"
          "$n=$x.GetElementsByTagName('text');[void]$n.Item(0).AppendChild($x.CreateTextNode('Мой сканер'));"
          "[void]$n.Item(1).AppendChild($x.CreateTextNode($env:SCAN_TEXT));"
          "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
          "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show("
          "[Windows.UI.Notifications.ToastNotification]::new($x))")
    r = subprocess.run(['powershell', '-NoProfile', '-Command', ps], env={**os.environ, 'SCAN_TEXT': text},
                       capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    if r.returncode or r.stderr:
        log(f'уведомление Windows не показано: {r.stderr[:200]!r}')


def telegram(state):
    """Если есть telegram.json, отправляет накопленное. Неотправленное ждёт следующего запуска."""
    cfg = read_json(HERE / 'telegram.json', None)
    if not cfg or not state['unsent']:
        state['unsent'] = state['unsent'] if cfg else []
        return
    try:
        post(f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage",
             {'chat_id': cfg['chat_id'], 'text': '\n\n'.join(state['unsent'])[:4000]})
        state['unsent'] = []
    except Exception as ex:
        log(f'Telegram не отправлен: {type(ex).__name__}')   # без текста ошибки: в адресе токен


def run(now=None):
    now = now or time.time()
    cfg = read_json(HERE / 'config.json', None)
    state = read_json(STATE, {'start': int(now), 'trades': {}, 'events': [], 'unsent': [], 'fails': 0})
    try:
        series, forming, prices = {}, {}, {}
        for coin, tf in sorted({(m.coin, m.tf) for m in MODULES}):
            bars, live = candles(coin, tf, now)
            series[coin, tf], forming[coin, tf] = Series(bars, TF[tf]), live
            if tf == '4h':
                prices[coin] = (live or bars[-1])[4]
        results = {m.name: replay(series[m.coin, m.tf], m, forming[m.coin, m.tf]) for m in MODULES}
        events = sync(state, results, prices, now, cfg)
        state.update(last_ok=now, fails=0, error=None, prices=prices, view=journal.view(results, state))
    except Exception as ex:
        log(traceback.format_exc())
        state = read_json(STATE, state)   # частично изменённое состояние не сохраняем
        state.update(fails=state['fails'] + 1, error=f'{type(ex).__name__}: {ex}'[:200])
        events = []
        if state['fails'] == 4:
            events = [{'ts': now, 'text': f"Сканер не может получить данные уже 4 раза подряд: {state['error']}"}]
            state['events'] = events + state['events']
    state['unsent'] += [e['text'] for e in events]
    write(STATE, json.dumps(state, ensure_ascii=False, indent=1))   # сначала сохранить, потом оповещать
    journal.render(state, cfg, HERE)
    for e in events[:5]:
        toast(e['text'])
    telegram(state)
    write(STATE, json.dumps(state, ensure_ascii=False, indent=1))
    log(f"{'ошибка ' + state['error'] if state.get('error') else 'ок'}, оповещений {len(events)}")
    return state, events


if __name__ == '__main__':
    DATA.mkdir(exist_ok=True)
    with open(DATA / 'lock', 'w') as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            sys.exit('Сканер уже работает')
        st, ev = run()
        print(st.get('error') or 'Проверка прошла', *(e['text'] for e in ev), sep='\n')
        if (HERE / 'lighter.json').exists():   # бот отдельным процессом: его сбой не мешает сканеру
            try:
                subprocess.run([HERE / '.venv/Scripts/pythonw.exe', 'bot.py'], cwd=HERE, timeout=240, creationflags=subprocess.CREATE_NO_WINDOW)
            except Exception as ex:
                log(f'бот не запустился или завис: {ex}')
