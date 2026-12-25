// The page of the orders desk. It hides what a person may not do, as a convenience only: the server decides every time.
// Permissions are read at the start, when the person goes to another company or section, and after a refusal. They are
// never read in the background: whoever has an order open keeps the buttons of that moment, and the server says no.

import { TEXTS } from "./texts.js";

const ORDER_PERMISSIONS = ["orders.read", "orders.edit_draft", "orders.send", "orders.edit_sent", "orders.refund"];
// Only to show which permissions a role leaves open. What a role really allows is stored in the database.
const ROLES = {
  owner: ORDER_PERMISSIONS,
  manager: ORDER_PERMISSIONS,
  staff: ["orders.read", "orders.edit_draft", "orders.send"],
};
const MONEY = { type: "text", dir: "ltr", inputmode: "decimal", class: "money" };
const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

const state = {
  language: "en",
  demo: [],
  me: null,
  route: {},
  turn: 0, // Goes up with every page opened, so that a late answer is not shown on another page.
  busy: false,
  loading: false,
  message: null,
  focus: null,
  errors: {},
  ...emptyPage(),
  signIn: { email: "", password: "" },
};
// One key per refund that has no certain answer yet, for each person. Pressing again sends the same key, so it is paid
// once at most. Once an attempt has got lost, only an answer about this very key settles it.
const refundKeys = new Map();
const LISTED = 500; // The server sends no more than these.

function emptyPage() {
  return { orders: null, order: null, members: null, edit: null, entered: null, drafts: new Map(), ...emptyForms() };
}

function emptyForms() {
  return { create: { customer: "", note: "", amount_cents: "" }, refund: { amount_cents: "", reason: "" } };
}

// --- Words ------------------------------------------------------------------------------------------------------------

function known(key) {
  return Object.hasOwn(TEXTS[state.language], key);
}

/** The text for a key. Values in it become plain text; use say() where they may be in the other script. */
function t(key, values = {}) {
  return TEXTS[state.language][key].replace(/\{(\w+)\}/g, (_, name) => word(values[name]));
}

/** The same as nodes, with every value isolated, so that a Latin name does not disturb an Arabic sentence. */
function say(key, values = {}) {
  return TEXTS[state.language][key].split(/\{(\w+)\}/).map((part, index) => {
    if (index % 2 === 0) return part;
    return typeof values[part] === "object" ? word(values[part]) : iso(values[part]);
  });
}

/** A value that is itself a word of the page is given as {key}, so that it follows the language. */
function word(value) {
  return value !== null && typeof value === "object" ? t(value.key) : String(value);
}

function named(kind, name) {
  return known(`${kind}.${name}`) ? t(`${kind}.${name}`) : name;
}

function amountText(cents, grouped = true) {
  const whole = String(Math.trunc(cents / 100));
  return `${grouped ? whole.replace(/\B(?=(\d{3})+$)/g, ",") : whole}.${String(cents % 100).padStart(2, "0")}`;
}

/** Whole cents, or null. Works on the characters, so nothing is rounded. Digits of an Arabic keyboard are fine too. */
function readAmount(text) {
  const plain = text
    .trim()
    .replace(/[٠-٩]/g, (digit) => String(digit.charCodeAt(0) - 0x660))
    .replace(/[۰-۹]/g, (digit) => String(digit.charCodeAt(0) - 0x6f0))
    .replace(/٫/g, ".")
    .replace(/٬/g, ",");
  const match = /^(\d{1,9}|\d{1,3}(?:,\d{3}){1,2})(?:\.(\d{1,2}))?$/.exec(plain);
  if (!match) return null;
  const cents = Number(match[1].replace(/,/g, "") + (match[2] ?? "").padEnd(2, "0"));
  return cents >= 1 && cents <= 100_000_000 ? cents : null;
}

function timeText(value) {
  const locale = state.language === "ar" ? "ar-u-ca-gregory-nu-latn" : "en-GB";
  const time = new Date(value);
  const day = new Intl.DateTimeFormat(locale, { day: "numeric", month: "long", year: "numeric" }).format(time);
  const hour = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(time);
  return `${day}${t("separator")}${hour}`;
}

// --- Building the page ------------------------------------------------------------------------------------------------

/** An element. Data only ever enters the page here, as text or as an attribute value, never as markup. */
function h(tag, properties = {}, ...content) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(properties)) {
    if (value === undefined || value === null || value === false) continue;
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name === "data") Object.assign(node.dataset, value);
    else if (name === "value" || name === "checked") node[name] = value;
    else node.setAttribute(name, value === true ? "" : String(value));
  }
  node.append(...content.flat(3).filter((part) => part !== undefined && part !== null && part !== false));
  return node;
}

function iso(value) {
  return h("bdi", {}, String(value));
}

function figure(cents) {
  return h("bdi", { class: "figure" }, amountText(cents));
}

function button(key, work, properties = {}) {
  return h("button", { type: "button", onclick: act(work), ...properties }, t(key));
}

