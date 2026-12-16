"""Создаёт ключ бота для ТЕСТОВОЙ сети Lighter. Запуск: .venv\\Scripts\\python setup_key.py

Ключ рождается на этом компьютере. Кошелёк только подписывает сообщение в браузере:
приватный ключ кошелька и seed-фраза не нужны и нигде не спрашиваются.
"""
import asyncio, json, re, secrets, sys, webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import lighter
from lighter.endpoint_profiles import TESTNET
from lighter.signer_client import create_api_key, decode_and_free

OUT, PORT, KEY_INDEX = Path(__file__).resolve().parent / 'lighter.json', 8777, 7     # 0-3 заняты сайтом Lighter
TOKEN, ctx, loop = secrets.token_urlsafe(24), {}, asyncio.new_event_loop()


async def find_account(address):
    api = lighter.ApiClient(lighter.Configuration(host=TESTNET.api_url))
    try:
        subs = (await lighter.AccountApi(api).accounts_by_l1_address(l1_address=address)).sub_accounts
        return min(a.index for a in subs)
    finally:
        await api.close()


async def prepare(address):
    """Новая пара ключей и сообщение, которое должен подписать кошелёк."""
    if not re.fullmatch(r'0x[0-9a-fA-F]{40}', address):
        raise ValueError('неверный адрес кошелька')
    try:
        acc = await find_account(address)
    except lighter.exceptions.ApiException:
        raise ValueError('у этого кошелька нет счёта в тестовой сети. Сначала зайди на testnet.app.lighter.xyz и подключи его')
    private, public, err = create_api_key()
    if err:
        raise RuntimeError(err)
    c = lighter.SignerClient(TESTNET.api_url, acc, {KEY_INDEX: private}, chain_id=TESTNET.chain_id)
    try:
        nonce = (await c.tx_api.next_nonce(account_index=acc, api_key_index=KEY_INDEX)).nonce
        r = c.signer.SignChangeECDSAPubKey(public.encode(), c.SKIP_NONCE_OFF, nonce, KEY_INDEX, acc)
        info, msg, err = decode_and_free(r.txInfo), decode_and_free(r.messageToSign), decode_and_free(r.err)
        decode_and_free(r.txHash)
        if err:
            raise RuntimeError(err)
    finally:
        await c.close()
    ctx.update(account=acc, private=private, info=json.loads(info), type=r.txType)
    return dict(account=acc, message=msg)


async def finish(signature):
    """Отправляет подписанную регистрацию ключа, проверяет его и только потом сохраняет."""
    if not re.fullmatch(r'0x[0-9a-fA-F]{130}', signature):
        raise ValueError('кошелёк вернул неверную подпись')
    acc, private = ctx['account'], ctx['private']
    c = lighter.SignerClient(TESTNET.api_url, acc, {KEY_INDEX: private}, chain_id=TESTNET.chain_id)
    try:
        r = await c.send_tx(tx_type=ctx['type'], tx_info=json.dumps({**ctx['info'], 'L1Sig': signature}))
        if r.code != 200:
            raise RuntimeError(r.message)
        for _ in range(10):
            await asyncio.sleep(3)
            err = c.check_client()
            if not err:
                break
        else:
            raise RuntimeError(f'ключ не заработал: {err}')
    finally:
        await c.close()
    OUT.write_text(json.dumps(dict(network='testnet', account_index=acc, api_key_index=KEY_INDEX, api_private_key=private), indent=1), encoding='utf-8')
    ctx['saved'] = True
    return dict(account=acc)


PAGE = '''<!DOCTYPE html><html lang="ru"><meta charset="utf-8"><title>Ключ бота, тестовая сеть</title>
<style>body{font:17px/1.5 "Segoe UI",sans-serif;max-width:620px;margin:60px auto;padding:0 20px;color:#191919}button{font:inherit;padding:10px 20px;border:0;border-radius:8px;background:#257de0;color:#fff;cursor:pointer}button:disabled{opacity:.5}pre{white-space:pre-wrap;background:#f3f3f2;padding:12px;border-radius:8px;font-size:13px}</style>
<h1>Ключ бота для тестовой сети Lighter</h1><p>Кошелёк попросит подключиться и подписать одно сообщение. Это не перевод и не требует комиссии. Seed-фразу здесь не спрашивают.</p>
<button id="b">Подключить кошелёк</button><p id="s"></p><pre id="m" hidden></pre><script>
const T='%TOKEN%',s=document.getElementById('s'),m=document.getElementById('m'),b=document.getElementById('b');
const call=async(p,d)=>{const r=await fetch(p,{method:'POST',headers:{'X-Token':T,'Content-Type':'application/json'},body:JSON.stringify(d)}),j=await r.json();if(j.error)throw Error(j.error);return j};
b.onclick=async()=>{b.disabled=true;try{if(!window.ethereum)throw Error('в этом браузере нет кошелька. Открой эту страницу там, где стоит MetaMask или Rabby');
const [a]=await ethereum.request({method:'eth_requestAccounts'});s.textContent='Готовлю ключ…';const p=await call('/prepare',{address:a});
m.hidden=false;m.textContent=p.message;s.textContent='Подпиши в кошельке это сообщение:';const g=await ethereum.request({method:'personal_sign',params:['0x'+[...new TextEncoder().encode(p.message)].map(x=>x.toString(16).padStart(2,'0')).join(''),a]});
s.textContent='Регистрирую ключ, это до 30 секунд…';const f=await call('/finish',{signature:g});m.hidden=true;s.textContent='Готово. Счёт '+f.account+', ключ сохранён на компьютере. Страницу можно закрыть.'}
catch(e){s.textContent='Не получилось: '+(e.message||e);b.disabled=false}}
</script></html>'''


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, body, kind='application/json', code=200):
        body = body.encode()
        self.send_response(code); self.send_header('Content-Type', kind + '; charset=utf-8'); self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Frame-Options', 'DENY'); self.end_headers(); self.wfile.write(body)

    def local(self):      # чужой сайт не должен достучаться до этой страницы
        return self.headers.get('Host') == f'127.0.0.1:{PORT}'

    def do_GET(self):
        if self.local() and self.path == '/':
            self.reply(PAGE.replace('%TOKEN%', TOKEN), 'text/html')
        else:
            self.reply('{}', code=404)

    def do_POST(self):
        if not self.local() or not secrets.compare_digest(self.headers.get('X-Token', ''), TOKEN):
            return self.reply('{}', code=403)
        d = json.loads(self.rfile.read(min(int(self.headers.get('Content-Length', 0)), 10_000)))
        try:
            job = prepare(d['address']) if self.path == '/prepare' else finish(d['signature'])
            self.reply(json.dumps(loop.run_until_complete(job), ensure_ascii=False))
        except Exception as ex:
            self.reply(json.dumps({'error': str(ex)[:300]}, ensure_ascii=False))


if __name__ == '__main__':
    if OUT.exists():
        sys.exit('lighter.json уже есть. Если нужен новый ключ, сначала переименуй старый файл')
    print(f'Открой в браузере с кошельком: http://127.0.0.1:{PORT}/  (закрыть: Ctrl+C)')
    webbrowser.open(f'http://127.0.0.1:{PORT}/')
    srv = HTTPServer(('127.0.0.1', PORT), Handler)
    while not ctx.get('saved'):
        srv.handle_request()
    print('Ключ сохранён в lighter.json. Никому его не показывай.')
