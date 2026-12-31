// Horncall in the status bar. Every action is one CLI call with an argv array (no shell).
'use strict';
const vscode = require('vscode');
const { execFile } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const logic = require('./logic');
const { translator } = require('./strings');

const REFRESH_MS = 30000;
let item;
let t;
let status = null;
let problem = 'loading';
let pending = null;
let serveTerminal = null;
let tasksItem = null;

function setting(name) {
  // Machine scope: a workspace cannot point us at its own program.
  const found = vscode.workspace.getConfiguration('horncall').inspect(name);
  return (found && found.globalValue) || '';
}

// Written by `setup`: the Python and the folder of the `approver` package it was installed from.
function savedPaths() {
  try {
    return JSON.parse(fs.readFileSync(path.join(__dirname, 'paths.json'), 'utf8'));
  } catch (_) {
    return null;
  }
}

function defaultDirs(env, home) {
  const dirs = [path.join(logic.appDir(env, home, process.platform), 'plugin')];
  // Installed only as a Claude Code plugin: its cached copy, newest version first.
  const claude = env.CLAUDE_CONFIG_DIR || path.join(home, '.claude');
  const cache = path.join(claude, 'plugins', 'cache', 'horncall', 'horncall');
  try {
    for (const v of logic.newestFirst(fs.readdirSync(cache))) dirs.push(path.join(cache, v, 'plugin'));
  } catch (_) { /* no such install */ }
  return dirs;
}

function findCli() {
  const env = process.env;
  const home = os.homedir();
  const saved = savedPaths();
  const python = logic.choosePython(setting('python'), saved,
    logic.venvPython(env, home, process.platform), fs.existsSync);
  const dirs = logic.savedDirs(setting('pluginDir'), saved, defaultDirs(env, home));
  const dir = dirs.find((d) => fs.existsSync(path.join(d, 'approver', '__main__.py')));
  return dir && fs.existsSync(python) ? { python, dir } : null;
}

function cliEnv(cli) {
  return { PYTHONPATH: cli.dir, PYTHONIOENCODING: 'utf-8' };
}

function run(args, timeout = 20000) {
  return new Promise((resolve) => {
    const cli = findCli();
    if (!cli) return resolve({ missing: true, code: 1, out: '', err: '' });
    // cwd is the program's own folder, never the workspace: `python -m` imports from the working directory.
    execFile(cli.python, ['-m', 'approver', ...args],
      { cwd: cli.dir, env: { ...process.env, ...cliEnv(cli) }, timeout, windowsHide: true, encoding: 'utf8' },
      (error, out, err) => resolve({ code: error ? (typeof error.code === 'number' ? error.code : 1) : 0, out, err }));
  });
}

function currentFolder() {
  const editor = vscode.window.activeTextEditor;
  const folder = (editor && vscode.workspace.getWorkspaceFolder(editor.document.uri))
    || (vscode.workspace.workspaceFolders || [])[0];
  return folder && folder.uri.scheme === 'file' ? folder.uri.fsPath : null;
}

async function readStatus() {
  const result = await run(logic.argv.status(currentFolder()));
  if (result.missing) {
    status = null;
    problem = 'missing';
  } else {
    try {
      status = JSON.parse(result.out);
      problem = null;
    } catch (_) {
      status = null;
      problem = /unrecognized arguments/.test(result.err) ? 'old' : 'error';
    }
  }
  draw();
}

function refresh() {
  if (!pending) pending = readStatus().finally(() => { pending = null; });
  return pending;
}

function time(seconds) {
  return seconds ? new Date(seconds * 1000).toLocaleString() : t('never');
}

function stateLine() {
  const why = logic.reason(status, problem);
  return t(why, status && status.paused_until ? time(status.paused_until) : '');
}

