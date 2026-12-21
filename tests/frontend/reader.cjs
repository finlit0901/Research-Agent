const assert = require("assert/strict");
const { dom, w, d, errors, until, click } = require("./live.cjs")(
  "month=2026-12&company=006360&tab=brokers",
);

function input(selector, value, type = "input") {
  const el = d.querySelector(selector);
  el.value = value;
  el.dispatchEvent(new w.Event(type, { bubbles: true }));
}
function key(el, value) {
  el.dispatchEvent(new w.KeyboardEvent("keydown", { key: value, bubbles: true, cancelable: true }));
}

(async () => {
  require("./load.cjs")(w);
  await until(() => d.querySelector("#main h1")?.textContent === "GS건설");
  assert(d.querySelector(".target-number").textContent.includes("44,333"));
  assert(d.querySelectorAll(".company-item").length >= 113);
  assert.equal(d.querySelectorAll(".market-rank").length, 10);
  assert.equal(
    d.querySelector("[role=tab][aria-selected=true]").id,
    "tab-brokers",
    "Direct links restore the selected section",
  );
  assert.equal(d.querySelector("#tab-panel").getAttribute("aria-labelledby"), "tab-brokers");
  key(d.querySelector("#tab-brokers"), "ArrowRight");
  assert.equal(d.activeElement.id, "tab-forecasts");
  assert.equal(new URL(w.location.href).searchParams.get("tab"), "forecasts");
  w.history.back();
  await until(() => d.querySelector("[role=tab][aria-selected=true]")?.id === "tab-brokers");
  w.history.forward();
  await until(() => d.querySelector("[role=tab][aria-selected=true]")?.id === "tab-forecasts");
  key(d.querySelector("#tab-forecasts"), "Home");
  assert.equal(d.activeElement.id, "tab-insights");
  assert.equal(new URL(w.location.href).searchParams.get("tab"), null);
  assert.equal(d.querySelectorAll('[role=tab][tabindex="0"]').length, 1);
  click("[data-expand-insights]");
  assert([...d.querySelectorAll(".insight-grid details")].every((el) => el.open));
  click("[data-expand-insights]");
  assert([...d.querySelectorAll(".insight-grid details")].every((el) => !el.open));
  click('[data-coverage="top10"]');
  assert.equal(d.querySelectorAll(".company-item").length, 10);
  input("#company-search", " sK 하이닉스 ");
  assert.equal(d.querySelectorAll(".company-item").length, 1);
  assert.equal(d.querySelector(".company-item").dataset.company, "000660");
  key(d.querySelector("#company-search"), "ArrowDown");
  assert.equal(d.activeElement.dataset.company, "000660");
  click("#clear-company-search");
  assert.equal(d.querySelectorAll(".company-item").length, 10);
  assert.equal(d.activeElement.id, "company-search");
  input("#company-search", "없는기업XYZ");
  click("[data-reset-companies]");
  assert(d.querySelectorAll(".company-item").length >= 113);
  assert.equal(d.querySelector('[data-coverage="all"]').getAttribute("aria-pressed"), "true");
  click('[data-tab="brokers"]');
  assert.equal(d.querySelectorAll("#tab-panel tbody tr").length, 4);
  assert(d.querySelector("#tab-panel").textContent.includes("42,000"));
  click('[data-tab="forecasts"]');
  assert.equal(d.querySelector("#f-period").value, "2027FY");
  assert(d.querySelectorAll("#forecast-table tbody tr").length > 0);
  input("#f-metric", "operating_profit", "change");
  assert.equal(d.querySelector("#forecast-table details"), null);
  assert(
    [...d.querySelectorAll(".forecast-comparison thead")].every(
      (r) => r.textContent.includes("영업이익") && !r.textContent.includes("매출액"),
    ),
  );
  click('[data-tab="sources"]');
  assert.equal(d.querySelectorAll("#tab-panel tbody tr").length, 5);
  click("[data-sources]");
  assert(d.querySelector("#source-dialog").open);
  assert(d.querySelectorAll("#source-content .source-card").length > 0);
  click("[data-close-dialog]");
  input("#company-search", "GS건설");
  assert.equal(d.querySelectorAll(".company-item").length, 1);
  input("#company-search", "없는기업XYZ");
  assert(d.querySelector("#company-list").textContent.includes("검색 결과가 없습니다"));
  input("#company-search", "");
  click('[data-company="278470"]');
  await until(() => d.querySelector("#main h1")?.textContent === "에이피알");
  assert.equal(
    d.activeElement,
    d.querySelector("#main h1"),
    "Company navigation moves keyboard focus to the new heading",
  );
  click('[data-view="library"]');
  await until(() => d.querySelector("#library-results tbody"));
  input("#report-search", "GS건설");
  await until(() => d.querySelector("#library-count").textContent === "4건");
  assert.equal(d.querySelectorAll("#library-results tbody tr").length, 4);
  input("#report-search", "");
  input("#category", "industry", "change");
  await until(() => d.querySelector("#library-count").textContent === "171건");
  assert.equal(d.querySelectorAll("#library-results tbody tr").length, 30);
  click('[data-page="2"]');
  await until(() => d.querySelector("#pagination span")?.textContent === "2 / 6");
  assert.equal(d.querySelector("#reset-library").hidden, false);
  click("#reset-library");
  await until(
    () =>
      d.querySelector("#library-results tbody") &&
      d.querySelector("#pagination span")?.textContent.startsWith("1 /"),
  );
  assert.equal(d.querySelector("#category").value, "all");
  assert.equal(d.querySelector("#reset-library").hidden, true);
  click('[data-view="research"]');
  assert(d.title.startsWith("에이피알"));
  const realFetch = w.fetch;
  w.fetch = async () => ({ ok: false, status: 503, json: async () => ({ detail: "연결을 확인해 주세요." }) });
  click("#refresh");
  assert(d.querySelector("#refresh").disabled);
  await until(() => d.querySelector("#main .error") && !d.querySelector("#refresh").disabled);
  assert(
    !d.querySelector("#toast").textContent.includes("다시 불러왔습니다"),
    "Failed refresh must not show a success notification",
  );
  w.fetch = realFetch;
  assert.equal(errors.length, 0, errors.join("\n"));
  console.log(
    "Frontend DOM: deep links, history, keyboard navigation, search/reset, expand/collapse, loading errors, prices, source dialogs and pagination passed.",
  );
  dom.window.close();
})().catch((e) => {
  console.error(e);
  dom.window.close();
  process.exitCode = 1;
});
