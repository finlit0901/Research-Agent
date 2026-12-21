"use strict";

function route(replace = false) {
  const params = new URLSearchParams({ month: state.month, view: state.view });
  if (state.code) params.set("company", state.code);
  if (state.tab !== "insights") params.set("tab", state.tab);
  history[replace ? "replaceState" : "pushState"]({}, "", `/?${params}`);
}

function selectTab(key, focus = false) {
  if (!state.detail) return;
  const next = validTab(key),
    changed = next !== state.tab;
  state.tab = next;
  renderTab();
  if (changed) route();
  const button = $(`.detail-tabs [data-tab="${next}"]`);
  if (focus) button.focus({ preventScroll: true });
  // Align the selected section below the fixed header.
  reveal($(".detail-navigation"));
  button.scrollIntoView?.({ block: "nearest", inline: "nearest", behavior: "instant" });
}

function setView(view, push = true, sourceCompany = null) {
  state.view = view;
  $("#research-view").hidden = view !== "research";
  $("#library-view").hidden = view !== "library";
  $("#vector-view").hidden = view !== "vector";
  $("#month").hidden = view === "vector";
  $(".edition").textContent = view === "vector" ? "전체 기간" : "조회 월";
  $$("[data-view]").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
    if (b.dataset.view === view) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
  $(".skip").href = view === "vector" ? "#vector-view" : view === "library" ? "#library-view" : "#main";
  if (view === "vector") {
    document.title = "원문 검색 | 리서치 데스크";
    VectorBrowser.show(false, sourceCompany);
  } else if (view === "library") {
    document.title = "리포트 보관함 | 리서치 데스크";
    loadLibrary();
  } else if (state.detail) {
    document.title = `${state.detail.company} · ${monthLabel(state.month)} | 리서치 데스크`;
  }
  if (push) {
    if (view === "research" && !state.detail && state.code) loadCompany(state.code, false, state.tab);
    route();
    reveal(
      $(view === "vector" ? "#vector-view" : view === "library" ? "#library-view" : "#research-view"),
      true,
    );
  }
}

