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
for(const id of ['mode','form','status','output','period','start','end','rate','rate-note','vat','submit','all','count','clients','search','cbr'])$(id);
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
const response=(data,filename)=>({ok:true,headers:{get(key){return key==='content-type'?'application/json':key==='Content-Disposition'&&filename?`attachment; filename="${filename}"`:null}},async json(){return data},async blob(){return 'fixture'}});
const requests=[];
const rateRequests=[],calcRequests=[];
let delayedCatalog=null, badCalcResponse=false;
let liveCatalog=false, liveMutate=null, waitLiveCalc=false, deliverLiveCalc=null;
function liveResult(q,chosen){
  // Selected DOC has USD; every other fake payer has RUB-only services.
  const hasUsd=chosen.some(b=>b.client.code==='DOC'), actual=hasUsd?'99.125000':null;
  const serviceBills=chosen.map(b=>({...b,services:[{
    ...(b.services[0] || {code:'S',first:q.start,last:q.end,parts:[]}),
    currency:b.client.code==='DOC'?'USD':'RUB',rate:b.client.code==='DOC'?'99.125':'1'
  }]}));
  const data={snapshot:'live-test',request:{...q,usd_rate:actual},bills:serviceBills,
    net:10*chosen.length,vat:2*chosen.length,total:12*chosen.length,
    usd_rate_info:hasUsd?{source:'cbr',rate:'99.125',requested:q.end,published:'2026-06-26'}:null};
  if(liveMutate)liveMutate(data);
  return response(data);
}
async function fetch(uri,opts){
  requests.push(uri);
  if(uri==='/api/directory')return response({demo:true,clients:[
    {...catalog[0],active:true,services:[{code:'S',name:'Услуга <A>',active:true,calculation:method}]},
    {...catalog[1],active:false,services:[]}
  ]});
  if(uri==='/api/clients')return delayedCatalog || response({demo:!liveCatalog,clients:catalog});
  if(uri.startsWith('/api/rate?day='))return new Promise((resolve,reject)=>{
    rateRequests.push({day:uri.split('=')[1],resolve,reject});
  });
  if(uri==='/api/calculate'){
    const q=JSON.parse(opts.body),chosen=bills.filter(b=>q.clients.includes(b.client.code));
    calcRequests.push(q);
    if(liveCatalog){
      const answer=liveResult(q,chosen);
      if(waitLiveCalc)return new Promise(resolve=>{deliverLiveCalc=()=>resolve(answer)});
      return answer;
    }
    return response({snapshot:'test',request:badCalcResponse?{...q,usd_rate:'123'}:q,bills:chosen,net:10*chosen.length,vat:2*chosen.length,total:12*chosen.length,payer_diagnostics:{reconciled:true,source:{rows:5,eligible_rows:4,paid:7,written:6,symbols:2,null_paid:1,null_written:0,null_symbols:0},statuses:{selected:{rows:3,eligible_rows:2,paid:5},nonselected:{rows:1},inactive:{rows:1}}}});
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
function quote(value,requested,published=requested){return response({rate:value,requested,published})}
const rateInput=()=>get('rate').value;
const rateNote=()=>get('rate-note').textContent;
const calculate=()=>get('form').onsubmit();
const requestRate=()=>get('cbr').onclick();
function checkRate(value,end,source){
  assert.equal(rateInput(),value);
  assert.equal(calcRequests.at(-1).usd_rate,value.replace(',','.'));
  assert.equal(calcRequests.at(-1).end,end);
  assert.match(rateNote(),source);
  assert.match(output.innerHTML,source);
}
async function rates(){
  checkRate('90','2026-06-30',/учебный курс/);
  // 1. Задержка ЦБ: кнопка и прямой submit заблокированы; изменение начала периода не отменяет запрос.
  let pending=requestRate(), r=rateRequests.at(-1), calls=calcRequests.length;
  assert.equal(r.day,'2026-06-30');assert.equal(rateInput(),'');
  assert.equal(get('submit').disabled,true);assert.equal(get('cbr').disabled,true);
  assert.match(rateNote(),/30\.06\.2026.*приостановлен/);
  input('start','2026-06-02');input('vat','20');
  await calculate();assert.equal(calcRequests.length,calls);
  r.resolve(quote('99','2026-06-30','2026-06-29'));await pending;
  assert.equal(get('submit').disabled,false);
  input('start','2026-06-03');await calculate();
  checkRate('99','2026-06-30',/ЦБ от 29\.06\.2026 на 30\.06\.2026/);
  assert.equal(calcRequests.at(-1).start,'2026-06-03');
  // 2. Ручной ввод отменяет запрос. Старый ответ не затрагивает уже полученный результат.
  pending=requestRate(); r=rateRequests.at(-1);
  input('rate','91,25');assert.equal(get('submit').disabled,false);
  await calculate();checkRate('91,25','2026-06-30',/введён вручную[ ·]+на 30\.06\.2026/);
  r.resolve(quote('100','2026-06-30'));await pending;
  checkRate('91,25','2026-06-30',/введён вручную[ ·]+на 30\.06\.2026/);
  const cancelled=requestRate(), cancelledRequest=rateRequests.at(-1);
  input('rate','92');
  const sameDay=requestRate(), sameDayRequest=rateRequests.at(-1);
  sameDayRequest.resolve(quote('104','2026-06-30'));await sameDay;
  cancelledRequest.reject(Error('Поздний отказ ЦБ'));await cancelled;
  await calculate();checkRate('104','2026-06-30',/ЦБ от 30\.06\.2026 на 30\.06\.2026/);
  // Подмена поля без input (например, автозаполнение) не должна выглядеть как полученный курс ЦБ.
  calls=calcRequests.length;get('rate').value='777';await calculate();
  assert.equal(rateInput(),'');assert.equal(calcRequests.length,calls);assert.match(rateNote(),/Проверьте курс/);
  input('rate','91,25');
  // 3. Смена конечной даты очищает даже ранее введённый вручную курс, оставляет явную подсказку.
  input('end','2026-06-29');assert.equal(rateInput(),'');assert.match(rateNote(),/Дата окончания изменилась/);
  input('vat','20');assert.match(rateNote(),/введите вручную/);
  // 4. Смена конечной даты при незавершённом запросе. Ответы идут не по порядку.
  const first=requestRate(), old=rateRequests.at(-1);
  input('end','2026-06-28');assert.equal(get('cbr').disabled,false);
  const second=requestRate(), newer=rateRequests.at(-1);
  old.resolve(quote('88','2026-06-29'));await first;
  assert.equal(get('submit').disabled,true);assert.equal(rateInput(),'');
  newer.resolve(quote('102','2026-06-28'));await second;
  await calculate();checkRate('102','2026-06-28',/ЦБ от 28\.06\.2026 на 28\.06\.2026/);
  input('end','2026-06-29');assert.equal(rateInput(),'');assert.match(rateNote(),/Дата окончания изменилась/);
  // 5. Отказ сети, недостоверные дата/курс, затем повтор запроса.
  input('rate','90');pending=requestRate();r=rateRequests.at(-1);
  r.reject(Error('Синтетический отказ ЦБ'));await pending;
  assert.equal(rateInput(),'');assert.match(rateNote(),/отказ ЦБ.*Курс не задан/);assert.equal(get('cbr').disabled,false);
  for(const [value,requested,published] of [['99','2026-06-28','2026-06-28'],['99','2026-06-29','2026-06-30'],['0','2026-06-29','2026-06-29'],['99','2026-06-29','2026-02-31'],['9999999999','2026-06-29','2026-06-29'],[99,'2026-06-29','2026-06-29']]){
    pending=requestRate();rateRequests.at(-1).resolve(quote(value,requested,published));await pending;
    assert.equal(rateInput(),'');assert.match(rateNote(),/Курс не задан/);assert.equal(get('submit').disabled,false);
  }
  pending=requestRate();rateRequests.at(-1).resolve(quote('103','2026-06-29'));await pending;
  await calculate();checkRate('103','2026-06-29',/ЦБ от 29\.06\.2026 на 29\.06\.2026/);
  // 6. Несогласованный ответ расчёта не получает отметку ЦБ/скачивание.
  badCalcResponse=true;await calculate();badCalcResponse=false;
  assert.match(get('status').textContent,/Параметры ответа расчёта не совпадают/);assert.equal(act(),undefined);
  await calculate();checkRate('103','2026-06-29',/ЦБ от 29\.06\.2026 на 29\.06\.2026/);
  // 7. Поздний каталог в новом экземпляре: пользователь до ответа выбрал май и получил курс.
  for(const id of ['start','end','rate','vat'])get(id).value='';
  let deliverCatalog;
  delayedCatalog=new Promise(resolve=>{deliverCatalog=resolve});
  const fresh=vm.createContext({document,fetch,console});
  vm.runInContext(source,fresh);
  const init=vm.runInContext('init()',fresh), before=calcRequests.length;
  input('start','2026-05-01');input('end','2026-05-31');input('vat','20');
  pending=requestRate();rateRequests.at(-1).resolve(quote('98.5','2026-05-31','2026-05-29'));await pending;
  deliverCatalog(response({demo:true,clients:catalog}));await init;delayedCatalog=null;
  assert.equal(calcRequests.length,before);assert.equal(get('start').value,'2026-05-01');
  assert.equal(get('end').value,'2026-05-31');assert.equal(rateInput(),'98.5');
  await calculate();checkRate('98.5','2026-05-31',/ЦБ от 29\.05\.2026 на 31\.05\.2026/);
  console.log('PASS: курс USD — задержка ЦБ, ручная отмена, смена даты, гонки ответов, отказ/неверная котировка, несовпадение результата, поздний каталог (7 групп).');
}
async function liveRates(){
  liveCatalog=true;
  for(const id of ['start','end','rate','vat'])get(id).value='';
  const live=vm.createContext({document,fetch,console,URL:{createObjectURL(){return 'blob:demo'},revokeObjectURL(){}},setTimeout(){}});
  vm.runInContext(source,live);
  // A quote started before the mode is known must not contaminate live, even
  // if the catalog and the quote return out of order. Existing demo behavior
  // before catalog initialization is tested separately by rates() above.
  let deliverCatalog;
  delayedCatalog=new Promise(resolve=>{deliverCatalog=resolve});
  const init=vm.runInContext('init()',live);
  input('start','2026-06-01');input('end','2026-06-30');input('vat','20');
  const pending=requestRate(), preinit=rateRequests.at(-1), before=calcRequests.length;
  await calculate();assert.equal(calcRequests.length,before);
  deliverCatalog(response({demo:false,clients:catalog}));await init;delayedCatalog=null;
  preinit.resolve(quote('777','2026-06-30'));await pending;
  assert.equal(get('rate').readOnly,true);assert.equal(get('cbr').hidden,true);
  assert.equal(get('cbr').disabled,true);assert.equal(rateInput(),'');
  assert.match(rateNote(),/автоматически.*дату окончания/);
  // Select USD payer via the real selection state, simulate even tampered
  // read-only value; server still receives null and supplies authoritative data.
  await vm.runInContext('selected=new Set(["DOC"]);list()',live);
  get('rate').value='777';
  const oldQuoteCount=rateRequests.length;
  await requestRate();assert.equal(rateRequests.length,oldQuoteCount);
  await calculate();assert.equal(calcRequests.at(-1).usd_rate,null);
  assert.equal(calcRequests.at(-1).end,'2026-06-30');
  assert.equal(rateInput(),'99.125000');
  assert.match(rateNote(),/Банк России · на 30\.06\.2026 · действует с 26\.06\.2026/);
  assert.match(output.innerHTML,/Банк России · на 30\.06\.2026 · действует с 26\.06\.2026/);
  assert.ok(act());
  input('rate','888');assert.equal(rateInput(),'99.125000');
  // Change end date while a live request is outstanding; stale result has no
  // rate or downloadable document, then next calculation uses new date.
  waitLiveCalc=true;
  const stale=calculate();assert.equal(get('submit').disabled,true);
  input('end','2026-06-29');assert.equal(rateInput(),'');assert.equal(act(),undefined);
  deliverLiveCalc();await stale;waitLiveCalc=false;
  assert.equal(rateInput(),'');assert.equal(act(),undefined);
  await calculate();assert.equal(calcRequests.at(-1).usd_rate,null);
  assert.equal(calcRequests.at(-1).end,'2026-06-29');
  assert.match(rateNote(),/29\.06\.2026/);assert.ok(act());
  // Bad authoritative response fails closed, no download controls. Check
  // date, currency, rate, source, unexpected null and missing metadata.
  for(const mutate of [
    d=>{d.usd_rate_info.requested='2026-06-30'},
    d=>{d.usd_rate_info.published='2026-06-30'},
    d=>{d.usd_rate_info.published='2026-02-31'},
    d=>{d.usd_rate_info.rate='99.126'},
    d=>{d.usd_rate_info.source='manual'},
    d=>{d.usd_rate_info=null;d.request.usd_rate=null},
    d=>{delete d.usd_rate_info},
    d=>{d.bills[0].services[0].rate='100'},
    d=>{d.bills[0].services[0].currency='EUR'},
    d=>{d.request.start='2026-06-02'},
  ]){
    liveMutate=mutate;await calculate();liveMutate=null;
    assert.equal(rateInput(),'');assert.equal(act(),undefined);
    assert.match(rateNote(),/не подтверждён/);
  }
  await calculate();assert.ok(act());
  // RUB-only metadata null is valid; a fake CBR rate for RUB-only is rejected.
  await vm.runInContext('selected=new Set(["XLS"]);list()',live);
  await calculate();assert.equal(calcRequests.at(-1).usd_rate,null);
  assert.equal(rateInput(),'');assert.match(rateNote(),/нет услуг в USD/);assert.ok(act());
  liveMutate=d=>{d.request.usd_rate='99';d.usd_rate_info={source:'cbr',rate:'99',requested:d.request.end,published:d.request.end}};
  await calculate();liveMutate=null;
  assert.equal(act(),undefined);assert.equal(rateInput(),'');
  assert.equal(rateRequests.length,oldQuoteCount);
  console.log('PASS: рабочий режим — официальный курс на конец периода, readonly/null POST, гонки, 10 некорректных ответов, RUB-only, поздний каталог.');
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
  await rates();
  await liveRates();
})().catch(err=>{console.error(err);process.exitCode=1;});
