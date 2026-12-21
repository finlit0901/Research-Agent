"use strict";

function summaryText(text) {
  // Emphasize the existing conclusion without rewriting or dropping any text.
  // A Korean sentence ending avoids splitting decimal values or broker names.
  const end = text.search(/다\.(?=\s|$)/);
  if (end < 0) return esc(text);
  const more = text.slice(end + 2);
  return `<strong class="summary-conclusion">${esc(text.slice(0, end + 2))}</strong>${more ? `<span class="summary-detail">${esc(more)}</span>` : ""}`;
}

function evidenceButton(index, label = "근거 확인") {
  const p = state.detail?.paragraphs[index];
  if (!p?.source_ids.length) return "";
  const count = new Set(p.source_ids.map((s) => state.detail.sources[s]?.report_id)).size;
  return `<button class="text-button sources-button" data-sources="${index}">${icon("link")}${esc(label)} <span>· ${count}건</span></button>`;
}

function priceChart(d, mode = "price") {
  const t = d.targets;
  const rows = (d.consensus_brokers || d.brokers)
    .filter((row) => Number.isFinite(row.target))
    .sort((a, b) => b.target - a.target);
  const relative = mode === "offset" && t.average > 0;
  // Both sides of the zero line use the same scale.
  const extent = Math.max(1, ...rows.map((row) => Math.abs(row.target - t.average)));
  return rows
    .map(({ broker, target }) => {
      const delta = target - t.average;
      const width = relative ? (50 * Math.abs(delta)) / extent : (100 * target) / (t.max || 1);
      const start = relative ? (delta < 0 ? 50 - width : 50) : 0;
      const pct = relative ? ((100 * delta) / t.average).toFixed(1) : "";
      const label = relative ? `${Number(pct) > 0 ? "+" : ""}${pct}%` : number(target);
      return `<button class="target-bar" data-tab="brokers" data-highlight="${esc(broker)}"
        aria-label="${esc(broker)} 목표주가 ${number(target)}원${relative ? " 평균 대비 " + label : ""}, 증권사 비교">
      <span>${esc(broker)}</span>
      <span class="track"><span class="bar ${delta < 0 ? "below" : ""}" style="left:${start}%;width:${width}%"></span></span>
      <span class="value">${label}</span>
    </button>`;
    })
    .join("");
}

function consensusPanel(d) {
  const t = d.targets;
  const base = d.consensus_brokers || d.brokers;
  const single = base.find((row) => row.target != null);
  const comparable = t.count > 1 && t.average > 0;
  const controls = comparable
    ? `<div class="price-controls" role="group" aria-label="목표주가 표시 기준">
    <button data-price-mode="price" aria-pressed="true">금액</button>
    <button data-price-mode="offset" aria-pressed="false">평균 대비</button>
  </div>`
    : "";
  const chart = comparable
    ? `
    <div class="target-bars" aria-live="polite">${priceChart(d)}</div>
    <dl class="consensus-stats">${[
      ["최저", t.min],
      ["중앙값", t.median],
      ["최고", t.max],
    ]
      .map(([label, value]) => `<div><dt>${label}</dt><dd>${number(value)}<small>원</small></dd></div>`)
      .join("")}</dl>`
    : `
    <p class="target-explainer">${single ? "한 곳의 목표주가만 원문에서 확인됐습니다." : "원문에서 확인한 목표주가가 없습니다."}</p>
    <div class="broker-reading">${(single ? [single] : base.slice(0, 3))
      .map(
        (r) => `
      <div><span>${esc(r.broker)} <small>${date(r.published)}</small></span>${pdfLink(r.url, "원문")}</div>`,
      )
      .join("")}</div>`;
  return `<aside class="consensus" aria-label="증권사별 목표주가">
    <div class="card-heading"><h2>${d.analysis_mode === "recent_reports" ? '<span class="sr-only">최근 자료 기준 </span>' : ""}${comparable ? "평균 목표주가" : "목표주가"}</h2>${controls}</div>
    ${
      t.average != null
        ? `<div class="price-summary">
      <div class="target-number">${number(t.average)}<small>원</small></div>
      <span class="target-annotation">${t.count}개사 기준</span></div>`
        : ""
    }
    ${chart}
    <div class="price-footer">
      ${comparable && t.spread_pct != null ? `<span title="최저 목표가 대비 최고 목표가 차이">최고·최저 차이 <b>${number(t.spread)}원</b> (${t.spread_pct.toFixed(1)}%)</span>` : ""}
      <button class="text-button compare-link" data-tab="brokers">의견 비교 →</button>
    </div>
  </aside>`;
}

