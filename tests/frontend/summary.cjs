const { JSDOM } = require("jsdom");
const fs = require("fs"),
  path = require("path"),
  assert = require("assert/strict");
const root = path.resolve(__dirname, "../..");
const dom = new JSDOM(fs.readFileSync(path.join(root, "web/index.html"), "utf8"), {
  runScripts: "outside-only",
});
const w = dom.window,
  d = w.document;
require("./load.cjs")(
  w,
  `
  window.reportTable = reportTable;
  window.show = (detail, workspace) => {
    state.detail = detail;
    state.workspace = workspace;
    renderDetail();
  };
`,
);
const text =
  "메모리 가격과 HBM 확대가 실적을 이끈다. 다른 사업부는 원가 부담이 남아 있다. 출하 회복과 이익 지속성이 확인 조건이다.";
const detail = {
  code: "005930",
  company: "삼성전자",
  month: "2026-12",
  status: "COMPLETE",
  through: "2026-12-10",
  lead_index: 1,
  lead_label: "종합 의견",
  paragraphs: [
    {
      section: "핵심 요약",
      heading: "이전 요약",
      text: "A증권은 개선을, B증권은 원가 부담을 설명했다.",
      source_ids: ["a", "b"],
    },
    { section: "핵심 요약", heading: "메모리 성장과 이익 지속성", text, source_ids: ["a", "b"] },
  ],
  sources: { a: { broker: "A증권", report_id: "a" }, b: { broker: "B증권", report_id: "b" } },
  targets: {},
  brokers: [],
  reports: [],
  exports: [],
  forecasts: [],
};
w.show(detail, { companies: [{ code: "005930", sector: "반도체" }] });
assert.equal(
  d.querySelector(".thesis p").textContent,
  text,
  "The limiting condition must not be truncated after two sentences",
);
assert.equal(d.querySelector(".thesis h2").textContent, "메모리 성장과 이익 지속성");
assert.equal(d.querySelector(".thesis [data-sources]").dataset.sources, "1");
assert.equal(d.querySelector(".thesis [data-paragraph]").dataset.paragraph, "1");
assert(!d.querySelector(".thesis").textContent.includes("A증권은"));
assert(!d.querySelector(".price-controls"));
assert(d.querySelector(".actions [data-print]"));
const container = d.createElement("div");
container.innerHTML = w.reportTable(
  [{ company: "삼성전자", stock_code: "005930", broker: "삼성증권", title: "<img src=x> 삼성 실적" }],
  false,
  "삼성",
);
assert.equal(container.querySelectorAll("mark").length, 3);
assert.equal(container.querySelector("img"), null);
dom.window.close();
console.log("Summary UI: selected integrated paragraph, all sentences and source links passed.");
