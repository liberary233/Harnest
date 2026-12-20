const assert = require("node:assert/strict"),
  fs = require("node:fs"),
  vm = require("node:vm");
const src = fs.readFileSync(require.resolve("../web/app.js"), "utf8");
const ctx = vm.createContext({
  console,
  state: { roomDetail: { room: { id: "room", repo_path: "project" } } },
});
ctx.window = ctx;
for (const file of [
  "katex/katex",
  "chat/markdown-it.umd",
  "chat/markdown-it-footnote",
  "chat/highlight",
])
  vm.runInContext(
    fs.readFileSync(
      require.resolve("../web/assets/" + file + ".min.js"),
      "utf8",
    ),
    ctx,
  );
vm.runInContext(
  src.slice(
    src.indexOf("  function escapeHtml"),
    src.indexOf("  function formatTime"),
  ) +
    src.slice(
      src.indexOf("  const mentionKinds"),
      src.indexOf("  async function copyText"),
    ),
  ctx,
);
function render(text) {
  ctx.input = text;
  return vm.runInContext("renderMarkdown(input,1)", ctx, { timeout: 1000 });
}
for (const [name, kind] of [["gpt", "gpt"], ["Codex", "gpt"], ["CLAUDE", "claude"],
  ["gemini", "gemini"], ["agy", "gemini"], ["everyone", "all"]]) {
  assert.equal(render("请 `@" + name + "` 处理"), render("请 @" + name + " 处理"));
  assert.match(render("`@" + name + "`"), new RegExp("mention-" + kind));
}
for (const code of ["@gpt/tools", "echo @gpt", "@gpt-4", "@unknown", "user@gpt.com"]) {
  assert.equal(render("`" + code + "`").trim(), "<p><code>" + code + "</code></p>");
}
assert.doesNotMatch(render("```text\n@gpt\n```"), /mention-gpt/);

for (const [input, re] of [
  ["```python title=test\nprint(1)\n```", /hljs/],
  ["```c#\nx\n```", /md-code/],
  ["| a | b |\n|---|---|\n| `x|y` | 42 |", /<td>42/],
  ["- outer\n  - inner", /<li>outer\s*<ul>/],
  ["- [x] done", /checked/],
  ["~~x~~", /<s>x/],
  ["3. item", /start="3"/],
  ["**$x^2$**", /katex/],
  ["$$\nx^2\n$$", /katex-display/],
  ["`$x$`", /<code>\$x\$/],
  ["[a](file:///repo/f.png)", /data-file/],
  ["[x](https://example.org/a_(b))", /a_\(b\)"/],
  ["<script>alert(1)</script>", /&lt;script/],
  ["[^1]\n\n[^1]: note", /footnote-ref/],
])
  assert.match(render(input), re, input);
assert(!render("[a](javascript:alert(1))").includes("href="));
if (!process.stdin.isTTY && process.argv.includes("--replay")) {
  let data = "";
  process.stdin.setEncoding("utf8");
  process.stdin.on("data", (chunk) => (data += chunk));
  process.stdin.on("end", () => {
    const rows = JSON.parse(data);
    for (const row of rows) assert(render(row).length || !row.trim());
    console.log("replayed", rows.length);
  });
}
