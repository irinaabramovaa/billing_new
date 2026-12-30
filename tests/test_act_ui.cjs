/* Тест настоящего app.js в Node с минимальным имитатором DOM/HTTP без зависимостей. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.join(__dirname, '..', 'static');
const source = fs.readFileSync(path.join(root,'app.js'),'utf8');
const pages = fs.readFileSync(path.join(root,'pages.js'),'utf8');
const html = fs.readFileSync(path.join(root,'index.html'),'utf8');
assert.match(html,/src="\/assets\/app\.js"/);
assert.match(html,/src="\/assets\/pages\.js"/);
for(const url of ['messages','flights','mixed','clients'])assert.ok(html.includes('href="/'+url+'"'));
const catalog=[
  {code:'DOC',name:'Демо Word',configured:true},
  {code:'MISS',name:'Нет шаблона',configured:true},
  {code:'XLS',name:'Демо Excel',configured:true},
  {code:'RAW',name:'Не размечен',configured:true},
];
const bills=catalog.map(({code,name})=>({client:{code,name},net:'10',vat:'2',total:'12',
  lines:[],traffic:[],services:[],excluded:0,act_format:code==='XLS'?'xlsx':'docx',
  act_available:['DOC','XLS'].includes(code),act_error:code==='MISS'?'нет собственного шаблона':code==='RAW'?'нет полей шаблона':''}));
const excludedBill=bills.find(b=>b.client.code==='MISS');
const method={id:'test',title:'Тест <1>',version:'2.0',explanation:'По дням <данные>'};
bills[0].services=[{code:'S',calculation:method,first:'2026-06-01',last:'2026-06-30',parts:[]}];
bills[0].lines=[{code:'S',title:'Пример',amount:10,qty:1,unit:'день'}];
excludedBill.excluded=2;
excludedBill.traffic=[{day:'2026-06-01',smi:'BSM',service:'BSM',included:false,route_reason:'before_service_start',paid:7,written:6,symbols:0}];
excludedBill.routing_reconciliation={excluded_reasons:{before_service_start:{groups:2,paid:7,written:6,symbols:0},after_service_end:{groups:0,paid:0,written:0,symbols:0}}};
const exportCalls=[], downloads=[], elements=new Map();
function element(){
  return {value:'',textContent:'',disabled:false,hidden:false,children:[],isConnected:true,
          append(child){this.children.push(child)},replaceChildren(){this.children=[]},setAttribute(){},focus(){},
          querySelector(){return this.checkbox ||= element()},remove(){},click(){if(this.download)downloads.push(this.download)}};
}
const $=id=>{assert.match(html,new RegExp(`id="${id}"|$^`));return get(id)};
function get(id){if(!elements.has(id))elements.set(id,element());return elements.get(id)}
for(const id of ['mode','form','status','output','period','start','end','rate','rate-note','vat','submit','all','count','clients','search'])$(id);
assert.doesNotMatch(html,/id="cbr"/);
assert.match(html,/<input[^>]*id="rate"[^>]*readonly/i);
const output=get('output');let parsed=[];
Object.defineProperty(output,'innerHTML',{get(){return this.markup || ''},set(markup){
  this.markup=markup;parsed.forEach(b=>b.isConnected=false);
  parsed=[...markup.matchAll(/<button\b([^>]*)>([^<]*)<\/button>/g)].map(([,attrs,text])=>{
    const b=element();b.textContent=text;b.disabled=/\bdisabled(?:\s|$)/.test(attrs);
    b.dataset={export:attrs.match(/data-export="([^"]+)"/)?.[1],index:attrs.match(/data-index="([^"]+)"/)?.[1]};
    return b;
  });
}});
const document={getElementById:get,createElement:element,body:element(),querySelectorAll(selector){
  if(selector==='[data-export]')return parsed.filter(b=>b.dataset.export);
  if(selector==='.tab')return parsed.filter(b=>b.dataset.index!==undefined);
  return [];
}};
const response=(data,filename,ok=true)=>({ok,headers:{get(key){return key==='content-type'?'application/json':key==='Content-Disposition'&&filename?`attachment; filename="${filename}"`:null}},async json(){return data},async blob(){return 'fixture'}});
const requests=[];
const calcRequests=[];
let delayedCatalog=null, liveCatalog=false, mutateCalc=null, waitCalc=false, deliverCalc=null, failCalc=false;
function calculationResult(q,chosen){
  // Selected DOC has USD; every other fake payer has RUB-only services.
  const courses={"2026-06-30":["99.125000","99.125","2026-06-26"],
    "2026-06-29":["104.500000","104.5","2026-06-26"],
    "2026-05-31":["98.500000","98.5","2026-05-29"]};
  const [raw,rate,published]=courses[q.end]||['102','102',q.end];
  const hasUsd=chosen.some(b=>b.client.code==='DOC'), actual=hasUsd?raw:null;
  const serviceBills=chosen.map(b=>({...b,services:[{
    ...(b.services[0] || {code:'S',first:q.start,last:q.end,parts:[]}),
    currency:b.client.code==='DOC'?'USD':'RUB',rate:b.client.code==='DOC'?rate:'1'
  }]}));
  const data={snapshot:'auto-test',request:{...q,usd_rate:actual},bills:serviceBills,
    net:10*chosen.length,vat:2*chosen.length,total:12*chosen.length,
    usd_rate_info:hasUsd?{source:'cbr',rate,requested:q.end,published}:null,
    payer_diagnostics:{reconciled:true,source:{rows:5,eligible_rows:4,paid:7,written:6,symbols:2,null_paid:1,null_written:0,null_symbols:0},statuses:{selected:{rows:3,eligible_rows:2,paid:5},nonselected:{rows:1},inactive:{rows:1}}}};
  if(mutateCalc)mutateCalc(data);
  return response(data);
}
async function fetch(uri,opts){
  requests.push(uri);
  if(uri==='/api/directory')return response({demo:true,clients:[
    {...catalog[0],active:true,services:[{code:'S',name:'Услуга <A>',active:true,calculation:method}]},
    {...catalog[1],active:false,services:[]}
  ]});
  if(uri==='/api/clients')return delayedCatalog || response({demo:!liveCatalog,clients:catalog});
  if(uri.startsWith('/api/rate'))throw Error('Интерфейс не должен запрашивать отдельный курс');
  if(uri==='/api/calculate'){
    const q=JSON.parse(opts.body),chosen=q.clients.map(code=>bills.find(b=>b.client.code===code)).filter(Boolean);
    calcRequests.push(q);
    const answer=failCalc?response({error:'Не удалось получить официальный курс USD. Повторите запрос.'},null,false):calculationResult(q,chosen);
    if(waitCalc)return new Promise(resolve=>{deliverCalc=()=>resolve(answer)});
    return answer;
  }
  if(uri==='/api/export'){
    const q=JSON.parse(opts.body);exportCalls.push(q);
    const ext=q.format==='act'?bills.find(b=>b.client.code===q.client).act_format:q.format;
    return response({},`demo.${ext}`);
  }
  throw Error(`Неожиданный запрос ${uri}`);
}
const location={pathname:'/flights'};
const context=vm.createContext({document,fetch,location,window:{addEventListener(){}},URL:{createObjectURL(){return 'blob:demo'},revokeObjectURL(){}},setTimeout(){},console});
const act=()=>parsed.find(b=>b.dataset.export==='act'),detail=()=>parsed.find(b=>b.dataset.export==='xlsx'),zip=()=>parsed.find(b=>b.dataset.export==='zip');
function tab(code){const b=parsed.find(b=>b.dataset.index!==undefined&&b.textContent===code);assert.ok(b);b.onclick()}
async function download(button,ext){assert.equal(button.disabled,false);await button.onclick();assert.equal(downloads.at(-1),`demo.${ext}`)}
function input(id,value){get(id).value=value;get('form').oninput({target:{id}})}
const rateInput=()=>get('rate').value;
const rateNote=()=>get('rate-note').textContent;
const calculate=()=>get('form').onsubmit();
function checkRate(value,end,published){
  assert.equal(rateInput(),value);
  assert.equal(calcRequests.at(-1).usd_rate,null);
  assert.equal(calcRequests.at(-1).end,end);
  const source=`Банк России · на ${end.split('-').reverse().join('.')} · действует с ${published.split('-').reverse().join('.')}`;
  assert.ok(rateNote().includes(source));
  assert.ok(output.innerHTML.includes(source));
  assert.ok(act());
}
function noRate(){
  assert.equal(rateInput(),'');assert.equal(act(),undefined);
  assert.doesNotMatch(rateNote(),/учебный курс|вручную|USD 90 ₽/);
}
async function autoRates(ctx,mode){
  await vm.runInContext('selected=new Set(["DOC"]);list()',ctx);
  assert.equal(get('rate').readOnly,true);
  // Even programmatic tampering of readonly field does not supply a rate.
  get('rate').value='777';await calculate();checkRate('99.125000','2026-06-30','2026-06-26');
  input('rate','888');assert.equal(rateInput(),'99.125000');
  // While calculation/CBR is pending, submit is disabled and direct repeat
  // submission does not send a duplicate. Changing period invalidates response.
  waitCalc=true;
  const stale=calculate(), calls=calcRequests.length;
  assert.equal(get('submit').disabled,true);await calculate();assert.equal(calcRequests.length,calls);
  input('start','2026-06-02');input('end','2026-06-29');noRate();
  deliverCalc();await stale;waitCalc=false;noRate();
  await calculate();checkRate('104.500000','2026-06-29','2026-06-26');
  assert.equal(calcRequests.at(-1).start,'2026-06-02');
  assert.match(get('status').textContent,/Фиксированные платежи.*пропорционально дням действия услуг/);
  assert.match(get('status').textContent,/тарифные минимумы.*полностью/);
  // A provider outage gives no old/demo fallback, and retry obtains rate anew.
  failCalc=true;await calculate();failCalc=false;
  noRate();assert.match(get('status').textContent,/Не удалось получить официальный курс/);
  assert.equal(get('submit').disabled,false);
  await calculate();checkRate('104.500000','2026-06-29','2026-06-26');
  // Bad authoritative response fails closed, no download controls. Existing
  // live contract cases retained, plus selected payer and response order.
  for(const mutate of [
    d=>{d.usd_rate_info.requested='2026-06-30'},
    d=>{d.usd_rate_info.published='2026-06-30'},
    d=>{d.usd_rate_info.published='2026-02-31'},
    d=>{d.usd_rate_info.rate='104.501'},
    d=>{d.usd_rate_info.source='manual'},
    d=>{d.usd_rate_info=null;d.request.usd_rate=null},
    d=>{delete d.usd_rate_info},
    d=>{d.bills[0].services[0].rate='100'},
    d=>{d.bills[0].services[0].currency='EUR'},
    d=>{d.request.start='2026-06-01'},
    d=>{d.request.clients=['XLS']},
    d=>{d.bills[0].client={code:'XLS',name:'Wrong'};d.bills[0].services[0].currency='RUB';d.request.usd_rate=null;d.usd_rate_info=null},
  ]){
    mutateCalc=mutate;await calculate();mutateCalc=null;
    noRate();assert.match(rateNote(),/не подтверждён/);
  }
  await calculate();checkRate('104.500000','2026-06-29','2026-06-26');
  await vm.runInContext('selected=new Set(["XLS"]);list()',ctx);
  await calculate();assert.equal(calcRequests.at(-1).usd_rate,null);
  assert.equal(rateInput(),'');assert.match(rateNote(),/нет услуг в USD/);assert.ok(act());
  mutateCalc=d=>{d.request.usd_rate='99';d.usd_rate_info={source:'cbr',rate:'99',requested:d.request.end,published:d.request.end}};
  await calculate();mutateCalc=null;noRate();
  assert.equal(requests.filter(u=>u.startsWith('/api/rate')).length,0);
  console.log(`PASS: ${mode} — автоматический курс, readonly/null POST, гонки периода, отказ без 90, 12 некорректных ответов, RUB-only.`);
}
async function initialDemoFailure(){
  liveCatalog=false;
  for(const id of ['start','end','rate','vat'])get(id).value='';
  const fresh=vm.createContext({document,fetch,console,URL:{createObjectURL(){return 'blob:demo'},revokeObjectURL(){}},setTimeout(){}});
  vm.runInContext(source,fresh);
  failCalc=true;
  const before=calcRequests.length;
  await vm.runInContext('init()',fresh);
  failCalc=false;
  assert.equal(calcRequests.length,before+1);
  assert.equal(calcRequests.at(-1).usd_rate,null);
  assert.equal(calcRequests.at(-1).end,'2026-06-30');
  noRate();assert.match(get('status').textContent,/Не удалось получить официальный курс/);
  assert.equal(get('submit').disabled,false);
  await calculate();checkRate('99.125000','2026-06-30','2026-06-26');
}
async function lateCatalog(mode){
  liveCatalog=mode==='live';
  for(const id of ['start','end','rate','vat'])get(id).value='';
  const fresh=vm.createContext({document,fetch,console,URL:{createObjectURL(){return 'blob:demo'},revokeObjectURL(){}},setTimeout(){}});
  vm.runInContext(source,fresh);
  // Delayed catalog must not overwrite user-selected May by initial June.
  let deliverCatalog;
  delayedCatalog=new Promise(resolve=>{deliverCatalog=resolve});
  const init=vm.runInContext('init()',fresh), before=calcRequests.length;
  input('start','2026-05-01');input('end','2026-05-31');input('vat','20');
  get('rate').value='777';await calculate();assert.equal(calcRequests.length,before);
  deliverCatalog(response({demo:!liveCatalog,clients:catalog}));await init;delayedCatalog=null;
  assert.equal(calcRequests.length,before);assert.equal(get('start').value,'2026-05-01');
  assert.equal(get('end').value,'2026-05-31');assert.equal(rateInput(),'');
  assert.equal(get('rate').readOnly,true);
  await vm.runInContext('selected=new Set(["DOC"]);list()',fresh);
  await calculate();checkRate('98.500000','2026-05-31','2026-05-29');
  return fresh;
}

(async()=>{
  await vm.runInContext(source,context);
  await vm.runInContext(pages,context);
  assert.equal(get('flights').hidden,false);
  assert.equal(get('messages').hidden,true);
  const navigate=pathname=>{location.pathname=pathname;return vm.runInContext('showPage()',context)};
  await navigate('/mixed');
  assert.equal(get('mixed').hidden,false);
  assert.deepEqual(requests,[]);
  await navigate('/clients');
  assert.deepEqual(requests,['/api/directory']);
  assert.match(get('directory-detail').innerHTML,/Услуга &lt;A&gt;/);
  assert.match(get('directory-detail').innerHTML,/Тест &lt;1&gt;/);
  get('directory-search').value='MISS';
  get('directory-search').oninput();
  assert.match(get('directory-detail').innerHTML,/Неактивен/);
  await navigate('/');
  assert.match(output.innerHTML,/Тест &lt;1&gt;/);
  assert.match(vm.runInContext('detail(result.bills[0].services[0],result.bills[0])',context),/По дням &lt;данные&gt;/);
  await navigate('/clients');
  await navigate('/messages');
  assert.equal(requests.filter(url=>url==='/api/calculate').length,1);
  assert.equal(act().textContent,'Акт · Word (DOCX)');assert.equal(act().disabled,false);
  assert.equal(detail().disabled,false);assert.equal(zip().disabled,true);
  assert.doesNotMatch(output.innerHTML,/Шаблоны актов удалены/);
  assert.match(output.innerHTML,/Сверка плательщиков за период: 5 исходных строк/);
  assert.match(output.innerHTML,/NULL в исходных счётчиках.*отправлено 1/);
  assert.match(output.innerHTML,/Другой трафик/);
  await download(act(),'docx');assert.equal(exportCalls.at(-1).client,'DOC');assert.equal(exportCalls.at(-1).format,'act');
  tab('MISS');assert.equal(act().disabled,true);assert.match(output.innerHTML,/нет собственного шаблона/);
  assert.match(output.innerHTML,/До начала действия услуги: 2 групп; отправлено 7, списано 6, символов 0/);
  assert.match(output.innerHTML,/Требуется сверка перед сохранением/);
  assert.equal(detail().disabled,false);await download(detail(),'xlsx');assert.equal(exportCalls.at(-1).client,'MISS');
  tab('RAW');assert.equal(act().disabled,true);assert.match(output.innerHTML,/нет полей шаблона/);
  tab('XLS');assert.equal(act().textContent,'Акт · Excel (XLSX)');assert.equal(act().disabled,false);
  await download(act(),'xlsx');assert.equal(exportCalls.at(-1).client,'XLS');assert.equal(exportCalls.at(-1).format,'act');
  await vm.runInContext('selected=new Set(["DOC","XLS"]);submit()',context);
  assert.equal(zip().disabled,false);await download(zip(),'zip');assert.equal(exportCalls.at(-1).format,'zip');
  console.log('PASS: демо DOCX, отсутствующий/неразмеченный шаблон, XLSX, детализация, ZIP и имитация скачивания.');
  // Initial demo calculates June automatically with no hard-coded course;
  // both UI modes now follow identical end-date rate contract.
  assert.deepEqual(calcRequests[0].clients,catalog.map(c=>c.code));
  assert.equal(calcRequests[0].start,'2026-06-01');assert.equal(calcRequests[0].end,'2026-06-30');
  assert.equal(calcRequests[0].vat_percent,'20');assert.equal(calcRequests[0].usd_rate,null);
  checkRate('99.125000','2026-06-30','2026-06-26');
  await autoRates(context,'демо');
  await initialDemoFailure();
  await lateCatalog('demo');
  const live=await lateCatalog('live');
  input('start','2026-06-01');input('end','2026-06-30');
  await autoRates(live,'рабочий режим');
  console.log('PASS: первичный отказ ЦБ в демо не подставляет 90; поздний каталог обоих режимов сохраняет выбранный период.');
})().catch(err=>{console.error(err);process.exitCode=1;});
