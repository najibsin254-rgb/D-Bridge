import asyncio
import base64
import hashlib
import html
import json
import math
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field
from websockets.exceptions import ConnectionClosed

VERSION = "0.16"
# Hosting is env-driven so the same file runs locally and on a PaaS.
HOST = os.environ.get("D_BRIDGE_HOST", "localhost")
PORT = int(os.environ.get("PORT", "8765"))
PUBLIC_BASE_URL = os.environ.get("D_BRIDGE_PUBLIC_URL", "").strip().rstrip("/")
if PUBLIC_BASE_URL:
    BASE_URL = PUBLIC_BASE_URL
    REDIRECT_URI = f"{PUBLIC_BASE_URL}/oauth/callback"
else:
    BASE_URL = f"http://{HOST}:{PORT}"
    REDIRECT_URI = f"http://localhost:{PORT}/oauth/callback"
USER_AGENT = f"D-Bridge/{VERSION} (local desktop client)"

AUTH_URL = "https://auth.deriv.com/oauth2/auth"
TOKEN_URL = "https://auth.deriv.com/oauth2/token"
API_BASE = "https://api.derivws.com"
ACCOUNTS_ENDPOINT = f"{API_BASE}/trading/v1/options/accounts"
OTP_ENDPOINT = f"{ACCOUNTS_ENDPOINT}/{{account_id}}/otp"
RECONNECT_DELAY = 5
BALANCE_REQ_ID = 1200
API_PING_REQ_ID = 1201
API_PING_INTERVAL = 30
MT5_REPORT_STALE_SECONDS = 15

# --- Trading configuration -------------------------------------------------
# Trading is OFF by default. It can only be enabled by writing "trading_enabled":
# true into d_bridge_config.json AND setting the D_BRIDGE_TRADING=1 environment
# variable. Both conditions must be met; this prevents accidental activation.
TRADING_CONFIG_KEY = "trading_enabled"
TRADING_ENV_VAR = "D_BRIDGE_TRADING"
# On a host there is no config file, so the "config" half of the gate can also
# come from this variable. The two-factor rule is preserved: this value AND
# D_BRIDGE_TRADING must both be set.
TRADING_CONFIG_ENV_VAR = "D_BRIDGE_TRADING_ENABLED"
DEFAULT_MAX_STAKE = 1000.0
DEFAULT_DURATION_MINUTES = 1

APP_DIR = Path(__file__).resolve().parent
# A hosted instance has no writable code directory, so allow a data directory
# (e.g. a mounted disk) to hold the config and trade history instead.
DATA_DIR = Path(os.environ.get("D_BRIDGE_DATA_DIR", "") or APP_DIR)
CONFIG_FILE = DATA_DIR / "d_bridge_config.json"
HISTORY_FILE = DATA_DIR / "d_bridge_trade_history.json"

app_id = ""
access_token = None
token_expires_at = None
accounts_cache = []
auth_state = {
    "pending_state": None,
    "code_verifier": None,
    "created_at": None,
}
last_error = None
last_login_utc = None

balance_lock = threading.Lock()
balance_stop_event = threading.Event()
balance_thread = None
balances_cache = {
    account_type: {
        "account_type": account_type,
        "balance": None,
        "currency": None,
        "connection_status": "not_connected",
        "last_update_utc": None,
        "last_error": None,
    }
    for account_type in ("demo", "real")
}

mt5_account_lock = threading.Lock()
mt5_account_terminal_connected = False
mt5_account_data = None
mt5_account_last_update_utc = None
mt5_account_last_received_monotonic = None
account_selection_lock = threading.Lock()
selected_account_id = None
selected_account_type = None
selected_account_display = None

# --- Trading state ---------------------------------------------------------
trading_enabled = False          # hard-gated by check_trading_enabled()
trading_authorized = False       # explicit per-session user authorization
trading_lock = threading.Lock()
active_symbols_cache = {}        # symbol -> validated instrument record
contract_specs_cache = {}        # (symbol, contract_type) -> validated spec
proposal_cache = {}              # proposal_id -> proposal record
open_contracts = {}              # contract_id -> open contract record
trade_history = []               # list of settled trade records
trade_history_lock = threading.Lock()
last_trade_error = None
last_trade_request_id = None
last_purchase_id = None

# --- Trading execution -----------------------------------------------------
# Only fixed-duration binary contracts are supported. CALL is "Rise" and PUT
# is "Fall" in Deriv's vocabulary; nothing else is accepted.
ALLOWED_CONTRACT_TYPES = {"CALL": "Rise", "PUT": "Fall"}
SYMBOLS_REQ_ID = 1300
PROPOSAL_REQ_ID = 1301
BUY_REQ_ID = 1302
CONTRACT_REQ_ID = 1303
SYMBOL_TIMEOUT = 20
PROPOSAL_TIMEOUT = 20
BUY_TIMEOUT = 25
CONTRACT_POLL_INTERVAL = 5
TRADE_API_HEADER = "X-D-Bridge-Token"
# A Deriv Personal Access Token is long-lived, so a pasted-token session is
# treated as valid for a working day before the operator must paste it again.
PAT_SESSION_SECONDS = 8 * 60 * 60

# A retried POST /trade must never place a second real contract, so every
# accepted request is memoised by its request_id and replayed on repeat.
seen_trade_requests = {}
seen_trade_requests_lock = threading.Lock()

open_contracts_lock = threading.Lock()
underlying_symbols = {}          # normalised name -> Deriv symbol code
underlying_symbols_lock = threading.Lock()

trading_loop = None              # asyncio loop for trading I/O, own thread
trade_api_token = None           # generated at startup; guards state-changing calls


class MT5AccountReport(BaseModel):
    terminal_connected: bool
    login: int | None = Field(default=None, ge=0)
    server: str | None = Field(default=None, max_length=128)
    company: str | None = Field(default=None, max_length=128)
    name: str | None = Field(default=None, max_length=128)
    currency: str | None = Field(default=None, max_length=20)
    balance: float | None = None
    equity: float | None = None
    profit: float | None = None
    margin: float | None = None
    free_margin: float | None = None
    margin_level: float | None = None
    leverage: int | None = Field(default=None, ge=0)


class AccountSelectionRequest(BaseModel):
    account_type: Literal["demo", "real"]
    confirm: bool = False


class TradeRequest(BaseModel):
    """A validated trade instruction received from MT5.

    ``symbol`` accepts either an MT5 chart name ("Volatility 75 Index") or a
    Deriv code ("R_75"); it is resolved against Deriv's own symbol list.
    """
    symbol: str = Field(..., min_length=1, max_length=64)
    contract_type: str = Field(..., min_length=1, max_length=16)
    stake: float = Field(..., gt=0, le=100000.0)
    duration: int = Field(..., ge=1, le=43200)  # 1 .. 30 days
    duration_unit: Literal["t", "s", "m", "h", "d"] = "m"
    basis: Literal["stake", "payout"] = "stake"
    currency: str | None = Field(default=None, max_length=8)
    request_id: str | None = Field(default=None, max_length=128)
    confirm: bool = False


