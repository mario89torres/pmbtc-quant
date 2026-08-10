'use strict';

// Rellena la tabla `trades` para las velas ya guardadas.
//
//   node fetch-trades.js              -> todas las velas que aún no tengan trades
//   node fetch-trades.js --limit 20   -> solo las 20 más recientes que falten
//   node fetch-trades.js --force      -> vuelve a bajar incluso las que ya tienen
//
// Es reanudable: si se corta, al relanzarlo sigue por donde iba, porque salta
// las velas que ya tienen operaciones guardadas.

const { open } = require('./src/db');
const { capturarVela, crearInsert } = require('./src/trades');

const args = process.argv.slice(2);
const force = args.includes('--force');
const limite = args.includes('--limit') ? Number(args[args.indexOf('--limit') + 1]) : Infinity;

const db = open();
db.pragma('busy_timeout = 30000');
const insertar = crearInsert(db);

const yaTiene = new Set(
  db.prepare('SELECT DISTINCT start_ts FROM trades').all().map((r) => r.start_ts)
);

const velas = db
  .prepare(
    `SELECT start_ts, condition_id, slug FROM buckets
     WHERE condition_id IS NOT NULL AND outcome IS NOT NULL
     ORDER BY start_ts DESC`
  )
  .all()
  .filter((v) => force || !yaTiene.has(v.start_ts))
  .slice(0, limite === Infinity ? undefined : limite);

const iso = (s) => new Date(s * 1000).toISOString().slice(5, 16).replace('T', ' ');

(async () => {
  console.log(`velas pendientes: ${velas.length} (ya tenían trades: ${yaTiene.size})`);
  if (!velas.length) { console.log('nada que hacer'); process.exit(0); }

  let totalNuevas = 0, hechas = 0, vacias = 0;
  const t0 = Date.now();

  for (const v of velas) {
    try {
      const { bajadas, nuevas } = await capturarVela(
        db,
        { startTs: v.start_ts, conditionId: v.condition_id },
        { insertar, pausaMs: 150, log: (m) => console.log(m) }
      );
      totalNuevas += nuevas;
      if (bajadas === 0) vacias++;
      hechas++;
      if (hechas % 25 === 0 || hechas === velas.length) {
        const seg = (Date.now() - t0) / 1000;
        const restantes = velas.length - hechas;
        console.log(
          `  ${hechas}/${velas.length}  ${iso(v.start_ts)}  ` +
          `+${nuevas} nuevas  |  acumulado ${totalNuevas.toLocaleString('es-MX')}  ` +
          `|  ${(seg / hechas).toFixed(1)}s/vela  |  faltan ~${Math.round((restantes * seg) / hechas / 60)} min`
        );
      }
    } catch (e) {
      console.log(`  ${iso(v.start_ts)} ERROR: ${e.message}`);
    }
  }

  const total = db.prepare('SELECT COUNT(*) c FROM trades').get().c;
  const velasCon = db.prepare('SELECT COUNT(DISTINCT start_ts) c FROM trades').get().c;
  console.log(`\noperaciones nuevas: ${totalNuevas.toLocaleString('es-MX')}`);
  console.log(`total en la tabla:  ${total.toLocaleString('es-MX')} en ${velasCon} velas`);
  if (vacias) console.log(`velas sin operaciones devueltas: ${vacias}`);
  process.exit(0);
})();
