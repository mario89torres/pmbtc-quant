import urllib.request
import json
import time

print("Esperando 8 segundos para que FastAPI cargue...")
time.sleep(8)

# Detener instancia previa (por si quedó corriendo con otra estrategia)
try:
    req_stop = urllib.request.Request("http://127.0.0.1:8000/api/bot/stop", method="POST")
    urllib.request.urlopen(req_stop, timeout=5)
    print("Instancia previa detenida.")
    time.sleep(1)
except Exception:
    pass  # No había nada corriendo, ok.

print("Activando estrategia MAKER...")
try:
    payload = json.dumps({
        "mode": "dry_run",
        "strategy": "maker",
        "auto_roll": True,
        "use_analysis_signal": True,
        "analysis_base_url": "http://127.0.0.1:8787"
    }).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:8000/api/bot/start",
        data=payload,
        headers={"Content-Type": "application/json"}
    )
    resp = urllib.request.urlopen(req, timeout=10)
    print("--> Bot Maker Activado:", resp.read().decode("utf-8"))
except Exception as e:
    print("--> No se pudo auto-activar:", e)
