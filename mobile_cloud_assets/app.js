'use strict';
const $=id=>document.getElementById(id),cache=new Map(),view={tab:'live',csrf:null,authenticated:false,offline:false,page:1,query:'',epoch:0,current:null};
const names={live:'Сегодня',catalog:'Остатки',prices:'Цены',purchases:'Закупки',finance:'Финансы',packing:'Фасовка',bonus:'ЭвоБонус',smart:'Smart Pricing',crm:'Nexus CRM',crm_baskets:'Совместные покупки',crm_demand:'Спрос',crm_notifications:'Рассылки и бронь'};
const rub=v=>v==null?'—':new Intl.NumberFormat('ru-RU',{maximumFractionDigits:2}).format(v)+' ₽';
const num=v=>v==null?'—':new Intl.NumberFormat('ru-RU',{maximumFractionDigits:3}).format(v);
const str=v=>v===null||v===undefined||v===''?'—':Array.isArray(v)?v.join(', '):String(v);
const fmt=v=>v?new Date(v).toLocaleString('ru-RU',{timeZone:'Europe/Moscow'}):'—';
function node(tag,text,cls){const n=document.createElement(tag);if(text!==undefined)n.textContent=str(text);if(cls)n.className=cls;return n}
function status(text,bad=false){$('status').textContent=text;$('status').className=bad?'warn':'ok'}
function lines(obj){const dl=node('dl');for(const [k,v] of Object.entries(obj)){dl.append(node('dt',k),node('dd',v))}return dl}
function card(title,obj){const d=node('details',undefined,'card');d.append(node('summary',title),lines(obj));return d}
function metric(k,v){const d=node('div',undefined,'card metric');d.append(node('span',k),node('b',v));return d}
function xhr(path,method='GET',body,csrf){
 const headers={};if(method==='POST'){headers['Content-Type']='application/json';headers['X-Nexus-Request']='1';if(csrf)headers['X-CSRF-Token']=csrf}
 return cloudFetch(path,{method,headers,body:body===undefined?undefined:JSON.stringify(body),credentials:'same-origin',cache:'no-store',redirect:'error'})
}
async function clearDB(){
 try{const db=await openDB();await tx(db,'readwrite',s=>s.clear());db.close();return true}catch(e){return false}
}
function openDB(){return new Promise((res,rej)=>{const r=indexedDB.open('nexus-mobile-cloud-private',1);r.onupgradeneeded=()=>r.result.createObjectStore('encrypted');r.onsuccess=()=>res(r.result);r.onerror=()=>rej(r.error)})}
function tx(db,mode,fn){return new Promise((res,rej)=>{const t=db.transaction('encrypted',mode),r=fn(t.objectStore('encrypted'));t.oncomplete=()=>res(r.result);t.onerror=()=>rej(t.error);t.onabort=()=>rej(t.error)})}
const aad=new TextEncoder().encode('NexusStockMobile-offline-v1');
async function key(pass,salt){
 const raw=await crypto.subtle.importKey('raw',new TextEncoder().encode(pass),'PBKDF2',false,['deriveKey']);
 return crypto.subtle.deriveKey({name:'PBKDF2',salt,iterations:310000,hash:'SHA-256'},raw,{name:'AES-GCM',length:256},false,['encrypt','decrypt'])
}
let saveJob=Promise.resolve();
$('offlineForm').onsubmit=e=>{
 e.preventDefault();const pass=$('offlinePass').value,again=$('offlineConfirm').value;
 $('offlinePass').value='';$('offlineConfirm').value='';
 if(!view.authenticated||view.offline||!crypto.subtle||pass.length<12||pass!==again){status('Фразы не совпадают, слишком короткие или шифрование недоступно.',true);return}
 const epoch=view.epoch,entries=[...cache.entries()].map(([k,x])=>[k,{data:x.data,at:x.at}]);if(!entries.length){status('Сначала откройте разделы.',true);return}
 saveJob=(async()=>{try{
 const saved=Date.now(),expires=saved+24*3600000,salt=crypto.getRandomValues(new Uint8Array(16)),iv=crypto.getRandomValues(new Uint8Array(12));
 const plain=new TextEncoder().encode(JSON.stringify({v:1,saved,expires,entries}));
 if(plain.length>6_000_000)throw new Error('size');
 const cipher=await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:aad},await key(pass,salt),plain);
 if(epoch!==view.epoch)return;
 const db=await openDB();if(epoch!==view.epoch){db.close();return}
 await tx(db,'readwrite',s=>s.put({v:1,salt,iv,cipher,saved,expires},'snapshot'));db.close();
 if(epoch===view.epoch)status('Зашифрованный снимок '+fmt(saved)+' сохранён на 24 часа.');
 }catch(err){status('Не удалось сохранить защищённый снимок.',true)}})()
};
$('unlockForm').onsubmit=async e=>{
 e.preventDefault();const pass=$('unlockPassword').value;$('unlockPassword').value='';
 if(!crypto.subtle){status('Без защищённого контекста офлайн-шифрование недоступно.',true);return}
 try{
 const db=await openDB();const rec=await tx(db,'readonly',s=>s.get('snapshot'));db.close();
 if(!rec||rec.v!==1||Date.now()>=rec.expires){await clearDB();throw new Error('expired')}
 const plain=await crypto.subtle.decrypt({name:'AES-GCM',iv:rec.iv,additionalData:aad},await key(pass,rec.salt),rec.cipher);
 const data=JSON.parse(new TextDecoder().decode(plain));if(data.v!==1||data.expires!==rec.expires||Date.now()>=data.expires||!Array.isArray(data.entries))throw new Error('invalid');
 view.epoch++;cache.clear();for(const [k,v] of data.entries)if(typeof k==='string'&&k.startsWith('/api/')&&v&&v.data)cache.set(k,v);
 view.authenticated=false;view.offline=true;view.csrf=null;showApp();view.tab='live';view.page=1;view.query='';$('search').value='';drawNav();await load(true);
 status('ОФЛАЙН · сохранено '+fmt(data.saved)+' · только загруженные ранее разделы; данные не актуальны.',true)
 }catch(err){status('Неверная фраза, снимок истёк или не найден.',true)}
};
function endpoint(){const q=new URLSearchParams({q:view.query,page:String(view.page)});return view.tab==='live'?'/api/live':view.tab==='catalog'?'/api/catalog?'+q:'/api/report/'+view.tab+'?'+q}
function findCache(path){if(cache.has(path))return cache.get(path);if(view.offline){const prefix=path.split('?')[0];return [...cache].reverse().find(([k])=>k.split('?')[0]===prefix)?.[1]}return undefined}
function showApp(){$('login').hidden=true;$('app').hidden=false;$('logout').hidden=false;$('offlineSettings').hidden=view.offline;$('refresh').disabled=view.offline;$('scan').disabled=false}
function drawNav(){$('tabs').querySelectorAll('button').forEach(b=>b.setAttribute('aria-current',String(b.dataset.tab===view.tab||(b.dataset.tab==='crm'&&view.tab.startsWith('crm_')))))}
function showLogin(){loadingPath=null;retryFailures=0;retryAt=0;freshnessData=null;freshnessFailed=false;freshnessPath=null;$('login').hidden=false;$('app').hidden=true;$('logout').hidden=true;$('content').replaceChildren();$('password').value='';$('hint').textContent='';$('more').hidden=true;$('prev').hidden=true;stopCamera()}
// Data age is derived from the source snapshot, never from a browser fetch time.
// Separate partial evidence for cards with empty article code; never upgrade v1/v2 global freshness.
function blankSkuState(data,{now=Date.now(),online=true,offline=false,failed=false}={}){
 if(data?.blank_sku_stock_status!=='partial')return 'none';
 if(offline||!online||failed||data?.error)return 'stale';
 const ms=Date.parse(data.blank_sku_stock_as_of||'');
 return Number.isFinite(ms)&&ms<=now&&now-ms<=300000&&Number.isSafeInteger(data.blank_sku_stock_changes)&&data.blank_sku_stock_changes>0&&Number.isSafeInteger(data.blank_sku_stock_omitted)&&data.blank_sku_stock_omitted>=0?'fresh':'stale'
}
function blankSkuRowLabel(data,{now=Date.now(),online=true,offline=false,failed=false}={}){
 return blankSkuState(data,{now,online,offline,failed})==='fresh'?'Остаток по уникальному штрихкоду, подтверждён':'Исторический остаток по штрихкоду; актуальность не подтверждена'
}
function pricePlanFresh(data,{now=Date.now(),online=true,offline=false,failed=false}={}){
 const ms=Date.parse(data?.price_plan_as_of||'');
 return data?.price_plan_status==='partial'&&data.price_plan_changes===4&&!offline&&online&&!failed&&!data.error&&Number.isFinite(ms)&&ms<=now&&now-ms<=300000
}
function pricePlanRowLabel(data,options){
 return pricePlanFresh(data,options)?'Цена подтверждена по отдельному плану; штрихкод не менялся':'Цена по плану; свежесть не подтверждена'
}
function freshnessState(data,{tab='live',now=Date.now(),online=true,offline=false,failed=false}={}){
 const catalogOverlay=tab==='catalog'&&['overlay','partial_overlay'].includes(data?.stock_source);
 const stamp=(catalogOverlay?data?.stock_as_of:null)||data?.last_sync||data?.as_of||null,ms=Date.parse(stamp||'');
 const valid=Number.isFinite(ms)&&ms<=now+60000;
 const result=(state,label)=>({state,label,stamp:valid?stamp:null,age:valid?Math.max(0,Math.floor((now-ms)/60000)):null});
 if(offline||!online)return result('offline','Нет связи · данные не обновляются');
 if(failed||data?.error)return result('error','Последнее обновление не удалось');
 if(!valid)return result('unknown','Актуальность не подтверждена');
 if(tab==='catalog'){
  if(!catalogOverlay)return result('stale','Оперативный остаток не подтверждён · показан полный снимок');
  if(data.stock_source==='partial_overlay')return result('stale',now-ms>7*60000?'Частичное обновление устарело':'Частично актуально · проверено изменений '+str(data.stock_changes)+', пропущено '+str(data.stock_omitted_total));
  if(data.blank_sku_stock_status==='partial')return result('stale','Остатки без артикула подтверждены частично');
  return now-ms>7*60000?result('stale','Остатки не подтверждены за последние 7 минут'):result('fresh','Остатки по облаку Эвотор · изменения до 2 мин, при неизменности контроль до 6 мин')
 }
 if(tab!=='live')return now-ms>24*3600000?result('stale','Снимок старше 24 часов'):result('fresh','Снимок не старше 24 часов');
 const msk=new Date(now+3*3600000),hour=msk.getUTCHours();
 if(hour>=10&&hour<21)return now-ms>5*60000?result('stale','Данные отстают более чем на 5 минут'):result('fresh','Обновлено недавно');
 const expected=Date.UTC(msk.getUTCFullYear(),msk.getUTCMonth(),msk.getUTCDate()-(hour<10?1:0),18);
 if(ms<expected-5*60000)return result('stale','Нет снимка к концу рабочего дня');
 return result('closed','Вне графика обновления 10:00–21:00 МСК');
}
function wanpyPlanFresh(data,{now=Date.now(),online=true,offline=false,failed=false}={}){
 const ms=Date.parse(data?.wanpy_plan_as_of||'');
 return data?.wanpy_plan_status==='partial'&&data.wanpy_plan_changes===5&&!offline&&online&&!failed&&!data.error&&Number.isFinite(ms)&&ms<=now&&now-ms<=300000
}
function wanpyPlanRowLabel(data,options){
 return wanpyPlanFresh(data,options)?'Wanpy:  цена и остаток подтверждены по штрихкоду':'Wanpy: актуальность не подтверждена'
}
let freshnessData=null,freshnessFailed=false,freshnessPath=null;
function paintFreshness(){
 const el=$('freshness');if(!el)return;
 const st=freshnessState(freshnessData,{tab:view.tab,online:navigator.onLine,offline:view.offline,failed:freshnessFailed});
 const suffix=st.stamp?' · Последняя синхронизация: '+fmt(st.stamp)+' МСК · '+(st.age>=1440?Math.floor(st.age/1440)+' д. '+Math.floor(st.age%1440/60)+' ч.':st.age>=60?Math.floor(st.age/60)+' ч. '+st.age%60+' мин.':st.age+' мин. назад'):' · Время последней синхронизации неизвестно';
 const msg=st.label+suffix;if(el.textContent!==msg)el.textContent=msg;
 el.dataset.state=st.state;
}
function fresh(data,entry,failed=false){freshnessData=data;freshnessFailed=failed;paintFreshness();
 const st=freshnessState(data,{tab:view.tab,online:navigator.onLine,offline:view.offline,failed});status(st.label+(st.stamp?' · '+fmt(st.stamp)+' МСК':''),!['fresh','closed'].includes(st.state))}
