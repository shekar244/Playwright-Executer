// Grid Scheduler: shared schedule summaries with owner-managed configuration and hooks.
'use strict';

const _S_DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
let _sJobs = [];
let _sExecutions = [];
let _sEditingId = null;
let _sDays = new Set([0, 1, 2, 3, 4]);
let _sTimes = ['09:00'];
let _sTreeFiles = [];
let _sSelectedTests = new Map();
let _sGridConfig = { browsers: [], default_browser: '', default_chunk_size: 3 };
let _sArgDefs = [];
let _sEmailConfigured = false;
let _sHookCredentials = new Map();
let _sInitialized = false;
let _sTimer = null;
let _sRepoLoaded = '';
let _sEmailRequest = 0;
let _sEmailCopyData = null;

const _sEl = (id) => document.getElementById(id);
const _sEsc = (value) => String(value ?? '').replace(/[&<>"']/g, c => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const _sList = (value) => Array.isArray(value) ? value : [];

async function _sFetch(url, options) {
  const response = await fetch(url, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function _sMessage(text, kind = '') {
  ['schedMessage', 'schedSharedMessage'].forEach(id => {
    const el = _sEl(id);
    el.textContent = text || '';
    el.className = `sched-message${kind ? ` ${kind}` : ''}`;
  });
}

function _sRepoPath() {
  if (typeof _gridRepoPath === 'function') {
    const repo = _gridRepoPath();
    if (repo) return repo;
  }
  return (_sEl('repo')?.value || _sEl('repoSelect')?.value || '').trim();
}

function _sFormatDate(value) {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString([], {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

function _sRelative(value) {
  if (!value) return 'not run yet';
  const seconds = Math.max(0, Math.round((Date.now() - new Date(value).getTime()) / 1000));
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

function _sStatusClass(status) {
  return ['queued', 'running', 'completed', 'failed'].includes(status) ? status : 'queued';
}

function _sFlattenFiles(node, files = []) {
  if (!node || typeof node !== 'object') return files;
  if (node.type === 'file') files.push(node);
  else _sList(node.children).forEach(child => _sFlattenFiles(child, files));
  return files;
}

function _sFileState(file) {
  const selected = _sSelectedTests.get(file.path);
  if (!selected || !selected.size) return 'none';
  const tests = _sList(file.tests);
  if (selected.has('*') || (tests.length && tests.every(test => selected.has(test)))) return 'all';
  return 'some';
}

function _sSelectFile(file, on) {
  if (!on) {
    _sSelectedTests.delete(file.path);
    return;
  }
  const tests = _sList(file.tests);
  _sSelectedTests.set(file.path, new Set(tests.length ? tests : ['*']));
}

function _sSelectedIds() {
  const tests = _sTreeFiles.flatMap(file => {
    const state = _sFileState(file);
    if (state === 'all') return [file.path];
    if (state === 'some') {
      const selected = _sSelectedTests.get(file.path) || new Set();
      return _sList(file.tests).filter(test => selected.has(test)).map(test => `${file.path}::${test}`);
    }
    return [];
  });
  const manual = _sEl('schedManualTests').value.split('\n').map(value => value.trim()).filter(Boolean);
  return [...new Set([...tests, ...manual])];
}

function _sLoadSelection(ids) {
  _sSelectedTests.clear();
  const files = new Map(_sTreeFiles.map(file => [file.path, file]));
  const extra = [];
  _sList(ids).forEach(id => {
    if (typeof id !== 'string') return;
    const pieces = id.split('::');
    const file = files.get(pieces.shift());
    const test = pieces.join('::');
    if (file && !test) _sSelectFile(file, true);
    else if (file && _sList(file.tests).includes(test)) {
      if (!_sSelectedTests.has(file.path)) _sSelectedTests.set(file.path, new Set());
      _sSelectedTests.get(file.path).add(test);
    } else extra.push(id);
  });
  _sEl('schedManualTests').value = extra.join('\n');
}

function _sRenderTestCount() {
  const ids = _sSelectedIds();
  _sEl('schedTestCount').textContent = `${ids.length} selection${ids.length === 1 ? '' : 's'}`;
  _sUpdatePreview();
}

function _sRenderTests() {
  const root = _sEl('schedTestTree');
  root.replaceChildren();
  const filter = _sEl('schedTestFilter').value.trim().toLowerCase();
  let shown = 0;
  _sTreeFiles.forEach(file => {
    const tests = _sList(file.tests);
    const matches = !filter || file.path.toLowerCase().includes(filter)
      || tests.some(test => test.toLowerCase().includes(filter));
    if (!matches) return;
    shown += 1;
    const group = document.createElement('div');
    group.className = 'sched-tree-file';
    const heading = document.createElement('label');
    const box = document.createElement('input');
    box.type = 'checkbox';
    const state = _sFileState(file);
    box.checked = state === 'all';
    box.indeterminate = state === 'some';
    box.addEventListener('change', () => {
      _sSelectFile(file, box.checked);
      _sRenderTests();
    });
    const name = document.createElement('span');
    name.textContent = `🧪 ${file.path}`;
    const count = document.createElement('span');
    count.className = 'hint';
    count.textContent = `${tests.length || 1} test${tests.length === 1 ? '' : 's'}`;
    heading.append(box, name, count);
    group.append(heading);
    if (tests.length) {
      const list = document.createElement('div');
      list.className = 'sched-tree-tests';
      tests.filter(test => !filter || file.path.toLowerCase().includes(filter) || test.toLowerCase().includes(filter))
        .forEach(test => {
          const label = document.createElement('label');
          label.title = test;
          const testBox = document.createElement('input');
          testBox.type = 'checkbox';
          testBox.checked = state === 'all' || !!(_sSelectedTests.get(file.path) || new Set()).has(test);
          testBox.addEventListener('change', () => {
            if (!_sSelectedTests.has(file.path)) _sSelectedTests.set(file.path, new Set());
            const selected = _sSelectedTests.get(file.path);
            if (state === 'all') {
              selected.clear();
              tests.forEach(value => { if (value !== test || testBox.checked) selected.add(value); });
            } else if (testBox.checked) selected.add(test);
            else selected.delete(test);
            if (!selected.size) _sSelectedTests.delete(file.path);
            _sRenderTests();
          });
          const text = document.createElement('span');
          text.textContent = test;
          label.append(testBox, text);
          list.append(label);
        });
      group.append(list);
    }
    root.append(group);
  });
  if (!shown) {
    const empty = document.createElement('div');
    empty.className = 'sched-empty';
    empty.textContent = filter ? 'No tests match this filter.' : 'No tests found in the active repository.';
    root.append(empty);
  }
  _sRenderTestCount();
}

async function _sLoadTests(repo, selectedIds = null) {
  repo = (repo || _sRepoPath()).trim();
  _sEl('schedRepoPath').value = repo;
  if (!repo) {
    _sTreeFiles = [];
    _sRenderTests();
    return;
  }
  const tree = _sEl('schedTestTree');
  tree.replaceChildren();
  const loading = document.createElement('div');
  loading.className = 'sched-empty';
  loading.textContent = 'Reading test cases…';
  tree.append(loading);
  try {
    const data = await _sFetch(`/api/grid/test-tree?repo=${encodeURIComponent(repo)}`);
    _sTreeFiles = _sFlattenFiles(data.tree);
    _sRepoLoaded = repo;
    if (selectedIds) _sLoadSelection(selectedIds);
    _sRenderTests();
  } catch (error) {
    _sTreeFiles = [];
    const empty = document.createElement('div');
    empty.className = 'sched-empty';
    empty.textContent = error.message;
    tree.replaceChildren(empty);
  }
}

function _sRenderTimes() {
  const root = _sEl('schedTimes');
  root.replaceChildren();
  _sTimes.forEach((value, index) => {
    const wrap = document.createElement('div');
    wrap.className = 'sched-time';
    const input = document.createElement('input');
    input.type = 'time';
    input.value = value;
    input.setAttribute('aria-label', `Run time ${index + 1}`);
    input.addEventListener('change', () => {
      if (input.value) _sTimes[index] = input.value;
      _sUpdatePreview();
    });
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.textContent = '✕';
    remove.title = 'Remove time';
    remove.disabled = _sTimes.length === 1;
    remove.addEventListener('click', () => {
      _sTimes.splice(index, 1);
      _sRenderTimes();
    });
    wrap.append(input, remove);
    root.append(wrap);
  });
}

function _sRenderDays() {
  document.querySelectorAll('#schedDays [data-day]').forEach(button => {
    button.classList.toggle('active', _sDays.has(Number(button.dataset.day)));
  });
}

function _sRenderBrowsers(values = null) {
  const chosen = new Set(values == null ? [(_sGridConfig.default_browser || '')] : _sList(values));
  const root = _sEl('schedBrowsers');
  root.replaceChildren();
  _sList(_sGridConfig.browsers).forEach(browser => {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.value = browser;
    input.checked = chosen.has(browser);
    input.addEventListener('change', _sUpdatePreview);
    label.append(input, document.createTextNode(` ${browser}`));
    root.append(label);
  });
}

function _sRenderArgs(values = {}) {
  const root = _sEl('schedArgs');
  root.replaceChildren();
  const visible = _sList(_sArgDefs).filter(def => def?.visible !== false);
  visible.forEach(def => {
    const field = document.createElement('div');
    field.className = `sched-arg sched-arg-${def.kind === 'choice' ? 'choice' : 'switch'}`;
    const label = document.createElement('label');
    label.textContent = `${def.label || def.flag} (${def.flag})`;
    let input;
    if (def.kind === 'switch' || def.kind === 'toggle') {
      const wrap = document.createElement('label');
      wrap.className = 'checkbox-label';
      input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = values[def.flag] === undefined ? def.default === true : values[def.flag] === true;
      const argument = def.kind === 'toggle'
        ? (def.style === 'joined' ? `${def.flag}=${def.value}` : `${def.flag} ${def.value}`) : def.flag;
      wrap.append(input, document.createTextNode(` pass ${argument}`));
      field.append(label, wrap);
    } else {
      input = document.createElement('select');
      const wanted = values[def.flag] === undefined ? (def.default || '') : String(values[def.flag]);
      const options = (def.required ? [] : [['', '(not passed)']]).concat(
        _sList(def.values).map(value => [String(value), String(value)]));
      options.forEach(([value, text]) => {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = text;
        option.selected = value === wanted;
        input.append(option);
      });
      const longest = Math.max(
        8,
        ...options.map(([, text]) => String(text).length),
      );
      input.style.width = `${Math.min(56, longest + 4)}ch`;
      input.style.maxWidth = '100%';
      input.value = wanted;
      field.append(label, input);
    }
    input.dataset.schedArg = def.flag;
    input.addEventListener('change', _sUpdatePreview);
    if (!field.contains(input)) field.append(input);
    root.append(field);
  });
  const hint = _sEl('schedArgsHint');
  if (hint) hint.textContent = visible.length
    ? 'Hidden admin options still use their saved defaults.'
    : 'No arguments are shown in Grid → New run. Hidden options still use their saved defaults.';
}

function _sArgSelection() {
  const selection = {};
  document.querySelectorAll('#schedArgs [data-sched-arg]').forEach(input => {
    selection[input.dataset.schedArg] = input.type === 'checkbox' ? input.checked : input.value;
  });
  return selection;
}

function _sAllowedHookInputs() {
  return [...document.querySelectorAll('#schedHookInputs input:checked')].map(input => input.value);
}

function _sBuildBody() {
  return {
    name: _sEl('schedName').value.trim(),
    enabled: _sEl('schedEnabled').checked,
    calendar: {
      enabled: _sEl('schedCalendarEnabled').checked,
      timezone: _sEl('schedTimezone').value.trim(),
      weekdays: [..._sDays].sort((a, b) => a - b),
      times: [..._sTimes],
    },
    hook: {
      enabled: _sEl('schedHookEnabled').checked,
      allowed_inputs: _sAllowedHookInputs(),
    },
    notifications: {
      email: {
        enabled: _sEl('schedEmailEnabled').checked,
        recipients: _sEl('schedEmailRecipients').value.split(/[\n,;]/).map(v => v.trim()).filter(Boolean),
        on: _sEl('schedEmailOn').value,
        report_name: _sEl('schedEmailReportName').value.trim(),
      },
    },
    config: {
      repo_path: _sEl('schedRepoPath').value.trim(),
      tests: _sSelectedIds(),
      browsers: [...document.querySelectorAll('#schedBrowsers input:checked')].map(input => input.value),
      chunk_size: parseInt(_sEl('schedChunkSize').value, 10),
      pytest_args: _sArgSelection(),
    },
  };
}

function _sArgWords() {
  const selection = _sArgSelection();
  return _sList(_sArgDefs).filter(def => def?.visible !== false).flatMap(def => {
    const value = selection[def.flag];
    if (def.kind === 'switch') return value === true ? [def.flag] : [];
    if (def.kind === 'toggle') return value === true
      ? (def.style === 'joined' ? [`${def.flag}=${def.value}`] : [def.flag, def.value]) : [];
    if (!value) return [];
    return def.style === 'joined' ? [`${def.flag}=${value}`] : [def.flag, String(value)];
  });
}

function _sUpdatePreview() {
  const tests = _sSelectedIds();
  const browsers = [...document.querySelectorAll('#schedBrowsers input:checked')].map(input => input.value);
  const words = _sArgWords();
  _sEl('schedConfigPreview').textContent =
    `${tests.length} test selection${tests.length === 1 ? '' : 's'} · ` +
    `${browsers.length ? browsers.join(', ') : 'coordinator default browser'} · ` +
    `pytest${words.length ? ` ${words.join(' ')}` : ' (no extra options)'}`;
  _sRenderHookPayload();
}

function _sRenderHookPayload() {
  const allowed = _sAllowedHookInputs();
  const values = {};
  const tests = _sSelectedIds();
  if (allowed.includes('tests') && tests.length) values.tests = tests.slice(0, 2);
  if (allowed.includes('browsers')) values.browsers = [...document.querySelectorAll('#schedBrowsers input:checked')]
    .map(input => input.value);
  if (allowed.includes('pytest_args')) values.pytest_args = _sArgSelection();
  if (allowed.includes('chunk_size')) values.chunk_size = parseInt(_sEl('schedChunkSize').value, 10);
  const url = _sEl('schedHookUrl').value || '<HOOK_URL_AFTER_SAVE>';
  const token = _sEl('schedHookToken').value || '<HOOK_TOKEN_AFTER_SAVE>';
  _sEl('schedPayloadExample').textContent =
    `curl -X POST "${url}" \\\n` +
    `  -H "X-Scheduler-Token: ${token}" \\\n` +
    `  -H "Content-Type: application/json" \\\n` +
    `  -H "Idempotency-Key: pipeline-run-123" \\\n` +
    `  --data '${JSON.stringify({ inputs: values })}'`;
}

function _sHookFields() {
  const enabled = _sEl('schedHookEnabled').checked;
  const stored = _sJobs.find(job => job.id === _sEditingId);
  _sEl('schedHookFields').style.opacity = enabled ? '1' : '.55';
  _sEl('schedRotateHook').disabled = !enabled || !_sEditingId || !_sEl('schedEnabled').checked
    || !stored?.hook?.enabled || !stored?.hook?.has_secret;
  _sRenderHookPayload();
}

function _sEmailFields() {
  const enabled = _sEl('schedEmailEnabled').checked;
  _sEl('schedEmailFields').style.opacity = enabled ? '1' : '.55';
  _sEl('schedEmailHint').textContent = _sEmailConfigured
    ? 'SMTP is configured. Delivery status appears in Recent triggers.'
    : 'SMTP is not configured yet. Ask an admin to configure Server Config → Scheduler Email.';
}

function _sShowHookCredentials(path, token) {
  if (!path || !token) {
    _sEl('schedHookUrl').value = '';
    _sEl('schedHookToken').value = '';
    _sEl('schedHookCopy').style.display = 'none';
    return;
  }
  const url = `${window.location.origin}${path}`;
  _sEl('schedHookUrl').value = url;
  _sEl('schedHookToken').value = token;
  _sEl('schedHookCopy').style.display = 'grid';
  _sHookCredentials.set(_sEditingId, { path, token });
  _sRenderHookPayload();
}

function _sRenderSharedJob(job) {
  const calendar = job.calendar || {};
  const days = _sList(calendar.weekdays).map(day => _S_DAY_NAMES[day]).filter(Boolean).join(', ');
  const times = _sList(calendar.times).join(', ');
  _sEl('schedSharedTitle').textContent = job.name;
  _sEl('schedSharedOwner').textContent = job.owner_username;
  _sEl('schedSharedStatus').textContent = job.enabled ? 'ON' : 'OFF';
  _sEl('schedSharedStatus').className = `sched-badge${job.enabled ? ' on' : ''}`;
  _sEl('schedSharedCalendar').textContent = calendar.enabled
    ? `${days || 'No days'} · ${times || 'No times'} · ${calendar.timezone || 'UTC'}`
    : 'Disabled';
  _sEl('schedSharedHook').textContent = job.hook?.enabled ? 'Enabled' : 'Disabled';
  _sEl('schedSharedSelections').textContent = String(job.selection_count);
  _sEl('schedSharedNext').textContent = job.next_run ? _sFormatDate(job.next_run) : 'None';
  _sEl('schedSharedLast').textContent = job.last_run_at ? _sFormatDate(job.last_run_at) : 'Not run yet';
}

function _sSetEditor(job = null) {
  _sEditingId = job?.id || null;
  const readOnly = !!job && job.is_owner !== true;
  _sEl('schedEditorCard').hidden = readOnly;
  _sEl('schedSharedCard').hidden = !readOnly;
  if (readOnly) {
    _sShowHookCredentials();
    _sRenderHookPayload();
    _sRenderSharedJob(job);
    _sMessage('');
    _sRenderList();
    return;
  }
  _sDays = new Set(job?.calendar?.weekdays?.length ? job.calendar.weekdays : [0, 1, 2, 3, 4]);
  _sTimes = _sList(job?.calendar?.times).length ? [...job.calendar.times] : ['09:00'];
  _sSelectedTests.clear();
  _sEl('schedEditorTitle').textContent = job ? job.name : 'New schedule';
  _sEl('schedEditorHelp').textContent = job ? `Editing ${job.id}` : 'Create a reusable Grid run trigger.';
  _sEl('schedName').value = job?.name || '';
  _sEl('schedEnabled').checked = job ? job.enabled !== false : true;
  _sEl('schedCalendarEnabled').checked = job ? job.calendar?.enabled === true : true;
  const browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  _sEl('schedTimezone').value = job?.calendar?.timezone || browserZone || 'UTC';
  _sEl('schedHookEnabled').checked = job?.hook?.enabled === true;
  const email = job?.notifications?.email || {};
  _sEl('schedEmailEnabled').checked = email.enabled === true;
  _sEl('schedEmailReportName').value = email.report_name || '';
  _sEl('schedEmailRecipients').value = _sList(email.recipients).join('\n');
  _sEl('schedEmailOn').value = email.on || 'always';
  _sEmailFields();
  document.querySelectorAll('#schedHookInputs input').forEach(input => {
    input.checked = _sList(job?.hook?.allowed_inputs).includes(input.value);
  });
  _sEl('schedChunkSize').value = job?.config?.chunk_size || 3;
  _sEl('schedRepoPath').value = job?.config?.repo_path || _sRepoPath();
  _sEl('schedManualTests').value = '';
  _sEl('schedDelete').disabled = !job;
  _sEl('schedRunNow').disabled = !job;
  _sEl('schedEditorOwner').textContent = job ? `Scheduled by ${job.owner_username}` : '';
  _sEl('schedHookHint').textContent = job?.hook?.has_secret
    ? `Current token ${job.hook.token_hint || 'is hidden'}. Rotate to reveal a new token.`
    : 'Save the schedule to create its secret hook.';
  const credentials = _sHookCredentials.get(_sEditingId);
  if (credentials) _sShowHookCredentials(credentials.path, credentials.token);
  else _sShowHookCredentials();
  _sRenderDays();
  _sRenderTimes();
  _sRenderBrowsers(job?.config?.browsers);
  _sRenderArgs(job?.config?.pytest_args || {});
  _sHookFields();
  _sMessage('');
  _sLoadTests(_sEl('schedRepoPath').value, _sList(job?.config?.tests));
  _sUpdatePreview();
  _sRenderList();
}

function _sRenderOverview() {
  const enabled = _sJobs.filter(job => job.enabled).length;
  const hooks = _sJobs.filter(job => job.hook?.enabled && job.hook?.has_secret).length;
  const running = _sExecutions.filter(item => item.status === 'queued' || item.status === 'running').length;
  const next = _sJobs.filter(job => job.next_run).sort((a, b) => a.next_run.localeCompare(b.next_run))[0];
  const values = [
    ['Active schedules', enabled],
    ['Next trigger', next ? _sFormatDate(next.next_run) : 'None'],
    ['External hooks', hooks],
    ['Queued / running', running],
  ];
  const root = _sEl('schedOverview');
  root.replaceChildren();
  values.forEach(([label, value]) => {
    const card = document.createElement('div');
    card.className = 'sched-stat';
    const title = document.createElement('span');
    title.textContent = label;
    const number = document.createElement('strong');
    number.textContent = String(value);
    card.append(title, number);
    root.append(card);
  });
}

function _sRenderList() {
  const root = _sEl('schedList');
  root.replaceChildren();
  if (!_sJobs.length) {
    const empty = document.createElement('div');
    empty.className = 'sched-empty';
    empty.textContent = 'No schedules yet. Create one to reuse a Grid configuration.';
    root.append(empty);
    return;
  }
  _sJobs.forEach(job => {
    const card = document.createElement('div');
    card.className = `sched-item${job.id === _sEditingId ? ' active' : ''}`;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'sched-item-select';
    button.dataset.schedJob = job.id;
    button.title = `${job.is_owner ? 'Edit' : 'View'} ${job.name}`;
    const name = document.createElement('div');
    name.className = 'sched-item-name';
    const state = document.createElement('span');
    state.className = `sched-badge ${job.enabled ? 'on' : ''}`;
    state.textContent = job.enabled ? 'ON' : 'OFF';
    const title = document.createElement('span');
    title.textContent = job.name;
    name.append(state, title);
    const meta = document.createElement('div');
    meta.className = 'sched-item-meta';
    if (job.calendar?.enabled) {
      const calendar = document.createElement('span');
      calendar.className = 'sched-badge';
      const days = _sList(job.calendar.weekdays).map(day => _S_DAY_NAMES[day]).join(', ');
      calendar.textContent = `${days || 'No days'} · ${_sList(job.calendar.times).join(', ')}`;
      meta.append(calendar);
    }
    if (job.hook?.enabled) {
      const hook = document.createElement('span');
      hook.className = 'sched-badge';
      hook.textContent = 'Pipeline hook';
      meta.append(hook);
    }
    const sub = document.createElement('div');
    sub.className = 'sched-item-sub';
    sub.textContent = job.next_run
      ? `Next ${_sFormatDate(job.next_run)} · ${job.selection_count} selections`
      : `${job.last_run_at ? `Last run ${_sRelative(job.last_run_at)}` : 'Ready for a manual or external run'}`;
    button.append(name, meta, sub);
    const actions = document.createElement('div');
    actions.className = 'sched-item-actions';
    const owner = document.createElement('span');
    owner.className = 'sched-owner';
    owner.textContent = `Scheduled by ${job.owner_username}`;
    const run = document.createElement('button');
    run.type = 'button';
    run.className = 'btn btn-sm';
    run.dataset.schedRunNow = job.id;
    run.textContent = 'Run now';
    run.disabled = job.is_owner !== true;
    run.title = run.disabled ? 'Only the schedule owner can run it' : `Queue ${job.name} immediately`;
    actions.append(owner, run);
    card.append(button, actions);
    root.append(card);
  });
}

function _sRenderExecutions() {
  const body = _sEl('schedExecutionBody');
  body.replaceChildren();
  _sEl('schedExecutionCount').textContent =
    `${_sExecutions.length} recent trigger${_sExecutions.length === 1 ? '' : 's'}`;
  if (!_sExecutions.length) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 8;
    td.className = 'sched-empty';
    td.textContent = 'No scheduled runs yet.';
    tr.append(td);
    body.append(tr);
    return;
  }
  _sExecutions.forEach(item => {
    const tr = document.createElement('tr');
    const schedule = document.createElement('td');
    const jobName = document.createElement('div');
    jobName.textContent = item.job_name || '—';
    const owner = document.createElement('div');
    owner.className = 'sched-owner';
    owner.textContent = `Scheduled by ${item.owner_username}`;
    schedule.append(jobName, owner);
    tr.append(schedule);
    const trigger = document.createElement('td');
    trigger.textContent = item.trigger_type || '—';
    tr.append(trigger);
    const execution = document.createElement('td');
    const executionId = document.createElement('span');
    executionId.className = 'dmono';
    executionId.textContent = item.id || '—';
    executionId.title = 'Scheduler execution ID; returned by the external hook.';
    execution.append(executionId);
    tr.append(execution);
    const queued = document.createElement('td');
    queued.textContent = _sFormatDate(item.created_at);
    tr.append(queued);
    const status = document.createElement('td');
    const badge = document.createElement('span');
    badge.className = `sched-status ${_sStatusClass(item.status)}`;
    badge.textContent = item.status || 'queued';
    status.append(badge);
    tr.append(status);
    const run = document.createElement('td');
    if (item.run_id) {
      const actions = document.createElement('div');
      actions.className = 'sched-run-actions';
      const runButton = document.createElement('button');
      runButton.type = 'button';
      runButton.className = 'dlink dmono';
      runButton.dataset.schedRun = item.run_id;
      runButton.textContent = item.run_id;
      runButton.title = 'Open this run in the Grid tab';
      actions.append(runButton);
      if (item.run_status === 'completed' || item.run_status === 'cancelled') {
        const reportButton = document.createElement('button');
        reportButton.type = 'button';
        reportButton.className = 'btn btn-sm';
        reportButton.dataset.schedReport = item.run_id;
        reportButton.textContent = 'View report';
        reportButton.title = 'Open the HTML report with share and download actions';
        actions.append(reportButton);
      }
      run.append(actions);
    } else run.textContent = '—';
    tr.append(run);
    const email = document.createElement('td');
    const emailState = item.notification_status || 'not_requested';
    const emailBadge = document.createElement('span');
    emailBadge.className = `sched-status ${emailState === 'sent' ? 'completed' : emailState === 'failed' ? 'failed' : 'queued'}`;
    emailBadge.textContent = emailState === 'not_requested' ? '—' : emailState;
    emailBadge.title = item.notification_error || (item.has_notification_error
      ? 'Only the schedule owner can view email error details' : '');
    email.append(emailBadge);
    if (emailState === 'failed' && item.is_owner === true) {
      const copyButton = document.createElement('button');
      copyButton.type = 'button';
      copyButton.className = 'btn btn-sm';
      copyButton.dataset.schedEmail = item.id;
      copyButton.textContent = 'Copy email';
      copyButton.title = 'Reconstruct the failed email for copying';
      email.append(copyButton);
    }
    tr.append(email);
    const error = document.createElement('td');
    error.textContent = item.error || (item.has_error
      ? 'Details available to the owner' : '—');
    error.title = item.error || '';
    tr.append(error);
    body.append(tr);
  });
}

async function _sRefreshData(keepEditor = true) {
  const [jobs, executions] = await Promise.all([
    _sFetch('/api/scheduler/jobs'),
    _sFetch('/api/scheduler/executions?limit=100'),
  ]);
  _sJobs = _sList(jobs.jobs);
  _sExecutions = _sList(executions.executions);
  _sRenderOverview();
  _sRenderList();
  _sRenderExecutions();
  if (!keepEditor && !_sEditingId && _sJobs.length) _sSetEditor(_sJobs[0]);
  else if (_sEditingId && !_sEl('schedSharedCard').hidden) {
    const job = _sJobs.find(item => item.id === _sEditingId);
    if (job) _sRenderSharedJob(job);
    else _sSetEditor();
  }
}

async function loadScheduler() {
  if (!_sInitialized) {
    _sBind();
    const [config, args, email] = await Promise.all([
      _sFetch('/api/grid/config'), _sFetch('/api/grid/pytest-args'),
      _sFetch('/api/scheduler/email-status'),
    ]);
    _sGridConfig = config;
    _sArgDefs = _sList(args.arguments);
    _sEmailConfigured = email.configured === true;
    _sInitialized = true;
    await _sRefreshData(false);
    if (!_sJobs.length) _sSetEditor();
    _sTimer && clearInterval(_sTimer);
    _sTimer = setInterval(() => {
      if (_sEl('page-scheduler')?.classList.contains('active') && !document.hidden) {
        _sRefreshData(true).catch(error => _sMessage(error.message, 'err'));
      }
    }, 10000);
    return;
  }
  const selections = _sArgSelection();
  const currentJob = _sJobs.find(job => job.id === _sEditingId);
  const browsers = [...document.querySelectorAll('#schedBrowsers input:checked')].map(input => input.value);
  const [config, args, email] = await Promise.all([
    _sFetch('/api/grid/config'), _sFetch('/api/grid/pytest-args'),
    _sFetch('/api/scheduler/email-status'),
  ]);
  _sGridConfig = config;
  _sArgDefs = _sList(args.arguments);
  _sEmailConfigured = email.configured === true;
  _sRenderBrowsers(browsers.length ? browsers : currentJob?.config?.browsers);
  _sRenderArgs({ ...(currentJob?.config?.pytest_args || {}), ...selections });
  _sEmailFields();
  _sUpdatePreview();
  await _sRefreshData(true);
}

async function _sSave() {
  const body = _sBuildBody();
  if (!body.name) { _sMessage('Give this schedule a name.', 'err'); return; }
  if (!body.config.tests.length) { _sMessage('Select at least one test.', 'err'); return; }
  if (body.calendar.enabled && (!body.calendar.weekdays.length || !body.calendar.times.length)) {
    _sMessage('Choose at least one weekday and one run time.', 'err');
    return;
  }
  _sMessage('Saving schedule…');
  const url = _sEditingId ? `/api/scheduler/jobs/${encodeURIComponent(_sEditingId)}` : '/api/scheduler/jobs';
  try {
    const data = await _sFetch(url, {
      method: _sEditingId ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    _sEditingId = data.job.id;
    if (data.hook_token) _sHookCredentials.set(_sEditingId, {
      path: data.hook_path, token: data.hook_token,
    });
    await _sRefreshData(true);
    const saved = _sJobs.find(job => job.id === _sEditingId) || data.job;
    _sSetEditor(saved);
    _sMessage(data.hook_token
      ? 'Saved. Copy the external token now; it will not be shown again.'
      : 'Schedule saved.', 'ok');
  } catch (error) {
    _sMessage(error.message, 'err');
  }
}

async function _sRunJob(jobId, button = null) {
  if (!jobId) { _sMessage('Save the schedule before running it.', 'err'); return; }
  const job = _sJobs.find(item => item.id === jobId);
  if (!job || job.is_owner !== true) { _sMessage('Only the schedule owner can run it.', 'err'); return; }
  const label = button?.textContent || '';
  if (button) {
    button.disabled = true;
    button.textContent = 'Queuing…';
  }
  _sMessage('Queuing Grid run…');
  try {
    const data = await _sFetch(`/api/scheduler/jobs/${encodeURIComponent(jobId)}/run`, { method: 'POST' });
    _sMessage(`Queued execution ${data.execution_id}`, 'ok');
    setTimeout(() => _sRefreshData(true).catch(error => _sMessage(error.message, 'err')), 500);
  } catch (error) {
    _sMessage(error.message, 'err');
  } finally {
    if (button) {
      button.disabled = false;
      button.textContent = label;
    }
  }
}

async function _sRunNow() {
  await _sRunJob(_sEditingId, _sEl('schedRunNow'));
}

async function _sDelete() {
  const job = _sJobs.find(item => item.id === _sEditingId);
  if (!job || !confirm(`Delete "${job.name}" and its trigger history?`)) return;
  try {
    await _sFetch(`/api/scheduler/jobs/${encodeURIComponent(job.id)}`, { method: 'DELETE' });
    _sEditingId = null;
    await _sRefreshData(false);
    if (_sJobs.length) _sSetEditor(_sJobs[0]);
    else _sSetEditor();
    _sMessage('Schedule deleted.', 'ok');
  } catch (error) {
    _sMessage(error.message, 'err');
  }
}

async function _sRotate() {
  if (!_sEditingId) return;
  try {
    const data = await _sFetch(`/api/scheduler/jobs/${encodeURIComponent(_sEditingId)}/hook/rotate`, {
      method: 'POST',
    });
    _sHookCredentials.set(_sEditingId, { path: data.hook_path, token: data.hook_token });
    _sShowHookCredentials(data.hook_path, data.hook_token);
    _sMessage('New hook token created. Copy it now; the previous token no longer works.', 'ok');
  } catch (error) {
    _sMessage(error.message, 'err');
  }
}

async function _sCopyHook() {
  const value = _sEl('schedHookUrl').value;
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
  } catch (error) {
    _sEl('schedHookUrl').select();
    document.execCommand('copy');
  }
  _sMessage('External trigger URL copied.', 'ok');
}

async function _sCopyHookToken() {
  const value = _sEl('schedHookToken').value;
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
  } catch (error) {
    _sEl('schedHookToken').select();
    document.execCommand('copy');
  }
  _sMessage('External trigger token copied.', 'ok');
}

async function _sShowFailedEmail(executionId) {
  const dialog = _sEl('schedEmailCopyDialog');
  if (dialog.open) return;
  const request = ++_sEmailRequest;
  const subject = _sEl('schedEmailCopySubject');
  const preview = _sEl('schedEmailCopyPreview');
  const status = _sEl('schedEmailCopyStatus');
  _sEmailCopyData = null;
  subject.value = '';
  preview.removeAttribute('srcdoc');
  status.textContent = 'Loading email content…';
  _sEl('schedEmailCopyButton').disabled = true;
  dialog.showModal();
  try {
    const data = await _sFetch(`/api/scheduler/executions/${encodeURIComponent(executionId)}/email-content`,
      { method: 'POST' });
    if (request !== _sEmailRequest) return;
    if (typeof data.subject !== 'string' || typeof data.body !== 'string' || typeof data.html !== 'string') {
      throw new Error('The email content response was invalid.');
    }
    _sEmailCopyData = data;
    subject.value = data.subject;
    preview.srcdoc = data.html;
    status.textContent = data.warning || '';
    _sEl('schedEmailCopyButton').disabled = false;
  } catch (error) {
    if (request === _sEmailRequest) status.textContent = error.message;
  }
}

async function _sCopyFailedEmail() {
  const data = _sEmailCopyData;
  if (!data) return;
  const status = _sEl('schedEmailCopyStatus');
  const plain = `Subject: ${data.subject}\n\n${data.body}`;
  try {
    if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') throw new Error('Clipboard unavailable');
    await navigator.clipboard.write([new ClipboardItem({
      'text/html': new Blob([data.html], { type: 'text/html' }),
      'text/plain': new Blob([plain], { type: 'text/plain' }),
    })]);
    status.textContent = 'Formatted email copied.';
    return;
  } catch (error) {
    let written = false;
    const onCopy = event => {
      if (!event.clipboardData) return;
      event.clipboardData.setData('text/html', data.html);
      event.clipboardData.setData('text/plain', plain);
      event.preventDefault();
      written = true;
    };
    document.addEventListener('copy', onCopy);
    try {
      if (document.execCommand('copy') && written) {
        status.textContent = 'Formatted email copied.';
        return;
      }
    } catch (copyError) {
      status.textContent = 'Clipboard unavailable. Select the email preview and copy it manually.';
    } finally {
      document.removeEventListener('copy', onCopy);
    }
    status.textContent = 'Clipboard unavailable. Select the email preview and copy it manually.';
  }
}

function _sBind() {
  _sEl('schedNew').addEventListener('click', () => _sSetEditor());
  _sEl('schedRefresh').addEventListener('click', () => loadScheduler().catch(error => _sMessage(error.message, 'err')));
  _sEl('schedSave').addEventListener('click', _sSave);
  _sEl('schedRunNow').addEventListener('click', _sRunNow);
  _sEl('schedDelete').addEventListener('click', _sDelete);
  _sEl('schedRotateHook').addEventListener('click', _sRotate);
  _sEl('schedCopyHook').addEventListener('click', _sCopyHook);
  _sEl('schedCopyHookToken').addEventListener('click', _sCopyHookToken);
  _sEl('schedEmailCopyButton').addEventListener('click', _sCopyFailedEmail);
  _sEl('schedEmailCopyClose').addEventListener('click', () => _sEl('schedEmailCopyDialog').close());
  _sEl('schedEmailCopyDialog').addEventListener('close', () => {
    if (!_sEl('schedEmailCopyDialog').open) {
      _sEmailRequest++;
      _sEmailCopyData = null;
      _sEl('schedEmailCopySubject').value = '';
      _sEl('schedEmailCopyPreview').removeAttribute('srcdoc');
    }
  });
  _sEl('schedReloadTests').addEventListener('click', () => {
    _sLoadTests(_sEl('schedRepoPath').value, _sSelectedIds())
      .catch(error => _sMessage(error.message, 'err'));
  });
  _sEl('schedTestFilter').addEventListener('input', _sRenderTests);
  _sEl('schedManualTests').addEventListener('input', _sRenderTestCount);
  _sEl('schedChunkSize').addEventListener('input', _sUpdatePreview);
  _sEl('schedHookEnabled').addEventListener('change', _sHookFields);
  _sEl('schedEmailEnabled').addEventListener('change', () => { _sEmailFields(); _sUpdatePreview(); });
  _sEl('schedEnabled').addEventListener('change', _sHookFields);
  _sEl('schedCalendarEnabled').addEventListener('change', _sUpdatePreview);
  _sEl('schedTimezone').addEventListener('change', _sUpdatePreview);
  _sEl('schedSelectVisible').addEventListener('click', () => {
    const filter = _sEl('schedTestFilter').value.trim().toLowerCase();
    _sTreeFiles.filter(file => !filter || file.path.toLowerCase().includes(filter)
      || _sList(file.tests).some(test => test.toLowerCase().includes(filter)))
      .forEach(file => _sSelectFile(file, true));
    _sRenderTests();
  });
  _sEl('schedClearTests').addEventListener('click', () => {
    _sSelectedTests.clear();
    _sEl('schedManualTests').value = '';
    _sRenderTests();
  });
  _sEl('schedAddTime').addEventListener('click', () => {
    const last = _sTimes[_sTimes.length - 1] || '09:00';
    const [hour, minute] = last.split(':').map(Number);
    _sTimes.push(`${String((hour + 1) % 24).padStart(2, '0')}:${String(minute).padStart(2, '0')}`);
    _sRenderTimes();
  });
  document.querySelectorAll('#schedHookInputs input').forEach(input => input.addEventListener('change', _sRenderHookPayload));
  _sEl('schedDays').addEventListener('click', event => {
    const button = event.target.closest('[data-day]');
    if (!button) return;
    const day = Number(button.dataset.day);
    _sDays.has(day) ? _sDays.delete(day) : _sDays.add(day);
    _sRenderDays();
    _sUpdatePreview();
  });
  _sEl('schedList').addEventListener('click', event => {
    const run = event.target.closest('[data-sched-run-now]');
    if (run) {
      event.preventDefault();
      event.stopPropagation();
      _sRunJob(run.dataset.schedRunNow, run);
      return;
    }
    const button = event.target.closest('[data-sched-job]');
    if (!button) return;
    const job = _sJobs.find(item => item.id === button.dataset.schedJob);
    if (job) _sSetEditor(job);
  });
  _sEl('schedExecutionBody').addEventListener('click', event => {
    const emailButton = event.target.closest('[data-sched-email]');
    if (emailButton) {
      _sShowFailedEmail(emailButton.dataset.schedEmail);
      return;
    }
    const reportButton = event.target.closest('[data-sched-report]');
    if (reportButton) {
      if (typeof dashViewReport === 'function') {
        switchTab('dashboard');
        dashViewReport(reportButton.dataset.schedReport, '', 'grid');
      } else {
        _sMessage('The report viewer is unavailable.', 'err');
      }
      return;
    }
    const button = event.target.closest('[data-sched-run]');
    if (!button) return;
    switchTab('grid');
    if (typeof _gridLoadRunDetail === 'function') _gridLoadRunDetail(button.dataset.schedRun);
  });
}
