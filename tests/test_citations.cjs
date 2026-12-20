const assert = require("node:assert/strict");
const src = require("node:fs").readFileSync(require.resolve("../web/app.js"), "utf8");
const display = require("node:vm").runInNewContext(
  src.slice(src.indexOf("  function displayAgentText"), src.indexOf("  function renderMarkdown")) +
  "\ndisplayAgentText"
);
const cite = "\uE200cite\uE202turn387554view1\uE202turn896489view0\uE202turn482516search1\uE201";
const body = "说明。".repeat(1000) + "[来源](https://example.org)";
for (let i = 0; i <= cite.length; i++)
  assert.equal(display("gpt", body + cite.slice(0, i)), body);
assert.equal(display("gpt", cite + body + cite + "\n继续"), body + "\n继续");
assert.equal(display("human", cite), cite);
assert.equal(display("gpt", "turn387554view1"), "turn387554view1");
