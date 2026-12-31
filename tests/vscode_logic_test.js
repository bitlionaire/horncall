'use strict';
const assert = require('assert');
const logic = require('../plugin/approver/vscode/logic');
const { translator, en, pl } = require('../plugin/approver/vscode/strings');

const agent = (broken, installed = true) => ({ installed, broken });
const base = { paired: true, mode: 'on', reachable: true, agents: [agent(false), agent(true, false)] };
const color = (status, problem = null) => logic.colorOf(logic.reason(status, problem));

assert.strictEqual(color(base), 'blue');
assert.strictEqual(color({ ...base, mode: 'off' }), 'grey');
assert.strictEqual(color({ ...base, mode: 'paused' }), 'grey');
assert.strictEqual(color({ ...base, paired: false }), 'yellow');
assert.strictEqual(color({ ...base, reachable: false }), 'yellow');
assert.strictEqual(color({ ...base, agents: [agent(true)] }), 'yellow');
assert.strictEqual(color({ ...base, agents: [] }), 'yellow');
for (const problem of ['missing', 'old', 'error']) assert.strictEqual(color(null, problem), 'yellow');
assert.strictEqual(color(null, 'loading'), 'grey');

assert.ok(!Object.values(logic.argv).some((make) => make('x', 'claude').includes('--auto')));
assert.deepStrictEqual(logic.argv.status(null), ['status', '--json']);
assert.deepStrictEqual(logic.newestFirst(['0.9.0', '0.10.0', '0.8.1']), ['0.10.0', '0.9.0', '0.8.1']);

assert.deepStrictEqual(Object.keys(pl).sort(), Object.keys(en).sort());
assert.strictEqual(translator('pl')('minutes', 5), '5 min');
assert.strictEqual(translator('de')('off'), en.off);
for (const why of ['loading', 'on', 'off', 'paused', 'unpaired', 'unreachable', 'broken', 'nohooks', 'missing', 'old', 'error']) {
  assert.ok(en[why], why);
}
const tasks = (status) => logic.tasksColorOf(logic.tasksReason(status));
assert.strictEqual(tasks(null), 'grey');
assert.strictEqual(tasks({ ...base, serve_running: false }), 'grey');
assert.strictEqual(tasks({ ...base, serve_running: true }), 'blue');
assert.strictEqual(tasks({ ...base, serve_running: true, folder: { entry: null } }), 'yellow');
const here = { ...base, serve_running: true, folder: { entry: { ais: ['claude'] } } };
assert.strictEqual(tasks({ ...here, phone_ais: ['claude'] }), 'blue');
assert.strictEqual(tasks({ ...here, phone_ais: ['codex'] }), 'yellow');
for (const why of ['tasksOn', 'tasksOff', 'tasksNotHere']) assert.ok(en[why] && pl[why], why);
console.log('ok');

// paths.json: used while the paths exist, ignored when stale; a setting wins.
const there = (p) => p === 'saved-python';
assert.strictEqual(logic.choosePython('', { python: 'saved-python' }, 'venv', there), 'saved-python');
assert.strictEqual(logic.choosePython('', { python: 'gone' }, 'venv', there), 'venv');
assert.strictEqual(logic.choosePython('', null, 'venv', there), 'venv');
assert.strictEqual(logic.choosePython('mine', { python: 'saved-python' }, 'venv', there), 'mine');
assert.deepStrictEqual(logic.savedDirs('', { pluginDir: 'saved' }, ['app']), ['saved', 'app']);
assert.deepStrictEqual(logic.savedDirs('', null, ['app']), ['app']);
assert.deepStrictEqual(logic.savedDirs('mine', { pluginDir: 'saved' }, ['app']), ['mine']);
