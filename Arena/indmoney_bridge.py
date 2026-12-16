"""INDstocks/INDmoney REST bridge for Arena. Secrets stay in an ignored 0600 JSON file."""
from __future__ import annotations
import json, os, time, urllib.error, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = Path(os.getenv('INDMONEY_CONFIG', HERE / 'indmoney_config.json'))
SECRETS = Path(os.getenv('INDMONEY_SECRETS', HERE / 'indmoney_secrets.json'))
API = 'https://api.indstocks.com'
TOKEN_API = 'https://api.indmoney.com/generate/token'
CONFIRM = 'PLACE REAL ORDER'
DEFAULTS = {'live_order_enabled': False, 'max_quantity_per_order': 5, 'max_orders_per_day': 3,
            'exchange': 'NSE', 'segment': 'EQUITY', 'product': 'CNC', 'order_type': 'LIMIT',
            'validity': 'DAY', 'algo_id_nse': '99999', 'algo_id_bse': '9999999999999999',
            'base_url': API}

def _read(path):
    try: return json.loads(path.read_text() or '{}') if path.exists() else {}
    except Exception: return {}

def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True); tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(data, indent=2)); os.replace(tmp, path)
    if path == SECRETS:
        try: os.chmod(path, 0o600)
        except OSError: pass

def config():
    c=dict(DEFAULTS); c.update(_read(CONFIG)); return c

def save_config(values):
    allowed=set(DEFAULTS)-{'base_url'}; out=_read(CONFIG)
    for k,v in (values or {}).items():
        if k not in allowed: continue
        if k in ('live_order_enabled',): v = str(v).lower() in ('1','true','yes','on')
        elif k in ('max_quantity_per_order','max_orders_per_day'):
            try: v=int(v)
            except (TypeError,ValueError): continue
        out[k]=v
    _write(CONFIG,out); return config()

def save_secrets(**values):
    s=_read(SECRETS)
    allowed={'client_id','mpin','totp_secret','access_token'}
    for k,v in values.items():
        if k in allowed and str(v or '').strip(): s[k]=str(v).strip()
    _write(SECRETS,s)
    return {'client_id_set':bool(s.get('client_id')),'mpin_set':bool(s.get('mpin')),
            'totp_secret_set':bool(s.get('totp_secret')),'access_token_set':bool(s.get('access_token'))}

def _request(url, method='GET', body=None, token=None, headers=None):
    h={'Content-Type':'application/json','Accept':'application/json'}; h.update(headers or {})
    if token: h['Authorization']=token
    data=json.dumps(body).encode() if body is not None else None
    req=urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw=r.read().decode(); return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw=e.read().decode(errors='replace')
        try: payload=json.loads(raw)
        except Exception: payload={'message':raw[:1000]}
        return e.code,payload
    except Exception as e: return 0, {'message':str(e)[:500]}

def generate_token(totp):
    s=_read(SECRETS)
    if not all(s.get(k) for k in ('client_id','mpin')): return {'ok':False,'error':'missing_totp_credentials'}
    if not (str(totp).isdigit() and len(str(totp)) == 6): return {'ok':False,'error':'totp_must_be_six_digits'}
    status,data=_request(TOKEN_API,'POST',{'mpin':s['mpin'],'totp':str(totp)},headers={'x-api-key':s['client_id']})
    token=data.get('token') or (data.get('data') or {}).get('token')
    if status < 200 or status >= 300 or not token: return {'ok':False,'error':'token_generation_failed','http_status':status,'details':data}
    s['access_token']=token; s['token_saved_at']=time.strftime('%Y-%m-%d %H:%M:%S'); _write(SECRETS,s)
    return {'ok':True,'token_saved':True,'message':'Token saved securely. Never shown in the page.'}

def _token(): return (_read(SECRETS).get('access_token') or '').strip()
def _api(path, method='GET', body=None):
    if not _token(): return {'ok':False,'error':'not_logged_in','message':'Save an access token or generate one with TOTP.'}
    status,data=_request(config()['base_url'].rstrip('/')+path,method,body,token=_token())
    return {'ok':200 <= status < 300,'http_status':status,'data':data,
            'error':'token_expired' if status in (401,403) else ('api_error' if status else 'network_error')}

def status():
    s=_read(SECRETS); c=config()
    return {'connected':bool(_token()),'client_id_set':bool(s.get('client_id')),
            'totp_ready':bool(s.get('client_id') and s.get('mpin')),
            'token_saved_at':s.get('token_saved_at',''),'live_order_enabled':bool(c['live_order_enabled']),
            'max_quantity_per_order':c['max_quantity_per_order'],'api_base':c['base_url']}

def profile(): return _api('/user/profile')
def funds(): return _api('/funds')
def holdings(): return _api('/portfolio/holdings')
def positions(): return _api('/portfolio/positions')
def orders(): return _api('/order-book')

def preview(order):
    c=config(); exchange=(order.get('exchange') or c['exchange']).upper()
    try: qty=int(order.get('qty') or 0)
    except Exception: return {'ok':False,'error':'bad_quantity'}
    typ=(order.get('order_type') or c['order_type']).upper()
    try: price=float(order.get('limit_price') or 0)
    except Exception: price=0
    if qty < 1: return {'ok':False,'error':'quantity_must_be_positive'}
    if not order.get('security_id'): return {'ok':False,'error':'security_id_required'}
    if typ=='LIMIT' and price <= 0: return {'ok':False,'error':'limit_price_required'}
    body={'txn_type':(order.get('txn_type') or 'BUY').upper(),'exchange':exchange,
          'segment':(order.get('segment') or c['segment']).upper(),
          'security_id':str(order['security_id']),'qty':qty,'order_type':typ,
          'validity':(order.get('validity') or c['validity']).upper(),
          'product':(order.get('product') or c['product']).upper(),
          'is_amo':bool(order.get('is_amo',False)),
          'algo_id': c['algo_id_bse'] if exchange=='BSE' else c['algo_id_nse']}
    if typ=='LIMIT': body['limit_price']=price
    if order.get('remarks'): body['remarks']=str(order['remarks'])[:100]
    return {'ok':True,'preview':body,'warning':'INDmoney API calls are live. MARKET orders are converted to LIMIT at live price.'}

def place_order(order, confirm='', dry_run=False):
    p=preview(order)
    if not p.get('ok'): return p
    if dry_run: return {'ok':True,'dry_run':True,'preview':p['preview']}
    c=config(); q=p['preview']['qty']
    if not c['live_order_enabled']: return {'ok':False,'error':'live_off','message':'Enable the explicit INDmoney live-order switch first.'}
    if confirm != CONFIRM: return {'ok':False,'error':'not_confirmed','message':'Type PLACE REAL ORDER exactly.'}
    if q > int(c['max_quantity_per_order']): return {'ok':False,'error':'over_ceiling','max_quantity':c['max_quantity_per_order']}
    # Fail closed if daily budget is reached; count successful submissions only.
    state=_read(CONFIG); today=time.strftime('%Y-%m-%d'); count=int(state.get('orders_day_count',0)) if state.get('orders_day')==today else 0
    if count >= int(c['max_orders_per_day']): return {'ok':False,'error':'daily_order_cap','max_orders':c['max_orders_per_day']}
    result=_api('/order','POST',p['preview'])
    if result.get('ok'):
        state.update({'orders_day':today,'orders_day_count':count+1}); _write(CONFIG,state)
    return result

def cancel(order_id, segment='EQUITY'):
    return _api('/order/cancel','POST',{'order_id':str(order_id),'segment':segment})