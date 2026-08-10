'use strict';

// ¿Compensa cotizar DENTRO del spread (mejorando el bid) en vez de en el toque?
//
//   node maker_inside_spread.js
//   node maker_inside_spread.js --deltas 0,0.1,0.25,0.5,0.75,0.9
//
// La idea: renunciar a parte del margen del toque a cambio de prioridad de
// cola. Si mi bid mejora al bid vigente (bid_mio = bid + delta*spread), en
// prioridad precio-tiempo cualquier venta que hubiera cruzado el bid viejo me
// cruza a mí primero -- no comparto cola con quien se quedó al precio peor.
// Y además capturo flujo NUEVO: ventas dispuestas a un precio entre el bid
// viejo y el mio, que antes no llegaban a cruzar nada.
//
// Fill: un trade me llena si trade.price <= mi_bid. Es mas fuerte que el
// modelo "en el toque" de pair_maker.js/adverse_selection.js porque aqui SI
// soy el mejor precio (dentro de las limitaciones de abajo), no un candidato
// mas en la cola del bid antiguo.
//
// LIMITE HONESTO, y es serio: los precios de trades vienen del mercado REAL,
// donde mi cotizacion mejorada nunca existio. Un taker agresivo que vendio al
// precio historico habria vendido igual (o mejor) contra mi bid mejorado, asi
// que usar "trade.price <= mi_bid" como criterio de fill es razonable para
// flujo agresivo. Pero no puedo saber si mi propia cotizacion habria cambiado
// el comportamiento de otros market makers (podrian haber mejorado tambien, o
// el spread real podria haberse movido). Esto sigue siendo una cota superior,
// no una prediccion de PnL real.

const Database = require('better-sqlite3');
const path = require('path');

const args = process.argv.slice(2);
const deltas = (args.includes('--deltas')
  ? args[args.indexOf('--deltas') + 1].split(',').map(Number)
  : [0, 0.1, 0.25, 0.5, 0.75, 0.9]
);
const VENTANA = args.includes('--ventana') ? Number(args[args.indexOf('--ventana') + 1]) : 10;

const db = new Database(path.join(__dirname, 'pmbtc.db'), { readonly: true });

const BANKROLL = 25.0;
const ORDER_USD = 4.0;
const T_MIN = 30, T_MAX = 870;
const MIN_SPREAD = 0.008; // mismo filtro que el resto de los scripts

const velas = db
  .prepare(`SELECT start_ts, outcome FROM buckets
            WHERE outcome IS NOT NULL AND start_ts IN (SELECT DISTINCT start_ts FROM trades)
            ORDER BY start_ts`)
  .all();

const qLibro = db.prepare(
  `SELECT ts, up_bid, up_ask, down_bid, down_ask FROM ticks
   WHERE start_ts=? AND up_bid IS NOT NULL AND down_bid IS NOT NULL
     AND up_ask IS NOT NULL AND down_ask IS NOT NULL ORDER BY ts`
);
const qTrades = db.prepare(
  `SELECT ts, outcome, price, size FROM trades
   WHERE start_ts=? AND ts>=? AND ts<? ORDER BY ts`
);

// Se cachea el libro y los trades una sola vez; se re-simula por cada delta.
const cache = velas.map((v) => {
  const libro = qLibro.all(v.start_ts).map((r) => ({ sec: Math.floor(r.ts / 1000), ...r }));
  const porSeg = new Map();
  for (const l of libro) porSeg.set(l.sec, l);
  const trades = qTrades.all(v.start_ts, v.start_ts + T_MIN, v.start_ts + T_MAX);
  return { v, porSeg, trades };
});

function libroEn(porSeg, sec) {
  for (let d = 0; d <= 3; d++) {
    if (porSeg.has(sec - d)) return porSeg.get(sec - d);
    if (porSeg.has(sec + d)) return porSeg.get(sec + d);
  }
  return null;
}

