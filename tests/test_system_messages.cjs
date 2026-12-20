const assert = require("node:assert/strict");
const fs = require("node:fs");
const src = fs.readFileSync(require.resolve("../web/app.js"), "utf8");
const render = new Function(
  src.slice(src.indexOf("  function compactError"), src.indexOf("  function formatTime")) +
  src.slice(src.indexOf("  function systemMessage"), src.indexOf("  function highlightContent")) +
  "return systemMessage;"
)();
const token = "a".repeat(32);
const message = "后台任务 syj / " + token + "（LoopMap） 已退出，退出码 1。请核对输出。";
const html = render([message, "### 触发详情", "```", "error", "```", "### 节点 GPU 快照", "`gpu 0`",
  "### 最新日志尾部 (`~/job.log`)", "```", "first", "  <script>bad()</script>", "```"].join("\r\n"));
assert.match(html, /job-exit failed/);
assert.match(html, /<strong>LoopMap<\/strong>/);
assert.match(html, /最新日志尾部 · 2 行/);
assert.equal(html.match(/<details/g).length, 3);
assert.match(html, /first\n  &lt;script&gt;/);
assert.doesNotMatch(html, /<script>|###|```/);
assert.match(render(message.replace("退出码 1","退出码 0")), /job-exit ok/);
assert.match(render("通知"), /msg-system-pill/);
assert.match(render("a\nb"), /msg-system-card/);
assert.match(render("x".repeat(150)), /msg-system-card/);
assert.match(render("⚠️ 调用失败：RESOURCE_EXHAUSTED\nmore"), /429/);