/** One labelled input. An error is announced with the input it belongs to. */
function field(form, name, label, { changed, ...properties } = {}) {
  const id = `${form}-${name}`;
  const wrong = state.errors[form]?.includes(name);
  const input = h(properties.rows ? "textarea" : "input", {
    id,
    dir: "auto",
    autocomplete: "off",
    ...properties,
    value: state[form][name],
    "aria-invalid": wrong && "true",
    "aria-describedby": wrong && `${id}-error`,
    oninput: (event) => {
      state[form][name] = event.target.value;
      changed?.();
    },
  });
  return h("div", { class: "field" }, [
    h("label", { for: id }, t(label)),
    input,
    wrong && h("p", { id: `${id}-error`, class: "wrong" }, t(`field.${name}`)),
  ]);
}

function render() {
  const page = document.getElementById("main");
  const active = document.activeElement;
  const id = active?.id;
  const selection = active?.matches?.("textarea, input[type=text]") ? [active.selectionStart, active.selectionEnd] : null;

  document.documentElement.lang = state.language;
  document.documentElement.dir = state.language === "ar" ? "rtl" : "ltr";
  document.title = state.me ? `${state.me.name} – ${t("app")}` : t("app");
  document.getElementById("header").replaceChildren(...headerView());
  document.getElementById("dismiss").textContent = t("dismiss");
  page.replaceChildren(...(state.me ? deskView() : signInView()));

  // Everything was built anew: put the cursor back, or on the nearest heading if its element is gone.
  const wanted = state.focus ?? id;
  state.focus = null;
  if (!wanted) return;
  const target = document.getElementById(wanted) ?? document.getElementById("detail-title") ?? document.getElementById("title");
  target?.focus({ preventScroll: target.id === id });
  if (selection && target?.id === id) target.setSelectionRange(...selection);
}

function headerView() {
  return [
    h("p", { class: "app" }, t("app")),
    h("div", { class: "languages", role: "group", "aria-label": t("language") }, [
      languageButton("ar", "العربية"),
      h("span", { "aria-hidden": "true" }, "/"),
      languageButton("en", "English"),
    ]),
    state.me &&
      h("div", { class: "person" }, [
        h("span", { data: { test: "person" } }, iso(state.me.name)),
        button("sign_out", signOut, { id: "sign-out", class: "quiet", data: { test: "sign-out" } }),
      ]),
  ].filter(Boolean);
}

function languageButton(language, name) {
  return h(
    "button",
    {
      type: "button",
      id: `lang-${language}`,
      class: "quiet",
      lang: language,
      "aria-pressed": String(state.language === language),
      data: { test: `lang-${language}` },
      onclick: () => {
        state.language = language;
        try {
          localStorage.setItem("language", language);
        } catch {
          // Private windows may refuse storage. The choice then lasts until the page is closed.
        }
        render();
        renderMessage();
      },
    },
    name,
  );
}

function demoRoles(person) {
  return person.roles.flatMap(({ role, company }, index) => [index > 0 && t("separator"), ...say("role_at", { role: { key: `role.${role}` }, company })]);
}

function signInView() {
  const people = state.demo.map((person) =>
    h("li", {}, [
      h(
        "button",
        {
          type: "button",
          data: { test: "sign-in-as", email: person.email },
          onclick: act(() => signIn({ email: person.email, password: person.password })),
        },
        [h("strong", {}, iso(person.name)), h("span", { class: "minor" }, demoRoles(person))],
      ),
    ]),
  );
  return [
    h("div", { class: "entrance" }, [
      people.length > 0 &&
        h("section", { "aria-labelledby": "demo-title" }, [
          h("h1", { id: "demo-title" }, t("demo_title")),
          h("p", {}, t("demo_note")),
          h("ul", { class: "people" }, people),
          h("p", { class: "minor" }, t("demo_two")),
        ]),
      h("form", { novalidate: true, "aria-labelledby": "title", onsubmit: act(signInWithForm) }, [
        h(people.length > 0 ? "h2" : "h1", { id: "title", tabindex: "-1" }, t(people.length > 0 ? "form_title" : "sign_in")),
        field("signIn", "email", "email", { type: "email", dir: "ltr", autocomplete: "username", data: { test: "email" } }),
        field("signIn", "password", "password", { type: "password", dir: "ltr", autocomplete: "current-password", data: { test: "password" } }),
        h("button", { type: "submit", id: "sign-in", class: "primary", data: { test: "sign-in" } }, t("sign_in")),
      ]),
    ]),
  ];
}