const crmTabs=['crm','crm_baskets','crm_demand','crm_notifications'];
function crmMenu(root){
 const menu=node('div');menu.className='crm-subnav';
 for(const key of crmTabs){
  const b=node('button',key==='crm'?'Обзор':names[key]);b.type='button';b.setAttribute('aria-current',String(view.tab===key));b.onclick=()=>{stopCamera();view.tab=key;view.query='';view.page=1;$('search').value='';drawNav();load()};menu.append(b)
 }root.append(menu,node('p','Аналитика по обезличенным чекам. Рассылки и бронирование пока не активны.','warn'))
}
function crmPending(){const root=$('content');root.replaceChildren();$('more').hidden=true;$('prev').hidden=true;crmMenu(root);root.append(node('h2',names[view.tab]),node('p','Отчёт пока недоступен. Данные CRM появятся после успешного обновления снимка.','warn'));status('CRM: ожидается обновление данных.',true)}
let fetchSeq=0,loadingPath=null,retryFailures=0,retryAt=0;
function retryVisible(){if(document.visibilityState!=='visible'||!view.authenticated||view.offline||!navigator.onLine||loadingPath!==null)return;if(freshnessFailed&&Date.now()>=retryAt)load(true)}
async function load(force=false){
 const path=endpoint();if(loadingPath===path)return;loadingPath=null;const epoch=view.epoch,seq=++fetchSeq,existing=findCache(path);
 if(path!==freshnessPath){freshnessPath=path;freshnessData=existing?.data||null;freshnessFailed=false;retryFailures=0;retryAt=0;paintFreshness()}
 if(view.offline||!navigator.onLine){if(existing){freshnessFailed=true;render(existing.data);fresh(existing.data,existing,true)}else{$('content').textContent='Этот раздел не был сохранён офлайн.';fresh(null,null,true);status('Нет связи или сохранённого раздела.',true)}return}
 if(!view.authenticated)return;
 if(existing&&!force&&view.tab!=='live'&&Date.now()-existing.at<120000&&!freshnessFailed){render(existing.data);fresh(existing.data,existing);return}
 loadingPath=path;
 try{
 const headers={};if(existing?.etag)headers['If-None-Match']=existing.etag;
 const r=await cloudFetch(path,{credentials:'same-origin',headers,cache:'no-store',redirect:'error'});
 if(epoch!==view.epoch||seq!==fetchSeq)return;
 if(r.status===401){view.authenticated=false;cache.clear();view.current=null;showLogin();status('Сессия истекла. Войдите заново.',true);return}
 let entry=existing;
 if(r.status!==304){if(!r.ok)throw Object.assign(new Error('request'),{status:r.status});entry={data:await r.json(),at:Date.now(),etag:r.headers.get('ETag')}}
 if(epoch!==view.epoch||seq!==fetchSeq||!entry)return;
 if(cache.size>=100&&!cache.has(path))cache.delete(cache.keys().next().value);cache.set(path,entry);view.current=entry;retryFailures=0;retryAt=0;render(entry.data);fresh(entry.data,entry);if(view.tab==='live')loadAlerts(epoch,seq)
 }catch(err){if(epoch!==view.epoch||seq!==fetchSeq)return;retryFailures=Math.min(5,retryFailures+1);retryAt=Date.now()+Math.min(300000,30000*2**(retryFailures-1));if(existing){freshnessFailed=true;render(existing.data);fresh(existing.data,existing,true)}else{fresh(null,null,true);if(crmTabs.includes(view.tab)){crmPending()}else $('content').textContent=err.status===503?'Снимок недоступен. Возможно, данные с компьютера магазина ещё не поступили в облако или истекли.':'Не удалось загрузить раздел.';status('Повторим автоматически; данные пока не подтверждены.',true)}}finally{if(seq===fetchSeq)loadingPath=null}
}
function render(data){
 const root=$('content');root.replaceChildren();$('more').hidden=true;$('prev').hidden=true;
 if(view.tab==='live'){live(root,data);return}
 if(crmTabs.includes(view.tab))crmMenu(root);
 const isCat=view.tab==='catalog',items=data[isCat?'items':'rows']||[];
 let selected=items;
 if(view.offline&&view.query)selected=items.filter(x=>JSON.stringify(x).toLowerCase().includes(view.query.toLowerCase()));
 root.append(node('h2',names[view.tab]),node('p','Полный снимок: '+fmt(data.as_of)+' МСК · '+str(data.total)+' позиций'+(data.simulation_only?' · только моделирование':'')));
 if(isCat){
  if(data.stock_source==='overlay')root.append(node('p','Количество по облаку Эвотор: '+fmt(data.stock_as_of)+' МСК. Изменения проверяются каждые 2 мин; без изменений контрольный снимок до 6 мин. Цены и карточки из полного снимка.','ok'));
  else if(data.stock_source==='partial_overlay')root.append(node('p','Частично обновлено: '+str(data.stock_changes)+' изменений · '+fmt(data.stock_as_of)+' МСК. Пропущено '+str(data.stock_omitted_total)+' позиций, в том числе новых '+str(data.stock_omitted?.new)+' (появятся после полной синхронизации). Остальные остатки из полного снимка; цены и карточки не обновлены.','warn'));
  else root.append(node('p','Оперативный остаток недоступен. Показаны данные полного снимка.','warn'))
 }
 if(isCat&&data.wanpy_plan_status==='partial'){
   root.append(node('p',wanpyPlanFresh(data,{online:navigator.onLine,offline:view.offline,failed:freshnessFailed})?'Wanpy: подтверждены цены и остатки 5 отдельных товаров на '+fmt(data.wanpy_plan_as_of)+' МСК. Остальные позиции без повышения статуса.':'Wanpy: свежесть отдельного плана не подтверждена.','warn'));
 }
 if(isCat&&data.price_plan_status==='partial'){
   if(pricePlanFresh(data,{online:navigator.onLine,offline:view.offline,failed:freshnessFailed}))root.append(node('p','Четыре цены по согласованному плану подтверждены: '+fmt(data.price_plan_as_of)+' МСК. Только цены; штрихкоды и остатки не изменялись.','warn'));
   else root.append(node('p','Свежесть четырёх цен по отдельному плану не подтверждена.','warn'));
 }
 if(isCat&&data.blank_sku_stock_status==='partial'){
   const bs=blankSkuState(data,{online:navigator.onLine,offline:view.offline,failed:freshnessFailed});
   if(bs==='fresh')root.append(node('p','Остатки без артикула: '+str(data.blank_sku_stock_changes)+' по уникальным штрихкодам на '+fmt(data.blank_sku_stock_as_of)+' МСК; исключено '+str(data.blank_sku_stock_omitted)+'. Только остатки, цены и штрихкоды не изменялись.','warn'));
   else root.append(node('p','Остатки без артикула по штрихкодам устарели; свежесть не подтверждена.','warn'));
 }
 if(isCat){
   if(data.metadata_status==='current'&&!view.offline&&!freshnessFailed&&navigator.onLine&&Date.now()-Date.parse(data.metadata_as_of)<=300000)root.append(node('p','Цены и штрихкоды подтверждены: '+fmt(data.metadata_as_of)+' МСК.','ok'));
   else if(data.metadata_status==='partial'&&!view.offline&&!freshnessFailed&&navigator.onLine&&Date.now()-Date.parse(data.metadata_as_of)<=300000)root.append(node('p','Цены и штрихкоды частично подтверждены: '+fmt(data.metadata_as_of)+' МСК; неподтверждённых '+str(data.metadata_omitted)+'.','warn'));
   else root.append(node('p','Актуальность цен и штрихкодов не подтверждена; смотрите дату полного снимка.','warn'));
 }
 if(view.offline)root.append(node('p','Доступна только сохранённая страница.', 'warn'));
 if(isCat){
 selected.forEach(r=>root.append(card(str(r.name)+' · '+rub(r.price),{'Код':str(r.code),'Остаток':num(r.quantity)+' '+str(r.measure_name),'Источник остатка':r.stock_row_source==='wanpy_plan_verified'?wanpyPlanRowLabel(data,{online:navigator.onLine,offline:view.offline,failed:freshnessFailed}):r.stock_row_source==='blank_sku_overlay_verified'?blankSkuRowLabel(data,{online:navigator.onLine,offline:view.offline,failed:freshnessFailed}):r.stock_row_source==='overlay_verified'?'Эвотор, обновлено':'Полный снимок','Закупка':rub(r.cost_price),'Розничная цена':rub(r.price),'Штрихкоды':str(r.barcodes),'Источник цены и штрихкода':r.price_row_source==='wanpy_plan_verified'?wanpyPlanRowLabel(data,{online:navigator.onLine,offline:view.offline,failed:freshnessFailed}):r.price_row_source==='owner_price_plan_verified'?pricePlanRowLabel(data,{online:navigator.onLine,offline:view.offline,failed:freshnessFailed}):r.metadata_row_source==='overlay_verified'&&data.metadata_as_of&&!view.offline&&!freshnessFailed&&navigator.onLine&&Date.now()-Date.parse(data.metadata_as_of)<=300000?'Эвотор, '+fmt(data.metadata_as_of)+' МСК':'Полный/устаревший снимок','В продаже':r.allow_to_sell?'Да':'Нет'})))
 }else{
 selected.forEach(r=>{const obj={};(data.headers||[]).forEach((h,i)=>obj[h]=str(r[i]));root.append(card([r[0],r[1],r[2]].filter(Boolean).join(' · '),obj))})
 }
 if(!selected.length)root.append(node('p','Нет совпадений.'));
 $('more').hidden=view.offline||data.page*data.page_size>=data.total;$('prev').hidden=view.offline||data.page<=1;
}
let lastLiveSeen=null,salesNotice=null,lastAlerts=null;
function observeSales(d){
 if(!view.authenticated||view.offline||d.error||!d.last_sync||Date.now()-Date.parse(d.last_sync)>5*60000||d.summary?.checks==null)return;
 const day=d.last_sync.slice(0,10),next={stamp:d.last_sync,day,checks:d.summary.checks};
 if(lastLiveSeen&&lastLiveSeen.day===day&&Date.parse(next.stamp)>Date.parse(lastLiveSeen.stamp)&&next.checks>lastLiveSeen.checks)
  salesNotice='В новом снимке +'+(next.checks-lastLiveSeen.checks)+' чеков продаж · '+fmt(next.stamp)+' МСК';
 if(!lastLiveSeen||lastLiveSeen.day!==day)salesNotice=null;
 if(!lastLiveSeen||Date.parse(next.stamp)>=Date.parse(lastLiveSeen.stamp))lastLiveSeen=next
}
async function loadAlerts(epoch,seq){
 if(view.tab!=='live'||view.offline||!view.authenticated)return;
 const panel=$('liveAlerts');if(!panel)return;
 try{
  const headers={};if(lastAlerts?.etag)headers['If-None-Match']=lastAlerts.etag;
  const r=await cloudFetch('/api/alerts',{credentials:'same-origin',headers,cache:'no-store',redirect:'error'});
  if(epoch!==view.epoch||seq!==fetchSeq||view.tab!=='live')return;
  if(r.status!==304){if(!r.ok)throw Error('alert request');lastAlerts={data:await r.json(),etag:r.headers.get('ETag')}}
  if(epoch!==view.epoch||seq!==fetchSeq||!lastAlerts)return;
  const d=lastAlerts.data;panel.replaceChildren();
  if(salesNotice)panel.append(node('p',salesNotice,'ok'));
  if(d.reason){panel.append(node('p','Критические предупреждения по остаткам/ценам не рассчитаны: свежесть каталога или отчёта не подтверждена.','warn'));return}
  if(d.stock_total){panel.append(node('p','В свежем снимке нулевой остаток у '+d.stock_total+' товаров, продававшихся за 90 дней.','warn'));for(const x of d.stock)panel.append(node('p',str(x.code)+' · '+str(x.name)+' · 0 '+str(x.unit)))}
  if(d.risk_total){panel.append(node('p','Стресс-модель скидок/бонусов: '+d.risk_total+' цен ниже безопасного порога. Не фактический убыток.','warn'));for(const x of d.risk)panel.append(node('p',str(x.code)+' · '+str(x.name)+' · '+rub(x.price)+' / порог '+rub(x.stress_floor)))}
  if(!d.stock_total&&!d.risk_total)panel.append(node('p','В свежем подтверждённом снимке нет рассчитанных критических предупреждений.','ok'))
 }catch(e){if(epoch===view.epoch&&seq===fetchSeq){panel.replaceChildren(node('p','Предупреждения по запасам и ценам не обновились.','warn'))}}
}
function live(root,d){
 observeSales(d);const panel=node('div');panel.id='liveAlerts';if(salesNotice)panel.append(node('p',salesNotice,'ok'));if(view.offline)panel.append(node('p','Офлайн: текущие критические предупреждения недоступны.','warn'));root.append(panel);
 const a=d.summary||{},m=d.monthly||{},items=[['Выручка нетто',rub(a.net)],['До скидок',rub(a.gross)],['Чеки',num(a.checks)],['Продано шт',num(a.pcs)],['Продано кг',num(a.kg)],['Средний чек',rub(a.average)],['Карта',rub(a.card)],['Наличные',rub(a.cash)],['Скидки',rub(a.discount)],['Списано бонусов',rub(a.spend)],['Начислено бонусов',rub(a.earned)],['Возвраты',rub(a.refund)],['COGS',rub(a.cogs)],['Валовая прибыль',rub(a.gross_profit)],['Вклад после переменных затрат',rub(a.contribution)],['Прогноз до 21:00',rub(d.projection)],['Вчера к тому же времени',rub(d.yesterday?.net)],['Неделю назад к тому же времени',rub(d.week_ago?.net)],['Месяц, выручка',rub(m.net)],...(Number.isFinite(m.monthly_revenue_plan)&&m.monthly_revenue_plan>0?[['План продаж месяца'+(typeof m.monthly_revenue_plan_period==='string'&&/^\d{4}-(0[1-9]|1[0-2])$/.test(m.monthly_revenue_plan_period)?' ('+m.monthly_revenue_plan_period+')':''),rub(m.monthly_revenue_plan)]]:[]),['Цель чистой прибыли месяца',rub(m.profit_goal)]];
 const grid=node('div',undefined,'grid');items.forEach(([k,v])=>grid.append(metric(k,v)));root.append(node('h2','Сегодня · МСК'),grid);
 if(a.unknown_cost_lines||a.unknown_bonus_lines||a.unknown_unit_lines)root.append(node('p','Неполные данные: без закупки '+num(a.unknown_cost_lines)+', неизвестная единица '+num(a.unknown_unit_lines)+', бонусы не разбиты '+num(a.unknown_bonus_lines)+'. Чистая прибыль не подтверждена.','warn'));
 if(d.hours){const chart=node('div');root.append(node('h3','Выручка по часам'));let max=Math.max(1,...d.hours.map(v=>Math.abs(v||0)));d.hours.forEach((v,i)=>{const row=node('div');row.append(node('span',String(i+10)+':00 '+rub(v)));const p=node('progress');p.max=max;p.value=Math.abs(v||0);row.append(p);chart.append(row)});root.append(chart)}
 root.append(node('h3','Лента продаж и возвратов'));
 const q=view.query.toLowerCase();
 const rows=(d.details||[]).filter(x=>[x.name,x.code,x.receipt].join(' ').toLowerCase().includes(q));
 rows.slice(0,100).forEach(r=>root.append(card((r.time?.slice(11,19)||'—')+' · '+str(r.name)+' · '+rub(r.net),{'Псевдоним чека':r.receipt,'Тип':r.kind==='SELL'?'Продажа':'Возврат','Код':r.code,'Количество':num(r.qty)+' '+str(r.unit),'Цена':rub(r.price),'Скидка':rub(r.discount),'Выручка':rub(r.net),'Закупка строки':rub(r.cost),'Валовой вклад':rub(r.profit),'Карта':rub(r.card),'Наличные':rub(r.cash)})));
 if(!rows.length)root.append(node('p','Нет строк по фильтру.'));
 for(const [title,list,field] of [['Топ по выручке',d.top,'net'],['Топ по валовой прибыли',d.profit_top,'profit'],['Категории по названию',d.categories,'net']]){root.append(node('h3',title));(list||[]).forEach(x=>root.append(node('p',str(x.name)+' · '+rub(x[field]))))}
}
$('tabs').querySelectorAll('button').forEach(b=>b.onclick=()=>{stopCamera();view.tab=b.dataset.tab;view.query='';view.page=1;$('search').value='';drawNav();load()});
let debounce;
$('search').oninput=()=>{clearTimeout(debounce);debounce=setTimeout(()=>{view.query=$('search').value.slice(0,120);view.page=1;load()},350)};
$('refresh').onclick=()=>load(true);$('more').onclick=()=>{view.page++;load(true)};$('prev').onclick=()=>{view.page=Math.max(1,view.page-1);load(true)};
$('loginForm').onsubmit=async e=>{e.preventDefault();const password=$('password').value;$('password').value='';
 try{const r=await xhr('/api/login','POST',{password});if(!r.ok)throw new Error('login');const a=await r.json();view.epoch++;cache.clear();lastLiveSeen=null;salesNotice=null;lastAlerts=null;view.csrf=a.csrf;view.authenticated=true;view.offline=false;localStorage.removeItem('nexusMobileCloudLogoutPending');showApp();view.tab='live';view.query='';view.page=1;drawNav();load(true)}catch(err){status('Вход не выполнен. Проверьте пароль или локальное подключение.',true)}};
