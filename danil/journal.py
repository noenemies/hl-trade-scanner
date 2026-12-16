"""Личный журнал: journal.html (открывается в браузере) и trades.csv (для Excel)."""
import csv, datetime as dt, io, json, os
from html import escape

from strategy import KIND_RU, MODULES

SLIP = 0.0002
when = lambda ts: dt.datetime.fromtimestamp(ts).strftime('%d.%m.%Y %H:%M') if ts else '–'
num = lambda x, n=0: f'{x:,.{n}f}'.replace(',', ' ').replace('-', '−')
sign = lambda x, n=2: ('+' if x > 0 else '') + num(x, n)
side = lambda d: 'Лонг' if d == 1 else 'Шорт'


def view(results, state):
    """Что сейчас делает каждый модуль."""
    out = []
    for m in MODULES:
        _, pos, skipped = results[m.name]
        if pos:
            tr = state['trades'].get(f"{m.name}@{pos['signal_ts']}", {})
            st = (f"в сделке, {side(pos['side']).lower()}" if tr.get('status') == 'open' else
                  f"{side(pos['side']).lower()} идёт с {when(pos['signal_ts'])}, у тебя его нет: вход был до запуска журнала или пропущен")
        else:
            st = 'сигнал пропущен: слишком высокая волатильность' if skipped else 'ждёт сигнала'
        out.append([m.name, f'{m.coin} {m.tf}', KIND_RU[m.kind], st])
    return out


def open_pnl(tr, price):
    """Результат открытой сделки по текущей цене, без фандинга."""
    return tr['qty'] * tr['side'] * (price - tr['entry']) - SLIP * tr['qty'] * (tr['entry'] + price)


def table(head, rows, empty):
    if not rows:
        return f'<p class="empty">{empty}</p>'
    cell = lambda c: f'<td class="n">{c[1:]}</td>' if c[:1] == '#' else f'<td>{c}</td>'   # '#' = число, вправо
    return ('<div class="scroll"><table><thead><tr>'
            + ''.join(f'<th class="n">{h[1:]}</th>' if h[:1] == '#' else f'<th>{h}</th>' for h in head)
            + '</tr></thead><tbody>' + ''.join('<tr>' + ''.join(map(cell, r)) + '</tr>' for r in rows) + '</tbody></table></div>')


def save(path, text, encoding):
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text, encoding=encoding, newline='')
    os.replace(tmp, path)


def bot_card(folder):
    path = folder / 'data' / 'bot.json'
    if not path.exists():
        return ''
    b = json.loads(path.read_text(encoding='utf-8'))
    mode = 'остановлен' if b.get('halt') else 'новые сделки на паузе из-за просадки' if b.get('paused') else 'работает'
    line = (f"⚠ Ошибка: {escape(b['error'])}. " if b.get('error') else f'✓ Бот {mode}. ') + f"Последняя удачная сверка: {when(b.get('last_ok'))}."
    if b.get('equity') is not None:
        line += f" На счёте {num(b['equity'], 2)} $, старт {num(b['start_equity'], 2)} $."
    pos = [[c, side(1 if q > 0 else -1), f'#{abs(q):.5f}'] for c, q in (b.get('pos') or {}).items() if q]
    stops = [[k.split('@')[0], side(t['side']), f"#{t['qty']:.5f} {t['coin']}", '#' + num(t['stop'], 1), 'на бирже' if t['cid'] else 'следит бот']
             for k, t in b['trades'].items()]
    ev = [[when(e['ts']), escape(e['text'])] for e in b['events'][:15]]
    return (f'<h2>Бот на Lighter, тестовая сеть</h2><div class="card"><p class="status {"bad" if b.get("error") else ""}">{line}</p>'
            + table(['Монета', 'Позиция', '#Размер'], pos, 'Позиций нет.') + (table(['Модуль', 'Сторона', '#Размер', '#Стоп', 'Где стоп'], stops, '') if stops else '')
            + (table(['Время', 'Действия бота'], ev, '') if ev else '') + '</div>')


