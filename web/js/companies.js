"use strict";

function setCompanyPicker(open, focus = false) {
  $(".sidebar").classList.toggle("picker-open", open);
  $("#company-picker-toggle").setAttribute("aria-expanded", String(open));
  $("#company-picker-label").innerHTML = open
    ? '목록 닫기 <span aria-hidden="true">⌃</span>'
    : '기업 변경 <span aria-hidden="true">⌄</span>';
  if (focus) {
    reveal($(".sidebar"));
    $("#company-search").focus({ preventScroll: true });
  }
}

async function loadWorkspace(month, preferredCode, refresh = false, tab = state.tab) {
  const seq = ++state.workspaceSeq;
  state.detail = null;
  ++state.companySeq;
  ++state.librarySeq;
  $("#main").innerHTML = '<div class="loading main-loading">저장된 리서치를 불러오는 중입니다.</div>';
  try {
    const data = await api(
      `/api/workspace?${new URLSearchParams({ ...(month && { month }), ...(refresh && { refresh: "true" }) })}`,
    );
    if (seq !== state.workspaceSeq) return;
    state.workspace = data;
    state.month = data.month;
    state.detail = null;
    $("#month").innerHTML = [...new Set([data.month, ...data.months])]
      .sort()
      .reverse()
      .map((m) => `<option value="${esc(m)}">${monthLabel(m)}</option>`)
      .join("");
    $("#month").value = data.month;
    $("#coverage-note").textContent = `종합 분석 ${data.stats.analyses} / ${data.stats.companies}개 기업`;
    $("#coverage-note").title = data.ranking_as_of
      ? `목록 앞의 번호는 ${date(data.ranking_as_of.slice(0, 10))} 조회 기준 보통주 시가총액 순위입니다.`
      : "";
    $("#saved-state").textContent = data.stats.latest_publication
      ? `수집 자료의 최근 발행일  ${date(data.stats.latest_publication)}`
      : data.stats.reports
        ? `수집한 리포트 ${number(data.stats.reports)}건`
        : "이번 달에 수집한 자료가 없습니다.";
    $("#library-date").textContent = data.stats.latest_publication
      ? `최근 발행  ${date(data.stats.latest_publication)}`
      : "";
    const previousSector = $("#sector").value;
    $("#sector").innerHTML =
      '<option value="">전체 업종</option>' +
      [...new Set(data.companies.map((c) => c.sector || "미분류"))]
        .sort((a, b) => a.localeCompare(b, "ko"))
        .map((s) => `<option>${esc(s)}</option>`)
        .join("");
    if ([...$("#sector").options].some((option) => option.value === previousSector))
      $("#sector").value = previousSector;
    if (state.coverage === "top10" && !data.companies.some((c) => c.rank)) state.coverage = "all";
    const preferred = data.companies.find((c) => c.code === preferredCode);
    state.code = preferred?.code || data.companies.find((c) => c.ready)?.code || data.companies[0]?.code || "";
    renderCompanies();
    $(".company-item.active")?.scrollIntoView?.({ block: "nearest" });
    if (preferredCode && !preferred && state.code && state.view === "research") {
      toast(
        `선택한 월에 해당 기업 자료가 없어 ${data.companies.find((c) => c.code === state.code).name} 자료를 표시합니다.`,
      );
    }
    route(true);
    let loaded = true;
    if (state.code && state.view === "research") loaded = await loadCompany(state.code, false, tab);
    else
      $("#main").innerHTML =
        '<div class="empty"><strong>이달의 기업 자료가 없습니다.</strong>다른 월을 선택해 주세요.</div>';
    if (seq !== state.workspaceSeq) return false;
    if (state.view === "library") loaded = await loadLibrary();
    return loaded;
  } catch (e) {
    if (seq === state.workspaceSeq) {
      $("#main").innerHTML = errorHTML(e.message);
      $("#company-list").innerHTML = '<div class="empty">목록을 불러오지 못했습니다.</div>';
      if (state.view === "library") $("#library-results").innerHTML = errorHTML(e.message);
    }
    return false;
  }
}

function companyRow(c) {
  const count = c.current_reports ?? c.reports ?? 0;
  const selected = c.code === state.code;
  const rank = c.rank ? `<span class="market-rank" title="시가총액 ${c.rank}위">${c.rank}</span>` : "";
  const favorite = state.favorites.has(c.code)
    ? '<span class="saved-star" aria-label="관심 기업">★</span>'
    : "";
  const sectorTitle =
    (c.sector_source || "업종 미확인") +
    (c.sector_checked_at ? ` · ${date(c.sector_checked_at.slice(0, 10))} 확인` : "");
  const status = count ? `당월 ${count}건` : '<span class="sr-only">당월 0건 · </span>이전 자료';
  return `<button class="company-item ${selected ? "active" : ""}" data-company="${esc(c.code)}" ${selected ? 'aria-current="true"' : ""}>
    <span class="name-row"><strong>${rank}${esc(c.name)}${favorite}</strong>
      <span class="doc-count ${count ? "current" : ""}">${status}</span></span>
    <span class="meta-row"><span>${esc(c.code)}</span>
      <span class="company-sector" title="${esc(sectorTitle)}">${esc(c.sector || "미분류")}</span>
      ${c.ready ? "" : '<span class="pending-label">원문만</span>'}</span>
  </button>`;
}

