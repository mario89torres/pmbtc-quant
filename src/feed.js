'use strict';

const WS_URL = 'wss://ws-live-data.polymarket.com';

// Feed de precios de Polymarket. Dos fuentes:
//   chainlink btc/usd  -> es la que resuelve el mercado (~1 tick/s, con lag)
//   binance  btcusdt   -> misma cadencia pero sin lag, sirve de adelanto
// El nivel de ambas NO es comparable (hay basis de decenas de dólares);
// solo los cambios de binance son informativos sobre chainlink.
class PriceFeed {
  constructor({ onTick = () => {}, log = console.log } = {}) {
    this.onTick = onTick;
    this.log = log;
    this.ws = null;
    this.closed = false;
    this.last = { chainlink: null, binance: null };
    this.backoff = 1000;
    // Marca del intento de reconexión en curso. Sin esto, un socket que
    // dispara `onerror` Y `onclose` programaría dos reconexiones en paralelo.
    this._reintento = null;
  }

  start() {
    this.closed = false;
    this._connect();
  }

  stop() {
    this.closed = true;
    if (this._reintento) clearTimeout(this._reintento);
    this._reintento = null;
    if (this.ws) this.ws.close();
  }

  // Único punto por el que se reprograma la conexión.
  //
  // Antes el reintento colgaba solo de `onclose`, y eso dejó el feed muerto 7,5
  // horas el 2026-08-12: a las 18:33:12 se cerró y programó reconexión, el
  // intento fallo con "network error or non-101 status code" —que dispara
  // `onerror` pero no siempre `onclose`— y ahí se rompió la cadena. Ni un solo
  // evento de feed después. El proceso seguía vivo grabando velas sin precio
  // de referencia, que no sirven para nada.
  _reprogramar(motivo) {
    if (this.closed || this._reintento) return;
    this.log(`[feed] ${motivo}; reconectando en ${this.backoff}ms`);
    this._reintento = setTimeout(() => {
      this._reintento = null;
      this._connect();
    }, this.backoff);
    this.backoff = Math.min(this.backoff * 2, 30000);
  }

  _connect() {
    const ws = new WebSocket(WS_URL);
    this.ws = ws;

    ws.onopen = () => {
      this.backoff = 1000;
      this.log('[feed] conectado');
      ws.send(
        JSON.stringify({
          action: 'subscribe',
          subscriptions: [
            { topic: 'crypto_prices_chainlink', type: '*' },
            { topic: 'crypto_prices', type: 'update', filters: '{"symbol":"btcusdt"}' },
          ],
        })
      );
    };

    ws.onmessage = (ev) => {
      let msg;
      try {
        msg = JSON.parse(String(ev.data));
      } catch {
        return; // el server manda algún frame vacío al abrir
      }
      const p = msg.payload;
      if (!p || !p.symbol) return;

      if (msg.topic === 'crypto_prices_chainlink' && p.symbol === 'btc/usd') {
        this._emit('chainlink', p);
      } else if (msg.topic === 'crypto_prices' && p.symbol === 'btcusdt') {
        this._emit('binance', p);
      }
    };

    // Los dos caminos reprograman. Un fallo de red antes del handshake solo
    // dispara `onerror`, así que dejarlo únicamente en `onclose` deja el feed
    // muerto para siempre. `_reprogramar` ignora el segundo aviso si ya hay un
    // intento en cola, de modo que recibir ambos no duplica la reconexión.
    ws.onerror = (e) => this._reprogramar(`error ${e.message || e.type}`);
    ws.onclose = (e) => this._reprogramar(`cerrado (${e.code})`);
  }

  _emit(source, p) {
    const tick = { source, ts: p.timestamp, price: p.value, raw: p.full_accuracy_value };
    this.last[source] = tick;
    this.onTick(tick);
  }
}

module.exports = { PriceFeed, WS_URL };
