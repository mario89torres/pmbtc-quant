"""
market_resolver.py

Versión importable (sin CLI) de la lógica que calcula el mercado
Up/Down de 15 minutos activo en Polymarket y devuelve sus token_ids.

Se usa desde bot.py para que el bot "ruede" solo de ventana en ventana
sin intervención manual.
"""

import json
import time
from datetime import datetime, timezone
from typing import Optional

import httpx

GAMMA_URL = "https://gamma-api.polymarket.com"
WINDOW_SECONDS = 15 * 60


def current_window_epoch() -> int:
    now = int(time.time())
    return now - (now % WINDOW_SECONDS)


def build_slug(asset: str, window_epoch: int) -> str:
    return f"{asset}-updown-15m-{window_epoch}"


async def fetch_event_async(client: httpx.AsyncClient, slug: str) -> Optional[dict]:
    url = f"{GAMMA_URL}/events/slug/{slug}"
    try:
        resp = await client.get(url, timeout=10)
        if resp.status_code != 200:
            return None
        return resp.json()
    except httpx.HTTPError:
        return None


def extract_market_info(event: dict) -> dict:
    market = event["markets"][0]
    outcomes = json.loads(market["outcomes"])
    token_ids = json.loads(market["clobTokenIds"])
    outcome_to_token = dict(zip(outcomes, token_ids))

    end_date = datetime.fromisoformat(market["endDate"].replace("Z", "+00:00"))
    seconds_left = (end_date - datetime.now(timezone.utc)).total_seconds()

    return {
        "market_title": market["question"],
        "condition_id": market["conditionId"],
        "token_id_up": outcome_to_token.get("Up"),
        "token_id_down": outcome_to_token.get("Down"),
        "accepting_orders": market.get("acceptingOrders"),
        "seconds_left": round(seconds_left, 1),
        "slug": event["slug"],
        "window_epoch": current_window_epoch(),
    }


async def fetch_resolution_async(client: httpx.AsyncClient, slug: str) -> Optional[str]:
    """
    Resultado real de una ventana ya cerrada: "Up", "Down", o None si todavía
    no ha resuelto (o si gamma ya dejó de servir el slug).

    Dos avisos que condicionan cómo hay que llamar a esto:

    1. Justo tras el cierre, `outcomePrices` sigue siendo el precio de mercado
       (0.46, 0.58...), no un settlement. Solo se acepta como resuelto si el
       precio es concluyente (>=0.99 o <=0.01). Tomar el valor intermedio como
       si fuera el resultado contamina la única fuente de verdad que hay.

    2. Gamma deja de servir los mercados viejos por slug pasadas unas horas.
       Si no se pregunta a tiempo, el resultado se pierde para siempre: por eso
       el llamador reintenta durante un rato y no lo deja para más tarde.
    """
    event = await fetch_event_async(client, slug)
    if event is None:
        return None
    try:
        market = event["markets"][0]
        outcomes = json.loads(market["outcomes"])
        prices = [float(p) for p in json.loads(market["outcomePrices"])]
    except (KeyError, IndexError, ValueError, TypeError):
        return None

    for outcome, price in zip(outcomes, prices):
        if price >= 0.99:
            return outcome
        if price <= 0.01:
            return "Down" if outcome == "Up" else "Up"
    return None


async def get_current_market_async(client: httpx.AsyncClient, asset: str = "btc") -> Optional[dict]:
    """
    Devuelve None si Polymarket aún no publicó el mercado para la ventana
    actual (puede tardar unos segundos justo al corte). El llamador debe
    reintentar en el siguiente ciclo del loop, no hay fallback silencioso
    a una ventana vieja aquí (a diferencia del script CLI) porque un bot
    de trading nunca debe operar sobre datos de una ventana ya cerrada.
    """
    window_epoch = current_window_epoch()
    slug = build_slug(asset, window_epoch)
    event = await fetch_event_async(client, slug)
    if event is None:
        return None
    return extract_market_info(event)