function draw() {
  item.color = new vscode.ThemeColor(logic.COLORS[logic.colorOf(logic.reason(status, problem))]);
  const lines = ['Horncall' + (status && status.device ? ` - ${status.device}` : ''), stateLine()];
  if (status && status.paired) lines.push(`${t('serve')}: ${t(status.serve_running ? 'running' : 'stopped')}`);
  item.tooltip = lines.join('\n');
  const why = logic.tasksReason(status);
  tasksItem.text = `$(broadcast) ${t('tasks')}`;
  tasksItem.color = new vscode.ThemeColor(logic.COLORS[logic.tasksColorOf(why)]);
  tasksItem.tooltip = `Horncall - ${t('tasks')}\n${t(why)}`;
}

// A click on the second item does the one thing it is missing; otherwise it opens the menu.
async function tasksClick() {
  await refresh();
  if (!vscode.workspace.isTrusted || !status || !status.paired) return menu();
  const why = logic.tasksReason(status);
  if (why === 'tasksOff') return startServe();
  if (why === 'tasksNotHere') return allowFolder(status.folder.path);
  return menu();
}

async function act(args, timeout) {
  const result = await run(args, timeout);
  const text = (result.out || result.err || '').trim();
  if (result.code !== 0) vscode.window.showErrorMessage(t('failed', result.missing ? t('missing') : text.slice(-400)));
  if (pending) await pending; // a refresh started before the action shows the old state
  await refresh();
  return result.code === 0 ? text : null;
}

async function confirm(message, detail, button) {
  return (await vscode.window.showWarningMessage(message, { modal: true, detail }, button)) === button;
}

async function allowFolder(folder) {
  const ai = await vscode.window.showQuickPick(status.supported_ais, { placeHolder: t('chooseAi') });
  if (!ai) return;
  const name = path.basename(folder);
  let detail = t('fullPath', folder);
  const others = status.phone_ais.includes(ai) ? [] : status.folders.filter((f) => f.ais.includes(ai));
  if (others.length) detail += '\n' + t('alsoOpens', ai, others.map((f) => f.name).join(', '));
  if (!(await confirm(t('confirmAllow', name, ai), detail, t('allowButton')))) return;
  if (await act(logic.argv.allowDir(folder, ai)) !== null) await act(logic.argv.allowAi(ai));
}

async function removeFolder(entry) {
  if (await confirm(t('confirmRemove', entry.name), t('fullPath', entry.path), t('removeButton'))) {
    await act(logic.argv.remove(entry.id));
  }
}

async function chooseRemote() {
  const picks = [{ label: t('remoteOff'), minutes: 0 },
    ...[5, 15, 30, 60, 120].map((m) => ({ label: t('minutes', m), minutes: m }))];
  const pick = await vscode.window.showQuickPick(picks, { placeHolder: t('remote') });
  if (!pick) return;
  if (!pick.minutes) await act(['remote', 'off']);
  else if (await act(['remote', 'wait', String(pick.minutes)]) !== null) await act(['remote', 'on']);
}

async function showAgents() {
  const picks = status.agents.map((a) => ({
    label: a.name,
    description: t(!a.installed ? 'notConnected' : a.broken ? 'brokenAgent' : 'connected'),
    detail: a.last_seen ? time(a.last_seen) : undefined,
    agent: a,
  }));
  const pick = await vscode.window.showQuickPick(picks, { placeHolder: t('agents') });
  if (!pick || (pick.agent.installed && !pick.agent.broken)) return;
  // A broken Claude plugin is repaired by `setup`, not by adding settings.json hooks next to it.
  if (pick.agent.how.includes('plugin')) return;
  if (!(await confirm(t('confirmInstall', pick.label), '', t('connectButton')))) return;
  const out = await act(['install', pick.label]);
  if (out) vscode.window.showInformationMessage(out);
}

function showPhones() {
  const picks = status.phones.map((p) => ({ label: p.key, description: t('lastSeen', time(p.last_seen)) }));
  return vscode.window.showQuickPick(picks.length ? picks : [{ label: t('noPhones') }], { placeHolder: t('phones') });
}

