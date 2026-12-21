"use strict";

function renderForecasts() {
  const period = $("#f-period").value,
    metric = $("#f-metric").value,
    scope = $("#f-scope").value;
  const groups = (state.detail.forecast_comparisons || []).filter(
    (g) => (!period || g.period === period) && (!scope || g.scope === scope),
  );
  const metrics = Object.keys(metricLabel).filter((m) => !metric || m === metric);
  const selected = metric || "operating_profit";
  const showMargin = !metric || metric === "operating_profit";
  const brokers = new Set();
  const comparison = groups
    .map((g) => {
      const visible = g.rows.filter((r) => metrics.some((m) => r.metrics[m]?.value != null));
      if (!visible.length) return "";
      visible.forEach((r) => brokers.add(r.broker));
      function cell(f, key) {
        if (f?.value == null) return "—";
        const i = state.detail.forecasts.findIndex(
          (x) =>
            x.report_id === f.report_id &&
            x.metric === key &&
            x.fiscal_period === g.period &&
            x.accounting_scope === g.scope &&
            x.page === f.page &&
            x.value === f.value &&
            x.source_check?.status === "matched",
        );
        const value = `${amountInEok(f.value)}<small>${f.page}쪽</small>`;
        const source = state.detail.forecasts[i];
        const change = source?.change_pct;
        const pct = Number.isFinite(change) ? ` (${change > 0 ? "+" : ""}${change.toFixed(1)}%)` : "";
        const prior =
          Number.isFinite(source?.previous) && source.previous_date && safeLink(source.previous_url) !== "#"
            ? `<small><a href="${safeLink(source.previous_url)}" target="_blank" rel="noopener noreferrer">${esc(date(source.previous_date))} 추정 ${amountInEok(source.previous)}${pct}</a></small>`
            : "";
        if (source?.source_check?.table_bbox)
          return `<button type="button" class="source-value" data-financial="${i}" data-source-amount="${f.original_value != null && f.original_unit ? esc(f.original_value) + " " + esc(f.original_unit) : ""}" title="원본 표에서 확인">${value}</button>${prior}`;
        const href = safeLink(f.url?.split("#")[0] + `#page=${f.page}`);
        return href === "#"
          ? value + prior
          : `<a href="${href}" target="_blank" rel="noopener noreferrer">${value}</a>${prior}`;
      }
      const spread = g.dispersion[selected];
      const range =
        spread?.spread > 0
          ? `<p class="footnote">${metricLabel[selected]} 상단 ${esc(spread.high_brokers.join(" · "))} / 하단 ${esc(spread.low_brokers.join(" · "))} · 차이 ${amountInEok(spread.spread)}억원${spread.spread_pct != null ? ` (하단 대비 ${spread.spread_pct.toFixed(1)}%)` : ""}</p>`
          : "";
      return `<section class="forecast-comparison"><h3>${esc(g.period)} · ${esc(g.scope_label)}</h3>
      ${!g.comparable ? '<p class="footnote">회계범위 미확인으로 비교 통계에서 제외했습니다.</p>' : ""}
      ${earningsChart(g, selected)}
      <div class="data-wrap"><table><thead><tr><th>증권사 / 발행일</th>${metrics.map((m) => `<th class="num">${esc(metricLabel[m])}</th>`).join("")}${showMargin ? '<th class="num">영업이익률</th>' : ""}</tr></thead>
      <tbody>${visible.map((r) => `<tr><td class="td-broker">${esc(r.broker)}<small>${date(r.published)}</small></td>${metrics.map((m) => `<td class="num">${cell(r.metrics[m], m)}</td>`).join("")}${showMargin ? `<td class="num">${r.operating_margin_pct == null ? "—" : `${r.operating_margin_pct.toFixed(1)}%`}</td>` : ""}</tr>`).join("")}</tbody></table></div>${range}</section>`;
    })
    .join("");
  const current = new Set(state.detail.reports.filter((r) => r.role === "CURRENT").map((r) => r.broker));
  const subset = current.size > brokers.size && [...brokers].every((broker) => current.has(broker));
  $("#forecast-count").textContent = !brokers.size
    ? ""
    : subset
      ? `당월 ${current.size}개사 중 ${brokers.size}개사`
      : `${brokers.size}개 증권사`;
  $("#forecast-table").innerHTML = comparison
    ? '<p class="footnote">금액을 선택하면 증권사 원문이 열립니다. ‘—’는 해당 추정치를 확인할 수 없는 경우입니다.</p>' + comparison
    : '<div class="empty"><strong>' +
      (state.detail.forecast_comparisons?.length
        ? "선택한 조건에 해당하는 실적 추정치가 없습니다."
        : "비교할 수 있는 실적 추정치가 없습니다.") +
      '</strong><button class="text-button" data-tab="sources">참고 리포트 보기 →</button></div>';
  prepareTables($("#forecast-table"));
}