document.addEventListener("click", async (event) => {
  const menu = $(".export-menu[open]");
  if (menu && (!menu.contains(event.target) || event.target.closest("a, button"))) menu.open = false;
  const el = event.target.closest("button, a");
  if (!el) return;
  if (el.hasAttribute("data-print")) {
    window.print();
    return;
  }
  if (el.dataset.priceMode) {
    const mode = el.dataset.priceMode;
    $$("[data-price-mode]").forEach((button) => {
      button.setAttribute("aria-pressed", String(button === el));
    });
    const chart = $(".target-bars");
    chart.classList.toggle("relative", mode === "offset");
    chart.innerHTML = priceChart(state.detail, mode);
    return;
  }
  if (el.classList.contains("favorite-toggle")) {
    const code = state.code;
    if (state.favorites.has(code)) state.favorites.delete(code);
    else state.favorites.add(code);
    const active = state.favorites.has(code);
    el.setAttribute("aria-pressed", String(active));
    el.title = active ? "관심 기업 해제" : "관심 기업 저장";
    try {
      localStorage.setItem(favoritesKey, JSON.stringify([...state.favorites]));
      toast(active ? "이 브라우저의 관심 기업에 저장했습니다." : "관심 기업에서 해제했습니다.");
    } catch {
      toast("브라우저 저장이 차단되어 현재 화면에서만 적용됩니다.");
    }
    renderCompanies();
    return;
  }
  if (el.matches(".expand-summary")) {
    const expanded = el.getAttribute("aria-expanded") !== "true";
    el.setAttribute("aria-expanded", String(expanded));
    el.textContent = expanded ? "분석 접기 −" : "분석 펼치기 ＋";
    el.closest(".thesis").classList.toggle("expanded", expanded);
    return;
  }
  if (el.id === "company-picker-toggle") {
    setCompanyPicker(el.getAttribute("aria-expanded") !== "true", el.getAttribute("aria-expanded") !== "true");
    return;
  }
  if (el.dataset.searchCompany) {
    setView("vector", true, el.dataset.searchCompany);
    return;
  }
  if (el.dataset.researchCompany) {
    if (!state.workspace?.companies.some((c) => c.code === el.dataset.researchCompany)) {
      toast("선택한 달에는 이 기업의 리서치가 없습니다.");
      return;
    }
    setView("research", false);
    if (!$$(".company-item").some((item) => item.dataset.company === el.dataset.researchCompany)) {
      $("#company-search").value = $("#sector").value = "";
      $("#ready-only").checked = false;
      state.coverage = "all";
    }
    await loadCompany(el.dataset.researchCompany);
    $(".company-item.active")?.scrollIntoView?.({ block: "nearest" });
    return;
  }
  if (el.dataset.company) {
    await loadCompany(el.dataset.company);
    return;
  }
  if (el.dataset.view) {
    setView(el.dataset.view);
    return;
  }
  if (el.dataset.tab) {
    selectTab(el.dataset.tab, true);
    if (el.dataset.highlight) {
      const row = $$("[data-broker-name]").find((item) => item.dataset.brokerName === el.dataset.highlight);
      if (row) {
        row.classList.add("selected-broker");
        row.tabIndex = -1;
        row.focus({ preventScroll: true });
        row.scrollIntoView?.({ block: "center", behavior: "instant" });
      }
    }
    return;
  }
  if (el.hasAttribute("data-find-company")) {
    setCompanyPicker(true, true);
    return;
  }
  if (el.hasAttribute("data-expand-insights")) {
    const open = el.getAttribute("aria-expanded") !== "true";
    $$(".insight-grid details").forEach((item) => (item.open = open));
    updateExpandButton();
    return;
  }
  if (el.dataset.coverage) {
    state.coverage = el.dataset.coverage;
    renderCompanies();
    return;
  }
  if (el.id === "clear-company-search" || el.hasAttribute("data-reset-companies")) {
    $("#company-search").value = "";
    if (el.hasAttribute("data-reset-companies")) {
      $("#sector").value = "";
      $("#company-sort").value = "default";
      $("#ready-only").checked = false;
      state.coverage = "all";
    }
    renderCompanies();
    $("#company-search").focus();
    return;
  }
  if (el.id === "reset-library" || el.hasAttribute("data-reset-library")) {
    clearTimeout(searchTimer);
    $("#report-search").value = "";
    $("#category").value = "all";
    $("#broker").value = "";
    state.page = 1;
    loadLibrary();
    $("#report-search").focus();
    return;
  }
  if (el.dataset.sources != null) {
    openSources(Number(el.dataset.sources));
    return;
  }
  if (el.hasAttribute("data-zoom-table")) {
    const zoom = el.getAttribute("aria-pressed") !== "true";
    el.setAttribute("aria-pressed", String(zoom));
    el.textContent = zoom ? "화면에 맞추기" : "표 확대";
    const region = $("#financial-sheet");
    region.classList.toggle("zoom", zoom);
    if (zoom)
      region.scrollLeft = Math.max(
        0,
        region.scrollWidth * Number(region.dataset.focus) - region.clientWidth / 2,
      );
    return;
  }
  if (el.dataset.financial != null) {
    const f = state.detail.forecasts[Number(el.dataset.financial)];
    if (!f) return;
    const query = new URLSearchParams({
      month: state.month,
      report_id: f.report_id,
      metric: f.metric,
      period: f.fiscal_period,
      scope: f.accounting_scope,
      page: f.page,
    });
    const { table_bbox: table, bbox: box } = f.source_check;
    const focus =
      box && table && table[2] > table[0] ? ((box[0] + box[2]) / 2 - table[0]) / (table[2] - table[0]) : 0.5;
    const sourceAmount = el.dataset.sourceAmount;
    const units = `<div class="source-amounts">${sourceAmount ? `<div>원본 표 <strong>${esc(sourceAmount)}</strong></div><span aria-hidden="true">→</span>` : ""}<div>억원 환산 <strong>${amountInEok(f.value)} 억원</strong></div></div>`;
    openDialog(
      "증권사 원본 표",
      `<article class="source-card"><h3>${esc(f.broker)} · ${esc(f.fiscal_period)} ${esc(metricLabel[f.metric])}</h3>${units}<p>${date(f.published)} · ${f.page}쪽</p><button class="text-button zoom-control" aria-pressed="false" data-zoom-table aria-controls="financial-sheet">표 확대</button><div id="financial-sheet" tabindex="0" aria-label="재무 표" data-focus="${focus}"><img class="financial-source" alt="원본 PDF의 기간 헤더와 재무 수치 행" src="/api/companies/${state.code}/financial-source?${esc(query.toString())}"></div>${pdfLink(f.url, "PDF 전체 페이지 확인")}</article>`,
    );
    return;
  }
  if (el.dataset.paragraph != null) {
    const i = Number(el.dataset.paragraph),
      p = state.detail.paragraphs[i];
    openDialog(
      state.detail.lead_label || "종합 의견",
      `<article class="full-text"><h3>${esc(p.heading)}</h3><p>${summaryText(p.text)}</p></article><div class="source-divider">이 의견의 원문 근거</div>${sourceCards(p)}`,
    );
    return;
  }
  if (el.hasAttribute("data-close-dialog")) {
    $("#source-dialog").close();
    return;
  }
  if (el.hasAttribute("data-method")) {
    const d = state.detail,
      current = d.reports.filter((r) => r.role === "CURRENT"),
      supplement = d.reports.filter((r) => r.role === "SUPPLEMENT"),
      prior = d.reports.filter((r) => r.role === "PRIOR"),
      industry = d.reports.filter((r) => r.role === "INDUSTRY");
    openDialog(
      "자료 범위",
      `<article class="full-text"><h3>${monthLabel(d.month)} · ${esc(d.company)}</h3><p>이번 달 리포트 ${current.length}건<br>이전 자료 보완 ${supplement.length}건<br>추가 과거 참고 ${prior.length}건${industry.length ? `<br>업황 분석에 인용한 산업 리포트 ${industry.length}건` : ""}</p><p class="scope-note">대상 월에 수집한 기업 리포트를 종합합니다. ${d.daily ? "일일 갱신에는 당일 자료와 직전 1년 내 과거 자료 최대 5건을 반영합니다." : "자료가 부족하면 같은 기업의 과거 자료로 보완합니다."} 확보 가능한 원문이 부족하면 5건에 미달할 수 있습니다. 당월 자료가 없는 기업은 최근 보완 자료로 목표주가 평균을 산출하고 실제 발행 기간을 표시합니다.</p><p class="scope-note">현재 자료 기준일: ${date(d.through)}<br>원문 발행일은 네이버 리서치에 등록된 날짜입니다.</p></article>`,
    );
    return;
  }
  if (el.dataset.page) {
    state.page = Number(el.dataset.page);
    loadLibrary();
    reveal($("#library-view"), true);
    return;
  }
  if (el.dataset.retry) {
    if (el.dataset.retry === "library") loadLibrary();
    else if (el.dataset.retry === "company") loadCompany(state.code, false, state.tab);
    else loadWorkspace(state.month, state.code, true);
    return;
  }
  if (el.id === "refresh") {
    if (state.view === "vector") {
      await VectorBrowser.show(true);
      return;
    }
    el.disabled = true;
    el.setAttribute("aria-busy", "true");
    const ok = await loadWorkspace(state.month, state.code, true);
    el.disabled = false;
    el.removeAttribute("aria-busy");
    if (ok) toast("저장된 자료를 다시 불러왔습니다.");
    return;
  }
  if (el.id === "copy-link") {
    try {
      await navigator.clipboard.writeText(location.href);
      toast("기업 리서치 링크를 복사했습니다.");
    } catch {
      toast("주소창의 링크를 복사해 주세요.");
    }
  }
});

