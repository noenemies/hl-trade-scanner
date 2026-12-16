"""Торговый бот для ТЕСТОВОЙ сети Lighter: повторяет сделки из журнала.

python bot.py          - одна сверка (её запускает scan.py после каждой проверки сигналов)
python bot.py stop     - закрыть всё и не торговать
python bot.py start    - снова разрешить торговлю
python bot.py status   - что на счёте

Модули могут стоять в разные стороны, а на бирже позиция по монете одна, поэтому бот держит их сумму.
Стопы ставятся только на ту сторону, в которую смотрит позиция, и только на закрытие (reduce-only).
"""
import json, math, msvcrt, sys, time, traceback

import journal, scan

STALE = 3600            # журнал не обновлялся дольше часа: новых сделок не открываем
RENEW = 5 * 86400       # стоп на бирже живёт 28 дней, перевыставляем за 5 дней до конца
DEFAULTS = {'max_leverage': 2.0, 'max_drawdown_pct': 15.0, 'max_price_gap_pct': 1.0}


def new_state():
    return {'started': False, 'trades': {}, 'seen': [], 'cid': 0, 'peak': 0, 'halt': False, 'paused': False, 'events': [], 'unsent': []}


class Bot:
    def __init__(self, ex, js, bs, now, cfg, save=lambda: None):
        self.ex, self.js, self.bs, self.now, self.save = ex, js, bs, now, save
        self.cfg, self.texts = {**DEFAULTS, **cfg}, []

    def say(self, text):
        self.texts.append(text)
        self.bs['events'] = [{'ts': self.now, 'text': text}, *self.bs['events']][:100]

    def cid(self):
        """Номер ордера. Сохраняется до отправки, чтобы сбой не оставил неизвестный ордер."""
        self.bs['cid'] = max(self.bs['cid'] + 1, int(self.now * 1000))
        return self.bs['cid']

    def done(self, key):
        self.bs['trades'].pop(key, None)

    # ---------- один проход ----------
    def sync(self):
        ex, bs = self.ex, self.bs
        self.m = ex.markets()
        acc, orders = ex.account(), ex.orders()
        if not bs['started']:
            if any(acc['pos'].values()) or orders:
                raise RuntimeError('На счёте уже есть позиции или ордера BTC/ETH. Закрой их: боту нужен пустой отдельный счёт')
            bs.update(started=True, peak=acc['equity'], start_equity=acc['equity'])
        self.equity = acc['equity']
        bs['peak'] = max(bs['peak'], self.equity)
        if not bs['paused'] and self.equity < bs['peak'] * (1 - self.cfg['max_drawdown_pct'] / 100):
            bs['paused'] = True
            self.say(f"Просадка больше {self.cfg['max_drawdown_pct']:.0f}%. Новых сделок не открываю, стопы по старым остаются. Продолжить: python bot.py start")
        self.fired(orders)
        self.follow_journal()
        self.save()
        pos = self.trade(acc['pos'])
        self.stops(pos)
        acc = ex.account()
        bs.update(equity=acc['equity'], pos=acc['pos'], last_ok=self.now, error=None)

    def fired(self, orders):
        """Стопы, которые биржа уже исполнила сама."""
        live = {o['cid'] for o in orders}
        gone = {t['cid']: k for k, t in self.bs['trades'].items() if t.get('cid') and t['cid'] not in live}
        if gone:
            for c in self.ex.filled(set(gone)):
                self.say(f"{gone[c].split('@')[0]}: стоп сработал на бирже")
                self.done(gone[c])

    def follow_journal(self):
        bs, trades = self.bs, self.bs['trades']
        opened = {k: t for k, t in self.js['trades'].items() if t['status'] == 'open'}
        if bs['halt']:
            trades.clear()
        for k in [k for k in trades if k not in opened]:
            self.say(f"{k.split('@')[0]}: стратегия вышла из сделки"); self.done(k)
        for k, t in trades.items():
            t['stop'] = opened[k]['stop']
        for k, t in list(trades.items()):
            if (self.m[t['coin']]['mark'] - t['stop']) * t['side'] <= 0:
                self.say(f"{k.split('@')[0]}: цена уже за стопом, закрываю"); self.done(k)
        fresh = not self.js.get('error') and self.now - (self.js.get('last_ok') or 0) < STALE
        for k, t in opened.items():
            if k in bs['seen'] or not fresh:
                continue
            name, mark = k.split('@')[0], self.m[t['coin']]['mark']
            gap = abs(mark / self.js['prices'][t['coin']] - 1) * 100
            if self.now - t['signal_ts'] > scan.MAX_LATE or bs['halt'] or bs['paused']:
                bs['seen'].append(k); continue
            if gap > self.cfg['max_price_gap_pct']:
                self.say(f'{name}: цена на Lighter отличается на {gap:.1f}%, вход откладываю'); continue
            bs['seen'].append(k)
            if (mark - t['stop']) * t['side'] <= 0:
                self.say(f'{name}: цена уже за стопом, вход пропущен'); continue
            risk = max(abs(t['entry'] - t['stop0']), abs(mark - t['stop']))
            qty = self.equity * t['risk_pct'] / 100 / risk
            gross = sum(x['qty'] * self.m[x['coin']]['mark'] for x in trades.values()) + qty * mark
            if gross > self.cfg['max_leverage'] * self.equity:
                self.say(f"{name}: вход пропущен, сумма сделок вышла бы за {self.cfg['max_leverage']:g}x капитала"); continue
            trades[k] = dict(coin=t['coin'], side=t['side'], qty=qty, stop=t['stop'], cid=0)
            self.say(f"{name}: вхожу, {'лонг' if t['side'] == 1 else 'шорт'} {qty:.5f} {t['coin']}")

    def step(self, coin):
        return 10 ** -self.m[coin]['size_dec']

    def minimum(self, coin):
        m, s = self.m[coin], self.step(coin)
        return math.ceil(max(m['min_base'], m['min_quote'] / m['mark'] * 1.01) / s - 1e-9) * s

    def trade(self, pos):
        """Доводит позицию по каждой монете до суммы сделок."""
        for attempt in range(3):
            todo = {}
            for coin in self.m:
                want = sum(t['side'] * t['qty'] for t in self.bs['trades'].values() if t['coin'] == coin)
                want = round(want / self.step(coin)) * self.step(coin)
                diff, low = want - pos[coin], self.minimum(coin)
                if want == 0 and pos[coin]:
                    todo[coin] = (math.copysign(max(abs(pos[coin]), low), -pos[coin]), True)
                elif abs(diff) >= low:
                    todo[coin] = (diff, want * pos[coin] > 0 and abs(want) < abs(pos[coin]))
            if not todo:
                return pos
            if attempt == 2:
                break
            for coin, (qty, reduce_only) in todo.items():
                c = self.cid(); self.save()
                try:
                    self.ex.market(coin, qty, reduce_only, c)
                except Exception as err:      # не бросаем проход: стопы ниже важнее
                    self.say(f'{coin}: ордер не прошёл. {err}')
            before = pos
            for _ in range(4):     # ответ 200 ещё не исполнение: проверяем саму позицию
                self.ex.pause()
                pos = self.ex.account()['pos']
                if all(pos[c] != before[c] for c in todo):
                    break
        self.say(f"Не удалось довести позицию до нужной: {', '.join(todo)}. Повторю при следующем запуске")
        return pos

    def stops(self, pos):
        ex, trades = self.ex, self.bs['trades']
        live = {o['cid']: o for o in ex.orders()}
        new = {}
        for k, t in trades.items():
            if pos[t['coin']] * t['side'] <= 0:
                t['cid'] = 0; continue
            s, dec = self.step(t['coin']), self.m[t['coin']]['price_dec']
            qty = round(max(math.ceil(t['qty'] / s - 1e-9) * s, self.minimum(t['coin'])), 10)
            trig, o = round(t['stop'], dec), live.get(t.get('cid'))
            if o and abs(o['trigger'] - trig) < 10 ** -dec / 2 and o['reduce_only'] and o['expiry'] - self.now > RENEW:
                continue
            c = self.cid(); new[k] = c, t.get('cid'); t['cid'] = c; self.save()
            try:
                ex.stop(t['coin'], t['side'], qty, trig, c)
            except Exception as err:
                self.say(f"{k.split('@')[0]}: {err}")
        if new:
            for _ in range(4):
                ex.pause()
                live = {o['cid']: o for o in ex.orders()}
                if all(c in live for c, _ in new.values()):
                    break
        hit = ex.filled({c for c, _ in new.values() if c not in live}) if any(c not in live for c, _ in new.values()) else set()
        naked = []
        for k, (c, old) in new.items():
            if c in hit:
                self.say(f"{k.split('@')[0]}: стоп сработал сразу после установки"); self.done(k)
            elif c not in live:
                if old in live:
                    trades[k]['cid'] = old      # новый не встал, старый ещё держит позицию
                    self.say(f"{k.split('@')[0]}: стоп не передвинулся, пока стоит старый")
                else:
                    naked.append(k)
        for k in naked:      # без стопа сделку не держим
            self.say(f"{k.split('@')[0]}: биржа не приняла стоп, закрываю сделку"); self.done(k)
        keep = {t['cid'] for t in trades.values()}
        for o in live.values():
            if o['cid'] not in keep:
                try:
                    ex.cancel(o)
                except Exception as err:
                    self.say(f"{o['coin']}: лишний ордер не снялся, повторю при следующем запуске. {err}")
        if naked or hit:
            self.trade(ex.account()['pos'])


