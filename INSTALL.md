# D-Bridge — Installation

Everything runs on **your own computer**. Your Deriv login never leaves your
machine and is never stored on anyone else's server.

## What you need

- Windows 10 or 11
- MetaTrader 5, already able to log into your Deriv account
- A Deriv account
- Python 3.10 or newer — [python.org/downloads](https://www.python.org/downloads/)

> While installing Python, tick **"Add Python to PATH"** on the first screen.
> Without it, the launcher cannot find Python.

## Step 1 — Start the bridge

Double-click **`START-D-BRIDGE.bat`**.

The first run installs its own components (needs internet, takes a minute or
two). After that it starts immediately.

A black window opens and prints a line like:

```
[TOKEN] 8Kd2mQx7...
```

**Keep this window open while you trade.** Closing it stops the bridge.

## Step 2 — Connect your Deriv account

A browser tab opens automatically. If it does not, open
[`http://127.0.0.1:8765/token`](http://127.0.0.1:8765/token) yourself.

Paste a Deriv Personal Access Token:

1. Go to [app.deriv.com/account/api-token](https://app.deriv.com/account/api-token)
2. Create a token and tick the **trade** scope
3. Copy it and paste it into the page
4. Click **CONNECT**

You should land on a page showing your Deriv accounts.

## Step 3 — Allow MetaTrader to reach the bridge

In MetaTrader 5:

1. **Tools → Options → Expert Advisors**
2. Tick **"Allow WebRequest for listed URL"**
3. Add exactly: `http://127.0.0.1:8765`
4. Click OK

Do this once. Without it, the panel cannot place any trade.

## Step 4 — Install the three MT5 files

`WebRequest` is forbidden inside indicators, so the piece that does the network
work must be an Expert Advisor. That is why there are three files.

1. In MetaTrader: **File → Open Data Folder**
2. Copy the files from the `Binary` folder in this package:

   | From | To |
   |---|---|
   | `Binary/D_Bridge_Connector.mq5` | `MQL5\Experts\Binary\` |
   | `Binary/D_Bridge_Panel.mq5` | `MQL5\Indicators\Binary\` |
   | `Binary/D_Bridge.mqh` | `MQL5\Include\Binary\` |

3. Press **F4** to open MetaEditor
4. Open `D_Bridge_Connector.mq5`, press **F7** to compile
5. Open `D_Bridge_Panel.mq5`, press **F7** to compile
6. Go back to MetaTrader

## Step 5 — Start the connector

The connector is the part that actually places trades. It must be running.

1. In the Navigator, find **Expert Advisors → Binary → D_Bridge_Connector**
2. Drag it onto **any one chart** — the symbol does not matter
3. In the settings:
   - `ApiBaseUrl` → `http://127.0.0.1:8765`
   - `ApiToken` → paste the `[TOKEN]` from Step 1
4. Click OK and allow Algo Trading
5. The Experts journal shows **"D-Bridge connector running"**

Leave it attached. If you remove it, the panel cannot trade.

## Step 6 — Attach the panel

1. In the Navigator, find **Indicators → Binary → D_Bridge_Panel**
2. Drag it onto a **volatility, boom or crash** chart
3. The panel shows **"Connected to D-Bridge"**

No settings are needed on the panel — it reaches the bridge through the
connector, not the network.

Because the panel is an indicator, you can put it on the same chart as your own
Expert Advisor.

Use a **volatility, boom or crash** chart. Deriv's Options product does not
offer plain forex pairs, so `EURUSD` will be rejected as unavailable.

## Using it

| Control | Action |
|---|---|
| **Stake** | Click to cycle 1 / 2 / 5 / 10 / 25 / 50 / 100 |
| **Expiry** | Click to cycle 1m → 60m |
| **CALL** | Rise — wins if price ends above entry |
| **PUT** | Fall — wins if price ends below entry |

Trades appear in your **Deriv account**, not in MetaTrader's Trade tab.
MetaTrader draws the chart; Deriv executes the contract.

## Everyday use

1. Double-click `START-D-BRIDGE.bat`
2. Open `/token` in a browser and paste your Deriv token
3. Copy the new `[TOKEN]` into the panel

The bridge token changes each time you start the program. If trades suddenly
return **HTTP 403**, the token in the panel is stale — copy the current one.

## Common problems

**"D-Bridge not reachable"**
The black window is closed, or `http://127.0.0.1:8765` is missing from the
WebRequest list in Step 3.

**"Python was not found"**
Reinstall Python and tick *Add Python to PATH*.

**"HTTP 401: log in to Deriv"**
Your Deriv session expired. Repeat Step 2.

**"asset is not available"**
That symbol is not offered on Options, or the market is closed. Use a
volatility index.

**A trade is open but shows nothing in MetaTrader**
Expected. Binary contracts do not appear in MT5's Trade tab. Check the Deriv
website or the panel's status line.

## Understanding the risk

Binary options can lose the entire stake on a single contract. Test with the
smallest stake on a demo account first. Nothing in this software can undo a
contract that has already been placed.
