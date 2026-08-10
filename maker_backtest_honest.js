'use strict';

// Backtest honesto del market maker sobre el libro realmente observado.
//
//   node maker_backtest_honest.js                       (dos lados, desarme 60s)
//   node maker_backtest_honest.js --sides one           (solo Up, para comparar)
//   node maker_backtest_honest.js --unwind 0            (sin desarme)
//   node maker_backtest_honest.js --fill-model touch
//   node maker_backtest_honest.js --fee-bps 20
//
// Sustituye a la simulación de run_full_rigorous_backtest.js, que decidía los
// fills con Math.random() y calculaba el beneficio como `spread * tamaño`, una
// expresión que no puede ser negativa: no había ningún camino de código que
// perdiera dinero, así que su PnL solo podía subir.
//
// La pieza estructural: en un binario, Up + Down = 1. Un par emparejado paga
// exactamente $1 al vencimiento pase lo que pase, así que el riesgo NO es el
// inventario total sino el DESBALANCE |invUp - invDown|. Cotizar los dos lados
// convierte casi todo el inventario en cobertura en vez de en apuesta.

const Database = require('better-sqlite3');
const path = require('path');

const args = process.argv.slice(2);
const opt = (nombre, porDefecto) =>
  args.includes(nombre) ? args[args.indexOf(nombre) + 1] : porDefecto;

const feeBps = Number(opt('--fee-bps', 0));
const sides = opt('--sides', 'both');            // 'both' | 'one'
const unwindSecs = Number(opt('--unwind', 60));  // segundos antes del cierre para aplanar
const fillModel = opt('--fill-model', 'cross');  // 'cross' | 'touch'

if (!['both', 'one'].includes(sides)) { console.error('--sides: both | one'); process.exit(1); }
if (!['cross', 'touch'].includes(fillModel)) { console.error('--fill-model: cross | touch'); process.exit(1); }

const db = new Database(path.join(__dirname, 'pmbtc.db'), { readonly: true });

const BANKROLL_USD = 25.0;
const ORDER_USD = 4.0;
const MAX_INVENTORY_ORDERS = 5;
const MIN_SPREAD = 0.008;
const T_MIN = 30;
const T_MAX = 870;

const velas = db
  .prepare('SELECT start_ts, outcome FROM buckets WHERE outcome IS NOT NULL ORDER BY start_ts')
  .all();
const qTicks = db.prepare(
  `SELECT t_left, up_bid, up_ask, down_bid, down_ask
   FROM ticks WHERE start_ts=? ORDER BY ts`
);

// ---- acumuladores --------------------------------------------------------------

let fills = 0, fillsCompra = 0, fillsVenta = 0, fillsDesarme = 0;
let pnlSpread = 0, pnlVencimiento = 0, costeDesarme = 0;
let volumenUsd = 0;
let velasConExposicion = 0;
let sumaExposicion = 0;
const pnlPorVela = [];

for (const v of velas) {
  const ticks = qTicks
    .all(v.start_ts)
    .filter((t) => t.t_left >= T_MIN && t.t_left <= T_MAX &&
                   t.up_bid != null && t.up_ask != null &&
                   (sides === 'one' || (t.down_bid != null && t.down_ask != null)));
  if (ticks.length < 2) continue;

  // Un libro por lado. Con --sides one solo se opera "Up", como hacía la
  // versión anterior, para poder comparar manzanas con manzanas.
  const libros = sides === 'both' ? ['up', 'down'] : ['up'];
  const inv = { up: 0, down: 0 };
  const coste = { up: 0, down: 0 };
  let efectivo = BANKROLL_USD;
  let pnlVela = 0;

  const bid = (t, s) => (s === 'up' ? t.up_bid : t.down_bid);
  const ask = (t, s) => (s === 'up' ? t.up_ask : t.down_ask);

  for (let i = 0; i < ticks.length - 1; i++) {
    const ahora = ticks[i];
    const sig = ticks[i + 1];

    // --- Fase de desarme: aplanar el DESBALANCE antes del vencimiento ---
    // Solo sobra la parte no emparejada; los pares Up+Down ya valen $1 seguros.
    if (unwindSecs > 0 && ahora.t_left <= unwindSecs) {
      const exceso = sides === 'both' ? inv.up - inv.down : inv.up;
      if (Math.abs(exceso) > 1e-6) {
        const s = exceso > 0 ? 'up' : 'down';
        const qty = Math.abs(exceso);
        const precio = bid(ahora, s);        // se cruza el spread: se vende al bid
        if (precio != null && qty > 1e-9) {
          const ingreso = qty * precio;
          const base = qty * coste[s];
          pnlVela += ingreso - base;
          costeDesarme += ingreso - base;
          inv[s] -= qty;
          efectivo += ingreso;
          volumenUsd += ingreso;
          fills++; fillsDesarme++;
          if (inv[s] < 1e-9) { inv[s] = 0; coste[s] = 0; }
        }
      }
      continue; // ya no se cotiza en la zona de desarme
    }

    for (const s of libros) {
      const b = bid(ahora, s), a = ask(ahora, s);
      if (b == null || a == null) continue;
      const spread = a - b;
      if (spread < MIN_SPREAD) continue;

      const maxContratos = (ORDER_USD * MAX_INVENTORY_ORDERS) / Math.max(a, 0.01);
      const skew = (inv[s] / Math.max(maxContratos, 1e-9)) * 0.008;

      const miBid = inv[s] < maxContratos ? b : null;
      const miAsk = inv[s] > 0 ? Math.min(0.99, a + skew) : null;

      const bSig = bid(sig, s), aSig = ask(sig, s);
      if (bSig == null || aSig == null) continue;

      const compraLlena = fillModel === 'cross' ? aSig <= miBid : bSig <= miBid;
      const ventaLlena = fillModel === 'cross' ? bSig >= miAsk : aSig >= miAsk;

      if (miBid != null && compraLlena) {
        const presupuesto = Math.min(ORDER_USD, efectivo);
        if (presupuesto > 0.01) {
          const qty = presupuesto / miBid;
          const c = qty * miBid;             // al precio propio, no al mejorado
          coste[s] = (inv[s] * coste[s] + c) / (inv[s] + qty);
          inv[s] += qty;
          efectivo -= c;
          volumenUsd += c;
          fills++; fillsCompra++;
        }
      }

      if (miAsk != null && ventaLlena) {
        const qty = Math.min(inv[s], ORDER_USD / miAsk);
        if (qty > 1e-9) {
          const ingreso = qty * miAsk;
          const base = qty * coste[s];
          pnlVela += ingreso - base;
          pnlSpread += ingreso - base;
          inv[s] -= qty;
          efectivo += ingreso;
          volumenUsd += ingreso;
          fills++; fillsVenta++;
          if (inv[s] < 1e-9) { inv[s] = 0; coste[s] = 0; }
        }
      }
    }
  }

  // --- Liquidación al vencimiento ---
  // Cada token paga 1 si su lado gana. Los pares emparejados se compensan solos;
  // lo que decide es el desbalance que haya quedado.
  const exposicion = Math.abs(inv.up - inv.down);
  if (inv.up > 1e-9 || inv.down > 1e-9) {
    if (exposicion > 1e-6) { velasConExposicion++; sumaExposicion += exposicion; }
    const valorUp = v.outcome === 'Up' ? 1.0 : 0.0;
    const valorDown = v.outcome === 'Down' ? 1.0 : 0.0;
    const res =
      inv.up * (valorUp - coste.up) + inv.down * (valorDown - coste.down);
    pnlVela += res;
    pnlVencimiento += res;
  }

  pnlPorVela.push(pnlVela);
}

