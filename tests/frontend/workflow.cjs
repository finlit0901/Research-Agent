// Pure DOM regression: no server, browser, or model calls.
const { JSDOM } = require("jsdom");
const fs = require("fs");
const path = require("path");
const assert = require("assert/strict");
const dom = new JSDOM(fs.readFileSync(path.join(__dirname, "../../web/index.html"), "utf8"), {
  runScripts: "outside-only",
});
const w = dom.window, d = w.document;
require("./load.cjs")(w, "window.reader = {state, validTab, renderDetail, renderTab};");
const { state, validTab, renderDetail, renderTab } = w.reader;
assert.equal(validTab("quality"), "insights");
assert(!d.querySelector('script[src*="verification"]'));
state.workspace = { companies: [{ code: "005930" }] };
state.tab = validTab("quality");
state.detail = {
  company: "삼성전자", code: "005930", month: "2026-12",
  reports: [], brokers: [], exports: [], targets: { count: 0 },
  status: "REVIEW_REQUIRED",
  paragraphs: [{ heading: "실적 전망", text: "전망을 유지했다.", source_ids: [] }],
  sources: {}, forecasts: [{ fiscal_period: "2026Q4", value: 98765, source_check: {status: "unconfirmed"} }],
  quality: {
    verification: { status: "REVIEW_REQUIRED", issues: [{status: "conflict"}] },
    steps: [{ node: "ReextractTables", retry: 1 }],
  },
};
renderDetail();
const tabs = [...d.querySelectorAll(".detail-tabs button")].map((el) => el.dataset.tab);
assert.deepEqual(tabs, ["insights", "brokers", "forecasts", "sources"]);
for (state.tab of tabs) {
  renderTab();
  assert.equal(d.querySelector("#tab-panel").getAttribute("aria-labelledby"), "tab-" + state.tab);
  assert(!d.querySelector(".verification-panel, .review-status, [data-tab=quality]"));
  assert.doesNotMatch(d.querySelector("main").textContent, /검증|검토 항목|원문 불일치|추출값|LangGraph|98,765/);
  if (state.tab === "forecasts") {
    assert(d.querySelector(".forecast-filters").hidden);
    assert(d.querySelector("#forecast-table .empty [data-tab=sources]"));
  }
}
console.log("Public reader: four tabs, legacy link fallback, no diagnostics or unchecked forecasts.");
state.detail.reports = [
  { role: "CURRENT", title: "기업 전망", broker: "가증권", published: "2026-12-03" },
  { role: "INDUSTRY", title: "반도체 업황", broker: "나증권", published: "2026-12-02" },
];
state.tab = "sources";
renderTab();
const text = d.querySelector("#tab-panel").textContent;
assert.match(text, /이번 달 1건 · 과거 자료 0건 · 산업 참고 1건/);
assert.match(text, /반도체 업황/);
dom.window.close();
