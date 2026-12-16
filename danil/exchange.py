"""Тонкая обёртка над официальным SDK Lighter. Только ТЕСТОВАЯ сеть: адрес зашит, основной сети в коде нет."""
import asyncio, time

import lighter
from lighter.endpoint_profiles import TESTNET

COINS = ('BTC', 'ETH')
SL_SLIP = 0.03      # стоп исполняется рынком, но не хуже 3% от уровня (как в примере SDK)
MKT_SLIP = 0.01     # обычный ордер не хуже 1% от текущей цены


class Lighter:
    def __init__(self, cfg):
        if cfg.get('network') != 'testnet':
            raise RuntimeError('Бот работает только в тестовой сети Lighter')
        self.loop = asyncio.new_event_loop()
        self.acc, self.key = int(cfg['account_index']), int(cfg['api_key_index'])
        self.loop.run_until_complete(self._open(cfg['api_private_key']))

    async def _open(self, private_key):
        self.c = lighter.SignerClient(TESTNET.api_url, self.acc, {self.key: private_key}, chain_id=TESTNET.chain_id)
        self.accounts = lighter.AccountApi(self.c.api_client)

    def close(self):
        self.loop.run_until_complete(self.c.close()); self.loop.close()

    def _do(self, coro):
        return self.loop.run_until_complete(asyncio.wait_for(coro, 30))

    def _tx(self, coro):
        _, resp, err = self._do(coro)
        if err or resp is None or resp.code != 200:
            raise RuntimeError(f'Lighter отклонил запрос: {err or getattr(resp, "message", None)}'[:200])

    def check(self):
        err = self.c.check_client()
        if err:
            raise RuntimeError(f'Ключ Lighter не подходит: {err}'[:200])

    def markets(self):
        d = self._do(self.c.order_api.order_book_details()).order_book_details
        self.m = {x.symbol: dict(id=x.market_id, mark=float(x.mark_price), size_dec=x.supported_size_decimals, price_dec=x.supported_price_decimals,
                                 min_base=float(x.min_base_amount), min_quote=float(x.min_quote_amount))
                  for x in d if x.symbol in COINS and x.market_type == 'perp' and x.status == 'active'}
        if len(self.m) != len(COINS):
            raise RuntimeError('На Lighter сейчас не торгуется BTC или ETH')
        return self.m

    def account(self):
        a = self._do(self.accounts.account(by='index', value=str(self.acc))).accounts[0]
        ids = {m['id']: c for c, m in self.m.items()}
        pos = {c: 0.0 for c in COINS}
        for p in a.positions:
            if float(p.position):
                if p.market_id not in ids:
                    raise RuntimeError(f'На счёте есть чужая позиция {p.symbol}. Боту нужен отдельный счёт')
                pos[ids[p.market_id]] = float(p.position) * (1 if p.sign > 0 else -1)
        return dict(equity=float(a.total_asset_value), pos=pos)

    def _auth(self):
        tok, err = self.c.create_auth_token_with_expiry(api_key_index=self.key)
        if err:
            raise RuntimeError(f'Не удалось подписать запрос: {err}'[:200])
        return tok

    def orders(self):
        """Активные ордера по BTC и ETH, в том числе стопы, которые ждут цены."""
        out = []
        for coin, m in self.m.items():
            for o in self._do(self.c.order_api.account_active_orders(authorization=self._auth(), account_index=self.acc, market_id=m['id'])).orders:
                out.append(dict(cid=o.client_order_index, index=o.order_index, coin=coin, qty=float(o.remaining_base_amount),
                                trigger=float(o.trigger_price), is_ask=o.is_ask, reduce_only=o.reduce_only, expiry=o.order_expiry / (1000 if o.order_expiry > 1e11 else 1)))
        return out

    def filled(self, cids):
        """Какие из ордеров исполнились хотя бы частично."""
        done = self._do(self.c.order_api.account_inactive_orders(authorization=self._auth(), account_index=self.acc, limit=100)).orders
        return {o.client_order_index for o in done if o.client_order_index in cids and float(o.filled_base_amount) > 0}

    def _int(self, coin, qty, price):
        m = self.m[coin]
        return round(qty * 10 ** m['size_dec']), round(price * 10 ** m['price_dec'])

    def market(self, coin, signed_qty, reduce_only, cid):
        buy = signed_qty > 0
        q, p = self._int(coin, abs(signed_qty), self.m[coin]['mark'] * (1 + MKT_SLIP if buy else 1 - MKT_SLIP))
        self._tx(self.c.create_market_order(self.m[coin]['id'], cid, q, p, not buy, reduce_only=reduce_only))

    def stop(self, coin, side, qty, trigger, cid):
        """Стоп для позиции side (+1 лонг). Всегда reduce-only: открыть новую позицию он не может."""
        q, t = self._int(coin, qty, trigger)
        _, p = self._int(coin, qty, trigger * (1 - side * SL_SLIP))
        self._tx(self.c.create_sl_order(self.m[coin]['id'], cid, q, t, p, side == 1, reduce_only=True))

    def cancel(self, order):
        self._tx(self.c.cancel_order(self.m[order['coin']]['id'], order['index']))

    def pause(self, sec=2):
        time.sleep(sec)