def main(cmd=''):
    path, bs_path = scan.HERE / 'lighter.json', scan.DATA / 'bot.json'
    if not path.exists():
        sys.exit('Нет lighter.json. Сначала запусти setup_key.py')
    with open(scan.DATA / 'bot.lock', 'w') as lock:
        for _ in range(60):
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1); break
            except OSError:
                time.sleep(2)
        else:
            sys.exit('Бот уже работает')
        bs, cfg = scan.read_json(bs_path, new_state()), scan.read_json(scan.HERE / 'config.json', {})
        js = scan.read_json(scan.STATE, None) or sys.exit('Сначала запусти scan.py')
        save = lambda: scan.write(bs_path, json.dumps(bs, ensure_ascii=False, indent=1))
        if cmd == 'stop':
            bs['halt'] = True
        elif cmd == 'start':
            bs.update(halt=False, paused=False, peak=0)
        save()
        ex = bot = None
        try:
            from exchange import Lighter
            ex = Lighter(json.loads(path.read_text(encoding='utf-8'))); ex.check()
            bot = Bot(ex, js, bs, time.time(), cfg.get('bot', {}), save)
            if cmd != 'status':
                bot.sync()
            else:
                ex.markets(); print(ex.account(), *ex.orders(), sep='\n')
        except Exception as err:
            scan.log('бот: ' + traceback.format_exc())
            text = f'{type(err).__name__}: {err}'[:200]
            fails = bs.get('fails', 0) + 1
            if fails in (2, 20):      # разовый сбой сети не повод беспокоить
                bs['unsent'].append(f'Бот Lighter не может работать: {text}'); scan.toast(bs['unsent'][-1])
            bs.update(error=text, fails=fails)
        else:
            bs['fails'] = 0
        finally:
            if ex:
                ex.close()
        texts = bot.texts if bot else []
        bs['unsent'] += ['Lighter (тест). ' + t for t in texts]
        save()
        journal.render(js, cfg, scan.HERE)
        for t in texts[:5]:
            scan.toast('Lighter (тест). ' + t)
        scan.telegram(bs); save()
        scan.log(f"бот: {'ошибка ' + bs['error'] if bs.get('error') else 'ок'}, действий {len(texts)}")
        if cmd or sys.stdout:
            print(bs.get('error') or 'Бот отработал', *texts, sep='\n')


if __name__ == '__main__':
    main(*sys.argv[1:2])