function deskView() {
  const company = currentCompany();
  if (!company) {
    if (state.me.companies.length > 0) return [];
    return [
      h("div", { class: "nowhere" }, [
        h("h1", { id: "title", tabindex: "-1" }, t("no_company_title")),
        h("p", { data: { test: "no-company" } }, t("no_company")),
        button("check_again", checkAgain, { id: "check-again" }),
      ]),
    ];
  }
  const { section } = state.route;
  const tab = (name) =>
    h("a", { href: `#/${company.id}/${name}`, "aria-current": section === name && "page", data: { test: `nav-${name}` } }, t(name));
  return [
    state.me.companies.length > 1 &&
      h("div", { class: "companies", role: "group", "aria-label": t("company") }, [
        h("span", { "aria-hidden": "true" }, t("company")),
        state.me.companies.map((one) =>
          h(
            "button",
            {
              type: "button",
              id: `company-${one.id}`,
              "aria-pressed": String(one.id === company.id),
              data: { test: "company", id: one.id },
              onclick: () => go(`${one.id}/orders`),
            },
            iso(one.name),
          ),
        ),
      ]),
    h("h1", { id: "title", tabindex: "-1", data: { test: "company-name" } }, iso(company.name)),
    h("dl", { class: "rights" }, [
      h("div", {}, [h("dt", {}, t("your_role")), h("dd", { data: { test: "my-role", role: company.role } }, named("role", company.role))]),
      h("div", {}, [
        h("dt", {}, t("you_may")),
        h("dd", { data: { test: "my-permissions" } }, sorted(company.permissions).map((name) => named("permission", name)).join(t("separator"))),
      ]),
    ]),
    may("members.read") && h("nav", {}, [tab("orders"), tab("members")]),
    section === "members" ? membersView() : ordersView(company),
  ].filter(Boolean);
}

/** In the order in which work happens, not in the order of the alphabet. */
function sorted(permissions) {
  const order = [...ORDER_PERMISSIONS, "members.read", "members.manage"];
  return [...permissions].sort((one, other) => order.indexOf(one) - order.indexOf(other));
}

function loading() {
  return h("p", { class: "loading" }, t("loading"));
}

/** A table that turns into stacked lines where it has little room. The roles keep it a table for screen readers. */
function table(label, columns, rows) {
  const heads = columns.map(([key, look]) => h("th", { role: "columnheader", scope: "col", class: look }, key && t(key)));
  return h("div", { class: "room" }, [
    h("table", { role: "table", "aria-label": label }, [
      h("thead", { role: "rowgroup" }, h("tr", { role: "row" }, heads)),
      h("tbody", { role: "rowgroup" }, rows),
    ]),
  ]);
}

function cell(look, label, ...content) {
  return h("td", { role: "cell", class: look, data: label ? { label: t(label) } : {} }, content);
}

// --- Orders -----------------------------------------------------------------------------------------------------------

function ordersView(company) {
  const { item } = state.route;
  const link = ({ id, number }) =>
    h("a", { id: `order-${id}`, href: `#/${company.id}/orders/${id}`, "aria-label": t("open_order", { number }) }, iso(number));
  const rows = state.orders?.map((order) =>
    h("tr", { role: "row", class: "order", "aria-current": order.id === item && "true", data: { test: "order", id: order.id }, onclick: openRow }, [
      cell("number", null, link(order)),
      cell("customer", null, iso(order.customer)),
      cell("note", null, iso(shortened(order.note))),
      cell("amount", null, figure(order.amount_cents)),
      cell("refunded", "refunded", order.refunded_cents > 0 && figure(order.refunded_cents)),
      cell("status", null, named("status", order.status)),
    ]),
  );
  const list = h("section", { class: "list", "aria-label": t("orders") }, [
    h("div", { class: "tools" }, [
      may("orders.edit_draft") &&
        h("button", { type: "button", id: "new-order", data: { test: "new-order" }, onclick: () => go(`${company.id}/orders/new`) }, t("new_order")),
      h(
        "a",
        { href: `/api/companies/${company.id}/orders.csv`, id: "csv", download: "orders.csv", onclick: act(download), data: { test: "csv" } },
        t("csv"),
      ),
    ]),
    !rows && state.loading && loading(),
    rows?.length === 0 && h("p", {}, t("no_orders")),
    rows?.length >= LISTED && h("p", { class: "minor", data: { test: "only-latest" } }, say("only_latest", { number: LISTED })),
    rows?.length > 0 &&
      table(t("orders"), ["number", "customer", "note", "amount", "refunded", "status"].map((name) => [name, name]), rows),
  ]);
  return h("div", { class: item ? "desk open" : "desk" }, [
    list,
    item && h("section", { class: "detail", "aria-labelledby": "detail-title" }, item === "new" ? newOrderView() : orderView()),
  ]);
}

/** The start of a long note, for the list. Cut here and not by the style sheet, which misplaces the dots in the other script. */
function shortened(text) {
  const letters = [...text];
  if (letters.length <= 60) return text;
  return `${letters.slice(0, 60).join("").replace(/\s+\S{0,20}$/, "")}…`;
}

function openRow(event) {
  if (event.target.closest("a")) return; // The link does it by itself, also in a new tab.
  go(event.currentTarget.querySelector("a").getAttribute("href").slice(2));
}

function detailHead(title, status) {
  return h("div", { class: "detail-head" }, [
    h("h2", { id: "detail-title", tabindex: "-1" }, title),
    status && h("span", { class: "minor", data: { test: "status", status } }, named("status", status)),
    h("button", { type: "button", id: "back", class: "quiet", data: { test: "back" }, onclick: closeOrder }, [
      h("span", { class: "narrow" }, t("back")),
      h("span", { class: "wide" }, t("close")),
    ]),
  ]);
}

/** [fixed] is for the amount alone: once an order is sent, nobody can change it. */
function orderFields(form, properties = {}, fixed = false) {
  return [
    field(form, "customer", "customer", { type: "text", ...properties, data: { test: "customer" } }),
    field(form, "note", "note", { rows: 3, ...properties, data: { test: "note" } }),
    field(form, "amount_cents", "amount", { ...MONEY, ...properties, ...(fixed ? { readonly: true } : {}), data: { test: "amount" } }),
  ];
}

