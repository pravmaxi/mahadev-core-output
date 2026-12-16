"""Optional Flask blueprint for INDstocks. Register at /indmoney."""
from flask import Blueprint, jsonify, request, render_template
import indmoney_bridge as bridge
indmoney_bp=Blueprint('indmoney',__name__)

def body():
    value=request.get_json(silent=True)
    return value if isinstance(value,dict) else request.form.to_dict()

@indmoney_bp.get('/broker')
def page(): return render_template('indmoney_broker.html')
@indmoney_bp.get('/api/status')
def api_status(): return jsonify({'ok':True,'data':bridge.status()})
@indmoney_bp.route('/api/settings',methods=['GET','POST'])
def settings():
    if request.method=='GET': return jsonify({'ok':True,'data':bridge.config(),'status':bridge.status()})
    b=body(); c=bridge.save_config(b)
    secrets=bridge.save_secrets(client_id=b.get('client_id',''),mpin=b.get('mpin',''),access_token=b.get('access_token',''))
    c.pop('base_url',None)
    return jsonify({'ok':True,'data':c,'secrets':secrets})
@indmoney_bp.post('/api/token')
def token(): return jsonify(bridge.generate_token(body().get('totp','')))
@indmoney_bp.get('/api/profile')
def profile():
    r=bridge.profile(); return jsonify(r),(200 if r.get('ok') else 400)
@indmoney_bp.get('/api/funds')
def funds():
    r=bridge.funds(); return jsonify(r),(200 if r.get('ok') else 400)
@indmoney_bp.get('/api/holdings')
def holdings():
    r=bridge.holdings(); return jsonify(r),(200 if r.get('ok') else 400)
@indmoney_bp.get('/api/positions')
def positions():
    r=bridge.positions(); return jsonify(r),(200 if r.get('ok') else 400)
@indmoney_bp.get('/api/orders')
def orders():
    r=bridge.orders(); return jsonify(r),(200 if r.get('ok') else 400)
@indmoney_bp.post('/api/preview')
def preview():
    r=bridge.preview(body()); return jsonify(r),(200 if r.get('ok') else 400)
@indmoney_bp.post('/api/order')
def order():
    b=body(); r=bridge.place_order(b,b.get('confirm',''),bool(b.get('dry_run')))
    return jsonify(r),(200 if r.get('ok') else 400)
@indmoney_bp.post('/api/cancel')
def cancel():
    b=body(); r=bridge.cancel(b.get('order_id',''),b.get('segment','EQUITY'))
    return jsonify(r),(200 if r.get('ok') else 400)