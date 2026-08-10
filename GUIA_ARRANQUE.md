# 🚀 Guía de Arranque — pmbtc-quant

## Requisitos Previos

Asegúrate de tener instalado en tu máquina:

| Herramienta | Versión mínima | Verificar con |
|---|---|---|
| Node.js | 22+ | `node --version` |
| Python | 3.10+ | `python --version` |
| pip | cualquiera | `pip --version` |

---

## 📦 Instalación (Solo la primera vez)

### 1. Dependencias de Node.js
```bash
cd C:\Users\Invitadow\pmbtc-quant
npm install
```

### 2. Entorno virtual de Python y dependencias
```bash
cd C:\Users\Invitadow\pmbtc-quant\polymarket_bot
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

### 3. Configurar variables de entorno (solo para modo Live)
Edita el archivo `polymarket_bot\.env` y rellena:
```env
POLYMARKET_PRIVATE_KEY=tu_clave_privada_polygon_aqui
POLYMARKET_FUNDER_ADDRESS=tu_wallet_address_aqui
```
> [!NOTE]
> Para solo **Dry Run** (simulación), puedes dejar los valores de ejemplo. Solo necesitas las claves si vas a operar con dinero real.

---

## 🟢 Arranque Normal del Sistema

**La forma más rápida:** Haz doble clic en el archivo:
```
C:\Users\Invitadow\pmbtc-quant\start_all.bat
```

Esto abrirá **3 consolas en paralelo**:

| Consola | Proceso | Puerto |
|---|---|---|
| `PMBTC-Quant Collect` | Ingesta de datos (Chainlink + Binance → SQLite) | — |
| `PMBTC-Quant Server` | Dashboard + API del Maker Bot (Node.js) | `8787` |
| `PMBTC-Quant Python Bot` | Bot ejecutor de órdenes (FastAPI + Python) | `8000` |

> [!IMPORTANT]
> El orden importa: `collect.js` debe estar corriendo antes de que el sistema tenga datos para analizar. Verifica que en su consola aparezca `[feed] conectado`.

---

## ⏳ Esperar la Primera Vela

Cuando arranques `collect.js`, puede aparecer este mensaje:

```
bucket actual lleva Xs, espero el siguiente para tener ref limpio
```

Esto es **normal**. Significa que hay una vela de 15 minutos ya en curso y el colector espera al inicio de la siguiente para capturar el precio de referencia limpio. El tiempo de espera máximo es **15 minutos**.

Cuando la nueva vela inicie, verás:
```
nueva vela iniciada | ref: XXXXX.XX
```

---

## 🤖 Encender el Maker Bot (Estrategia principal)

Una vez que el servidor Node (`http://localhost:8787`) muestre datos activos, enciende el bot de Python con la estrategia Maker usando cualquiera de estos métodos:

### Opción A — Desde el Dashboard Python
Abre en tu navegador: **http://127.0.0.1:8000**

Configura:
- **Mode:** `dry_run` (simulación) o `live`
- **Strategy:** `maker` ← importante
- **Auto Roll:** `true` (sigue la ventana activa de BTC)
- **Use Analysis Signal:** `true` (conecta con el servidor Node)

### Opción B — Desde la línea de comandos
```bash
python -c "
import urllib.request, json
req = urllib.request.Request(
    'http://127.0.0.1:8000/api/bot/start',
    data=json.dumps({
        'mode': 'dry_run',
        'strategy': 'maker',
        'auto_roll': True,
        'use_analysis_signal': True,
        'analysis_base_url': 'http://localhost:8787'
    }).encode('utf-8'),
    headers={'Content-Type': 'application/json'}
)
print(urllib.request.urlopen(req).read().decode('utf-8'))
"
```

---

## 🔍 Verificar que Todo Funciona

### Señal del Node (Engine principal)
Abre en el navegador: **http://localhost:8787/api/summary**

Busca en el JSON:
```json
{
  "forecast": {
    "status": "ACTIVE",
    "makerPlay": {
      "status": "ACTIVE",
      "targetBid": 0.48,
      "targetAsk": 0.52
    }
  }
}
```

### Estado del Bot Python
Abre en el navegador: **http://127.0.0.1:8000/api/bot/status**

Busca:
```json
{
  "is_running": true,
  "strategy": "maker",
  "analysis_signal": {
    "ok": true,
    "maker_target_bid": 0.48,
    "maker_target_ask": 0.52
  }
}
```

---

## 🛑 Detener el Bot

### Solo el bot Python
```bash
python -c "import urllib.request; urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8000/api/bot/stop', method='POST'))"
```

### Todo el sistema
Cierra las 3 consolas abiertas por `start_all.bat`.

---

## ⚠️ Estados del Motor y su Significado

| Estado | Causa | Acción |
|---|---|---|
| `NO_BUCKET` | `collect.js` no tiene datos aún | Esperar a la siguiente vela |
| `WAITING_TICKS` | Primera vela en curso, sin ticks aún | Esperar 15–30 segundos |
| `PAUSED` | Quedan <30s para el cierre o alta volatilidad | Automático, el bot espera |
| `ACTIVE` | Sistema operando normalmente | ✅ Todo bien |
| `DISABLED` | Bot desactivado manualmente | Reactivar desde `/api/maker/toggle` |

---

## 📂 Estructura Clave del Proyecto

```
pmbtc-quant/
├── start_all.bat              ← Arranque rápido de todo
├── collect.js                 ← Ingesta de datos (siempre debe correr)
├── server.js                  ← Dashboard + API Node (puerto 8787)
├── src/
│   ├── maker_bot.js           ← Lógica del Maker Bot (GBM + ML + Kelly)
│   ├── strategy.js            ← Regla de decisión (basis + GBM)
│   ├── risk_engine.js         ← Kelly fraccionado y régimen de riesgo
│   └── ml_model.js            ← Modelo de regresión logística
└── polymarket_bot/
    ├── backend/
    │   ├── main.py            ← API FastAPI (puerto 8000)
    │   ├── bot.py             ← Bot ejecutor (obedece al Node)
    │   └── analysis_client.py ← Puente Node → Python
    └── .env                   ← Claves privadas (no compartir)
```