def render(state, cfg, folder):
    trades, prices = sorted(state['trades'].items(), key=lambda x: x[1]['ts']), state.get('prices') or {}
    closed = sorted((t for _, t in trades if t['status'] == 'closed'), key=lambda t: t['exit_ts'])
    opened = [t for _, t in trades if t['status'] == 'open']
    missed = [t for _, t in trades if t['status'] == 'missed']
    cap, pts = cfg['capital_usd'], [[state['start'], cfg['capital_usd'], 'Старт']]
    for t in closed:
        pts.append([t['exit_ts'], pts[-1][1] + t['pnl'], f"{t['module']} {sign(t['r'])}R"])
    bal = pts[-1][1]
    peak = dd = 0
    for _, e, _ in pts:
        peak = max(peak, e); dd = max(dd, 1 - e / peak)
    upnl = sum(open_pnl(t, prices.get(t['coin'], t['entry'])) for t in opened)
    # сколько потеряем от входа, если сейчас сработают все стопы (стоп в плюсе риском не считаем)
    risk = sum(max(0, -open_pnl(t, t['stop'])) for t in opened)
    wins = sum(t['pnl'] > 0 for t in closed)
    tiles = [('Баланс по закрытым сделкам', f'{num(bal, 2)} $', f'{sign((bal / cap - 1) * 100)}% от {num(cap)} $'),
             ('Открытые сделки', f'{sign(upnl)} $', f'{len(opened)} шт., без фандинга'),
             ('Убыток, если сработают все стопы', f'{num(risk, 2)} $', f'{num(risk / bal * 100, 2)}% баланса'),
             ('Закрыто сделок', str(len(closed)), f'в плюс {wins}, в минус {len(closed) - wins}'),
             ('Итог в R', sign(sum(t['r'] for t in closed)), 'R – риск одной сделки'),
             ('Наибольшая просадка', f'{num(dd * 100, 1)}%', 'по закрытым сделкам')]
    op_rows = [[t['module'], side(t['side']), when(t['ts']), '#' + num(t['entry'], 1), '#<b>' + num(t['stop'], 1) + '</b>',
                '#' + num(prices.get(t['coin'], t['entry']), 1), f"#{t['qty']:.5f} {t['coin']}", '#' + num(t['qty'] * t['entry']),
                '#' + num(t['risk_usd'], 2), '#' + sign(open_pnl(t, prices.get(t['coin'], t['entry'])))] for t in opened]
    cl_rows = [[t['module'], side(t['side']), when(t['ts']), when(t['exit_ts']), '#' + num(t['entry'], 1), '#' + num(t['exit'], 1),
                t['reason'], '#' + sign(t['pnl']), '#' + sign(t['r'])] for t in reversed(closed)]
    ev_rows = [[when(e['ts']), escape(e['text'])] for e in state['events'][:40]]
    ok = not state.get('error')
    status = (f"✓ Последняя проверка: {when(state.get('last_ok'))}" if ok else
              f"⚠ Ошибка: {escape(state['error'])}. Последняя удачная проверка: {when(state.get('last_ok'))}")
    chart = ('<p class="empty">График появится после первой закрытой сделки.</p>' if len(pts) < 2 else
             '<div id="chart"><svg role="img" aria-label="Баланс по закрытым сделкам"></svg><div id="tip" hidden></div></div>')
    html = PAGE.replace('%STATUS%', status).replace('%CLS%', '' if ok else 'bad').replace('%LAST%', str(int(state.get('last_ok') or 0)))
    html = html.replace('%TILES%', ''.join(f'<div class="tile"><span>{a}</span><b>{b}</b><small>{c}</small></div>' for a, b, c in tiles))
    html = html.replace('%OPEN%', table(['Модуль', 'Сторона', 'Вход', '#Цена входа', '#Стоп сейчас', '#Цена сейчас', '#Размер', '#Объём, $', '#Риск, $', '#Результат, $'], op_rows, 'Открытых сделок нет. Новая появится, когда придёт сигнал.'))
    html = html.replace('%CHART%', chart).replace('%POINTS%', json.dumps(pts, ensure_ascii=False).replace('<', '\\u003c'))
    html = html.replace('%MODULES%', table(['Модуль', 'Рынок', 'Правило входа', 'Сейчас'], [[escape(c) for c in r] for r in state.get('view') or []], 'Нет данных.'))
    html = html.replace('%CLOSED%', table(['Модуль', 'Сторона', 'Вход', 'Выход', '#Цена входа', '#Цена выхода', 'Причина', '#Итог, $', '#R'], cl_rows, 'Закрытых сделок пока нет.'))
    html = html.replace('%EVENTS%', table(['Время', 'Что случилось'], ev_rows, 'Оповещений пока не было.'))
    html = html.replace('%START%', when(state['start'])).replace('%MISSED%', str(len(missed)))
    html = html.replace('%BOT%', bot_card(folder))
    save(folder / 'journal.html', html, 'utf-8')

    buf = io.StringIO(); w = csv.writer(buf, delimiter=';')
    w.writerow(['Модуль', 'Монета', 'Сторона', 'Статус', 'Сигнал', 'Вход', 'Выход', 'Цена входа', 'Стоп при входе', 'Стоп', 'Цена выхода',
                'Причина', 'Размер', 'Риск $', 'Фандинг', 'Итог $', 'R'])
    ru = {'open': 'открыта', 'closed': 'закрыта', 'missed': 'пропущена'}
    f = lambda x, n: '' if x is None else f'{x:.{n}f}'.replace('.', ',')
    for _, t in trades:
        g = t.get
        w.writerow([t['module'], t['coin'], side(t['side']), ru[t['status']], when(t['signal_ts']), when(t['ts']) if g('entry') else '',
                    when(g('exit_ts')) if g('exit_ts') else '', f(g('entry'), 1), f(g('stop0'), 1), f(g('stop'), 1), f(g('exit'), 1),
                    g('reason', ''), f(g('qty'), 6), f(g('risk_usd'), 2), f(g('fund'), 6), f(g('pnl'), 2), f(g('r'), 3)])
    try:
        save(folder / 'trades.csv', buf.getvalue(), 'utf-8-sig')
    except PermissionError:
        pass   # файл открыт в Excel: обновится при следующем запуске