async function sendTest() {
  const out = await vscode.window.withProgress(
    { location: vscode.ProgressLocation.Notification, title: t('testing') }, () => act(['test', '--timeout', '60'], 90000));
  if (out) vscode.window.showInformationMessage(out.split('\n').pop());
}

function terminal(name, args) {
  const cli = findCli();
  if (!cli) return null;
  const made = vscode.window.createTerminal({ name, shellPath: cli.python, shellArgs: args, cwd: cli.dir, env: cliEnv(cli) });
  made.show();
  return made;
}

function statusTerminal() {
  // The prompt keeps the terminal open after the status is printed.
  terminal('Horncall status',
    ['-c', 'import sys; from approver.cli import main; main(["status"]); input(sys.argv[1])', t('pressEnter')]);
}

function startServe() {
  serveTerminal = terminal('Horncall serve', ['-m', 'approver', 'serve']);
  setTimeout(refresh, 3000);
}

function stopServe() {
  if (serveTerminal) serveTerminal.dispose(); // only the one this window started
  serveTerminal = null;
  setTimeout(refresh, 1500);
}

function menuItems() {
  const items = [{ label: stateLine(), run: refresh }];
  const add = (label, run, description) => items.push({ label, run, description });
  const section = (label) => items.push({ label, kind: vscode.QuickPickItemKind.Separator });
  if (!vscode.workspace.isTrusted) {
    add(t('untrusted'), () => {});
    return items;
  }
  if (!status) {
    add(t('refresh'), refresh);
    return items;
  }
  if (status.paired) {
    add(status.mode === 'on' ? t('turnOff') : t('turnOn'), () => act([status.mode === 'on' ? 'off' : 'on']));
    add(t('remote'), chooseRemote, status.remote ? t('minutes', status.remote_wait_min) : t('remoteOff'));
    const folder = status.folder;
    if (folder) {
      section(t('thisFolder'));
      const entry = folder.entry;
      const name = path.basename(folder.path);
      if (entry) {
        add(t('allowed', name, entry.ais.join(', ')), refresh, entry.path);
        add(t('removeFolder'), () => removeFolder(entry), entry.name);
        add(t('resumable', folder.resumable), refresh);
      } else {
        add(t('notAllowed', name), refresh);
        add(t('allow'), () => allowFolder(folder.path));
      }
    }
    section('serve');
    if (!status.serve_running) add(t('serveStart'), startServe);
    else if (serveTerminal) add(t('serveStop'), stopServe);
    else add(t('serveElsewhere'), refresh);
    section('');
    add(t('phones'), showPhones, String(status.phones.length));
    add(t('test'), sendTest);
  }
  add(t('agents'), showAgents);
  add(t('terminal'), statusTerminal);
  return items;
}

async function menu() {
  await refresh();
  const title = 'Horncall' + (status && status.device ? ` - ${status.device}` : '');
  const pick = await vscode.window.showQuickPick(menuItems(), { title });
  if (pick) await pick.run();
}

function activate(context) {
  t = translator(vscode.env.language);
  item = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 50);
  item.text = '$(megaphone) Horncall';
  item.command = 'horncall.menu';
  tasksItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 49);
  tasksItem.command = 'horncall.tasks';
  draw();
  item.show();
  tasksItem.show();
  const timer = setInterval(() => { if (vscode.window.state.focused) refresh(); }, REFRESH_MS);
  context.subscriptions.push(item, tasksItem,
    vscode.commands.registerCommand('horncall.tasks', tasksClick),
    vscode.commands.registerCommand('horncall.menu', menu),
    vscode.window.onDidChangeWindowState((s) => { if (s.focused) refresh(); }),
    vscode.window.onDidCloseTerminal((closed) => {
      if (closed === serveTerminal) {
        serveTerminal = null;
        refresh();
      }
    }),
    { dispose: () => clearInterval(timer) });
  refresh();
}

function deactivate() {}

module.exports = { activate, deactivate };
