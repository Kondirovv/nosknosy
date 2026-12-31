'use strict';
// Password/proof and decrypted snapshots are never persisted. A nonextractable key may be kept in IndexedDB, bound to a validated server session.
const remoteNativeFetch=window.fetch.bind(window),remoteSubtle=()=>window.isSecureContext&&crypto.subtle;
const remoteUtf8=s=>new TextEncoder().encode(s),remoteBase='/mobile-cloud/v2';
let remotePrivate=null,remoteFingerprint=null,remoteSession=null,remoteEpoch=0,remoteStarted=0,remoteActivity=0,remoteCheck=0;
let reportBundle=null,reportRead=0,liveBundle=null,liveRead=0,remoteCheckPending=false,remoteLoginPending=false,remoteEnrollPending=false;
const response=(data,status=200)=>new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}});
const remoteETags=new Map();
const remoteDbName='nexus-mobile-device-session-v1',remoteMaxAge=7*86400,remoteIdle=48*3600;
let remoteServerCreated=0,remoteServerSeen=0,remoteRestoreBusy=null,remoteForgetJob=Promise.resolve();
function remoteDB(){
 return new Promise((res,rej)=>{const r=indexedDB.open(remoteDbName,1);r.onupgradeneeded=()=>r.result.createObjectStore('device');r.onsuccess=()=>res(r.result);r.onerror=()=>rej(r.error);r.onblocked=()=>rej(Error('blocked'))})
}
async function remoteDBOp(mode,fn){
 const db=await remoteDB();try{return await new Promise((res,rej)=>{const t=db.transaction('device',mode),r=fn(t.objectStore('device'));t.oncomplete=()=>res(r.result);t.onerror=()=>rej(t.error);t.onabort=()=>rej(t.error)})}finally{db.close()}
}
function remoteForget(){remoteForgetJob=remoteForgetJob.catch(()=>{}).then(()=>remoteDBOp('readwrite',s=>s.delete('session'))).catch(()=>{});return remoteForgetJob}
function remoteTimes(x,now=Math.floor(Date.now()/1000)){
 return Number.isInteger(x?.created)&&Number.isInteger(x?.seen)&&x.created>0&&x.seen>=x.created&&x.seen<=now+30&&now-x.created<remoteMaxAge&&now-x.seen<remoteIdle
}
function remoteRecordValid(x){
 try{return x?.v===1&&x.key instanceof CryptoKey&&x.key.type==='private'&&!x.key.extractable&&x.key.usages.length===1&&x.key.usages[0]==='decrypt'&&remoteKeyValid(x.key)&&/^[0-9a-f]{64}$/.test(x.fingerprint)&&typeof x.csrf==='string'&&!!x.csrf&&remoteTimes(x)}catch(e){return false}
}
async function remotePersist(){
 const epoch=remoteEpoch,record={v:1,key:remotePrivate,csrf:remoteSession,fingerprint:remoteFingerprint,created:remoteServerCreated,seen:remoteServerSeen};
 if(!remoteRecordValid(record))return false;
 try{await remoteForgetJob;if(epoch!==remoteEpoch)return false;await remoteDBOp('readwrite',s=>s.put(record,'session'));return epoch===remoteEpoch}catch(e){return false}
}
function remotePendingLogout(){try{return localStorage.getItem('nexusMobileCloudLogoutPending')==='1'}catch(e){return false}}
function remoteMatches(record,session){
 return remoteTimes(session)&&session.csrf===record.csrf&&session.fingerprint===record.fingerprint&&session.created===record.created&&session.seen>=record.seen
}
async function remoteRestore(){
 if(remotePrivate)return true;
 if(remoteRestoreBusy)return remoteRestoreBusy;
 const epoch=remoteEpoch;
 const job=(async()=>{
  if(!remoteSubtle()||!navigator.onLine||remotePendingLogout())return false;
  await remoteForgetJob;let record;
  try{record=await remoteDBOp('readonly',s=>s.get('session'))}catch(e){return false}
  if(!record)return false;
  if(!remoteRecordValid(record)){await remoteForget();return false}
  let session;try{session=await remoteJSON('/session')}catch(e){if(e.status===401||e.status===403)await remoteForget();else throw e;return false}
  if(epoch!==remoteEpoch||remotePendingLogout()||document.visibilityState==='hidden')return false;
  if(!remoteMatches(record,session)){await remoteForget();return false}
  remotePrivate=record.key;remoteSession=record.csrf;remoteFingerprint=record.fingerprint;remoteServerCreated=session.created;remoteServerSeen=session.seen;
  remoteStarted=session.created*1000;remoteActivity=session.seen*1000;remoteCheck=Date.now();remoteShowFingerprint(remoteFingerprint);
  await remotePersist();return epoch===remoteEpoch&&!!remotePrivate
 })();
 remoteRestoreBusy=job;try{return await job}finally{if(remoteRestoreBusy===job)remoteRestoreBusy=null}
}
const remoteHex=buf=>Array.from(new Uint8Array(buf),x=>x.toString(16).padStart(2,'0')).join('');
function remoteB64(data){let s='';const a=new Uint8Array(data);for(let i=0;i<a.length;i+=8192)s+=String.fromCharCode(...a.subarray(i,i+8192));return btoa(s)}
function remoteBytes(s,max,exact){
 if(typeof s!=='string'||s.length>4*Math.ceil(max/3)||!s.length||s.length%4||!/^[A-Za-z0-9+/]+={0,2}$/.test(s))throw Error('invalid encoding');
 const a=Uint8Array.from(atob(s),c=>c.charCodeAt(0));if(a.length>max||exact!==undefined&&a.length!==exact||remoteB64(a)!==s)throw Error('invalid length');return a
}
function remotePasswordOK(p){return typeof p==='string'&&p.length>=16&&p.length<=256}
async function remoteDigest(bytes){return remoteHex(await crypto.subtle.digest('SHA-256',bytes))}
async function remoteDerive(p,salt,proof=false){
 const encoded=remoteUtf8(p);let raw;
 try{raw=await crypto.subtle.importKey('raw',encoded,'PBKDF2',false,[proof?'deriveBits':'deriveKey'])}finally{encoded.fill(0)}
 const params={name:'PBKDF2',salt,iterations:310000,hash:'SHA-256'};
 if(proof)return new Uint8Array(await crypto.subtle.deriveBits(params,raw,256));
 return crypto.subtle.deriveKey(params,raw,{name:'AES-GCM',length:256},false,['encrypt','decrypt'])
}
async function remoteAPI(route,method='GET',body,csrf,headers={}){
 const h={...headers};if(method==='POST'){h['Content-Type']='application/json';h['X-Nexus-Request']='1';if(csrf)h['X-CSRF-Token']=csrf}
 const options={method,headers:h,body:body===undefined?undefined:JSON.stringify(body),credentials:'same-origin',cache:'no-store',redirect:'error'};
 if(method==='GET'&&typeof AbortController==='function'){const c=new AbortController(),t=setTimeout(()=>c.abort(),30000);try{return await remoteNativeFetch(remoteBase+route,{...options,signal:c.signal})}finally{clearTimeout(t)}}
 return remoteNativeFetch(remoteBase+route,options)
}
function remoteError(status){return Object.assign(Error('request failed'),{status})}
async function remoteJSON(route,method='GET',body,csrf){
 const r=await remoteAPI(route,method,body,csrf);if(!r.ok)throw remoteError(r.status);
 return r.status===204?{}:r.json()
}
function remoteKeyValid(key){
 const a=key.algorithm;return a.name==='RSA-OAEP'&&a.modulusLength===3072&&a.hash.name==='SHA-256'&&Array.from(a.publicExponent).join(',')==='1,0,1'
}
async function remoteCheckPair(pub,priv){
 if(!remoteKeyValid(pub)||!remoteKeyValid(priv))throw Error('key algorithm');
 const challenge=crypto.getRandomValues(new Uint8Array(32));
 const enc=await crypto.subtle.encrypt({name:'RSA-OAEP'},pub,challenge);
 const clear=new Uint8Array(await crypto.subtle.decrypt({name:'RSA-OAEP'},priv,enc));
 let diff=clear.length^challenge.length;for(let i=0;i<challenge.length;i++)diff|=clear[i]^challenge[i];
 challenge.fill(0);clear.fill(0);if(diff)throw Error('key mismatch')
}
async function remoteEnroll(password,csrf){
 if(!remoteSubtle()||!remotePasswordOK(password)||typeof csrf!=='string'||!csrf)throw Error('enroll unavailable');
 const pair=await crypto.subtle.generateKey({name:'RSA-OAEP',modulusLength:3072,publicExponent:new Uint8Array([1,0,1]),hash:'SHA-256'},true,['encrypt','decrypt']);
 await remoteCheckPair(pair.publicKey,pair.privateKey);
 const pub=new Uint8Array(await crypto.subtle.exportKey('spki',pair.publicKey)),fingerprint=await remoteDigest(pub);
 const pkcs8=new Uint8Array(await crypto.subtle.exportKey('pkcs8',pair.privateKey));
 const salt=crypto.getRandomValues(new Uint8Array(16)),nonce=crypto.getRandomValues(new Uint8Array(12)),proofSalt=crypto.getRandomValues(new Uint8Array(16));
 const key=await remoteDerive(password,salt),proof=await remoteDerive(password,proofSalt,true);
 try{
  const wrapped=await crypto.subtle.encrypt({name:'AES-GCM',iv:nonce,additionalData:remoteUtf8('NexusMobileOwner-v2')},key,pkcs8);
  const result=await remoteJSON('/enroll','POST',{public:remoteB64(pub),wrapped:remoteB64(wrapped),wrap_salt:remoteB64(salt),wrap_nonce:remoteB64(nonce),auth_salt:remoteB64(proofSalt),auth_proof:remoteB64(proof)},csrf);
  if(result.fingerprint!==fingerprint)throw Error('enrollment fingerprint mismatch');return fingerprint
 }finally{pkcs8.fill(0);proof.fill(0)}
}
async function remoteUnlock(password,epoch){
 if(!remoteSubtle()||!remotePasswordOK(password))throw remoteError(401);
 const st=await remoteJSON('/status');if(st.enrolled!==true)throw remoteError(401);
 const salt=remoteBytes(st.auth_salt,16,16),proof=await remoteDerive(password,salt,true);let value;
 try{value=await remoteJSON('/login','POST',{auth_proof:remoteB64(proof)})}finally{proof.fill(0)}
 try{
  const pub=remoteBytes(value.public,1024),fingerprint=await remoteDigest(pub);
  if(!/^[\da-f]{64}$/.test(value.fingerprint)||value.fingerprint!==fingerprint||typeof value.csrf!=='string'||!value.csrf)throw Error('fingerprint mismatch');
  const wrapSalt=remoteBytes(value.wrap_salt,16,16),nonce=remoteBytes(value.wrap_nonce,12,12),wrapped=remoteBytes(value.wrapped,8192);
  const key=await remoteDerive(password,wrapSalt);
  const clear=new Uint8Array(await crypto.subtle.decrypt({name:'AES-GCM',iv:nonce,additionalData:remoteUtf8('NexusMobileOwner-v2')},key,wrapped));
  let priv;try{priv=await crypto.subtle.importKey('pkcs8',clear,{name:'RSA-OAEP',hash:'SHA-256'},false,['decrypt'])}finally{clear.fill(0)}
  const pubKey=await crypto.subtle.importKey('spki',pub,{name:'RSA-OAEP',hash:'SHA-256'},false,['encrypt']);
  await remoteCheckPair(pubKey,priv);
  if(epoch!==remoteEpoch)throw Error('session ended');
  if(!remoteTimes(value))throw Error('invalid session timestamps');
  remotePrivate=priv;remoteFingerprint=fingerprint;remoteSession=value.csrf;remoteServerCreated=value.created;remoteServerSeen=value.seen;
  remoteStarted=value.created*1000;remoteActivity=value.seen*1000;remoteCheck=Date.now();
  await remotePersist();if(epoch!==remoteEpoch)throw Error('session ended');
  remoteShowFingerprint(fingerprint);return value.csrf
 }catch(e){if(typeof value?.csrf==='string')remoteAPI('/logout','POST',{},value.csrf).catch(()=>{});throw e}
}
async function remoteExpandPayload(value,kind){
 // Legacy v2 JSON stays byte-for-byte compatible. Compression is only inside
 // an already authenticated encrypted payload, never on owner credentials.
 const marker='nexus_payload_encoding';
 if(!value||typeof value!=='object'||Array.isArray(value)||!Object.prototype.hasOwnProperty.call(value,marker))return value;
 const max=kind==='live'?399984:kind==='reports'?1999984:0;
 if(Object.keys(value).length!==3||value[marker]!=='gzip-json-v1'||
    !Number.isSafeInteger(value.plain_bytes)||value.plain_bytes<1||value.plain_bytes>max||
    !Object.prototype.hasOwnProperty.call(value,'plain_bytes')||!Object.prototype.hasOwnProperty.call(value,'data'))throw Error('bad compact payload');
 if(typeof DecompressionStream!=='function')throw Error('compact payload unavailable');
 const packed=remoteBytes(value.data,max),limit=value.plain_bytes;
 if(packed.length<18||packed.length>=limit||packed[0]!==31||packed[1]!==139){packed.fill(0);throw Error('bad compact payload')}
 const clear=new Uint8Array(limit);let reader=null,used=0,finished=false;
 try{
  reader=new Blob([packed]).stream().pipeThrough(new DecompressionStream('gzip')).getReader();
  for(;;){
   const {done,value:chunk}=await reader.read();
   if(done){finished=true;break}
   if(!(chunk instanceof Uint8Array)||chunk.byteLength>limit-used)throw Error('compact output exceeds bounds');
   clear.set(chunk,used);used+=chunk.byteLength;chunk.fill(0);
  }
  if(used!==limit)throw Error('compact size mismatch');
  const decoded=JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(clear));
  if(!decoded||typeof decoded!=='object'||Array.isArray(decoded)||Object.prototype.hasOwnProperty.call(decoded,marker))throw Error('bad compact logical payload');
  return decoded;
 }finally{
  if(reader){if(!finished)try{await reader.cancel()}catch(e){};try{reader.releaseLock()}catch(e){}}
  clear.fill(0);packed.fill(0);
 }
}
async function remoteDecode(e,kind,priv,fingerprint){
 const now=Date.now();
 if(!priv||e.v!==2||e.kind!==kind||e.fingerprint!==fingerprint||!Number.isInteger(e.created)||!Number.isInteger(e.expires)||e.expires*1000<=now||e.created*1000>now+30000||e.expires<=e.created||e.expires-e.created>(kind==='live'?86400:172800))throw Error('bad envelope');
 const nonce=remoteBytes(e.nonce,12,12),encryptedKey=remoteBytes(e.wrapped_key,384,384),cipher=remoteBytes(e.cipher,kind==='live'?400000:2000000);
 const aesRaw=new Uint8Array(await crypto.subtle.decrypt({name:'RSA-OAEP'},priv,encryptedKey));
 if(aesRaw.length!==32){aesRaw.fill(0);throw Error('bad key')}
 let aes;try{aes=await crypto.subtle.importKey('raw',aesRaw,{name:'AES-GCM'},false,['decrypt'])}finally{aesRaw.fill(0)}
 const clear=new Uint8Array(await crypto.subtle.decrypt({name:'AES-GCM',iv:nonce,additionalData:remoteUtf8('NexusMobileCloud-v2:'+kind+':'+e.created+':'+e.expires+':'+fingerprint)},aes,cipher));
 try{return await remoteExpandPayload(JSON.parse(new TextDecoder().decode(clear)),kind)}finally{clear.fill(0)}
}
async function remoteGet(kind,epoch){
 const prior=remoteETags.get(kind),headers={};if(prior)headers['If-None-Match']=prior.etag;
 const r=await remoteAPI('/cache/'+kind,'GET',undefined,undefined,headers);
 if(r.status===304&&prior){if(remoteEpoch!==epoch||prior.expires*1000<=Date.now())throw Error('expired');return prior.data}
 if(!r.ok)throw remoteError(r.status);
 const e=await r.json(),result=await remoteDecode(e,kind,remotePrivate,remoteFingerprint);
 if(remoteEpoch!==epoch)throw Error('session ended');
 const etag=r.headers.get('ETag');if(etag)remoteETags.set(kind,{etag,expires:e.expires,data:result});return result
}
function remoteClear(){
 remoteETags.clear();remoteEpoch++;remotePrivate=null;remoteFingerprint=null;remoteSession=null;reportBundle=null;liveBundle=null;reportRead=liveRead=remoteStarted=remoteActivity=remoteCheck=remoteServerCreated=remoteServerSeen=0
}
function remoteClearApp(reason){
 try{
  view.epoch++;view.authenticated=false;view.offline=false;view.csrf=null;view.current=null;view.query='';cache.clear();lastLiveSeen=null;salesNotice=null;lastAlerts=null;
  document.getElementById('search').value='';showLogin();if(reason)status(reason,true)
 }catch(e){}
}
async function remoteLock(reason,notify=true){
 const csrf=remoteSession;remoteClear();remoteClearApp(reason);await remoteForget();
 if(notify&&csrf)try{await remoteAPI('/logout','POST',{},csrf)}catch(e){}
}
function remoteExpired(now=Date.now()){
 return !!remotePrivate&&(now-remoteServerSeen*1000>=remoteIdle*1000||now-remoteServerCreated*1000>=remoteMaxAge*1000)
}
async function remoteValidateSession(){
 if(remoteExpired()){await remoteLock('Сеанс заблокирован. Войдите снова.');return false}
 if(!remotePrivate)return false;
 if(Date.now()-remoteCheck<60000)return true;
 const epoch=remoteEpoch;
 try{const s=await remoteJSON('/session');if(epoch!==remoteEpoch)return false;if(!remoteMatches({csrf:remoteSession,fingerprint:remoteFingerprint,created:remoteServerCreated,seen:remoteServerSeen},s)){await remoteLock('Сеанс отозван. Войдите снова.',false);return false}remoteServerSeen=s.seen;remoteActivity=s.seen*1000;remoteCheck=Date.now();await remotePersist();return epoch===remoteEpoch&&!!remotePrivate}
 catch(e){if(e.status===401||e.status===403){if(epoch===remoteEpoch)await remoteLock('Сеанс отозван. Войдите снова.',false);return false}// Transient transport errors do not revoke an already validated, visible session.
  // No new data is read until session validation succeeds; expiry/401/403 still lock.
  throw e}
}
// Pure overlay contract. The encrypted v2 cache and session checks remain unchanged.
async function applyStockOverlay(catalog,overlay,now=Date.now(),reportedFull=null){
 const base=catalog?.as_of||null;
 const fallback=(reason)=>catalog&&Array.isArray(catalog.items)?{...catalog,stock_source:'full_snapshot',stock_status:reason,stock_as_of:null}:catalog;
 try{
  if(!catalog||!Array.isArray(catalog.items)||!overlay||overlay.v!==1)return fallback('unavailable');
  const partial=overlay.status==='partial';
  if(overlay.status!=='current'&&!partial)return fallback(typeof overlay.status==='string'?overlay.status:'unavailable');
  let omitted=null,totalOmitted=0;
  if(partial){
   const keys=['ambiguous','new','identity','unverified','special'];
   if(!overlay.omitted||Object.keys(overlay.omitted).length!==keys.length||keys.some(k=>!Number.isInteger(overlay.omitted[k])||overlay.omitted[k]<0||overlay.omitted[k]>100000))return fallback('invalid');
   omitted=Object.fromEntries(keys.map(k=>[k,overlay.omitted[k]]));
   totalOmitted=keys.reduce((sum,k)=>sum+omitted[k],0);
   if(totalOmitted<1||!overlay.changes?.length)return fallback('invalid')
  }
  if(overlay.base!==base||overlay.count!==catalog.items.length||!reportedFull||overlay.reports_full_sync!==reportedFull||!Number.isFinite(Date.parse(reportedFull)))return fallback('epoch_mismatch');
  const stamp=Date.parse(overlay.stock_as_of||'');
  if(!Number.isFinite(stamp)||stamp>now||now-stamp>420000)return fallback('stale');
  if(!/^[a-f0-9]{64}$/.test(overlay.identity_sha256||'')||!Array.isArray(overlay.changes)||overlay.changes.length>100)return fallback('invalid');
  const ident=catalog.items.map(x=>{
    const checked=v=>{if(v==null)return '';if(typeof v!=='string')throw Error('bad identity');return v};
    return [checked(x.code),checked(x.name),checked(x.measure_name),x.allow_to_sell===true]
  });
  const sha=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(JSON.stringify(ident))))).map(x=>x.toString(16).padStart(2,'0')).join('');
  if(sha!==overlay.identity_sha256)return fallback('epoch_mismatch');
  const counts=new Map(),updates=new Map();
  for(const x of catalog.items){
   const code=x.code||'';counts.set(code,(counts.get(code)||0)+1)
  }
  for(const r of overlay.changes){
   if(!Array.isArray(r)||r.length!==2||typeof r[0]!=='string'||r[0].length<1||r[0].length>25||/[\x00-\x1f\x7f]/.test(r[0])||counts.get(r[0])!==1||updates.has(r[0])||!(r[1]===null||typeof r[1]==='number'&&Number.isFinite(r[1])))return fallback('incomplete');
   if(r[1]!==null&&catalog.items.find(x=>x.code===r[0])?.allow_to_sell!==true)return fallback('incomplete');
   updates.set(r[0],r[1])
  }
  // Apply once to an unmodified full catalogue. Quantity is absolute, not a sales delta.
  const items=catalog.items.flatMap(x=>!updates.has(x.code)?[{...x,stock_row_source:partial?'full_snapshot':'overlay_verified'}]:updates.get(x.code)===null?[]:[{...x,quantity:updates.get(x.code),stock_row_source:'overlay_verified'}]);
  return {...catalog,items,stock_source:partial?'partial_overlay':'overlay',stock_status:partial?'partial':'current',stock_as_of:overlay.stock_as_of,...(partial?{stock_omitted:omitted,stock_omitted_total:totalOmitted,stock_changes:updates.size}:{})};
 }catch(e){return fallback('invalid')}
}

