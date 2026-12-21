"use strict";

// Semantic queries embed only the search text. Document vectors are reused.
const VectorBrowser = (() => {
  let optionsPromise,
    loaded = false,
    sequence = 0,
    contextSequence = 0,
    showSequence = 0;
  let page = 1,
    seed = "",
    filters = { q: "", category: "all" };
  let contextHit = 0,
    priorPage = 1,
    originId = "";
  let searchMode = "semantic",
    semanticAvailable = true;
  const chosenMode = () => $('input[name="search-mode"]:checked').value;
  function updateMode() {
    const semantic = chosenMode() === "semantic";
    $("#vector-help").textContent = semantic
      ? "의미가 가까운 문단을 찾습니다. 검색어는 임베딩 서비스로 전송되므로 개인정보는 입력하지 마세요."
      : (semanticAvailable ? "" : "현재는 단어 검색만 가능합니다. ") +
        "띄어쓰기로 구분한 단어가 모두 들어 있는 문단을 찾습니다.";
    $("#vector-query").placeholder = semantic ? "예: AI 서버 투자 확대로 수혜를 받는 기업" : "예: HBM 수요";
  }
  const resetForm = () => {
    $("#vector-form").reset();
    if (!semanticAvailable) $('input[name="search-mode"][value="keyword"]').checked = true;
    searchMode = chosenMode();
    updateMode();
  };
  const fields = ["company", "broker", "category", "start", "end"];
  const pdf = (item) => (item.report.url ? `${item.report.url.split("#")[0]}#page=${item.page}` : "");
  const retryHTML = (message) =>
    `<div class="error" role="alert"><p>${esc(message)}</p><button class="button" data-vector-retry>다시 조회</button> <button class="button" data-vector-keyword>단어 검색으로 조회</button></div>`;

  function excerpt(text, query) {
    const hits = matches(text, query),
      terms = queryTerms(query);
    const remaining = new Set(terms),
      windows = [];
    // Prefer a window containing all query terms. Distant terms are separate
    // verbatim excerpts, never joined into a sentence that did not exist.
    while (remaining.size && windows.length < 3) {
      let best = null;
      for (const hit of hits) {
        const end = Math.min(text.length, hit.start + 240);
        const start = Math.max(0, end - 340);
        const lower = text.slice(start, end).toLowerCase();
        const covered = [...remaining].filter((term) => lower.includes(term));
        if (!best || covered.length > best.covered.length) best = { start, end, covered };
      }
      if (!best?.covered.length) break;
      windows.push(best);
      best.covered.forEach((term) => remaining.delete(term));
    }
    if (!windows.length) windows.push({ start: 0, end: Math.min(360, text.length) });
    const ranges = [];
    for (const window of windows.sort((a, b) => a.start - b.start)) {
      let { start, end } = window;
      while (start > Math.max(0, window.start - 35) && !/\s/.test(text[start - 1])) start--;
      while (end < Math.min(text.length, window.end + 35) && !/\s/.test(text[end])) end++;
      const last = ranges.at(-1);
      if (last && start <= last.end) last.end = Math.max(last.end, end);
      else ranges.push({ start, end });
    }
    return `<div class="vector-match-summary"><span>${hits.length ? "검색어 일치" : "원문 발췌"}</span>${hits.length ? `<span>${number(hits.length)}곳</span>` : ""}</div>
      <div class="vector-excerpts">${ranges.map(({ start, end }) => `<p class="vector-excerpt">${start ? '<span class="excerpt-ellipsis">… </span>' : ""}${highlight(text.slice(start, end), query)}${end < text.length ? '<span class="excerpt-ellipsis"> …</span>' : ""}</p>`).join("")}</div>
      ${ranges.length > 1 ? '<p class="vector-excerpt-note">원문 내 서로 다른 위치에서 발췌했습니다.</p>' : ""}
      ${[...remaining].some((term) => text.toLowerCase().includes(term)) && hits.length ? '<p class="vector-excerpt-note">나머지 검색어 위치는 전체 문맥에서 확인할 수 있습니다.</p>' : ""}`;
  }

  function contextHTML(data, query) {
    const text = data.context;
    let start = text.indexOf(data.text),
      end = start + data.text.length;
    if (start < 0) {
      const found = new RegExp(data.text.trim().split(/\s+/).map(regexEscape).join("\\s+")).exec(text);
      if (found) {
        start = found.index;
        end = start + found[0].length;
      }
    }
    if (start < 0) return highlight(text, query);
    return `<span class="vector-context-neighbor">${highlight(text.slice(0, start), query)}</span><span class="vector-context-selection">${highlight(text.slice(start, end), query)}</span><span class="vector-context-neighbor">${highlight(text.slice(end), query)}</span>`;
  }

  function moveContextMatch(index) {
    const marks = $$(".vector-context-text mark");
    if (!marks.length) return;
    contextHit = (index + marks.length) % marks.length;
    marks.forEach((mark, i) => {
      mark.classList.toggle("is-current", i === contextHit);
      if (i === contextHit) mark.setAttribute("aria-current", "true");
      else mark.removeAttribute("aria-current");
    });
    $("#vector-context-counter").textContent = `${contextHit + 1} / ${marks.length}`;
    const box = $(".vector-context-scroll"),
      mark = marks[contextHit];
    box.scrollTop += mark.getBoundingClientRect().top - box.getBoundingClientRect().top - box.clientHeight / 2;
  }

  function resultCard(item, recent) {
    const r = item.report;
    const canOpen = r.stock_code && state.workspace?.companies.some((c) => c.code === r.stock_code);
    const company = canOpen
      ? `<button class="text-button vector-company" data-research-company="${esc(r.stock_code)}" title="선택한 월의 기업 리서치 열기">${esc(r.company)} ↗</button>`
      : `<span class="vector-company">${esc(r.company || "산업 분석")}</span>`;
    return `<article class="vector-card${recent ? " recent-report" : ""}">
      <div class="vector-meta">${company}<span>${esc(r.broker)}</span><time datetime="${esc(r.published)}">${date(r.published)}</time><span>${item.page}쪽</span>${item.similarity == null ? "" : `<span class="vector-score" title="문장의 의미가 가까운 정도를 나타내는 코사인 유사도입니다. 사실의 정확도나 확률을 뜻하지 않습니다.">유사도 ${item.similarity.toFixed(3)}</span>`}</div>
      <h3>${esc(r.title)}</h3>
      ${recent ? "" : excerpt(item.text, seed ? "" : filters.q || "")}
      <footer><button class="text-button" data-vector-context="${esc(item.id)}">${recent ? "원문 미리보기" : "앞뒤 문맥 보기"}</button><button class="text-button" data-vector-similar="${esc(item.id)}">비슷한 문단 찾기 ${icon("link")}</button>${pdfLink(pdf(item), `PDF ${item.page}쪽`)}</footer>
    </article>`;
  }

  async function options(force = false) {
    if (force) optionsPromise = null;
    if (!optionsPromise)
      optionsPromise = api("/api/vector-library/options").catch((error) => {
        optionsPromise = null;
        throw error;
      });
    const data = await optionsPromise;
    semanticAvailable = data.semantic_search !== false;
    $('input[name="search-mode"][value="semantic"]').disabled = !semanticAvailable;
    if (!semanticAvailable) {
      $('input[name="search-mode"][value="keyword"]').checked = true;
      searchMode = "keyword";
    }
    updateMode();
    const selectedCompany = $("#vector-company").value,
      selectedBroker = $("#vector-broker").value;
    const selectedCompanyLabel = $("#vector-company").selectedOptions[0]?.textContent;
    $("#vector-company").innerHTML =
      '<option value="">전체 기업</option>' +
      data.companies
        .map((c) => `<option value="${esc(c.code)}">${esc(c.name)} · ${esc(c.code)}</option>`)
        .join("");
    if (selectedCompany && !data.companies.some((c) => c.code === selectedCompany))
      $("#vector-company").add(new Option(selectedCompanyLabel || selectedCompany, selectedCompany));
    $("#vector-broker").innerHTML =
      '<option value="">전체 증권사</option>' + data.brokers.map((b) => `<option>${esc(b)}</option>`).join("");
    $("#vector-company").value = selectedCompany;
    $("#vector-broker").value = selectedBroker;
    $("#vector-inventory").innerHTML =
      `<span>검색 범위</span><strong>${number(data.reports)}<small>개 리포트</small></strong><strong>${number(data.chunks)}<small>개 문단</small></strong><span class="vector-date-range">${[data.start, data.end].filter(Boolean).map(date).join(" – ")}</span>${data.excluded ? `<span>원문 연결 확인 필요 ${number(data.excluded)}개 제외</span>` : ""}`;
  }

  function updateFilters() {
    const active = fields.filter((k) => {
      const value = $("#vector-" + k).value;
      return value && value !== "all";
    });
    $("#toggle-vector-filters").textContent = active.length
      ? `상세 필터 · ${active.length}개 선택`
      : "상세 필터";
  }

  async function load() {
    updateFilters();
    const seq = ++sequence;
    loaded = true;
    const submit = $('#vector-form button[type="submit"]');
    submit.disabled = true;
    submit.textContent = "검색 중";
    $("#vector-results").setAttribute("aria-busy", "true");
    $("#vector-results").innerHTML = '<div class="loading">저장된 문단을 조회하고 있습니다.</div>';
    $("#vector-count").textContent = "";
    $("#vector-result-note").hidden = true;
    $("#vector-pagination").innerHTML = "";
    $("#vector-seed").hidden = true;
    const scope = $("#vector-scope"),
      company = filters.company;
    const companyName = $("#vector-company").selectedOptions[0]?.textContent.split(" · ")[0];
    scope.hidden = !company;
    const available = state.workspace?.companies.some((c) => c.code === company);
    scope.innerHTML = company
      ? `<span><strong>${esc(companyName || company)}</strong> 원문만 표시 중</span>${available ? `<button class="text-button" data-research-company="${esc(company)}">기업 리서치로 돌아가기 →</button>` : ""} <button class="text-button" data-vector-reset>전체 자료 보기</button>`
      : "";
    const params = new URLSearchParams({
      ...filters,
      q: seed ? "" : filters.q,
      page,
      limit: 12,
      ...(seed && { seed }),
    });
    if (!seed && !filters.q) params.set("grouped", "true");
    for (const [key, value] of [...params]) if (value === "") params.delete(key);
    try {
      const semantic = !seed && !!filters.q && searchMode === "semantic";
      const payload = { ...filters, page, limit: 12 };
      ["start", "end"].forEach((key) => {
        if (!payload[key]) delete payload[key];
      });
      const data = semantic
        ? await api("/api/vector-library/semantic-search", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          })
        : await api(`/api/vector-library/search?${params}`);
      if (seq !== sequence) return;
      const similar = data.mode === "stored_vector";
      const recent = data.mode === "recent_reports";
      const ranked = similar || data.mode === "semantic";
      $("#vector-result-title").textContent = similar
        ? "다른 리포트의 유사 문단"
        : filters.q
          ? `‘${filters.q}’ ${ranked ? "의미 검색" : "단어 검색"} 결과`
          : recent
            ? "최근 발행 리포트"
            : "저장된 문단";
      $("#vector-count").textContent = recent
        ? `${number(data.reports)}건 · 최신 발행순`
        : `${number(data.reports)}개 리포트 · ${ranked ? "상위 " : ""}${number(data.total)}개 문단${ranked ? " · 유사도순" : " · 최신 발행순"}`;
      $("#vector-result-note").hidden = !ranked;
      $("#vector-result-note").textContent =
        "유사도는 의미가 가까운 정도입니다. 리포트당 최대 두 문단을 표시하며, 일치한 단어는 노란색으로 표시합니다.";
      if (data.seed) {
        $("#vector-seed").hidden = false;
        $("#vector-seed").innerHTML =
          `<div class="section-label">비교 기준 문단</div><h3>${esc(data.seed.report.title)}</h3><p>${esc(data.seed.text.slice(0, 240))}${data.seed.text.length > 240 ? "…" : ""}</p><div class="vector-seed-footer"><span>${esc(data.seed.report.broker)} · ${date(data.seed.report.published)} · ${data.seed.page}쪽</span><button class="text-button" data-vector-back>검색 결과로 돌아가기</button></div><small>기존 저장 벡터로 조회 · 같은 리포트 제외 · 리포트당 최대 2개 문단 · 유사도는 사실의 정확성을 의미하지 않습니다.</small>`;
      }
      $("#vector-results").innerHTML = data.items.length
        ? data.items.map((item) => resultCard(item, recent)).join("")
        : `<div class="empty search-empty"><strong>${similar ? "조건에 맞는 다른 리포트의 문단이 없습니다." : "조건에 맞는 저장 문단이 없습니다."}</strong><p>기업·증권사·기간을 넓히거나 검색 단어를 줄여보세요.</p><button class="button" data-vector-reset>전체 저장 자료 보기</button></div>`;
      if (data.excluded)
        $("#vector-results").insertAdjacentHTML(
          "beforeend",
          `<p class="scope-note">현재 원문과 일치하지 않는 문단 ${number(data.excluded)}개는 표시하지 않았습니다.</p>`,
        );
      if (!similar && data.total > data.limit) {
        const pages = Math.ceil(data.total / data.limit);
        $("#vector-pagination").innerHTML =
          `<button data-vector-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>이전</button><span>${number(page)} / ${number(pages)}</span><button data-vector-page="${page + 1}" ${page >= pages ? "disabled" : ""}>다음</button>`;
      }
    } catch (error) {
      if (seq === sequence) $("#vector-results").innerHTML = retryHTML(error.message);
    } finally {
      if (seq === sequence) {
        $("#vector-results").setAttribute("aria-busy", "false");
        submit.disabled = false;
        submit.textContent = "검색";
      }
    }
  }

  async function show(force = false, company = null) {
    const request = ++showSequence;
    if (company !== null) ++sequence;
    try {
      await options(force);
      if (request !== showSequence) return;
      if (company !== null) {
        resetForm();
        // An unindexed company must keep its scope rather than show other companies.
        if (![...$("#vector-company").options].some((option) => option.value === company)) {
          const item = state.workspace?.companies.find((c) => c.code === company);
          $("#vector-company").add(new Option(item?.name || company, company));
        }
        $("#vector-company").value = company;
        $("#vector-category").value = "company";
        filters = { q: "", category: "company", company };
        seed = "";
        page = 1;
      }
      if (!loaded || force || company !== null) await load();
    } catch (error) {
      if (request !== showSequence) return;
      $("#vector-inventory").textContent = "저장 현황을 불러오지 못했습니다.";
      $("#vector-results").innerHTML = retryHTML(error.message);
    }
  }

  document.addEventListener("submit", (event) => {
    if (event.target.id !== "vector-form") return;
    event.preventDefault();
    const start = $("#vector-start").value,
      end = $("#vector-end").value;
    if (start && end && start > end) {
      $("#toggle-vector-filters").setAttribute("aria-expanded", "true");
      $("#vector-end").focus();
      toast("발행 종료일을 시작일과 같거나 늦게 선택해 주세요.");
      return;
    }
    filters = { q: $("#vector-query").value.trim() };
    searchMode = chosenMode();
    fields.forEach((key) => (filters[key] = $("#vector-" + key).value));
    seed = "";
    page = 1;
    load();
  });

  document.addEventListener("change", (event) => {
    if (event.target.name === "search-mode") updateMode();
    if (!event.target.closest("#vector-filters")) return;
    if (event.target.id === "vector-category" && event.target.value === "industry")
      $("#vector-company").value = "";
    if (
      event.target.id === "vector-company" &&
      event.target.value &&
      $("#vector-category").value === "industry"
    )
      $("#vector-category").value = "company";
    updateFilters();
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.id === "toggle-vector-filters") {
      button.setAttribute("aria-expanded", String(button.getAttribute("aria-expanded") !== "true"));
    } else if (button.hasAttribute("data-vector-reset")) {
      resetForm();
      filters = { q: "", category: "all" };
      seed = "";
      page = 1;
      load();
      $("#vector-query").focus();
    } else if (button.hasAttribute("data-vector-retry")) {
      await show(true);
    } else if (button.hasAttribute("data-vector-keyword")) {
      $('input[name="search-mode"][value="keyword"]').checked = true;
      searchMode = "keyword";
      updateMode();
      seed = "";
      page = 1;
      load();
    } else if (button.dataset.vectorPage) {
      page = Number(button.dataset.vectorPage);
      load();
      reveal($("#vector-results"));
    } else if (button.dataset.vectorSimilar) {
      if (!seed) {
        priorPage = page;
        originId = button.dataset.vectorSimilar;
      }
      seed = button.dataset.vectorSimilar;
      page = 1;
      load();
      reveal($("#vector-form"));
    } else if (button.hasAttribute("data-vector-back")) {
      seed = "";
      page = priorPage;
      await load();
      const origin = $$("[data-vector-similar]").find((el) => el.dataset.vectorSimilar === originId);
      if (origin && !seed && state.view === "vector") {
        origin.focus({ preventScroll: true });
        origin.closest("article").scrollIntoView?.({ block: "center" });
      }
    } else if (button.dataset.vectorMatch) {
      moveContextMatch(contextHit + Number(button.dataset.vectorMatch));
    } else if (button.dataset.vectorContext) {
      const seq = ++contextSequence;
      const query = seed ? "" : filters.q || "";
      openDialog(
        "원문 문단과 주변 문맥",
        `<div class="loading" data-vector-loading="${seq}">저장된 원문을 불러오고 있습니다.</div>`,
      );
      try {
        const data = await api(
          `/api/vector-library/chunks/${encodeURIComponent(button.dataset.vectorContext)}`,
        );
        if (seq !== contextSequence || !$("#source-dialog").open || !$(`[data-vector-loading="${seq}"]`))
          return;
        const hasMatches = matches(data.context, query).length > 0;
        openDialog(
          "원문 문단과 주변 문맥",
          `<article class="source-card vector-context"><h3>${esc(data.report.title)}</h3><div class="source-meta">${esc(data.report.company || "산업 분석")} · ${esc(data.report.broker)} · ${date(data.report.published)} · ${data.page}쪽</div>
          ${hasMatches ? '<div class="vector-context-tools"><span>검색어 위치 <strong id="vector-context-counter" role="status"></strong></span><div><button class="button" data-vector-match="-1" aria-label="이전 검색어 위치">↑ 이전</button><button class="button" data-vector-match="1" aria-label="다음 검색어 위치">다음 ↓</button></div></div>' : ""}
          <p class="vector-context-legend">음영은 선택한 문단${hasMatches ? ", 노란색은 검색어" : ""}입니다.</p>
          <div class="vector-context-scroll" tabindex="0" aria-label="선택한 문단과 앞뒤 원문"><div class="vector-context-text">${contextHTML(data, query)}</div></div>
          ${!data.context_available ? '<p class="scope-note">주변 문맥을 연결하지 못해 저장된 문단만 표시합니다.</p>' : ""}${pdfLink(pdf(data), `PDF ${data.page}쪽 열기`)}<details><summary>저장 정보</summary><div>컬렉션: ${esc(data.collection)}<br>문단 ID: ${esc(data.id)}</div></details></article>`,
        );
        const allMarks = $$(".vector-context-text mark");
        $$("[data-vector-match]").forEach((button) => (button.disabled = allMarks.length < 2));
        const selected = $(".vector-context-selection mark");
        if (hasMatches) moveContextMatch(Math.max(0, allMarks.indexOf(selected)));
        else $(".vector-context-selection")?.scrollIntoView?.({ block: "nearest" });
      } catch (error) {
        if (seq === contextSequence && $("#source-dialog").open && $(`[data-vector-loading="${seq}"]`))
          openDialog("원문 조회", `<div class="error" role="alert">${esc(error.message)}</div>`);
      }
    }
  });
  return { show };
})();
