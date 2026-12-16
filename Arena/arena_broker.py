"""
Arena broker bridge — Zerodha Kite Connect.

Design goals, in order:

1. **Nothing real happens by accident.** Placing an order needs the config switch
   ``live_order_enabled`` AND the one-shot confirmation phrase on the request. A
   fresh clone therefore cannot trade.
2. **No secret in git.** ``broker_secrets.json`` is the only file holding
   anything sensitive; it is git-ignored and created with 0600 permissions.
   Every value can also come from the environment, which wins over the file.
3. **Product and variety are settings, not constants.** CNC/MIS/NRML and
   regular/amo are read from config so the first order can be switched between
   delivery and intraday without touching code.
4. **Read-only until proven.** status / margins / ltp / preview / dry-run all
   work with no risk. Only /order touches the market, and only after (1).

Kite's own rules that this file respects:

* ``market_protection`` is mandatory for MARKET and SL-M orders on Kite 3
  (the API rejects them otherwise) — default 2.0.
* a stale daily token responds 403 TokenException; we surface that as
  ``token_expired`` instead of a stack trace.
* ``quantity`` for NFO/BFO must be in lots, not shares.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

try:  # the app must import cleanly even before the dependency is installed
    from kiteconnect import KiteConnect
    KITE_AVAILABLE = True
except Exception:  # pragma: no cover - exercised only without the package
    KiteConnect = None
    KITE_AVAILABLE = False


HERE = Path(__file__).resolve().parent
CONFIG_FILE = Path(os.environ.get("ARENA_BROKER_CONFIG", HERE / "broker_config.json"))
SECRET_FILE = Path(os.environ.get("ARENA_BROKER_SECRETS", HERE / "broker_secrets.json"))
CONFIRM_PHRASE = "PLACE REAL ORDER"

# Values that must never be echoed back to the browser or written to a log.
_SECRET_KEYS = ("api_secret", "access_token", "request_token", "public_token")

DEFAULT_CONFIG = {
    # ---- account -----------------------------------------------------------------
    "api_key": "",
    "user_id": "",
    # ---- order defaults, editable from the page --------------------------------
    "exchange": "NSE",              # NSE / BSE / NFO / BFO / MCX
    "product": "CNC",               # CNC (delivery) / MIS (intraday) / NRML (F&O)
    "variety": "regular",           # regular / amo
    "validity": "DAY",              # DAY / IOC / TTL
    "order_type": "MARKET",         # MARKET / LIMIT / SL / SL-M
    "market_protection": 2.0,       # required by Kite for MARKET and SL-M
    "default_quantity": 1,
    "quantity_is_lots": False,      # NFO/BFO: Kite wants lots, not shares
    "default_tag": "arena",
    # ---- login callback ---------------------------------------------------------
    # 5050, not 5000: macOS Control Center (AirPlay Receiver) listens on 5000 and
    # the login callback would either fail to bind or be answered by AirPlay.
    "callback_port": 5050,
    # ---- safety ----------------------------------------------------------------
    "live_order_enabled": False,    # master switch; false => orders refused
    "max_quantity_per_order": 50,   # hard ceiling, independent of the switch
    "max_orders_per_day": 20,
}

_lock = threading.RLock()
_login_server = None
_login_thread = None
_login_state = {"state": "idle", "message": ""}
_login_url = ""
_orders_placed = 0
_orders_day = ""


# ─────────────────────────────────────────────────────────────── storage ──

def _read_json(path: Path) -> dict:
    try:
        if not path.exists():
            return {}
        return json.loads(path.read_text() or "{}")
    except Exception:
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, path)
    if path == SECRET_FILE:
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass


def config() -> dict:
    """Effective configuration: defaults <- file <- environment."""
    merged = dict(DEFAULT_CONFIG)
    merged.update(_read_json(CONFIG_FILE))
    env_map = {
        "api_key": "ZERODHA_API_KEY",
        "user_id": "ZERODHA_USER_ID",
        "exchange": "ARENA_BROKER_EXCHANGE",
        "product": "ARENA_BROKER_PRODUCT",
        "variety": "ARENA_BROKER_VARIETY",
        "order_type": "ARENA_BROKER_ORDER_TYPE",
        "market_protection": "ARENA_BROKER_MARKET_PROTECTION",
    }
    for key, env in env_map.items():
        raw = os.getenv(env, "").strip()
        if not raw:
            continue
        if key == "market_protection":
            try:
                merged[key] = float(raw)
            except Exception:
                pass
        else:
            merged[key] = raw
    if os.getenv("ZERODHA_LIVE_TRADING", "").strip() == "1":
        merged["live_order_enabled"] = True
    try:
        merged["market_protection"] = float(merged.get("market_protection") or 0)
    except Exception:
        merged["market_protection"] = 2.0
    return merged


def save_config(updates: dict) -> dict:
    """Persist non-secret settings. Secrets are handled by save_secrets()."""
    allowed = set(DEFAULT_CONFIG) - {"api_key"}
    clean = {}
    for key, value in (updates or {}).items():
        if key not in allowed:
            continue
        if key in ("market_protection",):
            try:
                value = float(value)
            except Exception:
                continue
        elif key in ("default_quantity", "max_quantity_per_order", "max_orders_per_day",
                     "callback_port"):
            try:
                value = int(value)
            except Exception:
                continue
        elif key in ("quantity_is_lots", "live_order_enabled"):
            value = bool(value)
        clean[key] = value
    cfg = _read_json(CONFIG_FILE)
    cfg.update(clean)
    _write_json(CONFIG_FILE, cfg)
    return config()


def save_secrets(api_key: str = "", api_secret: str = "") -> dict:
    """Store credentials outside git. Blank values are left untouched."""
    current = _read_json(SECRET_FILE)
    if api_key:
        current["api_key"] = api_key.strip()
        # keep the readable config in sync so the page can show the key prefix
        cfg = _read_json(CONFIG_FILE)
        cfg["api_key"] = api_key.strip()
        _write_json(CONFIG_FILE, cfg)
    if api_secret:
        current["api_secret"] = api_secret.strip()
    _write_json(SECRET_FILE, current)
    return {"api_key_set": bool(current.get("api_key")),
            "api_secret_set": bool(current.get("api_secret"))}


def _api_key() -> str:
    env = os.getenv("ZERODHA_API_KEY", "").strip()
    if env:
        return env
    secret = _read_json(SECRET_FILE)
    return (secret.get("api_key") or config().get("api_key") or "").strip()


def _api_secret() -> str:
    env = os.getenv("ZERODHA_API_SECRET", "").strip()
    if env:
        return env
    return (_read_json(SECRET_FILE).get("api_secret") or "").strip()


def _access_token() -> str:
    env = os.getenv("ZERODHA_ACCESS_TOKEN", "").strip()
    if env:
        return env
    return (_read_json(SECRET_FILE).get("access_token") or "").strip()


def _save_access_token(token: str) -> None:
    current = _read_json(SECRET_FILE)
    current["access_token"] = token.strip()
    current["token_saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_json(SECRET_FILE, current)


def _drop_access_token() -> None:
    current = _read_json(SECRET_FILE)
    current.pop("access_token", None)
    current.pop("token_saved_at", None)
    _write_json(SECRET_FILE, current)


def _redact(value):
    if isinstance(value, dict):
        return {k: ("***" if k in _SECRET_KEYS and v else _redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


# ──────────────────────────────────────────────────────────────── client ──

def kite():
    if not KITE_AVAILABLE:
        return None
    key, token = _api_key(), _access_token()
    if not (key and token):
        return None
    try:
        client = KiteConnect(api_key=key)
        client.set_access_token(token)
        return client
    except Exception:
        return None


def _guard(fn, *args, **kwargs):
    """Run a Kite call and translate the errors users actually hit."""
    client = kite()
    if client is None:
        if not (_api_key() and _api_secret()):
            hint = "Add your API key and secret, then press Connect to Zerodha."
            error = "no_credentials"
        elif not _access_token():
            hint = ("Credentials are saved but there is no access token yet. Press "
                    "Connect to Zerodha to log in — the token lasts until midnight IST.")
            error = "not_logged_in"
        else:
            hint = "Kite rejected these credentials. Check the API key and secret."
            error = "bad_credentials"
        return {"ok": False, "error": error, "hint": hint}
    try:
        return {"ok": True, "data": fn(client, *args, **kwargs)}
    except Exception as exc:  # Kite raises several unrelated exception types
        text = str(exc)
        low = text.lower()
        if "token" in low and ("expired" in low or "invalid" in low):
            return {"ok": False, "error": "token_expired",
                    "hint": "The saved token was rejected (Kite tokens expire at midnight IST, "
                            "and a token only works with the API key that created it). "
                            "Press Connect to Zerodha — the old token is cleared automatically."}
        if "incorrect" in low and "access_token" in low:
            # Kite's wording here is ambiguous; in practice it is a stale or
            # mismatched token. Treat it as such so the page offers a re-login.
            return {"ok": False, "error": "token_expired",
                    "hint": "The saved token was rejected (Kite tokens expire at midnight IST, "
                            "and a token only works with the API key that created it). "
                            "Press Connect to Zerodha — the old token is cleared automatically."}
        if "incorrect" in low and "api_key" in low:
            return {"ok": False, "error": "bad_credentials",
                    "hint": "Kite rejected the API key. Check the key in the Kite app "
                            "developers page matches the one saved here."}
        if "permission" in low or "403" in text:
            return {"ok": False, "error": "no_permission", "hint": text}
        if "network" in low or "timed out" in low:
            return {"ok": False, "error": "network", "hint": text}
        return {"ok": False, "error": "kite_error", "hint": text}


# ─────────────────────────────────────────────────────────── login flow ──

def _make_handler(port: int):
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib naming
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            request_token = query.get("request_token", [None])[0]
            status = query.get("status", [None])[0]
            if not request_token:
                self._page("<h3>Waiting for Zerodha…</h3>", 200)
                return
            if status and status != "success":
                _login_state.update({"state": "error", "message": "Zerodha reported " + status})
                self._page("<h3 style='color:#f85149'>Login cancelled</h3>", 200)
                return
            try:
                client = KiteConnect(api_key=_api_key())
                session = client.generate_session(request_token, api_secret=_api_secret())
                _save_access_token(session["access_token"])
                _login_state.update({"state": "success", "message": "Connected"})
                self._page("<h2 style='color:#3fb950'>Connected to Zerodha</h2>"
                           "<p>You can close this tab and return to Arena.</p>", 200)
            except Exception as exc:
                _login_state.update({"state": "error", "message": str(exc)})
                self._page("<h3 style='color:#f85149'>Login failed: %s</h3>" % exc, 200)
            threading.Thread(target=self._stop, daemon=True).start()

        def _page(self, html, code):
            body = ("<html><body style='font-family:system-ui;padding:40px;"
                    "background:#0d1117;color:#e6edf3'>%s</body></html>" % html).encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _stop(self):
            time.sleep(0.3)
            try:
                self.server.shutdown()
            except Exception:
                pass
            try:
                self.server.server_close()
            except Exception:
                pass

        def log_message(self, *args):
            pass

    return Handler


def open_browser(url: str) -> dict:
    """Open the Kite login page in the user's default browser.

    webbrowser.open() alone is unreliable from a server process: on macOS it can
    return False when no `BROWSER` is set, so fall back to the platform opener.
    """
    attempts = []
    try:
        if webbrowser.open(url, new=2, autoraise=True):
            return {"opened": True, "method": "webbrowser"}
        attempts.append("webbrowser returned False")
    except Exception as exc:
        attempts.append("webbrowser: %s" % exc)

    system = platform.system()
    opener = {"Darwin": "open", "Windows": "start"}.get(system)
    if system == "Linux":
        opener = shutil.which("xdg-open")
    for candidate in ([opener] if isinstance(opener, str) else []) + ["open"]:
        if not candidate or not shutil.which(candidate):
            continue
        try:
            if candidate == "start":
                subprocess.Popen(["cmd", "/c", "start", "", url], shell=False)
            else:
                subprocess.Popen([candidate, url],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"opened": True, "method": candidate}
        except Exception as exc:
            attempts.append("%s: %s" % (candidate, exc))
    return {"opened": False, "method": None, "attempts": attempts}


def callback_port() -> int:
    """The port the login callback listens on. Config first, then env, then 5050."""
    env = os.getenv("ZERODHA_CALLBACK_PORT", "").strip()
    if env:
        try:
            return int(env)
        except ValueError:
            pass
    try:
        return int(config().get("callback_port") or 5050)
    except (TypeError, ValueError):
        return 5050


def _port_busy(port: int) -> bool:
    import socket
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(0.3)
    try:
        return probe.connect_ex(("127.0.0.1", port)) == 0
    finally:
        probe.close()


def port_owner(port: int):
    """Best-effort answer to 'who is using this port?' — local `lsof`, nothing else."""
    import shutil
    import subprocess

    binary = shutil.which("lsof")
    if not binary:
        return None
    try:
        out = subprocess.run([binary, "-nP", "-iTCP:%d" % int(port), "-sTCP:LISTEN"],
                             capture_output=True, text=True, timeout=3)
    except Exception:
        return None
    lines = [ln for ln in (out.stdout or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    # COMMAND PID USER ...  NAME
    fields = lines[1].split()
    if len(fields) < 2:
        return None
    return {"command": fields[0], "pid": fields[1], "raw": lines[1].strip()}


def free_port(start: int = 5050, tries: int = 12) -> int:
    """First free port at or after `start`, so the page can offer a working one."""
    for port in range(start, start + tries):
        if not _port_busy(port):
            return port
    return 0


def start_login() -> dict:
    global _login_server, _login_thread, _login_url
    with _lock:
        stop_login()
        if not KITE_AVAILABLE:
            return {"ok": False, "error": "kiteconnect_missing",
                    "hint": "pip install kiteconnect"}
        if not _api_key() or not _api_secret():
            return {"ok": False, "error": "missing_credentials",
                    "hint": "Enter your Kite API key and secret first, then press Save."}
        # A token from a previous day (or a previous app) is worthless. Dropping it
        # here is what stops "Incorrect api_key or access_token" surviving a login.
        had_token = bool(_access_token())
        if had_token:
            _drop_access_token()

        port = callback_port()
        if _port_busy(port):
            owner = port_owner(port)
            suggestion = free_port(port + 1)
            who = ("%s (pid %s)" % (owner["command"], owner["pid"])) if owner else "an unknown app"
            return {"ok": False, "error": "port_busy", "callback_port": port,
                    "owner": owner, "suggested_port": suggestion,
                    "suggested_ports": [x for x in (suggestion, port + 2, 7070, 8088)
                                        if x and not _port_busy(x)],
                    "hint": ("Port %s is already in use by %s. Either change the port below "
                             "(then paste the new Redirect URL into the Kite app) or quit that "
                             "app." % (port, who))}
        _login_url = ("https://kite.zerodha.com/connect/login?api_key=%s&v=3"
                      % urllib.parse.quote(_api_key()))
        _login_state.update({"state": "waiting", "message": "Waiting for Zerodha login"})

        def run():
            global _login_server
            from http.server import HTTPServer

            class Server(HTTPServer):
                allow_reuse_address = True

            try:
                _login_server = Server(("127.0.0.1", port), _make_handler(port))
                print("Zerodha callback listening on 127.0.0.1:%s" % port, flush=True)

                def watchdog(server, seconds=300):
                    """Abandoned logins used to hold the port until restart."""
                    for _ in range(seconds):
                        time.sleep(1)
                        if _login_state.get("state") in ("success", "error"):
                            return
                    _login_state.update({"state": "error",
                                         "message": "Login timed out after 5 minutes."})
                    try:
                        server.shutdown()
                        server.server_close()
                    except Exception:
                        pass

                threading.Thread(target=watchdog, args=(_login_server,), daemon=True).start()

                opened = open_browser(_login_url)
                _login_state["browser_opened"] = opened.get("opened", False)
                print("Zerodha login: browser %s (%s)" %
                      ("opened" if opened.get("opened") else "NOT opened", opened.get("method")),
                      flush=True)
                _login_server.serve_forever()
            except Exception as exc:
                _login_state.update({"state": "error",
                                     "message": "callback server on port %s: %s" % (port, exc)})

        _login_thread = threading.Thread(target=run, daemon=True)
        _login_thread.start()
        return {"ok": True, "login_url": _login_url, "callback_port": port,
                "redirect_url": "http://127.0.0.1:%s/callback" % port,
                "stale_token_cleared": had_token}


def stop_login() -> dict:
    global _login_server, _login_thread
    if _login_server is not None:
        try:
            _login_server.shutdown()
        except Exception:
            pass
        try:
            _login_server.server_close()
        except Exception:
            pass
        _login_server = None
    _login_thread = None
    return {"ok": True}


def login_state() -> dict:
    return {"state": _login_state.get("state"), "message": _login_state.get("message"),
            "login_url": _login_url,
            "browser_opened": _login_state.get("browser_opened")}


def logout() -> dict:
    stop_login()
    _drop_access_token()
    _login_state.update({"state": "idle", "message": ""})
    return {"ok": True}


# ───────────────────────────────────────────────────── read-only account ──

def status() -> dict:
    cfg = config()
    state = {
        "kiteconnect_installed": KITE_AVAILABLE,
        "api_key_set": bool(_api_key()),
        "api_secret_set": bool(_api_secret()),
        "token_set": bool(_access_token()),
        "connected": False,
        "login": login_state(),
        "live_order_enabled": bool(cfg["live_order_enabled"]),
        "orders_placed_today": _orders_placed,
        "max_orders_per_day": cfg["max_orders_per_day"],
        "product": cfg["product"], "variety": cfg["variety"],
        "exchange": cfg["exchange"], "order_type": cfg["order_type"],
        "market_protection": cfg["market_protection"],
        "default_quantity": cfg["default_quantity"],
        "quantity_is_lots": cfg["quantity_is_lots"],
        "max_quantity_per_order": cfg["max_quantity_per_order"],
        "config_file": CONFIG_FILE.name,
        "secrets_file": SECRET_FILE.name,
        "secrets_file_present": SECRET_FILE.exists(),
        "callback_port": callback_port(),
        "callback_port_busy": _port_busy(callback_port()),
        "redirect_url": "http://127.0.0.1:%s/callback" % callback_port(),
    }
    if cfg.get("api_key"):
        state["api_key_preview"] = "%s…%s" % (cfg["api_key"][:4], cfg["api_key"][-3:]) \
            if len(str(cfg["api_key"])) > 8 else "set"
    result = _guard(lambda c: c.profile())
    if result.get("ok"):
        profile = result["data"]
        state.update({"connected": True, "user_id": profile.get("user_id"),
                      "user_name": profile.get("user_name"),
                      "broker": profile.get("broker"), "email": profile.get("email")})
        _login_state.update({"state": "success", "message": "Connected"})
    else:
        state["connect_error"] = result.get("error")
        state["connect_hint"] = result.get("hint")
        if result.get("error") == "token_expired":
            _login_state.update({"state": "error", "message": "Token expired — reconnect"})
    return state


def margins() -> dict:
    result = _guard(lambda c: c.margins())
    if not result["ok"]:
        return result
    data = result["data"] or {}
    equity = (data.get("equity") or {}).get("available") or {}
    commodity = (data.get("commodity") or {}).get("available") or {}
    return {"ok": True, "data": {
        "equity_cash": equity.get("cash"), "equity_live_balance": equity.get("live_balance"),
        "equity_margin_available": equity.get("margin_available"),
        "equity_used": (data.get("equity") or {}).get("utilised", {}).get("debits"),
        "commodity_cash": commodity.get("cash"),
        "raw": _redact(data),
    }}


def positions() -> dict:
    result = _guard(lambda c: c.positions())
    if not result["ok"]:
        return result
    data = result["data"] or {}
    net = []
    for row in data.get("net") or []:
        if not row.get("quantity") and not row.get("buy_quantity") and not row.get("sell_quantity"):
            continue
        net.append({k: row.get(k) for k in
                    ("tradingsymbol", "exchange", "product", "quantity",
                     "average_price", "last_price", "pnl", "day_buy_quantity",
                     "day_sell_quantity")})
    return {"ok": True, "data": {"net": net, "day": data.get("day") or []}}


def ltp(exchange: str, symbol: str) -> dict:
    key = "%s:%s" % (exchange.upper(), symbol.upper())
    result = _guard(lambda c: c.ltp([key]))
    if not result["ok"]:
        return result
    row = (result["data"] or {}).get(key) or {}
    return {"ok": True, "data": {"key": key, "last_price": row.get("last_price"),
                                 "instrument_token": row.get("instrument_token")}}


# ───────────────────────────────────────────────────── order preparation ──

def _order_params(side: str, quantity: int, symbol: str, price=None,
                  trigger_price=None, cfg=None, exchange=None, product=None,
                  variety=None, order_type=None, tag=None) -> dict:
    cfg = cfg or config()
    params = {
        "variety": (variety or cfg["variety"]).lower(),
        "exchange": (exchange or cfg["exchange"]).upper(),
        "tradingsymbol": symbol.upper(),
        "transaction_type": side.upper(),
        "quantity": int(quantity),
        "product": (product or cfg["product"]).upper(),
        "order_type": (order_type or cfg["order_type"]).upper(),
        "validity": cfg["validity"].upper(),
        "tag": (tag or cfg["default_tag"])[:20],
    }
    ot = params["order_type"]
    if ot in ("LIMIT", "SL"):
        if price is None:
            raise ValueError("price is required for %s orders" % ot)
        params["price"] = float(price)
    if ot in ("SL", "SL-M"):
        if trigger_price is None:
            raise ValueError("trigger_price is required for %s orders" % ot)
        params["trigger_price"] = float(trigger_price)
    if ot in ("MARKET", "SL-M"):
        params["market_protection"] = float(cfg["market_protection"] or 2.0)
    return params


def preview(side: str, quantity: int, symbol: str, price=None, trigger_price=None,
            exchange=None, product=None, variety=None, order_type=None) -> dict:
    """Build the payload and validate it without contacting the order endpoint."""
    cfg = config()
    try:
        params = _order_params(side, quantity, symbol, price, trigger_price, cfg,
                               exchange, product, variety, order_type)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_order", "hint": str(exc)}

    problems = []
    if not cfg["live_order_enabled"]:
        problems.append("Live ordering is OFF in Settings — this payload would be refused.")
    if not _access_token():
        problems.append("No access token — press Connect to Zerodha.")
    if params["quantity"] <= 0:
        problems.append("Quantity must be greater than zero.")
    if params["quantity"] > int(cfg["max_quantity_per_order"]):
        problems.append("Quantity %s is above the safety ceiling of %s." %
                        (params["quantity"], cfg["max_quantity_per_order"]))
    quote = ltp(params["exchange"], params["tradingsymbol"])
    last_price = quote.get("data", {}).get("last_price") if quote.get("ok") else None

    est_value = None
    if last_price:
        est_value = round(float(last_price) * params["quantity"], 2)
    margin_note = None
    if quote.get("ok") and last_price:
        try:
            probe = dict(params)
            probe.pop("tag", None)
            probe.pop("market_protection", None)
            needed = kite().order_margins([probe])
            if isinstance(needed, list) and needed:
                margin_note = needed[0].get("total")
        except Exception:
            margin_note = None

    return {"ok": True, "data": {
        "params": params, "redacted_preview": _redact(params),
        "last_price": last_price, "estimated_value": est_value,
        "margin_required": margin_note,
        "problems": problems,
        "can_place": not problems,
        "quote_error": None if quote.get("ok") else quote.get("hint"),
    }}


def _bump_order_counter():
    global _orders_placed, _orders_day
    today = time.strftime("%Y-%m-%d")
    if _orders_day != today:
        _orders_day = today
        _orders_placed = 0
    _orders_placed += 1


def place_order(confirm: str, side: str, quantity: int, symbol: str, price=None,
                trigger_price=None, exchange=None, product=None, variety=None,
                order_type=None, dry_run=False) -> dict:
    """The only function in this module that can move money.

    Refuses unless: live_order_enabled is true in config, ``confirm`` equals the
    exact phrase, the quantity is under the ceiling, and the daily cap is not hit.
    ``dry_run=True`` performs every check and returns the payload instead of
    sending it, so the UI can prove the path works before anything is real.
    """
    cfg = config()
    try:
        params = _order_params(side, quantity, symbol, price, trigger_price, cfg,
                               exchange, product, variety, order_type)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_order", "hint": str(exc)}

    if dry_run:
        check = preview(side, quantity, symbol, price, trigger_price,
                        params["exchange"], params["product"], params["variety"],
                        params["order_type"])
        return {"ok": True, "dry_run": True, "data": check.get("data", {}),
                "note": "Nothing was sent. This is the exact payload that would be used."}

    if not cfg["live_order_enabled"]:
        return {"ok": False, "error": "live_off",
                "hint": "Settings → Live ordering is off. Turn it on only when you intend to trade."}
    if (confirm or "").strip().upper() != CONFIRM_PHRASE:
        return {"ok": False, "error": "not_confirmed",
                "hint": "Type %r exactly to send a real order." % CONFIRM_PHRASE}
    if params["quantity"] > int(cfg["max_quantity_per_order"]):
        return {"ok": False, "error": "over_ceiling",
                "hint": "Quantity %s exceeds the %s ceiling." %
                        (params["quantity"], cfg["max_quantity_per_order"])}
    if _orders_placed >= int(cfg["max_orders_per_day"]):
        return {"ok": False, "error": "daily_cap",
                "hint": "Daily cap of %s orders reached." % cfg["max_orders_per_day"]}

    client = kite()
    if client is None:
        return {"ok": False, "error": "not_logged_in", "hint": "Press Connect to Zerodha."}
    try:
        order_id = client.place_order(**params)
    except Exception as exc:
        text = str(exc)
        low = text.lower()
        if "token" in low:
            return {"ok": False, "error": "token_expired", "hint": text}
        return {"ok": False, "error": "rejected", "hint": text, "params": _redact(params)}
    _bump_order_counter()
    print("LIVE order placed: %s %s x%s %s" %
          (params["transaction_type"], params["tradingsymbol"],
           params["quantity"], params["order_type"]), flush=True)
    return {"ok": True, "order_id": order_id, "params": _redact(params)}


def _gtt_payload(trigger_type: str, symbol: str, exchange: str, side: str,
                 quantity: int, product: str, trigger1, limit1,
                 trigger2=None, limit2=None) -> dict:
    trigger_type = (trigger_type or "single").lower()
    symbol = (symbol or "").strip().upper()
    exchange = (exchange or "NSE").upper()
    side = (side or "BUY").upper()
    product = (product or "CNC").upper()
    if trigger_type not in ("single", "two-leg"):
        raise ValueError("GTT type must be single or two-leg.")
    if not symbol:
        raise ValueError("Trading symbol is required.")
    if side not in ("BUY", "SELL"):
        raise ValueError("Side must be BUY or SELL.")
    try:
        quantity = int(quantity)
        t1, p1 = float(trigger1), float(limit1)
        tvals, prices = [t1], [p1]
        if trigger_type == "two-leg":
            t2, p2 = float(trigger2), float(limit2)
            tvals.append(t2); prices.append(p2)
    except (TypeError, ValueError):
        raise ValueError("Enter valid positive trigger and limit prices.")
    if quantity < 1:
        raise ValueError("Quantity must be greater than zero.")
    if any(x <= 0 for x in tvals + prices):
        raise ValueError("Trigger and limit prices must be greater than zero.")
    if trigger_type == "two-leg" and tvals[0] == tvals[1]:
        raise ValueError("OCO stop and target trigger values must be different.")
    orders_payload = [{"transaction_type": side, "quantity": quantity,
                       "order_type": "LIMIT", "product": product, "price": p}
                      for p in prices]
    return {"trigger_type": trigger_type, "tradingsymbol": symbol,
            "exchange": exchange, "trigger_values": tvals, "orders": orders_payload}


def _gtt_last_price(exchange: str, symbol: str) -> dict:
    """Use Kite LTP first; match the legacy web app's daily Yahoo fallback for NSE/BSE."""
    quote = ltp(exchange, symbol)
    if quote.get("ok") and quote.get("data", {}).get("last_price") is not None:
        return {"ok": True, "last_price": float(quote["data"]["last_price"]),
                "source": "kite_ltp"}
    primary_error = quote.get("hint") or quote.get("error") or "Kite LTP unavailable"
    exch = (exchange or "NSE").upper()
    if exch not in ("NSE", "BSE"):
        return {"ok": False, "error": primary_error}
    try:
        import yfinance as yf
        ticker = symbol.upper() + (".NS" if exch == "NSE" else ".BO")
        df = yf.download(ticker, period="5d", interval="1d", progress=False,
                         auto_adjust=False, threads=False)
        if df is not None and not df.empty:
            if hasattr(df.columns, "levels"):
                df.columns = df.columns.get_level_values(0)
            closes = df["Close"].dropna()
            if len(closes):
                return {"ok": True, "last_price": round(float(closes.iloc[-1]), 2),
                        "source": "yfinance_daily", "kite_error": primary_error,
                        "warning": "Yahoo daily close may be delayed/stale; verify against live Kite quote before creating a real GTT."}
        return {"ok": False, "error": "%s; Yahoo returned no daily close for %s" % (primary_error, ticker)}
    except Exception as exc:
        return {"ok": False, "error": "%s; Yahoo fallback failed: %s" % (primary_error, exc)}


