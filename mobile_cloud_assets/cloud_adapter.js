'use strict';
// Owner password unlocks only in browser; no password is sent to server.
const remoteNativeFetch=window.fetch.bind(window);
let remotePhrase=null, remoteSession=null, remoteEpoch=0, reportBundle=null, reportRead=0, liveBundle=null, liveRead=0;
const response=(data,status=200)=>new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}});
const remoteETags=new Map();
const b64=s=>Uint8Array.from(atob(s),c=>c.charCodeAt(0));
async function remoteDecode(e,kind,pass){
 if(e.v!==1||e.kind!==kind||!Number.isInteger(e.created)||!Number.isInteger(e.expires)||e.expires*1000<=Date.now()||e.created*1000>Date.now()+30000||e.expires-e.created>(kind==='live'?86400:172800))throw Error('bad_envelope');
 const salt=b64(e.salt),iv=b64(e.nonce),cipher=b64(e.cipher);
 if(salt.length!==16||iv.length!==12||cipher.length>(kind==='live'?400000:2000000))throw Error('size');
 const raw=await crypto.subtle.importKey('raw',new TextEncoder().encode(pass),'PBKDF2',false,['deriveKey']);
 const key=await crypto.subtle.deriveKey({name:'PBKDF2',salt,iterations:310000,hash:'SHA-256'},raw,{name:'AES-GCM',length:256},false,['decrypt']);
 const clear=await crypto.subtle.decrypt({name:'AES-GCM',iv,additionalData:new TextEncoder().encode('NexusMobileCloud-v1:'+kind+':'+e.created+':'+e.expires)},key,cipher);
 return JSON.parse(new TextDecoder().decode(clear))
}
async function remoteGet(kind,pass,epoch){
 const prior=remoteETags.get(kind),headers={};
 if(prior)headers['If-None-Match']=prior.etag;
 const r=await remoteNativeFetch('/mobile-cloud/v1/cache/'+kind,{credentials:'same-origin',redirect:'error',cache:'no-store',headers});
 if(r.status===304&&prior){if(remoteEpoch!==epoch||prior.expires*1000<=Date.now())throw Error('expired');return prior.data}
 if(!r.ok)throw Object.assign(Error('unavailable'),{status:r.status});
 const e=await r.json(),result=await remoteDecode(e,kind,pass);
 if(remoteEpoch!==epoch)throw Error('session ended');
 const etag=r.headers.get('ETag');if(etag)remoteETags.set(kind,{etag,expires:e.expires,data:result});return result
}
function remoteClear(){remoteETags.clear();remoteEpoch++;remotePhrase=null;remoteSession=null;reportBundle=null;liveBundle=null;reportRead=0;liveRead=0}
async function cloudFetch(path,options={}){
 const u=new URL(path,location.origin),route=u.pathname,method=options.method||'GET';
 if(u.origin!==location.origin||!route.startsWith('/api/'))throw Error('unsupported route');
 try{
 if(route==='/api/login'&&method==='POST'){
   remoteClear();const epoch=remoteEpoch,p=JSON.parse(options.body).password;
   if(typeof p!=='string'||p.length<16||p.length>256)return response({error:'bad_password'},401);
   liveBundle=await remoteGet('live',p,epoch);liveRead=Date.now();remotePhrase=p;remoteSession=crypto.randomUUID();return response({csrf:remoteSession})
 }
 if(route==='/api/logout'&&method==='POST'){remoteClear();return response({ok:true})}
 if(!remotePhrase)return response({error:'login_required'},401);
 if(method!=='GET')return response({error:'read_only'},405);
 if(route==='/api/session')return response({csrf:remoteSession});
 const epoch=remoteEpoch;let data;
 if(route==='/api/live'||route==='/api/alerts'){
   if(!liveBundle||Date.now()-liveRead>110000){liveBundle=await remoteGet('live',remotePhrase,epoch);liveRead=Date.now()}
   if(route==='/api/live')data=liveBundle.live;else data=liveBundle.alerts
 }else{
   if(!reportBundle||Date.now()-reportRead>120000){reportBundle=await remoteGet('reports',remotePhrase,epoch);reportRead=Date.now()}
   if(route==='/api/catalog')data=reportBundle.catalog;
   else if(route.startsWith('/api/report/'))data=reportBundle.reports[route.slice('/api/report/'.length)];
   if(data){
      const k=route==='/api/catalog'?'items':'rows',q=(u.searchParams.get('q')||'').toLocaleLowerCase(),page=Number(u.searchParams.get('page')||1);
      if(q.length>120||!Number.isInteger(page)||page<1||page>1000)return response({error:'bad_query'},400);
      const rows=q?data[k].filter(x=>JSON.stringify(x).toLocaleLowerCase().includes(q)):data[k];
      data={...data,total:rows.length,page,page_size:40,[k]:rows.slice(40*(page-1),40*page)}
   }
 }
 if(!data)return response({error:'snapshot_unavailable'},503);
 return response(data)
 }catch(e){if(e.status===401){remoteClear();return response({error:'login_required'},401)}return response({error:'snapshot_unavailable'},503)}
}
window.addEventListener('pagehide',remoteClear);