$('logout').onclick=async()=>{const csrf=view.csrf,wasAuth=view.authenticated;view.epoch++;view.authenticated=false;view.offline=false;view.csrf=null;view.current=null;cache.clear();lastLiveSeen=null;salesNotice=null;lastAlerts=null;showLogin();
 try{localStorage.setItem('nexusMobileCloudLogoutPending','1')}catch(e){}
 await saveJob.catch(()=>{});const cleared=await clearDB();
 try{let token=wasAuth?csrf:null;if(!token){const s=await xhr('/api/session');if(s.ok)token=(await s.json()).csrf;else if(s.status===401)localStorage.removeItem('nexusMobileCloudLogoutPending')}if(token){const r=await xhr('/api/logout','POST',{},token);if(r.ok)localStorage.removeItem('nexusMobileCloudLogoutPending')}}catch(e){}
 status(cleared?'Данные на устройстве очищены. При отсутствии связи серверная сессия истечёт автоматически.':'Данные в памяти очищены; не удалось подтвердить удаление зашифрованного снимка. Очистите данные этого приложения в браузере.',!cleared);
};
function zxingDecode(canvas){
 if(!window.ZXing||!canvas.width||!canvas.height)return null;
 const z=window.ZXing,rgba=canvas.getContext('2d',{willReadFrequently:true}).getImageData(0,0,canvas.width,canvas.height).data;
 const lum=new Uint8ClampedArray(canvas.width*canvas.height);
 for(let i=0,j=0;i<rgba.length;i+=4,j++)lum[j]=(rgba[i]+2*rgba[i+1]+rgba[i+2])>>2;
 const hints=new Map([[z.DecodeHintType.POSSIBLE_FORMATS,[z.BarcodeFormat.EAN_13,z.BarcodeFormat.EAN_8,z.BarcodeFormat.CODE_128,z.BarcodeFormat.UPC_A,z.BarcodeFormat.QR_CODE]],[z.DecodeHintType.TRY_HARDER,true]]);
 try{
  const reader=new z.MultiFormatReader(),bitmap=new z.BinaryBitmap(new z.HybridBinarizer(new z.RGBLuminanceSource(lum,canvas.width,canvas.height)));
  return reader.decode(bitmap,hints).getText()
 }catch(e){return null}
}
let stream=null,scanEpoch=0,scanFrame=0;
function stopCamera(){scanEpoch++;if(scanFrame)cancelAnimationFrame(scanFrame);scanFrame=0;if(stream)stream.getTracks().forEach(t=>t.stop());stream=null;$('camera').srcObject=null;$('scanner').hidden=true}
$('scanStop').onclick=stopCamera;
$('scan').onclick=async()=>{
 stopCamera();
 if(!navigator.mediaDevices?.getUserMedia||(!('BarcodeDetector' in window)&&!window.ZXing)){$('hint').textContent='Камера недоступна. Введите штрихкод вручную.';$('search').focus();return}
 const token=scanEpoch;let detector=null;
 try{
  if('BarcodeDetector' in window){try{const supported=await BarcodeDetector.getSupportedFormats(),formats=supported.filter(v=>['ean_13','ean_8','code_128','upc_a','qr_code'].includes(v));if(formats.length)detector=new BarcodeDetector({formats})}catch(e){}}
  if(token!==scanEpoch)return;
  const acquired=await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'},width:{ideal:1280}},audio:false});
  if(token!==scanEpoch){acquired.getTracks().forEach(t=>t.stop());return}
  stream=acquired;$('camera').srcObject=stream;$('scanner').hidden=false;await $('camera').play();
  const canvas=document.createElement('canvas');let last=0;
  async function tick(ts){
   if(token!==scanEpoch)return;
   if(ts-last<350||!$('camera').videoWidth){scanFrame=requestAnimationFrame(tick);return}
   last=ts;let code=null;
   try{if(detector){const a=await detector.detect($('camera'));code=a.find(x=>/^[0-9]{8,14}$/.test(x.rawValue))?.rawValue||null}}catch(e){}
   if(token!==scanEpoch)return;
   if(!code&&window.ZXing){
    const v=$('camera'),w=Math.min(960,v.videoWidth),h=Math.round(v.videoHeight*w/v.videoWidth);
    if(w>0&&h>0){canvas.width=w;canvas.height=h;canvas.getContext('2d',{willReadFrequently:true}).drawImage(v,0,0,w,h);code=zxingDecode(canvas)}
   }
   if(token!==scanEpoch)return;
   if(code&&/^[0-9]{8,14}$/.test(code)){stopCamera();view.tab='catalog';drawNav();$('search').value=code;view.query=code;view.page=1;load(true);return}
   scanFrame=requestAnimationFrame(tick)
  }
  scanFrame=requestAnimationFrame(tick)
 }catch(err){stopCamera();$('hint').textContent='Не удалось получить доступ к камере. Введите код вручную.';$('search').focus()}
};
window.addEventListener('pagehide',stopCamera);
window.addEventListener('offline',()=>{if(view.authenticated||view.offline){status('Нет связи · последняя локальная информация не обновляется.',true);paintFreshness();stopCamera()}});
window.addEventListener('online',()=>{retryFailures=0;retryAt=0;paintFreshness();if(view.authenticated&&!view.offline)load(true)});
document.addEventListener('visibilitychange',()=>{if(document.visibilityState!=='visible')stopCamera();if(document.visibilityState==='visible'&&view.authenticated&&!view.offline&&['live','catalog'].includes(view.tab))load(true)});
setInterval(()=>{if(document.visibilityState==='visible'&&view.authenticated&&!view.offline&&!freshnessFailed&&['live','catalog'].includes(view.tab))load(true)},120000);
setInterval(retryVisible,30000);
setInterval(paintFreshness,60000);
async function start(){
 if('serviceWorker' in navigator){navigator.serviceWorker.register('/mobile-cloud/sw.js').catch(()=>{})}
 try{const r=await xhr('/api/session');if(!r.ok)throw new Error('session');const s=await r.json();
 if(localStorage.getItem('nexusMobileCloudLogoutPending')){const p=await xhr('/api/logout','POST',{},s.csrf);if(p.ok)localStorage.removeItem('nexusMobileCloudLogoutPending');throw new Error('pending_logout')}
 view.csrf=s.csrf;view.authenticated=true;showApp();drawNav();load(true)
 }catch(e){showLogin();status('Войдите как владелец или откройте зашифрованный снимок офлайн.',!navigator.onLine)}
}
start();
