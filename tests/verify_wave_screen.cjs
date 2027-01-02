/** 只处理隔离测试生成的终端流，核对实际可见行。无需启动 Electron。 */
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { Terminal } = require(path.join(process.env.SYNAPSE_TEST_NODE_MODULES, "@xterm/xterm"));

function create() {
  return new Terminal({ cols: 145, rows: 48, allowProposedApi: true });
}

function write(terminal, bytes) {
  if (!bytes.length) return Promise.resolve();
  return new Promise(resolve => terminal.write(bytes, resolve));
}

function visible(terminal, needle) {
  const buffer = terminal.buffer.active;
  const lines = [];
  for (let row = 0; row < terminal.rows; row++) {
    const line = buffer.getLine(buffer.viewportY + row);
    if (line?.translateToString(true).includes(needle)) lines.push(row + 1);
  }
  return lines;
}

function inspect(terminal, answer, draft) {
  return { answer: visible(terminal, answer), draft: visible(terminal, draft) };
}

async function verify({ before, answered, stable, other, answer, draft }) {
  const current = create(), reopened = create(), neighbour = create();
  try {
    const old = Buffer.from(before, "base64");
    const first = Buffer.from(answered, "base64");
    const full = Buffer.from(stable, "base64");
    assert(first.subarray(0, old.length).equals(old));
    assert(full.subarray(0, first.length).equals(first));
    await write(current, old);
    const baseline = inspect(current, answer, draft);
    assert.equal(baseline.answer.length, 0);
    assert.equal(baseline.draft.length, 1);

    await write(current, first.subarray(old.length));
    const reply = inspect(current, answer, draft);
    await write(current, full.subarray(first.length));
    const settled = inspect(current, answer, draft);
    await write(reopened, full);
    const fresh = inspect(reopened, answer, draft);
    for (const view of [reply, settled, fresh]) {
      assert.equal(view.answer.length, 1, "visible_answer_missing_or_ambiguous");
      assert.equal(view.draft.length, 1, "visible_draft_changed");
    }
    await write(neighbour, Buffer.from(other, "base64"));
    const otherView = inspect(neighbour, answer, draft);
    assert.deepEqual(otherView, { answer: [], draft: [] });

    // 负对照只清空内存副本。历史中含有答案时，可见区仍可能已经没有答案。
    assert(full.includes(answer));
    await write(reopened, Buffer.from("\x1b[2J\x1b[H"));
    const cleared = inspect(reopened, answer, draft);
    assert.deepEqual(cleared.answer, []);
    console.log(JSON.stringify({ baseline, reply, settled, fresh, otherView, cleared }));
  } finally {
    current.dispose();
    reopened.dispose();
    neighbour.dispose();
  }
}

verify(JSON.parse(fs.readFileSync(0, "utf8"))).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