document.addEventListener(
  "toggle",
  (e) => {
    if (e.target.closest?.(".insight-grid")) updateExpandButton();
  },
  true,
);
$("#source-dialog").addEventListener("click", (e) => {
  if (e.target === $("#source-dialog")) $("#source-dialog").close();
});
$("#company-search").addEventListener("input", renderCompanies);
$("#company-sort").addEventListener("change", () => {
  renderCompanies();
  $("#company-list").scrollTop = 0;
});
$("#sector").addEventListener("change", renderCompanies);
$("#ready-only").addEventListener("change", renderCompanies);
$("#month").addEventListener("change", () => {
  state.page = 1;
  loadWorkspace($("#month").value, state.code);
});
document.addEventListener("change", (e) => {
  if (["f-period", "f-metric", "f-scope"].includes(e.target.id)) renderForecasts();
});
let searchTimer;
$("#report-search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.page = 1;
    loadLibrary();
  }, 250);
});
["category", "broker"].forEach((id) =>
  $("#" + id).addEventListener("change", () => {
    state.page = 1;
    loadLibrary();
  }),
);
document.addEventListener("keydown", (e) => {
  if (e.isComposing || e.altKey || e.ctrlKey || e.metaKey || $("#source-dialog").open) return;
  const target = e.target;
  const menu = $(".export-menu[open]");
  if (e.key === "Escape" && menu) {
    menu.open = false;
    $("summary", menu).focus();
    return;
  }
  if (
    e.key === "Escape" &&
    $(".sidebar").classList.contains("picker-open") &&
    window.matchMedia?.("(max-width: 760px)").matches
  ) {
    setCompanyPicker(false);
    $("#company-picker-toggle").focus();
    return;
  }
  const tab = target.closest?.(".detail-tabs [role=tab]");
  if (tab && ["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) {
    e.preventDefault();
    const index = detailTabs.findIndex(([key]) => key === state.tab);
    const next =
      e.key === "Home"
        ? 0
        : e.key === "End"
          ? detailTabs.length - 1
          : (index + (e.key === "ArrowRight" ? 1 : -1) + detailTabs.length) % detailTabs.length;
    selectTab(detailTabs[next][0], true);
    return;
  }
  if (target.id === "company-search") {
    if (e.key === "Enter" && $(".company-item")) {
      e.preventDefault();
      loadCompany($(".company-item").dataset.company);
    } else if (e.key === "ArrowDown" && $(".company-item")) {
      e.preventDefault();
      $(".company-item").focus();
    } else if (e.key === "Escape") {
      $("#company-search").value = "";
      renderCompanies();
    }
    return;
  }
  if (target.matches?.(".company-item") && ["ArrowUp", "ArrowDown", "Home", "End"].includes(e.key)) {
    e.preventDefault();
    const items = $$(".company-item"),
      index = items.indexOf(target);
    const next =
      e.key === "Home"
        ? 0
        : e.key === "End"
          ? items.length - 1
          : Math.max(0, Math.min(items.length - 1, index + (e.key === "ArrowDown" ? 1 : -1)));
    items.forEach((item, i) => (item.tabIndex = i === next ? 0 : -1));
    items[next].focus();
    return;
  }
  if (
    e.key === "/" &&
    !["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName) &&
    !document.activeElement.isContentEditable &&
    !$("#source-dialog").open
  ) {
    e.preventDefault();
    if (state.view === "research") setCompanyPicker(true, true);
    $(
      state.view === "vector"
        ? "#vector-query"
        : state.view === "research"
          ? "#company-search"
          : "#report-search",
    ).focus();
  }
});
async function initialize() {
  const params = new URLSearchParams(location.search);
  state.tab = validTab(params.get("tab"));
  setView(["library", "vector"].includes(params.get("view")) ? params.get("view") : "research", false);
  if (state.detail && state.month === params.get("month") && state.code === params.get("company")) {
    renderTab();
    if (state.view === "research")
      reveal($(state.tab === "insights" ? "#research-view" : ".detail-navigation"));
    return;
  }
  await loadWorkspace(params.get("month"), params.get("company"));
  if (state.view === "research" && state.tab !== "insights") reveal($(".detail-navigation"));
}
// Restore the reader's disclosure state after the browser print dialog.
let expandedForPrint = [];
window.addEventListener("beforeprint", () => {
  expandedForPrint = $$("#tab-panel .insight-card details:not([open])");
  expandedForPrint.forEach((item) => (item.open = true));
});
window.addEventListener("afterprint", () => {
  expandedForPrint.forEach((item) => (item.open = false));
  expandedForPrint = [];
});
window.addEventListener("popstate", initialize);
$("#refresh").innerHTML = icon("refresh");
$$("#search-icon, .query-icon").forEach((el) => (el.innerHTML = icon("search")));
initialize();