function newOrderView() {
  return [
    detailHead(t("new_order")),
    h("form", { novalidate: true, "aria-labelledby": "detail-title", onsubmit: act(createOrder) }, [
      orderFields("create"),
      h("div", { class: "actions" }, h("button", { type: "submit", id: "create", class: "primary", data: { test: "create" } }, t("create"))),
    ]),
  ];
}

function orderView() {
  const { order } = state;
  if (!order) return state.loading ? loading() : null;
  const open = order.status !== "closed" && may(`orders.edit_${order.status}`);
  const left = order.amount_cents - order.refunded_cents;
  const save = h("button", { type: "submit", id: "save", class: "primary", data: { test: "save" } }, t("save"));
  const discard = h("button", { type: "button", id: "discard", data: { test: "discard" }, onclick: discardChanges }, t("discard"));
  const changed = () => {
    discard.hidden = !isChanged();
  };
  changed();
  return [
    detailHead(say("order_title", { number: order.number }), order.status),
    h("form", { novalidate: true, "aria-labelledby": "detail-title", onsubmit: act(saveOrder) }, [
      orderFields("edit", { readonly: !open, changed }, order.status !== "draft"),
      open && order.status !== "draft" && h("p", { class: "minor" }, t("amount_fixed")),
      state.entered &&
        h("div", { class: "entered", data: { test: "entered" } }, [
          h("p", {}, t("entered")),
          h(
            "dl",
            {},
            Object.entries(state.entered).map(([name, value]) =>
              h("div", {}, [h("dt", {}, `${t(name === "amount_cents" ? "amount" : name)}:`), h("dd", {}, iso(value))]),
            ),
          ),
        ]),
      open && h("div", { class: "actions" }, [save, discard]),
      !open && h("p", { class: "minor", data: { test: "read-only" } }, t(order.status === "closed" ? "read_only_closed" : "read_only")),
    ]),
    order.status === "draft" &&
      may("orders.send") &&
      h("div", { class: "part" }, [h("p", { class: "minor" }, t("send_hint")), button("send", sendOrder, { id: "send", data: { test: "send" } })]),
    order.status === "sent" &&
      may("orders.refund") &&
      left > 0 &&
      h("form", { class: "part", novalidate: true, "aria-labelledby": "refund-title", onsubmit: act(refundOrder) }, [
        h("h3", { id: "refund-title" }, t("refund_title")),
        h("p", { class: "minor" }, say("refundable", { amount: amountText(left) })),
        field("refund", "amount_cents", "amount", { ...MONEY, data: { test: "refund-amount" } }),
        field("refund", "reason", "reason", { type: "text", data: { test: "refund-reason" } }),
        h("div", { class: "actions" }, h("button", { type: "submit", id: "refund", data: { test: "refund" } }, t("refund"))),
      ]),
    order.status !== "draft" &&
      h("div", { class: "part" }, [
        h("h3", {}, t("refunds")),
        order.refunds.length === 0 && h("p", { class: "minor" }, t("no_refunds")),
        order.refunds.length > 0 && h("ul", { class: "lines" }, order.refunds.map((one) =>
          h("li", { data: { test: "refund-item" } }, [
            figure(one.amount_cents),
            h("span", { class: "grow" }, iso(one.reason)),
            h("span", { class: "minor" }, timeText(one.created_at)),
          ]),
        )),
      ]),
    h("div", { class: "part" }, [
      h("h3", {}, t("history")),
      order.history.length === 0 && h("p", { class: "minor" }, t("no_history")),
      order.history.length > 0 && h("ul", { class: "lines" }, order.history.map((one) =>
        h("li", { data: { test: "history-item", kind: one.kind } }, [
          h("span", { class: "grow" }, t(known(`event.${one.kind}`) ? `event.${one.kind}` : "event.other")),
          h("span", { class: "minor" }, timeText(one.at)),
        ]),
      )),
    ]),
  ];
}

/** The order as it stands in the form, before anybody types. */
function asForm(order) {
  return {
    customer: order.customer.replace(/[\r\n]+/g, " "),
    note: order.note.replace(/\r\n?/g, "\n"),
    amount_cents: amountText(order.amount_cents, false),
  };
}

/** Which fields differ from the stored order, as the person typed them. */
function changedFields() {
  if (!state.order || !state.edit) return {};
  const stored = asForm(state.order);
  return Object.fromEntries(
    Object.entries(state.edit).filter(([name, value]) =>
      name === "amount_cents" ? readAmount(value) !== state.order.amount_cents : value.trim() !== stored[name].trim(),
    ),
  );
}

function isChanged() {
  return Object.keys(changedFields()).length > 0;
}

function discardChanges() {
  state.edit = asForm(state.order);
  state.errors = {};
  state.focus = "detail-title";
  tell(null);
  render();
}

function closeOrder() {
  state.focus = state.route.item === "new" ? "new-order" : `order-${state.route.item}`;
  go(`${state.route.company}/orders`);
}

