const tg = window.Telegram && window.Telegram.WebApp;
if (tg) {
  tg.ready();
  tg.expand();
}

const errorEl = document.getElementById("error");
const initData = (tg && tg.initData) || "";

function showError(text) {
  errorEl.hidden = !text;
  errorEl.textContent = text || "";
}

async function api(path, options = {}) {
  showError("");
  const headers = Object.assign(
    { "X-Telegram-Init-Data": initData, Accept: "application/json" },
    options.headers || {}
  );
  if (options.body && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  let res;
  try {
    res = await fetch(path, Object.assign({}, options, { headers }));
  } catch (e) {
    throw new Error("Нет связи с сервером. Проверьте сеть и HTTPS-адрес Mini App.");
  }
  let data;
  try {
    data = await res.json();
  } catch (e) {
    throw new Error("Сервер вернул непонятный ответ");
  }
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || "Запрос отклонён");
  }
  return data;
}

function el(html) {
  const wrap = document.createElement("div");
  wrap.innerHTML = html.trim();
  return wrap.firstElementChild;
}

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";");
}

function money(kopecks) {
  const sign = kopecks < 0 ? "−" : "";
  const v = Math.abs(kopecks);
  const r = Math.floor(v / 100);
  const k = String(v % 100).padStart(2, "0");
  return `${sign}${r.toLocaleString("ru-RU")},${k} ₽`;
}

function statusTitle(s) {
  return {
    awaiting_payment: "Ожидает оплаты",
    paid: "Оплачен",
    ready: "Готов к выдаче",
    done: "Выдан",
    cancelled: "Отменён",
    refund_pending: "Возврат в обработке",
    refunded: "Возвращён",
    expired: "Резерв истёк",
    payment_conflict: "Поздняя оплата",
  }[s] || s;
}

document.querySelectorAll("nav button").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("nav button").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const tab = btn.dataset.tab;
    ["orders", "stock", "ops", "expense", "summary"].forEach((id) => {
      document.getElementById("tab-" + id).hidden = id !== tab;
    });
    if (tab === "orders") loadOrders();
    if (tab === "ops") loadOps();
    if (tab === "stock") loadStock();
    if (tab === "summary") loadSummary();
  });
});

document.getElementById("exp-date").value = new Date().toISOString().slice(0, 10);

async function loadOrders() {
  const box = document.getElementById("orders");
  const card = document.getElementById("order-card");
  card.hidden = true;
  try {
    const data = await api("/api/orders");
    box.innerHTML = "";
    if (!data.orders.length) {
      box.appendChild(el("<p class='muted'>Заказов пока нет.</p>"));
      return;
    }
    data.orders.forEach((o) => {
      const node = el(
        `<article class="card"><h3>Заказ № ${o.id} · ${statusTitle(o.status)}</h3>
         <div class="row"><span>${esc(o.customer_name)}</span><strong>${money(o.total)}</strong></div>
         <p class="muted">${o.created_at} UTC</p></article>`
      );
      node.addEventListener("click", () => showOrder(o.id));
      box.appendChild(node);
    });
  } catch (e) {
    showError(e.message);
  }
}

