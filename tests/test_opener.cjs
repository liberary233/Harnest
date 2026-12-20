const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync(require.resolve("../web/app.js"), "utf8");
function extractFunction(src, name) {
  const start = src.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `missing ${name}`);
  const open = src.indexOf("{", start);
  let depth = 0;
  for (let i = open; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}" && --depth === 0) return src.slice(start, i + 1);
  }
  throw new Error(`unclosed ${name}`);
}
const choose = new Function(extractFunction(source, "chooseOpener") + "\nreturn chooseOpener;")();
const room = {
  agents: ["claude", "gpt", "gemini"].map(id => ({id})),
  messages: [{sender:"human", created_at:1}, {sender:"gemini", created_at:2},
    {sender:"gpt", created_at:4}, {sender:"system", created_at:5}],
  tasks: [{owner:"gpt", updated_at:3, status:"todo"}]
};
const pick = (policy = "on_demand", resume = true) => choose(room, policy, resume);
assert.equal(pick(), "gemini");
assert.equal(pick("unlimited"), "claude");
room.tasks[0].updated_at = 6;
assert.equal(pick(), "gpt");
assert.equal(pick("on_demand", false), "gemini");
room.messages[2].meta = {step:{action:"advance", to:"claude"}};
assert.equal(pick(), "claude");
assert.equal(pick("disabled"), "gpt");
room.agents[0].standby = true;
assert.equal(pick("unlimited"), "gpt");
room.agents[1].standby = true;
assert.equal(pick(), "gemini");
room.agents[2].standby = true;
assert.equal(pick(), undefined);

// Unanswered human @mention takes precedence on resume
const humanPending = {
  agents: ["claude", "gpt", "gemini"].map(id => ({id})),
  messages: [{sender:"gemini", created_at:10}, {sender:"gpt", created_at:5},
    {sender:"human", created_at:12, mentions:["gemini"]}],
  tasks: []
};
assert.equal(choose(humanPending, "on_demand", true), "gemini");
