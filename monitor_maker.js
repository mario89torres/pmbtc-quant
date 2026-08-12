'use strict';

// Vigía del bot maker: sondea /api/bot/status y emite UNA línea por evento
// real, no por ciclo de sondeo. Pensado para correr bajo el tool Monitor.
//
//   node monitor_maker.js
//
// Eventos cubiertos (con cobertura de estados terminales, no solo el camino
// feliz): fill, vela nueva, liquidación al vencimiento, bot detenido/caído,
// y pérdida de conexión con la API.

const API = 'http://127.0.0.1:8000/api/bot/status';
const CADA_MS = 5000;

let prev = null;
let fallosSeguidos = 0;
// Umbral para no cantar parpadeos de señal: 6 ciclos de 5s = 30s sin señal.
const CICLOS_PARA_AVISAR = 6;
let ciclosSinSenal = 0;
let caidaReportada = false;
// Solo se canta el fill que mueve al menos esto, y cada escalón de PnL.
const UMBRAL_FILL = 0.50;
const PASO_PNL = 1.0;
let escalonPnl = null;

const fmt = (n, d = 3) => (n == null ? '?' : Number(n).toFixed(d));
const hora = () => new Date().toISOString().slice(11, 19);

async function ciclo() {
  let st;
  try {
    const res = await fetch(API, { signal: AbortSignal.timeout(8000) });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    st = await res.json();
    fallosSeguidos = 0;
  } catch (e) {
    fallosSeguidos++;
    // Un fallo suelto no se reporta (puede ser el reload de uvicorn); a partir
    // del tercero seguido (~15s) sí, porque ya es una caída real.
    if (fallosSeguidos === 3) console.log(`[${hora()}] SIN CONEXION con la API (${e.message}) — reintentando`);
    prev = null; // al recuperar, no comparar contra un estado stale
    return;
  }

  if (!st.is_running) {
    if (prev && prev.is_running) console.log(`[${hora()}] BOT DETENIDO (pnl final ${fmt(prev.realized_pnl, 2)} USDC, ${prev.total_trades} trades)`);
    prev = st;
    return;
  }

  if (!prev || !prev.is_running) {
    console.log(`[${hora()}] bot en marcha | ${st.strategy}/${st.mode} | ${st.market_title}`);
    prev = st;
    return;
  }

  const esPar = st.strategy === 'pair';

  // --- vela nueva (rotación de token_id) ---
  if (prev.token_id !== st.token_id) {
    const inventario = esPar
      ? `par ${fmt(st.par_pos_up, 2)} Up / ${fmt(st.par_pos_down, 2)} Down (coste $${fmt(st.par_coste_total, 2)})`
      : `inventario ${fmt(st.position, 2)} @ ${fmt(st.avg_buy_price)}`;
    console.log(`[${hora()}] VELA NUEVA: ${st.market_title} | ${inventario}`);
  }

  // --- par cerrado -----------------------------------------------------
  // En la estrategia de pares lo que decide el resultado no es la posición
  // sino el COSTE del par: por debajo de $1.00 gana, por encima pierde,
  // pase lo que pase con el precio. Es la única cifra que hay que mirar.
  if (esPar) {
    const empAntes = prev.par_emparejado || 0;
    const empAhora = st.par_emparejado || 0;
    // El coste por par solo significa algo con las patas CUADRADAS: divide el
    // coste total entre la cantidad emparejada, así que si hay una pata suelta
    // en libros su coste se reparte entre los pares y sale un número absurdo.
    // Visto en producción: $1.8219 por par mientras había 4.04 contratos Down
    // sin cortar; doce segundos después, ya cuadrado, era $1.0199.
    const descuadre = Math.abs((st.par_pos_up || 0) - (st.par_pos_down || 0));
    if (empAhora > empAntes + 0.01 && descuadre < 0.01) {
      const costeUnit = empAhora > 0 ? st.par_coste_total / empAhora : 0;
      const margen = 100 * (1 - costeUnit);
      // Un par a $1.0000 exactos NO pierde: empata. Y suele venir de haber
      // completado cruzando el spread para evitar cortar la pata suelta, que
      // habría costado más. Etiquetarlo como pérdida confunde una decisión
      // correcta con un error.
      const veredicto = margen > 0.001 ? '(GANA al vencimiento)'
        : margen < -0.001 ? '(PIERDE)'
        : '(EMPATA)';
      console.log(
        `[${hora()}] PAR EMPAREJADO: ${fmt(empAhora, 2)} contratos | coste $${fmt(costeUnit, 4)} ` +
        `| margen ${margen >= 0 ? '+' : ''}${fmt(margen, 2)}c ${veredicto}`
      );
    }
  }

  // --- fill relevante ---
  // Con el ciclo del bot a 1s hay un fill cada pocos segundos, y cantarlos
  // todos ahoga las señales que sí importan. Solo se reporta el fill cuyo
  // resultado supera el umbral, y por separado cada vez que el PnL acumulado
  // cruza otro múltiplo de PASO_PNL, que es lo que da la tendencia sin ruido.
  if (st.total_trades > prev.total_trades) {
    const dPnl = st.realized_pnl - prev.realized_pnl;
    if (Math.abs(dPnl) >= UMBRAL_FILL) {
      const lado = st.position > prev.position ? 'COMPRA' : 'VENTA';
      console.log(
        `[${hora()}] FILL ${lado} destacado | posicion ${fmt(prev.position, 2)} -> ${fmt(st.position, 2)}` +
        ` | ${dPnl >= 0 ? '+' : ''}${fmt(dPnl, 2)} este trade | pnl acumulado ${fmt(st.realized_pnl, 2)}`
      );
    }
  }

  // Con Math.floor sobre un PnL negativo el escalón es la cota INFERIOR, no
  // el umbral que se acaba de cruzar: al pasar de -4.43 a -5.60 anunciaba
  // "cruza -6.00". Se reporta el sentido y el valor real, sin inventar umbral.
  const escalonAhora = Math.floor(st.realized_pnl / PASO_PNL);
  if (escalonPnl !== null && escalonAhora !== escalonPnl) {
    // Se informa de dónde venía y a dónde va con los valores REALES. Derivar
    // el punto de partida del escalón (escalon * PASO) daba una cifra falsa:
    // con floor sobre negativos, un PnL de -6.40 tiene escalón -7, y el aviso
    // decía "baja de -7.00" cuando nunca había estado en -7.
    const sentido = st.realized_pnl < prev.realized_pnl ? 'baja' : 'sube';
    console.log(
      `[${hora()}] PnL ${sentido}: ${fmt(prev.realized_pnl, 2)} -> ${fmt(st.realized_pnl, 2)} USDC` +
      ` | balance ${fmt(st.usdc_balance, 2)} | ${st.total_trades} trades`
    );
  }
  escalonPnl = escalonAhora;

  // --- liquidación al vencimiento (cola de pendientes cambió) ---
  if (st.pending_settlements !== prev.pending_settlements) {
    if (st.pending_settlements > prev.pending_settlements) {
      console.log(`[${hora()}] INVENTARIO SIN CUBRIR al cierre de vela: pasa a liquidar (${st.pending_settlements} pendientes)`);
    } else {
      console.log(`[${hora()}] LIQUIDACION resuelta | pnl acumulado ${fmt(st.realized_pnl, 2)} USDC | quedan ${st.pending_settlements} pendientes`);
    }
  }

  // --- señal de análisis caída (server.js en 8787 inalcanzable) ---
  // Solo se reporta si la caída AGUANTA. Los parpadeos de unos segundos son un
  // problema conocido de latencia, no una avería nueva, y avisar de cada uno
  // llenaba el canal y tapaba los fills, que es lo que hay que ver. Una caída
  // real (el visor muerto) supera de sobra este umbral y se sigue reportando.
  //
  // La estrategia de pares corre con use_analysis_signal=false a propósito: el
  // par gana o pierde por su coste, no por la dirección del precio, así que no
  // consulta al visor. Sin esta guarda, `analysis_signal` viene a null y se
  // reportaba como caída sostenida cada vez — una alarma falsa constante.
  const usaSenal = st.analysis_signal !== null && st.analysis_signal !== undefined;
  if (!usaSenal) {
    ciclosSinSenal = 0;
    caidaReportada = false;
    prev = st;
    return;
  }

  const okAhora = Boolean(st.analysis_signal && st.analysis_signal.ok);
  if (okAhora) {
    if (caidaReportada) console.log(`[${hora()}] señal de analisis recuperada`);
    ciclosSinSenal = 0;
    caidaReportada = false;
  } else {
    ciclosSinSenal++;
    if (ciclosSinSenal >= CICLOS_PARA_AVISAR && !caidaReportada) {
      caidaReportada = true;
      console.log(
        `[${hora()}] SEÑAL DE ANALISIS CAIDA mas de ${(CICLOS_PARA_AVISAR * CADA_MS) / 1000}s ` +
        `(server.js en :8787) — bot en pausa por seguridad`
      );
    }
  }

  prev = st;
}

console.log(`[${hora()}] vigia iniciado | sondeando ${API} cada ${CADA_MS / 1000}s`);
ciclo();
setInterval(ciclo, CADA_MS);
