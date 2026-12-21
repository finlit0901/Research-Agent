// Semantic search must be an explicit query-only POST; browsing stays free.
const { JSDOM } = require("jsdom"),
  fs = require("fs"),
  path = require("path"),
  assert = require("assert/strict");
const root = path.resolve(__dirname, "../..");
const dom = new JSDOM(fs.readFileSync(path.join(root, "web/index.html"), "utf8"), {
  url: "https://example.org/?view=vector",
  runScripts: "outside-only",
  pretendToBeVisual: true,
});
const w = dom.window,
  d = w.document,
  requests = [],
  errors = [];
let fail = false;
w.HTMLDialogElement.prototype.showModal = function () {
  this.setAttribute("open", "");
};
w.HTMLDialogElement.prototype.close = function () {
  this.removeAttribute("open");
};
w.addEventListener("error", (e) => errors.push(e.message));
const card = {
  id: "x",
  text: "첨단 메모리의 공급이 제한되고 있다.",
  page: 1,
  similarity: 0.72,
  report: {
    id: "r",
    company: "기업",
    broker: "증권사",
    title: "공급 점검",
    published: "2026-12-01",
    url: "https://example.org/a.pdf",
  },
};
w.fetch = async (url, opts = {}) => {
  requests.push({ url, opts });
  let data;
  if (url.startsWith("/api/workspace"))
    data = { month: "2026-12", months: [], companies: [], stats: { companies: 0, analyses: 0 } };
  else if (url.endsWith("/options"))
    data = { companies: [], brokers: [], chunks: 1, reports: 1, semantic_search: true };
  else if (url.endsWith("/semantic-search")) {
    assert.equal(opts.method, "POST");
    const body = JSON.parse(opts.body);
    assert(!("start" in body));
    assert.equal(body.q, "고성능 메모리 수급은 어떨까");
    if (fail) return { ok: false, json: async () => ({ detail: "의미 검색 연결 실패" }) };
    data = { mode: "semantic", items: [card], reports: 1, total: 1, limit: 12, paid_calls: 1 };
  } else if (url.includes("/search?"))
    data = { mode: "stored_text", items: [{ ...card, similarity: null }], reports: 1, total: 1, limit: 12 };
  else throw Error("Unexpected URL " + url);
  return { ok: true, json: async () => data };
};
const wait = async (fn) => {
  for (let i = 0; i < 100; i++) {
    if (fn()) return;
    await new Promise((r) => setTimeout(r, 10));
  }
  throw Error("timeout");
};
const click = (s) => d.querySelector(s).click();
(async () => {
  require("./load.cjs")(w);
  await wait(() => d.querySelector(".vector-card"));
  assert(!requests.some((r) => r.opts.method === "POST"));
  d.querySelector("#vector-query").value = "고성능 메모리 수급은 어떨까";
  d.querySelector("#vector-query").dispatchEvent(new w.Event("input", { bubbles: true }));
  assert(!requests.some((r) => r.opts.method === "POST"));
  click("#vector-form button[type=submit]");
  await wait(() => d.querySelector(".vector-score"));
  assert(d.querySelector("#vector-count").textContent.includes("유사도순"));
  assert(d.querySelector("#vector-result-title").textContent.includes("의미 검색"));
  assert(!d.querySelector("#vector-result-note").hidden);
  const paid = requests.filter((r) => r.opts.method === "POST").length;
  click("input[value=keyword]");
  assert.equal(
    requests.filter((r) => r.opts.method === "POST").length,
    paid,
    "Switching mode must not call the API",
  );
  click("#vector-form button[type=submit]");
  await wait(() => d.querySelector("#vector-result-title").textContent.includes("단어 검색"));
  assert.equal(requests.filter((r) => r.opts.method === "POST").length, paid);
  assert(!d.querySelector(".vector-score"));
  fail = true;
  click("input[value=semantic]");
  click("#vector-form button[type=submit]");
  await wait(() => d.querySelector("[data-vector-keyword]"));
  assert(!d.querySelector("#vector-form button[type=submit]").disabled);
  click("[data-vector-keyword]");
  await wait(() => d.querySelector(".vector-card"));
  assert.equal(d.querySelector("input[name=search-mode]:checked").value, "keyword");
  assert.deepEqual(errors, []);
  console.log(
    "Semantic UI: explicit POST, no typing calls, ranked labels, keyword switch and failure fallback passed.",
  );
})()
  .catch((e) => {
    console.error(e);
    process.exitCode = 1;
  })
  .finally(() => w.close());
