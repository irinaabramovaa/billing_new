"use strict";
const $ = id => document.getElementById(id);
const esc = value => String(value ?? "—").replace(/[&<>"']/g, c =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const num = (v, min=0) => Number(v).toLocaleString("ru-RU", {minimumFractionDigits:min, maximumFractionDigits:6});
const rub = v => num(v,2)+" ₽";
const dt = v => v.split("-").reverse().join(".");
const decimal = id => $(id).value.trim().replace(",",".");
let catalog=[], result=null, selected=new Set(), active="", busy=false, demo=false, revision=0;
let modeKnown=false;
let quote=null, pendingQuote=null;
const liveMode = () => modeKnown && !demo;
let rateDay=null, demoRate=false, rateWarning="", resultRateSource="";

function status(text="") {
  $("status").hidden=!text;
  $("status").textContent=text;
}
function rateSource() {
  if (liveMode() && quote) return `Банк России · на ${dt(quote.requested)} · действует с ${dt(quote.published)}`;
  if (quote) return `ЦБ от ${dt(quote.published)} на ${dt(quote.requested)}`;
  return demoRate ? "учебный курс" : "введён вручную";
}
function showRate() {
  if (liveMode()) {
    // В рабочем режиме поле показывает только подтверждённый ответ сервера.
    $("rate").value=quote?.rate || "";
    $("rate-note").textContent=quote ? `USD ${quote.rate} ₽ · ${rateSource()}`
      : rateWarning || (busy ? "Если есть услуги в USD, сервер определяет курс Банка России на дату окончания периода…"
        : "Для услуг в USD курс Банка России определяется автоматически на дату окончания периода.");
    return;
  }
  const rate=decimal("rate");
  $("rate-note").textContent=pendingQuote
    ? `Запрашиваем курс ЦБ на ${dt(pendingQuote.day)}. Расчёт приостановлен.`
    : rate ? `USD ${rate} ₽ · ${rateSource()}` + (!quote && rateDay ? ` · на ${dt(rateDay)}` : "")
    : rateWarning || "Курс не задан. Для услуг в USD запросите курс ЦБ или введите вручную.";
}
function clearRate() {
  $("rate").value="";
  quote=null;
  pendingQuote=null;
  rateDay=null;
  demoRate=false;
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
function acceptLiveRate(data, end) {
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
  rateDay=end;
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
  result=null;
  resultRateSource="";
  if (liveMode()) {clearRate();rateWarning="";}
  showRate();
  status(pendingQuote ? `Запрашиваем курс USD у Банка России на ${dt(pendingQuote.day)}…` : message);
  $("period").textContent="";
  $("output").innerHTML=pendingQuote
    ? '<div class="empty card">Дождитесь ответа ЦБ или введите курс вручную.</div>'
    : '<div class="empty card">Параметры изменились. Нажмите «Рассчитать» для обновления.</div>';
}
function updateButtons() {
  $("cbr").disabled=liveMode() || !!pendingQuote;
  $("submit").disabled=busy || !!pendingQuote || !selected.size;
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
    const sent=b.traffic.filter(r=>r.included&&r.service===s.code).reduce((n,r)=>n+r.paid,0);
    info+=`<p>Отправлено сообщений МВЛ — ${num(sent)}</p>`;
  }
  if (s.minimum) info+=`<p>Минимальный платёж — ${num(s.minimum,2)} ${esc(s.currency)}</p>`;
  info+=`<p class="minor">Услуга ${esc(s.code)} · Тариф № ${esc(s.tariff_id)} · ${dt(s.first)} – ${dt(s.last)}</p>`;
  if (s.parts.length) info+=table(["Начисление","Единиц","Цена, "+s.currency,"Без НДС"],s.parts.map(p=>
    `<tr><td>${esc(p.label)}</td><td>${p.qty===null?"—":num(p.qty)}</td><td>${p.price===null?"—":num(p.price,2)}</td><td>${rub(p.amount)}</td></tr>`).join(""));
  return info;
}
const routeReason = reason => ({before_service_start:"До начала действия услуги",after_service_end:"После окончания действия услуги",unknown:"Причина не указана"}[reason] || "Вне срока действия");
function audit(b) {
  const rows=b.traffic.map(r=>`<tr><td>${dt(r.day)}</td><td>${esc(r.smi)}</td><td>${esc(r.gateway)}</td><td>${num(r.paid)}</td><td>${num(r.written)}</td><td>${num(r.symbols)}</td><td>${r.included?esc(r.service):`${esc(r.service)} · ${esc(routeReason(r.route_reason))}` }</td></tr>`).join("");
  return `<details class="audit"><summary>Статистика по дням и типам сообщений (${b.traffic.length})</summary>`+
    (rows?table(["Дата","SMI","Адрес МВЛ","Отправлено","Списано","Символы","Услуга"],rows):'<div class="empty">Трафика за период нет.</div>')+"</details>";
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
}

async function submit(e) {
  e?.preventDefault();
  if (!modeKnown || !selected.size || busy || pendingQuote) return;
  reset();
  const rev=revision;
  const start=$("start").value,end=$("end").value;
  if (!start || !end || start>end || start.slice(0,7)!==end.slice(0,7)) return status("Укажите период в пределах одного календарного месяца.");
  // Не выдаём ранее выбранный курс за котировку на новую дату.
  if (!liveMode() && decimal("rate") && (rateDay!==end || (quote && Number(quote.rate)!==Number(decimal("rate")))
      || (demoRate && decimal("rate")!=="90"))) {
    clearRate();
    rateWarning="Проверьте курс на дату окончания периода. Запросите курс заново или введите вручную.";
    return reset(rateWarning);
  }
  const params={start,end,clients:[...selected],usd_rate:liveMode()?null:decimal("rate")||null,vat_percent:decimal("vat")};
  const submittedRateSource=params.usd_rate ? rateSource() + (!quote ? ` на ${dt(end)}` : "") : "";
  busy=true;
  updateButtons();
  if (liveMode()) showRate();
  $("output").innerHTML='<div class="empty card">Получаем данные из PostgreSQL…</div>';
  try {
    const data=await request("/api/calculate",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(params)});
    if (rev!==revision) return;
    // Сверяем ответ с параметрами, для которых зафиксировали источник курса.
    const q=data.request;
    if (!q || q.start!==start || q.end!==end || (!liveMode() && ((q.usd_rate==null)!==(params.usd_rate==null)
        || Number(q.usd_rate)!==Number(params.usd_rate))))
      throw Error("Параметры ответа расчёта не совпадают с запросом. Выполните расчёт повторно.");
    if (liveMode()) {acceptLiveRate(data,end);showRate();}
    else resultRateSource=submittedRateSource;
    result=data;
    draw();
    const last=new Date(Date.UTC(+end.slice(0,4),+end.slice(5,7),0)).getUTCDate();
    if (!start.endsWith("-01")||Number(end.slice(8))!==last)
      status("Выбрана часть месяца. Фиксированные платежи и минимумы начислены полностью.");
  } catch(err) {
    if (rev===revision) {
      if (liveMode()) {
        result=null;resultRateSource="";clearRate();
        rateWarning="Курс не подтверждён. Повторите расчёт после устранения ошибки.";
      }
      status(err.message);$("output").innerHTML='<div class="empty card">Расчёт остановлен. Проверьте параметры.</div>';
    }
  } finally {busy=false;updateButtons();if (liveMode()) showRate();}
}
$("form").onsubmit=submit;
$("form").oninput=e=>{
  if (liveMode()) {
    if (e.target.id==="rate") {showRate();return;}
    updateButtons();
    return reset(e.target.id==="end" ? "Дата окончания изменилась. Курс будет определён при новом расчёте." : "");
  }
  if (e.target.id==="rate") {
    pendingQuote=null;
    quote=null;
    demoRate=false;
    rateDay=$("end").value;
    rateWarning="";
  } else if (e.target.id==="end" && ((pendingQuote && pendingQuote.day!==$("end").value)
      || (decimal("rate") && rateDay!==$("end").value))) {
    clearRate();
    rateWarning="Дата окончания изменилась. Запросите курс заново или введите вручную.";
    updateButtons();
    return reset(rateWarning);
  }
  updateButtons();
  reset();
};
$("all").onclick=()=>{
  const ready=catalog.filter(c=>c.configured);
  selected=new Set(selected.size===ready.length?[]:ready.map(c=>c.code));
  reset();list();
};
$("search").oninput=list;
$("cbr").onclick=async()=>{
  if (liveMode() || pendingQuote) return;
  const day=$("end").value;
  if (!day) return status("Сначала выберите дату окончания периода.");
  // Курс зависит только от конечной даты. Новый объект различает повторные запросы на тот же день.
  const current={day};
  clearRate();
  pendingQuote=current;
  rateWarning="";
  reset();
  updateButtons();
  let message;
  try {
    const answer=await request("/api/rate?day="+encodeURIComponent(day));
    if (pendingQuote!==current) return;
    if (!answer || $("end").value!==day || answer.requested!==day || !validQuoteDate(answer.published)
        || answer.published>day || !validQuoteRate(answer.rate))
      throw Error("Проверьте дату и повторите запрос курса ЦБ.");
    quote=answer;
    rateDay=day;
    $("rate").value=answer.rate;
    message=`Курс ЦБ на ${dt(day)} действует с ${dt(answer.published)}. Нажмите «Рассчитать».`;
  } catch(err) {
    if (pendingQuote!==current) return;
    message=err.message;
    rateWarning=message + " Курс не задан. Повторите запрос или введите вручную.";
  }
  pendingQuote=null;
  reset(message);
  updateButtons();
};
async function init(){
  try {
    const data=await request("/api/clients");
    catalog=data.clients;demo=data.demo===true;modeKnown=true;
    $("rate").readOnly=!demo;
    $("cbr").hidden=!demo;
    if (liveMode()) {
      // Пока каталог загружался, могли успеть ввести курс или запросить котировку.
      // Live не наследует их и не принимает запоздалый ответ preview.
      reset();
    }
    $("mode").textContent=demo?"Демо · Тестовые данные":"PostgreSQL · Только чтение";
    const autoDemo=demo && revision===0;
    if(autoDemo){
      $("start").value="2026-06-01";$("end").value="2026-06-30";
      $("rate").value="90";$("vat").value="20";
      rateDay=$("end").value;demoRate=true;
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
