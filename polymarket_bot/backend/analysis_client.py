"""
analysis_client.py

Cliente delgado hacia el servidor Node (server.js) del núcleo pmbtc-quant.
Consulta GET /api/summary y traduce la respuesta a una señal simple que
bot.py puede usar para:

  1. GATE   -> decidir si vale la pena cotizar en absoluto ahora mismo
  2. SIZE   -> escalar el tamaño de orden según el Kelly fraccionado
               que ya calcula src/risk_engine.js en el lado Node

No reimplementa el modelo (GBM + regresión logística + Kelly): sencillamente
lee lo que /api/summary ya expone, para que el modelo viva en un solo sitio
(el core Node) y el bot en Python no pueda desincronizarse de él.

IMPORTANTE — nombres de campo:
El shape exacto de /api/summary depende de tu server.js. Abajo se intentan
varias rutas/alias comunes (edge/ev/kelly en distintas formas anidadas).
Si tu servidor usa nombres distintos, ajusta las funciones _extract_* — son
las tres únicas piezas que dependen del schema real.
"""

import time
import logging
from dataclasses import dataclass
from typing import Optional, Dict, Any

import httpx

logger = logging.getLogger("analysis_client")


@dataclass
class AnalysisSignal:
    """Señal normalizada extraída de /api/summary (forecast.*)."""
    ok: bool                      # False si no se pudo leer/parsear
    forecast: Optional[str] = None        # "Up" / "Down" (forecast.side)
    p_ensemble: Optional[float] = None    # probabilidad ensemble del lado activo, 0-1 (derivado de pUp/pDown)
    edge_pct: Optional[float] = None      # forecast.edge (puntos porcentuales, ej. -0.5)
    ev: Optional[float] = None            # forecast.expectedValue
    kelly_fraction: Optional[float] = None  # forecast.kellyPct / 100 (ya clampado >=0 por el core)
    risk_regime: Optional[str] = None     # forecast.riskLevel: LOW / MEDIUM / HIGH
    seconds_left: Optional[float] = None  # forecast.tLeft
    can_trade: Optional[bool] = None      # forecast.canTrade -- el propio server.js ya decide esto
    outcome_side: Optional[str] = None    # alias de forecast (lado que recomienda operar)
    maker_status: Optional[str] = None    # status de AutonomousMakerBot
    maker_target_bid: Optional[float] = None # bid objetivo del AutonomousMakerBot
    maker_target_ask: Optional[float] = None # ask objetivo del AutonomousMakerBot
    maker_active_orders: Optional[list] = None # órdenes activas sugeridas por el bot
    raw: Optional[Dict[str, Any]] = None  # payload crudo, por si necesitas más campos

    @property
    def favorable(self) -> bool:
        """
        Regla de gating: se apoya directamente en forecast.canTrade, que ya
        es la decisión que calcula risk_engine.js del lado Node (combina
        edge mínimo, régimen de riesgo, y ventana de tiempo segura). Se
        añaden checks redundantes por seguridad si canTrade no viniera.
        """
        if not self.ok:
            return False
        if self.can_trade is not None:
            return bool(self.can_trade)
        # Fallback si canTrade no está presente en el payload:
        if self.risk_regime == "HIGH":
            return False
        if self.edge_pct is not None and self.edge_pct <= 0:
            return False
        if self.kelly_fraction is not None and self.kelly_fraction <= 0:
            return False
        return True