/** Checks what the server cannot be asked: missing values and an amount that is not one. Lengths are its business. */
function sendable(form, values) {
  const body = {};
  const wrong = [];
  for (const [name, value] of Object.entries(values)) {
    body[name] = name === "amount_cents" ? readAmount(value) : value.trim();
    if (body[name] === null || (body[name] === "" && name !== "note")) wrong.push(name);
  }
  return wrong.length > 0 ? mark(form, wrong) : body;
}

function mark(form, fields, action) {
  state.errors = { [form]: fields };
  const first = Object.keys(state[form] ?? {}).find((name) => fields.includes(name));
  state.focus = first ? `${form}-${first}` : null;
  render();
  tell("invalid_input", [...failure(action), { key: "code.invalid_input" }]);
  return null;
}

async function createOrder() {
  const { turn } = state;
  const { company } = state.route;
  const body = sendable("create", state.create);
  if (!body) return;
  const answer = await call("POST", `/api/companies/${company}/orders`, body);
  if (!answer.ok) return refused(answer, "create", turn);
  if (turn === state.turn) {
    state.focus = "detail-title";
    await open(`${company}/orders/${answer.data.id}`);
  }
  done("create", { number: answer.data.number });
}

async function saveOrder() {
  const { turn, order } = state;
  const changes = changedFields();
  if (Object.keys(changes).length === 0) return tell("unchanged", [{ key: "unchanged" }], "plain");
  const body = sendable("edit", changes);
  if (!body) return;
  const answer = await call("PATCH", orderPath(order), { version: order.version, ...body });
  if (!answer.ok) return refused(answer, "edit", turn, changes);
  await refresh(turn, answer.data);
  done("edit", { number: order.number });
}

async function sendOrder() {
  const { turn, order } = state;
  if (isChanged()) return tell("unsaved_changes", [{ key: "unsaved_changes" }]);
  const answer = await call("POST", `${orderPath(order)}/send`, { version: order.version });
  if (!answer.ok) return refused(answer, "send", turn);
  await refresh(turn, answer.data);
  done("send", { number: order.number });
}

async function refundOrder() {
  const { turn, order } = state;
  if (isChanged()) return tell("unsaved_changes", [{ key: "unsaved_changes" }]);
  const body = sendable("refund", state.refund);
  if (!body) return;
  const place = refundPlace(order);
  const attempt = refundKeys.get(place) ?? { key: crypto.randomUUID(), lost: false };
  refundKeys.set(place, attempt);
  const answer = await call("POST", `${orderPath(order)}/refunds`, { ...body, request_key: attempt.key });
  if (isUnsure(answer)) attempt.lost = true;
  else if (!attempt.lost || answer.ok || answer.code === "request_key_used") refundKeys.delete(place);
  if (!answer.ok) return refused(answer, "refund", turn);
  if (turn === state.turn) state.refund = emptyForms().refund;
  await refresh(turn);
  if (answer.status === 200) tell("saved", [{ key: "done.refund_again" }], "good");
  else done("refund", { amount: amountText(body.amount_cents), number: order.number });
}

function refundPlace(order) {
  return `${state.me.id} ${order.id}`;
}

/** Whether an earlier refund of this order may have been recorded although no answer came. */
function refundMayBeRecorded() {
  return Boolean(state.order && state.me && refundKeys.get(refundPlace(state.order))?.lost);
}

function orderPath(order) {
  return `/api/companies/${order.company_id}/orders/${order.id}`;
}

async function download() {
  const { turn } = state;
  const answer = await call("GET", `/api/companies/${state.route.company}/orders.csv`);
  if (!answer.ok) return refused(answer, "see", turn);
  const address = URL.createObjectURL(answer.data);
  h("a", { href: address, download: "orders.csv" }).click();
  setTimeout(() => URL.revokeObjectURL(address), 10_000);
}

// --- Members ----------------------------------------------------------------------------------------------------------

function membersView() {
  const manage = may("members.manage");
  if (!state.members) return state.loading ? loading() : h("div");
  return h("section", { class: "members", "aria-label": t("members") }, [
    manage && h("p", { class: "minor" }, t("members_hint")),
    table(
      t("members"),
      [["member", "name"], ["role", "role"], ["membership", "active"], ["extra", "extra"], ...(manage ? [["", "do"]] : [])],
      state.members.map((member) => (manage ? editableMember(member) : plainMember(member))),
    ),
  ]);
}

function memberName(member) {
  return cell("name", null, [iso(member.name), h("span", { class: "minor" }, iso(member.email))]);
}

function plainMember(member) {
  return h("tr", { role: "row", data: { test: "member", id: member.id } }, [
    memberName(member),
    cell("role", "role", named("role", member.role)),
    cell("active", "membership", t(member.active ? "active" : "suspended")),
    cell("extra", "extra", sorted(member.extra_permissions).map((name) => named("permission", name)).join(t("separator")) || t("no_extra")),
  ]);
}

