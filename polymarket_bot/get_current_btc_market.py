"""
get_current_btc_market.py

Calcula el slug del mercado "BTC Up or Down 15m" que está activo AHORA MISMO
en Polymarket, consulta la API de Gamma, y devuelve los datos necesarios
para configurar polymarket_bot/backend/bot.py:

    - token_id (Up)
    - token_id (Down)
    - market_title
    - condition_id
    - segundos restantes hasta que cierre la ventana

Uso:
    python get_current_btc_market.py
    python get_current_btc_market.py --asset eth   # también sirve para ETH, SOL, XRP, etc.
    python get_current_btc_market.py --watch        # reconsulta automáticamente cada vez que cambia la ventana

No requiere autenticación (API pública de solo lectura).
"""

import argparse
import json
import time
from datetime import datetime, timezone

import httpx

GAMMA_URL = "https://gamma-api.polymarket.com"
WINDOW_SECONDS = 15 * 60  # 900s, ventana de 15 minutos


def current_window_epoch() -> int:
    """
    Redondea el epoch UTC actual hacia abajo al múltiplo de 900s más cercano.
    Esto reproduce el timestamp que Polymarket usa en el slug del mercado
    (confirmado empíricamente: slug btc-updown-15m-1786130100 ==
     eventStartTime 2026-08-07T19:15:00Z).
    """
    now = int(time.time())
    return now - (now % WINDOW_SECONDS)


def build_slug(asset: str, window_epoch: int) -> str:
    return f"{asset}-updown-15m-{window_epoch}"


def fetch_event(slug: str) -> dict | None:
    url = f"{GAMMA_URL}/events/slug/{slug}"
    try:
        resp = httpx.get(url, timeout=10)
        if resp.status_code != 200:
            return None
        return resp.json()
    except httpx.HTTPError:
        return None


def extract_market_info(event: dict) -> dict:
    market = event["markets"][0]
    outcomes = json.loads(market["outcomes"])          # ["Up", "Down"]
    token_ids = json.loads(market["clobTokenIds"])      # [id_up, id_down]

    outcome_to_token = dict(zip(outcomes, token_ids))

    end_date = datetime.fromisoformat(market["endDate"].replace("Z", "+00:00"))
    seconds_left = (end_date - datetime.now(timezone.utc)).total_seconds()

    return {
        "market_title": market["question"],
        "condition_id": market["conditionId"],
        "token_id_up": outcome_to_token.get("Up"),
        "token_id_down": outcome_to_token.get("Down"),
        "best_bid": market.get("bestBid"),
        "best_ask": market.get("bestAsk"),
        "accepting_orders": market.get("acceptingOrders"),
        "seconds_left": round(seconds_left, 1),
        "slug": event["slug"],
    }


def get_current_market(asset: str = "btc", retry_previous_on_miss: bool = True) -> dict:
    """
    Intenta con la ventana actual. Si Polymarket aún no publicó el mercado
    (puede tardar unos segundos tras el corte de ventana), reintenta con la
    ventana anterior como respaldo informativo.
    """
    window_epoch = current_window_epoch()
    slug = build_slug(asset, window_epoch)
    event = fetch_event(slug)

    if event is None and retry_previous_on_miss:
        prev_slug = build_slug(asset, window_epoch - WINDOW_SECONDS)
        event = fetch_event(prev_slug)
        if event is not None:
            info = extract_market_info(event)
            info["warning"] = "No se encontró la ventana actual; se devolvió la ANTERIOR (probablemente ya cerrada)."
            return info

    if event is None:
        raise RuntimeError(f"No se pudo obtener el mercado para slug={slug}")

    return extract_market_info(event)


def main():
    parser = argparse.ArgumentParser(description="Obtiene el mercado Up/Down de 15m activo en Polymarket")
    parser.add_argument("--asset", default="btc", help="btc, eth, sol, xrp, etc.")
    parser.add_argument("--watch", action="store_true", help="Reconsulta cada 10s y refresca cuando cambia la ventana")
    args = parser.parse_args()

    if not args.watch:
        info = get_current_market(args.asset)
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return

    last_slug = None
    while True:
        try:
            info = get_current_market(args.asset)
            if info["slug"] != last_slug:
                print(f"\n=== Nueva ventana: {info['slug']} ===")
                print(json.dumps(info, indent=2, ensure_ascii=False))
                last_slug = info["slug"]
        except Exception as e:
            print(f"[error] {e}")
        time.sleep(10)


if __name__ == "__main__":
    main()