async function applyMetadataOverlay(base,shown,o,now,fullSync,hashFn) {
 const fallback=reason=>({...shown,metadata_source:'full_snapshot',metadata_status:reason,metadata_as_of:null});
 const txt=(v,n)=>typeof v==='string'&&v.length>0&&v.length<=n&&!/[\x00-\x1f\x7f]/.test(v);
 const minor=v=>{if(typeof v!=='number'||!Number.isFinite(v)||v<=0||v>10000000)return null;const p=Math.round(v*100);return Number.isSafeInteger(p)&&Math.abs(v*100-p)<1e-6?p:null};
 const bars=v=>Array.isArray(v)&&v.length<=10&&v.every(x=>txt(x,64))&&new Set(v).size===v.length?v:null;
 const ident=r=>[typeof r.code==='string'?r.code:null,typeof r.name==='string'?r.name:null,typeof r.measure_name==='string'?r.measure_name:null,r.allow_to_sell===true,minor(r.price),bars(r.barcodes)];
 try{
 if(!base||!Array.isArray(base.items)||!shown||!Array.isArray(shown.items)||!o||o.v!==2)return fallback('unavailable');
 if(o.status!=='current'&&o.status!=='partial')return fallback('unavailable');
 const stamp=Date.parse(o.metadata_as_of),fs=Date.parse(fullSync),bt=Date.parse(base.as_of);
 if(o.base!==base.as_of||o.count!==base.items.length||o.reports_full_sync!==fullSync||!Number.isFinite(fs)||!Number.isFinite(bt)||fs<bt||fs-bt>300000)return fallback('epoch_mismatch');
 if(!Number.isFinite(stamp)||stamp>now||stamp<fs||now-stamp>300000)return fallback('stale');
 if(!/^[a-f0-9]{64}$/.test(o.metadata_sha256)||!Array.isArray(o.changes)||o.changes.length>100||!Number.isSafeInteger(o.omitted)||o.omitted<0||o.omitted>base.items.length+100000||((o.status==='current')!==(o.omitted===0)))return fallback('invalid');
 if(o.metadata_sha256!==await hashFn(JSON.stringify(base.items.map(ident))))return fallback('epoch_mismatch');
 const counts=new Map(),byCode=new Map(),updates=new Map();
 for(const r of base.items){counts.set(r.code,(counts.get(r.code)||0)+1);byCode.set(r.code,r)}
 for(const rec of o.changes){
   if(!Array.isArray(rec)||rec.length!==3||!txt(rec[0],25)||counts.get(rec[0])!==1||updates.has(rec[0])||!Number.isSafeInteger(rec[1])||rec[1]<=0||rec[1]>1000000000||bars(rec[2])===null)return fallback('incomplete');
   const r=byCode.get(rec[0]);if(r.allow_to_sell!==true||!txt(r.name,250)||!txt(r.measure_name,24)||minor(r.price)===null||bars(r.barcodes)===null)return fallback('incomplete');
   updates.set(rec[0],rec); 
 }
 if(o.status==='current'&&base.items.some(r=>r.allow_to_sell===true&&(!txt(r.code,25)||counts.get(r.code)!==1||!txt(r.name,250)||!txt(r.measure_name,24)||minor(r.price)===null||bars(r.barcodes)===null)))return fallback('incomplete');
 const barcodeOwner=new Map();
 for(const r of base.items){if(r.allow_to_sell!==true)continue;const list=updates.get(r.code)?.[2]??bars(r.barcodes);if(!list)continue;for(const b of list){if(!barcodeOwner.has(b))barcodeOwner.set(b,new Set());barcodeOwner.get(b).add(r.code)}}
 if(o.status==='current'&&[...barcodeOwner.values()].some(s=>s.size!==1))return fallback('ambiguous_barcode');
 for(const rec of updates.values()) if(rec[2].some(b=>barcodeOwner.get(b)?.size!==1))return fallback('ambiguous_barcode');
 const items=shown.items.map(r=>{const rec=updates.get(r.code);if(rec)return {...r,price:rec[1]/100,barcodes:[...rec[2]],metadata_row_source:'overlay_verified'};return {...r,metadata_row_source:o.status==='current'?'overlay_verified':'full_snapshot'}});
 return {...shown,items,metadata_source:o.status==='current'?'overlay':'partial_overlay',metadata_status:o.status,metadata_as_of:o.metadata_as_of,metadata_omitted:o.omitted}
 }catch(e){return fallback('invalid')}
}

