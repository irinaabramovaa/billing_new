"use strict";
const $ = id => document.getElementById(id);
const esc = value => String(value ?? "—").replace(/[&<>"']/g, c =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const num = (v, min=0) => Number(v).toLocaleString("ru-RU", {minimumFractionDigits:min, maximumFractionDigits:6});
const rub = v => num(v,2)+" ₽";
const validInteger = v => typeof v==="string" && /^-?\d+$/.test(v);
const quantity = v => BigInt(v).toLocaleString("ru-RU");
const dt = v => v.split("-").reverse().join(".");
const decimal = id => $(id).value.trim().replace(",",".");
let catalog=[], result=null, selected=new Set(), active="", busy=false, demo=false, revision=0;
let modeKnown=false;
let statisticsRequest=null;
const STATISTICS_PAGE_SIZE=100;
let quote=null, rateWarning="", resultRateSource="";

function status(text="") {
  $("status").hidden=!text;
  $("status").textContent=text;
}
function rateSource() {
  return quote ? `Банк России · на ${dt(quote.requested)} · действует с ${dt(quote.published)}` : "";
}
function showRate() {
  // Оба режима показывают только подтверждённый ответ сервера.
  $("rate").value=quote?.rate || "";
  $("rate-note").textContent=quote ? `USD ${quote.rate} ₽ · ${rateSource()}`
    : rateWarning || (busy ? "Если есть услуги в USD, сервер определяет курс Банка России на дату окончания периода…"
      : "Для услуг в USD курс Банка России определяется автоматически на дату окончания периода.");
}
function clearRate() {
  $("rate").value="";
  quote=null;
}
function validQuoteDate(value) {
  return typeof value==="string" && /^\d{4}-\d{2}-\d{2}$/.test(value) && !Number.isNaN(Date.parse(value))
    && new Date(value).toISOString().slice(0,10)===value;
}
function validQuoteRate(value) {
  // Ограничения usd_rate в API: до девяти целых и шести дробных разрядов.
  return typeof value==="string" && /^\d{1,9}(?:\.\d{1,6})?$/.test(value) && Number(value)>0;
}
function sameQuoteRate(a,b) {
  // Сравниваем точные десятичные значения, а не числа с плавающей точкой.
  const normalized = value => value.replace(/^0+(?=\d)/, "").replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
  return validQuoteRate(a) && validQuoteRate(b) && normalized(a)===normalized(b);
}
function acceptRate(data, end) {
  const actual=data.request.usd_rate, info=data.usd_rate_info;
  if (!Array.isArray(data.bills) || !data.bills.length || data.bills.some(bill=>!Array.isArray(bill?.services)
      || bill.services.some(service=>!["RUB","USD"].includes(service?.currency))))
    throw Error("Сервер не подтвердил состав услуг. Выполните расчёт повторно.");
  const usdServices=data.bills.flatMap(bill=>bill.services.filter(service=>service.currency==="USD"));
  const hasUsd=usdServices.length>0;
  if (actual===null && info===null && !hasUsd) {
    rateWarning="В расчёте нет услуг в USD. Курс не требуется.";
    return;
  }
  if (!hasUsd || !info || info.source!=="cbr" || info.requested!==end || !validQuoteDate(info.requested) || !validQuoteDate(info.published)
      || info.published>end || !sameQuoteRate(actual,info.rate)
      || usdServices.some(service=>!sameQuoteRate(actual,service.rate))) {
    throw Error("Сервер не подтвердил курс Банка России на дату окончания периода. Выполните расчёт повторно.");
  }
  quote={...info,rate:actual};
  rateWarning="";
  resultRateSource=rateSource();
}
async function request(path,opts) {
  const res=await fetch(path,opts);
  if (!res.headers.get("content-type")?.includes("application/json")) throw Error("Нет ответа от сервера.");
  const data=await res.json();
  if (!res.ok) throw Error(data.error || "Не удалось выполнить запрос.");
  return data;
}
function reset(message="") {
  revision++;
  cancelStatistics();
  result=null;
  resultRateSource="";
  clearRate();rateWarning="";
  showRate();
  status(message);
  $("period").textContent="";
  $("output").innerHTML='<div class="empty card">Параметры изменились. Нажмите «Рассчитать» для обновления.</div>';
}
function updateButtons() {
  $("submit").disabled=!modeKnown || busy || !selected.size;
  $("submit").textContent=busy?"Расчёт…":"Рассчитать";
  $("all").textContent=selected.size && selected.size===catalog.filter(c=>c.configured).length?"Снять выбор":"Выбрать всех";
  $("count").textContent=`Выбрано ${selected.size} из ${catalog.length}`;
}
function list() {
  const filter=$("search").value.toLowerCase();
  $("clients").replaceChildren();
  for (const c of catalog) {
    if (!(c.code+" "+c.name).toLowerCase().includes(filter)) continue;
    const label=document.createElement("label");
    label.className="client";
    label.innerHTML=`<input type="checkbox"><span><b>${esc(c.code)}</b>${esc(c.name)}${c.configured?"":"<br>Нет настроек"}</span>`;
    const box=label.querySelector("input");
    box.checked=selected.has(c.code);
    box.disabled=!c.configured;
    box.onchange=()=>{
      if (box.checked) selected.add(c.code); else selected.delete(c.code);
      reset();updateButtons();
    };
    $("clients").append(label);
  }
  updateButtons();
}
function table(headers,body) {
  return `<div class="scroll"><table><thead><tr>${headers.map(v=>`<th>${esc(v)}</th>`).join("")}</tr></thead><tbody>${body}</tbody></table></div>`;
}
function detail(s,b) {
  const method = s.calculation;
  const formula = method?.explanation || `${num(s.units)} ${s.unit}`;
  const exchange=s.currency==="USD"?` · Курс USD ${num(s.rate)} ₽`:"";
  let info = method ? `<p class="minor">Методика «${esc(method.title)}» · версия ${esc(method.version)}</p>` : "";
  info += `<p><b>${esc(formula)}</b>${exchange}</p>`;
  if (s.kind==="messages") info+=`<p>Типы сообщений — ${s.smi.length?s.smi.map(esc).join(", "):"все, кроме выделенных в другие услуги"}</p>`;
  if (s.group) info+=`<p>Подключение ${esc(s.group)}${s.gateway?" · "+esc(s.gateway):" · один платёж за группу"}</p>`;
  if (s.kind==="symbols") {
    const sent=b.symbol_sent[s.code];
    info+=`<p>Отправлено сообщений МВЛ — ${quantity(sent)}</p>`;
  }
  if (s.minimum) info+=`<p>Минимальный платёж — ${num(s.minimum,2)} ${esc(s.currency)}</p>`;
  info+=`<p class="minor">Услуга ${esc(s.code)} · Тариф № ${esc(s.tariff_id)} · ${dt(s.first)} – ${dt(s.last)}</p>`;
  if (s.parts.length) info+=table(["Начисление","Единиц","Цена, "+s.currency,"Без НДС"],s.parts.map(p=>
    `<tr><td>${esc(p.label)}</td><td>${p.qty===null?"—":num(p.qty)}</td><td>${p.price===null?"—":num(p.price,2)}</td><td>${rub(p.amount)}</td></tr>`).join(""));
  return info;
}
const routeReason = reason => ({before_service_start:"До начала действия услуги",after_service_end:"После окончания действия услуги",unknown:"Причина не указана"}[reason] || "Вне срока действия");
function audit(b) {
  return `<details class="audit" id="statistics"><summary>Статистика по дням и типам сообщений (${num(b.traffic_count)})</summary>
    <div id="statistics-page" aria-busy="false"></div>
    <div class="statistics-controls" id="statistics-controls" hidden>
      <button type="button" class="link" id="statistics-prev" disabled>Предыдущая</button>
      <span id="statistics-count" role="status" aria-live="polite"></span>
      <button type="button" class="link" id="statistics-next" disabled>Следующая</button>
      <button type="button" class="link" id="statistics-retry" hidden>Повторить запрос</button>
    </div></details>`;
}
function cancelStatistics() {
  statisticsRequest?.abort();
  statisticsRequest=null;
}
function statisticsRows(rows) {
  return table(["Дата","SMI","Адрес МВЛ","Отправлено","Списано","Символы","Услуга"],rows.map(r=>
    `<tr><td>${esc(dt(r.day))}</td><td>${esc(r.smi)}</td><td>${esc(r.gateway)}</td><td>${quantity(r.paid)}</td><td>${quantity(r.written)}</td><td>${quantity(r.symbols)}</td><td>${r.included?esc(r.service):`${esc(r.service)} · ${esc(routeReason(r.route_reason))}`}</td></tr>`).join(""));
}
function validStatisticsRow(row) {
  return row && validQuoteDate(row.day) && typeof row.smi==="string" && (row.gateway===null || typeof row.gateway==="string")
    && typeof row.service==="string" && typeof row.included==="boolean" && typeof row.route_reason==="string"
    && Number.isSafeInteger(row.source_groups) && row.source_groups>0 && [row.paid,row.written,row.symbols].every(validInteger);
}
function validStatisticsSummary(bill) {
  return Number.isSafeInteger(bill.traffic_count) && bill.traffic_count>=0 && bill.symbol_sent && typeof bill.symbol_sent==="object"
    && !Array.isArray(bill.symbol_sent) && bill.services.filter(s=>s.kind==="symbols").every(s=>
      Object.hasOwn(bill.symbol_sent,s.code) && validInteger(bill.symbol_sent[s.code]));
}
function bindStatistics(bill) {
  const panel=$("statistics"), content=$("statistics-page"), controls=$("statistics-controls");
  const prev=$("statistics-prev"), next=$("statistics-next"), retry=$("statistics-retry"), count=$("statistics-count");
  const token=result.snapshot, client=bill.client.code, rev=revision;
  let page=1;
  const current=controller=>statisticsRequest===controller && revision===rev && active===client && result?.snapshot===token && panel.open && panel.isConnected;
  async function load(target) {
    if (!panel.open || !panel.isConnected || revision!==rev || active!==client) return;
    cancelStatistics();
    const controller=new AbortController();
    statisticsRequest=controller;
    page=target;
    content.innerHTML="";
    content.setAttribute("aria-busy","true");
    controls.hidden=false;
    count.textContent="Загружаем статистику…";
    prev.disabled=next.disabled=true;
    retry.hidden=true;
    try {
      const data=await request("/api/statistics",{method:"POST",headers:{"Content-Type":"application/json"},signal:controller.signal,
        body:JSON.stringify({snapshot:token,client,page:target,page_size:STATISTICS_PAGE_SIZE})});
      if (!current(controller)) return;
      if (data.client!==client || data.page!==target || data.page_size!==STATISTICS_PAGE_SIZE || data.total!==bill.traffic_count ||
          !Array.isArray(data.rows) || !data.rows.every(validStatisticsRow) || data.rows.length!==Math.min(STATISTICS_PAGE_SIZE,Math.max(0,data.total-(target-1)*STATISTICS_PAGE_SIZE)))
        throw Error("Сервер вернул несогласованную страницу статистики.");
      content.innerHTML=data.rows.length ? statisticsRows(data.rows) : '<div class="empty">Трафика за период нет.</div>';
      count.textContent=data.total ? `${num((target-1)*STATISTICS_PAGE_SIZE+1)}–${num((target-1)*STATISTICS_PAGE_SIZE+data.rows.length)} из ${num(data.total)}` : "0 из 0";
      prev.disabled=target===1;
      next.disabled=target*STATISTICS_PAGE_SIZE>=data.total;
    } catch (error) {
      if (!current(controller)) return;
      count.textContent=`Не удалось загрузить статистику: ${error.message} Если расчёт истёк, нажмите «Рассчитать» повторно.`;
      retry.hidden=false;
    } finally {
      if (current(controller)) {
        content.setAttribute("aria-busy","false");
        statisticsRequest=null;
      }
    }
  }
  prev.onclick=()=>{if (!prev.disabled) return load(page-1);};
  next.onclick=()=>{if (!next.disabled) return load(page+1);};
  retry.onclick=()=>{if (!retry.hidden) return load(page);};
  panel.ontoggle=()=> {
    if (!panel.isConnected || revision!==rev || active!==client) return;
    if (panel.open) return load(1);
    cancelStatistics();
    content.innerHTML="";
    content.setAttribute("aria-busy","false");
    controls.hidden=true;
  };
}
async function download(format,btn) {
  const rev=revision, saved=btn.textContent;
  btn.disabled=true;
  btn.textContent="Подготовка…";
  const note=$("download-note");
  note.textContent="";
  try {
    const res=await fetch("/api/export",{
      method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({snapshot:result.snapshot,client:active,format})
    });
    if(!res.ok){
      const error=await res.json().catch(()=>({}));
      throw Error(error.error || "Не удалось сформировать файл. Проверьте шаблон.");
    }
    const file=await res.blob();
    if(rev!==revision || !btn.isConnected) return;
    const anchor=document.createElement("a");
    anchor.href=URL.createObjectURL(file);
    anchor.download=res.headers.get("Content-Disposition")?.match(/filename="([^"]+)"/)?.[1] || "Billing."+format;
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(()=>URL.revokeObjectURL(anchor.href),60000);
    note.textContent="Файл подготовлен — "+anchor.download;
  } catch(e) {
    note.textContent=e.message;
  } finally {
    btn.textContent=saved;
    btn.disabled=false;
  }
}
function payerDiagnostics(diag) {
  if (!diag || !diag.reconciled || !diag.source || !diag.statuses) return "";
  const labels = {
    selected: "Выбранные активные клиенты",
    nonselected: "Другие известные активные",
    inactive: "Неактивные плательщики",
    other_traffic: "Другой трафик",
    missing_payer: "Пустой плательщик",
    unknown_code: "Неизвестный код",
    ambiguous: "Неоднозначное соответствие",
    unmatched: "Нет точного соответствия"
  };
  const row=(label,v)=>`<tr><td>${esc(label)}</td>${["rows","eligible_rows","paid","written","symbols"].map(k=>`<td>${num(v[k]||0)}</td>`).join("")}</tr>`;
  const source=diag.source;
  const rows=row("Всего в источнике",source)+Object.entries(labels).map(([key,label])=>row(label,diag.statuses[key]||{})).join("");
  const missing=`NULL в исходных счётчиках (число строк по каждому полю): отправлено ${num(source.null_paid||0)}, списано ${num(source.null_written||0)}, символы ${num(source.null_symbols||0)}.`;
  return `<details class="audit"><summary>Сверка плательщиков за период: ${num(source.rows||0)} исходных строк</summary><p>Строки назначения сверены с источником. Допущено по действующему фильтру (отправлено ≠ 0 или символы ≠ 0); это не число начислений.</p>${table(["Категория", "Исходные строки", "Допущено фильтром", "Отправлено (исходно)", "Списано (исходно)", "Символы (исходно)"],rows)}<p>${esc(missing)} NULL не равнозначен известному нулю; проверьте трактовку по данным и договору.</p></details>`;
}

function downloadControls(b, bills) {
  const actLabel=b.act_format==="xlsx"?"Excel (XLSX)":"Word (DOCX)";
  const actReady=b.act_available===true;
  const missingActs=bills.filter(x=>x.act_available!==true);
  const actReason=b.act_error || "Нет подтверждения готовности шаблона. Выполните расчёт повторно.";
  const unavailableCodes=missingActs.map(x=>esc(x.client.code)).join(", ");
  return `<div class="downloads">
        <button data-export="xlsx">Детализация · Excel</button>
        <button data-export="act"${actReady?"":` disabled title="${esc(actReason)}"`}>Акт · ${actLabel}</button>
        <button data-export="zip"${missingActs.length?" disabled":""}>Все документы · ZIP (${bills.length})</button>
      </div>
      <div id="download-note" role="status"></div>
      ${actReady?"":`<p class="demo-info">Акт недоступен: ${esc(actReason)}</p>`}
      ${missingActs.length?`<p class="demo-info">ZIP недоступен: не готовы акты клиентов ${unavailableCodes}. Детализацию можно скачать отдельно.</p>`:""}`;
}

function exclusionWarning(b) {
  if (!b.excluded) return "";
  const reasons = b.routing_reconciliation?.excluded_reasons || {};
  const excludedReasons = Object.entries(reasons)
    .filter(([, counts]) => counts.groups)
    .map(([reason, counts]) =>
      `${routeReason(reason)}: ${num(counts.groups)} групп; отправлено ${num(counts.paid)}, списано ${num(counts.written)}, символов ${num(counts.symbols)}`)
    .join("; ");
  return `<div class="warning">Вне срока действия услуг остались группы трафика — ${b.excluded}. Они исключены из начислений и показаны в статистике. ${esc(excludedReasons)} Требуется сверка перед сохранением.</div>`;
}

function chargeTable(bill) {
  const methods = new Map(bill.services.map(s => [s.code, s.calculation]));
  const lines = bill.lines.map((line, i) => {
    const quantity = line.qty === null ? "—" : num(line.qty) + " " + esc(line.unit);
    const method = methods.get(line.code);
    const label = method ? `<small class="method">${esc(method.title)}</small>` : "";
    return `<tr class="line"><td><button class="expand" data-detail="${i}" aria-expanded="false" aria-controls="detail${i}">${esc(line.title)}</button>${label}</td>` +
      `<td>${quantity}</td><td>${rub(line.amount)}</td></tr>` +
      `<tr hidden class="detail" id="detail${i}"><td colspan="3"></td></tr>`;
  }).join("");
  return table(["Услуга", "Количество", "Без НДС"], lines);
}

function bindResultControls(bill, bills) {
  for (const tab of document.querySelectorAll(".tab")) {
    tab.onclick = () => {
      active = bills[Number(tab.dataset.index)].client.code;
      draw();
    };
  }
  for (const btn of document.querySelectorAll("[data-export]")) {
    btn.onclick = () => download(btn.dataset.export, btn);
  }
  for (const btn of document.querySelectorAll(".expand")) {
    btn.onclick = () => {
      const i = btn.dataset.detail;
      const row = $("detail" + i);
      row.hidden = !row.hidden;
      btn.setAttribute("aria-expanded", String(!row.hidden));
      if (!row.hidden) {
        const service = bill.services.find(s => s.code === bill.lines[i].code);
        row.cells[0].innerHTML = detail(service, bill);
      }
    };
  }
}

function draw() {
  cancelStatistics();
  const {bills,request:q}=result;
  const b=bills.find(x=>x.client.code===active) || bills[0];
  active=b.client.code;
  const stats=[["Клиентов",bills.length],["Без НДС",rub(result.net)],[`НДС ${num(q.vat_percent)} %`,rub(result.vat)],["Всего с НДС",rub(result.total)]];
  const summary=stats.map(([k,v])=>`<div><small>${k}</small><b>${v}</b></div>`).join("");
  const tabs=bills.map((x,i)=>`<button class="tab" data-index="${i}" aria-pressed="${x===b}">${esc(x.client.code)}</button>`).join("");
  const totals=stats.slice(1).map(([k],i)=>`<div class="total"><span>${k}</span><strong>${rub([b.net,b.vat,b.total][i])}</strong></div>`).join("");
  const currency=q.usd_rate?` · USD ${num(q.usd_rate)} ₽ (${resultRateSource})`:"";
  $("period").textContent=dt(q.start)+" – "+dt(q.end);
  $("output").innerHTML=`<div class="summary">${summary}</div>
    <div class="tabs" aria-label="Расчёт клиента">${tabs}</div>
    ${exclusionWarning(b)}
    <section class="card">
      <div class="titlebar"><div><h2>${esc(b.client.name)}</h2><small>${esc(active)} ${b.contract?" · "+esc(b.contract):""}${esc(currency)}</small></div><span class="tag">Начисления</span></div>
      ${downloadControls(b, bills)}
      ${chargeTable(b)}
      <div class="end"><div class="totals">${totals}</div></div>${audit(b)}
    </section>
    ${payerDiagnostics(result.payer_diagnostics)}
    <p class="foot">Нажмите на услугу, чтобы проверить весь расчёт по её тарифу. Результат не записывается в БД.</p>`;
  bindResultControls(b, bills);
  bindStatistics(b);
}

async function submit(e) {
  e?.preventDefault();
  if (!modeKnown || !selected.size || busy) return;
  reset();
  const rev=revision;
  const start=$("start").value,end=$("end").value;
  if (!start || !end || start>end || start.slice(0,7)!==end.slice(0,7)) return status("Укажите период в пределах одного календарного месяца.");
  // Курс не вводится пользователем и не наследуется от предыдущего расчёта.
  const params={start,end,clients:[...selected],usd_rate:null,vat_percent:decimal("vat")};
  busy=true;
  updateButtons();
  showRate();
  $("output").innerHTML='<div class="empty card">Получаем данные из PostgreSQL…</div>';
  try {
    const data=await request("/api/calculate",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(params)});
    if (rev!==revision) return;
    const q=data.request;
    const sameClients=values=>Array.isArray(values) && values.length===params.clients.length
      && values.every((code,i)=>code===params.clients[i]);
    // Не принимаем курс из расчёта с другим периодом или набором клиентов.
    if (!q || q.start!==start || q.end!==end || !sameClients(q.clients)
        || !Array.isArray(data.bills) || !sameClients(data.bills.map(bill=>bill?.client?.code)))
      throw Error("Параметры ответа расчёта не совпадают с запросом. Выполните расчёт повторно.");
    acceptRate(data,end);
    if (!data.bills.every(validStatisticsSummary)) throw Error("Сервер не подтвердил объёмы статистики. Выполните расчёт повторно.");
    showRate();
    result=data;
    draw();
    const last=new Date(Date.UTC(+end.slice(0,4),+end.slice(5,7),0)).getUTCDate();
    if (!start.endsWith("-01")||Number(end.slice(8))!==last)
      status("Выбрана часть месяца. Фиксированные платежи начислены пропорционально дням действия услуг; тарифные минимумы — полностью.");
  } catch(err) {
    if (rev===revision) {
      result=null;resultRateSource="";clearRate();
      rateWarning="Курс не подтверждён. Повторите расчёт после устранения ошибки.";
      status(err.message);$("output").innerHTML='<div class="empty card">Расчёт остановлен. Проверьте параметры.</div>';
    }
  } finally {busy=false;updateButtons();showRate();}
}
$("rate").readOnly=true;
$("form").onsubmit=submit;
$("form").oninput=e=>{
  if (e.target.id==="rate") {showRate();return;}
  updateButtons();
  reset(e.target.id==="end" ? "Дата окончания изменилась. Курс будет определён при новом расчёте." : "");
};
$("all").onclick=()=>{
  const ready=catalog.filter(c=>c.configured);
  selected=new Set(selected.size===ready.length?[]:ready.map(c=>c.code));
  reset();list();
};
$("search").oninput=list;
async function init(){
  try {
    const data=await request("/api/clients");
    catalog=data.clients;demo=data.demo===true;modeKnown=true;
    $("mode").textContent=demo?"Демо · Тестовые данные":"PostgreSQL · Только чтение";
    const autoDemo=demo && revision===0;
    if(autoDemo){
      $("start").value="2026-06-01";$("end").value="2026-06-30";
      $("vat").value="20";
    }
    if(demo){
      selected=new Set(catalog.filter(c=>c.configured).map(c=>c.code));active="C3";
    }
    list();
    showRate();
    if(autoDemo) await submit();
    if(!catalog.length) status("Нет активных клиентов.");
  } catch(err){$("mode").textContent="Ошибка подключения";status(err.message)}
}