function revisionTable(d) {
  const review = d.comparison_review || {},
    revisions = review.revisions || [];
  const rows = revisions.filter((r) => r.metric === "operating_profit");
  const unavailable = (review.coverage || []).filter((r) => !r.compared_metrics).map((r) => r.broker);
  const amount = (value) => {
    const n = Number(value),
      trillions = Math.abs(n) >= 1e12;
    return (
      (n / (trillions ? 1e12 : 1e8)).toLocaleString("ko-KR", { maximumFractionDigits: trillions ? 6 : 2 }) +
      (trillions ? "조원" : "억원")
    );
  };
  const when = (side) =>
    side.report_date ? `${date(side.report_date)} 당시 예상` : `${date(side.published)} 등록 자료의 예상`;
  const source = (side, label) =>
    `<div>${pdfLink(side.url + `#page=${side.page}`, `${label} · ${side.page}쪽`)}<small>${side.report_date ? `원문 작성 ${date(side.report_date)} · ` : "작성일 미확인 · "}네이버 등록 ${date(side.published)}</small></div>`;
  const cards = rows
    .map((r) => {
      const year = r.period.slice(0, 4),
        difference = Number(r.after.value_krw) - Number(r.before.value_krw);
      const change =
        difference === 0
          ? "두 보고서의 예상 금액이 같습니다."
          : `앞선 보고서의 예상보다 ${amount(Math.abs(difference))} ${difference > 0 ? "많은" : "적은"} 금액입니다.`;
      const pct =
        r.change_pct != null && difference !== 0
          ? ` (${r.change_pct > 0 ? "+" : ""}${r.change_pct.toFixed(2)}%)`
          : "";
      return `<article class="estimate-card"><header><span class="estimate-broker">${esc(r.broker)}</span><h3>${esc(d.company)} ${esc(year)}년 예상 영업이익</h3><p>예측 대상: ${esc(year)}년 1~12월 전체 · ${esc(scopeLabel[r.scope] || "범위 미확인")}</p></header><div class="estimate-timeline"><div class="estimate-point"><span>${esc(when(r.before))}</span><strong>${esc(amount(r.before.value_krw))}</strong></div><span class="estimate-arrow" aria-hidden="true">→</span><div class="estimate-point"><span>${esc(when(r.after))}</span><strong>${esc(amount(r.after.value_krw))}</strong></div></div><p class="estimate-result">${esc(change)}${pct}</p><details class="estimate-sources"><summary>비교한 원문 2건</summary><div class="estimate-source-list">${source(r.before, "앞선 보고서")}${source(r.after, "나중 보고서")}</div></details></article>`;
    })
    .join("");
  return `<section class="comparison-section estimate-revisions"><div class="panel-heading"><h2>증권사의 이익 예상 변화</h2></div><p class="estimate-explanation">각 카드의 두 금액은 모두 제목에 표시된 한 해의 예상 영업이익입니다.</p>${rows.length ? `<div class="estimate-cards">${cards}</div><p class="footnote">선택한 두 보고서의 예상치를 비교한 것입니다. 최신 보고서의 직전 대비 조정 방향과는 다를 수 있습니다.</p>` : '<p class="footnote">같은 실적연도·회계범위의 비교 자료가 확보되지 않았습니다.</p>'}${unavailable.length ? `<details class="footnote"><summary>비교 자료 미확보 증권사</summary>${esc(unavailable.join(" · "))}</details>` : ""}</section>`;
}

function valuationTable(d) {
  const rows = d.comparison_review?.valuations || [];
  if (!rows.length) return "";
  return `<section class="comparison-section"><div class="panel-heading"><h2>목표주가 산정 근거</h2><p>원문에서 확인한 평가 가정</p></div>${d.targets.spread_pct != null ? `<p>최고·최저 목표주가 차이 ${number(d.targets.spread)}원 · 최저 대비 ${d.targets.spread_pct.toFixed(1)}%</p>` : ""}${rows.map((r) => `<details class="valuation-source"><summary>${esc(r.broker)} · ${number(r.target_price)}${r.target_price == null ? "" : "원"}</summary><p>${r.quote ? esc(r.quote.replace(/\s+/g, " ")) : "목표주가와 연결되는 산정 근거를 원문에서 확정하지 못했습니다."}</p>${pdfLink(r.url + `#page=${r.page || 1}`, r.page ? `${r.page}쪽 원문` : "원문 확인")}</details>`).join("")}<p class="footnote">PER·PBR 표의 거래 배수와 목표주가에 적용한 배수는 구분합니다. 배수나 기준연도가 확인되지 않으면 차이의 원인을 단정하지 않습니다.</p></section>`;
}

function earningsChart(group, metric = "operating_profit") {
  const rows = group.rows
    .map((r) => ({ broker: r.broker, value: r.metrics[metric]?.value }))
    .filter((r) => Number.isFinite(r.value))
    .sort((a, b) => b.value - a.value);
  if (rows.length < 2 || !group.comparable) return "";
  const low = Math.min(0, ...rows.map((r) => r.value)),
    high = Math.max(0, ...rows.map((r) => r.value));
  const scale = high - low || 1,
    zero = (-low / scale) * 100;
  return `<figure class="earnings-chart"><figcaption>${esc(metricLabel[metric])} 전망 · 억원</figcaption>${rows
    .map((r) => {
      const width = (Math.abs(r.value) / scale) * 100;
      return `<div class="chart-row"><span>${esc(r.broker)}</span><div class="bar-track" style="--zero:${zero}%"><div class="bar-fill${r.value < 0 ? " loss" : ""}" style="left:${r.value < 0 ? zero - width : zero}%;width:${width}%"></div></div><strong class="${r.value < 0 ? "down" : ""}">${amountInEok(r.value)}</strong></div>`;
    })
    .join("")}</figure>`;
}

document.addEventListener(
  "error",
  (event) => {
    if (event.target.matches?.("img.financial-source")) {
      const zoom = $("[data-zoom-table]");
      if (zoom) zoom.hidden = true;
      event.target.replaceWith("원본 표를 불러오지 못했습니다. 아래 PDF에서 확인해 주세요.");
    }
  },
  true,
);