function renderCompanies() {
  if (!state.workspace) return;
  const normalize = (value) => value.replace(/\s+/g, "").toLocaleLowerCase();
  const query = normalize($("#company-search").value);
  const sector = $("#sector").value;
  const ready = $("#ready-only").checked;
  const items = state.workspace.companies.filter(
    (c) =>
      (!sector || (c.sector || "미분류") === sector) &&
      (state.coverage !== "top10" || (c.rank > 0 && c.rank <= 10)) &&
      (state.coverage !== "saved" || state.favorites.has(c.code)) &&
      (!ready || c.ready) &&
      normalize(`${c.name} ${c.code}`).includes(query),
  );
  const sort = $("#company-sort").value;
  if (sort === "reports")
    items.sort((a, b) => (b.current_reports ?? b.reports) - (a.current_reports ?? a.reports));
  if (sort === "name") items.sort((a, b) => a.name.localeCompare(b.name, "ko"));
  const total = state.workspace.companies.length;
  $("#list-count").textContent = items.length === total ? `${total}개` : `${items.length} / ${total}개`;
  $("#clear-company-search").hidden = !$("#company-search").value;
  $("#reset-company-filters").hidden = !(
    query ||
    sector ||
    ready ||
    state.coverage !== "all" ||
    sort !== "default"
  );
  const current = state.workspace.companies.find((c) => c.code === state.code);
  $("#selected-company-name").textContent = current?.name || "기업 선택";
  $$("[data-coverage]").forEach((el) =>
    el.setAttribute("aria-pressed", String(el.dataset.coverage === state.coverage)),
  );
  $("[data-coverage=top10]").title = state.workspace.ranking_as_of
    ? `${date(state.workspace.ranking_as_of.slice(0, 10))} 조회 기준 보통주 순위`
    : "시가총액 순위 자료 없음";
  const ranked = state.workspace.companies.some((c) => c.rank);
  $("[data-coverage=top10]").disabled = !ranked;
  const savedCount = state.workspace.companies.filter((c) => state.favorites?.has(c.code)).length;
  $("[data-coverage=saved]").textContent = savedCount ? `관심 ${savedCount}` : "관심";
  $("#company-list").innerHTML = items.length
    ? items.map(companyRow).join("")
    : state.coverage === "saved" && !savedCount
      ? '<div class="empty search-empty"><strong>관심 기업이 없습니다.</strong><p>기업명 옆 별표를 누르면 이 브라우저에 저장됩니다.</p><button class="button" data-reset-companies>전체 기업 보기</button></div>'
      : '<div class="empty search-empty"><strong>검색 결과가 없습니다.</strong><p>기업명·종목코드를 확인하거나<br>검색 조건을 초기화해 주세요.</p><button class="button" data-reset-companies>검색 조건 초기화</button></div>';
  const selected = $(".company-item.active") || $(".company-item");
  $$(".company-item").forEach((el) => (el.tabIndex = el === selected ? 0 : -1));
}

async function loadCompany(code, push = true, tab = "insights") {
  const seq = ++state.companySeq;
  state.code = code;
  state.detail = null;
  state.tab = validTab(tab);
  setCompanyPicker(false);
  renderCompanies();
  if (push) route();
  $("#main").innerHTML = '<div class="loading main-loading">기업 리서치를 불러오는 중입니다.</div>';
  $("#main").setAttribute("aria-busy", "true");
  if (push) reveal($("#main"), true);
  try {
    const data = await api(`/api/companies/${encodeURIComponent(code)}?month=${state.month}`);
    if (seq !== state.companySeq) return;
    state.detail = data;
    renderDetail();
    $("#page-status").textContent = `${data.company} · ${monthLabel(data.month)} 리서치를 불러왔습니다.`;
    if (push && state.view === "research") $("#main h1").focus({ preventScroll: true });
    return true;
  } catch (e) {
    if (seq === state.companySeq) $("#main").innerHTML = errorHTML(e.message, "company");
    return false;
  } finally {
    if (seq === state.companySeq) $("#main").removeAttribute("aria-busy");
  }
}