function simular(delta, { presupuestoInfinito = false } = {}) {
  let pnlTotal = 0, costeTotal = 0, cobradoTotal = 0;
  let fillsUp = 0, fillsDown = 0;
  let ventanasConPar = 0, ventanasConFill = 0;
  const pnlPorVela = [];

  for (const { v, porSeg, trades } of cache) {
    if (!trades.length || porSeg.size < 2) { pnlPorVela.push(0); continue; }

    // Con banca fija por vela, pagar mas caro por contrato compra MENOS
    // contratos con el mismo dinero, y el presupuesto se agota antes cuanto
    // mas permisivo es el criterio de fill: eso hacia bajar "fills" al subir
    // delta, mezclando el efecto que se queria medir (mas cola capturada) con
    // un artefacto de caja. Por eso el barrido corre SIN tope de caja: mide la
    // economia pura del precio, no cuanto cabe en $25.
    let efectivo = presupuestoInfinito ? Infinity : BANKROLL;
    let qUp = 0, qDown = 0, gasto = 0;

    for (const t of trades) {
      const l = libroEn(porSeg, t.ts);
      if (!l) continue;
      const esUp = t.outcome === 'Up';
      const bid = esUp ? l.up_bid : l.down_bid;
      const ask = esUp ? l.up_ask : l.down_ask;
      const spread = ask - bid;
      if (spread < MIN_SPREAD) continue;

      // Mi cotización, mejorando el bid vigente sin llegar a cruzar el ask.
      const miBid = Math.min(bid + delta * spread, ask - 0.001);
      if (t.price > miBid + 1e-9) continue;

      const presupuesto = Math.min(ORDER_USD, efectivo);
      if (presupuesto <= 0.01) continue;
      const qty = Math.min(presupuesto / miBid, t.size);
      if (qty <= 1e-9) continue;

      const coste = qty * miBid;
      if (efectivo !== Infinity) efectivo -= coste;
      gasto += coste;
      if (esUp) { qUp += qty; fillsUp++; } else { qDown += qty; fillsDown++; }
    }

    if (qUp <= 1e-9 && qDown <= 1e-9) { pnlPorVela.push(0); continue; }
    ventanasConFill++;
    if (Math.min(qUp, qDown) > 1e-9) ventanasConPar++;

    const cobrado = (v.outcome === 'Up' ? qUp : 0) + (v.outcome === 'Down' ? qDown : 0);
    const pnl = cobrado - gasto;
    pnlTotal += pnl; costeTotal += gasto; cobradoTotal += cobrado;
    pnlPorVela.push(pnl);
  }

  const n = pnlPorVela.length;
  const boot = [];
  for (let i = 0; i < 2000; i++) {
    let s = 0;
    for (let j = 0; j < n; j++) s += pnlPorVela[Math.floor(Math.random() * n)];
    boot.push(s);
  }
  boot.sort((a, b) => a - b);
  const lo = boot[Math.floor(0.025 * boot.length)], hi = boot[Math.floor(0.975 * boot.length)];

  return {
    n, fillsUp, fillsDown, fills: fillsUp + fillsDown,
    costeTotal, cobradoTotal, pnlTotal, lo, hi,
    ventanasConPar, ventanasConFill,
  };
}

function tabla(titulo, opciones) {
  console.log(`\n${titulo}`);
  console.log('delta   fills   volumen    ROI%     margen/fill   IC 95% del PnL');
  for (const delta of deltas) {
    const r = simular(delta, opciones);
    const d = (x) => `${x >= 0 ? '+' : ''}$${x.toFixed(2)}`;
    const roi = r.costeTotal > 0 ? (100 * r.pnlTotal) / r.costeTotal : 0;
    const margenFill = r.fills > 0 ? (100 * r.pnlTotal) / r.fills : 0;
    console.log(
      `${delta.toFixed(2)}   ${String(r.fills).padStart(6)}   $${r.costeTotal.toFixed(0).padStart(7)}   ` +
      `${roi >= 0 ? '+' : ''}${roi.toFixed(2)}%   ${margenFill >= 0 ? '+' : ''}${margenFill.toFixed(3)}c` +
      `        [${d(r.lo)}, ${d(r.hi)}]`
    );
  }
}

console.log('=== cotizar dentro del spread: barrido de delta ===');
console.log('delta=0.00 -> en el toque. delta=0.90 -> casi cruzando el ask (maxima prioridad).');
console.log('Se corre SIN tope de caja para aislar la economia del precio del efecto de que la');
console.log('banca de $25 se agota antes cuanto mas inclusivo es el criterio de fill.');

tabla('--- economia pura (presupuesto ilimitado por vela) ---', { presupuestoInfinito: true });
tabla('--- con banca real de $25 por vela, para referencia ---', { presupuestoInfinito: false });

console.log('\nComo leerlo:');
console.log('- "margen/fill" es el PnL medio por CONTRATO capturado: si cae con delta, el peor');
console.log('  precio pesa mas que la cola ganada y conviene quedarse en el toque.');
console.log('- "ROI%" es sobre el capital desplegado: compara eficiencia de capital entre deltas,');
console.log('  no volumen absoluto.');
console.log('- La tabla con banca real muestra el efecto practico: si el ROI% ahi sube con delta');
console.log('  a pesar de que el margen/fill baja, es porque el capital limitado se convierte en');
console.log('  MAS contratos ganadores por vela (mejor rotacion), no porque cada fill sea mejor.');
console.log('\nLimite: "fills" cuenta solo trades que ya cruzaron el toque VIEJO o el hueco nuevo');
console.log('abierto por delta. No modela si otro maker tambien mejora el precio y hay que');
console.log('compartir cola con el en igualdad de condiciones.');
