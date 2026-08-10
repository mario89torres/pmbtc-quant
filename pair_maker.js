'use strict';

// ¿Es viable el maker de PARES? Medido con operaciones reales.
//
//   node pair_maker.js
//   node pair_maker.js --ventana 10     (segundos para considerar un par simultaneo)
//
// La estructura: en un binario, Up + Down = 1. Si un maker cotiza bid en los
// dos libros y le llenan AMBOS, compra el par por up_bid + down_bid (~0.990) y
// cobra $1.00 al vencimiento. Beneficio ~1 centavo, sin riesgo direccional y
// sin fees (los makers no pagan; solo los takers).
//
// Dos advertencias que costaron una version anterior de este script:
//
//   1. El par solo cubre si las dos patas se compran CASI A LA VEZ. Comprar Up
//      a 0.60 en t=100 y Down a 0.60 en t=500 cuesta 1.20: no es cobertura,
//      es una perdida de 20 centavos. Por eso se exige una ventana temporal.
//   2. El PnL se calcula por flujo de caja directo (lo pagado contra lo
//      cobrado), nunca emparejando costes medios: promediar patas compradas en
//      regimenes de precio distintos fabrica margenes que no existen.
//
// LIMITE HONESTO: mide que EXISTIO flujo capaz de llenarnos, o sea la cota
// superior. Lo que capture un maker concreto depende de su posicion en la cola,
// que estos datos no contienen.

const Database = require('better-sqlite3');
const path = require('path');

const args = process.argv.slice(2);
const VENTANA = args.includes('--ventana') ? Number(args[args.indexOf('--ventana') + 1]) : 10;

const db = new Database(path.join(__dirname, 'pmbtc.db'), { readonly: true });

const BANKROLL = 25.0;
const ORDER_USD = 4.0;
const T_MIN = 30, T_MAX = 870;

const velas = db
  .prepare(`SELECT start_ts, outcome FROM buckets
            WHERE outcome IS NOT NULL AND start_ts IN (SELECT DISTINCT start_ts FROM trades)
            ORDER BY start_ts`)
  .all();

const qLibro = db.prepare(
  `SELECT ts, up_bid, down_bid FROM ticks
   WHERE start_ts=? AND up_bid IS NOT NULL AND down_bid IS NOT NULL ORDER BY ts`
);
const qTrades = db.prepare(
  `SELECT ts, outcome, price, size FROM trades
   WHERE start_ts=? AND ts>=? AND ts<? ORDER BY ts`
);

// --- A) PnL exacto de un maker de dos lados con caja limitada -------------------
let pnlTotal = 0, costeTotal = 0, cobradoTotal = 0;
let fillsUp = 0, fillsDown = 0;
const pnlPorVela = [];

// --- B) Oportunidad de par simultaneo -------------------------------------------
let ventanasConPar = 0, paresPosibles = 0, sumaCosteParReal = 0;
let paresBaratos = 0;

