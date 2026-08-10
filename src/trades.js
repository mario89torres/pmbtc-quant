'use strict';

// Captura de operaciones ejecutadas desde data-api.polymarket.com.
//
// Sin esto solo hay instantáneas del libro, y con instantáneas no se puede
// saber si a un maker le habrían llenado la orden ni cuánta selección adversa
// sufre: cualquier simulación de fills acaba siendo un supuesto disfrazado de
// medición. Con los trades cada operación se contrasta contra el libro del
// momento y la selección adversa se mide.

const DATA_API = 'https://data-api.polymarket.com';
const PAGINA = 500;
const MAX_PAGINAS = 40; // ~20k operaciones por vela; de sobra (se ven ~1.1k)

const dormir = (ms) => new Promise((r) => setTimeout(r, ms));

// Trae TODAS las operaciones de un mercado, paginando hasta agotarlo.
// `pausaMs` separa las peticiones para no castigar la API.
async function fetchTrades(conditionId, { pausaMs = 200, log = () => {} } = {}) {
  const todas = [];
  for (let pagina = 0; pagina < MAX_PAGINAS; pagina++) {
    const url = `${DATA_API}/trades?market=${conditionId}&limit=${PAGINA}&offset=${pagina * PAGINA}`;
    let lote;
    try {
      const res = await fetch(url, { headers: { accept: 'application/json' } });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      lote = await res.json();
    } catch (e) {
      log(`  fallo en la pagina ${pagina}: ${e.message}`);
      break;
    }
    if (!Array.isArray(lote) || lote.length === 0) break;
    todas.push(...lote);
    // Página incompleta = se acabó el mercado.
    if (lote.length < PAGINA) break;
    if (pausaMs) await dormir(pausaMs);
  }
  return todas;
}

// Normaliza al esquema de la tabla `trades`. Descarta lo que venga incompleto:
// una fila a medias contamina el análisis más de lo que aporta.
function normalizar(brutos, startTs) {
  const filas = [];
  for (const t of brutos) {
    const price = Number(t.price);
    const size = Number(t.size);
    const ts = Number(t.timestamp);
    if (!t.transactionHash || !t.asset || !t.side) continue;
    if (!Number.isFinite(price) || !Number.isFinite(size) || !Number.isFinite(ts)) continue;
    filas.push({
      tx_hash: t.transactionHash,
      proxy_wallet: t.proxyWallet || '',
      asset: String(t.asset),
      side: String(t.side).toUpperCase(),
      outcome: t.outcome || null,
      ts,
      price,
      size,
      start_ts: startTs,
    });
  }
  return filas;
}

function crearInsert(db) {
  const stmt = db.prepare(`
    INSERT OR IGNORE INTO trades
      (tx_hash, proxy_wallet, asset, side, outcome, ts, price, size, start_ts)
    VALUES
      (@tx_hash, @proxy_wallet, @asset, @side, @outcome, @ts, @price, @size, @start_ts)
  `);
  return db.transaction((filas) => {
    let n = 0;
    for (const f of filas) n += stmt.run(f).changes;
    return n;
  });
}

// Descarga y guarda las operaciones de una vela. Devuelve cuántas eran nuevas.
async function capturarVela(db, { startTs, conditionId }, opciones = {}) {
  if (!conditionId) return { bajadas: 0, nuevas: 0 };
  const brutos = await fetchTrades(conditionId, opciones);
  const filas = normalizar(brutos, startTs);
  const insertar = opciones.insertar || crearInsert(db);
  const nuevas = insertar(filas);
  return { bajadas: filas.length, nuevas };
}

module.exports = { fetchTrades, normalizar, crearInsert, capturarVela, DATA_API };