function editableMember(member) {
  // A draft holds all of a person's permissions. Kept beyond a change by somebody else, it would undo that change.
  const kept = state.drafts.get(member.id);
  const { role, active, version } = member;
  const draft = kept?.version === version ? kept : { role, active, version, extra: new Set(member.extra_permissions) };
  const { name } = member;
  const extras = cell("extra", "extra");
  const save = button("member_save", () => saveMember(member, draft), {
    id: `save-${member.id}`,
    "aria-label": t("save_of", { name }),
    data: { test: "member-save" },
  });

  const update = () => {
    if (isSameMember(member, draft)) state.drafts.delete(member.id);
    else state.drafts.set(member.id, draft);
    save.classList.toggle("primary", state.drafts.has(member.id));
  };
  const listExtras = () => {
    const offered = offeredExtras(member, draft.role);
    extras.replaceChildren(
      offered.length === 0
        ? h("span", { class: "minor" }, t("all_in_role"))
        : h("div", { class: "choices", role: "group", "aria-label": t("extra_of", { name }) }, offered.map((permission) =>
            check(`extra-${member.id}-${permission}`, named("permission", permission), draft.extra.has(permission), {
              test: "member-extra",
              permission,
            }, (on) => {
              if (on) draft.extra.add(permission);
              else draft.extra.delete(permission);
              update();
            }),
          )),
    );
  };
  listExtras();
  update();

  const roles = [...new Set([...Object.keys(ROLES), member.role])];
  return h("tr", { role: "row", data: { test: "member", id: member.id } }, [
    memberName(member),
    cell(
      "role",
      "role",
      h(
        "select",
        {
          id: `role-${member.id}`,
          "aria-label": t("role_of", { name }),
          data: { test: "role" },
          onchange: (event) => {
            draft.role = event.target.value;
            listExtras();
            update();
          },
        },
        roles.map((role) => h("option", { value: role, selected: role === draft.role }, named("role", role))),
      ),
    ),
    cell(
      "active",
      "membership",
      check(`active-${member.id}`, t("active"), draft.active, { test: "member-active" }, (on) => {
        draft.active = on;
        update();
      }, t("active_of", { name })),
    ),
    extras,
    cell("do", null, save),
  ]);
}

function check(id, text, on, data, changed, label) {
  return h("label", { class: "check" }, [
    h("input", { type: "checkbox", id, checked: on, "aria-label": label, data, onchange: (event) => changed(event.target.checked) }),
    h("span", {}, text),
  ]);
}

/** What the role does not include, plus what is stored already: nothing that a person has is hidden from the owner. */
function offeredExtras(member, role) {
  return sorted(new Set([...ORDER_PERMISSIONS.filter((name) => !ROLES[role]?.includes(name)), ...member.extra_permissions]));
}

function chosenExtras(member, draft) {
  return offeredExtras(member, draft.role).filter((name) => draft.extra.has(name));
}

function isSameMember(member, draft) {
  const stored = sorted(member.extra_permissions).join();
  return draft.role === member.role && draft.active === member.active && chosenExtras(member, draft).join() === stored;
}

async function saveMember(member, draft) {
  const { turn } = state;
  if (isSameMember(member, draft)) return tell("unchanged", [{ key: "unchanged" }], "plain");
  const answer = await call("PUT", `/api/companies/${state.route.company}/members/${member.id}`, {
    version: draft.version,
    role: draft.role,
    active: draft.active,
    extra_permissions: chosenExtras(member, draft),
  });
  if (!answer.ok) return refused(answer, "member", turn);
  if (turn === state.turn) {
    state.drafts.delete(member.id);
    state.members = state.members.map((one) => (one.id === member.id ? answer.data : one));
    if (member.id === state.me.id) return ownRightsChanged(member);
    render();
  }
  done("member", { name: member.name });
}

/** People can change their own role too, as long as another owner remains. */
async function ownRightsChanged(member) {
  const before = currentCompany();
  if (!(await readMe())) return;
  if (!currentCompany()) return leaveCompany(before, []);
  if (!may("members.read")) await open(`${state.route.company}/orders`);
  render();
  done("member", { name: member.name });
}

// --- Talking to the server ----------------------------------------------------------------------------------------------

/** Always returns, also without an answer: {ok, status, code, fields, data}. Status 0 means that none came. */
async function call(method, path, body) {
  try {
    const response = await fetch(path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body && JSON.stringify(body),
      signal: AbortSignal.timeout(30_000),
    });
    if (response.ok) {
      const kind = response.headers.get("Content-Type") ?? "";
      const data = response.status === 204 ? null : await (kind.startsWith("application/json") ? response.json() : response.blob());
      return { ok: true, status: response.status, data };
    }
    const said = await response.json().catch(() => ({}));
    const code = said.code ?? (response.status >= 500 ? "server_error" : `http_${response.status}`);
    return { ok: false, status: response.status, code, fields: said.fields ?? [] };
  } catch {
    return { ok: false, status: 0, code: "network", fields: [] };
  }
}

function isUnsure(answer) {
  return answer.status === 0 || answer.status >= 500;
}

/** One action at a time. A second press while the first is under way does nothing. */
function act(work) {
  return async (event) => {
    event?.preventDefault();
    if (state.busy) return;
    state.busy = true;
    state.errors = {};
    clearMessage();
    document.getElementById("main").setAttribute("aria-busy", "true");
    try {
      await work();
    } finally {
      state.busy = false;
      document.getElementById("main").removeAttribute("aria-busy");
      render();
      renderMessage();
    }
  };
}