function reportActions(d) {
  const types = { pdf: "보고서 PDF", appendix_pdf: "재무 부록 PDF", html: "HTML", md: "Markdown" };
  const files = Object.keys(types).filter((type) => d.exports.includes(type));
  const download = (type) =>
    `<a href="/api/companies/${esc(d.code)}/export?month=${esc(d.month)}&amp;format=${type}">${icon("download")}${types[type]}</a>`;
  return `<div class="actions">
    <button class="icon-button" id="copy-link" title="현재 기업 링크 복사" aria-label="현재 기업 링크 복사">${icon("copy")}</button>
    <button class="button company-search-link" data-search-company="${esc(d.code)}" aria-label="${esc(d.company)} 원문 검색">${icon("search")}원문 검색</button>
    ${
      files.length
        ? `<details class="export-menu">
      <summary class="button primary">${icon("download")}내보내기 <span aria-hidden="true">⌄</span></summary>
      <div>${files.map(download).join("")}<button data-print>${icon("print")}현재 화면 인쇄</button></div>
    </details>`
        : `<button class="button primary" data-print>${icon("print")}화면 인쇄</button>`
    }
  </div>`;
}

function renderDetail() {
  const d = state.detail;
  const company = state.workspace.companies.find((c) => c.code === d.code);
  const summaries = ["핵심 요약", "종합 분석"].flatMap((section) =>
    d.paragraphs.filter((p) => p.section === section),
  );
  const brokerCount = (p) =>
    new Set((p?.source_ids || []).map((id) => d.sources[id]?.broker).filter(Boolean)).size;
  const lead =
    d.paragraphs[d.lead_index] || summaries.find((p) => brokerCount(p) > 1) || summaries[0] || d.paragraphs[0];
  const leadLabel =
    d.lead_label || (summaries.includes(lead) && brokerCount(lead) > 1 ? "종합 의견" : "리포트 요약");
  const index = d.paragraphs.indexOf(lead);
  const baseCount = d.reports.filter((r) => ["CURRENT", "SUPPLEMENT"].includes(r.role)).length;
  const recent = d.analysis_mode === "recent_reports";
  const sector = company?.sector && company.sector !== "기타" ? company.sector : "";
  const saved = state.favorites.has(d.code);
  const generated = new Date(d.generated_at || "");
  const savedLabel = !isNaN(generated)
    ? "작성 " + generated.toLocaleDateString("sv-SE", { timeZone: "Asia/Seoul" }).replaceAll("-", ".")
    : "자료 기준 " + date(d.through);
  const u = d.evidence_usage;
  const range = [d.evidence_start, d.evidence_end !== d.evidence_start ? d.evidence_end : ""]
    .filter(Boolean)
    .map(date)
    .join(" – ");
  const summary = lead
    ? `<article class="thesis">
    <div class="eyebrow">${esc(leadLabel)}<span>리포트 ${baseCount}건</span></div>
    <h2>${esc(lead.heading)}</h2>
    <p id="summary-copy">${summaryText(lead.text || "")}</p>
    <div class="thesis-actions">
      <button class="text-button expand-summary" aria-expanded="false" aria-controls="summary-copy">분석 펼치기 ＋</button>
      <button class="text-button read-analysis" data-paragraph="${index}">전체 의견 읽기 →</button>${evidenceButton(index, "원문 근거")}
    </div></article>`
    : `<article class="thesis analysis-empty"><div class="eyebrow">종합 의견</div>
      <h2>${d.status === "PENDING" ? "종합 분석 작성 전입니다" : "종합 의견을 보류했습니다"}</h2>
      <p>${d.status === "PENDING" ? "수집한 증권사 원문을 먼저 확인할 수 있습니다." : "종합 의견을 뒷받침할 근거가 부족합니다."}</p>
      <button class="button" data-tab="sources">참고 리포트 ${d.reports.length}건 보기 →</button></article>`;
  const compactTabs = {
    insights: "투자 논점",
    brokers: "증권사",
    forecasts: "실적",
    sources: "원문",
  };
  const tabs = detailTabs;
  $("#main").innerHTML = `
    <div class="company-header">
      <div><div class="identity">
        <h1 tabindex="-1">${esc(d.company)}</h1><span class="stock-code">${esc(d.code)}</span>
        <button class="favorite-toggle" aria-label="${esc(d.company)} 관심 기업" aria-pressed="${saved}" title="관심 기업 ${saved ? "해제" : "저장"}">${icon("star")}</button>
      </div>
      <div class="company-meta">
        ${sector ? `<span>${esc(sector)}</span><span class="sep">·</span>` : ""}
        <span>${d.brokers.length}개 증권사</span><span class="sep">·</span><span class="written-date">${esc(savedLabel)}</span>
      </div></div>
      ${reportActions(d)}
    </div>
    ${
      recent && baseCount
        ? `<p class="info-strip source-period">${icon("file")}
      <span><strong>당월 신규 0건</strong> · 이전 자료 ${baseCount}건 기준 <span class="period-dates">${esc(range)}</span></span>
      <button data-method>자료 기준</button></p>`
        : ""
    }
    <div class="summary-grid">${summary}${consensusPanel(d)}</div>
    ${
      u?.latest_published
        ? `<div class="data-freshness">
      <span>최근 발행 <strong>${date(u.latest_published)}</strong><span class="freshness-age">분석 자료 기준일 ${date(d.through)}</span></span>
      <button data-tab="sources">리포트 원문 보기 →</button>
    </div>`
        : ""
    }
    <div class="detail-navigation"><div class="section-context"><strong>${esc(d.company)}</strong><button data-find-company>기업 찾기 ${icon("search")}</button></div><nav class="detail-tabs" role="tablist" aria-label="기업 리서치 세부 메뉴">${tabs
      .map(
        ([
          key,
          label,
        ]) => `<button id="tab-${key}" role="tab" aria-label="${label}" aria-controls="tab-panel" aria-selected="${state.tab === key}" tabindex="${state.tab === key ? 0 : -1}" data-tab="${key}" class="${state.tab === key ? "active" : ""}">
        <span class="tab-label">${label}</span><span class="tab-short" aria-hidden="true">${compactTabs[key]}</span>${key === "sources" ? `<span class="tab-count">${d.reports.length}</span>` : ""}</button>`,
      )
      .join("")}</nav></div>
    <div id="tab-panel" role="tabpanel" tabindex="0" aria-labelledby="tab-${state.tab}"></div><footer class="article-footer"><span>RESEARCH DESK <span class="footer-divider">/</span> 증권사 원문 기반 종합 분석</span><span>${monthLabel(d.month)} · <button data-method>자료 범위 및 기준</button></span></footer>`;
  if (state.view === "research") document.title = `${d.company} · ${monthLabel(d.month)} | 리서치 데스크`;
  renderTab();
}

