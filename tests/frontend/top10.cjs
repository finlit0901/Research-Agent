const assert = require("assert/strict");
const fs = require("fs");
const path = require("path");
const data = path.resolve(__dirname, "../../data");
const current = path.join(data, "runs/top10/2026-12/manifest.json");
const legacy = path.join(data, "top10/2026-12/manifest.json");
const manifest = JSON.parse(fs.readFileSync(fs.existsSync(current) ? current : legacy, "utf8"));
const { dom, w, d, errors, until, click } = require("./live.cjs")(
  "month=2026-12&company=005930", 15000,
);

(async () => {
  require("./load.cjs")(w);
  await until(() => d.querySelector("#main h1"));
  assert.equal(d.querySelectorAll(".market-rank").length, 10);
  for (const company of manifest.companies) {
    const saved = await (await w.fetch(`/api/companies/${company.stock_code}?month=2026-12`)).json();
    click(`[data-company="${company.stock_code}"]`);
    await until(() => d.querySelector("#main h1")?.textContent === company.company);
    assert(d.querySelector(".thesis h2"));
    assert(d.querySelector('.actions a[href*="export"]'));
    assert(d.querySelector(".data-freshness").textContent.includes("최근 발행"));
    assert(d.querySelector('.actions a[href*="appendix_pdf"]'));
    const revisions = d.querySelector(".estimate-revisions");
    assert(revisions && revisions.textContent.includes("예상 영업이익"));
    const revisionRows = [...revisions.querySelectorAll(".estimate-card")];
    assert.equal(
      revisionRows.length,
      saved.comparison_review.revisions.filter((r) => r.metric === "operating_profit").length,
    );
    assert(revisionRows.every((row) => !row.textContent.includes("하향") && !row.textContent.includes("상향")));
    if (company.stock_code === "005930") {
      assert(revisionRows[0].querySelector("h3").textContent.includes("삼성전자 2026년 예상 영업이익"));
      assert(revisionRows[0].textContent.includes("2026년 1~12월 전체"));
      assert(revisionRows[0].textContent.includes("2026.07.30 당시 예상"));
      assert(revisionRows[0].textContent.includes("2026.10.29 당시 예상"));
      assert(revisionRows[0].textContent.includes("391.854조원"));
      assert(revisionRows[0].textContent.includes("4.895조원 적은 금액"));
      assert(revisionRows[0].textContent.includes("-1.25%"));
      assert(!revisionRows[0].querySelector(".estimate-sources").open);
      assert(!revisionRows[0].querySelector(".estimate-timeline").textContent.includes("등록"));
    }
    if (manifest.collection[company.stock_code].current.length === 0) {
      assert([...d.querySelectorAll(".info-strip")].some((e) => e.textContent.includes("당월 신규 0건")));
      assert(d.querySelector(".card-heading").textContent.includes("최근 자료 기준"));
    }
    click('[data-tab="brokers"]');
    assert(d.querySelectorAll("#tab-panel tbody tr").length >= 2);
    click('[data-tab="forecasts"]');
    const selectedPeriod = d.querySelector("#f-period").value;
    const expectedGroups = saved.forecast_comparisons.filter(
      (g) => !selectedPeriod || g.period === selectedPeriod,
    );
    assert.equal(d.querySelectorAll(".forecast-comparison").length, expectedGroups.length);
    if (expectedGroups.length)
      assert(d.querySelector(".forecast-comparison").textContent.includes("영업이익률"));
    else assert(d.querySelector("#forecast-table .empty").textContent.includes("실적 추정치"));
    assert(!d.querySelector("#forecast-table").textContent.includes("추출값"));
    if (d.querySelector("[data-financial]")) {
      click("[data-financial]");
      assert(d.querySelector("#source-content img.financial-source").src.includes("/financial-source?"));
      click("[data-close-dialog]");
    }
    assert.equal(d.querySelectorAll(".detail-tabs [role=tab]").length, 4);
    assert(!d.querySelector('[data-tab="quality"], .review-status, .verification-panel'));
    click('[data-tab="sources"]');
    assert.equal(d.querySelectorAll("#tab-panel tbody tr").length, saved.reports.length);
    click("[data-sources]");
    assert(d.querySelectorAll("#source-content .source-card").length > 0);
    click("[data-close-dialog]");
  }
  assert.equal(errors.length, 0, errors.join("\n"));
  console.log(
    "10 companies: navigation, evidence periods, broker comparisons, public tabs, citation dialogs and export links passed.",
  );
  dom.window.close();
})().catch((e) => {
  console.error(e);
  dom.window.close();
  process.exitCode = 1;
});