function failure(action) {
  if (action === "refund" && refundMayBeRecorded()) return [{ key: "maybe.refund" }];
  return known(`not.${action}`) ? [{ key: `not.${action}` }] : [];
}

/**
 * The server said no. What this page shows may be out of date then, so the permissions and the stored values are read
 * again before the person is told why.
 */
async function refused(answer, action, turn, entered = null) {
  const { code } = answer;
  if (answer.status === 401) return endSession([...failure(action), { key: "code.not_signed_in" }]);
  if (isUnsure(answer)) {
    render();
    return tell(code, [{ key: `code.${code}` }, { key: known(`unsure.${action}`) ? `unsure.${action}` : "unsure.other" }]);
  }
  const form = { edit: "edit", create: "create", refund: "refund" }[action];
  if (code === "invalid_input" && turn === state.turn) {
    if (action === "refund" && refundMayBeRecorded()) await refresh(turn);
    return mark(form, answer.fields, action);
  }
  if (turn !== state.turn || code === "other_site") return tell(code, [...failure(action), ...reason(code, action)]);

  const before = currentCompany();
  if (!(await readMe())) return;
  if (!currentCompany()) return leaveCompany(before, failure(action));
  if (state.route.section === "members") {
    if (!may("members.read")) await open(`${before.id}/orders`);
    else await refresh(turn);
  } else if (state.route.item && (code === "not_found" || (action === "create" && !may("orders.edit_draft")))) {
    await open(`${before.id}/orders`);
  } else if (action !== "create") {
    await refresh(turn);
    if (entered && state.edit && code === "changed_by_someone_else") {
      // The change may be their own: saved by an earlier attempt whose answer got lost.
      state.edit = { ...state.edit, ...entered };
      const lost = isChanged();
      state.edit = asForm(state.order);
      if (!lost) return done("edit", { number: state.order.number });
      state.entered = entered;
    }
    render();
  }
  const told = code === "request_key_used" || code === "already_sent" ? [] : failure(action);
  tell(code, [...told, ...reason(code, action, before)]);
}

/** Why, in words. */
function reason(code, action, before = currentCompany()) {
  if (code === "not_allowed") {
    const needed = {
      edit: `orders.edit_${state.order?.status}`,
      send: "orders.send",
      create: "orders.edit_draft",
      refund: "orders.refund",
      member: "members.manage",
      see: "members.read",
    }[action];
    // [before] is what this page knew when the person pressed the button.
    const key = before?.permissions.includes(needed) ? "withdrawn" : "code.not_allowed";
    const said = { key, values: { permission: { key: `permission.${needed}` }, company: before?.name } };
    return action === "edit" ? [said, { key: "stored" }] : [said];
  }
  if (code === "changed_by_someone_else" && action === "member") return [{ key: "member_changed" }];
  if (code === "not_found" && action === "member") return [{ key: "member_gone" }];
  if (code === "changed_by_someone_else" && action === "edit") return [{ key: `code.${code}` }, { key: "entered_below" }];
  return [known(`code.${code}`) ? { key: `code.${code}` } : { key: "code.other", values: { code } }];
}

async function readMe() {
  const answer = await call("GET", "/api/me");
  if (answer.ok) {
    state.me = answer.data;
    return true;
  }
  if (answer.status === 401) endSession([{ key: "code.not_signed_in" }]);
  else tell(answer.code, reason(answer.code, "see"));
  return false;
}

/** Reads the open page again: the list, and the order if one is open. */
async function refresh(turn, changed = null) {
  if (turn !== state.turn) return null;
  const { company, section, item } = state.route;
  const root = `/api/companies/${company}`;
  const [list, order] = await Promise.all([
    call("GET", `${root}/${section}`),
    section === "orders" && UUID.test(item ?? "") ? call("GET", `${root}/orders/${item}`) : null,
  ]);
  if (turn !== state.turn) return null;
  if (list.ok) state[section] = list.data;
  if (order?.ok) state.order = order.data;
  else if (changed) state.order = { ...state.order, ...changed };
  if (state.order) state.edit = asForm(state.order);
  state.entered = null;
  state.drafts.clear();
  render();
  return [list, order].find((answer) => answer && !answer.ok) ?? null;
}

// --- Session --------------------------------------------------------------------------------------------------------------

async function signInWithForm() {
  const wrong = Object.keys(state.signIn).filter((name) => !state.signIn[name].trim());
  if (wrong.length > 0) return mark("signIn", wrong);
  await signIn(state.signIn);
}

async function signIn({ email, password }) {
  const answer = await call("POST", "/api/session", { email, password });
  if (answer.code === "invalid_input") return mark("signIn", answer.fields);
  if (!answer.ok) return tell(answer.code, reason(answer.code, "see"));
  if (!(await readMe())) return;
  state.signIn = { email: "", password: "" };
  state.focus = "title";
  await show();
}

async function signOut() {
  const answer = await call("DELETE", "/api/session");
  if (!answer.ok && answer.status !== 401) return tell(answer.code, [...reason(answer.code, "see"), { key: "unsure.other" }]);
  refundKeys.clear();
  endSession();
}