function insightGroup(title, sections, iconName, extra = "") {
  const items = state.detail.paragraphs
    .map((p, i) => ({ ...p, index: i }))
    .filter((p) => sections.includes(p.section));
  if (!items.length) return "";
  return `<section class="insight-card ${extra}"><header>${icon(iconName)}${title}</header>${items.map((p) => `<details><summary>${esc(p.heading)}</summary><div class="insight-body"><p>${esc(p.text)}</p>${evidenceButton(p.index)}</div></details>`).join("")}</section>`;
}

function renderTab() {
  const d = state.detail;
  $$(".detail-tabs button").forEach((el) => {
    const active = el.dataset.tab === state.tab;
    el.classList.toggle("active", active);
    el.setAttribute("aria-selected", String(active));
    el.tabIndex = active ? 0 : -1;
  });
  const panel = $("#tab-panel");
  panel.setAttribute("aria-labelledby", `tab-${state.tab}`);
  if (state.tab === "insights") {
    const groups = [
      insightGroup("공통 투자 논거", ["공통 투자포인트"], "trend"),
      insightGroup("증권사별 차이", ["증권사별 차별화된 의견"], "compare"),
      insightGroup("확인할 변수", ["주요 리스크"], "risk", "wide risk"),
      insightGroup("이전 전망과 달라진 점", ["과거 대비 전망 변화"], "trend", "wide"),
    ].join("");
    panel.innerHTML = `<div class="panel-heading"><h2>${d.analysis_mode === "recent_reports" ? "핵심 투자 논점" : "이번 달의 투자 논점"}</h2><button class="text-button expand-insights" data-expand-insights aria-expanded="false">모두 펼치기 <span aria-hidden="true">+</span></button></div>${groups ? `<div class="insight-grid">${groups}</div>` : '<div class="empty">비교할 수 있는 종합 분석이 없습니다.<br>참고 리포트에서 원문을 확인해 주세요.</div>'}${revisionTable(d)}`;
  } else if (state.tab === "brokers") {
    panel.innerHTML = `<div class="panel-heading"><h2>증권사별 최신 의견</h2><p>증권사별 마지막 발행분 기준</p></div><div class="data-wrap"><table><thead><tr><th>증권사 / 발행일</th><th>투자의견</th><th class="num">목표주가</th><th>리포트</th><th>원문</th></tr></thead><tbody>${d.brokers.map((r) => `<tr data-broker-name="${esc(r.broker)}"><td class="td-broker">${esc(r.broker)}<small>${date(r.published)}${r.role === "SUPPLEMENT" ? " · 이전 자료" : ""}</small></td><td>${r.rating && r.rating !== "없음" ? `<span class="rating">${esc(r.rating)}</span>` : "—"}</td><td class="num">${number(r.target)}${r.target != null ? "원" : ""}</td><td class="report-title">${esc(r.title)}</td><td>${pdfLink(r.url + `#page=${r.target_page || 1}`)}</td></tr>`).join("") || '<tr><td colspan="5">이번 달 자료가 없습니다.</td></tr>'}</tbody></table></div><p class="footnote">${d.targets.count > 1 ? `${d.analysis_mode === "recent_reports" ? "최근 보완 자료" : "이번 달 자료"} 기준 평균 ${number(d.targets.average)}원 · 최저 ${number(d.targets.min)}원 · 최고 ${number(d.targets.max)}원<br>` : ""}평균에는 원문에서 확인한 목표주가만 반영합니다. ‘—’는 목표주가가 없거나 확인되지 않은 경우입니다.</p>${insightGroup("전망이 갈리는 지점", ["증권사별 차별화된 의견"], "compare")}`;
    panel.insertAdjacentHTML("beforeend", valuationTable(d));
  } else if (state.tab === "forecasts") {
    const groups = d.forecast_comparisons || [];
    const periods = [...new Set(groups.map((g) => g.period))].sort();
    const scopes = [...new Set(groups.map((g) => g.scope))];
    const annual = periods.filter((p) => p.includes("FY"));
    const next = `${Number(d.month.slice(0, 4)) + 1}FY`;
    panel.innerHTML = `<div class="panel-heading"><h2>재무 추정치 비교</h2><p>단위 억원</p></div><div class="forecast-filters"><select id="f-period" aria-label="회계기간"><option value="">전체 회계기간</option>${periods.map((p) => `<option>${esc(p)}</option>`).join("")}</select><select id="f-metric" aria-label="재무 지표"><option value="">전체 지표</option>${Object.entries(
      metricLabel,
    )
      .map(([k, v]) => `<option value="${k}">${v}</option>`)
      .join(
        "",
      )}</select><select id="f-scope" aria-label="연결 별도 구분"><option value="">전체 회계범위</option>${scopes.map((scope) => `<option value="${esc(scope)}">${esc(scopeLabel[scope] || scope)}</option>`).join("")}</select><span class="forecast-count" id="forecast-count" role="status"></span></div><div id="forecast-table"></div>`;
    $(".forecast-filters").hidden = !groups.length;
    $("#f-period").value = periods.includes(next) ? next : annual.at(-1) || "";
    renderForecasts();
  } else {
    const industryCount = d.reports.filter((r) => r.role === "INDUSTRY").length;
    panel.innerHTML = `<div class="panel-heading"><h2>${d.paragraphs.length ? "분석에 사용한 리포트" : "수집된 리포트"}</h2><p>이번 달 ${d.reports.filter((r) => r.role === "CURRENT").length}건 · 과거 자료 ${d.reports.filter((r) => ["PRIOR", "SUPPLEMENT"].includes(r.role)).length}건${industryCount ? ` · 산업 참고 ${industryCount}건` : ""}</p></div><div class="source-explore"><span>투자 논거를 원문에서 더 확인해 보세요.</span><button class="button" data-search-company="${esc(d.code)}">${icon("search")}${esc(d.company)} 원문 검색</button></div>${reportTable(d.reports, true)}<p class="footnote">발행일은 네이버 리서치 등록일 기준입니다. PDF 내부 작성일과 다를 수 있습니다.<br>목표주가 평균은 당월 자료가 있으면 당월 의견으로, 없으면 최근 보완 자료로 계산합니다. 과거 참고 및 산업 리포트는 평균에서 제외합니다.</p>`;
  }
  prepareTables(panel);
  updateExpandButton();
}

