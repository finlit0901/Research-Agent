const assert = require("assert/strict");
const { dom, w, d, errors, until, click, base, sleep, requests } = require("./live.cjs")(
  "view=vector", 30000,
);

const idle = () => d.querySelector("#vector-results").getAttribute("aria-busy") === "false";
function search(q) {
  d.querySelector("#vector-query").value = q;
  d.querySelector("#vector-form").dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
}
(async () => {
  require("./load.cjs")(w);
  await until(() => d.querySelector(".vector-card") && idle());
  assert(d.querySelector("#month").hidden);
  assert(!d.querySelector("#vector-view").hidden);
  assert(d.title.startsWith("원문 검색"));
  assert(d.querySelector("#vector-inventory").textContent.includes("34,449"));
  const countBeforeTyping = requests.length;
  d.querySelector("#vector-query").value = "HBM";
  d.querySelector("#vector-query").dispatchEvent(new w.Event("input", { bubbles: true }));
  await sleep(300);
  assert.equal(
    requests.filter((x) => x.startsWith("/api/vector-library/search")).length,
    1,
    "Typing must not start a query",
  );
  search("HBM");
  await until(() => idle() && d.querySelector(".vector-card mark"));
  assert([...d.querySelectorAll(".vector-card mark")].every((x) => x.textContent.toLowerCase() === "hbm"));
  assert(requests.length > countBeforeTyping);
  search("HBM 수요");
  await until(() => idle() && d.querySelector(".vector-card mark"));
  for (const card of d.querySelectorAll(".vector-card")) {
    const visibleTerms = [...card.querySelectorAll(".vector-excerpt mark")].map((x) =>
      x.textContent.toLowerCase(),
    );
    assert(
      visibleTerms.includes("hbm") && visibleTerms.includes("수요"),
      "Both terms must appear in the visible excerpts, even far below the chunk start",
    );
  }
  d.querySelector("#vector-company").value = "005930";
  search("HBM");
  await until(
    () => idle() && [...d.querySelectorAll(".vector-company")].every((x) => x.textContent === "삼성전자"),
  );
  assert(d.querySelectorAll(".vector-card").length > 0);
  click("[data-vector-context]");
  await until(() => d.querySelector(".vector-context-text"));
  assert(d.querySelector("#source-content a").href.includes("#page="));
  assert(d.querySelector("#source-content details").textContent.includes("research_v1_"));
  assert(
    d.querySelector(".vector-context-selection mark.is-current"),
    "Open the selected chunk at its first search match",
  );
  const counter = d.querySelector("#vector-context-counter").textContent;
  click('[data-vector-match="1"]');
  if (d.querySelectorAll(".vector-context-text mark").length > 1)
    assert.notEqual(d.querySelector("#vector-context-counter").textContent, counter);
  click('[data-vector-match="-1"]');
  assert.equal(d.querySelector("#vector-context-counter").textContent, counter);
  click("[data-close-dialog]");
  click("[data-vector-similar]");
  await until(() => idle() && !d.querySelector("#vector-seed").hidden);
  assert(d.querySelectorAll(".vector-score").length > 0);
  assert(!d.querySelector("#vector-pagination button"));
  assert(
    !new URL(requests.filter((x) => x.startsWith("/api/vector-library/search")).at(-1), base).searchParams.has(
      "q",
    ),
  );
  click("[data-vector-back]");
  await until(() => idle() && d.querySelector("#vector-seed").hidden && d.querySelector(".vector-card mark"));
  click("[data-vector-reset]");
  await until(() => idle() && d.querySelector("#vector-pagination span"));
  click('[data-vector-page="2"]');
  await until(() => idle() && d.querySelector("#vector-pagination span")?.textContent.startsWith("2 /"));
  search("<img src=x onerror=alert(1)>");
  await until(() => idle() && d.querySelector("#vector-results .empty"));
  assert(!d.querySelector("#vector-result-title img"), "Search terms are rendered as text");
  // Long PDF chunks must reveal distant matches without synthesizing a sentence
  // between them. Source HTML and regex metacharacters must remain literal text.
  const realFetch = w.fetch;
  const sourceText =
    "앞부분의 관련 없는 목차입니다. ".repeat(60) +
    "\nHBM 공급이 늘어난다. <img src=x onerror=alert(1)>\n" +
    "다른 사업의 장기 전망이다. ".repeat(60) +
    "\n수요 회복은 고객사 투자에 달려 있다. C++ 활용.\n";
  const fixture = {
    id: "long-chunk",
    text: sourceText,
    page: 4,
    report: {
      title: "긴 원문",
      company: "테스트 기업",
      broker: "테스트 증권",
      published: "2026-12-10",
      url: "/api/reports/fixture/pdf",
    },
  };
  w.fetch = (path) =>
    path.startsWith("/api/vector-library/search")
      ? Promise.resolve({
          ok: true,
          json: async () => ({ mode: "stored_text", items: [fixture], total: 1, reports: 1, limit: 12 }),
        })
      : path.startsWith("/api/vector-library/chunks/")
        ? Promise.resolve({
            ok: true,
            json: async () => ({
              ...fixture,
              context: "이전 수요 설명.\n" + sourceText + "\n다음 문맥.",
              context_available: true,
              collection: "fixture",
            }),
          })
        : realFetch(path);
  search("HBM 수요");
  await until(() => idle() && d.querySelector(".vector-card h3")?.textContent === "긴 원문");
  assert.equal(d.querySelectorAll(".vector-excerpt").length, 2);
  assert(d.querySelector(".vector-excerpt-note").textContent.includes("서로 다른 위치"));
  assert(d.querySelector(".vector-excerpt").textContent.includes("HBM 공급이 늘어난다."));
  assert(
    !d.querySelector(".vector-excerpt").textContent.includes("앞부분의 관련 없는 목차입니다. ".repeat(20)),
  );
  assert(!d.querySelector(".vector-card img"), "PDF text must not execute as markup");
  click("[data-vector-context]");
  await until(() => d.querySelector(".vector-context-text"));
  assert(
    d.querySelector(".vector-context-selection mark.is-current"),
    "Start inside the selected passage, not an earlier neighbor match",
  );
  assert.equal(d.querySelectorAll(".vector-context-text mark").length, 3);
  assert(!d.querySelector(".vector-context-text img"));
  click("[data-close-dialog]");
  search("C++ 수요");
  await until(() => idle() && d.querySelector("#vector-result-title").textContent.includes("C++"));
  assert([...d.querySelectorAll(".vector-excerpt mark")].some((x) => x.textContent === "C++"));
  search("");
  await until(() => idle() && !d.querySelector(".vector-excerpt mark"));
  click("[data-vector-context]");
  await until(() => d.querySelector(".vector-context-text"));
  assert(!d.querySelector("#vector-context-counter"));
  assert(d.querySelector(".vector-context-selection"));
  click("[data-close-dialog]");
  // Force responses out of order: an earlier slow query must never overwrite the latest.
  const pending = [];
  w.fetch = (path) =>
    path.startsWith("/api/vector-library/search")
      ? new Promise((resolve) => pending.push(resolve))
      : realFetch(path);
  search("first");
  search("second");
  const response = (label) => ({
    ok: true,
    json: async () => ({ mode: "stored_text", items: [], total: 0, reports: 0, limit: 12, label }),
  });
  pending[1](response("second"));
  await until(idle);
  pending[0](response("first"));
  await sleep(50);
  assert(d.querySelector("#vector-result-title").textContent.includes("second"));
  w.fetch = async () => ({ ok: false, json: async () => ({ detail: "조회 실패 테스트" }) });
  search("error");
  await until(() => idle() && d.querySelector("[data-vector-retry]"));
  assert(d.querySelector("#vector-results").textContent.includes("조회 실패 테스트"));
  w.fetch = realFetch;
  click('[data-view="research"]');
  assert(!d.querySelector("#month").hidden);
  assert.equal(errors.length, 0, errors.join("\n"));
  console.log(
    "Stored vector explorer: real corpus, keyword/filters, context/PDF, existing-vector similarity, pagination, escaping, stale responses and errors passed.",
  );
  dom.window.close();
})().catch((e) => {
  console.error(e);
  dom.window.close();
  process.exitCode = 1;
});
