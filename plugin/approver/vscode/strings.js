'use strict';
// Polish only for a Polish VS Code; everything else gets English. Source stays ASCII (escapes).
const en = {
  loading: 'checking...', on: 'Working: requests go to the phone', off: 'Off: the AI asks on this PC',
  paused: 'Paused: nothing goes to the phone until {0}', unpaired: 'Not paired with a phone',
  unreachable: 'Server unreachable', broken: 'A hook is broken (run setup)', nohooks: 'No AI is connected',
  missing: 'Horncall or its Python is missing', old: 'This Horncall is too old for the status bar: update it',
  error: 'Could not read the state',
  untrusted: 'Untrusted workspace: actions are disabled', turnOn: 'Turn on (send to the phone)',
  turnOff: 'Turn off (ask on this PC)', remote: 'Wait for the next instruction', remoteOff: 'off',
  minutes: '{0} min', thisFolder: 'This folder', allowed: '{0}: allowed for the phone ({1})',
  notAllowed: '{0}: not allowed for the phone', allow: 'Allow this folder for the phone...',
  removeFolder: 'Remove the phone\'s access', chooseAi: 'Which AI may the phone use here?', allowButton: 'Allow',
  removeButton: 'Remove', confirmAllow: 'Allow the phone to start {1} in the folder "{0}"?', fullPath: 'Folder: {0}',
  alsoOpens: '{0} also becomes available to the phone in these allowed folders: {1}',
  confirmRemove: 'Remove the phone\'s access to the folder "{0}"?',
  resumable: 'Chats to resume here: {0}', serveStart: 'Start serve (in a terminal)', serveStop: 'Stop serve',
  serveElsewhere: 'serve is running (started outside this window)', serve: 'serve',
  running: 'running', stopped: 'stopped', agents: 'AI integrations', connected: 'connected', brokenAgent: 'broken',
  notConnected: 'not connected', confirmInstall: 'Add the Horncall hook to {0}? This changes its settings.',
  connectButton: 'Connect', phones: 'Paired phones', noPhones: 'No trusted phone yet',
  lastSeen: 'last answer {0}', never: 'never', test: 'Send a test request', testing: 'Answer the test on the phone...',
  terminal: 'Open the status terminal', refresh: 'Refresh', pressEnter: 'Press Enter to close',
  failed: 'Horncall: {0}',
  tasks: 'Tasks', tasksOn: 'On: the phone can start and resume chats',
  tasksOff: 'Off: the phone cannot start or resume chats. Click to start.',
  tasksNotHere: 'On, but this folder is not allowed for the phone. Click to allow it.',
};
const pl = {
  loading: 'sprawdzam...', on: 'Dzia\u0142a: pro\u015bby id\u0105 na telefon',
  off: 'Wy\u0142\u0105czone: AI pyta na tym komputerze', paused: 'Pauza: nic nie idzie na telefon do {0}',
  unpaired: 'Brak sparowanego telefonu', unreachable: 'Serwer nieosi\u0105galny',
  broken: 'Zepsuty hook (uruchom setup)', nohooks: '\u017badne AI nie jest pod\u0142\u0105czone',
  missing: 'Brak Horncalla albo jego Pythona', old: 'Ten Horncall jest za stary dla paska stanu: zaktualizuj',
  error: 'Nie mo\u017cna odczyta\u0107 stanu',
  untrusted: 'Niezaufany obszar roboczy: akcje wy\u0142\u0105czone', turnOn: 'W\u0142\u0105cz (wysy\u0142aj na telefon)',
  turnOff: 'Wy\u0142\u0105cz (pytaj na tym komputerze)', remote: 'Czekanie na kolejne polecenie',
  remoteOff: 'wy\u0142\u0105czone', minutes: '{0} min', thisFolder: 'Bie\u017c\u0105cy folder',
  allowed: '{0}: dozwolony dla telefonu ({1})', notAllowed: '{0}: niedozwolony dla telefonu',
  allow: 'Dozw\u00f3l na ten folder z telefonu...', removeFolder: 'Cofnij dost\u0119p z telefonu',
  chooseAi: 'Kt\u00f3rego AI mo\u017ce tu u\u017cywa\u0107 telefon?', allowButton: 'Dozw\u00f3l',
  removeButton: 'Cofnij', confirmAllow: 'Pozwoli\u0107 telefonowi uruchamia\u0107 {1} w folderze "{0}"?',
  fullPath: 'Folder: {0}', alsoOpens: '{0} stanie si\u0119 te\u017c dost\u0119pne z telefonu w folderach: {1}',
  confirmRemove: 'Cofn\u0105\u0107 telefonowi dost\u0119p do folderu "{0}"?',
  resumable: 'Czaty do wznowienia w tym folderze: {0}', serveStart: 'Uruchom serve (w terminalu)',
  serveStop: 'Zatrzymaj serve', serveElsewhere: 'serve dzia\u0142a (uruchomiony poza tym oknem)', serve: 'serve',
  running: 'dzia\u0142a', stopped: 'zatrzymany', agents: 'Integracje z AI', connected: 'pod\u0142\u0105czone',
  brokenAgent: 'zepsute', notConnected: 'niepod\u0142\u0105czone',
  confirmInstall: 'Doda\u0107 hook Horncalla do {0}? To zmienia jego ustawienia.', connectButton: 'Pod\u0142\u0105cz',
  phones: 'Sparowane telefony', noPhones: 'Nie ma jeszcze zaufanego telefonu', lastSeen: 'ostatnia odpowied\u017a {0}',
  never: 'nigdy', test: 'Wy\u015blij test', testing: 'Odpowiedz na test w telefonie...',
  terminal: 'Otw\u00f3rz terminal ze stanem', refresh: 'Od\u015bwie\u017c', pressEnter: 'Enter zamyka',
  failed: 'Horncall: {0}',
  tasks: 'Zadania', tasksOn: 'W\u0142\u0105czone: telefon mo\u017ce uruchamia\u0107 i wznawia\u0107 czaty',
  tasksOff: 'Wy\u0142\u0105czone: telefon nie mo\u017ce uruchamia\u0107 ani wznawia\u0107. Kliknij, aby w\u0142\u0105czy\u0107.',
  tasksNotHere: 'W\u0142\u0105czone, ale ten folder nie jest dozwolony dla telefonu. Kliknij, aby doda\u0107.',
};

function translator(language) {
  const table = String(language || '').toLowerCase().startsWith('pl') ? pl : en;
  return (key, ...args) => (table[key] || en[key] || key).replace(/\{(\d)\}/g, (_, i) => String(args[Number(i)]));
}

module.exports = { translator, en, pl };