const blankSkuV3=(()=>{
// Isolated v3 planner and merge. Requires authenticated pristine report.
const txt=(v,n)=>typeof v==='string'&&v.length>0&&v.length<=n&&!/[\x00-\x1f\x7f]/.test(v);
const minor=v=>{if(typeof v!=='number'||!Number.isFinite(v)||v<=0||v>10000000)return null;const p=Math.round(v*100);return Number.isSafeInteger(p)&&Math.abs(v*100-p)<1e-6?p:null};
const bars=v=>Array.isArray(v)&&v.length<=10&&v.every(x=>txt(x,64))&&new Set(v).size===v.length?v:null;
const ident=r=>[typeof r.code==='string'?r.code:null,typeof r.name==='string'?r.name:null,typeof r.measure_name==='string'?r.measure_name:null,r.allow_to_sell===true,minor(r.price),bars(r.barcodes)];
const stockIdent=r=>['code','name','measure_name'].map(k=>r[k]==null?'':r[k]).concat(r.allow_to_sell===true);
const qty=v=>typeof v==='number'&&Number.isFinite(v);
function gtin(v){
 if(typeof v!=='string'||!/^(?:[0-9]{8}|[0-9]{12}|[0-9]{13}|[0-9]{14})$/.test(v)||/^0+$/.test(v))return null;
 let n=Number(v.slice(-1));for(let i=v.length-2,j=0;i>=0;i--,j++)n+=Number(v[i])*(j%2===0?3:1);
 return n%10?null:v.padStart(14,'0');
}
const rawBars=v=>Array.isArray(v)&&v.length<=10&&v.every(x=>txt(x,64))?v:null;
function owners(rows){
 const m=new Map();
 for(const r of rows){const bb=rawBars(r.barcodes);if(bb===null)throw Error('unknown barcode ownership');for(const b of bb){const g=gtin(b);if(g)m.set(g,(m.get(g)||0)+1)}}
 return m;
}
function single(r){const bb=bars(r.barcodes);return bb&&bb.length===1&&gtin(bb[0])?bb[0]:null}
async function planBlankSkuOverlay(base,o,now,reportedFull,hashFn){
 const fail=reason=>({status:reason,changes:[]});
 try{
  if(!base||!Array.isArray(base.items)||!o||o.v!==3)return fail('unavailable');
  if(o.status!=='partial')return fail(typeof o.status==='string'?o.status:'unavailable');
  if(o.base!==base.as_of||o.count!==base.items.length||o.reports_full_sync!==reportedFull||!Number.isFinite(Date.parse(reportedFull)))return fail('epoch_mismatch');
  const t=Date.parse(o.stock_as_of);if(!Number.isFinite(t)||t<Date.parse(reportedFull)||t>now||now-t>300000)return fail('stale');
  if(!/^[a-f0-9]{64}$/.test(o.identity_sha256||'')||!/^[a-f0-9]{64}$/.test(o.metadata_sha256||'')||!/^[a-f0-9]{64}$/.test(o.barcode_namespace_sha256||'')||!Number.isSafeInteger(o.omitted)||o.omitted<0||o.omitted>base.items.length||!Array.isArray(o.changes)||!o.changes.length||o.changes.length>100||new TextEncoder().encode(JSON.stringify(o)).length>8192)return fail('invalid');
  if(o.identity_sha256!==await hashFn(JSON.stringify(base.items.map(stockIdent)))||o.metadata_sha256!==await hashFn(JSON.stringify(base.items.map(ident)))||o.barcode_namespace_sha256!==await hashFn(JSON.stringify(base.items.map(r=>rawBars(r.barcodes)))))return fail('epoch_mismatch');
  const counts=owners(base.items),byEan=new Map(),used=new Set(),updates=[];
  base.items.forEach((r,index)=>{const e=single(r);if(e)byEan.set(e,index)});
  for(const a of o.changes){
   if(!Array.isArray(a)||a.length!==3||!gtin(a[0])||used.has(a[0])||!qty(a[1])||!qty(a[2])||a[1]===a[2]||counts.get(gtin(a[0]))!==1)return fail('incomplete');
   const index=byEan.get(a[0]),r=base.items[index];if(!r||r.code!==''||r.allow_to_sell!==true||!txt(r.name,250)||!txt(r.measure_name,24)||minor(r.price)===null||r.quantity!==a[1])return fail('incomplete');
   used.add(a[0]);updates.push({index,ean:a[0],previous:a[1],quantity:a[2]});
  }return {status:'partial',stock_as_of:o.stock_as_of,omitted:o.omitted,changes:updates};
 }catch(e){return fail('invalid')}
}
// Merge after v1/v2; never upgrade their global status or alter any coded row,
// quantity-derived totals, metadata, codes, prices, or unrelated source flags.
// Explicit marker requires UI integration before deployment (existing UI knows only v1).
async function applyBlankSkuOverlay(base,shown,o,now,reportedFull,hashFn){
 const plan=await planBlankSkuOverlay(base,o,now,reportedFull,hashFn);
 const fail=reason=>({...shown,blank_sku_stock_status:reason,blank_sku_stock_as_of:null,blank_sku_stock_changes:0});
 try{
  if(plan.status!=='partial')return fail(plan.status);
  if(!shown||!Array.isArray(shown.items))return fail('incomplete');
  const counts=owners(shown.items),byEan=new Map(),updates=new Map();
  shown.items.forEach((r,i)=>{const e=single(r);if(e)byEan.set(e,i)});
  for(const u of plan.changes){
   const i=byEan.get(u.ean),r=shown.items[i],b=base.items[u.index];
   if(!r||counts.get(gtin(u.ean))!==1||updates.has(i)||JSON.stringify(ident(r))!==JSON.stringify(ident(b))||r.quantity!==u.previous)return fail('incomplete');
   updates.set(i,u.quantity)
  }
  return {...shown,items:shown.items.map((r,i)=>updates.has(i)?{...r,quantity:updates.get(i),stock_row_source:'blank_sku_overlay_verified'}:r),blank_sku_stock_status:'partial',blank_sku_stock_as_of:plan.stock_as_of,blank_sku_stock_changes:updates.size,blank_sku_stock_omitted:plan.omitted};
 }catch(e){return fail('invalid')}
}



return {applyBlankSkuOverlay,planBlankSkuOverlay};
})();
// The candidate v3 must share the exact pristine report and shadow watermark
// with its authenticated legacy envelopes. No use on a standalone v3 payload.
async function applyBlankSkuEnvelope(base,shown,blank,stock,meta,now,reportedFull,hashFn){
 if(!blank)return shown;
 const fallback=()=>({...shown,blank_sku_stock_status:'shadow_mismatch',blank_sku_stock_as_of:null,blank_sku_stock_changes:0});
 try{
  if(stock?.v!==1||!['current','partial','incomplete'].includes(stock.status)||meta?.v!==2||!['current','partial'].includes(meta.status)||!['base','count','reports_full_sync'].every(k=>stock[k]===meta[k]&&meta[k]===blank[k])||stock.identity_sha256!==blank.identity_sha256||meta.metadata_sha256!==blank.metadata_sha256||stock.stock_as_of!==meta.metadata_as_of||meta.metadata_as_of!==blank.stock_as_of)return fallback();
  return await blankSkuV3.applyBlankSkuOverlay(base,shown,blank,now,reportedFull,hashFn)
 }catch(e){return fallback()}
}