for (const v of velas) {
  const libro = qLibro.all(v.start_ts).map((r) => ({ sec: Math.floor(r.ts / 1000), ...r }));
  if (libro.length < 2) continue;
  const porSeg = new Map();
  for (const l of libro) porSeg.set(l.sec, l);
  const libroEn = (sec) => {
    for (let d = 0; d <= 3; d++) {
      if (porSeg.has(sec - d)) return porSeg.get(sec - d);
      if (porSeg.has(sec + d)) return porSeg.get(sec + d);
    }
    return null;
  };

  const trades = qTrades.all(v.start_ts, v.start_ts + T_MIN, v.start_ts + T_MAX);
  if (!trades.length) { pnlPorVela.push(0); continue; }

  let efectivo = BANKROLL;
  let qUp = 0, qDown = 0, gasto = 0;
  // Fills recientes por lado, para detectar pares dentro de la ventana.
  const ultimoUp = [], ultimoDown = [];

  for (const t of trades) {
    const l = libroEn(t.ts);
    if (!l) continue;
    const esUp = t.outcome === 'Up';
    const miBid = esUp ? l.up_bid : l.down_bid;
    if (miBid == null || t.price > miBid + 1e-9) continue;

    // Restriccion de caja: es el unico tope que tiene sentido. Un tope en
    // contratos derivado del precio instantaneo se dispara cuando el precio
    // baja, que es como la version anterior acumulaba 984 contratos.
    const presupuesto = Math.min(ORDER_USD, efectivo);
    if (presupuesto <= 0.01) continue;
    const qty = Math.min(presupuesto / miBid, t.size);
    if (qty <= 1e-9) continue;

    const coste = qty * miBid;
    efectivo -= coste;
    gasto += coste;
    if (esUp) { qUp += qty; fillsUp++; ultimoUp.push({ sec: t.ts, precio: miBid }); }
    else { qDown += qty; fillsDown++; ultimoDown.push({ sec: t.ts, precio: miBid }); }

    // B) ¿habia una pata del otro lado dentro de la ventana? Si la suma de los
    // dos precios REALES es < 1, ese par era dinero seguro.
    const otros = esUp ? ultimoDown : ultimoUp;
    for (let i = otros.length - 1; i >= 0; i--) {
      if (t.ts - otros[i].sec > VENTANA) break;
      const costePar = miBid + otros[i].precio;
      paresPosibles++;
      sumaCosteParReal += costePar;
      if (costePar < 1) paresBaratos++;
      break; // solo el mas reciente
    }
  }

  if (qUp <= 1e-9 && qDown <= 1e-9) { pnlPorVela.push(0); continue; }

  // Liquidacion: cada token paga 1 si su lado gana.
  const cobrado = (v.outcome === 'Up' ? qUp : 0) + (v.outcome === 'Down' ? qDown : 0);
  const pnl = cobrado - gasto;
  pnlTotal += pnl; costeTotal += gasto; cobradoTotal += cobrado;
  pnlPorVela.push(pnl);
  if (Math.min(qUp, qDown) > 1e-9) ventanasConPar++;
}

// ---- resultados ------------------------------------------------------------------

const n = pnlPorVela.length;
const boot = [];
for (let i = 0; i < 2000; i++) {
  let s = 0;
  for (let j = 0; j < n; j++) s += pnlPorVela[Math.floor(Math.random() * n)];
  boot.push(s);
}
boot.sort((a, b) => a - b);
const lo = boot[Math.floor(0.025 * boot.length)], hi = boot[Math.floor(0.975 * boot.length)];
const d = (x) => `${x >= 0 ? '+' : ''}$${x.toFixed(2)}`;

console.log('=== maker de dos lados: PnL exacto por flujo de caja ===');
console.log(`velas:                 ${n}`);
console.log(`fills:                 ${fillsUp} en Up, ${fillsDown} en Down`);
console.log(`pagado:                $${costeTotal.toFixed(2)}`);
console.log(`cobrado al vencimiento:$${cobradoTotal.toFixed(2)}`);
console.log(`PnL:                   ${d(pnlTotal)}   (fees de maker = 0)`);
console.log(`  IC 95% bootstrap:    [${d(lo)}, ${d(hi)}]`);
console.log(`  por vela:            ${d(pnlTotal / Math.max(n, 1))} sobre banca de $${BANKROLL}`);
console.log(`  ROI sobre lo pagado: ${((100 * pnlTotal) / Math.max(costeTotal, 1e-9)).toFixed(2)}%`);
console.log(`velas con las dos patas: ${ventanasConPar} (${((100 * ventanasConPar) / Math.max(n, 1)).toFixed(1)}%)`);

console.log(`\n=== oportunidad de par simultaneo (ventana de ${VENTANA}s) ===`);
if (paresPosibles) {
  const medio = sumaCosteParReal / paresPosibles;
  console.log(`pares detectados:      ${paresPosibles.toLocaleString('es-MX')}`);
  console.log(`coste medio del par:   $${medio.toFixed(4)}  -> margen ${(100 * (1 - medio)).toFixed(2)} c`);
  console.log(`pares con coste < $1:  ${((100 * paresBaratos) / paresPosibles).toFixed(1)}%`);
} else {
  console.log('  ninguno: las patas no llegan lo bastante juntas');
}

console.log(
  `\n${lo > 0 ? 'El IC queda por ENCIMA de cero: la estructura aguanta.'
    : hi < 0 ? 'El IC queda por DEBAJO de cero: pierde.'
    : 'El IC CRUZA cero: no concluyente.'}`
);
console.log('\nLimite: mide que EXISTIO flujo capaz de llenarnos, no la posicion en cola.');
