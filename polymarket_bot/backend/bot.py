import asyncio
import os
import json
import logging
import time
from typing import Callable, Dict, List, Optional
import httpx
from dotenv import load_dotenv

try:
    # Cuando bot.py se importa como parte del paquete `backend` (p. ej. desde main.py: `from backend.bot import PolymarketBot`)
    from backend.market_resolver import get_current_market_async, fetch_resolution_async
    from backend.analysis_client import AnalysisClient, AnalysisSignal
    from backend.trade_journal import TradeJournal
except ImportError:
    # Cuando bot.py se ejecuta/importa suelto (p. ej. `python bot.py` estando dentro de backend/)
    from market_resolver import get_current_market_async, fetch_resolution_async
    from analysis_client import AnalysisClient, AnalysisSignal
    from trade_journal import TradeJournal

# Try importing the official Polymarket CLOB client if installed
try:
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import OrderArgs
    from py_clob_client.order_builder.constants import BUY, SELL
    PY_CLOB_AVAILABLE = True
except ImportError:
    PY_CLOB_AVAILABLE = False

load_dotenv()

class PolymarketBot:
    def __init__(
        self,
        token_id: Optional[str] = None,
        market_title: Optional[str] = None,
        outcome_name: str = "Up",       # "Up" o "Down" -- lado que opera el bot
        asset: str = "btc",             # usado solo si auto_roll=True
        auto_roll: bool = True,         # si True, ignora token_id fijo y sigue la ventana de 15m activa
        mode: str = "dry_run",  # "dry_run" or "live"
        strategy: str = "grid",  # "grid" or "trend"
        order_size_usdc: float = 4.0,  # Compras de 3 a 5 USD (promedio $4) -- tamaño BASE/MAXIMO
        spread_pct: float = 2.0,
        log_callback: Optional[Callable[[str, str], None]] = None,
        # --- Puente con el análisis del core Node (server.js) ---
        use_analysis_signal: bool = True,   # si True, consulta /api/summary para gatear y dimensionar
        analysis_base_url: str = "http://localhost:8787",
        kelly_to_usdc_bankroll: float = 25.0,  # capital de referencia sobre el que se aplica kelly_fraction
        min_order_size_usdc: float = 1.0,      # piso de tamaño cuando Kelly sugiere algo pequeño pero positivo
        # Cuánto mejorar el bid del toque hacia el ask, como fracción del spread
        # (0 = en el toque, 1 = casi cruzando). Solo aplica a strategy="maker".
        # maker_inside_spread.js midió el barrido sobre 568k trades reales: en
        # el toque el margen por fill es mejor pero los fills son escasos; en
        # delta=0.30 el ROI se mantiene positivo en ambos escenarios de caja
        # (+0.84% presupuesto ilimitado, +3.02% con banca real) y ya se captura
        # flujo que en el toque no llega a cruzar nunca.
        quote_delta: float = 0.0,
        # Cuánto puede moverse el precio objetivo antes de cancelar y
        # re-cotizar la orden de reposo. Antes era relativo (3% del precio
        # existente), que se rompe cerca de los extremos: al 3% de un precio
        # de $0.01 son $0.0003 de margen, así que en un libro delgado con el
        # toque en 0.01/0.99 (visto en producción) CUALQUIER micro-tick
        # cancelaba la orden, y nunca llegaba a descansar lo suficiente para
        # que alguien la cruzara. Ahora es absoluto (en unidades de precio) y
        # se comporta igual en todo el rango 0-1.
        regrid_tolerance: float = 0.03,
        # --- Gestión de riesgo del inventario ---
        # Liquidar al mercado cuando el bid cae este % por debajo del coste
        # medio, y cuando queda menos de `segundos_para_liquidar` de vela.
        # Sin esto el suelo de venta (coste+1.5c) impedía cerrar en pérdida:
        # el bot acumulaba mientras el precio caía y dejaba expirar la
        # posición a $0.00 (medido: +16.12 en round-trips contra -104.14 en
        # vencimientos, 8 liquidaciones, banca de $25 reducida a $0.47).
        stop_loss_pct: float = 0.15,
        segundos_para_liquidar: float = 300.0,
        # Cada cuánto se re-cotiza y se comprueban los fills. Era 5s fijos, y
        # ahí está el término dominante del PnL: con la orden en reposo 5s
        # mientras el mercado se mueve, el 73% de las compras se ejecutaba POR
        # ENCIMA del ask (4.91c de media, 28c la peor) y el 92% de las ventas
        # por debajo del bid (4.73c). Son ~9.6c de sangrado por round-trip en
        # un mercado de 1c de spread, cuando la selección adversa REAL medida
        # sobre 568k operaciones es de 0.2c. Un maker real re-cotiza en
        # milisegundos; este handicap es del simulador, no de la estrategia.
        poll_interval_s: float = 1.0,
        # Ruta del diario. Se expone para poder apuntarlo a un fichero
        # temporal en las pruebas: una prueba unitaria escribió una venta
        # ficticia de -1.00 USDC en el diario real y hubo que borrarla a mano.
        journal_path: Optional[str] = None,
        # Margen mínimo exigido al par Up+Down para entrar (strategy="pair").
        # 0.005 = solo si las dos patas juntas cuestan <= $0.995.
        margen_minimo_par: float = 0.005,
        # Si True, los fills se deciden con las operaciones REALES del mercado
        # (data-api) en vez de con cruces del libro. Ver el comentario extenso
        # en el bloque de estado: sin esto el par no puede completarse nunca.
        usar_flujo_real: bool = True,
        # Cuánto se espera a que llegue la segunda pata antes de deshacer el
        # descuadre. Cortarlo en el mismo ciclo garantiza que NUNCA se complete
        # un par: pair_maker.js midió 3.79s de hueco medio entre patas sobre
        # datos reales, así que hay que darle margen. Durante la espera hay
        # exposición direccional, y por eso el periodo es corto y el stop y la
        # ventana de cierre siguen mandando por encima.
        segundos_gracia_par: float = 12.0,
    ):
        self.token_id = token_id
        self.market_title = market_title
        self.outcome_name = outcome_name
        self.asset = asset
        self.auto_roll = auto_roll
        self._current_window_epoch: Optional[int] = None
        self._current_slug: Optional[str] = None
        self._last_mid: Optional[float] = None

        # Inventario que quedó vivo al cerrar una ventana y espera liquidarse
        # contra el resultado real. Ver _process_settlements().
        self._pending_settlements: List[Dict] = []
        self.settlement_max_intentos = 40  # ~3.5 min a 5s por ciclo
        self.mode = mode
        self.strategy = strategy
        self.order_size_usdc = order_size_usdc
        self.spread_pct = spread_pct
        self.quote_delta = max(0.0, min(0.95, quote_delta))
        self.regrid_tolerance = max(0.001, regrid_tolerance)
        self.stop_loss_pct = max(0.0, min(0.95, stop_loss_pct))
        self.segundos_para_liquidar = max(0.0, segundos_para_liquidar)
        self.poll_interval_s = max(0.25, poll_interval_s)
        self.log_callback = log_callback or (lambda lvl, msg: print(f"[{lvl.upper()}] {msg}"))

        # --- Estado del puente de análisis ---
        self.use_analysis_signal = use_analysis_signal
        self.kelly_to_usdc_bankroll = kelly_to_usdc_bankroll
        self.min_order_size_usdc = min_order_size_usdc
        self.base_order_size_usdc = order_size_usdc  # tope superior; el tamaño real por ciclo se deriva de Kelly
        # Kelly escribe AQUI, no sobre order_size_usdc. Antes lo sobrescribía y,
        # como ese mismo campo era el denominador del skew y del tope de
        # inventario, ajustar el tamaño movía en silencio los límites de riesgo.
        self.current_order_size_usdc = order_size_usdc
        self.max_inventory_orders = 3  # tope de inventario, en "órdenes" equivalentes
        self._analysis_client = AnalysisClient(base_url=analysis_base_url) if use_analysis_signal else None
        self._last_signal: Optional[AnalysisSignal] = None

        self.is_running = False
        self._task: Optional[asyncio.Task] = None

        # Public CLOB endpoints
        self.clob_url = "https://clob.polymarket.com"

        # Dry Run (Simulation) State
        self.sim_balance_usdc = 25.0  # Banca inicial de $25 USD
        self.sim_position = 0.0  # units of outcome tokens held
        self.sim_avg_buy_price = 0.0
        self.sim_open_buy_order: Optional[Dict] = None
        self.sim_open_sell_order: Optional[Dict] = None
        self.total_sim_trades = 0
        self.realized_pnl = 0.0

        # Diario persistente. Los contadores de arriba se pierden al reiniciar;
        # esto es lo que permite analizar después qué spread se capturó.
        self.journal = TradeJournal(journal_path) if journal_path else TradeJournal()

        # --- Estado del maker de PARES (strategy="pair") ---
        #
        # En un binario Up + Down = 1 al vencimiento, siempre. Si se compran
        # las dos patas por menos de $1 en total, el beneficio está cerrado y
        # no depende de la dirección: una pata paga $1 y la otra $0.
        #
        # Esto es lo que el maker de un solo lado no podía hacer. Aquel
        # compraba Up y necesitaba que subiera; aquí el resultado es indiferente
        # mientras el par entre por debajo de $1.
        #
        # El riesgo NO es direccional sino de ejecución: que entre una pata y
        # la otra no. Eso deja una posición desnuda, y es lo único que hay que
        # gestionar. pair_maker.js lo midió sobre datos reales: el par salía a
        # $1.0131 de media y solo el 34% costaba menos de $1, con 3.79s de
        # hueco entre patas. Por eso se exige margen y se corta la pata suelta.
        self.token_id_up: Optional[str] = None
        self.token_id_down: Optional[str] = None
        self.par_pos_up = 0.0
        self.par_pos_down = 0.0
        self.par_coste_up = 0.0    # USDC gastados en la pata Up
        self.par_coste_down = 0.0  # USDC gastados en la pata Down
        self.par_orden_up: Optional[Dict] = None
        self.par_orden_down: Optional[Dict] = None
        # Lotes (cantidad, precio) de cada pata, en orden de compra.
        #
        # Hace falta llevarlos porque valorar el exceso al COSTE MEDIO de la
        # pata falsea el resultado y además estropea el par que queda. Caso
        # real: Down comprado a 0.310 y luego otro lote a 0.740; al cortar el
        # exceso a 0.720 el coste medio era 0.525, así que se registró un
        # +0.788 inventado cuando la operación real (0.740 -> 0.720) perdía 2c.
        # Y el par que sobrevivía pasaba de costar $0.99 a $1.2050, es decir a
        # perder garantizado. La ganancia no era tal: era la pérdida futura
        # traída al presente con otro signo.
        #
        # El exceso se deshace en LIFO: los lotes más recientes son los que lo
        # crearon, así que son los que deben salir, dejando intacto el par que
        # se emparejó a buen precio.
        self.par_lotes_up: List[Dict] = []
        self.par_lotes_down: List[Dict] = []
        # Solo se cotiza si el par entra por debajo de 1 - este margen. Cubre
        # el coste de deshacer una pata suelta; sin él se entra en pares de
        # beneficio nulo cuyo riesgo de ejecución no está pagado.
        self.margen_minimo_par = margen_minimo_par
        # Contadores de la única pregunta que decide si la estrategia sirve.
        # El edge teórico es 1.02c por par completo, y cada pata que entra sola
        # cuesta ~1c la resuelvas como la resuelvas (completar al ask o cortar
        # al bid). Así que la viabilidad es la proporción entre ambas cosas, no
        # el precio: hacen falta bastantes más pares que patas sueltas.
        self.par_completos = 0
        self.par_patas_sueltas = 0

        # --- Motor de fills por FLUJO REAL --------------------------------
        #
        # El modelo anterior llenaba una orden cuando `best_ask <= mi_bid`, es
        # decir cuando el LIBRO SE CRUZA. Eso no es cómo se llena un maker: a
        # un maker lo llena un taker que cruza el spread y golpea su orden, sin
        # que el libro tenga que invertirse.
        #
        # Con ese modelo el maker de pares era imposible por construcción. Como
        # down_ask = 1 - up_bid exactamente (medido sobre 357.857 ticks), la
        # condición de la pata Down se reduce a up_ask <= up_bid: la misma que
        # la pata Up. Los dos libros son espejos, así que solo se llenaban
        # cuando el libro se invertía, algo que casi nunca pasa.
        #
        # Aquí se usan las operaciones REALMENTE ejecutadas: si un taker vendió
        # a un precio <= mi bid, mi orden estaba delante y me habrian llenado.
        # Sigue siendo una cota superior —no se conoce la posición en la cola—
        # pero es la misma cota que usan pair_maker.js y adverse_selection.js,
        # y es fiel al mecanismo real en vez de a un artefacto del libro.
        self.condition_id: Optional[str] = None
        self._ultimo_trade_ts = 0
        self.usar_flujo_real = usar_flujo_real
        self.segundos_gracia_par = max(0.0, segundos_gracia_par)
        # Instante en que apareció el descuadre actual entre patas. None = no hay.
        self._descuadre_desde: Optional[float] = None

        # Live Trading Client (Placeholder initialized if mode is live)
        self.clob_client = None
        self._init_live_client()

    def _init_live_client(self):
        if self.mode == "live":
            priv_key = os.getenv("POLYMARKET_PRIVATE_KEY")
            funder = os.getenv("POLYMARKET_FUNDER_ADDRESS")

            if not priv_key or priv_key == "your_polygon_private_key_here":
                self.log("error", "Private key not configured in .env! Reverting to Dry Run mode for safety.")
                self.mode = "dry_run"
                return

            if not PY_CLOB_AVAILABLE:
                self.log("error", "py-clob-client library not installed! Run `pip install py-clob-client`. Reverting to Dry Run.")
                self.mode = "dry_run"
                return

            try:
                self.log("info", f"Initializing Live Polymarket CLOB Client for wallet: {funder}...")
                self.clob_client = ClobClient(
                    host=self.clob_url,
                    key=priv_key,
                    chain_id=137,  # Polygon Mainnet
                    signature_type=1,  # EIP712
                    funder=funder
                )
                # Derive API credentials
                self.clob_client.set_api_creds(self.clob_client.create_or_derive_api_creds())
                self.log("info", "Live CLOB Client authenticated successfully!")
            except Exception as e:
                self.log("error", f"Failed to initialize live client: {str(e)}. Reverting to Dry Run.")
                self.mode = "dry_run"

    def log(self, level: str, message: str):
        if self.log_callback:
            self.log_callback(level, message)

    async def start(self):
        if self.is_running:
            return
        self.is_running = True
        self.log("info", f"Starting bot on: {self.market_title or '(resolviendo ventana activa...)'} ({self.outcome_name})")
        self.log("info", f"Mode: {self.mode.upper()} | Strategy: {self.strategy.upper()} | Order Size: {self.order_size_usdc} USDC | Spread: {self.spread_pct}%")
        self._task = asyncio.create_task(self._trading_loop())

    async def stop(self):
        if not self.is_running:
            return
        self.is_running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self.log("info", "Bot stopped. All active simulated orders cancelled.")
        self.sim_open_buy_order = None
        self.sim_open_sell_order = None

    async def _refresh_active_market(self, client: httpx.AsyncClient) -> bool:
        """
        Si auto_roll está activo, resuelve cuál es la ventana BTC/ETH/... de
        15 min vigente y actualiza self.token_id / self.market_title si cambió.
        Devuelve True si hay un mercado válido, aceptando órdenes, y con
        margen de tiempo suficiente para operar con seguridad.
        """
        if not self.auto_roll:
            return self.token_id is not None

        info = await get_current_market_async(client, asset=self.asset)
        if info is None:
            self.log("warning", "No se pudo resolver la ventana activa todavía. Reintentando...")
            return False

        if info["window_epoch"] != self._current_window_epoch:
            anterior_slug = self._current_slug
            anterior_epoch = self._current_window_epoch

            self._current_window_epoch = info["window_epoch"]
            self._current_slug = info["slug"]
            self.market_title = info["market_title"]
            self.token_id = info["token_id_up"] if self.outcome_name == "Up" else info["token_id_down"]
            # El maker de pares necesita las DOS patas, no solo la del lado
            # configurado. Se guardan antes de sobrescribir nada.
            token_up_anterior, token_down_anterior = self.token_id_up, self.token_id_down
            self.token_id_up = info["token_id_up"]
            self.token_id_down = info["token_id_down"]
            # Necesario para consultar el flujo real de operaciones del mercado.
            self.condition_id = info.get("condition_id")
            self._ultimo_trade_ts = 0

            # Al rotar de ventana, cancela cualquier orden simulada pendiente
            # de la ventana anterior: no tiene sentido arrastrar posición de
            # un mercado que ya cerró.
            self.sim_open_buy_order = None
            self.sim_open_sell_order = None
            self.par_orden_up = None
            self.par_orden_down = None

            # El par que quede vivo se liquida contra el resultado real: la
            # pata ganadora paga $1 por contrato y la perdedora $0. Con las dos
            # patas emparejadas el cobro es exactamente la cantidad, gane quien
            # gane; el descuadre entre patas es la parte que sí queda expuesta.
            if anterior_epoch is not None and (self.par_pos_up > 1e-9 or self.par_pos_down > 1e-9):
                self._pending_settlements.append({
                    "tipo": "par",
                    "slug": anterior_slug,
                    "epoch": anterior_epoch,
                    "qty_up": self.par_pos_up,
                    "qty_down": self.par_pos_down,
                    "coste_total": self.par_coste_up + self.par_coste_down,
                    "last_mid": self._last_mid,
                    "intentos": 0,
                    "token_id": token_up_anterior,
                    "market_title": self.market_title,
                })
                self.log(
                    "warning",
                    f"Ventana cerrada con par vivo: {self.par_pos_up:.2f} Up / {self.par_pos_down:.2f} Down "
                    f"(coste total ${self.par_coste_up + self.par_coste_down:.2f}). Pendiente de liquidar."
                )
                self.par_pos_up = self.par_pos_down = 0.0
                self.par_coste_up = self.par_coste_down = 0.0
                self.par_lotes_up, self.par_lotes_down = [], []

            # El inventario que quede al cierre NO se arrastra: ese contrato
            # resolvió a 0 o a 1. Se encola para liquidarlo contra el resultado
            # real en cuanto Polymarket lo publique.
            if anterior_epoch is not None and self.sim_position > 1e-9:
                self._pending_settlements.append({
                    "slug": anterior_slug,
                    "epoch": anterior_epoch,
                    "qty": self.sim_position,
                    "avg_cost": self.sim_avg_buy_price,
                    "last_mid": self._last_mid,
                    "intentos": 0,
                    # Se capturan aquí, no al liquidar: para entonces el bot ya
                    # habrá rotado a la vela siguiente y estos campos apuntarían
                    # al mercado equivocado.
                    "token_id": self.token_id,
                    "market_title": self.market_title,
                })
                self.log(
                    "warning",
                    f"Ventana cerrada con {self.sim_position:.2f} contratos en inventario "
                    f"(coste medio ${self.sim_avg_buy_price:.3f}). Pendiente de liquidar al resultado real."
                )
                self.sim_position = 0.0
                self.sim_avg_buy_price = 0.0

            self.log("info", f"Nueva ventana activa: {self.market_title} | token_id={self.token_id}")

        if not info.get("accepting_orders", False):
            self.log("warning", "El mercado activo aún no acepta órdenes. Esperando...")
            return False

        # Zona de seguridad: no operar en los últimos 30s de la ventana
        # (mismo filtro que usa src/maker_bot.js en el core de Node)
        if info["seconds_left"] < 30:
            self.log("info", f"Faltan {info['seconds_left']:.0f}s para el cierre. Pausando hasta la siguiente ventana.")
            return False

        return True

    async def _process_settlements(self, client: httpx.AsyncClient):
        """
        Liquida el inventario que quedó vivo al cerrar cada ventana.

        Es el riesgo principal de hacer de market maker en un binario: si te
        pilla el vencimiento con posición, el contrato vale 0 o 1, no el mid.
        Sin esto la simulación solo contabiliza los round-trips completados
        —rentables por construcción— y nunca cobra la factura del vencimiento.

        Polymarket tarda minutos en resolver, así que se reintenta. Si se agotan
        los intentos se liquida al último mid observado y se avisa: es una
        aproximación, no el resultado real.
        """
        if not self._pending_settlements:
            return

        siguen = []
        for p in self._pending_settlements:
            p["intentos"] += 1
            resultado = None
            if p["slug"]:
                resultado = await fetch_resolution_async(client, p["slug"])

            # --- Liquidación de un PAR -------------------------------------
            # Aquí no hay "valor del contrato": cada pata cobra por separado,
            # $1 la ganadora y $0 la perdedora. Con las patas emparejadas el
            # ingreso es la cantidad exacta gane quien gane, que es justo lo
            # que hace que el par no tenga riesgo direccional.
            if p.get("tipo") == "par":
                if resultado is None:
                    if p["intentos"] < self.settlement_max_intentos:
                        siguen.append(p)
                        continue
                    # Sin resolución: el emparejado cobra 1 igualmente, y del
                    # descuadre no se sabe nada, así que se valora a 0. Es la
                    # hipótesis conservadora y queda marcada como aproximada.
                    emparejado = min(p["qty_up"], p["qty_down"])
                    ingreso = emparejado
                    aprox_par = True
                else:
                    ingreso = p["qty_up"] if resultado == "Up" else p["qty_down"]
                    aprox_par = False

                pnl = ingreso - p["coste_total"]
                self.sim_balance_usdc += ingreso
                self.realized_pnl += pnl
                self.log(
                    "sell" if pnl >= 0 else "error",
                    f"Liquidacion de PAR ({resultado or 'sin resolver'}): "
                    f"{p['qty_up']:.2f} Up / {p['qty_down']:.2f} Down | coste ${p['coste_total']:.2f} "
                    f"-> ingreso ${ingreso:.2f} | PnL {pnl:+.2f} USDC"
                    + (" (APROXIMADO)" if aprox_par else "")
                )
                self.journal.registrar(
                    mode=self.mode, strategy=self.strategy, side="SETTLE",
                    price=(ingreso / max(p["qty_up"] + p["qty_down"], 1e-9)),
                    qty=p["qty_up"] + p["qty_down"], cash=ingreso,
                    token_id=p.get("token_id"), market_title=p.get("market_title"),
                    outcome_name=resultado,
                    position_after=0.0,
                    avg_cost_after=p["coste_total"] / max(p["qty_up"] + p["qty_down"], 1e-9),
                    pnl=pnl,
                    note="par_aproximado" if aprox_par else "par_resuelto_gamma",
                )
                continue

            if resultado is not None:
                gano = (resultado == self.outcome_name)
                valor = 1.0 if gano else 0.0
                aproximado = False
            elif p["intentos"] < self.settlement_max_intentos:
                siguen.append(p)
                continue
            else:
                # Gamma no resolvió a tiempo: se usa el último mid conocido.
                valor = p["last_mid"] if p["last_mid"] is not None else p["avg_cost"]
                aproximado = True

            ingreso = p["qty"] * valor
            coste = p["qty"] * p["avg_cost"]
            pnl = ingreso - coste

            self.sim_balance_usdc += ingreso
            self.realized_pnl += pnl

            nota = " (APROXIMADO: gamma no resolvió a tiempo)" if aproximado else ""
            # Se marca el aproximado: un análisis posterior no debe mezclar
            # liquidaciones resueltas de verdad con las estimadas por last_mid.
            self.journal.registrar(
                mode=self.mode, strategy=self.strategy, side="SETTLE",
                price=valor, qty=p["qty"], cash=ingreso,
                token_id=p.get("token_id"), market_title=p.get("market_title"),
                outcome_name=self.outcome_name,
                position_after=0.0, avg_cost_after=p["avg_cost"],
                pnl=pnl,
                note="aproximado_last_mid" if aproximado else "resuelto_gamma",
            )
            self.log(
                "sell" if pnl >= 0 else "error",
                f"Liquidacion de vencimiento: {p['qty']:.2f} contratos a ${valor:.2f} "
                f"(coste ${p['avg_cost']:.3f}) | PnL: {pnl:+.2f} USDC{nota}"
            )

        self._pending_settlements = siguen

    async def _refresh_analysis_signal(self, client: httpx.AsyncClient) -> bool:
        """
        Consulta /api/summary en el core Node (vía AnalysisClient, cacheado
        ~2s para no golpearlo en cada ciclo de 5s) y:

          - GATE: si la señal no es favorable (sin edge, régimen HIGH, o
            /api/summary inalcanzable), pausa el ciclo -- no coloca ni
            re-cotiza órdenes.
          - SIZE: si es favorable, ajusta self.current_order_size_usdc según
            kelly_fraction * kelly_to_usdc_bankroll, con piso en
            min_order_size_usdc y techo en base_order_size_usdc.

        Devuelve True si el bot debe proceder a operar este ciclo.
        """
        if not self.use_analysis_signal:
            return True

        signal = await self._analysis_client.get_signal(client)
        self._last_signal = signal

        if not signal.ok:
            self.log("warning", "Señal de análisis no disponible (¿está corriendo server.js en localhost:8787?). Pausando cotización por seguridad.")
            return False

        # Para la estrategia Maker, la condición de operar depende de maker_status == "ACTIVE"
        # Comparación robusta: ignorar mayúsculas/minúsculas y espacios
        maker_active = (
            isinstance(signal.maker_status, str)
            and signal.maker_status.strip().upper() == "ACTIVE"
        )
        is_favorable = maker_active if self.strategy == "maker" else signal.favorable

        if not is_favorable:
            reason = "Estrategia/Riesgo"
            if signal.seconds_left is not None and (signal.seconds_left < 60 or signal.seconds_left > 840):
                reason = f"Ventana límite de tiempo de vela (tLeft={signal.seconds_left:.0f}s fuera del rango 60s-840s)"
            elif self.strategy == "maker" and not maker_active:
                reason = f"Estado Maker inactivo ('{signal.maker_status}')"
            elif signal.edge_pct is not None and signal.edge_pct <= 0:
                reason = f"Edge no favorable ({signal.edge_pct}%)"
            elif signal.can_trade is False:
                reason = "CanTrade evaluado como False por el motor de riesgo"

            self.log(
                "info",
                f"Pausa por estrategia ({reason}) [canTrade={signal.can_trade}, edge={signal.edge_pct}, "
                f"maker_status='{signal.maker_status}', estrategia={self.strategy}, régimen={signal.risk_regime}]. Sin operar."
            )
            return False

        # --- Sizing por Kelly ---
        if signal.kelly_fraction is not None and signal.kelly_fraction > 0:
            suggested = signal.kelly_fraction * self.kelly_to_usdc_bankroll
            sized = max(self.min_order_size_usdc, min(self.base_order_size_usdc, suggested))
            if abs(sized - self.current_order_size_usdc) > 0.01:
                self.log(
                    "info",
                    f"Ajustando tamaño de orden por Kelly: {self.current_order_size_usdc:.2f} -> {sized:.2f} USDC "
                    f"(kelly_fraction={signal.kelly_fraction:.4f}, bankroll_ref=${self.kelly_to_usdc_bankroll:.0f})"
                )
            self.current_order_size_usdc = sized
        else:
            # Sin fracción de Kelly disponible: usa el tamaño base tal cual.
            self.current_order_size_usdc = self.base_order_size_usdc

        return True

    async def _trading_loop(self):
        async with httpx.AsyncClient() as client:
            while self.is_running:
                try:
                    # 0. Resolver/rotar la ventana de 15 min vigente (si auto_roll=True)
                    market_ready = await self._refresh_active_market(client)

                    # Se liquida SIEMPRE, aunque el mercado nuevo no esté listo:
                    # si se colgara de `market_ready` se perderían resoluciones
                    # mientras gamma tarda, y el slug viejo caduca.
                    await self._process_settlements(client)

                    if not market_ready:
                        await asyncio.sleep(self.poll_interval_s)
                        continue

                    # El maker de pares necesita los DOS libros y no depende de
                    # la señal direccional del core (el par gana o pierde por
                    # su coste, no por hacia dónde vaya el precio), así que
                    # tiene su propia rama antes del gate de análisis.
                    if self.strategy == "pair":
                        if self.mode == "dry_run":
                            await self._run_pair_strategy(client)
                        await asyncio.sleep(self.poll_interval_s)
                        continue

                    # 1. Fetch real-time order book from Polymarket CLOB
                    #
                    # El libro se pide ANTES de consultar la señal a propósito.
                    # Los fills y la salida de urgencia dependen solo del libro,
                    # y tienen que poder ejecutarse aunque el visor esté caído o
                    # el maker en pausa; si colgaran del gate de análisis, el
                    # inventario se quedaría atrapado hasta el vencimiento justo
                    # en los momentos de más riesgo.
                    url = f"{self.clob_url}/book?token_id={self.token_id}"
                    response = await client.get(url)

                    if response.status_code != 200:
                        self.log("error", f"Failed to fetch order book: Code {response.status_code}")
                        await asyncio.sleep(self.poll_interval_s)
                        continue

                    book = response.json()
                    bids = book.get("bids", [])
                    asks = book.get("asks", [])

                    if not bids or not asks:
                        self.log("warning", "Empty order book. Waiting for liquidity...")
                        await asyncio.sleep(self.poll_interval_s)
                        continue

                    # CLOB devuelve los dos lados ordenados de PEOR a MEJOR:
                    # `bids` ascendente y `asks` descendente, así que el mejor
                    # precio de cada lado es el ÚLTIMO elemento, no el primero.
                    # Leyendo [0] se tomaba el peor de cada lado (0.01 / 0.99 en
                    # un libro cuyo toque real era 0.97 / 0.98), con lo que el
                    # bot creía ver un spread de 98 centavos que no existía:
                    # cotizaba en los extremos y su condición de fill
                    # (best_ask <= mi_bid) no se cumplía nunca. Esa es la causa
                    # de que no entrara una sola operación en ~100 velas.
                    # Se toma max/min en vez de [-1] para no depender del orden.
                    best_bid = max(float(b["price"]) for b in bids)
                    best_ask = min(float(a["price"]) for a in asks)
                    mid_price = (best_bid + best_ask) / 2.0
                    # Último precio conocido de la ventana: es el respaldo para
                    # liquidar si gamma no llega a publicar el resultado.
                    self._last_mid = mid_price

                    # 2. Ejecutar órdenes en reposo y evaluar la salida de
                    #    urgencia. Ambas cosas van ANTES del gate de señal.
                    if self.mode == "dry_run":
                        self._procesar_fills(best_bid, best_ask)

                        motivo = self._salida_forzosa(best_bid)
                        if motivo:
                            # Se ejecuta YA, cruzando el spread. Dejarla como
                            # orden en reposo hacía que persiguiera al precio
                            # sin alcanzarlo. Ver _vender_al_mercado().
                            self._vender_al_mercado(best_bid, best_ask, motivo)
                            await asyncio.sleep(self.poll_interval_s)
                            continue

                    # 3. Consultar el análisis del core Node: gate + size (Kelly)
                    analysis_ok = await self._refresh_analysis_signal(client)
                    if not analysis_ok:
                        await asyncio.sleep(self.poll_interval_s)
                        continue

                    # 4. Run selected trading strategy
                    if self.mode == "dry_run":
                        await self._run_dry_run_strategy(best_bid, best_ask, mid_price)
                    else:
                        await self._run_live_strategy(best_bid, best_ask, mid_price)

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    self.log("error", f"Error in trading loop: {str(e)}")

                # Trading frequency: poll every 5 seconds
                await asyncio.sleep(self.poll_interval_s)

    async def _leer_libro(self, client: httpx.AsyncClient, token_id: str):
        """Devuelve (best_bid, best_ask) del token, o None si no hay libro."""
        try:
            r = await client.get(f"{self.clob_url}/book?token_id={token_id}")
            if r.status_code != 200:
                return None
            libro = r.json()
            bids, asks = libro.get("bids", []), libro.get("asks", [])
            if not bids or not asks:
                return None
            # CLOB ordena de PEOR a MEJOR; se toma max/min para no depender
            # del orden (mismo motivo que en el bucle principal).
            return (max(float(b["price"]) for b in bids),
                    min(float(a["price"]) for a in asks))
        except Exception:
            return None

    async def _operaciones_recientes(self, client: httpx.AsyncClient):
        """Operaciones ejecutadas en el mercado desde la última consulta.

        Solo la primera página: a 1s de ciclo no caben 500 operaciones nuevas
        entre llamadas, y paginar por si acaso costaría más de lo que aporta.
        """
        if not self.condition_id:
            return []
        try:
            r = await client.get(
                f"https://data-api.polymarket.com/trades",
                params={"market": self.condition_id, "limit": 500, "offset": 0},
                headers={"accept": "application/json"},
            )
            if r.status_code != 200:
                return []
            lote = r.json()
        except Exception:
            return []
        if not isinstance(lote, list):
            return []

        nuevas = []
        for t in lote:
            try:
                ts = int(t["timestamp"])
                if ts <= self._ultimo_trade_ts:
                    continue
                nuevas.append({
                    "ts": ts,
                    "asset": str(t["asset"]),
                    "side": str(t["side"]).upper(),   # lado del TAKER
                    "price": float(t["price"]),
                    "size": float(t["size"]),
                })
            except (KeyError, TypeError, ValueError):
                continue
        if nuevas:
            self._ultimo_trade_ts = max(t["ts"] for t in nuevas)
        elif self._ultimo_trade_ts == 0 and lote:
            # Primera vuelta: se marca el punto de partida sin ejecutar nada,
            # para no llenar órdenes con el historial entero del mercado.
            try:
                self._ultimo_trade_ts = max(int(t["timestamp"]) for t in lote)
            except (KeyError, TypeError, ValueError):
                pass
            return []
        return nuevas

    def _fills_por_flujo(self, operaciones, bid_up, ask_up, bid_down, ask_down):
        """Llena las órdenes en reposo con las operaciones que las habrían cruzado.

        Regla: `side` es el lado del TAKER. Un taker que VENDE golpea el bid,
        así que llena una orden de compra en reposo cuyo precio esté en o por
        encima del precio ejecutado. La cantidad se limita al tamaño de esa
        operación: no se puede absorber más de lo que realmente se negoció.
        """
        for op in operaciones:
            if op["side"] != "SELL":
                continue  # solo las ventas de takers llenan nuestras compras

            if op["asset"] == self.token_id_up:
                lado, orden = "Up", self.par_orden_up
                b, a = bid_up, ask_up
            elif op["asset"] == self.token_id_down:
                lado, orden = "Down", self.par_orden_down
                b, a = bid_down, ask_down
            else:
                continue

            if not orden or op["price"] > orden["price"] + 1e-9:
                continue

            qty = min(orden["quantity"], op["size"])
            if qty <= 1e-9:
                continue
            self._ejecutar_pata(lado, orden["price"], qty, b, a)

    def _ejecutar_pata(self, lado: str, precio: float, qty: float,
                       best_bid: float, best_ask: float):
        """Contabiliza la compra de una pata. Común a ambos motores de fill."""
        coste = qty * precio
        if self.sim_balance_usdc < coste:
            return
        emparejado_antes = min(self.par_pos_up, self.par_pos_down)
        self.sim_balance_usdc -= coste
        (self.par_lotes_up if lado == "Up" else self.par_lotes_down).append(
            {"qty": qty, "precio": precio}
        )
        if lado == "Up":
            self.par_pos_up += qty
            self.par_coste_up += coste
            if self.par_orden_up and qty >= self.par_orden_up["quantity"] - 1e-9:
                self.par_orden_up = None
            elif self.par_orden_up:
                self.par_orden_up["quantity"] -= qty
        else:
            self.par_pos_down += qty
            self.par_coste_down += coste
            if self.par_orden_down and qty >= self.par_orden_down["quantity"] - 1e-9:
                self.par_orden_down = None
            elif self.par_orden_down:
                self.par_orden_down["quantity"] -= qty
        self.total_sim_trades += 1

        emparejado = min(self.par_pos_up, self.par_pos_down)
        if emparejado > emparejado_antes + 0.01:
            self.par_completos += 1
        self.log("buy", f"PATA {lado} llena (flujo real): {qty:.2f} @ ${precio:.3f} | "
                        f"par {self.par_pos_up:.2f}/{self.par_pos_down:.2f} (emparejado {emparejado:.2f})")
        self.journal.registrar(
            mode=self.mode, strategy=self.strategy, side="BUY",
            price=precio, qty=qty, cash=-coste,
            token_id=self.token_id_up if lado == "Up" else self.token_id_down,
            market_title=self.market_title, outcome_name=lado,
            best_bid=best_bid, best_ask=best_ask,
            position_after=self.par_pos_up if lado == "Up" else self.par_pos_down,
            avg_cost_after=precio,
            note=f"pata_{lado.lower()}_flujo",
        )

    def _fill_par(self, lado: str, best_bid: float, best_ask: float):
        """Ejecuta la orden en reposo de una pata si el mercado la cruza."""
        orden = self.par_orden_up if lado == "Up" else self.par_orden_down
        if not orden:
            return
        if best_ask > orden["price"]:
            return
        emparejado_antes = min(self.par_pos_up, self.par_pos_down)

        precio = orden["price"]          # ejecuta a su propio precio, como maker
        qty = orden["quantity"]
        coste = qty * precio
        if self.sim_balance_usdc < coste:
            self.log("warning", f"Sin saldo para la pata {lado}. Cancelando.")
            if lado == "Up":
                self.par_orden_up = None
            else:
                self.par_orden_down = None
            return

        self.sim_balance_usdc -= coste
        if lado == "Up":
            self.par_pos_up += qty
            self.par_coste_up += coste
            self.par_orden_up = None
        else:
            self.par_pos_down += qty
            self.par_coste_down += coste
            self.par_orden_down = None
        self.total_sim_trades += 1

        emparejado = min(self.par_pos_up, self.par_pos_down)
        # Un par se cuenta cuando la pata que entra empareja con la contraria,
        # que es el único caso en que el edge se materializa.
        if emparejado > emparejado_antes + 0.01:
            self.par_completos += 1
        self.log("buy", f"PATA {lado} llena: {qty:.2f} @ ${precio:.3f} | "
                        f"par {self.par_pos_up:.2f}/{self.par_pos_down:.2f} (emparejado {emparejado:.2f})")
        self.journal.registrar(
            mode=self.mode, strategy=self.strategy, side="BUY",
            price=precio, qty=qty, cash=-coste,
            token_id=self.token_id_up if lado == "Up" else self.token_id_down,
            market_title=self.market_title, outcome_name=lado,
            best_bid=best_bid, best_ask=best_ask,
            position_after=self.par_pos_up if lado == "Up" else self.par_pos_down,
            avg_cost_after=precio,
            note=f"pata_{lado.lower()}",
        )

    def _vender_pata_suelta(self, lado: str, best_bid: float, best_ask: float, motivo: str):
        """Deshace el descuadre entre patas cruzando el spread.

        Un par completo no necesita salida: cobra $1 gane quien gane. Lo que sí
        hay que cerrar es la parte SIN emparejar, que es exposición direccional
        pura — exactamente el riesgo que esta estrategia existe para evitar.
        """
        exceso = (self.par_pos_up - self.par_pos_down) if lado == "Up" else (self.par_pos_down - self.par_pos_up)
        if exceso <= 1e-9:
            return
        precio = max(0.01, best_bid)
        ingreso = exceso * precio

        # Se retira en LIFO: los lotes más recientes son los que crearon el
        # exceso. Usar el coste medio de la pata registraba un beneficio que no
        # existía y dejaba el par emparejado con un coste peor del que tenía.
        lotes = self.par_lotes_up if lado == "Up" else self.par_lotes_down
        por_retirar, coste_exceso = exceso, 0.0
        while por_retirar > 1e-9 and lotes:
            lote = lotes[-1]
            toma = min(lote["qty"], por_retirar)
            coste_exceso += toma * lote["precio"]
            lote["qty"] -= toma
            por_retirar -= toma
            if lote["qty"] <= 1e-9:
                lotes.pop()
        # Si por lo que sea faltaran lotes, se completa al coste medio para no
        # dejar la contabilidad descuadrada.
        if por_retirar > 1e-9:
            medio = (self.par_coste_up / max(self.par_pos_up, 1e-9)) if lado == "Up" else (self.par_coste_down / max(self.par_pos_down, 1e-9))
            coste_exceso += por_retirar * medio

        if lado == "Up":
            self.par_pos_up -= exceso
            self.par_coste_up -= coste_exceso
        else:
            self.par_pos_down -= exceso
            self.par_coste_down -= coste_exceso

        coste_unit = coste_exceso / max(exceso, 1e-9)
        pnl = ingreso - coste_exceso
        self.par_patas_sueltas += 1
        self.sim_balance_usdc += ingreso
        self.realized_pnl += pnl
        self.total_sim_trades += 1
        self.log(
            "sell" if pnl >= 0 else "error",
            f"PATA SUELTA {lado} cerrada ({motivo}): {exceso:.2f} @ ${precio:.3f} "
            f"(coste ${coste_unit:.3f}) | PnL {pnl:+.2f} USDC"
        )
        self.journal.registrar(
            mode=self.mode, strategy=self.strategy, side="SELL",
            price=precio, qty=exceso, cash=ingreso,
            token_id=self.token_id_up if lado == "Up" else self.token_id_down,
            market_title=self.market_title, outcome_name=lado,
            best_bid=best_bid, best_ask=best_ask,
            position_after=self.par_pos_up if lado == "Up" else self.par_pos_down,
            avg_cost_after=coste_unit, pnl=pnl,
            note=f"pata_suelta: {motivo}",
        )

    async def _run_pair_strategy(self, client: httpx.AsyncClient):
        """Maker de dos lados sobre el par Up+Down.

        La idea: Up + Down = 1 al vencimiento SIEMPRE. Si se compran las dos
        patas por menos de $1 juntas, el beneficio queda cerrado y no depende
        de hacia dónde vaya bitcoin. Es la diferencia de fondo con el maker de
        un solo lado, que solo ganaba si el precio subía y por eso acababa
        siendo una apuesta direccional con relación riesgo/beneficio de 1:5.
        """
        if not self.token_id_up or not self.token_id_down:
            return

        libro_up = await self._leer_libro(client, self.token_id_up)
        libro_down = await self._leer_libro(client, self.token_id_down)
        if libro_up is None or libro_down is None:
            return
        bid_up, ask_up = libro_up
        bid_down, ask_down = libro_down
        self._last_mid = (bid_up + ask_up) / 2.0

        # 1. Ejecutar lo que el mercado haya cruzado.
        if self.usar_flujo_real:
            operaciones = await self._operaciones_recientes(client)
            self._fills_por_flujo(operaciones, bid_up, ask_up, bid_down, ask_down)
        else:
            self._fill_par("Up", bid_up, ask_up)
            self._fill_par("Down", bid_down, ask_down)

        restantes = self.segundos_restantes()
        cerrando = restantes is not None and restantes < self.segundos_para_liquidar

        # 2. El descuadre entre patas es exposición direccional: se cierra.
        #
        # Cuál de las dos salidas conviene NO se decide contra un umbral
        # absoluto sino comparando las dos pérdidas, que es el error que tenía
        # antes: exigir que el par completado bajara de $1 hacía que se cortara
        # casi siempre, y cortar suele ser MÁS caro que completar.
        #
        #   completar -> se paga el ask de la otra pata y se cobra $1
        #                pérdida = (coste_pata + ask_otra) - 1
        #   cortar    -> se vende la pata al bid
        #                pérdida = coste_pata - bid_propio
        #
        # Con Up comprado a 0.96, Down al ask 0.05 y Up al bid 0.93:
        # completar pierde 1c y cortar pierde 3c. Se elige el mal menor.
        hay_descuadre = abs(self.par_pos_up - self.par_pos_down) > 0.01
        if not hay_descuadre:
            self._descuadre_desde = None
        else:
            if self._descuadre_desde is None:
                self._descuadre_desde = time.time()
            esperando = (time.time() - self._descuadre_desde) < self.segundos_gracia_par

            lado = "Up" if self.par_pos_up > self.par_pos_down else "Down"
            b, a = (bid_up, ask_up) if lado == "Up" else (bid_down, ask_down)
            otro_ask = ask_down if lado == "Up" else ask_up
            coste_unit = (self.par_coste_up / max(self.par_pos_up, 1e-9)) if lado == "Up" else (self.par_coste_down / max(self.par_pos_down, 1e-9))

            perdida_completar = (coste_unit + otro_ask) - 1.0
            perdida_cortar = coste_unit - max(0.01, b)

            # Se le da margen a la segunda pata antes de deshacer nada: cortar
            # en el mismo ciclo en que entra la primera hace imposible cerrar
            # un par, que es justo lo que la estrategia viene a hacer. La
            # ventana de cierre manda por encima de la gracia.
            if esperando and not cerrando:
                pass  # se deja la otra orden viva a la espera
            elif not cerrando and perdida_completar < perdida_cortar:
                self._completar_par(lado, otro_ask, bid_up, ask_up, bid_down, ask_down)
                self._descuadre_desde = None
            else:
                motivo = ("cerrando ventana" if cerrando
                          else f"sin pareja en {self.segundos_gracia_par:.0f}s; "
                               f"cortar {100*perdida_cortar:.2f}c vs completar {100*perdida_completar:.2f}c")
                self._vender_pata_suelta(lado, b, a, motivo)
                self._descuadre_desde = None

        if cerrando:
            self.par_orden_up = self.par_orden_down = None
            return

        objetivo_up = round(bid_up + self.quote_delta * max(0.0, ask_up - bid_up), 3)
        objetivo_down = round(bid_down + self.quote_delta * max(0.0, ask_down - bid_down), 3)

        # 3a. Con descuadre en gracia, lo único que interesa es CERRAR el par.
        # Se cotiza solo la pata que falta, y al precio máximo que aún deja el
        # par rentable dado lo ya pagado — no al toque, que puede ser peor o
        # mejor. Cotizar la pata sobrante aquí solo agrandaría el descuadre.
        if hay_descuadre:
            sobra = "Up" if self.par_pos_up > self.par_pos_down else "Down"
            falta = "Down" if sobra == "Up" else "Up"
            pagado = ((self.par_coste_up / max(self.par_pos_up, 1e-9)) if sobra == "Up"
                      else (self.par_coste_down / max(self.par_pos_down, 1e-9)))
            tope = 1.0 - self.margen_minimo_par - pagado
            toque = objetivo_down if falta == "Down" else objetivo_up
            precio = round(min(toque, tope), 3)
            exceso = abs(self.par_pos_up - self.par_pos_down)
            if precio >= 0.01 and exceso > 0.01:
                orden = {"price": precio, "quantity": exceso}
                if falta == "Up":
                    self.par_orden_up, self.par_orden_down = orden, None
                else:
                    self.par_orden_down, self.par_orden_up = orden, None
            else:
                # Ni al mejor precio posible sale el par: no se persigue.
                self.par_orden_up = self.par_orden_down = None
            return

        # 3b. Sin descuadre: se cotizan las dos patas, si el par entra con margen.
        coste_par = objetivo_up + objetivo_down

        if coste_par > 1.0 - self.margen_minimo_par:
            if self.par_orden_up or self.par_orden_down:
                self.par_orden_up = self.par_orden_down = None
            return

        comprometido = self.par_coste_up + self.par_coste_down
        if comprometido >= self.current_order_size_usdc * self.max_inventory_orders:
            return

        qty = self.current_order_size_usdc / max(coste_par, 0.01)
        for lado, precio in (("Up", objetivo_up), ("Down", objetivo_down)):
            actual = self.par_orden_up if lado == "Up" else self.par_orden_down
            if actual and abs(actual["price"] - precio) <= self.regrid_tolerance:
                continue
            orden = {"price": precio, "quantity": qty}
            if lado == "Up":
                self.par_orden_up = orden
            else:
                self.par_orden_down = orden
        self.log("info", f"Par cotizado: Up ${objetivo_up:.3f} + Down ${objetivo_down:.3f} = "
                         f"${coste_par:.3f} (margen {100*(1-coste_par):.2f}c) x{qty:.2f}")

    def _completar_par(self, lado_sobrante: str, ask_otro: float,
                       bid_up: float, ask_up: float, bid_down: float, ask_down: float):
        """Compra la pata que falta CRUZANDO el spread para cerrar el par."""
        falta = "Down" if lado_sobrante == "Up" else "Up"
        exceso = abs(self.par_pos_up - self.par_pos_down)
        coste = exceso * ask_otro
        if self.sim_balance_usdc < coste:
            return
        self.sim_balance_usdc -= coste
        (self.par_lotes_up if falta == "Up" else self.par_lotes_down).append({"qty": exceso, "precio": ask_otro})
        if falta == "Up":
            self.par_pos_up += exceso
            self.par_coste_up += coste
        else:
            self.par_pos_down += exceso
            self.par_coste_down += coste
        self.total_sim_trades += 1
        total = self.par_coste_up + self.par_coste_down
        emparejado = min(self.par_pos_up, self.par_pos_down)
        self.log("buy", f"Par COMPLETADO comprando {falta} a mercado: {exceso:.2f} @ ${ask_otro:.3f} | "
                        f"coste del par ${total / max(emparejado, 1e-9):.4f}")
        self.journal.registrar(
            mode=self.mode, strategy=self.strategy, side="BUY",
            price=ask_otro, qty=exceso, cash=-coste,
            token_id=self.token_id_up if falta == "Up" else self.token_id_down,
            market_title=self.market_title, outcome_name=falta,
            best_bid=bid_up if falta == "Up" else bid_down,
            best_ask=ask_up if falta == "Up" else ask_down,
            position_after=self.par_pos_up if falta == "Up" else self.par_pos_down,
            avg_cost_after=ask_otro,
            note="completar_par",
        )

    def segundos_restantes(self) -> Optional[float]:
        """Segundos hasta el cierre de la ventana, calculados del reloj propio.

        No se toma de la señal de análisis a propósito: el tiempo que queda es
        justo el dato que hace falta para liquidar de urgencia, y si dependiera
        del visor desaparecería precisamente cuando el visor se cae.
        """
        if self._current_window_epoch is None:
            return None
        return (self._current_window_epoch + 900) - time.time()

    def _salida_forzosa(self, best_bid: float) -> Optional[str]:
        """¿Hay que liquidar el inventario ya? Devuelve el motivo, o None.

        Se evalúa FUERA de la estrategia y antes de cualquier gate, porque los
        dos disparadores coinciden con los momentos en que los gates cierran:
        el motor Node pausa el maker en los últimos 30s de vela y cuando la
        volatilidad se dispara, y el filtro de spread mínimo salta cuando el
        mercado se decide y el toque se comprime. Con el stop dentro de la
        estrategia quedaba inalcanzable en los tres casos, que son los que
        produjeron las liquidaciones a $0.00.
        """
        if self.sim_position < 0.5:
            return None

        restantes = self.segundos_restantes()
        if restantes is not None and restantes < self.segundos_para_liquidar:
            return f"quedan {restantes:.0f}s de vela"

        if self.sim_avg_buy_price > 0 and best_bid < self.sim_avg_buy_price * (1 - self.stop_loss_pct):
            caida = 100 * (1 - best_bid / self.sim_avg_buy_price)
            return f"precio {caida:.0f}% bajo el coste medio (bid {best_bid:.3f} vs coste {self.sim_avg_buy_price:.3f})"

        return None

    def _procesar_fills(self, best_bid: float, best_ask: float):
        """Ejecuta las órdenes en reposo contra el libro actual.

        Corre en CADA ciclo, antes de los gates. Antes vivía dentro de la
        estrategia y por tanto detrás del gate de señal: si el visor se caía,
        las órdenes abiertas se quedaban congeladas sin ejecutar ni cancelar,
        y el inventario llegaba al vencimiento sin haber tenido ocasión de
        cerrarse.
        """
        self._fill_compra(best_bid, best_ask)
        self._fill_venta(best_bid, best_ask)

    async def _run_dry_run_strategy(self, best_bid: float, best_ask: float, mid_price: float):
        market_spread = best_ask - best_bid

        # 1. OPTIMIZACION 1: Filtro de Spread Minimo (Evitar operar cuando el spread es < 0.010 / 1.0%)
        min_required_spread = 0.010
        if market_spread < min_required_spread:
            self.log("info", f"Spread ajustado ({market_spread:.3f} < {min_required_spread:.3f}). Esperando expansion de liquidez...")
            return

        # 2. OPTIMIZACION 2: Re-cotizacion Asimetrica por Inventario (Inventory Skew)
        # Si acumulamos posiciones largas, elevamos la punta vendedora (+0.010) para capturar mas spread en la salida
        #
        # `sim_position` está en CONTRATOS y `order_size_usdc` en DOLARES, así que
        # antes se comparaban magnitudes distintas: el tope real salía ~1/precio
        # veces desplazado (a 0.50 topaba en 1.5 órdenes en vez de 3, y a 0.25 ni
        # siquiera dejaba colocar una orden entera). Se convierte a contratos.
        max_position_contracts = (
            self.current_order_size_usdc * self.max_inventory_orders
        ) / max(mid_price, 0.01)

        inventory_ratio = min(1.0, self.sim_position / max_position_contracts)
        skew_offset = round(inventory_ratio * 0.010, 3)

        spread_val = max(market_spread, mid_price * (self.spread_pct / 100.0))

        # Los fills ya se procesaron en _procesar_fills(), antes de los gates.
        # A partir de aquí solo se COTIZA.
        self._cotizar(best_bid, best_ask, mid_price, market_spread, skew_offset, spread_val)

    def _fill_compra(self, best_bid: float, best_ask: float):
        if self.sim_open_buy_order:
            buy_price = self.sim_open_buy_order["price"]
            if best_ask <= buy_price:
                # Una orden límite en reposo ejecuta A SU PROPIO PRECIO: es el
                # vendedor quien cruza contra ella. Rellenar a `best_ask` (que
                # aquí es <= buy_price) regalaba una mejora de precio que un
                # maker nunca obtiene, e inflaba el PnL en cada compra.
                fill_price = buy_price
                qty = self.sim_open_buy_order["quantity"]
                cost = qty * fill_price

                if self.sim_balance_usdc >= cost:
                    self.sim_balance_usdc -= cost
                    prev_pos = self.sim_position
                    prev_cost = prev_pos * self.sim_avg_buy_price

                    self.sim_position += qty
                    self.sim_avg_buy_price = (prev_cost + cost) / self.sim_position

                    self.total_sim_trades += 1
                    self.log("buy", f"Simulated BUY Filled: {qty:.2f} YES/NO @ ${fill_price:.2f} | Cost: {cost:.2f} USDC | Avg Cost: ${self.sim_avg_buy_price:.4f}")
                    # Sin pnl: una compra abre posición, todavía no captura nada.
                    self.journal.registrar(
                        mode=self.mode, strategy=self.strategy, side="BUY",
                        price=fill_price, qty=qty, cash=-cost,
                        token_id=self.token_id, market_title=self.market_title,
                        outcome_name=self.outcome_name,
                        best_bid=best_bid, best_ask=best_ask,
                        position_after=self.sim_position,
                        avg_cost_after=self.sim_avg_buy_price,
                    )
                    self.sim_open_buy_order = None
                else:
                    self.log("warning", "Insufficient simulated USDC balance to fill buy order! Cancelling order.")
                    self.sim_open_buy_order = None

    def _vender_al_mercado(self, best_bid: float, best_ask: float, motivo: str):
        """Cierra el inventario CRUZANDO el spread, sin esperar contrapartida.

        Una salida de urgencia no puede ser una orden límite en reposo: en un
        mercado que cae, cada ciclo la orden se coloca al bid de ese momento y
        al ciclo siguiente el bid ya está por debajo, así que la condición de
        ejecución (best_bid >= precio) no se cumple nunca y la orden persigue
        al precio sin alcanzarlo. Medido: stop en 0.538 que acabó ejecutando a
        0.470 (-1.03 USDC) porque solo se llenó cuando el precio dejó de caer.

        Un stop real toma liquidez: se vende al bid vigente y se acabó.
        """
        qty = self.sim_position
        if qty <= 0:
            return
        fill_price = max(0.01, best_bid)
        revenue = qty * fill_price
        trade_pnl = revenue - qty * self.sim_avg_buy_price

        self.sim_balance_usdc += revenue
        self.sim_position = 0.0
        self.realized_pnl += trade_pnl
        self.total_sim_trades += 1
        self.sim_open_sell_order = None
        self.sim_open_buy_order = None

        self.log(
            "sell" if trade_pnl >= 0 else "error",
            f"SALIDA FORZOSA ({motivo}): vendidos {qty:.2f} contratos @ ${fill_price:.3f} "
            f"(coste medio ${self.sim_avg_buy_price:.3f}) | PnL {trade_pnl:+.2f} USDC"
        )
        self.journal.registrar(
            mode=self.mode, strategy=self.strategy, side="SELL",
            price=fill_price, qty=qty, cash=revenue,
            token_id=self.token_id, market_title=self.market_title,
            outcome_name=self.outcome_name,
            best_bid=best_bid, best_ask=best_ask,
            position_after=0.0, avg_cost_after=self.sim_avg_buy_price,
            pnl=trade_pnl, note=f"salida_forzosa: {motivo}",
        )
        self.sim_avg_buy_price = 0.0

    def _fill_venta(self, best_bid: float, best_ask: float):
        if self.sim_open_sell_order:
            sell_price = self.sim_open_sell_order["price"]
            if best_bid >= sell_price:
                # Mismo motivo que en la compra: se ejecuta al precio propio.
                # Rellenar a `best_bid` (>= sell_price) inflaba cada venta.
                fill_price = sell_price
                qty = self.sim_open_sell_order["quantity"]
                revenue = qty * fill_price

                cost_basis = qty * self.sim_avg_buy_price
                trade_pnl = revenue - cost_basis

                self.sim_balance_usdc += revenue
                self.sim_position -= qty
                self.realized_pnl += trade_pnl
                self.total_sim_trades += 1

                self.log("sell", f"Simulated SELL Filled: {qty:.2f} YES/NO @ ${fill_price:.2f} | Revenue: {revenue:.2f} USDC | PnL: +{trade_pnl:.2f} USDC (Inventory Skew Boost)")
                # Aquí sí hay margen: es el round-trip contra el coste medio.
                self.journal.registrar(
                    mode=self.mode, strategy=self.strategy, side="SELL",
                    price=fill_price, qty=qty, cash=revenue,
                    token_id=self.token_id, market_title=self.market_title,
                    outcome_name=self.outcome_name,
                    best_bid=best_bid, best_ask=best_ask,
                    position_after=self.sim_position,
                    avg_cost_after=self.sim_avg_buy_price,
                    pnl=trade_pnl,
                )

                if self.sim_position < 0.01:
                    self.sim_position = 0.0
                    self.sim_avg_buy_price = 0.0
                self.sim_open_sell_order = None

    def _cotizar(self, best_bid: float, best_ask: float, mid_price: float,
                 market_spread: float, skew_offset: float, spread_val: float):
        """Coloca y re-cotiza las órdenes. Solo esto depende de la señal.

        Nota: si el maker está en pausa se cancela la COMPRA pero ya no la
        venta. Cancelar la venta dejaba el inventario sin ninguna orden de
        salida justo cuando el motor pausa (últimos 30s de vela y picos de
        volatilidad), que es cuando hay que estar saliendo, no retirándose.
        """
        # --- Place new orders or re-grid with Inventory Skew ---
        if self.strategy == "maker":
            if not self._last_signal or self._last_signal.maker_target_bid is None:
                self.log("info", "Maker en pausa. Se cancela la compra; la venta se mantiene para poder salir.")
                self.sim_open_buy_order = None
                return
            target_buy_price = self._last_signal.maker_target_bid
            target_sell_price = self._last_signal.maker_target_ask
            # El core Node cotiza siempre en el toque exacto (delta=0), que es
            # el punto de peor probabilidad de fill: solo cruza si un taker
            # vende justo a ese precio. Nudge simétrico hacia el spread para
            # capturar flujo que antes no llegaba a cruzar. Con quote_delta=0
            # (default) esto es un no-op y el comportamiento no cambia.
            if self.quote_delta > 0:
                spread_now = max(0.0, best_ask - best_bid)
                nudge = self.quote_delta * spread_now
                target_buy_price = round(min(target_buy_price + nudge, best_ask - 0.001), 3)
                target_sell_price = round(max(target_sell_price - nudge, best_bid + 0.001), 3)
        else:
            target_buy_price = round(mid_price - (spread_val / 2.0), 3)
            # Aplicar Inventory Skew a la punta vendedora
            target_sell_price = round(mid_price + (spread_val / 2.0) + skew_offset, 3)
            
            target_buy_price = max(0.01, min(0.98, target_buy_price))
            target_sell_price = max(0.02, min(0.99, target_sell_price))

        # 1. Manage BUY Order (Protección Estricta: Máximo $4.50 USD / 1 posición abierta por vela)
        current_inventory_usd = self.sim_position * self.sim_avg_buy_price
        has_reached_max_risk = self.sim_position > 0 and (current_inventory_usd >= 4.5 or self.sim_position >= 5.0)

        # Dentro de la ventana de liquidación no se abren posiciones nuevas.
        # Sin esto el bot entraba en un bucle que sangraba: _salida_forzosa()
        # solo actúa con inventario, así que al quedar plano volvía a comprar
        # cerca del ask, y al ciclo siguiente la propia salida forzosa lo
        # vendía al bid. Comprar y vender el mismo lote con 10s de diferencia
        # regala el spread en cada vuelta (medido: -0.48 y -0.19 seguidos).
        restantes = self.segundos_restantes()
        en_ventana_de_cierre = restantes is not None and restantes < self.segundos_para_liquidar
        if en_ventana_de_cierre:
            if self.sim_open_buy_order:
                self.sim_open_buy_order = None
            if self.sim_position < 0.5:
                self.log("info", f"Ventana de cierre ({restantes:.0f}s): no se abren posiciones nuevas.")
        elif has_reached_max_risk:
            if self.sim_open_buy_order:
                self.log("info", f"Tope de riesgo alcanzado (${current_inventory_usd:.2f} USD). Bloqueando recompras adicionales en esta vela.")
                self.sim_open_buy_order = None
        elif not self.sim_open_buy_order and self.sim_position < 0.5:
            qty = self.current_order_size_usdc / target_buy_price
            self.sim_open_buy_order = {
                "price": target_buy_price,
                "quantity": qty
            }
            self.log("info", f"Placing Limit BUY: {qty:.2f} contracts @ ${target_buy_price:.2f}")

        elif self.sim_open_buy_order:
            existing_price = self.sim_open_buy_order["price"]
            if abs(existing_price - target_buy_price) > self.regrid_tolerance:
                self.sim_open_buy_order = None

        # 2. Manage SELL Order
        #
        # Aquí la venta busca margen (coste + 1.5c). La salida en pérdida NO
        # vive en esta rama: la decide _salida_forzosa() antes de los gates,
        # y cuando se dispara este método ni siquiera llega a ejecutarse.
        if self.sim_position >= 0.5:
            sell_price_threshold = max(target_sell_price, round(self.sim_avg_buy_price + 0.015, 3))

            if not self.sim_open_sell_order:
                qty = self.sim_position
                self.sim_open_sell_order = {
                    "price": sell_price_threshold,
                    "quantity": qty
                }
                self.log("info", f"Placing Limit SELL (Inventory Skew): {qty:.2f} contracts @ ${sell_price_threshold:.2f} (Avg Cost: ${self.sim_avg_buy_price:.2f})")
            elif self.sim_open_sell_order:
                existing_price = self.sim_open_sell_order["price"]
                if abs(existing_price - sell_price_threshold) > self.regrid_tolerance:
                    self.sim_open_sell_order = None

    async def _run_live_strategy(self, best_bid: float, best_ask: float, mid_price: float):
        """
        Implementation framework for live trading.
        Demonstrates actual logic using Polymarket SDK.

        NOTA: Este bloque sigue siendo un ESQUELETO (el envio real de ordenes
        esta comentado). Auto-roll de ventana ya funciona incluso en este
        modo, pero no coloca ordenes reales todavia.
        """
        # Calculate target prices
        if self.strategy == "maker":
            if not self._last_signal or self._last_signal.maker_target_bid is None:
                self.log("info", "Maker bot status is PAUSED or NO_BUCKET. No live orders placed.")
                return
            buy_price = self._last_signal.maker_target_bid
            sell_price = self._last_signal.maker_target_ask
        else:
            spread_val = mid_price * (self.spread_pct / 100.0)
            buy_price = round(mid_price - (spread_val / 2.0), 2)
            sell_price = round(mid_price + (spread_val / 2.0), 2)

            # Clamp to Polymarket constraints
            buy_price = max(0.01, min(0.98, buy_price))
            sell_price = max(0.02, min(0.99, sell_price))

        self.log("info", f"[LIVE SKELETON] Mid price: ${mid_price:.2f}. Targets -> Buy: ${buy_price:.2f}, Sell: ${sell_price:.2f}")

        # El bloque de envio real de ordenes sigue comentado a proposito.
        """
        # 1. Fetch current open orders from CLOB
        open_orders = self.clob_client.get_open_orders()

        # 2. Cancel orders if they are too far from target prices
        for order in open_orders:
            if order.token_id == self.token_id:
                order_price = float(order.price)
                if order.side == BUY and abs(order_price - buy_price) > 0.02:
                    self.log("info", f"Cancelling live BUY order ID {order.id}")
                    self.clob_client.cancel_order(order.id)
                elif order.side == SELL and abs(order_price - sell_price) > 0.02:
                    self.log("info", f"Cancelling live SELL order ID {order.id}")
                    self.clob_client.cancel_order(order.id)

        # 3. Place new limit orders
        # Note: Must ensure you have token allowance approved for the exchange contract.

        # Place BUY order
        # El dimensionado por Kelly también aplica en vivo, no solo en simulación.
        buy_qty = self.current_order_size_usdc / buy_price
        self.log("info", f"Placing Live Limit BUY: {buy_qty:.2f} contracts @ ${buy_price:.2f}")
        try:
            buy_order = self.clob_client.create_order(
                token_id=self.token_id,
                price=buy_price,
                side=BUY,
                amount=buy_qty,
                order_type="GTC"
            )
            self.log("buy", f"Live BUY order placed. ID: {buy_order.get('orderID')}")
        except Exception as e:
            self.log("error", f"Failed to place live BUY: {str(e)}")

        # Place SELL order (if we hold position tokens on-chain)
        # Fetching balance of self.token_id on ERC1155 contract:
        # token_balance = self.clob_client.get_token_balance(self.token_id)
        if token_balance > 0.1:
            self.log("info", f"Placing Live Limit SELL: {token_balance} contracts @ ${sell_price:.2f}")
            try:
                sell_order = self.clob_client.create_order(
                    token_id=self.token_id,
                    price=sell_price,
                    side=SELL,
                    amount=token_balance,
                    order_type="GTC"
                )
                self.log("sell", f"Live SELL order placed. ID: {sell_order.get('orderID')}")
            except Exception as e:
                self.log("error", f"Failed to place live SELL: {str(e)}")
        """

    def get_status(self) -> Dict:
        """Returns the current state of the bot for UI updates."""
        return {
            "is_running": self.is_running,
            "mode": self.mode,
            "strategy": self.strategy,
            "order_size": self.current_order_size_usdc,  # tamaño efectivo tras Kelly
            "order_size_base": self.base_order_size_usdc,
            "pending_settlements": len(self._pending_settlements),
            "spread": self.spread_pct,
            "quote_delta": self.quote_delta,
            "regrid_tolerance": self.regrid_tolerance,
            "stop_loss_pct": self.stop_loss_pct,
            "segundos_para_liquidar": self.segundos_para_liquidar,
            "segundos_restantes": self.segundos_restantes(),
            "poll_interval_s": self.poll_interval_s,
            # --- Maker de pares ---
            "margen_minimo_par": self.margen_minimo_par,
            "par_pos_up": self.par_pos_up,
            "par_pos_down": self.par_pos_down,
            "par_emparejado": min(self.par_pos_up, self.par_pos_down),
            "par_coste_total": self.par_coste_up + self.par_coste_down,
            "par_orden_up": self.par_orden_up,
            "par_orden_down": self.par_orden_down,
            "par_completos": self.par_completos,
            "par_patas_sueltas": self.par_patas_sueltas,
            "usar_flujo_real": self.usar_flujo_real,
            "condition_id": self.condition_id,
            "token_id": self.token_id,
            "market_title": self.market_title,
            "outcome_name": self.outcome_name,
            "asset": self.asset,
            "auto_roll": self.auto_roll,
            # Balance/stats
            "usdc_balance": self.sim_balance_usdc,
            "position": self.sim_position,
            "avg_buy_price": self.sim_avg_buy_price,
            "realized_pnl": self.realized_pnl,
            "total_trades": self.total_sim_trades,
            # Open orders info
            "open_buy_order": self.sim_open_buy_order,
            "open_sell_order": self.sim_open_sell_order,
            # Puente de análisis (Node core)
            "analysis_signal": (self._last_signal.__dict__ if self._last_signal else None),
        }