const ownerPricePlan=(()=>{
// Isolated exact four-price plan; no barcode, stock, or legacy freshness changes.
const PLAN_ID='owner-price-plan-20261231-4-normal-no-pack',BASE='2026-12-30T18:30:07.335029+00:00',FULL='2026-12-30T21:30:07.439425+03:00';
const PLAN=[['58077',12000,22000,'2000001800010'],['70056290',29000,39000,'2000121400855'],['70056395',540000,700000,'2010090084529'],['70056396',250000,330000,'2010027517410']];
const txt=(v,n)=>typeof v==='string'&&v.length>0&&v.length<=n&&!/[\x00-\x1f\x7f]/.test(v);
const minor=v=>{if(typeof v!=='number'||!Number.isFinite(v)||v<=0||v>10000000)return null;const p=Math.round(v*100);return Number.isSafeInteger(p)&&Math.abs(v*100-p)<1e-6?p:null};
const rawBars=v=>Array.isArray(v)&&v.length<=10&&v.every(x=>txt(x,64))?v:null;
const bars=v=>rawBars(v)&&new Set(v).size===v.length?v:null;
const ident=r=>[typeof r.code==='string'?r.code:null,typeof r.name==='string'?r.name:null,typeof r.measure_name==='string'?r.measure_name:null,r.allow_to_sell===true,minor(r.price),bars(r.barcodes)];
const stockIdent=r=>['code','name','measure_name'].map(k=>r[k]==null?'':r[k]).concat(r.allow_to_sell===true);
function gtin(v){if(typeof v!=='string'||!/^(?:[0-9]{8}|[0-9]{12}|[0-9]{13}|[0-9]{14})$/.test(v)||/^0+$/.test(v))return null;let n=Number(v.slice(-1));for(let i=v.length-2,j=0;i>=0;i--,j++)n+=Number(v[i])*(j%2===0?3:1);return n%10?null:v.padStart(14,'0')}
function index(rows){const codes=new Map(),ean=new Map(),byCode=new Map();for(const r of rows){codes.set(r.code,(codes.get(r.code)||0)+1);byCode.set(r.code,r);const bb=rawBars(r.barcodes);if(bb===null)throw Error('unknown barcode namespace');for(const x of bb){const g=gtin(x);if(g)ean.set(g,(ean.get(g)||0)+1)}}return{codes,ean,byCode}}
async function applyPricePlan(base,shown,o,stock,meta,now,full,hashFn){
 if(!o)return shown;
 const fail=reason=>({...shown,price_plan_status:reason,price_plan_as_of:null,price_plan_changes:0});
 try{
  if(!base||!Array.isArray(base.items)||!shown||!Array.isArray(shown.items)||o.v!==1||o.plan!==PLAN_ID||o.status!=='partial')return fail('invalid');
  if(base.as_of!==BASE||o.base!==BASE||full!==FULL||o.reports_full_sync!==FULL||o.count!==base.items.length)return fail('epoch_mismatch');
  if(stock?.v!==1||!['current','partial','incomplete'].includes(stock.status)||meta?.v!==2||!['current','partial'].includes(meta.status)||!['base','count','reports_full_sync'].every(k=>stock[k]===meta[k]&&meta[k]===o[k])||stock.identity_sha256!==o.identity_sha256||meta.metadata_sha256!==o.metadata_sha256||stock.stock_as_of!==meta.metadata_as_of||meta.metadata_as_of!==o.price_as_of)return fail('shadow_mismatch');
  const ms=Date.parse(o.price_as_of);if(!Number.isFinite(ms)||ms<Date.parse('2026-12-31T09:32:58+00:00')||ms>now||now-ms>300000)return fail('stale');
  if(JSON.stringify(o.changes)!==JSON.stringify(PLAN)||!['identity_sha256','metadata_sha256','barcode_namespace_sha256'].every(k=>/^[a-f0-9]{64}$/.test(o[k]||'')))return fail('plan_mismatch');
  if(o.identity_sha256!==await hashFn(JSON.stringify(base.items.map(stockIdent)))||o.metadata_sha256!==await hashFn(JSON.stringify(base.items.map(ident)))||o.barcode_namespace_sha256!==await hashFn(JSON.stringify(base.items.map(r=>rawBars(r.barcodes)))))return fail('epoch_mismatch');
  const old=index(base.items),display=index(shown.items),updates=new Map();
  for(const [code,before,after,e] of PLAN){const g=gtin(e),r=old.byCode.get(code),v=display.byCode.get(code);
   if(!r||!v||old.codes.get(code)!==1||display.codes.get(code)!==1||old.ean.get(g)!==1||display.ean.get(g)!==1||r.allow_to_sell!==true||v.allow_to_sell!==true||JSON.stringify(r.barcodes)!==JSON.stringify([e])||JSON.stringify(v.barcodes)!==JSON.stringify([e])||minor(r.price)!==before||minor(v.price)!==before||JSON.stringify(ident(r))!==JSON.stringify(ident(v)))return fail('identity_scope');
   updates.set(code,after/100)
  }
  return {...shown,items:shown.items.map(r=>updates.has(r.code)?{...r,price:updates.get(r.code),price_row_source:'owner_price_plan_verified'}:r),price_plan_status:'partial',price_plan_as_of:o.price_as_of,price_plan_changes:updates.size}
 }catch(e){return fail('invalid')}
}



return {applyPricePlan};
})();
const wanpyPlan=(()=>{
// Isolated exact five Wanpy blank-code price and stock rows; no global freshness changes.
const PLAN_ID='owner-wanpy-plan-20261231-5-blank',BASE='2026-12-30T18:30:07.335029+00:00',FULL='2026-12-30T21:30:07.439425+03:00';
const PLAN=['6927749871200','6927749874027','6927749874065','6927749874096','6927749874119'];
const txt=(v,n)=>typeof v==='string'&&v.length>0&&v.length<=n&&!/[\x00-\x1f\x7f]/.test(v);
const minor=v=>{if(typeof v!=='number'||!Number.isFinite(v)||v<=0||v>10000000)return null;const p=Math.round(v*100);return Number.isSafeInteger(p)&&Math.abs(v*100-p)<1e-6?p:null};
const rawBars=v=>Array.isArray(v)&&v.length<=10&&v.every(x=>txt(x,64))?v:null;
const bars=v=>rawBars(v)&&new Set(v).size===v.length?v:null;
const ident=r=>[typeof r.code==='string'?r.code:null,typeof r.name==='string'?r.name:null,typeof r.measure_name==='string'?r.measure_name:null,r.allow_to_sell===true,minor(r.price),bars(r.barcodes)];
const stockIdent=r=>['code','name','measure_name'].map(k=>r[k]==null?'':r[k]).concat(r.allow_to_sell===true);
function gtin(v){if(typeof v!=='string'||!/^(?:[0-9]{8}|[0-9]{12}|[0-9]{13}|[0-9]{14})$/.test(v)||/^0+$/.test(v))return null;let n=Number(v.slice(-1));for(let i=v.length-2,j=0;i>=0;i--,j++)n+=Number(v[i])*(j%2===0?3:1);return n%10?null:v.padStart(14,'0')}
function index(rows){const ean=new Map(),byEan=new Map();for(let i=0;i<rows.length;i++){const r=rows[i],bb=rawBars(r.barcodes);if(bb===null)throw Error('unknown barcode namespace');for(const x of bb){const g=gtin(x);if(g)ean.set(g,(ean.get(g)||0)+1)}if(bb.length===1)byEan.set(bb[0],{r,i})}return{ean,byEan}}
function unitqty(n){return Number.isSafeInteger(n)&&n>=0&&n<=1000000}
async function applyWanpyPlan(base,shown,o,stock,meta,now,full,hashFn){
 if(!o)return shown;
 const fail=reason=>({...shown,wanpy_plan_status:reason,wanpy_plan_as_of:null,wanpy_plan_changes:0});
 try{
  if(!base||!Array.isArray(base.items)||!shown||!Array.isArray(shown.items)||o.v!==1||o.plan!==PLAN_ID||o.status!=='partial')return fail('invalid');
  if(base.as_of!==BASE||o.base!==BASE||full!==FULL||o.reports_full_sync!==FULL||o.count!==base.items.length)return fail('epoch_mismatch');
  if(stock?.v!==1||!['current','partial','incomplete'].includes(stock.status)||meta?.v!==2||!['current','partial'].includes(meta.status)||!['base','count','reports_full_sync'].every(k=>stock[k]===meta[k]&&meta[k]===o[k])||stock.identity_sha256!==o.identity_sha256||meta.metadata_sha256!==o.metadata_sha256||stock.stock_as_of!==meta.metadata_as_of||meta.metadata_as_of!==o.price_as_of)return fail('shadow_mismatch');
  const ms=Date.parse(o.price_as_of);if(!Number.isFinite(ms)||ms<Date.parse('2026-12-31T10:00:41+00:00')||ms>now||now-ms>300000)return fail('stale');
  if((!Array.isArray(o.changes)||o.changes.length!==5||o.changes.some((c,i)=>!Array.isArray(c)||c.length!==5||c[0]!==PLAN[i]||c[1]!==25000||c[2]!==30000||!unitqty(c[3])||!unitqty(c[4])))||!['identity_sha256','metadata_sha256','barcode_namespace_sha256'].every(k=>/^[a-f0-9]{64}$/.test(o[k]||'')))return fail('plan_mismatch');
  if(o.identity_sha256!==await hashFn(JSON.stringify(base.items.map(stockIdent)))||o.metadata_sha256!==await hashFn(JSON.stringify(base.items.map(ident)))||o.barcode_namespace_sha256!==await hashFn(JSON.stringify(base.items.map(r=>rawBars(r.barcodes)))))return fail('epoch_mismatch');
  const old=index(base.items),display=index(shown.items),updates=new Map();
  for(const [e,before,after,oldqty,newqty] of o.changes){const g=gtin(e),oldRow=old.byEan.get(e),shownRow=display.byEan.get(e),r=oldRow?.r,v=shownRow?.r;
   if(!r||!v||old.ean.get(g)!==1||display.ean.get(g)!==1||r.code!==''||v.code!==''||r.measure_name!=='шт'||v.measure_name!==r.measure_name||r.allow_to_sell!==true||v.allow_to_sell!==true||JSON.stringify(r.barcodes)!==JSON.stringify([e])||JSON.stringify(v.barcodes)!==JSON.stringify([e])||minor(r.price)!==before||minor(v.price)!==before||r.quantity!==oldqty||v.quantity!==oldqty||JSON.stringify(ident(r))!==JSON.stringify(ident(v)))return fail('identity_scope');
   updates.set(shownRow.i,{price:after/100,quantity:newqty,price_row_source:'wanpy_plan_verified',stock_row_source:'wanpy_plan_verified'});
  }
  return {...shown,items:shown.items.map((r,i)=>updates.has(i)?{...r,...updates.get(i)}:r),wanpy_plan_status:'partial',wanpy_plan_as_of:o.price_as_of,wanpy_plan_changes:updates.size}
 }catch(e){return fail('invalid')}
}
return {applyWanpyPlan};
})();
async function cloudFetch(path,options={}){
 const u=new URL(path,location.origin),route=u.pathname,method=options.method||'GET';
 if(u.origin!==location.origin||!route.startsWith('/api/'))throw Error('unsupported route');
 try{
 if(route==='/api/login'&&method==='POST'){
  if(remoteLoginPending)return response({error:'login_busy'},429);
  remoteLoginPending=true;
  try{
   const old=remoteSession;remoteClear();await remoteForget();if(old)await remoteAPI('/logout','POST',{},old).catch(()=>{});
   const epoch=remoteEpoch,p=JSON.parse(options.body).password;
   return response({csrf:await remoteUnlock(p,epoch)})
  }finally{remoteLoginPending=false}
 }
 if(route==='/api/logout'&&method==='POST'){
  const csrf=remoteSession||new Headers(options.headers).get('X-CSRF-Token');remoteClear();await remoteForget();
  if(!csrf)return response({error:'login_required'},401);
  const r=await remoteAPI('/logout','POST',{},csrf);return response({ok:r.ok},r.status===204?200:r.status)
 }
 if(route==='/api/session'&&!remotePrivate){
  // A pending explicit logout always wins over automatic device restoration.
  const pending=remotePendingLogout();
  if(pending){const r=await remoteAPI('/session');if(r.ok){const a=await r.json();return response({csrf:a.csrf})}if(r.status!==401)return response({error:'unavailable'},r.status)}
  if(!pending&&await remoteRestore())return response({csrf:remoteSession});
  return response({error:'login_required'},401)
 }
 if(!remotePrivate||!await remoteValidateSession())return response({error:'login_required'},401);
 if(method!=='GET')return response({error:'read_only'},405);
 if(route==='/api/session')return response({csrf:remoteSession});
 const epoch=remoteEpoch;let data;
 if(route==='/api/live'||route==='/api/alerts'){
  const cached=remoteETags.get('live');if(!liveBundle||!cached||cached.expires*1000<=Date.now()||Date.now()-liveRead>110000){liveBundle=await remoteGet('live',epoch);liveRead=Date.now()}
  if(route==='/api/live')data=liveBundle.live;else data=liveBundle.alerts
 }else{
  const cached=remoteETags.get('reports');if(!reportBundle||!cached||cached.expires*1000<=Date.now()||Date.now()-reportRead>120000){reportBundle=await remoteGet('reports',epoch);reportRead=Date.now()}
  if(route==='/api/catalog'){
    let overlay=null,metadataOverlay=null,blankOverlay=null,pricePlanOverlay=null,wanpyPlanOverlay=null;
    try{
     const cachedLive=remoteETags.get('live');
     if(!liveBundle||!cachedLive||cachedLive.expires*1000<=Date.now()||Date.now()-liveRead>110000){liveBundle=await remoteGet('live',epoch);liveRead=Date.now()}
     overlay=liveBundle?.stock_overlay||null;metadataOverlay=liveBundle?.catalog_metadata_overlay||null;blankOverlay=liveBundle?.blank_sku_stock_overlay||null;pricePlanOverlay=liveBundle?.catalog_price_plan_overlay||null;wanpyPlanOverlay=liveBundle?.catalog_wanpy_plan_overlay||null
    }catch(e){if(e.status===401||e.status===403)throw e}
    data=await applyStockOverlay(reportBundle.catalog,overlay,Date.now(),reportBundle.stock_overlay_version===1?reportBundle.reports_full_sync:null)
     const hashFn=async s=>Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(s)))).map(x=>x.toString(16).padStart(2,'0')).join('');
     data=await applyMetadataOverlay(reportBundle.catalog,data,metadataOverlay,Date.now(),reportBundle.reports_full_sync,hashFn)
     if(blankOverlay&&reportBundle.stock_overlay_version===1)data=await applyBlankSkuEnvelope(reportBundle.catalog,data,blankOverlay,overlay,metadataOverlay,Date.now(),reportBundle.reports_full_sync,hashFn)
     if(pricePlanOverlay&&reportBundle.stock_overlay_version===1)data=await ownerPricePlan.applyPricePlan(reportBundle.catalog,data,pricePlanOverlay,overlay,metadataOverlay,Date.now(),reportBundle.reports_full_sync,hashFn)
     if(wanpyPlanOverlay&&reportBundle.stock_overlay_version===1)data=await wanpyPlan.applyWanpyPlan(reportBundle.catalog,data,wanpyPlanOverlay,overlay,metadataOverlay,Date.now(),reportBundle.reports_full_sync,hashFn)
   }
  else if(route.startsWith('/api/report/'))data=reportBundle.reports[route.slice('/api/report/'.length)];
  if(data){
   const k=route==='/api/catalog'?'items':'rows',q=(u.searchParams.get('q')||'').toLocaleLowerCase(),page=Number(u.searchParams.get('page')||1);
   if(q.length>120||!Number.isInteger(page)||page<1||page>1000)return response({error:'bad_query'},400);
   const rows=q?data[k].filter(x=>JSON.stringify(x).toLocaleLowerCase().includes(q)):data[k];
   data={...data,total:rows.length,page,page_size:40,[k]:rows.slice(40*(page-1),40*page)}
  }
 }
 if(remoteEpoch!==epoch||!remotePrivate)return response({error:'login_required'},401);
 if(!data)return response({error:'snapshot_unavailable'},503);return response(data)
 }catch(e){if(e.status===401||e.status===403){await remoteLock('Сеанс завершён. Войдите снова.',false);return response({error:'login_required'},401)}return response({error:'snapshot_unavailable'},503)}
}
function remoteShowFingerprint(fingerprint){
 const el=document.getElementById('ownerFingerprint');
 if(el&&/^[\da-f]{64}$/.test(fingerprint||'')){el.textContent='Отпечаток ключа (SHA-256): '+fingerprint;el.hidden=false}
}
let remoteAdminStatus=null,remoteOfflineStarted=0,remoteOfflineActivity=0;
function remoteStatusText(message){document.getElementById('ownerSetupStatus').textContent=message}
async function remoteRefreshSetup(){
 const setup=document.getElementById('ownerEnroll'),form=document.getElementById('loginForm'),admin=document.getElementById('ownerAdmin');
 setup.hidden=true;admin.hidden=true;form.hidden=true;remoteAdminStatus=null;
 if(!remoteSubtle()){remoteStatusText('Требуется защищённое HTTPS-подключение и Web Crypto.');return}
 try{
  const st=await remoteJSON('/status');remoteAdminStatus=st;
  form.hidden=st.enrolled!==true;setup.hidden=st.enrolled===true||st.can_enroll!==true;
  admin.hidden=st.enrolled!==true||st.can_admin!==true;
  if(st.enrolled)remoteStatusText('Войдите с паролем мобильного приложения.');
  else if(st.can_enroll)remoteStatusText('Создайте один новый пароль мобильного приложения. Он нужен и для входа, и для расшифровки.');
  else remoteStatusText('Первичную настройку может выполнить только владелец. Сначала войдите в закрытую панель.');
  if(st.fingerprint)remoteShowFingerprint(st.fingerprint)
 }catch(e){remoteStatusText('Сервис настройки недоступен. Офлайн-снимок можно открыть отдельно, если он ранее сохранён.')}
}
async function remoteAdminAction(kind){
 try{
  const st=await remoteJSON('/status');if(!st.enrolled||st.can_admin!==true||typeof st.csrf!=='string')throw Error('admin required');
  let payload;
  if(kind==='revoke'){
   if(!window.confirm('Отозвать все мобильные сессии? Для входа снова потребуется пароль.'))return;
   payload={confirm:'REVOKE'}
  }else{
   if(!/^[\da-f]{64}$/.test(st.fingerprint||'')||!window.confirm('Сбросить ключ мобильного приложения? Старые облачные снимки не будут доступны. Понадобится повторно создать пароль и подтвердить новый отпечаток на компьютере.'))return;
   payload={confirm:'RESET',fingerprint:st.fingerprint}
  }
  await remoteJSON('/'+kind,'POST',payload,st.csrf);await remoteLock('Сеансы закрыты.',false);
  if(kind==='reset'){const el=document.getElementById('ownerFingerprint');el.hidden=true;el.textContent='';try{await clearDB()}catch(e){}}
  await remoteRefreshSetup()
 }catch(e){remoteStatusText('Действие не выполнено. Проверьте подключение и авторизацию владельца.')}
}
function remoteInitSetup(){
 document.getElementById('ownerEnrollForm').onsubmit=async e=>{
  e.preventDefault();if(remoteEnrollPending)return;
  let p=document.getElementById('ownerPassword').value,again=document.getElementById('ownerConfirm').value;
  document.getElementById('ownerPassword').value='';document.getElementById('ownerConfirm').value='';
  if(!remotePasswordOK(p)||p!==again){remoteStatusText('Пароль должен содержать не менее 16 символов. Повторите его без ошибок.');return}
  remoteEnrollPending=true;const button=document.getElementById('ownerEnrollSubmit');button.disabled=true;
  try{
   remoteStatusText('Создаём ключ шифрования. Это может занять несколько секунд.');
   const st=await remoteJSON('/status');if(st.enrolled||st.can_enroll!==true)throw Error('admin required');
   const fingerprint=await remoteEnroll(p,st.csrf);
   await remoteRefreshSetup();remoteShowFingerprint(fingerprint);
   remoteStatusText('Пароль создан. Сверьте отпечаток SHA-256 на компьютере магазина перед публикацией данных. Теперь можно войти с новым паролем.')
  }catch(e){remoteStatusText('Настройка не завершена. Проверьте вход владельца и подключение.')}
  finally{p=again='';button.disabled=false;remoteEnrollPending=false}
 };
 document.getElementById('logout').addEventListener('click',()=>{remoteClear();remoteForget()},{capture:true});
 document.getElementById('ownerRevoke').onclick=()=>remoteAdminAction('revoke');document.getElementById('ownerReset').onclick=()=>remoteAdminAction('reset');
 document.getElementById('ownerRetry').onclick=remoteRefreshSetup;
 remoteRefreshSetup()
}
function remoteActivityEvent(){
 const now=Date.now();if(remotePrivate){if(remoteExpired(now)){remoteLock('Сеанс заблокирован. Войдите снова.');return}remoteActivity=now}
 else if(typeof view!=='undefined'&&view.offline){if(!remoteOfflineStarted)remoteOfflineStarted=now;remoteOfflineActivity=now}
}
for(const event of ['pointerdown','keydown','touchstart','scroll'])window.addEventListener(event,remoteActivityEvent,{passive:true,capture:true});
async function remoteTick(){
 if(remoteExpired()){await remoteLock('Сеанс заблокирован. Войдите снова.');return}
 if(typeof view!=='undefined'&&view.offline){const now=Date.now();if(!remoteOfflineStarted)remoteOfflineStarted=remoteOfflineActivity=now;if(now-remoteOfflineStarted>=28800000||now-remoteOfflineActivity>=1200000){remoteOfflineStarted=remoteOfflineActivity=0;remoteClearApp('Офлайн-сеанс заблокирован. Откройте снимок снова.')}return}
 remoteOfflineStarted=remoteOfflineActivity=0;
 if(remotePrivate){
  for(const [kind,entry] of remoteETags){
   if(entry.expires*1000>Date.now())continue;
   remoteETags.delete(kind);
   if(kind==='live'){liveBundle=null;liveRead=0}else{reportBundle=null;reportRead=0}
   try{for(const key of [...cache.keys()]){if((kind==='live')===key.startsWith('/api/live'))cache.delete(key)}
    if((kind==='live')===(view.tab==='live')){view.epoch++;view.current=null;document.getElementById('content').replaceChildren();fresh(null,null,true);status('Срок действия снимка истёк. Обновите данные.',true)}
   }catch(e){}
  }
 }
 if(!remotePrivate||document.visibilityState!=='visible'||!navigator.onLine||remoteCheckPending)return;
 remoteCheckPending=true;try{await remoteValidateSession()}catch(e){}finally{remoteCheckPending=false}
}
document.addEventListener('DOMContentLoaded',remoteInitSetup);
async function remoteResume(){
 if(document.visibilityState==='hidden'||remotePendingLogout()||typeof view==='undefined'||view.offline)return;
 if(view.authenticated&&remotePrivate){remoteCheck=0;remoteTick();return}
 try{if(!await remoteRestore())return;view.epoch++;cache.clear();view.current=null;view.authenticated=true;view.offline=false;view.csrf=remoteSession;showApp();drawNav();load(true)}catch(e){}
}
function remoteSleep(){remoteClear();remoteClearApp('');remoteOfflineStarted=remoteOfflineActivity=0}
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')remoteResume();else remoteSleep()});
window.addEventListener('pageshow',e=>{if(e.persisted)remoteResume()});
window.addEventListener('online',remoteResume);
window.addEventListener('offline',()=>{if(remotePrivate&&(document.visibilityState!=='visible'||remoteExpired()))remoteSleep()});
setInterval(()=>{if(!remotePrivate&&document.visibilityState==='visible'&&!remotePendingLogout()&&!(typeof view!=='undefined'&&view.offline))remoteResume();else remoteTick()},15000);
window.addEventListener('pagehide',remoteSleep);