class TradeAuthorizationRequest(BaseModel):
    """Explicit per-session authorization to activate trading."""
    authorized: bool = True
    confirm: bool = False


class TradeResult(BaseModel):
    """Structured result returned to MT5."""
    accepted: bool
    request_id: str | None = None
    contract_id: str | None = None
    message: str = ""
    proposal_id: str | None = None
    payout: float | None = None
    profit: float | None = None
    status: str | None = None
    entry_time: str | None = None
    settlement_time: str | None = None
    instrument: str | None = None
    contract_type: str | None = None
    stake: float | None = None


def load_app_id():
    """Load the non-secret OAuth App ID, or ask for it once and save it locally."""
    global app_id

    env_app_id = os.environ.get("D_BRIDGE_APP_ID", "").strip()
    if env_app_id:
        app_id = env_app_id
        print("[CONFIG] OAuth App ID loaded from D_BRIDGE_APP_ID.")
        return

    if CONFIG_FILE.exists():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            saved_id = str(saved.get("app_id", "")).strip()
            if saved_id:
                app_id = saved_id
                print("[CONFIG] OAuth App ID loaded.")
                return
        except (OSError, json.JSONDecodeError):
            print("[CONFIG] Existing configuration could not be read.")

    try:
        while not app_id:
            app_id = input("Enter your D-Bridge Deriv App ID: ").strip()
            if not app_id:
                print("App ID cannot be blank.")
    except EOFError:
        raise RuntimeError(
            "No App ID available and stdin is not interactive. "
            "Set the D_BRIDGE_APP_ID environment variable."
        ) from None

    CONFIG_FILE.write_text(
        json.dumps({"app_id": app_id}, indent=2),
        encoding="utf-8",
    )
    print(f"[CONFIG] App ID saved in {CONFIG_FILE.name}.")


def make_pkce_pair():
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def exchange_code_for_token(code, verifier):
    form = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "client_id": app_id,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": REDIRECT_URI,
    }).encode("utf-8")

    request = urllib.request.Request(
        TOKEN_URL,
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Token exchange failed (HTTP {error.code}): {details}"
        ) from error
    except urllib.error.URLError as error:
        raise RuntimeError(
            f"Could not reach Deriv authentication: {error.reason}"
        ) from error

    token = payload.get("access_token")
    expires_in = payload.get("expires_in")
    if not token or not expires_in:
        raise RuntimeError(
            "Deriv's token response did not contain access_token and expires_in."
        )

    return token, int(expires_in)


def fetch_accounts(token):
    request = urllib.request.Request(
        ACCOUNTS_ENDPOINT,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="GET",
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Account lookup failed (HTTP {error.code}): {details}"
        ) from error
    except urllib.error.URLError as error:
        raise RuntimeError(
            f"Could not reach Deriv account service: {error.reason}"
        ) from error

    data = payload.get("data", payload)
    if isinstance(data, list):
        account_list = data
    elif isinstance(data, dict):
        account_list = data.get("accounts", data.get("items", []))
    else:
        account_list = []

    if not isinstance(account_list, list):
        account_list = []
    return account_list


def safe_account_view(account):
    """Return account details useful to the UI without exposing credentials."""
    if not isinstance(account, dict):
        return {"details": str(account)}

    return {
        "account_id": account.get("account_id") or account.get("id"),
        "account_type": account.get("account_type") or account.get("type"),
        "currency": account.get("currency"),
        "status": account.get("status"),
        "is_virtual": account.get("is_virtual"),
        "landing_company_name": account.get("landing_company_name"),
    }


def classify_options_account(account):
    """Return demo or real when the account record identifies its account type."""
    if not isinstance(account, dict):
        return None

    account_type = str(
        account.get("account_type") or account.get("type") or ""
    ).lower()
    if (
        "demo" in account_type
        or "virtual" in account_type
        or account.get("is_virtual") is True
    ):
        return "demo"
    if "real" in account_type or account.get("is_virtual") is False:
        return "real"
    return None


def select_balance_accounts(accounts):
    selected = {}
    for account in accounts:
        account_type = classify_options_account(account)
        account_id = None
        if isinstance(account, dict):
            account_id = account.get("account_id") or account.get("id")
        if account_type and account_id and account_type not in selected:
            selected[account_type] = str(account_id)
    return selected


def check_trading_enabled():
    """Trading requires BOTH a config flag and an explicit environment flag.

    This double gate prevents accidental activation: editing the JSON config
    alone is not enough, and neither is setting the environment variable.
    """
    global trading_enabled
    if trading_enabled:
        return True
    config_flag = False
    if CONFIG_FILE.exists():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            config_flag = bool(saved.get(TRADING_CONFIG_KEY, False))
        except (OSError, json.JSONDecodeError):
            config_flag = False

    # Hosted deployments have no config file; accept the same flag from env.
    if not config_flag:
        env_config = os.environ.get(TRADING_CONFIG_ENV_VAR, "").strip().lower()
        config_flag = env_config in ("1", "true", "yes", "on")
    env_flag = os.environ.get(TRADING_ENV_VAR, "").strip().lower() in (
        "1", "true", "yes", "on"
    )
    trading_enabled = bool(config_flag and env_flag)
    return trading_enabled


def authorize_trading():
    """Explicit per-session authorization to activate trading."""
    global trading_authorized
    if not check_trading_enabled():
        return False, "Trading is not enabled in configuration."
    trading_authorized = True
    return True, "Trading authorized for this session."


def trading_ready():
    """Trading is allowed only when the bridge is authenticated, the user has
    selected an account, and trading has been explicitly authorized."""
    if not check_trading_enabled():
        return False, "Trading is not enabled."
    if not trading_authorized:
        return False, "Trading has not been authorized for this session."
    if not access_token or not token_expires_at or time.time() >= token_expires_at:
        return False, "Not connected to Deriv."
    if not selected_account_id or not selected_account_type:
        return False, "No Deriv account selected."
    return True, "ok"


def load_trade_history():
    """Load persisted trade history from disk."""
    global trade_history
    if not HISTORY_FILE.exists():
        trade_history = []
        return
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            trade_history = data
        else:
            trade_history = []
    except (OSError, json.JSONDecodeError):
        trade_history = []


