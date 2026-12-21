// Shared by the optional checks against a running local reader with saved reports.
const assert = require("assert/strict");
const fs = require("fs");
const http = require("http");
const path = require("path");
const { JSDOM } = require("jsdom");

const root = path.resolve(__dirname, "../..");
const base = "http://127.0.0.1:8501";
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

module.exports = function reader(query, timeout = 10000) {
  const dom = new JSDOM(fs.readFileSync(path.join(root, "web/index.html"), "utf8"), {
    url: base + "/?" + query,
    runScripts: "outside-only",
    pretendToBeVisual: true,
  });
  const w = dom.window;
  const d = w.document;
  const errors = [];
  const requests = [];
  w.fetch = (url) => {
    assert(url.startsWith("/api/"), url);
    requests.push(url);
    return new Promise((resolve, reject) => {
      http.get(new URL(url, base), (res) => {
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (chunk) => (body += chunk));
        res.on("end", () =>
          resolve({ ok: res.statusCode < 400, status: res.statusCode, json: async () => JSON.parse(body) }),
        );
      }).on("error", reject);
    });
  };
  w.HTMLDialogElement.prototype.showModal = function () {
    this.setAttribute("open", "");
  };
  w.HTMLDialogElement.prototype.close = function () {
    this.removeAttribute("open");
  };
  w.addEventListener("error", (event) => errors.push(event.message));

  async function until(predicate) {
    const deadline = Date.now() + timeout;
    while (!predicate()) {
      if (Date.now() > deadline) throw Error("UI timeout: " + d.body.textContent.slice(0, 200));
      await sleep(50);
    }
  }

  function click(selector) {
    const element = d.querySelector(selector);
    assert(element, selector);
    element.click();
  }

  return { dom, w, d, errors, requests, until, click, base, sleep };
};