async function showOrder(id) {
  const card = document.getElementById("order-card");
  try {
    const data = await api("/api/orders/" + id);
    const o = data.order;
    const pay = o.payment_record;
    const items = o.items
      .map(
        (i) =>
          `<div class="row"><span>${esc(i.product_name)} × ${i.quantity}</span>
           <span>${money(i.price)} / себест. ${money(i.cost)}</span></div>`
      )
      .join("");
    let actions = "";
    if (["paid", "ready", "done"].includes(o.status)) {
      actions += `<button data-act="start">Вернуть (ещё не меняет сводку)</button>`;
    }
    if (o.status === "refund_pending") {
      actions += `<p class="muted">Ждём подтверждения провайдера. Статус и ошибки — на вкладке «Склад».</p>`;
    }
    if (o.status === "payment_conflict") {
      actions += `<p class="error">Оплата пришла после освобождения резерва: запущен полный возврат.</p>`;
    }
    card.hidden = false;
    card.innerHTML = `
      <h3>Карточка заказа № ${o.id}</h3>
      <p>Статус: <b>${statusTitle(o.status)}</b></p>
      <p class="muted">Покупатель ${esc(o.customer_name)} · id ${o.user_id}</p>
      ${items}
      <div class="row"><span>Итого к оплате</span><strong>${money(o.total)}</strong></div>
      <div class="row"><span>Себестоимость состава</span><span>${money(o.cogs)}</span></div>
      <p class="muted">Платёж: ${
        pay
          ? `#${pay.id} · ${pay.status} · ${money(pay.amount)} ${pay.currency} · ${pay.provider}`
          : "нет"
      }</p>
      <div class="actions">${actions}</div>
    `;
    card.querySelectorAll("button").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          const act = btn.dataset.act;
          if (act === "start") await api(`/api/orders/${o.id}/refund/start`, { method: "POST" });
          await showOrder(o.id);
          await loadOrders();
        } catch (e) {
          showError(e.message);
        }
      });
    });
    card.scrollIntoView({ behavior: "smooth" });
  } catch (e) {
    showError(e.message);
  }
}

function periodParams(fromId, toId) {
  const from = document.getElementById(fromId).value;
  const to = document.getElementById(toId).value;
  const q = new URLSearchParams();
  if (from) q.set("from", from + " 00:00:00");
  if (to) q.set("to", to + " 23:59:59");
  const s = q.toString();
  return s ? "?" + s : "";
}

async function loadOps() {
  const box = document.getElementById("ops");
  try {
    const data = await api("/api/operations" + periodParams("ops-from", "ops-to"));
    box.innerHTML = "";
    if (!data.operations.length) {
      box.appendChild(el("<p class='muted'>Операций за период нет.</p>"));
      return;
    }
    data.operations.forEach((op) => {
      const title = {
        receipt: "Поступление",
        refund: "Возврат",
        expense: "Расход",
        expense_cancel: "Отмена расхода",
      }[op.type] || op.type;
      const node = el(
        `<article class="card">
           <div class="row"><h3>${title}</h3><strong>${op.amount_text}</strong></div>
           <p class="muted">${op.confirmed_at} · ${op.status}${op.order_id ? " · заказ № " + op.order_id : ""}</p>
           <p>${esc(op.description)}</p>
         </article>`
      );
      if (op.type === "expense" && op.status === "succeeded") {
        const b = el("<button type='button'>Отменить расход</button>");
        b.addEventListener("click", async () => {
          try {
            await api(`/api/expenses/${op.id}/cancel`, { method: "POST" });
            await loadOps();
          } catch (e) {
            showError(e.message);
          }
        });
        node.appendChild(b);
      }
      box.appendChild(node);
    });
  } catch (e) {
    showError(e.message);
  }
}

document.getElementById("ops-apply").addEventListener("click", loadOps);

document.getElementById("expense-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    await api("/api/expenses", {
      method: "POST",
      body: JSON.stringify({
        category: document.getElementById("exp-cat").value,
        amount: document.getElementById("exp-amount").value,
        date: document.getElementById("exp-date").value,
        description: document.getElementById("exp-desc").value,
      }),
    });
    document.getElementById("exp-desc").value = "";
    document.getElementById("exp-amount").value = "";
    showError("");
    alert("Расход записан");
  } catch (e) {
    showError(e.message);
  }
});

async function loadSummary() {
  const box = document.getElementById("summary");
  try {
    const data = await api("/api/summary" + periodParams("sum-from", "sum-to"));
    const s = data.summary;
    const period = `${s.date_from || "начало"} — ${s.date_to || "сейчас"}`;
    box.innerHTML = `
      <article class="card">
        <p class="muted">Период: ${period}. Операции по дате подтверждения, не по дате создания заказа.</p>
        <p>Денежный поток</p>
        <div class="metric">${s.cashflow_text}</div>
        <p class="formula">поступления ${s.receipts_text} − возвраты ${s.refunds_text} − расходы ${s.expenses_text}</p>
        <p>Учебный результат</p>
        <div class="metric">${s.result_text}</div>
        <p class="formula">поступления − возвраты − себестоимость оплаченных (${s.cogs_paid_text})
+ себестоимость полностью возвращённых (${s.cogs_refunded_text}) − расходы.
Возврат заказа прошлого периода может сделать результат текущего отрицательным.
Поздняя оплата временно входит в поступления до подтверждения возврата; себестоимость по ней не считается.</p>
      </article>
    `;
  } catch (e) {
    showError(e.message);
  }
}

document.getElementById("sum-apply").addEventListener("click", loadSummary);

let receiptKey = newKey();

function newKey() {
  return Date.now().toString(36) + Math.random().toString(36).slice(2);
}

async function loadStock() {
  try {
    const d = await api("/api/stock");
    const list = (rows, html, empty) => rows.map(html).join("") || `<p class="muted">${empty}</p>`;
    const select = document.getElementById("rcv-product");
    const chosen = select.value;
    select.innerHTML = d.stock.map((s) => `<option value="${s.id}">${esc(s.name)}</option>`).join("");
    if (chosen) select.value = chosen;
    document.getElementById("stock").innerHTML =
      `<table><tr><th>Товар</th><th>На складе</th><th>В резерве</th><th>Доступно</th></tr>` +
      d.stock.map((s) => `<tr><td>${esc(s.name)}</td><td>${s.on_hand}</td><td>${s.reserved}</td><td>${s.available}</td></tr>`).join("") +
      `</table>`;
    document.getElementById("reservations").innerHTML = list(d.reservations,
      (r) => `<article class="card"><b>Заказ № ${r.order_id}</b> · ${esc(r.customer_name)}<br>${esc(r.items)}
        <p class="muted">осталось ${r.seconds_left} с</p></article>`, "Активных резервов нет.");
    document.getElementById("refunds").innerHTML = list(d.refunds,
      (r) => `<article class="card"><b>Заказ № ${r.order_id}</b> · ${r.reason === "late_payment" ? "поздняя оплата" : "возврат менеджера"}
        <p>${r.state === "refund_succeeded" ? "Возврат выполнен" : "Ожидает подтверждения"} · попыток: ${r.attempts}</p>
        ${r.last_error ? `<p class="error">${esc(r.last_error)}</p>` : ""}
        ${r.state === "refund_pending" ? `<button data-job="${r.id}">Повторить сейчас</button>` : ""}</article>`,
      "Возвратов не было.");
    const kinds = { receipt: "Поступление", reserve: "Резерв", release: "Освобождение", sale: "Продажа", return: "Возврат на склад" };
    document.getElementById("stock-log").innerHTML = list(d.log,
      (l) => `<div class="row"><span>${l.created_at} · ${kinds[l.kind] || l.kind} · ${esc(l.product)}${l.order_id ? " · №" + l.order_id : ""}</span>
        <span>склад ${l.d_on_hand}, резерв ${l.d_reserved}</span></div>`, "Движений нет.");
    document.querySelectorAll("button[data-job]").forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/refunds/${b.dataset.job}/retry`, { method: "POST" });
        await loadStock();
      } catch (e) {
        showError(e.message);
      }
    }));
  } catch (e) {
    showError(e.message);
  }
}

document.getElementById("stock-refresh").addEventListener("click", loadStock);
document.getElementById("receipt-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    await api("/api/stock/receipts", {
      method: "POST",
      body: JSON.stringify({
        product_id: Number(document.getElementById("rcv-product").value),
        quantity: Number(document.getElementById("rcv-qty").value),
        key: receiptKey,
      }),
    });
    receiptKey = newKey(); // при ошибке сети ключ остаётся прежним: повтор безопасен
    document.getElementById("rcv-qty").value = "";
    await loadStock();
  } catch (e) {
    showError(e.message);
  }
});

if (!initData) {
  showError("Откройте кабинет из Telegram-бота менеджера. Прямой заход в браузере без initData не даёт доступ.");
} else {
  loadOrders();
}
