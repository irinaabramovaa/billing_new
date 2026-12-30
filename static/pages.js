"use strict";

const pages = new Map([
  ["/messages", "messages"],
  ["/flights", "flights"],
  ["/mixed", "mixed"],
  ["/clients", "clients-page"],
]);
let messagesStarted = false;
let directory = null;
let directoryCode = "";

function directoryRows(client) {
  const rows = client.services.map(service => {
    const method = service.calculation;
    const scope = [service.gateway, ...(service.smi || [])].filter(Boolean).join(" · ");
    const dates = [service.valid_from && "с " + dt(service.valid_from),
                   service.valid_to && "по " + dt(service.valid_to)].filter(Boolean).join(" ");
    return `<tr>
      <td>${esc(service.name)}<small>${esc(service.code)}${scope ? " · " + esc(scope) : ""}</small></td>
      <td>${method ? esc(method.title) + "<small>Версия " + esc(method.version) + "</small>" : "Нет настройки"}</td>
      <td>${service.active ? "Включена" : "Отключена"}<small>${esc(dates)}</small></td>
    </tr>`;
  }).join("");
  return rows ? table(["Услуга", "Методика", "Статус и срок"], rows)
              : '<p class="empty">У клиента нет услуг в справочнике.</p>';
}

function showDirectory() {
  const query = $("directory-search").value.trim().toLowerCase();
  const clients = directory.filter(c => !query ||
    [c.code, c.name, ...c.services.flatMap(s => [s.code, s.name, s.calculation?.title, s.gateway, ...(s.smi || [])])]
      .join(" ").toLowerCase().includes(query));
  const current = clients.find(c => c.code === directoryCode) || clients[0];
  if (current) directoryCode = current.code;
  $("directory-count").textContent = `${clients.length} из ${directory.length}`;
  const list = $("directory-list");
  list.replaceChildren();
  for (const client of clients) {
    const button = document.createElement("button");
    button.className = "client";
    button.type = "button";
    button.setAttribute("aria-pressed", String(client === current));
    button.innerHTML = `<span><b>${esc(client.code)}</b>${esc(client.name)}</span><small>${client.services.length}</small>`;
    button.onclick = () => {
      directoryCode = client.code;
      showDirectory();
      list.querySelector('[aria-pressed="true"]').focus({preventScroll: true});
    };
    list.append(button);
  }
  const detail = $("directory-detail");
  if (!current) {
    detail.innerHTML = '<p class="empty">Клиенты не найдены.</p>';
    return;
  }
  detail.innerHTML = `<div class="titlebar">
    <div><h2>${esc(current.name)}</h2><small>${esc(current.code)} · Услуг в базе — ${current.services.length}</small></div>
    <span class="tag">${current.active ? "Активен" : "Неактивен"}</span></div>
    ${current.configured ? "" : '<p class="demo-info">Профиль расчёта не настроен.</p>'}
    ${directoryRows(current)}`;
}

async function loadDirectory() {
  try {
    const data = await request("/api/directory");
    directory = data.clients;
    $("mode").textContent = data.demo ? "Демо · Тестовые данные" : "PostgreSQL · Только чтение";
    $("directory-search").oninput = showDirectory;
    showDirectory();
  } catch (error) {
    $("mode").textContent = "Ошибка подключения";
    $("directory-detail").innerHTML = `<p class="empty">${esc(error.message)}</p>`;
  }
}

function showPage() {
  const path = location.pathname === "/" ? "/messages" : location.pathname;
  for (const [url, id] of pages) $(id).hidden = url !== path;
  for (const link of document.querySelectorAll("nav a")) {
    if (link.pathname === path) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  document.title = "Биллинг · " + $(pages.get(path)).querySelector("h1").textContent;
  $("mode").hidden = path === "/flights" || path === "/mixed";
  if (path === "/messages" && !messagesStarted) {
    messagesStarted = true;
    return init();
  }
  if (path === "/clients" && !directory) return loadDirectory();
}

for (const link of document.querySelectorAll("nav a, .pending a")) {
  link.onclick = event => {
    if (event.ctrlKey || event.shiftKey || event.metaKey || event.altKey || event.button) return;
    event.preventDefault();
    if (location.pathname !== link.pathname) history.pushState(null, "", link.pathname);
    showPage();
    window.scrollTo(0, 0);
  };
}
window.addEventListener("popstate", showPage);
showPage();
