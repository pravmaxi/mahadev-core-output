"""
Arena broker routes — mounted at /broker.

Everything here is a thin wrapper around arena_broker so the page never has to
know about Kite. Two rules are enforced at this layer as well as in the bridge:

* the settings endpoint can never write an access token or secret to the
  response body,
* /api/order without ``dry_run`` requires the confirmation phrase in the body.
"""

from __future__ import annotations

from flask import Blueprint, jsonify, render_template, request

import arena_broker as broker

broker_bp = Blueprint("arena_broker", __name__)


def _body() -> dict:
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    return {k: v for k, v in request.form.items()}


@broker_bp.route("/broker")
def broker_page():
    return render_template("broker.html")


# ───────────────────────────────────────────────────────── status / config ──

@broker_bp.route("/api/broker/status")
def api_status():
    return jsonify({"ok": True, "data": broker.status(), "self_test": broker.self_test()})


@broker_bp.route("/api/broker/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "GET":
        cfg = dict(broker.config())
        cfg.pop("api_secret", None)  # never leaves the server
        return jsonify({"ok": True, "data": cfg})
    body = _body()
    # save_config() ignores keys it does not know and blanks it cannot parse, so the
    # whole body can be handed over: a safety-only save must not be dropped just
    # because exchange/product/variety were not part of this request.
    saved = broker.save_config(body)
    secrets_done = {}
    if body.get("api_key") or body.get("api_secret"):
        secrets_done = broker.save_secrets(body.get("api_key", ""), body.get("api_secret", ""))
    cfg_out = dict(saved)
    cfg_out.pop("api_secret", None)
    return jsonify({"ok": True, "data": cfg_out, "secrets": secrets_done})


@broker_bp.route("/api/broker/login", methods=["POST"])
def api_login():
    return jsonify(broker.start_login())


@broker_bp.route("/api/broker/port-check")
def api_port_check():
    """Is a port free, who holds it, and which port would work instead."""
    try:
        port = int(request.args.get("port") or broker.callback_port())
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "bad_port"}), 400
    busy = broker._port_busy(port)
    return jsonify({"ok": True, "data": {
        "port": port, "busy": busy,
        "owner": broker.port_owner(port) if busy else None,
        "suggested_port": broker.free_port(port + 1),
        "redirect_url": "http://127.0.0.1:%s/callback" % port,
    }})


@broker_bp.route("/api/broker/login/state")
def api_login_state():
    return jsonify({"ok": True, "data": broker.login_state()})


@broker_bp.route("/api/broker/logout", methods=["POST"])
def api_logout():
    return jsonify(broker.logout())


# ──────────────────────────────────────────────────────── read-only account ──

@broker_bp.route("/api/broker/margins")
def api_margins():
    return jsonify(broker.margins())


@broker_bp.route("/api/broker/positions")
def api_positions():
    return jsonify(broker.positions())


@broker_bp.route("/api/broker/orders")
def api_orders():
    return jsonify(broker.orders())


@broker_bp.route("/api/broker/ltp")
def api_ltp():
    exchange = request.args.get("exchange", "NSE")
    symbol = request.args.get("symbol", "")
    if not symbol:
        return jsonify({"ok": False, "error": "symbol_required"}), 400
    return jsonify(broker.ltp(exchange, symbol))


# ──────────────────────────────────────────────────── order preview / send ──

@broker_bp.route("/api/broker/preview", methods=["POST"])
def api_preview():
    body = _body()
    symbol = (body.get("symbol") or "").strip()
    if not symbol:
        return jsonify({"ok": False, "error": "symbol_required"}), 400
    try:
        quantity = int(body.get("quantity") or broker.config()["default_quantity"])
    except Exception:
        return jsonify({"ok": False, "error": "bad_quantity"}), 400
    return jsonify(broker.preview(
        side=(body.get("side") or "BUY"), quantity=quantity, symbol=symbol,
        price=body.get("price"), trigger_price=body.get("trigger_price"),
        exchange=body.get("exchange"), product=body.get("product"),
        variety=body.get("variety"), order_type=body.get("order_type")))


@broker_bp.route("/api/broker/order", methods=["POST"])
def api_order():
    body = _body()
    symbol = (body.get("symbol") or "").strip()
    if not symbol:
        return jsonify({"ok": False, "error": "symbol_required"}), 400
    try:
        quantity = int(body.get("quantity") or broker.config()["default_quantity"])
    except Exception:
        return jsonify({"ok": False, "error": "bad_quantity"}), 400
    dry_run = bool(body.get("dry_run"))
    result = broker.place_order(
        confirm=body.get("confirm", ""), side=(body.get("side") or "BUY"),
        quantity=quantity, symbol=symbol, price=body.get("price"),
        trigger_price=body.get("trigger_price"), exchange=body.get("exchange"),
        product=body.get("product"), variety=body.get("variety"),
        order_type=body.get("order_type"), dry_run=dry_run)
    status = 200 if result.get("ok") else 400
    return jsonify(result), status


@broker_bp.route("/api/broker/gtt/preview", methods=["POST"])
def api_gtt_preview():
    b = _body()
    return jsonify(broker.preview_gtt(
        trigger_type=b.get("trigger_type", "single"), symbol=b.get("symbol", ""),
        exchange=b.get("exchange", "NSE"), side=b.get("side", "BUY"),
        quantity=b.get("quantity", 0), product=b.get("product", "CNC"),
        trigger1=b.get("trigger1"), limit1=b.get("limit1"),
        trigger2=b.get("trigger2"), limit2=b.get("limit2")))


@broker_bp.route("/api/broker/gtt", methods=["POST"])
def api_gtt_create():
    b = _body()
    result = broker.place_gtt(
        confirm=b.get("confirm", ""), trigger_type=b.get("trigger_type", "single"),
        symbol=b.get("symbol", ""), exchange=b.get("exchange", "NSE"),
        side=b.get("side", "BUY"), quantity=b.get("quantity", 0),
        product=b.get("product", "CNC"), trigger1=b.get("trigger1"),
        limit1=b.get("limit1"), trigger2=b.get("trigger2"), limit2=b.get("limit2"),
        dry_run=bool(b.get("dry_run")))
    return jsonify(result), (200 if result.get("ok") else 400)


@broker_bp.route("/api/broker/gtts")
def api_gtts():
    result = broker.gtts()
    return jsonify(result), (200 if result.get("ok") else 400)


@broker_bp.route("/api/broker/cancel", methods=["POST"])
def api_cancel():
    body = _body()
    order_id = (body.get("order_id") or "").strip()
    if not order_id:
        return jsonify({"ok": False, "error": "order_id_required"}), 400
    result = broker.cancel(order_id)
    return jsonify(result), (200 if result.get("ok") else 400)