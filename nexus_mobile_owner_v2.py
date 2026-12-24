"""Mobile V2 owner enrollment, independent authentication and encrypted-only cache.
Public/private key generated on phone; server never receives owner password or private key.
"""
from nexus_auth import secure_equal
import base64,hashlib,hmac,json,os,secrets,time,threading
from datetime import datetime,timezone
from collections import deque
from urllib.parse import urlparse
from flask import request,session,jsonify,Response
from nexus_mobile_cloud import redis_command

NS='nexus:mobile-cloud:v2:'
LIMIT={'live':400_000,'reports':2_000_000}
TTL={'live':86400,'reports':172800}
COOKIE='nexus_mobile_v2'
SESSION_IDLE=48*3600
SESSION_ABSOLUTE=7*86400
def b64(value,n=None,maxlen=6000):
    if not isinstance(value,str) or len(value)>maxlen:raise ValueError('invalid length')
    data=base64.b64decode(value,validate=True)
    if n is not None and len(data)!=n:raise ValueError('invalid size')
    return data
def encode(data):return base64.b64encode(data).decode('ascii')
def tlv(data,tag):
    if len(data)<2 or data[0]!=tag:raise ValueError('invalid DER tag')
    i=2;n=data[1]
    if n&128:
        count=n&127
        if not 1<=count<=3 or len(data)<i+count or not data[i]:raise ValueError('invalid DER length')
        n=int.from_bytes(data[i:i+count],'big');i+=count
        if n<128:raise ValueError('noncanonical DER')
    if i+n>len(data):raise ValueError('invalid DER body')
    return data[i:i+n],data[i+n:]
def fingerprint(public):
    raw=b64(public,maxlen=800);outer,rest=tlv(raw,48)
    if rest or not outer.startswith(bytes.fromhex('300d06092a864886f70d0101010500')):raise ValueError('RSA key required')
    bits,rest=tlv(outer[15:],3)
    if rest or not bits or bits[0]!=0:raise ValueError('invalid RSA bit string')
    seq,rest=tlv(bits[1:],48)
    if rest:raise ValueError('invalid RSA sequence')
    mod,tail=tlv(seq,2);exp,tail=tlv(tail,2)
    if tail or len(mod)!=385 or mod[0]!=0 or mod[1]<128 or exp!=b'\x01\x00\x01' or int.from_bytes(mod,'big').bit_length()!=3072:raise ValueError('RSA-3072/65537 required')
    return hashlib.sha256(raw).hexdigest()
def verifier(proof,salt):return hashlib.scrypt(proof,salt=salt,n=16384,r=8,p=1,dklen=32).hex()
def enabled():
    origin=os.getenv('NEXUS_MOBILE_ORIGIN','')
    p=urlparse(origin)
    return os.getenv('NEXUS_MOBILE_CLOUD_ENABLED')=='1' and p.scheme=='https' and bool(p.hostname) and not p.username and not p.password and p.path=='' and not p.query and not p.fragment
def strong_bootstrap():
    # Check existing deployment secret only in-process; never reveal it or change it.
    key=os.getenv('NEXUS_STOCK_ADMIN_KEY','')
    return len(key)>=32 and len(set(key))>=12
def owner_record(body):
    if not isinstance(body,dict) or set(body)!={'public','wrapped','wrap_salt','wrap_nonce','auth_salt','auth_proof'}:raise ValueError('invalid fields')
    fp=fingerprint(body['public'])
    wrapped=b64(body['wrapped'],maxlen=6000)
    if not 1200<=len(wrapped)<=3500:raise ValueError('invalid wrapped key')
    b64(body['wrap_salt'],16);b64(body['wrap_nonce'],12);b64(body['auth_salt'],16)
    proof=b64(body['auth_proof'],32);salt=secrets.token_bytes(16)
    return {'v':2,'public':body['public'],'wrapped':body['wrapped'],'wrap_salt':body['wrap_salt'],'wrap_nonce':body['wrap_nonce'],'auth_salt':body['auth_salt'],'fingerprint':fp,'verify_salt':encode(salt),'verify_hash':verifier(proof,salt),'generation':secrets.token_hex(16),'created':int(time.time())}