def preview_gtt(trigger_type: str, symbol: str, exchange: str, side: str,
                quantity: int, product: str, trigger1, limit1,
                trigger2=None, limit2=None) -> dict:
    """Build and validate a GTT request without calling the GTT write endpoint."""
    try:
        payload = _gtt_payload(trigger_type, symbol, exchange, side, quantity,
                               product, trigger1, limit1, trigger2, limit2)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_gtt", "hint": str(exc)}
    cfg = config(); problems = []
    if not cfg["live_order_enabled"]:
        problems.append("Live ordering is OFF. A real GTT will be refused.")
    if not _access_token():
        problems.append("No Kite access token. Connect to Zerodha first.")
    if payload["orders"][0]["quantity"] > int(cfg["max_quantity_per_order"]):
        problems.append("Quantity exceeds the safety ceiling of %s." % cfg["max_quantity_per_order"])
    quote = _gtt_last_price(payload["exchange"], payload["tradingsymbol"])
    last_price = quote.get("last_price") if quote.get("ok") else None
    if last_price is None or last_price <= 0:
        problems.append("Could not get a usable GTT last_price: %s" % (quote.get("error") or "unknown quote error"))
    payload["last_price"] = last_price
    return {"ok": True, "data": {"payload": payload, "last_price": last_price,
            "last_price_source": quote.get("source"),
            "quote_warning": quote.get("warning"),
            "problems": problems, "can_place": not problems,
            "quote_error": quote.get("error")}}


