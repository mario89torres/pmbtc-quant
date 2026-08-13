"""
Diario persistente de operaciones del maker.

Hasta ahora los fills solo existían como líneas de log en el WebSocket: se
perdían al reiniciar el backend y no había forma de responder a la pregunta que
de verdad importa —"¿cuánto spread estoy capturando?"— porque `realized_pnl`
suma el resultado de cada round-trip sin guardar de dónde salió.

Aquí se guarda una fila por operación con lo necesario para reconstruir esa
cuenta después: precio propio, precio del libro en ese instante y, en los
cierres, el margen capturado contra el coste medio de la posición.

Base separada de `pmbtc.db` a propósito: esa la escribe el colector cada 2s y ya
pesa 512 MB. Mezclar aquí las escrituras del bot solo añadiría contención al
proceso cuyo dato es irrecuperable, y estas dos cosas no se consultan juntas.
"""

import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

RUTA_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "maker_trades.db")

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS maker_trades (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             REAL    NOT NULL,   -- epoch en segundos
    mode           TEXT    NOT NULL,   -- dry_run | live
    strategy       TEXT,
    token_id       TEXT,
    market_title   TEXT,
    outcome_name   TEXT,
    side           TEXT    NOT NULL,   -- BUY | SELL | SETTLE
    price          REAL    NOT NULL,   -- precio propio de ejecución
    qty            REAL    NOT NULL,
    cash           REAL    NOT NULL,   -- negativo si sale dinero, positivo si entra
    -- Libro en el momento del fill: sin esto no se puede separar el margen que
    -- viene del spread del que viene de que el precio se moviera.
    best_bid       REAL,
    best_ask       REAL,
    mid            REAL,
    -- Estado posterior, para auditar sin recalcular toda la serie.
    position_after REAL,
    avg_cost_after REAL,
    -- Solo en cierres (SELL/SETTLE): margen contra el coste medio.
    pnl            REAL,
    spread_captured REAL,              -- pnl por contrato, en centavos
    note           TEXT
);
CREATE INDEX IF NOT EXISTS idx_maker_trades_ts ON maker_trades(ts);
CREATE INDEX IF NOT EXISTS idx_maker_trades_token ON maker_trades(token_id);
"""


def _respaldar(ruta: str, maximo: int = 20) -> Optional[str]:
    """Copia el diario antes de abrirlo, y conserva los `maximo` últimos.

    El diario es el único sitio donde vive la evidencia acumulada: los pares
    liquidados, su margen y el desglose entre edge estructural y ruido
    direccional. Ya se perdió una tanda entera de datos (70 operaciones de la
    estrategia de pares) sin que quedara forma de recalcularlos, así que se
    respalda en cada arranque.

    Se usa VACUUM INTO en vez de copiar el fichero: con WAL activo una copia
    plana puede salir inconsistente, porque parte de los datos vive en el -wal
    y no en el .db. VACUUM INTO produce una instantánea coherente.

    Nunca propaga excepciones: fallar al respaldar no puede impedir operar.
    """
    try:
        if not os.path.exists(ruta) or os.path.getsize(ruta) == 0:
            return None
        con = sqlite3.connect(ruta)
        try:
            if con.execute("SELECT COUNT(*) FROM maker_trades").fetchone()[0] == 0:
                return None   # nada que respaldar
        except sqlite3.Error:
            return None       # base sin esquema todavía
        finally:
            con.close()

        carpeta = os.path.join(os.path.dirname(ruta), "respaldos_diario")
        os.makedirs(carpeta, exist_ok=True)
        sello = time.strftime("%Y%m%d-%H%M%S")
        destino = os.path.join(carpeta, f"maker_trades-{sello}.db")

        con = sqlite3.connect(ruta)
        try:
            con.execute("VACUUM INTO ?", (destino,))
        finally:
            con.close()

        previos = sorted(
            f for f in os.listdir(carpeta)
            if f.startswith("maker_trades-") and f.endswith(".db")
        )
        for viejo in previos[:-maximo]:
            try:
                os.remove(os.path.join(carpeta, viejo))
            except OSError:
                pass
        return destino
    except Exception:
        return None


class TradeJournal:
    def __init__(self, ruta: str = RUTA_DB):
        self.ruta = ruta
        self.respaldo = _respaldar(ruta)
        # El bot corre en un loop asíncrono pero SQLite aquí se usa de forma
        # síncrona y muy esporádica (un puñado de escrituras por vela), así que
        # un lock basta y evita arrastrar una dependencia async.
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(ruta, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        with self._conn:
            self._conn.executescript(_ESQUEMA)

    def registrar(
        self,
        *,
        mode: str,
        side: str,
        price: float,
        qty: float,
        cash: float,
        strategy: Optional[str] = None,
        token_id: Optional[str] = None,
        market_title: Optional[str] = None,
        outcome_name: Optional[str] = None,
        best_bid: Optional[float] = None,
        best_ask: Optional[float] = None,
        position_after: Optional[float] = None,
        avg_cost_after: Optional[float] = None,
        pnl: Optional[float] = None,
        note: Optional[str] = None,
    ) -> None:
        """Guarda una operación. Nunca propaga excepciones.

        Un fallo al escribir el diario no debe tumbar el loop de trading ni
        alterar una decisión: el diario es observabilidad, no estado del bot.
        """
        try:
            mid = None
            if best_bid is not None and best_ask is not None:
                mid = (best_bid + best_ask) / 2.0
            # Margen por contrato en centavos, solo donde significa algo.
            spread_captured = (100.0 * pnl / qty) if (pnl is not None and qty) else None

            with self._lock, self._conn:
                self._conn.execute(
                    """INSERT INTO maker_trades
                       (ts, mode, strategy, token_id, market_title, outcome_name, side,
                        price, qty, cash, best_bid, best_ask, mid,
                        position_after, avg_cost_after, pnl, spread_captured, note)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (time.time(), mode, strategy, token_id, market_title, outcome_name, side,
                     price, qty, cash, best_bid, best_ask, mid,
                     position_after, avg_cost_after, pnl, spread_captured, note),
                )
        except Exception:
            pass

    def recientes(self, limite: int = 200) -> List[Dict[str, Any]]:
        try:
            with self._lock:
                filas = self._conn.execute(
                    "SELECT * FROM maker_trades ORDER BY ts DESC LIMIT ?", (limite,)
                ).fetchall()
            return [dict(f) for f in filas]
        except Exception:
            return []

    def resumen(self) -> Dict[str, Any]:
        """Agregados de lo capturado. Separa aperturas de cierres: promediar
        ambos da un 'spread medio' sin sentido, porque las compras no tienen
        margen todavía."""
        try:
            with self._lock:
                r = self._conn.execute(
                    """SELECT
                         COUNT(*)                                            AS n_total,
                         SUM(side='BUY')                                     AS n_compras,
                         SUM(side='SELL')                                    AS n_ventas,
                         SUM(side='SETTLE')                                  AS n_liquidaciones,
                         COALESCE(SUM(pnl), 0)                               AS pnl_total,
                         COALESCE(SUM(CASE WHEN side='SELL' THEN pnl END),0) AS pnl_round_trip,
                         COALESCE(SUM(CASE WHEN side='SETTLE' THEN pnl END),0) AS pnl_vencimiento,
                         AVG(CASE WHEN side='SELL'   THEN spread_captured END) AS spread_medio_venta,
                         AVG(CASE WHEN side='SETTLE' THEN spread_captured END) AS margen_medio_venc,
                         AVG(CASE WHEN side='BUY'    THEN (best_ask-best_bid) END) AS spread_libro_medio,
                         SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END)            AS cierres_ganadores,
                         SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END)            AS cierres_perdedores,
                         MIN(ts)                                             AS desde,
                         MAX(ts)                                             AS hasta
                       FROM maker_trades"""
                ).fetchone()
            d = dict(r) if r else {}
            # spread_captured va en centavos; el del libro en unidades de precio.
            if d.get("spread_libro_medio") is not None:
                d["spread_libro_medio"] = 100.0 * d["spread_libro_medio"]
            return d
        except Exception:
            return {}