function endSession(parts = null) {
  Object.assign(state, emptyPage(), { me: null, route: {}, errors: {}, turn: state.turn + 1, focus: "title" });
  history.replaceState(null, "", location.pathname);
  render();
  if (parts) tell("not_signed_in", parts);
}

function currentCompany() {
  return state.me?.companies.find((company) => company.id === state.route.company);
}

function may(permission) {
  return currentCompany()?.permissions.includes(permission) ?? false;
}

async function checkAgain() {
  if (await readMe()) await show();
}

// --- Moving between pages ---------------------------------------------------------------------------------------------------
// The address after # says what is open: company/orders, company/orders/id, company/orders/new or company/members.

function readRoute() {
  const [company, section, item] = location.hash.slice(2).split("/");
  if (section === "members") return { company, section };
  return { company, section: "orders", item: item === "new" || UUID.test(item ?? "") ? item : undefined };
}

/** A step of the person. The browser's back button leads back from it. */
function go(path) {
  if (location.hash === `#/${path}`) return;
  history.pushState(null, "", `#/${path}`);
  arrive();
}

function arrive() {
  tell(null);
  show();
}

/** A step of the page itself. It leaves no entry in the history and keeps the message. */
async function open(path) {
  history.replaceState(null, "", `#/${path}`);
  await show();
}

/** The company is no longer theirs: say so, and go to one that is. */
async function leaveCompany(company, told) {
  const [other] = state.me.companies;
  state.focus = "title";
  await open(other ? `${other.id}/orders` : "");
  if (!state.me) return;
  tell("not_found", [
    ...told,
    company.name ? { key: "company_lost", values: { company: company.name } } : { key: "company_unknown" },
    ...(other ? [{ key: "now_showing", values: { company: other.name } }] : []),
  ]);
}

/** Opens what the address says. */
async function show() {
  const turn = ++state.turn;
  const last = state.route;
  state.route = readRoute();
  const { company, section, item } = state.route;
  Object.assign(state, emptyForms(), { order: null, edit: null, entered: null, errors: {} });
  state.drafts.clear();
  if (last.company !== company) Object.assign(state, { orders: null, members: null });
  if (!state.me) return render();
  if (!currentCompany()) {
    if (company && UUID.test(company)) return leaveCompany({ name: "" }, []);
    if (state.me.companies.length > 0) return open(`${state.me.companies[0].id}/orders`);
    return render();
  }
  if (item === "new" && !may("orders.edit_draft")) return open(`${company}/orders`);
  if (item && last.item !== item) state.focus = "detail-title";
  const { focus } = state;
  state.loading = true;
  render();
  state.focus = focus; // Its element may only exist once the answer is there.
  if (last.company && (last.company !== company || last.section !== section)) {
    const before = currentCompany();
    const known = await readMe();
    if (turn !== state.turn) return;
    state.loading = known;
    if (!known) return render();
    if (!currentCompany()) return leaveCompany(before, []);
  }
  const failed = await refresh(turn);
  if (turn !== state.turn) return;
  state.loading = false;
  if (failed) await refused(failed, "see", turn);
}

// --- Messages ----------------------------------------------------------------------------------------------------------------

/** [code] is the code of the server, or "saved". [parts] are sentences: a key each, with values. */
function tell(code, parts = [], kind = "bad") {
  state.message = code ? { code, parts, kind } : null;
  renderMessage();
}

function done(action, values) {
  tell("saved", [{ key: `done.${action}`, values }], "good");
}

/** Empties the text but keeps the box until the answer is there, so that it does not flicker. */
function clearMessage() {
  state.message = null;
  const place = document.getElementById("message");
  place.replaceChildren();
  place.dataset.code = "";
}

function renderMessage() {
  const { message } = state;
  const place = document.getElementById("message");
  const nodes = message ? message.parts.flatMap(({ key, values }, index) => [index > 0 ? " " : "", ...say(key, values)]) : [];
  const box = h("p", {}, nodes);
  if (place.textContent !== box.textContent) place.replaceChildren(...box.childNodes);
  place.dataset.code = message?.code ?? "";
  document.getElementById("notice").className = `notice ${message?.kind ?? "empty"}`;
  if (message) document.activeElement?.scrollIntoView({ block: "nearest" }); // Not behind the message.
}

// --- Start ---------------------------------------------------------------------------------------------------------------------

function firstLanguage() {
  try {
    const chosen = localStorage.getItem("language");
    if (Object.hasOwn(TEXTS, chosen ?? "")) return chosen;
  } catch {
    // See languageButton().
  }
  return (navigator.languages?.[0] ?? navigator.language ?? "").toLowerCase().startsWith("ar") ? "ar" : "en";
}

async function start() {
  state.language = firstLanguage();
  document.getElementById("dismiss").addEventListener("click", () => tell(null));
  window.addEventListener("hashchange", arrive);
  const [me, demo] = await Promise.all([call("GET", "/api/me"), call("GET", "/api/demo")]);
  if (demo.ok) state.demo = demo.data.people;
  if (me.ok) {
    state.me = me.data;
    return show();
  }
  render();
  if (me.status !== 401) tell(me.code, [...reason(me.code, "see"), { key: "unsure.other" }]);
}

start();
