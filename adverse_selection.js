'use strict';

// Mide la selección adversa REAL cruzando operaciones ejecutadas con el libro
// del momento.
//
//   node adverse_selection.js
//
// Es la pieza que faltaba. Con solo instantáneas del libro había que SUPONER
// un modelo de fill, y según el supuesto salía que el maker gana muchísimo
// (Math.random y beneficio siempre positivo) o que pierde muchísimo (fills solo
// cuando el libro cruza). Ninguno medía nada. Aquí se responden con datos las
// dos preguntas que deciden si el maker es viable:
//
//   1. ¿Cuánto flujo llega al bid y al ask? Es lo que un maker puede aspirar
//      a capturar.
//   2. Tras absorber ese flujo, ¿hacia dónde se mueve el precio? Si se mueve
//      sistemáticamente en contra del maker, el spread cobrado no compensa.

const Database = require('better-sqlite3');
const path = require('path');

const db = new Database(path.join(__dirname, 'pmbtc.db'), { readonly: true });

const HORIZONTES = [10, 30, 60]; // segundos tras la operación

// Solo operaciones DENTRO de la ventana de 15 min. El mercado se crea ~24h
// antes y ya se opera en él, pero eso es otro régimen y mezclarlo distorsiona.
const trades = db.prepare(`
  SELECT t.start_ts, t.ts, t.side, t.outcome, t.price, t.size
  FROM trades t
  WHERE t.ts >= t.start_ts AND t.ts < t.start_ts + 900
  ORDER BY t.start_ts, t.ts
`).all();

if (!trades.length) {
  console.log('no hay operaciones dentro de ventana. Corre antes: node fetch-trades.js');
  process.exit(0);
}

// Libro indexado por vela y segundo, para cruzarlo con cada operación.
const libro = new Map(); // start_ts -> [{sec, up_bid, up_ask, down_bid, down_ask}]
for (const r of db.prepare(`
  SELECT start_ts, ts, up_bid, up_ask, down_bid, down_ask FROM ticks
  WHERE up_bid IS NOT NULL AND up_ask IS NOT NULL ORDER BY start_ts, ts
`).all()) {
  if (!libro.has(r.start_ts)) libro.set(r.start_ts, []);
  libro.get(r.start_ts).push({ sec: Math.floor(r.ts / 1000), ...r });
}

// Snapshot más cercano a `sec` (tolerancia de 3s: se muestrea cada 2s).
function libroEn(startTs, sec) {
  const arr = libro.get(startTs);
  if (!arr || !arr.length) return null;
  let lo = 0, hi = arr.length - 1, mejor = null;
  while (lo <= hi) {
    const m = (lo + hi) >> 1;
    if (!mejor || Math.abs(arr[m].sec - sec) < Math.abs(mejor.sec - sec)) mejor = arr[m];
    if (arr[m].sec < sec) lo = m + 1; else hi = m - 1;
  }
  return mejor && Math.abs(mejor.sec - sec) <= 3 ? mejor : null;
}

const midDe = (l, outcome) =>
  outcome === 'Up'
    ? (l.up_bid + l.up_ask) / 2
    : l.down_bid != null && l.down_ask != null ? (l.down_bid + l.down_ask) / 2 : null;

// ---- 1. ¿dónde ocurren las operaciones respecto al libro? ----------------------

let enAsk = 0, enBid = 0, dentro = 0, fuera = 0, sinLibro = 0;
let volEnAsk = 0, volEnBid = 0;

// ---- 2. ¿hacia dónde se mueve el precio después? -------------------------------
// Se mide desde la óptica del MAKER, que toma el lado contrario del taker.
const deriva = {};
for (const h of HORIZONTES) deriva[h] = { n: 0, suma: 0, contra: 0 };

for (const t of trades) {
  const sec = t.ts;
  const l = libroEn(t.start_ts, sec);
  if (!l) { sinLibro++; continue; }

  const bid = t.outcome === 'Up' ? l.up_bid : l.down_bid;
  const ask = t.outcome === 'Up' ? l.up_ask : l.down_ask;
  if (bid == null || ask == null) { sinLibro++; continue; }

  const eps = 1e-9;
  if (t.price >= ask - eps) { enAsk++; volEnAsk += t.size; }
  else if (t.price <= bid + eps) { enBid++; volEnBid += t.size; }
  else if (t.price > bid && t.price < ask) dentro++;
  else fuera++;

  // El maker toma el lado contrario: si el taker COMPRA, el maker vendió.
  const signoMaker = t.side === 'BUY' ? -1 : +1;
  const m0 = midDe(l, t.outcome);
  if (m0 == null) continue;

  for (const h of HORIZONTES) {
    const l2 = libroEn(t.start_ts, sec + h);
    if (!l2) continue;
    const m1 = midDe(l2, t.outcome);
    if (m1 == null) continue;
    // Positivo = a favor del maker; negativo = el precio se le fue en contra.
    const pnl = signoMaker * (m1 - m0);
    deriva[h].n++;
    deriva[h].suma += pnl;
    if (pnl < 0) deriva[h].contra++;
  }
}

const usadas = enAsk + enBid + dentro + fuera;
const pct = (x, tot) => ((100 * x) / Math.max(tot, 1)).toFixed(1) + '%';

console.log('=== seleccion adversa medida (no supuesta) ===');
console.log(`operaciones dentro de ventana: ${trades.length.toLocaleString('es-MX')}`);
console.log(`  cruzadas con libro:          ${usadas.toLocaleString('es-MX')}`);
console.log(`  sin libro cercano (±3s):     ${sinLibro.toLocaleString('es-MX')}`);

console.log('\n--- 1. donde ocurren respecto al libro ---');
console.log(`en el ask (taker compra, maker vende):  ${enAsk.toLocaleString('es-MX')} (${pct(enAsk, usadas)})  volumen ${Math.round(volEnAsk).toLocaleString('es-MX')}`);
console.log(`en el bid (taker vende, maker compra):  ${enBid.toLocaleString('es-MX')} (${pct(enBid, usadas)})  volumen ${Math.round(volEnBid).toLocaleString('es-MX')}`);
console.log(`dentro del spread:                      ${dentro.toLocaleString('es-MX')} (${pct(dentro, usadas)})`);
console.log(`fuera del libro:                        ${fuera.toLocaleString('es-MX')} (${pct(fuera, usadas)})`);
console.log('\nEl flujo que toca el toque es lo que un maker puede capturar.');
console.log('Que llegue a los dos lados es condición necesaria para cobrar el spread.');

console.log('\n--- 2. deriva del precio tras la operacion, vista por el maker ---');
console.log('horizonte   n        deriva media   veces en contra');
for (const h of HORIZONTES) {
  const d = deriva[h];
  if (!d.n) { console.log(`  ${h}s        sin datos`); continue; }
  const media = d.suma / d.n;
  console.log(
    `  ${String(h).padStart(3)}s   ${String(d.n).padStart(7)}   ` +
    `${(100 * media).toFixed(3).padStart(8)} c    ${pct(d.contra, d.n)}`
  );
}

console.log('\nComo leerlo:');
console.log('- Deriva NEGATIVA = el precio se mueve en contra del maker tras llenarle:');
console.log('  eso es selección adversa, y hay que restarla del spread cobrado.');
console.log('- El spread medio del par es ~1.0 centavo. Si la deriva en contra supera');
console.log('  esa cifra, hacer de maker pierde por mucho que se llene.');
