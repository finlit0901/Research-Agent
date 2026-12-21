"use strict";

const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => [...root.querySelectorAll(s)];
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
const number = (value) =>
  value == null ? "—" : Number(value).toLocaleString("ko-KR", { maximumFractionDigits: 0 });
const amountInEok = (value) =>
  value == null ? "—" : Number(value).toLocaleString("ko-KR", { maximumFractionDigits: 8 });
const date = (value) => String(value || "").replaceAll("-", ".");
const monthLabel = (value) => `${value.slice(0, 4)}년 ${Number(value.slice(5))}월`;
const roleLabel = (role) =>
  ({ CURRENT: "이번 달", SUPPLEMENT: "이전 자료 보완", PRIOR: "과거 참고", INDUSTRY: "산업 참고" })[role] || "참고";
const metricLabel = {
  revenue: "매출액",
  operating_profit: "영업이익",
  net_profit: "순이익",
};
const scopeLabel = {
  consolidated: "연결",
  separate: "별도",
  unknown: "범위 미확인",
};
const detailTabs = [
  ["insights", "투자 논점"],
  ["brokers", "증권사 비교"],
  ["forecasts", "실적 추정"],
  ["sources", "참고 리포트"],
];
const validTab = (value) => (detailTabs.some(([key]) => key === value) ? value : "insights");
const icons = {
  print: '<path d="M6 8V3h12v5M6 17H3V8h18v9h-3M6 14h12v7H6zM17 11h1"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/>',
  refresh: '<path d="M20 7v5h-5M4 17v-5h5"/><path d="M6 7a7 7 0 0 1 12-1l2 3M4 15l2 3a7 7 0 0 0 12-1"/>',
  download: '<path d="M12 3v12m-4-4 4 4 4-4M5 17v4h14v-4"/>',
  file: '<path d="M14 2H5v20h14V7zM14 2v6h5M8 13h8M8 17h6"/>',
  compare: '<path d="M4 6h16M4 12h16M4 18h16M8 3v6M16 9v6M10 15v6"/>',
  link: '<path d="m10 13 4-4M8 15l-2 2a4 4 0 0 1-5-5l5-5a4 4 0 0 1 5 0m2 2 2-2a4 4 0 0 1 5 5l-5 5a4 4 0 0 1-5 0" transform="translate(1 0)"/>',
  risk: '<path d="m12 3 10 18H2zM12 9v5M12 17v.1"/>',
  trend: '<path d="m3 17 6-6 4 4 8-10M15 5h6v6"/>',
  star: '<path d="m12 2.8 2.9 6.1 6.7.9-4.8 4.7 1.1 6.6-5.9-3.2-5.9 3.2 1.1-6.6-4.8-4.7 6.7-.9z"/>',
  copy: '<rect x="8" y="8" width="12" height="13" rx="2"/><path d="M16 8V3H3v13h5"/>',
};
const icon = (name) =>
  `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">${icons[name] || icons.file}</svg>`;
const safeLink = (value) => (/^(https?:\/\/|\/api\/)/.test(value || "") ? esc(value) : "#");
const pdfLink = (url, label = "원문", extra = "") =>
  safeLink(url) !== "#"
    ? `<a class="pdf-link" href="${safeLink(url)}" target="_blank" rel="noopener noreferrer" ${extra}>${icon("file")}${esc(label)}</a>`
    : '<span class="small-note">원문 없음</span>';
const favoritesKey = "research-desk.favorites.v1";
function loadFavorites() {
  try {
    const codes = JSON.parse(localStorage.getItem(favoritesKey) || "[]");
    return new Set(codes.filter((code) => /^[A-Za-z0-9]{6}$/.test(code)));
  } catch {
    return new Set();
  }
}
const state = {
  favorites: loadFavorites(),
  workspace: null,
  detail: null,
  month: "",
  code: "",
  view: "research",
  tab: "insights",
  coverage: "all",
  page: 1,
  companySeq: 0,
  librarySeq: 0,
  workspaceSeq: 0,
};
let toastTimer;

async function api(path, options = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 45000);
  try {
    return await requestJSON(path, { ...options, signal: controller.signal });
  } catch (error) {
    if (error.name === "AbortError") throw new Error("응답이 지연되고 있습니다. 잠시 후 다시 시도해 주세요.");
    if (error.name === "TypeError")
      throw new Error("서버에 연결할 수 없습니다. 네트워크 연결을 확인해 주세요.");
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}
async function requestJSON(path, options) {
  const response = await fetch(path, {
    ...options,
    headers: { Accept: "application/json", ...options.headers },
  });
  if (!response.ok) {
    let message =
      response.status === 429
        ? "요청이 잠시 몰렸습니다. 잠시 후 다시 시도해 주세요."
        : "자료를 불러오지 못했습니다. 잠시 후 다시 시도하세요.";
    try {
      const body = await response.json();
      if (typeof body.detail === "string") message = body.detail;
    } catch {}
    throw new Error(message);
  }
  return response.json();
}
function toast(message) {
  $("#toast").textContent = message;
  $("#toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("#toast").hidden = true), 3200);
}
function errorHTML(message, retry = "workspace") {
  return `<div class="error" role="alert"><p>${esc(message)}</p><button class="button" data-retry="${retry}">다시 불러오기</button></div>`;
}

function reveal(element, focus = false) {
  if (!element) return;
  if (focus) element.focus({ preventScroll: true });
  element.scrollIntoView?.({ block: "start", behavior: "instant" });
}

function prepareTables(root) {
  $$(".data-wrap", root).forEach((wrap) => {
    const table = $("table", wrap);
    if (table && !table.querySelector("[colspan]")) {
      const labels = $$("thead th", table).map((th) => th.textContent);
      for (const row of $$("tbody tr", table)) {
        [...row.cells].forEach((cell, i) => (cell.dataset.label = labels[i] || ""));
      }
      wrap.classList.add("responsive-table");
      if (table.matches(".report-list")) wrap.classList.add("report-rows");
      return;
    }
    wrap.tabIndex = 0;
    wrap.setAttribute("role", "region");
    wrap.setAttribute("aria-label", "자료 비교표, 좌우 방향키로 이동");
    if (!wrap.previousElementSibling?.classList.contains("table-scroll-hint")) {
      wrap.insertAdjacentHTML(
        "beforebegin",
        '<p class="table-scroll-hint">↔ 좌우로 이동하면 나머지 항목을 볼 수 있습니다.</p>',
      );
    }
  });
}

function openDialog(title, html) {
  $("#source-title").textContent = title;
  $("#source-content").innerHTML = html;
  const dialog = $("#source-dialog");
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
}

// Escape source text before inserting matched ranges in the library or search results.
const queryTerms = (query) => [...new Set(query.toLowerCase().split(/\s+/).filter(Boolean))];
const regexEscape = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
function matches(text, query) {
  const terms = queryTerms(query).sort((a, b) => b.length - a.length);
  if (!terms.length) return [];
  return [...text.matchAll(new RegExp(terms.map(regexEscape).join("|"), "gi"))].map((m) => ({
    start: m.index,
    end: m.index + m[0].length,
  }));
}

function highlight(text, query) {
  let end = 0,
    html = "";
  for (const hit of matches(text, query)) {
    html += esc(text.slice(end, hit.start)) + `<mark>${esc(text.slice(hit.start, hit.end))}</mark>`;
    end = hit.end;
  }
  return html + esc(text.slice(end));
}
