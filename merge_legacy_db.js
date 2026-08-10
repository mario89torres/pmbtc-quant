'use strict';

// Fusiona la base histórica de playdoit-monitor/pmbtc en la base viva.
//
//   node merge_legacy_db.js --dry-run
//   node merge_legacy_db.js
//
// Ambas bases tienen el mismo esquema y restricciones de unicidad
// (buckets.start_ts, ticks UNIQUE(start_ts,ts), underlying PK(source,ts)),
// así que INSERT OR IGNORE deduplica solo. En las velas solapadas gana la
// base VIVA: es la que ha estado escribiendo el colector actual.
//
// `ticks.id` se omite a propósito. Es AUTOINCREMENT y ambas bases empiezan en
// 1, así que copiarlo provocaría colisiones de clave primaria y perdería filas
// en silencio.

const Database = require('better-sqlite3');
const path = require('path');

const LEGACY = process.env.LEGACY_DB ||
  'C:/Users/Invitadow/playdoit-monitor/pmbtc/pmbtc.db';
const VIVA = path.join(__dirname, 'pmbtc.db');

const dry = process.argv.includes('--dry-run');
const db = new Database(VIVA);
db.pragma('journal_mode = WAL');
db.pragma('busy_timeout = 30000');

const antes = contar();
console.log('base viva antes:', antes);

db.prepare('ATTACH DATABASE ? AS legacy').run(LEGACY);

const legacy = {
  buckets: db.prepare('SELECT COUNT(*) c FROM legacy.buckets').get().c,
  ticks: db.prepare('SELECT COUNT(*) c FROM legacy.ticks').get().c,
  underlying: db.prepare('SELECT COUNT(*) c FROM legacy.underlying').get().c,
};
console.log('base legacy:      ', legacy);

// Columnas de ticks sin `id`, para que el AUTOINCREMENT de destino asigne uno nuevo.
const colsTicks = db
  .prepare('PRAGMA table_info(ticks)')
  .all()
  .map((c) => c.name)
  .filter((n) => n !== 'id')
  .join(', ');

if (dry) {
  const nuevosB = db.prepare(
    'SELECT COUNT(*) c FROM legacy.buckets l WHERE NOT EXISTS (SELECT 1 FROM main.buckets m WHERE m.start_ts = l.start_ts)'
  ).get().c;
  const nuevosU = db.prepare(
    'SELECT COUNT(*) c FROM legacy.underlying l WHERE NOT EXISTS (SELECT 1 FROM main.underlying m WHERE m.source = l.source AND m.ts = l.ts)'
  ).get().c;
  const nuevosT = db.prepare(
    'SELECT COUNT(*) c FROM legacy.ticks l WHERE NOT EXISTS (SELECT 1 FROM main.ticks m WHERE m.start_ts = l.start_ts AND m.ts = l.ts)'
  ).get().c;
  console.log('\nse insertarian:', { buckets: nuevosB, ticks: nuevosT, underlying: nuevosU });
  console.log('(dry-run, no se ha escrito nada)');
  process.exit(0);
}

const fusionar = db.transaction(() => {
  const b = db.prepare('INSERT OR IGNORE INTO main.buckets SELECT * FROM legacy.buckets').run();
  const u = db.prepare('INSERT OR IGNORE INTO main.underlying SELECT * FROM legacy.underlying').run();
  const t = db.prepare(
    `INSERT OR IGNORE INTO main.ticks (${colsTicks}) SELECT ${colsTicks} FROM legacy.ticks`
  ).run();
  return { buckets: b.changes, ticks: t.changes, underlying: u.changes };
});

const t0 = Date.now();
const insertadas = fusionar();
console.log(`\ninsertadas en ${((Date.now() - t0) / 1000).toFixed(1)}s:`, insertadas);

db.prepare('DETACH DATABASE legacy').run();

const despues = contar();
console.log('base viva despues:', despues);

// Comprobación de integridad: nada se pierde y los totales cuadran.
for (const k of Object.keys(antes)) {
  const esperado = antes[k] + insertadas[k];
  if (despues[k] !== esperado) {
    console.error(`INCOHERENCIA en ${k}: esperaba ${esperado}, hay ${despues[k]}`);
    process.exit(1);
  }
}
console.log('\nintegridad OK: totales = antes + insertadas en las tres tablas');

const chk = db.pragma('integrity_check');
console.log('integrity_check:', JSON.stringify(chk));

function contar() {
  return {
    buckets: db.prepare('SELECT COUNT(*) c FROM main.buckets').get().c,
    ticks: db.prepare('SELECT COUNT(*) c FROM main.ticks').get().c,
    underlying: db.prepare('SELECT COUNT(*) c FROM main.underlying').get().c,
  };
}
