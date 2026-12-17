# D-Bridge

Local/hosted bridge that places Deriv **Rise (CALL)** and **Fall (PUT)** contracts
from a MetaTrader 5 chart panel.

MT5 supplies the chart and the click. This service holds the Deriv session and
talks to Deriv's Options API. Deriv's response is the only source of truth for
entry, expiry and outcome — the chart is never consulted for a settlement.

## Two ways to run it

| | Who runs the Python side | Who holds the Deriv token |
|---|---|---|
| **Local (recommended)** | Each user, on their own PC | That user's own machine |
| **Hosted** | You run one instance | Your server's memory |

Each user running their own local instance is the safer default: no shared
credential, no server to maintain, and nothing to leak. See `INSTALL.md` for
the local setup that ends users follow.

## Components

| File | Role |
|---|---|
| `d_bridge.py` | FastAPI service: OAuth, balances, `/trade`, settlement, history |
| `Binary/D_Bridge_Connector.mq5` | **The connector.** Expert Advisor that performs all HTTP and places contracts |
| `Binary/D_Bridge_Panel.mq5` | Optional chart panel (indicator) — CALL / PUT buttons, stake, expiry |
| `Binary/D_Bridge.mqh` | Include library so your own EA or indicator can place trades |
| `START-D-BRIDGE.bat` | Windows launcher: builds its own environment on first run |
| `INSTALL.md` | End-user setup guide |
| `ws_probe.py` | Throwaway diagnostic for WebSocket closure codes |

## The MT5 side

MQL5 forbids `WebRequest` and sockets inside indicators (error 4014), so the
piece that talks to the network must be an Expert Advisor. That shapes the
install:

```
Binary/D_Bridge_Connector.mq5   ->  MQL5\Experts\Binary\    (does the work)
Binary/D_Bridge_Panel.mq5       ->  MQL5\Indicators\Binary\ (the buttons)
Binary/D_Bridge.mqh             ->  MQL5\Include\Binary\    (for your own EAs)
```

Attach **one** copy of the connector to any single chart and leave it running.
It carries `ApiBaseUrl` and `ApiToken`. Its chart is irrelevant — it only
relays.

Because the panel is an indicator, it does not occupy the one-EA-per-chart
slot, so it can sit on the same chart as your own strategy.

Request flow:

```
panel click  ->  dbridge_request.txt  ->  connector (WebRequest)  ->  D-Bridge
                                              |
panel display  <-  dbridge_status.txt  <-  answer
```

### Driving it from your own strategy

```cpp
#include <Binary/D_Bridge.mqh>

int OnInit()  { DBridgeInit(); return INIT_SUCCEEDED; }
void OnTick() { if (signal) DBridgeTrade("CALL", 1.00, 5); }
void OnTimer() {
   DBridgePoll();
   if (DBridgeHasNewResult())
      Print("Settled: ", DBridgeLastMessage());
}
```


## Run locally

```
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python d_bridge.py
```

The terminal prints a `[TOKEN]` line. Paste that into the panel's `ApiToken`
input. It is regenerated on every start and never written to disk.

Then, in MT5: **Tools → Options → Expert Advisors** → tick *Allow WebRequest for
listed URL* → add `http://127.0.0.1:8765`.

## Run on a host (Render free tier)

1. Push this repo to GitHub (`.gitignore` already excludes secrets and state).
2. Create a Render **Web Service** from the repo; `render.yaml` describes it.
3. Set environment variables:
   - `D_BRIDGE_PUBLIC_URL` — e.g. `https://d-bridge.onrender.com`
   - `D_BRIDGE_APP_ID` — your Deriv OAuth App ID
   - `D_BRIDGE_DATA_DIR` — optional mount path for history (free tier has no disk)
4. Register `https://<your-app>.onrender.com/oauth/callback` as a redirect URI
   in your Deriv app. **OAuth will fail until you do.**
5. Keep it awake by pinging `/status` (any uptime monitor, every 5 minutes).
   Free instances sleep after 15 minutes idle, which drops open WebSockets.

On a host, account endpoints require the same `X-D-Bridge-Token` header that
`/trade` uses. Locally they stay open for browser use.

## Trading safety

Three independent conditions must all hold before a contract can be placed:

1. `trading_enabled` in `d_bridge_config.json`, **or** `D_BRIDGE_TRADING_ENABLED=1`
2. `D_BRIDGE_TRADING=1`
3. `POST /trade/authorize` with `confirm: true` for the current session

Every `POST /trade` also needs `confirm: true` and a unique `request_id`;
replaying a `request_id` returns the stored result instead of placing a second
contract.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/connect` | Begin Deriv OAuth (PKCE) |
| GET | `/status` | Connection and session state |
| GET | `/accounts` | Deriv Options accounts |
| POST | `/account-selection` | Choose demo or real |
| GET | `/balances` | Live balances |
| GET/POST | `/mt5/account` | MT5 account report in/out |
| POST | `/trade` | Place a CALL or PUT |
| POST | `/trade/authorize` | Arm trading for this session |
| GET | `/trade/open` | Unsettled contracts |
| GET | `/trade/history` | Settled contracts |

Interactive docs at `/docs`.
