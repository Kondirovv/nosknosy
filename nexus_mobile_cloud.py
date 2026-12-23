"""Additive encrypted cache routes. No Evotor calls and no plaintext data at rest."""
from nexus_auth import secure_equal
import os, json, base64, hashlib, hmac, time, urllib.request, urllib.parse, threading
from flask import request, jsonify, Response
from datetime import datetime, timezone

NS='nexus:mobile-cloud:v1:'
LIMIT={'live':400_000,'reports':2_000_000}
TTL={'live':86400,'reports':172800}
INTERVAL={'live':100,'reports':3600}

def validate(kind,obj,now=None):
    now=int(time.time()) if now is None else now
    if kind not in LIMIT or not isinstance(obj,dict) or set(obj)!={'v','kind','created','expires','salt','nonce','cipher'}:
        raise ValueError('invalid envelope')
    if obj['v']!=1 or obj['kind']!=kind or type(obj['created']) is not int or type(obj['expires']) is not int:
        raise ValueError('invalid type')
    if not now-300<=obj['created']<=now+30 or not 0<obj['expires']-obj['created']<=TTL[kind]:
        raise ValueError('invalid date')
    vals={k:base64.b64decode(obj[k],validate=True) for k in ('salt','nonce','cipher')}
    if len(vals['salt'])!=16 or len(vals['nonce'])!=12 or not 16<=len(vals['cipher'])<=LIMIT[kind]:
        raise ValueError('invalid size')
    return obj

def redis_command(*args):
    url=os.getenv('NEXUS_MOBILE_REDIS_REST_URL',''); token=os.getenv('NEXUS_MOBILE_REDIS_REST_TOKEN','')
    p=urllib.parse.urlparse(url)
    if p.scheme!='https' or not p.hostname or not p.hostname.endswith('.upstash.io') or p.username or p.password or p.path not in ('','/') or p.query or p.fragment or not token:
        raise ValueError('unconfigured')
    req=urllib.request.Request(url.rstrip('/')+'/',data=json.dumps(list(args)).encode(),headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'},method='POST')
    # Disable redirect to avoid credential exfiltration.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):return None
    with urllib.request.build_opener(NoRedirect()).open(req,timeout=8) as r:
        out=json.loads(r.read(3_000_000))
    if 'error' in out:raise ValueError('cache unavailable')
    return out['result']

def register(app,authenticate,command=redis_command):
    lock=threading.Lock()
    def safe(payload,status):
        r=jsonify(payload);r.status_code=status;r.headers['Cache-Control']='no-store, private';r.headers['X-Content-Type-Options']='nosniff';r.headers['Referrer-Policy']='no-referrer';return r
    def enabled():
        key=os.getenv('NEXUS_MOBILE_UPLOAD_SHA256','')
        return os.getenv('NEXUS_MOBILE_CLOUD_ENABLED')=='1'
    @app.route('/mobile-cloud/v1/cache/<kind>',methods=['GET','POST'])
    def mobile_cloud_cache(kind):
        if kind not in LIMIT or not enabled() or os.getenv('NEXUS_MOBILE_LEGACY_ENABLED')!='1':return safe({'error':'unavailable'},404)
        if request.method=='GET':
            if not authenticate():return safe({'error':'login_required'},401)
            try:
                length=command('STRLEN',NS+kind)
                if not length:return safe({'error':'snapshot_unavailable'},503)
                if type(length) is not int or length>LIMIT[kind]*2:return safe({'error':'snapshot_unavailable'},503)
                # Charge actual stored bytes conservatively before reading. Namespace budgets survive process restarts.
                stamp=datetime.now(timezone.utc).strftime('%Y-%m-%d')
                charged=length+4096
                day=NS+'read-day:'+stamp;month=NS+'read-month:'+stamp[:7]
                daily=command('INCRBY',day,charged);command('EXPIRE',day,172800)
                monthly=command('INCRBY',month,charged);command('EXPIRE',month,3456000)
                if daily>24_000_000 or monthly>600_000_000:return safe({'error':'budget_exhausted'},429)
                value=command('GET',NS+kind)
                if not value:return safe({'error':'snapshot_unavailable'},503)
                result=json.loads(value)
                if result['expires']<=int(time.time()):return safe({'error':'snapshot_expired'},503)
                etag=hashlib.sha256(value.encode()).hexdigest()
                if request.if_none_match.contains(etag):r=Response(status=304);r.headers['Cache-Control']='no-store, private'
                else:r=safe(result,200)
                r.set_etag(etag);return r
            except (OSError,ValueError,KeyError):return safe({'error':'snapshot_unavailable'},503)
        # Machine endpoint, not cookie-authenticated. Never accept browser-origin uploads.
        if not os.getenv('NEXUS_MOBILE_UPLOAD_SHA256') or request.headers.get('Origin') or request.headers.get('Sec-Fetch-Site'):return safe({'error':'forbidden'},403)
        auth=request.headers.get('Authorization','')
        if not auth.startswith('Bearer ') or len(auth)>256 or not secure_equal(hashlib.sha256(auth[7:].encode()).hexdigest(),os.getenv('NEXUS_MOBILE_UPLOAD_SHA256','')):
            return safe({'error':'forbidden'},403)
        if request.mimetype!='application/json' or request.content_length is None or not 0<request.content_length<=LIMIT[kind]*2:
            return safe({'error':'bad_body'},400)
        try: obj=validate(kind,request.get_json(silent=True))
        except (ValueError,TypeError,KeyError):return safe({'error':'bad_envelope'},400)
        try:
            # Serial single-worker production; persistent rate gate/lease prevents concurrent writes and replay.
            with lock:
                old=command('GET',NS+kind)
                if old and obj['created']<=json.loads(old)['created']:return safe({'error':'older_or_replay'},409)
                gate=command('SET',NS+kind+':rate','1','NX','EX',INTERVAL[kind])
                if gate!='OK':return safe({'error':'rate_limit'},429)
                if command('SET',NS+kind,json.dumps(obj,separators=(',',':')),'EX',max(1,obj['expires']-int(time.time())))!='OK':
                    raise ValueError('cache write did not confirm')
            return safe({'stored':True},200)
        except (OSError,ValueError,KeyError):return safe({'error':'cache_unavailable'},503)

    from pathlib import Path
    from flask import send_from_directory
    assets=Path(__file__).resolve().parent/'mobile_cloud_assets'
    public={'index.html','app.css','app.js','cloud_adapter.js','manifest.webmanifest','sw.js','icon-192.png','icon-512.png','zxing.min.js','zxing-license.txt'}
    @app.route('/mobile-cloud/',defaults={'name':'index.html'})
    @app.route('/mobile-cloud/<name>')
    def mobile_cloud_asset(name):
        if not enabled() or name not in public:return safe({'error':'unavailable'},404)
        r=send_from_directory(assets,'ZXING-LICENSE.txt' if name=='zxing-license.txt' else name,conditional=True)
        r.headers['Cache-Control']='public, max-age=0, must-revalidate'
        r.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; media-src 'self' blob:; object-src 'none'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        r.headers['X-Content-Type-Options']='nosniff';r.headers['Referrer-Policy']='no-referrer'
        r.headers['Permissions-Policy']='camera=(self), microphone=(), geolocation=()'
        return r
