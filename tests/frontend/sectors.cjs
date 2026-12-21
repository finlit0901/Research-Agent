// The same company classification must drive labels and intersecting sidebar filters.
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
d.querySelector("#sector").innerHTML =
  '<option value="">전체 업종</option><option>반도체와반도체장비</option><option>은행</option>';
require("./load.cjs")(
  w,
  `
state.code = '005930';
state.workspace = {companies:[
  {code:'005930',name:'삼성전자',rank:1,sector:'반도체와반도체장비',current_reports:0,ready:true,sector_source:'네이버 증권 업종',sector_checked_at:'2026-12-14'},
  {code:'000660',name:'SK하이닉스',rank:2,sector:'반도체와반도체장비',current_reports:0,ready:true},
  {code:'105560',name:'KB금융',rank:9,sector:'은행',current_reports:0,ready:true},
  {code:'042700',name:'한미반도체',rank:null,sector:'반도체와반도체장비',current_reports:2,ready:false}
]};
window.render = renderCompanies;
window.topTen = () => {state.coverage='top10';renderCompanies();};
`,
);
w.render();
assert.equal(d.querySelectorAll(".company-sector").length, 4);
assert(d.querySelector('[data-company="005930"] .company-sector').title.includes("네이버 증권 업종"));
assert(d.querySelector('[data-company="005930"] .doc-count').textContent.includes("당월 0건"));
d.querySelector("#sector").value = "반도체와반도체장비";
w.render();
assert.equal(d.querySelectorAll("[data-company]").length, 3);
w.topTen();
assert.deepEqual(
  [...d.querySelectorAll("[data-company]")].map((el) => el.dataset.company),
  ["005930", "000660"],
);
d.querySelector("#sector").value = "은행";
w.render();
assert.equal(d.querySelector("[data-company]").dataset.company, "105560");
d.querySelector("#company-search").value = "삼성전자";
w.render();
assert(d.querySelector(".search-empty"));
dom.window.close();
console.log("Company sectors: labels, source, zero-current history and combined filters passed.");
