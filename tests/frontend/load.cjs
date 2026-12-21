// Use the same order as the browser. Unit tests can omit application startup.
const fs = require("node:fs");
const path = require("node:path");

module.exports = function load(window, setup = null) {
  const scripts = Array.from(window.document.querySelectorAll("script[src]"))
    .map((tag) =>
      tag
        .getAttribute("src")
        .split("?")[0]
        .replace(/^\/assets\//, ""),
    )
    .filter((name) => setup === null || name !== "js/app.js")
    .map((name) => fs.readFileSync(path.join(__dirname, "../../web", name), "utf8"));
  if (!scripts.length) throw new Error("Missing frontend scripts in index.html");
  window.eval([...scripts, setup || ""].join("\n"));
};