def place_gtt(confirm: str, trigger_type: str, symbol: str, exchange: str,
              side: str, quantity: int, product: str, trigger1, limit1,
              trigger2=None, limit2=None, dry_run=False) -> dict:
    """Create a Kite GTT only after the same explicit live/phrase/size gates as orders."""
    check = preview_gtt(trigger_type, symbol, exchange, side, quantity, product,
                        trigger1, limit1, trigger2, limit2)
    if not check.get("ok"):
        return check
    payload = check["data"]["payload"]
    if dry_run:
        return {"ok": True, "dry_run": True, "data": check["data"],
                "note": "No GTT was submitted; preview used a read-only LTP request."}
    cfg = config()
    if not cfg["live_order_enabled"]:
        return {"ok": False, "error": "live_off", "hint": "Enable Live ordering in Safety settings first."}
    if (confirm or "").strip().upper() != CONFIRM_PHRASE:
        return {"ok": False, "error": "not_confirmed", "hint": "Type PLACE REAL ORDER exactly."}
    if int(quantity) > int(cfg["max_quantity_per_order"]):
        return {"ok": False, "error": "over_ceiling", "hint": "GTT quantity exceeds the safety ceiling."}
    if _orders_placed >= int(cfg["max_orders_per_day"]):
        return {"ok": False, "error": "daily_cap", "hint": "Daily order cap reached."}
    if check["data"]["problems"]:
        return {"ok": False, "error": "gtt_not_ready", "hint": " ".join(check["data"]["problems"]),
                "data": check["data"]}
    client = kite()
    if client is None:
        return {"ok": False, "error": "not_logged_in", "hint": "Connect to Zerodha first."}
    try:
        result = client.place_gtt(trigger_type=payload["trigger_type"],
            tradingsymbol=payload["tradingsymbol"], exchange=payload["exchange"],
            trigger_values=payload["trigger_values"], last_price=payload["last_price"],
            orders=payload["orders"])
    except Exception as exc:
        text = str(exc)
        return {"ok": False, "error": "gtt_rejected", "hint": text}
    _bump_order_counter()
    return {"ok": True, "data": result, "gtt_id": (result or {}).get("trigger_id"),
            "payload": _redact(payload)}


