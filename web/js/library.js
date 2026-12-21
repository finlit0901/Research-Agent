"use strict";

function reportTable(rows, role = false, query = "") {
  const mark = (value) => highlight(String(value ?? ""), query);
  if (!rows.length)
    return '<div class="empty"><strong>리포트가 없습니다.</strong>검색어나 필터를 변경해 주세요.</div>';
  const available = new Set(state.workspace.companies.map((c) => c.code));
  return `<div class="data-wrap"><table class="report-list"><thead><tr><th>발행일</th><th>리포트</th><th>증권사</th><th>${role ? "자료 범위" : "분류"}</th><th>원문</th></tr></thead><tbody>${rows
    .map((r) => {
      const title =
        safeLink(r.url) === "#"
          ? mark(r.title)
          : `<a href="${safeLink(r.url)}" target="_blank" rel="noopener noreferrer">${mark(r.title)}</a>`;
      const issuer = r.company ? `${mark(r.company)}${r.stock_code ? " · " + mark(r.stock_code) : ""}` : "";
      const company =
        !role && available.has(r.stock_code)
          ? `<button class="text-button open-research" data-research-company="${esc(r.stock_code)}">${issuer} <span aria-hidden="true">→</span></button>`
          : issuer;
      return `<tr><td>${date(r.published)}</td><td class="report-title">${title}${company ? `<small>${company}</small>` : ""}</td><td class="td-broker">${mark(r.broker)}</td><td><span class="small-note">${role ? roleLabel(r.role) : r.category === "company" ? "기업" : "산업"}</span></td><td>${pdfLink(r.url, r.available ? "PDF" : "외부 원문")}</td></tr>`;
    })
    .join("")}</tbody></table></div>`;
}

async function loadLibrary() {
  if (!state.month) return;
  clearTimeout(searchTimer);
  const seq = ++state.librarySeq;
  $("#reset-library").hidden = !(
    $("#report-search").value ||
    $("#category").value !== "all" ||
    $("#broker").value
  );
  const params = new URLSearchParams({
    month: state.month,
    q: $("#report-search").value.trim(),
    category: $("#category").value,
    broker: $("#broker").value,
    page: state.page,
  });
  $("#library-results").innerHTML = '<div class="loading">리포트를 불러오는 중입니다.</div>';
  $("#library-results").setAttribute("aria-busy", "true");
  $("#library-count").textContent = "";
  $("#pagination").innerHTML = "";
  try {
    const data = await api(`/api/reports?${params}`);
    if (seq !== state.librarySeq) return;
    const broker = $("#broker").value;
    $("#broker").innerHTML =
      '<option value="">전체 증권사</option>' + data.brokers.map((b) => `<option>${esc(b)}</option>`).join("");
    if (broker && !data.brokers.includes(broker)) {
      $("#broker").value = "";
      state.page = 1;
      return await loadLibrary();
    }
    $("#broker").value = broker;
    $("#library-count").textContent = `${number(data.total)}건`;
    $("#library-results").innerHTML = data.items.length
      ? reportTable(data.items, false, params.get("q"))
      : '<div class="empty search-empty"><strong>조건에 맞는 리포트가 없습니다.</strong><p>검색어나 증권사·리포트 유형을 변경해 주세요.</p><button class="button" data-reset-library>검색 조건 초기화</button></div>';
    prepareTables($("#library-results"));
    const pages = Math.max(1, Math.ceil(data.total / data.limit));
    if (state.page > pages) {
      state.page = pages;
      return await loadLibrary();
    }
    if (pages <= 1) return true;
    $("#pagination").innerHTML =
      `<button data-page="${state.page - 1}" ${state.page <= 1 ? "disabled" : ""}>이전</button><span>${state.page} / ${pages}</span><button data-page="${state.page + 1}" ${state.page >= pages ? "disabled" : ""}>다음</button>`;
    return true;
  } catch (e) {
    if (seq === state.librarySeq) {
      $("#library-results").innerHTML = errorHTML(e.message, "library");
      $("#pagination").innerHTML = "";
    }
  } finally {
    if (seq === state.librarySeq) $("#library-results").removeAttribute("aria-busy");
  }
}