def save_trade_history():
    """Persist trade history to disk atomically."""
    try:
        tmp = HISTORY_FILE.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(trade_history, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(HISTORY_FILE)
    except OSError as error:
        print(f"[HISTORY] Could not save trade history: {error}")


def record_settled_trade(contract):
    """Record a completed contract in the trade history."""
    with trade_history_lock:
        trade_history.append(contract)
        save_trade_history()


def normalize_symbol_name(value):
    """Reduce a chart label or Deriv code to a comparable key.

    "Volatility 75 Index" and "Volatility 75 (1s) Index" must not collide, so
    punctuation, spaces and brackets are removed but digits and letters kept.
    """
    return "".join(
        character for character in str(value or "").upper()
        if character.isalnum()
    )


async def trade_recv_until(websocket, req_id, timeout, label):
    """Read messages until the one carrying req_id arrives, or time out."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"Deriv did not answer the {label} request in time.")
        raw_message = await asyncio.wait_for(websocket.recv(), timeout=remaining)
        message = json.loads(raw_message)
        if message.get("req_id") != req_id:
            continue
        if "error" in message:
            api_error = message["error"]
            detail = (
                api_error.get("message", "Deriv rejected the request.")
                if isinstance(api_error, dict)
                else "Deriv rejected the request."
            )
            raise RuntimeError(f"{label} rejected: {detail}")
        return message


async def trade_load_symbol_map(websocket):
    """Build a lookup from chart name or Deriv code to the Deriv code."""
    await websocket.send(json.dumps({
        "active_symbols": "full",
        "req_id": SYMBOLS_REQ_ID,
    }))
    message = await trade_recv_until(
        websocket, SYMBOLS_REQ_ID, SYMBOL_TIMEOUT, "symbol list"
    )

    mapping = {}
    for item in message.get("active_symbols", []):
        code = item.get("underlying_symbol") or ""
        if not code:
            continue
        for candidate in (
            item.get("underlying_symbol"),
            item.get("underlying_symbol_name"),
            item.get("display_name"),
        ):
            key = normalize_symbol_name(candidate)
            if key and key not in mapping:
                mapping[key] = code
    return mapping


def resolve_symbol(name, mapping):
    """Map an MT5 chart label or Deriv code onto a Deriv symbol code."""
    wanted = normalize_symbol_name(name)
    if not wanted:
        raise RuntimeError("No instrument was supplied.")
    if wanted in mapping:
        return mapping[wanted]

    # Deriv codes such as R_75 normalise to R75; accept the bare form too.
    for key, code in mapping.items():
        if normalize_symbol_name(code) == wanted:
            return code

    raise RuntimeError(
        f"Instrument '{name}' is not offered by this Deriv account."
    )


def trading_status():
    return {
        "trading_enabled": check_trading_enabled(),
        "trading_authorized": trading_authorized,
        "selected_account_type": selected_account_type,
        "selected_account_id": selected_account_id,
    }


def set_balance_status(account_type, status, error=None):
    with balance_lock:
        balances_cache[account_type]["connection_status"] = status
        balances_cache[account_type]["last_error"] = error


def fetch_account_websocket_url(token, account_id):
    request = urllib.request.Request(
        OTP_ENDPOINT.format(account_id=quote(account_id, safe="")),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"OTP request failed (HTTP {error.code}).") from error
    except urllib.error.URLError as error:
        raise RuntimeError(
            f"Could not reach Deriv account service: {error.reason}"
        ) from error

    data = payload.get("data", payload)
    websocket_url = data.get("url") if isinstance(data, dict) else None
    parsed_url = urlsplit(websocket_url or "")
    if (
        parsed_url.scheme != "wss"
        or parsed_url.hostname != "api.derivws.com"
        or not parsed_url.path.startswith("/trading/v1/options/ws/")
    ):
        raise RuntimeError("Deriv did not return a valid Options WebSocket URL.")
    return websocket_url


def update_balance(account_type, balance, currency):
    updated_at = datetime.now(timezone.utc).isoformat()
    with balance_lock:
        entry = balances_cache[account_type]
        entry["balance"] = balance
        entry["currency"] = currency
        entry["connection_status"] = "connected"
        entry["last_update_utc"] = updated_at
        entry["last_error"] = None
    print(f"[BALANCE][{account_type.upper()}] {balance} {currency} ({updated_at})")


def describe_websocket_close(error):
    received = getattr(error, "rcvd", None)
    sent = getattr(error, "sent", None)

    if received is None:
        received_details = "none (1006 abnormal closure)"
    else:
        received_details = f"(code={received.code}, reason={received.reason!r})"

    if sent is None:
        sent_details = "none"
    else:
        sent_details = f"(code={sent.code}, reason={sent.reason!r})"

    return f"received_close={received_details}; sent_close={sent_details}"


async def monitor_balance_account(
    account_type, account_id, token, expires_at, stop_event
):
    while not stop_event.is_set():
        if time.time() >= expires_at:
            set_balance_status(
                account_type,
                "auth_expired",
                "OAuth session expired; reconnect to Deriv.",
            )
            print(
                f"[BALANCE][{account_type.upper()}] "
                "OAuth session expired; reconnect required."
            )
            return

        connection_started_at = None
        try:
            set_balance_status(account_type, "connecting")
            websocket_url = await asyncio.to_thread(
                fetch_account_websocket_url, token, account_id
            )
            if stop_event.is_set():
                break

            async with websockets.connect(
                websocket_url,
                open_timeout=10,
                ping_interval=20,
                ping_timeout=20,
                close_timeout=10,
            ) as websocket:
                connection_started_at = time.monotonic()
                await websocket.send(json.dumps({
                    "balance": 1,
                    "subscribe": 1,
                    "req_id": BALANCE_REQ_ID,
                }))
                set_balance_status(account_type, "connected")
                print(
                    f"[BALANCE][{account_type.upper()}] Connected; "
                    "subscribed to balance updates."
                )
                last_api_ping_at = time.monotonic()

                while not stop_event.is_set():
                    if time.monotonic() - last_api_ping_at >= API_PING_INTERVAL:
                        await websocket.send(json.dumps({
                            "ping": 1,
                            "req_id": API_PING_REQ_ID,
                        }))
                        last_api_ping_at = time.monotonic()

                    try:
                        raw_message = await asyncio.wait_for(
                            websocket.recv(), timeout=1
                        )
                    except asyncio.TimeoutError:
                        continue

                    message = json.loads(raw_message)
                    if "error" in message:
                        api_error = message["error"]
                        error_message = (
                            api_error.get(
                                "message", "Deriv rejected the balance request."
                            )
                            if isinstance(api_error, dict)
                            else "Deriv rejected the balance request."
                        )
                        raise RuntimeError(error_message)

                    if message.get("msg_type") != "balance":
                        continue

                    balance_info = message.get("balance")
                    if isinstance(balance_info, dict) and "balance" in balance_info:
                        update_balance(
                            account_type,
                            balance_info["balance"],
                            balance_info.get("currency"),
                        )

        except asyncio.CancelledError:
            raise
        except ConnectionClosed as error:
            if stop_event.is_set():
                break

            connection_duration = (
                time.monotonic() - connection_started_at
                if connection_started_at is not None
                else None
            )
            duration_details = (
                f"{connection_duration:.1f}s"
                if connection_duration is not None
                else "connection not established"
            )
            safe_error = (
                f"WebSocket closed; {describe_websocket_close(error)}; "
                f"duration={duration_details}"
            )
            set_balance_status(account_type, "reconnecting", safe_error)
            print(f"[BALANCE][{account_type.upper()}] {safe_error}")
        except Exception as error:
            if stop_event.is_set():
                break
            safe_error = (
                str(error)
                if isinstance(error, RuntimeError)
                else f"{type(error).__name__}; check the connection and try again."
            )
            set_balance_status(account_type, "reconnecting", safe_error)
            print(
                f"[BALANCE][{account_type.upper()}] "
                f"Connection lost ({safe_error})."
            )

        if stop_event.is_set():
            break
        for _ in range(RECONNECT_DELAY * 4):
            if stop_event.is_set():
                break
            await asyncio.sleep(0.25)

    set_balance_status(account_type, "disconnected")


async def run_balance_monitors(selected_accounts, token, expires_at, stop_event):
    await asyncio.gather(*(
        monitor_balance_account(
            account_type, account_id, token, expires_at, stop_event
        )
        for account_type, account_id in selected_accounts.items()
    ))


def start_balance_monitor(token, accounts, expires_at):
    global balance_thread, balance_stop_event

    if balance_thread and balance_thread.is_alive():
        balance_stop_event.set()
        balance_thread.join(timeout=2)

    selected_accounts = select_balance_accounts(accounts)
    stop_event = threading.Event()
    balance_stop_event = stop_event
    with balance_lock:
        for account_type in ("demo", "real"):
            balances_cache[account_type].update({
                "balance": None,
                "currency": None,
                "connection_status": (
                    "connecting" if account_type in selected_accounts else "unavailable"
                ),
                "last_update_utc": None,
                "last_error": (
                    None if account_type in selected_accounts
                    else "No account of this type was returned by Deriv."
                ),
            })

    for account_type in ("demo", "real"):
        if account_type not in selected_accounts:
            print(
                f"[BALANCE][{account_type.upper()}] "
                "No account of this type was returned."
            )

    if not selected_accounts:
        print(
            "[BALANCE] No Demo or Real Options accounts are available to monitor."
        )
        return

    def monitor_thread_main():
        try:
            asyncio.run(run_balance_monitors(
                selected_accounts, token, expires_at, stop_event
            ))
        except Exception as error:
            print(f"[BALANCE][ERROR] Monitor stopped ({type(error).__name__}).")

    balance_thread = threading.Thread(
        target=monitor_thread_main,
        name="D-Bridge balance monitor",
        daemon=True,
    )
    balance_thread.start()


def balance_snapshot():
    selection = account_selection_snapshot()
    with balance_lock:
        return {
            "authenticated": bool(
                access_token and token_expires_at and time.time() < token_expires_at
            ),
            "accounts": [
                dict(balances_cache[kind]) for kind in ("demo", "real")
            ],
            "selected_account_type": (
                selection["selected_account"]["account_type"]
                if selection["selected_account"] else None
            ),
            "account_selection_required": selection["selection_required"],
            "trading_enabled": False,
        }


def mt5_account_snapshot():
    with mt5_account_lock:
        terminal_connected = mt5_account_terminal_connected
        account = dict(mt5_account_data) if mt5_account_data is not None else None
        last_update_utc = mt5_account_last_update_utc
        last_received_monotonic = mt5_account_last_received_monotonic

    if last_received_monotonic is None:
        connection_status = "not_reported"
    elif time.monotonic() - last_received_monotonic > MT5_REPORT_STALE_SECONDS:
        connection_status = "stale"
    elif terminal_connected:
        connection_status = "connected"
    else:
        connection_status = "disconnected"

    return {
        "connection_status": connection_status,
        "terminal_connected": connection_status == "connected",
        "last_update_utc": last_update_utc,
        "account": account if connection_status == "connected" else None,
    }


def account_selection_snapshot():
    with account_selection_lock:
        selected = (
            dict(selected_account_display)
            if selected_account_display is not None
            else None
        )
    return {
        "selected_account": selected,
        "selection_required": selected is None,
        "trading_enabled": False,
    }


def initialise_trade_api_token():
    """Create or restore the token that guards state-changing endpoints.

    A host restarts the process on every deploy and idle cycle. Regenerating
    the token each time would silently invalidate the value pasted into the
    MT5 panel, so an operator-supplied value takes precedence.
    """
    global trade_api_token

    pinned = os.environ.get("D_BRIDGE_API_TOKEN", "").strip()
    if pinned:
        trade_api_token = pinned
        print("[TOKEN] Using D_BRIDGE_API_TOKEN from the environment.")
        return trade_api_token

    trade_api_token = secrets.token_urlsafe(32)
    return trade_api_token


def require_trade_token(request):
    """Reject a state-changing call that does not present the session token."""
    if not trade_api_token:
        raise HTTPException(
            status_code=503,
            detail="Trade API token has not been initialised.",
        )
    supplied = request.headers.get(TRADE_API_HEADER, "")
    if not supplied or not secrets.compare_digest(supplied, trade_api_token):
        raise HTTPException(
            status_code=403,
            detail=f"Missing or invalid {TRADE_API_HEADER} header.",
        )


def require_remote_auth(request):
    """Protect account reads only when the bridge is reachable publicly.

    On the loopback deployment the browser pages stay clickable; once the app
    is hosted, the same token that guards /trade also guards account data.
    """
    if not PUBLIC_BASE_URL:
        return
    require_trade_token(request)


def trade_api_snapshot():
    return {
        "token_initialised": bool(trade_api_token),
        "header_name": TRADE_API_HEADER,
        "allowed_contract_types": dict(ALLOWED_CONTRACT_TYPES),
        "trading_enabled": check_trading_enabled(),
        "trading_authorized": trading_authorized,
    }


async def place_contract_async(trade, token, account_id, account_type):
    """Open one fixed-duration binary contract and return Deriv's answer.

    Everything reported back to MT5 originates from this response. The chart is
    never asked what happened, so a settlement can never disagree with the
    balance the account actually saw.
    """
    contract_type = str(trade.contract_type or "").strip().upper()
    if contract_type not in ALLOWED_CONTRACT_TYPES:
        raise RuntimeError(
            "Only Rise (CALL) and Fall (PUT) contracts are supported."
        )

    websocket_url = await asyncio.to_thread(
        fetch_account_websocket_url, token, account_id
    )

    async with websockets.connect(
        websocket_url,
        open_timeout=10,
        ping_interval=20,
        ping_timeout=20,
        close_timeout=10,
    ) as websocket:
        symbol_map = await trade_load_symbol_map(websocket)
        with underlying_symbols_lock:
            underlying_symbols.clear()
            underlying_symbols.update(symbol_map)

        symbol_code = resolve_symbol(trade.symbol, symbol_map)

        proposal_request = {
            "proposal": 1,
            "amount": trade.stake,
            "basis": trade.basis,
            "contract_type": contract_type,
            "duration": trade.duration,
            "duration_unit": trade.duration_unit,
            "symbol": symbol_code,
            "req_id": PROPOSAL_REQ_ID,
        }
        currency = (trade.currency or "").strip().upper()
        if currency:
            proposal_request["currency"] = currency

        await websocket.send(json.dumps(proposal_request))
        proposal_message = await trade_recv_until(
            websocket, PROPOSAL_REQ_ID, PROPOSAL_TIMEOUT, "proposal"
        )

        proposal = proposal_message.get("proposal") or {}
        proposal_id = proposal.get("id")
        ask_price = proposal.get("ask_price")
        payout = proposal.get("payout")
        if not proposal_id:
            raise RuntimeError("Deriv returned a proposal without an id.")

        # The ask price is authoritative: if the stake no longer covers it the
        # contract must not be bought at a price the operator never saw.
        if ask_price is not None and float(ask_price) > float(trade.stake) + 1e-9:
            raise RuntimeError(
                f"Proposal price {ask_price} exceeds the requested stake "
                f"{trade.stake}; the trade was not placed."
            )

        await websocket.send(json.dumps({
            "buy": proposal_id,
            "price": ask_price if ask_price is not None else trade.stake,
            "req_id": BUY_REQ_ID,
        }))
        buy_message = await trade_recv_until(
            websocket, BUY_REQ_ID, BUY_TIMEOUT, "purchase"
        )

        confirmation = buy_message.get("buy") or {}
        contract_id = confirmation.get("contract_id")
        if not contract_id:
            raise RuntimeError("Deriv did not return a contract id.")

        return {
            "contract_id": str(contract_id),
            "symbol": symbol_code,
            "symbol_requested": trade.symbol,
            "contract_type": contract_type,
            "contract_label": ALLOWED_CONTRACT_TYPES[contract_type],
            "stake": float(confirmation.get("buy_price") or trade.stake),
            "payout": float(confirmation.get("payout") or payout or 0.0),
            "proposal_id": proposal_id,
            "account_id": account_id,
            "account_type": account_type,
            "balance_after": confirmation.get("balance_after"),
            "start_time": confirmation.get("start_time"),
            "longcode": confirmation.get("longcode"),
            "status": "open",
        }


def watch_contract_settlement(contract_id, token, account_id, account_type, record):
    """Follow one contract until Deriv settles it, then store the outcome.

    Runs in its own thread and loop so a dropped socket never loses a live
    contract: it reconnects and re-subscribes until a final status arrives.
    """
    async def follow():
        while True:
            try:
                websocket_url = await asyncio.to_thread(
                    fetch_account_websocket_url, token, account_id
                )
                async with websockets.connect(
                    websocket_url,
                    open_timeout=10,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=10,
                ) as websocket:
                    await websocket.send(json.dumps({
                        "proposal_open_contract": 1,
                        "contract_id": contract_id,
                        "subscribe": 1,
                        "req_id": CONTRACT_REQ_ID,
                    }))

                    while True:
                        raw_message = await asyncio.wait_for(
                            websocket.recv(), timeout=CONTRACT_POLL_INTERVAL * 6
                        )
                        message = json.loads(raw_message)
                        if "error" in message:
                            raise RuntimeError("Contract stream rejected.")

                        poc = message.get("proposal_open_contract")
                        if not isinstance(poc, dict):
                            continue

                        status = str(poc.get("status") or "").lower()
                        if status in ("open", ""):
                            record["current_spot"] = poc.get("current_spot")
                            continue

                        record.update({
                            "status": status,
                            "profit": poc.get("profit"),
                            "profit_percentage": poc.get("profit_percentage"),
                            "settlement_time": (
                                poc.get("sell_time") or poc.get("exit_tick_time")
                            ),
                            "exit_tick": poc.get("exit_tick"),
                            "entry_spot": poc.get("entry_spot"),
                            "exit_spot": poc.get("exit_spot"),
                            "payout": poc.get("payout", record.get("payout")),
                        })
                        with open_contracts_lock:
                            open_contracts.pop(contract_id, None)
                        record_settled_trade(record)
                        print(
                            f"[TRADE] {contract_id} {status.upper()} "
                            f"profit={record.get('profit')} "
                            f"({record.get('symbol')} "
                            f"{record.get('contract_label')})"
                        )
                        return
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                print(
                    f"[TRADE] Settlement watch reconnecting for {contract_id} "
                    f"({type(error).__name__})."
                )
                await asyncio.sleep(RECONNECT_DELAY)

    def runner():
        try:
            asyncio.run(follow())
        except Exception as error:  # noqa: BLE001
            print(
                f"[TRADE] Settlement watch stopped for {contract_id} "
                f"({type(error).__name__})."
            )

    thread = threading.Thread(
        target=runner,
        name=f"D-Bridge settlement {contract_id}",
        daemon=True,
    )
    thread.start()
    return thread


def bootstrap_runtime():
    """Prepare everything the API needs, whichever way the process starts.

    Locally ``main()`` calls this before serving. On a PaaS the platform runs
    uvicorn against ``app`` directly, so the lifespan hook below calls it too.
    """
    global trade_api_token

    try:
        load_app_id()
    except RuntimeError as error:
        print(f"[CONFIG][ERROR] {error}")
        print("[CONFIG][ERROR] Deriv login will fail until this is resolved.")

    load_trade_history()

    # Keep an existing token: main() prints the value pasted into the MT5
    # panel, so regenerating it afterwards would invalidate that copy.
    if not trade_api_token:
        initialise_trade_api_token()
        print(f"[TOKEN] {trade_api_token}")


@asynccontextmanager
async def lifespan(_app):
    """Run bootstrap for every start path, local or hosted."""
    bootstrap_runtime()
    yield


app = FastAPI(
    title="D-Bridge Local API",
    description="Local OAuth, balance monitoring, MT5 account reporting, and Rise/Fall execution.",
    version=VERSION,
    lifespan=lifespan,
)


@app.get("/", response_class=HTMLResponse)
async def home():
    return f"""
    <!doctype html>
    <html><head><meta charset="utf-8"><title>D-Bridge</title>
    <style>
      body{{font-family:Arial,sans-serif;max-width:760px;margin:50px auto;padding:0 20px;line-height:1.5}}
      .card{{padding:22px;border:1px solid #ddd;border-radius:12px}}
      a.button{{display:inline-block;background:#1769aa;color:white;padding:12px 20px;
      border-radius:7px;text-decoration:none;font-weight:bold}}
      code{{background:#f3f3f3;padding:3px 6px;border-radius:4px}}
    </style></head><body>
      <h1>D-Bridge v{VERSION}</h1>
      <div class="card">
        <p><strong>Local bridge:</strong> Running</p>
        <p>Connects your Deriv account, monitors Demo and Real balances, reads MT5 account information, and places Rise/Fall contracts on request.</p>
        <p><a class="button" href="/connect">CONNECT TO DERIV</a></p>
        <p><small>Trading is double-gated: it needs the config flag, the environment flag, and a session authorization before any contract is placed.</small></p>
      </div>
      <p>API status: <a href="/status">/status</a> · Accounts: <a href="/accounts">/accounts</a> ·
      Balances: <a href="/balances">/balances</a> · MT5 account: <a href="/mt5/account">/mt5/account</a> ·
      Selected Deriv account: <a href="/account-selection">/account-selection</a> ·
      Trade API: <a href="/trade/api">/trade/api</a> · History: <a href="/trade/history">/trade/history</a> ·
      API docs: <a href="/docs">/docs</a></p>
    </body></html>
    """


class DerivTokenRequest(BaseModel):
    """A Deriv Personal Access Token pasted by the operator."""
    token: str = Field(..., min_length=8, max_length=512)
    confirm: bool = False


def set_last_error(message):
    """Record and report a failure so /status and the terminal agree."""
    global last_error
    last_error = message
    print(f"[AUTH][ERROR] {message}")


def activate_deriv_session(token, expires_in, source):
    """Commit an authenticated Deriv session. Shared by OAuth and token login."""
    global access_token, token_expires_at, accounts_cache
    global last_error, last_login_utc
    global selected_account_id, selected_account_type, selected_account_display

    retrieved_accounts = fetch_accounts(token)

    access_token = token
    token_expires_at = time.time() + expires_in
    accounts_cache = retrieved_accounts
    with account_selection_lock:
        selected_account_id = None
        selected_account_type = None
        selected_account_display = None
    last_login_utc = datetime.now(timezone.utc).isoformat()
    last_error = None

    start_balance_monitor(token, retrieved_accounts, token_expires_at)

    print(f"\n[CONNECTED] Deriv authentication successful via {source}.")
    print(f"[CONNECTED] Retrieved {len(retrieved_accounts)} account(s):")
    for account in retrieved_accounts:
        view = safe_account_view(account)
        print(
            f"  - {str(view.get('account_type') or '?').upper()} | "
            f"{view.get('account_id') or 'Unknown ID'} | "
            f"{view.get('currency') or '?'} | {view.get('status') or '?'}"
        )
    print("[AUTH] Token held in memory; the value is not displayed.")
    return retrieved_accounts


TRADING_SCOPE_HINT = (
    "The token must be created with the <strong>trade</strong> scope, "
    "otherwise Deriv will refuse to place contracts."
)


@app.get("/token", response_class=HTMLResponse)
async def token_form():
    """Paste a Deriv Personal Access Token instead of running OAuth."""
    return f"""
    <!doctype html><html><head><meta charset="utf-8">
    <title>D-Bridge token login</title>
    <style>
      body{{font-family:Arial,sans-serif;max-width:620px;margin:50px auto;padding:0 20px;line-height:1.6}}
      .card{{padding:22px;border:1px solid #ddd;border-radius:12px}}
      input[type=password],input[type=text]{{width:100%;padding:10px;font-size:14px;
        border:1px solid #ccc;border-radius:6px;box-sizing:border-box}}
      button{{margin-top:14px;background:#1769aa;color:white;border:0;padding:12px 20px;
        border-radius:7px;font-weight:bold;font-size:14px;cursor:pointer}}
      code{{background:#f3f3f3;padding:2px 5px;border-radius:4px}}
      .warn{{background:#fff8e1;border-left:4px solid #e0a300;padding:12px;border-radius:6px}}
    </style></head><body>
    <h1>D-Bridge token login</h1>
    <div class="card">
      <p>Connect any Deriv account without the browser round-trip.</p>
      <form method="post" action="/token">
        <label><strong>Deriv Personal Access Token</strong></label>
        <input type="password" name="token" placeholder="paste the token" autocomplete="off">
        <p><small>Create one at
          <a href="https://app.deriv.com/account/api-token" target="_blank" rel="noopener">
          app.deriv.com &rarr; Settings &rarr; API token</a>.
          Tick the <strong>trade</strong> scope.</small></p>
        <button type="submit">CONNECT</button>
      </form>
      <div class="warn"><small>{TRADING_SCOPE_HINT}</small></div>
    </div>
    <p><a href="/">D-Bridge home</a> · <a href="/connect">Browser login instead</a></p>
    </body></html>
    """


@app.post("/token", response_model=None)
async def token_login(request: Request):
    """Accept a Deriv PAT from the HTML form or from JSON."""
    content_type = request.headers.get("content-type", "")

    if "application/json" in content_type:
        try:
            body = DerivTokenRequest(**await request.json())
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=422, detail="Invalid JSON body.") from None
        token_value = body.token.strip()
        as_html = False
    else:
        form = await request.form()
        token_value = str(form.get("token", "")).strip()
        as_html = True

    if not token_value:
        raise HTTPException(status_code=400, detail="A token is required.")

    # A PAT is long-lived; treat it as valid for its practical session life.
    try:
        accounts_found = activate_deriv_session(
            token_value, PAT_SESSION_SECONDS, "Personal Access Token"
        )
    except Exception as error:  # noqa: BLE001
        detail = (
            str(error) if isinstance(error, RuntimeError)
            else f"{type(error).__name__}: could not use that token."
        )
        set_last_error(detail)
        if as_html:
            return HTMLResponse(
                "<h2>D-Bridge could not use that token</h2>"
                f"<pre>{html.escape(detail)}</pre>"
                '<p><a href="/token">Try another token</a></p>',
                status_code=400,
            )
        raise HTTPException(status_code=400, detail=detail) from error

    if as_html:
        return RedirectResponse("/", status_code=303)

    return {
        "authenticated": True,
        "account_count": len(accounts_found),
        "accounts": [safe_account_view(item) for item in accounts_found],
    }


@app.get("/connect")
async def connect():
    global last_error

    if not app_id:
        raise HTTPException(
            status_code=500, detail="D-Bridge App ID is not configured."
        )

    verifier, challenge = make_pkce_pair()
    state = secrets.token_urlsafe(32)
    auth_state["pending_state"] = state
    auth_state["code_verifier"] = verifier
    auth_state["created_at"] = time.time()
    last_error = None

    params = {
        "response_type": "code",
        "client_id": app_id,
        "redirect_uri": REDIRECT_URI,
        "scope": "trade",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    login_url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"
    return RedirectResponse(login_url, status_code=302)


@app.get("/oauth/callback", response_class=HTMLResponse)
async def oauth_callback(request: Request):
    global access_token, token_expires_at, accounts_cache
    global last_error, last_login_utc
    global selected_account_id, selected_account_type, selected_account_display

    error = request.query_params.get("error")
    if error:
        description = request.query_params.get(
            "error_description", "Login was not approved."
        )
        last_error = f"{error}: {description}"
        return HTMLResponse(
            "<h2>D-Bridge login was not completed</h2>"
            f"<p>{html.escape(last_error)}</p>"
            '<p><a href="/">Return to D-Bridge</a></p>',
            status_code=400,
        )

    code = request.query_params.get("code")
    returned_state = request.query_params.get("state")
    expected_state = auth_state.get("pending_state")
    verifier = auth_state.get("code_verifier")
    created_at = auth_state.get("created_at")

    if not code or not returned_state or not expected_state or not verifier:
        raise HTTPException(status_code=400, detail="Incomplete OAuth callback.")
    if not secrets.compare_digest(returned_state, expected_state):
        raise HTTPException(status_code=400, detail="OAuth state validation failed.")
    if not created_at or time.time() - created_at > 600:
        raise HTTPException(
            status_code=400, detail="Login attempt expired. Please reconnect."
        )

    auth_state["pending_state"] = None
    auth_state["code_verifier"] = None
    auth_state["created_at"] = None

    try:
        token, expires_in = exchange_code_for_token(code, verifier)
        retrieved_accounts = fetch_accounts(token)
        access_token = token
        token_expires_at = time.time() + expires_in
        accounts_cache = retrieved_accounts
        with account_selection_lock:
            selected_account_id = None
            selected_account_type = None
            selected_account_display = None
        last_login_utc = datetime.now(timezone.utc).isoformat()
        last_error = None
        start_balance_monitor(token, retrieved_accounts, token_expires_at)

        print("\n[CONNECTED] Deriv authentication successful.")
        print(f"[CONNECTED] Retrieved {len(retrieved_accounts)} account(s):")
        for account in retrieved_accounts:
            view = safe_account_view(account)
            account_id = view.get("account_id") or "Unknown ID"
            account_type = view.get("account_type") or "Unknown type"
            currency = view.get("currency") or "Unknown currency"
            status_text = view.get("status") or "Unknown status"
            print(
                f"  - {account_type.upper()} | {account_id} | "
                f"{currency} | {status_text}"
            )
        print("[AUTH] Access token held in memory; token value is not displayed.")
        print(
            "[READY] Read-only balance monitoring is active; "
            "trading is disabled.\n"
        )

        account_rows = ""
        for account in retrieved_accounts:
            view = safe_account_view(account)
            account_rows += (
                "<tr>"
                f"<td>{html.escape(str(view.get('account_id') or '—'))}</td>"
                f"<td>{html.escape(str(view.get('account_type') or '—'))}</td>"
                f"<td>{html.escape(str(view.get('currency') or '—'))}</td>"
                f"<td>{html.escape(str(view.get('status') or '—'))}</td>"
                "</tr>"
            )
        if not account_rows:
            account_rows = (
                '<tr><td colspan="4">No account records were returned.</td></tr>'
            )

        return HTMLResponse(f"""
        <!doctype html><html><head><meta charset="utf-8"><title>D-Bridge Connected</title>
        <style>body{{font-family:Arial,sans-serif;max-width:850px;margin:45px auto;padding:0 20px}}
        table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #ddd;padding:10px;text-align:left}}
        th{{background:#f3f3f3}}.ok{{color:green;font-weight:bold}}</style></head><body>
        <h1 class="ok">D-Bridge connected successfully!</h1>
        <p>Deriv authorised D-Bridge. Your available Options accounts are listed below.</p>
        <table><thead><tr><th>Account ID</th><th>Type</th><th>Currency</th><th>Status</th></tr></thead>
        <tbody>{account_rows}</tbody></table>
        <p><strong>Live balances:</strong> <a href="/balances">View /balances</a>.
        Return to the D-Bridge terminal and keep it running.</p>
        <p><a href="/">D-Bridge home</a> · <a href="/status">Connection status</a></p>
        <p><small>This version only monitors balances. It cannot place, modify, or close trades.</small></p>
        </body></html>
        """)
    except Exception as exc:
        last_error = f"{type(exc).__name__}: {exc}"
        return HTMLResponse(
            "<h2>D-Bridge could not complete authentication</h2>"
            f"<pre>{html.escape(last_error)}</pre>"
            "<p>Return to D-Bridge and try CONNECT again.</p>",
            status_code=502,
        )


@app.api_route("/status", methods=["GET", "HEAD"])
async def status():
    authenticated = bool(
        access_token and token_expires_at and time.time() < token_expires_at
    )
    return {
        "application": "D-Bridge",
        "version": VERSION,
        "server": "running",
        "authenticated": authenticated,
        "token_expires_in_seconds": (
            max(0, int(token_expires_at - time.time()))
            if authenticated else None
        ),
        "account_count": len(accounts_cache),
        "last_login_utc": last_login_utc,
        "last_error": last_error,
        "mt5_connection_status": mt5_account_snapshot()["connection_status"],
        "selected_account_type": selected_account_type,
        "trading_enabled": False,
    }


@app.get("/accounts")
async def accounts(request: Request):
    require_remote_auth(request)
    if not access_token or not token_expires_at or time.time() >= token_expires_at:
        raise HTTPException(
            status_code=401, detail="Not connected. Visit /connect first."
        )
    return {
        "count": len(accounts_cache),
        "accounts": [safe_account_view(item) for item in accounts_cache],
    }


@app.get("/account-selection")
async def get_account_selection(request: Request):
    require_remote_auth(request)
    return account_selection_snapshot()


@app.post("/account-selection")
async def set_account_selection(selection: AccountSelectionRequest):
    global selected_account_id, selected_account_type, selected_account_display

    if not access_token or not token_expires_at or time.time() >= token_expires_at:
        raise HTTPException(
            status_code=401,
            detail="Not connected. Visit /connect before selecting an account.",
        )
    if not selection.confirm:
        raise HTTPException(
            status_code=400,
            detail="Confirm the requested account type before selecting it.",
        )

    candidates = [
        account for account in accounts_cache
        if (
            isinstance(account, dict)
            and classify_options_account(account) == selection.account_type
            and (account.get("account_id") or account.get("id"))
        )
    ]
    if not candidates:
        raise HTTPException(
            status_code=404,
            detail=f"No {selection.account_type.upper()} Options account is available.",
        )
    if len(candidates) != 1:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Multiple {selection.account_type.upper()} accounts are available; "
                "selection was not changed."
            ),
        )

    account = candidates[0]
    account_status = account.get("status")
    if str(account_status or "").lower() != "active":
        raise HTTPException(
            status_code=409,
            detail=(
                f"The requested {selection.account_type.upper()} account "
                "is not active."
            ),
        )

    account_id = str(account.get("account_id") or account.get("id"))
    account_type = selection.account_type
    display = {
        "account_type": account_type,
        "currency": account.get("currency"),
        "status": account_status,
    }
    with account_selection_lock:
        selected_account_id = account_id
        selected_account_type = account_type
        selected_account_display = display

    print(
        f"[ACCOUNT] Selected {account_type.upper()} Options account"
        f" ({display['currency'] or 'currency unavailable'})."
    )
    return account_selection_snapshot()


@app.get("/balances")
async def balances(request: Request):
    require_remote_auth(request)
    if not access_token or not token_expires_at:
        raise HTTPException(
            status_code=401, detail="Not connected. Visit /connect first."
        )
    return balance_snapshot()


@app.post("/mt5/account")
async def receive_mt5_account(report: MT5AccountReport):
    global mt5_account_terminal_connected, mt5_account_data
    global mt5_account_last_update_utc, mt5_account_last_received_monotonic

    account = None
    if report.terminal_connected:
        required_fields = (
            "login",
            "server",
            "company",
            "name",
            "currency",
            "balance",
            "equity",
            "profit",
            "margin",
            "free_margin",
            "margin_level",
            "leverage",
        )
        missing_fields = [
            field for field in required_fields
            if getattr(report, field) is None
        ]
        if missing_fields:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Missing connected MT5 account fields: "
                    + ", ".join(missing_fields)
                ),
            )

        numeric_fields = (
            "balance",
            "equity",
            "profit",
            "margin",
            "free_margin",
            "margin_level",
        )
        invalid_numbers = [
            field for field in numeric_fields
            if not math.isfinite(getattr(report, field))
        ]
        if invalid_numbers:
            raise HTTPException(
                status_code=422,
                detail=(
                    "MT5 account fields must be finite numbers: "
                    + ", ".join(invalid_numbers)
                ),
            )
        account = report.model_dump(exclude={"terminal_connected"})

    received_at = datetime.now(timezone.utc).isoformat()
    with mt5_account_lock:
        mt5_account_terminal_connected = report.terminal_connected
        mt5_account_data = account
        mt5_account_last_update_utc = received_at
        mt5_account_last_received_monotonic = time.monotonic()

    return {
        "accepted": True,
        "connection_status": (
            "connected" if report.terminal_connected else "disconnected"
        ),
        "last_update_utc": received_at,
    }


@app.get("/mt5/account")
async def mt5_account():
    return mt5_account_snapshot()


@app.get("/trade/api")
async def trade_api():
    """Describe the trade API contract without exposing the token."""
    return trade_api_snapshot()


@app.post("/trade/authorize")
async def trade_authorize(body: TradeAuthorizationRequest, request: Request):
    """Arm trading for this session. Still gated by config + environment."""
    require_trade_token(request)
    if not body.confirm:
        raise HTTPException(
            status_code=400,
            detail="Confirm the authorization request before arming trading.",
        )
    ok, message = authorize_trading()
    if not ok:
        raise HTTPException(status_code=409, detail=message)
    print(f"[TRADE] {message}")
    return {
        "authorized": trading_authorized,
        "message": message,
        **trade_api_snapshot(),
    }


@app.post("/trade", response_model=TradeResult)
async def place_trade(trade: TradeRequest, request: Request):
    """Place one Rise (CALL) or Fall (PUT) contract on the selected account."""
    global last_trade_error, last_trade_request_id, last_purchase_id

    require_trade_token(request)

    ready, reason = trading_ready()
    if not ready:
        raise HTTPException(status_code=409, detail=reason)

    if not trade.confirm:
        raise HTTPException(
            status_code=400,
            detail=(
                "Set confirm=true to place a real contract. "
                "Trading moves real money on the selected account."
            ),
        )

    contract_type = str(trade.contract_type or "").strip().upper()
    if contract_type not in ALLOWED_CONTRACT_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Only CALL (Rise) and PUT (Fall) contract types are allowed.",
        )

    # Idempotency: a retried POST must never place a second real contract.
    request_key = (trade.request_id or "").strip()
    if request_key:
        with seen_trade_requests_lock:
            previous = seen_trade_requests.get(request_key)
        if previous is not None:
            print(f"[TRADE] Replayed stored result for request {request_key}.")
            return TradeResult(**previous)

    account_id = selected_account_id
    account_type = selected_account_type
    token = access_token

    try:
        record = await asyncio.wait_for(
            place_contract_async(trade, token, account_id, account_type),
            timeout=PROPOSAL_TIMEOUT + BUY_TIMEOUT + 15,
        )
    except asyncio.TimeoutError:
        last_trade_error = "Timed out waiting for Deriv to accept the trade."
        print(f"[TRADE][ERROR] {last_trade_error}")
        raise HTTPException(status_code=504, detail=last_trade_error) from None
    except Exception as error:  # noqa: BLE001
        last_trade_error = (
            str(error)
            if isinstance(error, RuntimeError)
            else f"{type(error).__name__}: could not place the trade."
        )
        print(f"[TRADE][ERROR] {last_trade_error}")
        raise HTTPException(status_code=502, detail=last_trade_error) from error

    last_trade_request_id = request_key or None
    last_purchase_id = record["contract_id"]
    with open_contracts_lock:
        open_contracts[record["contract_id"]] = record

    watch_contract_settlement(
        record["contract_id"], token, account_id, account_type, record
    )

    print(
        f"[TRADE] OPENED {record['contract_id']} | {record['symbol']} "
        f"{record['contract_label']} | stake={record['stake']} "
        f"payout={record['payout']} | account={account_type.upper()}"
    )

    result = TradeResult(
        accepted=True,
        request_id=request_key or None,
        contract_id=record["contract_id"],
        message=(
            f"{record['contract_label']} contract opened on "
            f"{record['symbol']} for {record['stake']}."
        ),
        proposal_id=record["proposal_id"],
        payout=record["payout"],
        status=record["status"],
        entry_time=str(record["start_time"]) if record["start_time"] else None,
        settlement_time=None,
        instrument=record["symbol"],
        contract_type=contract_type,
        stake=record["stake"],
    )

    if request_key:
        with seen_trade_requests_lock:
            seen_trade_requests[request_key] = result.model_dump()

    return result


@app.get("/trade/open")
async def open_trades():
    """List contracts that Deriv has not settled yet."""
    with open_contracts_lock:
        return {"count": len(open_contracts), "contracts": list(open_contracts.values())}


@app.get("/trade/history")
async def trade_history_view(limit: int = 50):
    """Return the most recent settled contracts, newest first."""
    limit = max(1, min(limit, 500))
    with trade_history_lock:
        recent = list(trade_history)[-limit:]
        settled = [item for item in recent if item.get("status") != "open"]
        settled.reverse()
    return {
        "count": len(settled),
        "trades": settled,
        "last_error": last_trade_error,
    }


def main():
    bootstrap_runtime()

    print(f"\n========== D-BRIDGE v{VERSION} ==========")
    print("[READY] Local authentication service is starting.")
    print(f"[LOCAL] {BASE_URL}")
    print(f"[CONNECT] {BASE_URL}/connect")
    print(f"[STATUS] {BASE_URL}/status")
    print(f"[ACCOUNTS] {BASE_URL}/accounts")
    print(f"[BALANCES] {BASE_URL}/balances")
    print(f"[ACCOUNT SELECTION] {BASE_URL}/account-selection")
    print(f"[MT5 ACCOUNT] {BASE_URL}/mt5/account")
    print(f"[TRADE] {BASE_URL}/trade")
    print(f"[TRADE HISTORY] {BASE_URL}/trade/history")
    print("\nA browser tab will open for Deriv login.")
    trading_state = "ENABLED" if check_trading_enabled() else "DISABLED"
    print(f"[TRADING] {trading_state} (config flag + {TRADING_ENV_VAR}=1 required)")
    if check_trading_enabled():
        print("[TRADING] A trade also needs /trade/authorize before it will run.")
    print(f"[TOKEN] {trade_api_token}")
    print(f"        Send this in the {TRADE_API_HEADER} header to POST /trade.")
    print("        It changes every run and is never written to disk.")
    print("Keep this terminal open. Press CTRL + C to stop.\n")

    config = uvicorn.Config(app, host=HOST, port=PORT, log_level="warning")
    server = uvicorn.Server(config)

    def open_browser_when_ready():
        while not server.started and not server.should_exit:
            time.sleep(0.1)
        if server.started:
            webbrowser.open(f"{BASE_URL}/")

    browser_thread = threading.Thread(
        target=open_browser_when_ready,
        name="D-Bridge browser opener",
        daemon=True,
    )
    browser_thread.start()

    try:
        server.run()
    except KeyboardInterrupt:
        print("\n[STOPPED] Shutting down D-Bridge safely...")
        server.should_exit = True
    finally:
        balance_stop_event.set()
        if balance_thread and balance_thread.is_alive():
            balance_thread.join(timeout=20)
        browser_thread.join(timeout=1)
        print("[STOPPED] D-Bridge has been stopped safely.")


if __name__ == "__main__":
    main()