def valid_envelope(kind,e,fp,now):
    if not isinstance(e,dict) or set(e)!={'v','kind','created','expires','fingerprint','nonce','wrapped_key','cipher'} or e['v']!=2 or e['kind']!=kind or not secure_equal(str(e['fingerprint']),fp):raise ValueError('wrong owner')
    if type(e['created']) is not int or type(e['expires']) is not int or e['created']>now+30 or e['expires']<=now or not 0<e['expires']-e['created']<=TTL[kind]:raise ValueError('expired')
    b64(e['nonce'],12);b64(e['wrapped_key'],384,maxlen=600)
    if not 16<=len(b64(e['cipher'],maxlen=LIMIT[kind]*2))<=LIMIT[kind]:raise ValueError('size')
    return e

def register_v2(app,authenticate,command=redis_command):
    lock=threading.RLock();hits={}
    def safe(payload,status=200):
        r=jsonify(payload);r.status_code=status;r.headers['Cache-Control']='no-store, private';r.headers['X-Content-Type-Options']='nosniff';r.headers['Referrer-Policy']='no-referrer';return r
    def throttle(key,limit,window):
        now=time.monotonic()
        with lock:
            if len(hits)>1000:
                for k,q in list(hits.items()):
                    if not q or q[-1]<now-3600:hits.pop(k,None)
                if len(hits)>1000:return False
            q=hits.setdefault(key,deque())
            while q and q[0]<=now-window:q.popleft()
            if len(q)>=limit:return False
            q.append(now);return True
    def gate():
        if not enabled() or request.host!=urlparse(os.environ['NEXUS_MOBILE_ORIGIN']).netloc:return safe({'error':'unavailable'},404)
        if not throttle(('global',),240,60) or not throttle(('ip',request.remote_addr),120,60):return safe({'error':'rate_limit'},429)
    def post_body():
        if request.headers.get('Origin')!=os.getenv('NEXUS_MOBILE_ORIGIN') or request.headers.get('X-Nexus-Request')!='1' or request.mimetype!='application/json' or request.content_length is None or not 0<request.content_length<=12000:
            raise PermissionError('origin')
        body=request.get_json(silent=True)
        if not isinstance(body,dict):raise ValueError('body')
        return body
    def admin_ok():return bool(strong_bootstrap() and authenticate())
    def admin_csrf():
        wanted=session.get('nexus_mobile_admin_csrf','');supplied=request.headers.get('X-CSRF-Token','')
        return admin_ok() and bool(wanted) and secure_equal(wanted,supplied)
    def get_owner():
        raw=command('GET',NS+'owner')
        if not raw:return None
        o=json.loads(raw)
        if o.get('v')!=2 or not secure_equal(fingerprint(o['public']),o['fingerprint']):raise ValueError('invalid owner record')
        return o
    def has_mobile_cookie():
        t=request.cookies.get(COOKIE,'')
        return len(t)==43 and all(c.isalnum() or c in '-_' for c in t)
    def get_session(owner,renew=True):
        token=request.cookies.get(COOKIE,'')
        if not owner or len(token)!=43:return None
        key=NS+'session:'+hashlib.sha256(token.encode()).hexdigest()
        raw=command('GET',key)
        if not raw:return None
        s=json.loads(raw);now=int(time.time())
        if s['generation']!=owner['generation'] or now>=s['created']+SESSION_ABSOLUTE or now>=s['seen']+SESSION_IDLE:
            command('DEL',key);return None
        if renew and now-s['seen']>=60:
            s['seen']=now
            if command('SET',key,json.dumps(s,separators=(',',':')),'XX','EX',min(SESSION_IDLE,s['created']+SESSION_ABSOLUTE-now))!='OK':return None
        return key,s
    @app.get('/mobile-cloud/v2/status')
    def mobile_v2_status():
        err=gate()
        if err:return err
        try:
            admin=admin_ok()
            if not admin and not throttle(('public-status',),30,3600):return safe({'error':'try_later'},429)
            o=get_owner()
            r={'enrolled':bool(o),'can_enroll':admin and not bool(o),'can_admin':admin}
            if o:r.update(auth_salt=o['auth_salt'],fingerprint=o['fingerprint'])
            if admin:
                if not session.get('nexus_mobile_admin_csrf'):session['nexus_mobile_admin_csrf']=secrets.token_urlsafe(32)
                r['csrf']=session['nexus_mobile_admin_csrf']
            return safe(r)
        except (OSError,ValueError,KeyError,TypeError):return safe({'error':'cache_unavailable'},503)
    @app.post('/mobile-cloud/v2/enroll')
    def mobile_v2_enroll():
        err=gate()
        if err:return err
        if not admin_csrf():return safe({'error':'forbidden'},403)
        if not throttle(('enroll',),3,900):return safe({'error':'rate_limit'},429)
        try:
            body=post_body();o=owner_record(body)
            with lock:
                if command('SET',NS+'owner',json.dumps(o,separators=(',',':')),'NX')!='OK':return safe({'error':'already_enrolled'},409)
            session.pop('nexus_mobile_admin_csrf',None)
            return safe({'fingerprint':o['fingerprint']})
        except PermissionError:return safe({'error':'forbidden'},403)
        except (ValueError,TypeError,KeyError):return safe({'error':'invalid_enrollment'},400)
        except OSError:return safe({'error':'cache_unavailable'},503)
    @app.post('/mobile-cloud/v2/login')
    def mobile_v2_login():
        err=gate()
        if err:return err
        if not throttle(('login-global',),15,3600) or not throttle(('login',request.remote_addr),5,900):return safe({'error':'try_later'},429)
        try:
            body=post_body()
            if set(body)!={'auth_proof'}:raise ValueError('invalid fields')
            proof=b64(body['auth_proof'],32)
            attempts=command('INCR',NS+'login-attempt')
            if attempts==1:command('EXPIRE',NS+'login-attempt',900)
            if attempts>5:return safe({'error':'try_later'},429)
            o=get_owner()
            if not o or not secure_equal(verifier(proof,b64(o['verify_salt'],16)),o['verify_hash']):return safe({'error':'bad_password'},401)
            command('DEL',NS+'login-attempt')
            old=get_session(o,False)
            if old:command('DEL',old[0])
            token=secrets.token_urlsafe(32);csrf=secrets.token_urlsafe(24);now=int(time.time())
            s={'generation':o['generation'],'created':now,'seen':now,'csrf':csrf}
            if command('SET',NS+'session:'+hashlib.sha256(token.encode()).hexdigest(),json.dumps(s,separators=(',',':')),'EX',SESSION_IDLE)!='OK':return safe({'error':'cache_unavailable'},503)
            r=safe({k:o[k] for k in ('wrapped','wrap_salt','wrap_nonce','public','fingerprint')}|{'csrf':csrf,'created':now,'seen':now})
            r.set_cookie(COOKIE,token,max_age=SESSION_ABSOLUTE,secure=True,httponly=True,samesite='Strict',path='/mobile-cloud/')
            return r
        except PermissionError:return safe({'error':'forbidden'},403)
        except (ValueError,TypeError,KeyError):return safe({'error':'bad_password'},401)
        except OSError:return safe({'error':'cache_unavailable'},503)
    @app.get('/mobile-cloud/v2/session')
    def mobile_v2_session():
        err=gate()
        if err:return err
        if not has_mobile_cookie():return safe({'error':'login_required'},401)
        try:
            owner=get_owner();s=get_session(owner)
            if not s:return safe({'error':'login_required'},401)
            record=s[1];r=safe({'csrf':record['csrf'],'fingerprint':owner['fingerprint'],'created':record['created'],'seen':record['seen']})
            remaining=max(1,record['created']+SESSION_ABSOLUTE-int(time.time()))
            r.set_cookie(COOKIE,request.cookies[COOKIE],max_age=remaining,secure=True,httponly=True,samesite='Strict',path='/mobile-cloud/')
            return r
        except (OSError,ValueError,TypeError,KeyError):return safe({'error':'cache_unavailable'},503)
    @app.post('/mobile-cloud/v2/logout')
    def mobile_v2_logout():
        err=gate()
        if err:return err
        try:
            post_body();s=get_session(get_owner(),False) if has_mobile_cookie() else None
            if s and not secure_equal(s[1]['csrf'],request.headers.get('X-CSRF-Token','')):return safe({'error':'forbidden'},403)
            if s:command('DEL',s[0])
            r=safe({'ok':True});r.delete_cookie(COOKIE,path='/mobile-cloud/',secure=True,httponly=True,samesite='Strict');return r
        except PermissionError:return safe({'error':'forbidden'},403)
        except (OSError,ValueError,TypeError,KeyError):return safe({'error':'cache_unavailable'},503)
    @app.post('/mobile-cloud/v2/revoke')
    @app.post('/mobile-cloud/v2/reset')
    def mobile_v2_admin_action():
        err=gate()
        if err:return err
        if not admin_csrf():return safe({'error':'forbidden'},403)
        try:
            body=post_body();reset=request.path.endswith('/reset')
            with lock:
                o=get_owner()
                if not o:return safe({'error':'not_enrolled'},409)
                if reset:
                    if body!={'confirm':'RESET','fingerprint':o['fingerprint']}:return safe({'error':'explicit_confirmation_required'},400)
                    # Preserve old protected record briefly to recover a mistake; old snapshots expire rather than being deleted.
                    if command('SET',NS+'retired:'+o['fingerprint'],json.dumps(o,separators=(',',':')),'EX',172800)!='OK':return safe({'error':'cache_unavailable'},503)
                    command('DEL',NS+'owner')
                else:
                    if body!={'confirm':'REVOKE'}:return safe({'error':'explicit_confirmation_required'},400)
                    o['generation']=secrets.token_hex(16)
                    if command('SET',NS+'owner',json.dumps(o,separators=(',',':')))!='OK':return safe({'error':'cache_unavailable'},503)
            session.pop('nexus_mobile_admin_csrf',None)
            r=safe({'ok':True});r.delete_cookie(COOKIE,path='/mobile-cloud/',secure=True,httponly=True,samesite='Strict');return r
        except PermissionError:return safe({'error':'forbidden'},403)
        except (OSError,ValueError,TypeError,KeyError):return safe({'error':'cache_unavailable'},503)
    @app.get('/mobile-cloud/v2/cache/<kind>')
    def mobile_v2_cache(kind):
        err=gate()
        if err:return err
        if kind not in LIMIT:return safe({'error':'unavailable'},404)
        if not has_mobile_cookie():return safe({'error':'login_required'},401)
        try:
            owner=get_owner()
            if not get_session(owner):return safe({'error':'login_required'},401)
            length=command('STRLEN',NS+kind)
            if type(length) is not int or length<=0 or length>LIMIT[kind]*2:return safe({'error':'snapshot_unavailable'},503)
            stamp=datetime.now(timezone.utc).strftime('%Y-%m-%d')
            day=NS+'read-day:'+stamp;month=NS+'read-month:'+stamp[:7]
            charged=length+4096
            daily=command('INCRBY',day,charged);command('EXPIRE',day,172800)
            monthly=command('INCRBY',month,charged);command('EXPIRE',month,3456000)
            if daily>24_000_000 or monthly>600_000_000:return safe({'error':'budget_exhausted'},429)
            value=command('GET',NS+kind)
            if not value:return safe({'error':'snapshot_unavailable'},503)
            obj=valid_envelope(kind,json.loads(value),owner['fingerprint'],int(time.time()))
            etag=hashlib.sha256(value.encode()).hexdigest()
            if request.if_none_match.contains(etag):r=Response(status=304);r.headers['Cache-Control']='no-store, private'
            else:r=safe(obj)
            r.set_etag(etag);return r
        except (OSError,ValueError,TypeError,KeyError):return safe({'error':'snapshot_unavailable'},503)
