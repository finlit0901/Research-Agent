// Offline interaction regression tests; no server or paid API is used.
const { JSDOM } = require("jsdom");
const fs = require("fs"),
  path = require("path"),
  assert = require("assert/strict");
const root = path.resolve(__dirname, "../..");
const dom = new JSDOM(fs.readFileSync(path.join(root, "web/index.html"), "utf8"), {
  url: "https://research.example/?month=2026-12&company=005930",
  runScripts: "outside-only",
  pretendToBeVisual: true,
});
const w = dom.window,
  d = w.document,
  requests = [],
  errors = [];
const companies = [
  { code: "005930", name: "삼성전자", sector: "반도체", ready: true, current_reports: 0 },
  { code: "402340", name: "SK스퀘어", sector: "반도체", ready: true, current_reports: 1 },
];
const text = "매출은 1.5조원으로 증가했다. 비용 부담은 확인할 변수이다.";
const detail = (code) => ({
  code,
  company: companies.find((c) => c.code === code).name,
  month: "2026-12",
  through: "2026-12-10",
  lead_index: 0,
  lead_label: "종합 의견",
  status: "COMPLETE",
  analysis_mode: "recent_reports",
  paragraphs: [{ section: "핵심 요약", heading: "성장과 수익성", text, source_ids: ["a", "b"] }],
  sources: {
    a: {
      broker: "A증권",
      report_id: "1",
      text: "매출 <원문>",
      published: "2026-11-01",
      page: 1,
      url: "https://research.example/a.pdf#page=1",
    },
    b: {
      broker: "B증권",
      report_id: "2",
      text: "비용 원문",
      published: "2026-11-02",
      page: 2,
      url: "https://research.example/b.pdf#page=2",
    },
  },
  targets: {
    count: 2,
    total: 2,
    average: 100000,
    min: 80000,
    max: 120000,
    median: 100000,
    spread: 40000,
    spread_pct: 50,
  },
  brokers: [
    { broker: "A증권", target: 120000, published: "2026-11-01" },
    { broker: "B증권", target: 80000, published: "2026-11-02" },
  ],
  reports: [],
  forecasts: [],
  exports: ["pdf", "html", "md", "appendix_pdf"],
  evidence_usage: { latest_published: "2026-11-02", prior_retrieved: 0, prior_cited: 0 },
  forecast_comparisons: [
    {
      period: "2027FY",
      scope: "consolidated",
      scope_label: "연결",
      comparable: true,
      dispersion: {},
      rows: [
        { broker: "가", metrics: { revenue: { value: 20 }, operating_profit: { value: -10 } } },
        { broker: "나", metrics: { revenue: { value: 60 }, operating_profit: { value: 10 } } },
      ],
    },
  ],
});
w.matchMedia = () => ({ matches: true });
w.HTMLDialogElement.prototype.showModal = function () {
  this.setAttribute("open", "");
};
w.HTMLDialogElement.prototype.close = function () {
  this.removeAttribute("open");
};
w.addEventListener("error", (e) => errors.push(e.message));
w.fetch = async (url, options) => {
  assert(!options?.method || options.method === "GET");
  requests.push(url);
  const p = new URL(url, "https://research.example");
  let data;
  if (p.pathname === "/api/workspace")
    data = { month: "2026-12", months: ["2026-12"], companies, stats: { companies: 2, analyses: 2 } };
  else if (p.pathname.startsWith("/api/companies/")) data = detail(p.pathname.split("/").at(-1));
  else if (p.pathname.endsWith("/options"))
    data = { companies: [companies[0]], brokers: [], reports: 1, chunks: 2, semantic_search: false };
  else if (p.pathname.endsWith("/search")) data = { mode: "text", total: 0, reports: 0, items: [] };
  else throw Error("Unexpected request " + url);
  return { ok: true, json: async () => data };
};
const wait = async (fn) => {
  for (let i = 0; i < 100; i++) {
    if (fn()) return;
    await new Promise((r) => setTimeout(r, 10));
  }
  throw Error("UI wait timed out");
};
const click = (selector) => d.querySelector(selector).click();
(async () => {
  require("./load.cjs")(w);
  await wait(() => d.querySelector("#main h1"));
  assert.equal(d.querySelector(".thesis > p").textContent, text);
  assert.equal(d.querySelector(".summary-conclusion").textContent, "매출은 1.5조원으로 증가했다.");
  const sort = d.querySelector("#company-sort");
  sort.value = "reports";
  sort.dispatchEvent(new w.Event("change"));
  assert.equal(d.querySelector(".company-item").dataset.company, "402340");
  click("#reset-company-filters");
  assert.equal(sort.value, "default");
  assert.equal(d.querySelectorAll(".export-menu a").length, 4);
  click(".export-menu summary");
  d.body.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  assert(!d.querySelector(".export-menu").open);
  click("[data-price-mode=offset]");
  assert.deepEqual(
    [...d.querySelectorAll(".target-bar .value")].map((el) => el.textContent),
    ["+20.0%", "-20.0%"],
  );
  assert.equal(d.querySelector(".bar.below").style.left, "0%");
  click(".target-bar");
  assert.equal(d.querySelector(".selected-broker").dataset.brokerName, "A증권");
  assert.equal(d.activeElement, d.querySelector(".selected-broker"));
  click("#tab-insights");
  click(".expand-summary");
  assert(d.querySelector(".thesis.expanded"));
  click(".favorite-toggle");
  assert.deepEqual(JSON.parse(w.localStorage.getItem("research-desk.favorites.v1")), ["005930"]);
  click("[data-coverage=saved]");
  assert.equal(d.querySelectorAll(".company-item").length, 1);
  click(".favorite-toggle");
  assert.equal(d.querySelectorAll(".company-item").length, 0);
  click("[data-coverage=all]");
  assert.equal(d.querySelectorAll(".company-item").length, 2);
  click("#tab-forecasts");
  assert.equal(d.querySelector(".bar-fill.loss").style.left, "0%");
  assert.equal(d.querySelector(".bar-fill:not(.loss)").style.left, "50%");
  const metric = d.querySelector("#f-metric");
  metric.value = "revenue";
  metric.dispatchEvent(new w.Event("change", { bubbles: true }));
  assert(d.querySelector("figcaption").textContent.includes("매출액"));
  assert(!d.querySelector(".forecast-comparison").textContent.includes("영업이익"));
  assert.equal(d.querySelectorAll(".bar-fill.loss").length, 0);
  click("#tab-insights");
  assert(d.querySelector(".data-freshness").textContent.includes("분석 자료 기준일 2026.12.10"));
  click("#company-picker-toggle");
  assert.equal(d.querySelector("#company-picker-toggle").getAttribute("aria-expanded"), "true");
  assert.equal(d.activeElement.id, "company-search");
  click('[data-company="402340"]');
  await wait(() => d.querySelector("#main h1")?.textContent === "SK스퀘어");
  assert.equal(d.querySelector("#company-picker-toggle").getAttribute("aria-expanded"), "false");
  assert.equal(d.querySelector("#selected-company-name").textContent, "SK스퀘어");
  click("#company-picker-toggle");
  d.querySelector("#company-search").dispatchEvent(
    new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
  );
  assert.equal(d.querySelector("#company-picker-toggle").getAttribute("aria-expanded"), "false");
  assert.equal(d.activeElement.id, "company-picker-toggle");
  click("[data-paragraph]");
  assert.equal(d.querySelector(".full-text p").textContent, text);
  assert.equal(d.querySelectorAll("#source-content .source-card").length, 2);
  assert(!d.querySelector("#source-content 원문"), "Original text must be escaped");
  click("[data-close-dialog]");
  click("[data-sources]");
  assert.equal(d.querySelector(".evidence-context h3").textContent, "성장과 수익성");
  click("[data-close-dialog]");
  click("#tab-sources");
  click("[data-search-company]");
  await wait(
    () =>
      requests.some((r) => r.includes("/search?")) &&
      d.querySelector("#vector-results").getAttribute("aria-busy") === "false",
  );
  const lastSearch = () =>
    new URL(requests.filter((r) => r.includes("/search?")).at(-1), "https://research.example");
  assert.equal(
    lastSearch().searchParams.get("company"),
    "402340",
    "Unindexed companies must not silently search every company",
  );
  assert.equal(d.querySelector("#vector-company").value, "402340");
  assert(d.querySelector("#vector-scope").textContent.includes("SK스퀘어"));
  click("#refresh");
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(
    d.querySelector("#vector-company").value,
    "402340",
    "Refreshing options preserves an unindexed company",
  );
  d.querySelector("#vector-query").value = "수요";
  d.querySelector("#vector-form").dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(lastSearch().searchParams.get("company"), "402340");
  click("[data-research-company]");
  await wait(
    () => !d.querySelector("#research-view").hidden && d.querySelector("#main h1")?.textContent === "SK스퀘어",
  );
  d.querySelector("#sector").value = "반도체";
  d.querySelector("#sector").dispatchEvent(new w.Event("change", { bubbles: true }));
  assert(!d.querySelector("#reset-company-filters").hidden);
  click("#refresh");
  await wait(() => !d.querySelector("#refresh").disabled && d.querySelector("#main h1"));
  assert.equal(d.querySelector("#sector").value, "반도체");
  click("#reset-company-filters");
  assert.equal(d.querySelector("#sector").value, "");
  assert(d.querySelector("#reset-company-filters").hidden);
  assert.deepEqual(errors, []);
  console.log(
    "Navigation: mobile picker, full summary, evidence context, scoped search, empty corpus and filter refresh passed.",
  );
})()
  .catch((e) => {
    console.error(e);
    process.exitCode = 1;
  })
  .finally(() => w.close());