class AnalysisClient:
    def __init__(
        self,
        base_url: str = "http://localhost:8787",
        timeout_s: float = 5.0,
        cache_ttl_s: float = 2.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.cache_ttl_s = cache_ttl_s
        self._cached: Optional[AnalysisSignal] = None
        self._cached_at: float = 0.0

    async def get_signal(self, client: httpx.AsyncClient, force: bool = False) -> AnalysisSignal:
        """
        Devuelve la última señal de análisis, cacheada por cache_ttl_s
        segundos para no golpear el visor en cada iteración del loop
        de trading (que corre cada 5s de por sí).

        Se pide /api/signal, no /api/summary: el segundo recalcula por petición
        la calibración histórica y agregados sobre la tabla entera de ticks, y
        sus picos de latencia se pasaban del timeout de aquí. Eso marcaba la
        señal como caída y pausaba el bot sin que nada estuviera realmente roto.
        El payload de /api/signal trae el mismo bloque `forecast`, así que
        _parse() no cambia.
        """
        now = time.monotonic()
        if not force and self._cached is not None and (now - self._cached_at) < self.cache_ttl_s:
            return self._cached

        try:
            resp = await client.get(f"{self.base_url}/api/signal", timeout=self.timeout_s)
            resp.raise_for_status()
            payload = resp.json()
        except Exception as e:
            err_str = str(e).strip()
            err_desc = f"{type(e).__name__}: {err_str}" if err_str else type(e).__name__
            
            # Tolerancia / Grace Period de 5s: si hay un parpadeo de red o reinicio rápido,
            # mantenemos temporalmente la señal previa si era válida.
            if self._cached is not None and self._cached.ok and (now - self._cached_at) < 5.0:
                logger.warning(f"Fallo temporal leyendo /api/signal ({err_desc}). Mantenimiento temporal por tolerancia de red.")
                return self._cached

            logger.warning(f"No se pudo leer /api/signal ({err_desc}). Señal marcada como no disponible.")
            signal = AnalysisSignal(ok=False)
            self._cached = signal
            self._cached_at = now
            return signal

        signal = self._parse(payload)
        self._cached = signal
        self._cached_at = now
        return signal

    # ------------------------------------------------------------------
    # Parsing — esta es la parte que probablemente necesites ajustar a
    # los nombres de campo reales de tu server.js
    # ------------------------------------------------------------------
    def _parse(self, payload: Dict[str, Any]) -> AnalysisSignal:
        """
        Mapeo exacto al schema real de /api/summary (confirmado por curl):

            forecast.side          -> "Up" / "Down"
            forecast.pUp/pDown     -> probabilidades en porcentaje (0-100)
            forecast.edge          -> edge en puntos (ej. -0.5)
            forecast.expectedValue -> EV neto
            forecast.kellyPct      -> % de bankroll sugerido, ya clampado >=0
            forecast.rawKelly      -> Kelly sin clampar (puede ser negativo)
            forecast.riskLevel     -> "LOW" / "MEDIUM" / "HIGH"
            forecast.tLeft         -> segundos restantes de la vela
            forecast.canTrade      -> bool, decisión final ya tomada por el core
        """
        try:
            forecast_block = payload.get("forecast") or {}

            side = forecast_block.get("side")
            p_up = self._to_float(forecast_block.get("pUp"))
            p_down = self._to_float(forecast_block.get("pDown"))
            p_ensemble = None
            if side == "Up" and p_up is not None:
                p_ensemble = p_up / 100.0
            elif side == "Down" and p_down is not None:
                p_ensemble = p_down / 100.0

            edge_pct = self._to_float(forecast_block.get("edge"))
            ev = self._to_float(forecast_block.get("expectedValue"))
            kelly_pct = self._to_float(forecast_block.get("kellyPct"))
            kelly_fraction = (kelly_pct / 100.0) if kelly_pct is not None else None
            risk_regime = forecast_block.get("riskLevel")
            seconds_left = self._to_float(forecast_block.get("tLeft"))
            can_trade = forecast_block.get("canTrade")

            maker_play = forecast_block.get("makerPlay") or {}
            maker_status = maker_play.get("status")
            maker_target_bid = self._to_float(maker_play.get("targetBid"))
            maker_target_ask = self._to_float(maker_play.get("targetAsk"))
            maker_active_orders = maker_play.get("activeOrders", [])

            return AnalysisSignal(
                ok=True,
                forecast=side,
                p_ensemble=p_ensemble,
                edge_pct=edge_pct,
                ev=ev,
                kelly_fraction=kelly_fraction,
                risk_regime=risk_regime,
                seconds_left=seconds_left,
                can_trade=can_trade,
                outcome_side=side,
                maker_status=maker_status,
                maker_target_bid=maker_target_bid,
                maker_target_ask=maker_target_ask,
                maker_active_orders=maker_active_orders,
                raw=payload,
            )
        except Exception as e:
            logger.warning(f"Fallo parseando /api/summary ({e}). Revisa el mapeo en _parse().")
            return AnalysisSignal(ok=False, raw=payload)

    @staticmethod
    def _to_float(val) -> Optional[float]:
        if val is None:
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None