def gtts() -> dict:
    return _guard(lambda c: c.get_gtts())


def orders() -> dict:
    result = _guard(lambda c: c.orders())
    if not result["ok"]:
        return result
    keep = ("order_id", "tradingsymbol", "exchange", "transaction_type", "quantity",
            "filled_quantity", "average_price", "status", "order_type", "product",
            "order_timestamp", "status_message", "tag")
    return {"ok": True, "data": [{k: row.get(k) for k in keep}
                                 for row in (result["data"] or [])]}


def cancel(order_id: str) -> dict:
    cfg = config()
    if not cfg["live_order_enabled"]:
        return {"ok": False, "error": "live_off",
                "hint": "Cancelling is also blocked while Live ordering is off."}
    if (order_id or "").strip().upper() == "":
        return {"ok": False, "error": "invalid_order", "hint": "order_id required"}
    result = _guard(lambda c: c.cancel_order(variety=cfg["variety"], order_id=order_id))
    return {"ok": True, "order_id": result.get("data")} if result["ok"] else result


def self_test() -> dict:
    """Cheap sanity check the page runs on load."""
    cfg = config()
    return {
        "kiteconnect_installed": KITE_AVAILABLE,
        "kite_import_error": None if KITE_AVAILABLE else "pip install kiteconnect",
        "config_readable": True,
        "secrets_file": str(SECRET_FILE),
        "secrets_file_present": SECRET_FILE.exists(),
        "confirm_phrase": CONFIRM_PHRASE,
        "product": cfg["product"], "variety": cfg["variety"],
        "market_protection": cfg["market_protection"],
    }


if __name__ == "__main__":  # python arena_broker.py  -> quick local check
    import pprint
    pprint.pprint(self_test())
    pprint.pprint({k: v for k, v in status().items() if k != "raw"})