// Pure logic of the status bar item: no VS Code API here, so a plain node script can test it.
'use strict';
const path = require('path');

const COLORS = { blue: 'charts.blue', grey: 'disabledForeground', yellow: 'charts.yellow' };

// problem: null | 'missing' (no Python or add-on) | 'old' (no `status --json`) | 'error' | 'loading'
function reason(status, problem) {
  if (problem === 'loading') return 'loading';
  if (problem || !status) return problem || 'error';
  if (!status.paired) return 'unpaired';
  if (status.mode === 'off') return 'off';
  if (status.mode === 'paused') return 'paused';
  if (status.reachable === false) return 'unreachable';
  const installed = (status.agents || []).filter((a) => a.installed);
  if (installed.some((a) => a.broken)) return 'broken';
  if (!installed.length) return 'nohooks';
  return 'on';
}

function colorOf(why) {
  if (why === 'on') return 'blue';
  if (why === 'off' || why === 'paused' || why === 'loading') return 'grey';
  return 'yellow';
}

// The second item: can the phone start and resume chats (`serve`)? Yellow: it can, but not in this folder.
function tasksReason(status) {
  if (!status || !status.paired || !status.serve_running) return 'tasksOff';
  const entry = status.folder && status.folder.entry;
  // Allowed means: at least one AI of this folder is also switched on for the phone.
  const usable = entry && entry.ais.some((ai) => (status.phone_ais || []).includes(ai));
  if (status.folder && !usable) return 'tasksNotHere';
  return 'tasksOn';
}

function tasksColorOf(why) {
  if (why === 'tasksOn') return 'blue';
  return why === 'tasksNotHere' ? 'yellow' : 'grey';
}

// Where the Horncall data folder and program are: the same places the hooks use (approver_launcher.py).
function homeDir(env, home) {
  return env.HORNCALL_HOME || env.ZUGZUG_HOME || path.join(home, '.horncall');
}

function appDir(env, home, platform) {
  if (env.HORNCALL_APP_DIR) return env.HORNCALL_APP_DIR;
  if (platform === 'win32') return path.join(env.LOCALAPPDATA || path.join(home, 'AppData', 'Local'), 'Horncall', 'app');
  if (platform === 'darwin') return path.join(home, 'Library', 'Application Support', 'Horncall', 'app');
  return path.join(env.XDG_DATA_HOME || path.join(home, '.local', 'share'), 'horncall', 'app');
}

function venvPython(env, home, platform) {
  const venv = path.join(homeDir(env, home), 'venv');
  return platform === 'win32' ? path.join(venv, 'Scripts', 'python.exe') : path.join(venv, 'bin', 'python');
}

// Newest first by version number ("0.10.0" after "0.9.1").
// What `setup` wrote next to the extension (paths.json) is used only while the path exists; a setting wins.
function choosePython(setting, saved, fallback, exists) {
  if (setting) return setting;
  return saved && saved.python && exists(saved.python) ? saved.python : fallback;
}

function savedDirs(setting, saved, defaults) {
  if (setting) return [setting];
  return saved && saved.pluginDir ? [saved.pluginDir, ...defaults] : defaults;
}

function newestFirst(versions) {
  return [...versions].sort((a, b) => b.localeCompare(a, 'en', { numeric: true }));
}

// The CLI calls behind the menu, as argv lists. There is deliberately no way to pass --auto.
const argv = {
  status: (folder) => ['status', '--json', ...(folder ? ['--folder', folder] : [])],
  allowDir: (folder, ai) => ['serve', 'allow-dir', folder, '--ai', ai],
  allowAi: (ai) => ['serve', 'allow-ai', ai],
  remove: (id) => ['serve', 'remove', id],
};

module.exports = { COLORS, reason, colorOf, tasksReason, tasksColorOf, homeDir, appDir, venvPython, choosePython, savedDirs, newestFirst, argv };