PAGE = '''<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="300"><title>Мой журнал сделок</title>
<style>
:root{color-scheme:light;--bg:#f6f6f5;--card:#fff;--ink:#191919;--mute:#666;--line:#e4e4e2;--s1:#257de0;--bad:#dc3c3d}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#111;--card:#191919;--ink:#efefef;--mute:#9c9c9c;--line:#333;--s1:#338ced}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 "Segoe UI",system-ui,sans-serif}
main{max-width:1180px;margin:0 auto;padding:28px 20px 60px}h1{font-size:26px;margin:0 0 4px}h2{font-size:17px;margin:32px 0 10px}
.status{margin:0;color:var(--mute)}.bad{color:var(--ink);border-left:4px solid var(--bad);padding-left:10px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:12px;margin-top:20px}
.tile,.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.tile{display:flex;flex-direction:column}.tile span,.tile small,.empty,.note{color:var(--mute)}.tile span{font-size:13px;flex:1}
.tile b{font-size:24px;font-weight:600;margin:4px 0}.empty{margin:4px 0}.note{font-size:13px;margin-top:30px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}th{font-weight:500;font-size:13px;color:var(--mute);text-align:left}
th,td{padding:8px 14px 8px 0;border-bottom:1px solid var(--line);vertical-align:top}tr:last-child td{border-bottom:0}
td:first-child{white-space:nowrap}.n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
#chart{position:relative}svg{display:block;width:100%;height:260px}svg text{fill:var(--mute);font-size:12px}
#tip{position:absolute;pointer-events:none;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:6px 10px;font-size:13px;white-space:nowrap;box-shadow:0 2px 10px #0002}
</style></head><body><main>
<h1>Мой журнал сделок</h1><p id="st" class="status %CLS%" data-last="%LAST%">%STATUS%</p>
<div class="tiles">%TILES%</div>
<h2>Открытые сделки</h2><div class="card">%OPEN%</div>
%BOT%
<h2>Баланс по закрытым сделкам, $</h2><div class="card">%CHART%</div>
<h2>Что сейчас делает стратегия</h2><div class="card">%MODULES%</div>
<h2>Закрытые сделки</h2><div class="card">%CLOSED%</div>
<h2>Последние оповещения</h2><div class="card">%EVENTS%</div>
<p class="note">Журнал ведётся с %START%. Это учёт на бумаге: цифры выше не зависят от бота. Вход записывается по цене в момент оповещения, из результата вычтены проскальзывание 0,02% на сторону и фандинг Hyperliquid. Пропущено сигналов: %MISSED%.</p>
</main><script>
const P=%POINTS%,st=document.getElementById('st'),age=Date.now()/1e3-st.dataset.last;
if(+st.dataset.last&&age>3600&&!st.classList.contains('bad')){st.classList.add('bad');st.textContent='⚠ Сканер не запускался уже '+Math.round(age/3600)+' ч. '+st.textContent.slice(2)}
const box=document.getElementById('chart');
function draw(){if(!box)return;const s=box.querySelector('svg'),W=box.clientWidth,H=260,l=64,r=16,t=12,b=26,tip=document.getElementById('tip');
s.setAttribute('viewBox',`0 0 ${W} ${H}`);const X0=P[0][0],X1=P.at(-1)[0]||X0+1,v=P.map(p=>p[1]);let lo=Math.min(...v),hi=Math.max(...v);
const raw=(hi-lo||1)/4,m=10**Math.floor(Math.log10(raw)),step=[1,2,5,10].map(k=>k*m).find(k=>k>=raw);lo=Math.floor(lo/step)*step;hi=Math.ceil(hi/step)*step;if(hi==lo)hi+=step;
const x=a=>l+(a-X0)/(X1-X0||1)*(W-l-r),y=a=>t+(hi-a)/(hi-lo)*(H-t-b),f=(a,n)=>a.toLocaleString('ru-RU',{minimumFractionDigits:n,maximumFractionDigits:n}),d=a=>new Date(a*1e3).toLocaleDateString('ru-RU');
let g='';for(let k=lo;k<=hi+step/2;k+=step)g+=`<line x1="${l}" x2="${W-r}" y1="${y(k)}" y2="${y(k)}" stroke="var(--line)"/><text x="${l-8}" y="${y(k)+4}" text-anchor="end">${f(k,step<1?2:0)}</text>`;
g+=`<text x="${l}" y="${H-6}">${d(X0)}</text><text x="${W-r}" y="${H-6}" text-anchor="end">${d(X1)}</text>`;
let q=`M${x(X0)} ${y(v[0])}`;for(let i=1;i<P.length;i++)q+=`H${x(P[i][0])}V${y(v[i])}`;
g+=`<path d="${q}" fill="none" stroke="var(--s1)" stroke-width="2" stroke-linejoin="round"/><g id="cur" visibility="hidden"><line y1="${t}" y2="${H-b}" stroke="var(--mute)"/><circle r="5" fill="var(--s1)" stroke="var(--card)" stroke-width="2"/></g>`;
s.innerHTML=g;const c=s.querySelector('#cur');
s.onpointermove=e=>{const mx=e.clientX-s.getBoundingClientRect().left;let i=0;P.forEach((p,k)=>{if(Math.abs(x(p[0])-mx)<Math.abs(x(P[i][0])-mx))i=k});const px=x(P[i][0]);
c.setAttribute('visibility','visible');c.firstChild.setAttribute('x1',px);c.firstChild.setAttribute('x2',px);c.lastChild.setAttribute('cx',px);c.lastChild.setAttribute('cy',y(v[i]));
tip.hidden=false;tip.textContent=`${d(P[i][0])} · ${P[i][2]} · ${f(v[i],2)} $`;tip.style.left=Math.max(0,Math.min(px+12,W-tip.offsetWidth))+'px';tip.style.top=Math.max(0,y(v[i])-44)+'px'};
s.onpointerleave=()=>{c.setAttribute('visibility','hidden');tip.hidden=true}}
draw();addEventListener('resize',draw);
</script></body></html>
'''