// ---- resultados ------------------------------------------------------------------

const bruto = pnlSpread + costeDesarme + pnlVencimiento;
const fees = volumenUsd * (feeBps / 10000);
const neto = bruto - fees;

const boot = [];
for (let i = 0; i < 2000; i++) {
  let s = 0;
  for (let j = 0; j < pnlPorVela.length; j++) s += pnlPorVela[Math.floor(Math.random() * pnlPorVela.length)];
  boot.push(s);
}
boot.sort((a, b) => a - b);
const lo = boot[Math.floor(0.025 * boot.length)];
const hi = boot[Math.floor(0.975 * boot.length)];

const n = Math.max(pnlPorVela.length, 1);
const perdedoras = pnlPorVela.filter((p) => p < 0).length;
const d = (x) => `${x >= 0 ? '+' : ''}$${x.toFixed(2)}`;

console.log('=== market maker, backtest honesto ===');
console.log(`lados cotizados:        ${sides === 'both' ? 'Up y Down (par cubierto)' : 'solo Up'}`);
console.log(`modelo de fill:         ${fillModel} (${fillModel === 'cross' ? 'seleccion adversa 100%' : 'seleccion adversa 0%'})`);
console.log(`desarme:                ${unwindSecs > 0 ? `ultimos ${unwindSecs}s` : 'desactivado'}`);
console.log(`banca:                  $${BANKROLL_USD} por vela (limite duro)`);
console.log(`velas evaluadas:        ${n}`);
console.log(`fills:                  ${fills} (${fillsCompra} compras, ${fillsVenta} ventas, ${fillsDesarme} de desarme)`);
console.log(`volumen operado:        $${volumenUsd.toFixed(2)}`);
console.log(`velas con exposicion neta al cierre: ${velasConExposicion} (${((100 * velasConExposicion) / n).toFixed(1)}%)`);
if (velasConExposicion) console.log(`  desbalance medio:     ${(sumaExposicion / velasConExposicion).toFixed(1)} contratos`);

console.log(`\nPnL por captura de spread: ${d(pnlSpread)}`);
console.log(`PnL del desarme:           ${d(costeDesarme)}`);
console.log(`PnL por vencimiento:       ${d(pnlVencimiento)}`);
console.log(`PnL bruto:                 ${d(bruto)}`);
if (feeBps) console.log(`fees (${feeBps} bps):            -$${fees.toFixed(2)}`);
console.log(`PnL neto:                  ${d(neto)}`);
console.log(`  IC 95% bootstrap:        [${d(lo)}, ${d(hi)}]`);
console.log(`  por vela:                ${d(neto / n)} sobre banca de $${BANKROLL_USD} (${((100 * neto) / n / BANKROLL_USD).toFixed(1)}%)`);
console.log(`velas en perdida:          ${perdedoras}/${n} (${((100 * perdedoras) / n).toFixed(1)}%)`);

console.log(
  `\n${lo > 0 ? 'El IC queda por ENCIMA de cero: hay captura real de spread.'
    : hi < 0 ? 'El IC queda por DEBAJO de cero: la estrategia pierde.'
    : 'El IC CRUZA cero: no se distingue de la nada.'}`
);