function sourceCards(p) {
  const sources = [...new Set(p.source_ids)].map((id) => state.detail.sources[id]).filter(Boolean);
  return (
    sources
      .map(
        (s) =>
          `<article class="source-card"><h3>${esc(s.broker)}<span class="role">${roleLabel(s.role)}</span></h3><div class="source-meta">${date(s.published)} · ${s.page}쪽<br>${esc(s.title)}</div><p>${esc(s.text)}</p>${pdfLink(s.url, "해당 PDF 페이지 열기")}</article>`,
      )
      .join("") || '<div class="empty">연결된 근거가 없습니다.</div>'
  );
}
function openSources(index) {
  const d = state.detail,
    p = d.paragraphs[index];
  openDialog(
    "분석 근거",
    `<div class="evidence-context"><span>확인 중인 분석</span><h3>${esc(p.heading)}</h3><details><summary>분석 문장 보기</summary><p>${esc(p.text)}</p></details></div>${sourceCards(p)}`,
  );
}

function updateExpandButton() {
  const button = $("[data-expand-insights]");
  if (!button) return;
  const items = $$(".insight-grid details");
  const allOpen = items.length > 0 && items.every((item) => item.open);
  button.hidden = !items.length;
  button.setAttribute("aria-expanded", String(allOpen));
  button.innerHTML = allOpen
    ? '모두 접기 <span aria-hidden="true">−</span>'
    : '모두 펼치기 <span aria-hidden="true">+</span>';
}
