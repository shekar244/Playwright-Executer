// Feeds hostile data (what a pod's test code, a coordinator or a git folder name could send) to the real
// rendering code of static/js/grid.js and static/js/dashboard.js, in a stub DOM, and checks the HTML it
// produces: only known tags and attributes, no event-handler attributes, no unescaped markup from the data.
// Run by test_ui_escaping.py:  node ui_escaping_check.js <path to amplify/static/js>
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const jsDir = process.argv[2];
const problems = [];
const MARK = 'window.__xss=1';
const HOSTILE_TEXT = [
  `<img src=x onerror=${MARK}>`,
  `"><img src=x onerror=${MARK}>`,
  `' onmouseover='${MARK}`,
  `');${MARK};//`,
  `</span><script>${MARK}</script>`,
  `" onmouseover="${MARK}" x="`,
  '`${MARK}`',
];
const ESCAPED_MARK = '&lt;img src=x onerror=window.__xss=1&gt;';

// ── HTML audit ────────────────────────────────────────────────────────────────

const TAGS = new Set(['tr', 'td', 'th', 'span', 'a', 'button', 'div', 'ul', 'li', 'br', 'label', 'input', 'option',
  'details', 'summary', 'table', 'thead', 'tbody', 'i']);
const ATTR_OK = /^(class|title|style|href|value|type|checked|selected|open|disabled|colspan|tabindex|aria-[a-z]+|data-[a-z-]+)$/;
const TAG_RE = /<(\/?)([a-z][a-z0-9]*)((?:\s+[a-z][a-z0-9-]*(?:="[^"<>]*")?)*)\s*\/?>/y;
const ATTR_RE = /\s+([a-z][a-z0-9-]*)(?:="([^"]*)")?/g;
const STYLE_OK = /^[\w\s:;.%(),#-]*$/;

function audit(html, label, out = problems) {
  for (let i = String(html).indexOf('<'); i !== -1; i = String(html).indexOf('<', i + 1)) {
    TAG_RE.lastIndex = i;
    const m = TAG_RE.exec(html);
    if (!m) { out.push(`${label}: unparsable or injected markup near ${JSON.stringify(html.slice(i, i + 60))}`); continue; }
    if (!TAGS.has(m[2])) out.push(`${label}: unexpected <${m[2]}>`);
    for (const a of m[3].matchAll(ATTR_RE)) {
      const [, name, value = ''] = a;
      if (!ATTR_OK.test(name)) out.push(`${label}: unexpected attribute ${name} on <${m[2]}>`);
      if (name === 'style' && (!STYLE_OK.test(value) || /url|expression/i.test(value))) out.push(`${label}: odd style ${JSON.stringify(value)}`);
      if (name === 'href' && value !== '#') out.push(`${label}: odd href ${JSON.stringify(value)}`);
    }
  }
}

// The audit must itself catch the original bug, or a pass would mean nothing.
{
  const old = `<li><span class="hint">0.1</span><img src=x onerror=${MARK}>s</span></li>`;
  const found = []; audit(old, 'selftest', found);
  if (!found.length) problems.push('selftest: the audit did not flag an injected <img onerror>');
  const handler = '<tr onclick="gridOpenRun(\'a\')"><td>x</td></tr>';
  const found2 = []; audit(handler, 'selftest', found2);
  if (!found2.length) problems.push('selftest: the audit did not flag an inline onclick');
}

const unescape = (s) => s.replace(/&#39;/g, "'").replace(/&quot;/g, '"').replace(/&gt;/g, '>').replace(/&lt;/g, '<').replace(/&amp;/g, '&');

// ── Stub DOM ──────────────────────────────────────────────────────────────────

function makeContext(files) {
  const els = {};
  const listeners = {};
  const make = (id) => {
    const attributes = {};
    return {
      id, innerHTML: '', textContent: '', value: '', checked: false, disabled: false, hidden: false, href: '', src: '', open: false,
      style: {}, dataset: {}, options: [], className: '',
      classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
      children: [],
      addEventListener() {}, appendChild(child) { this.children.push(child); },
      append(...children) { this.children.push(...children); }, replaceChildren(...children) { this.children = [...children]; },
      contains(node) { return this.children.includes(node); },
      remove() {}, scrollIntoView() {}, focus() {}, select() {},
      getAttribute: (name) => attributes[name] ?? null,
      setAttribute: (name, value) => { attributes[name] = String(value); },
      querySelectorAll: () => [], querySelector: () => null, closest: () => null, matches: () => false,
      get parentElement() { return make('parent'); }, getContext: () => ({}),
    };
  };
  const descendants = (node) => (node?.children || []).flatMap(child => [child, ...descendants(child)]);
  const document = {
    getElementById: (id) => (els[id] ||= make(id)),
    querySelectorAll: (selector) => {
      if (selector === '#schedArgs [data-sched-arg]') {
        return descendants(els.schedArgs).filter(node => node.dataset?.schedArg);
      }
      return [];
    }, hidden: false, body: make('body'),
    createElement: () => make('created'), contains: () => true, activeElement: null, execCommand: () => false,
    addEventListener: (type, fn) => { listeners[type] = fn; },
  };
  const calls = { fetches: [] };
  const sandbox = {
    document, console, setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    getComputedStyle: () => ({ getPropertyValue: () => '' }), localStorage: { getItem: () => null, setItem() {} },
    navigator: {}, Intl, URLSearchParams, Option: function Option() {}, confirm: () => false,
    fetch: async (url) => { calls.fetches.push(url); return files.respond(url); },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  return { ctx: sandbox, els, listeners, calls };
}

const load = (ctx, file) => vm.runInContext(fs.readFileSync(path.join(jsDir, file), 'utf8'), ctx, { filename: file });
const evalIn = (ctx, code) => vm.runInContext(code, ctx);
const json = (data, ok = true, status = 200) => ({ ok, status, json: async () => data });
const mustContainEscaped = (html, label) => { if (!html.includes(ESCAPED_MARK)) problems.push(`${label}: the hostile text is not shown (escaped)`); };

// ── grid.js ───────────────────────────────────────────────────────────────────

async function checkGrid() {
  const [H0, H1, H2, H3, H4, H5, H6] = HOSTILE_TEXT;
  const hostileNum = [H0, true, null, NaN, Infinity, -1, [], {}, '12', 1e999];
  const runId = H3;                                   // a quote-breaking id, as an attribute value and as a JS argument
  const detail = {
    run_id: runId, environment: H1, browsers: [H0, H2], status: H4, outcome: H5,
    chunk_details: hostileNum.map((d, i) => ({
      chunk_id: `${runId}-${H1}-${i}`, browser: H0, status: i % 2 ? 'completed' : H4, assigned_runner: H5, tests: [H0, H6],
      results: [{ test_results: [
        { nodeid: H0, outcome: H1, duration: d, message: H2 },
        { nodeid: H3, outcome: H4, duration: `0.1</span>${H0}`, message: H5 },
        null, 'junk',
      ] }],
    })).concat([{ chunk_id: runId + '-x', status: 'completed', results: 'junk', tests: 'junk' }, null, 'junk',
      { chunk_id: runId + '-live', status: 'running', assigned_runner: H0, tests: [H1] },
      { chunk_id: runId + '-done', status: 'completed', assigned_runner: H0, tests: [H1] },
      { chunk_id: runId + '-notlive', status: 'running', assigned_runner: H1, tests: [H1] }]),
  };
  const runs = { runs: [
    { run_id: runId, created_at: H0, environment: H1, browsers: [H0], status: H4, outcome: H5, total_tests: H0, passed: H0, failed: H1,
      skipped: H2, chunks: { completed: H0, total: H1 }, requested_by: H2 },
    { run_id: H6, created_at: null, environment: null, browsers: 'junk', status: null, total_tests: null, passed: {}, failed: [], skipped: true,
      chunks: 'junk', requested_by: null },
    null, 'junk',
  ] };
  const pods = { kubernetes: { enabled: true, error: H0 }, counts: { [H0]: H1, [H2]: -3, ok: 4 },
    pods: [{ name: H0, node: H1, browser: H2, state: H3, reason: H4, run_id: runId, current_chunk: H5, environment: H6, last_seen: H0,
      live_view: true },
      { name: H1, live_view: 'true' }, { name: H2, live_view: 1 }, { name: null, run_id: H4, live_view: true }, null, 'junk'] };
  const files = { respond: (url) => {
    if (url.startsWith('/api/grid/pods')) return json(pods);
    if (url.startsWith('/api/grid/runs?')) return json(runs);
    if (url.startsWith('/api/grid/runs/')) return json(detail);
    return json({ error: 'nope' }, false, 404);
  } };
  const { ctx, els, listeners } = makeContext(files);
  load(ctx, 'grid.js');
  await evalIn(ctx, '_gridLoadPods()');
  await evalIn(ctx, '_gridLoadRuns()');
  await evalIn(ctx, `_gridLoadRunDetail(${JSON.stringify(runId)})`);
  const parts = { pods: els.gridPodBody.innerHTML, podCounts: els.gridPodCounts.innerHTML, runs: els.gridRunBody.innerHTML,
    detailTitle: els.gridDetailTitle.innerHTML, detail: els.gridDetailBody.innerHTML };
  for (const [name, html] of Object.entries(parts)) {
    if (!html) problems.push(`grid ${name}: nothing was rendered`);
    audit(html, `grid ${name}`);
    mustContainEscaped(html, `grid ${name}`);
  }
  // No numbers from the data reach the markup as text: counts and durations are numbers or nothing.
  if (/NaN|Infinity|undefined|\[object/.test(parts.runs.replace(/&[a-z#0-9]+;/g, ''))) problems.push('grid runs: a bad value was printed');
  if (/(\d)<\/span>\s*<img|>s<\/span>/.test(parts.detail)) problems.push('grid detail: a duration was printed unescaped');

  // Ids are read back from data attributes by one delegated click handler, never through inline JS.
  const opened = [], logged = [];
  ctx.gridOpenRun = (id) => opened.push(id);
  ctx.gridShowLog = (id) => logged.push(id);
  const attr = (html, name) => [...html.matchAll(new RegExp(`${name}="([^"]*)"`, 'g'))].map((m) => unescape(m[1]));
  const clickOn = (selector, dataset) => listeners.click({
    preventDefault() {},
    target: { closest: (sel) => (sel === '#page-grid' ? {} : sel === selector ? { dataset } : null) },
  });
  const rowIds = attr(parts.runs, 'data-grid-run');
  if (!rowIds.includes(runId)) problems.push('grid runs: the run id did not survive the data attribute exactly');
  clickOn('[data-grid-run]', { gridRun: rowIds[0] });
  const logIds = attr(parts.detail, 'data-grid-log');
  if (!logIds.some((id) => id.startsWith(runId))) problems.push('grid detail: the chunk id did not survive the data attribute');
  clickOn('[data-grid-log]', { gridLog: logIds[0] });
  if (opened[0] !== runId || logged[0] !== logIds[0]) problems.push('grid: the click handler did not pass the exact id on');
  if (!listeners.click) problems.push('grid: no delegated click handler');

  // The Cancel button: only queued and running runs get one, the id travels in a data attribute, and a click on it
  // passes the exact id on without also opening the row it sits in.
  const cancellable = [
    { run_id: H3, status: 'queued', browsers: [H0], environment: H1, chunks: { completed: 0, total: 1 }, requested_by: H2 },
    { run_id: H1, status: 'running', browsers: [], chunks: {}, requested_by: null },
    { run_id: H4, status: 'completed', browsers: [], chunks: {} },
    { run_id: H5, status: 'cancelled', browsers: [], chunks: {} },
    { run_id: H6, status: H0, browsers: [], chunks: {} },
  ];
  const cancelRows = evalIn(ctx, `_gridRunRowsHtml(${JSON.stringify(cancellable)}, null)`);
  audit(cancelRows, 'grid cancel rows');
  const cancelIds = attr(cancelRows, 'data-grid-cancel');
  if (cancelIds.length !== 2 || cancelIds[0] !== H3 || cancelIds[1] !== H1) {
    problems.push('grid cancel: only queued and running runs get a Cancel button, with the exact id in the data attribute');
  }
  const cancelTitle = evalIn(ctx, `_gridDetailTitleHtml(${JSON.stringify({ run_id: H3, status: 'queued', environment: H1, browsers: [H0] })})`);
  audit(cancelTitle, 'grid cancel title');
  if (attr(cancelTitle, 'data-grid-cancel')[0] !== H3) problems.push('grid cancel: the run detail title lost the id');
  if (/data-grid-cancel/.test(evalIn(ctx, `_gridDetailTitleHtml(${JSON.stringify({ run_id: 'r', status: 'completed' })})`))) {
    problems.push('grid cancel: a finished run must not offer Cancel');
  }
  const cancelled = [];
  ctx.gridCancelRun = (id) => cancelled.push(id);
  listeners.click({
    preventDefault() {}, stopPropagation() {},
    target: { closest: (sel) => (sel === '#page-grid' ? {} : sel === '[data-grid-cancel]' ? { dataset: { gridCancel: cancelIds[0] } }
      : sel === '[data-grid-run]' ? { dataset: { gridRun: 'WRONG' } } : null) },
  });
  if (cancelled[0] !== H3 || opened.length > 1) problems.push('grid cancel: a click on Cancel must pass the exact id on and must not also open the run');

  // Live view: a button only for pods that say live_view === true (and, in the run detail, only on a running chunk of
  // such a pod); the pod name travels in a data attribute and a click passes it on exactly, without opening the run.
  const livePods = attr(parts.pods, 'data-grid-live');
  if (livePods.length !== 1 || livePods[0] !== H0) problems.push('grid live: only pods with live_view === true get a Live button, with the exact name');
  const liveChunks = attr(parts.detail, 'data-grid-live');
  if (liveChunks.length !== 1 || liveChunks[0] !== H0) problems.push('grid live: only a running chunk on a live pod gets a Live button');
  const watched = [];
  ctx.gridOpenLive = (name) => watched.push(name);
  listeners.click({
    preventDefault() {}, stopPropagation() {},
    target: { closest: (sel) => (sel === '#page-grid' ? {} : sel === '[data-grid-live]' ? { dataset: { gridLive: livePods[0] } }
      : sel === '[data-grid-run]' ? { dataset: { gridRun: 'WRONG' } } : null) },
  });
  if (watched[0] !== H0 || opened.length > 1) problems.push('grid live: a click on Live must pass the exact pod name on and must not also open the run');
  if (evalIn(ctx, '_gLiveBtn(null)') !== '' || evalIn(ctx, '_gLiveBtn(5)') !== '') problems.push('grid live: no button without a pod name');

  // Extra pytest arguments: shown in the run detail title (escaped), formed exactly as the runner forms them.
  const argTitle = evalIn(ctx, `_gridDetailTitleHtml(${JSON.stringify({ run_id: 'r', status: 'completed', browsers: [],
    pytest_args: [{ flag: '--env', style: 'separate', value: H0 }, { flag: H1, style: 'joined', value: H2 }, null, 'junk',
      { flag: '--lf', style: 'switch', value: null }] })})`);
  audit(argTitle, 'grid pytest args title');
  mustContainEscaped(argTitle, 'grid pytest args title');
  const words = JSON.parse(evalIn(ctx, `JSON.stringify(_gridArgWords(${JSON.stringify([
    { flag: '--env', style: 'separate', value: 'qa3' }, { flag: '--channel', style: 'joined', value: 'msedge' },
    { flag: '--lf', style: 'switch', value: null }, { flag: '-m', style: 'separate', value: 'smoke and not slow' }])}))`));
  if (JSON.stringify(words) !== JSON.stringify(['--env', 'qa3', '--channel=msedge', '--lf', '-m', 'smoke and not slow'])) {
    problems.push(`grid pytest args: words formed wrongly: ${JSON.stringify(words)}`);
  }
  const chosen = JSON.parse(evalIn(ctx, `JSON.stringify(_gridChosenArgs(${JSON.stringify([
    { flag: '--env', kind: 'choice', style: 'separate', values: ['qa3'] }, { flag: '-m', kind: 'choice', style: 'separate', values: ['smoke'] },
    { flag: '--lf', kind: 'switch', style: 'switch' }, { flag: '--x', kind: 'choice', style: 'joined', values: ['a'] }])},
    ${JSON.stringify({ '--env': 'qa3', '-m': 'smoke', '--lf': true, '--x': '' })}))`));
  if (JSON.stringify(chosen) !== JSON.stringify([{ flag: '--env', style: 'separate', value: 'qa3' },
    { flag: '-m', style: 'separate', value: 'smoke' }, { flag: '--lf', style: 'switch', value: null }])) {
    problems.push(`grid pytest args: the chosen arguments are wrong: ${JSON.stringify(chosen)}`);
  }
}

// ── dashboard.js ──────────────────────────────────────────────────────────────

function checkDashboard() {
  const [H0, H1, H2, H3, H4, H5] = HOSTILE_TEXT;
  const files = { respond: () => json({}) };
  const { ctx, els } = makeContext(files);
  load(ctx, 'dashboard.js');
  evalIn(ctx, "_dEl('dashPodToggle').setAttribute('aria-expanded', 'false')");
  evalIn(ctx, "_dEl('dashPodView').hidden = true");
  evalIn(ctx, "_dEl('dashRunToggle').setAttribute('aria-expanded', 'false')");
  evalIn(ctx, "_dEl('dashRunView').hidden = true");
  evalIn(ctx, "_dEl('dashTestReportToggle').setAttribute('aria-expanded', 'false')");
  evalIn(ctx, "_dEl('dashTestReportView').hidden = true");
  evalIn(ctx, 'dashTogglePods()');
  if (els.dashPodToggle.getAttribute('aria-expanded') !== 'true' || els.dashPodView.hidden
      || els.dashPodToggle.textContent !== '▼ Collapse') {
    problems.push('dashboard pods: expand did not reveal the pod view');
  }
  evalIn(ctx, 'dashTogglePods()');
  if (els.dashPodToggle.getAttribute('aria-expanded') !== 'false' || !els.dashPodView.hidden
      || els.dashPodToggle.textContent !== '▶ Expand') {
    problems.push('dashboard pods: collapse did not hide the pod view');
  }
  const n = H0;                                        // a number field that holds markup
  evalIn(ctx, `Object.assign(_dash.f, ${JSON.stringify({ status: 'failed', test: H0, env: H1, browser: H2, pod: H3 })})`);
  const filterQuery = evalIn(ctx, '_dashQuery().toString()');
  if (!filterQuery.includes('status=failed') || !filterQuery.includes('test=')
      || !filterQuery.includes('env=')) {
    problems.push(`dashboard filters: test status/search/environment were not sent: ${filterQuery}`);
  }
  evalIn(ctx, `_renderPods(${JSON.stringify([
    { pod: H0, browser: H1, runs: n, chunks: n, tests: n, passed: n, failed: n, last_ms: n },
    { pod: H2, browser: null, runs: 1, chunks: 1, tests: 3, passed: 2, failed: 1, last_ms: 1700000000000 }])})`);
  evalIn(ctx, `_renderRuns(${JSON.stringify([
    { id: H3, source: H0, started_ms: n, environment: H1, browsers: [H0, H2], status: H4, duration_s: n, pods: [H0, H1],
      totals: { passed: n, failed: n, broken: n, skipped: n }, repo: H5, sha: H0, has_report: true },
    { id: H1, source: 'grid', started_ms: 1700000000000, environment: null, browsers: [], status: 'passed', duration_s: 3,
      pods: [], totals: { passed: 1, failed: 0, broken: 0, skipped: 0 }, repo: '', sha: '', has_report: false }])})`);
  evalIn(ctx, `_renderTestReports(${JSON.stringify([
    { name: H0, last_outcome: H1, last_duration_s: n, browsers: [H0, H1], runs: 2, executions: 3,
      passed: 1, failed: 1, broken: 0, pass_rate: 33, last_run_ms: n, last_run_id: H2,
      run_reports: [{ run_id: H3, source: H4, uid: H0, browser: H1, outcome: H2 }] },
  ])})`);
  evalIn(ctx, '_dash.canDeleteRuns = true');
  evalIn(ctx, `_renderRuns(${JSON.stringify([
    { id: H3, source: H0, started_ms: 1700000000000, environment: H1, browsers: [H0], status: H4, duration_s: 3,
      pods: [H1], totals: { passed: 1, failed: 0, broken: 0, skipped: 0 }, repo: '', sha: '', has_report: false }])})`);
  evalIn(ctx, `_renderKpis(${JSON.stringify({ runs: n, running: n, failed_runs: n, total: n, passed: n, failed: n, broken: n, skipped: n,
    pass_rate: n, avg_test_s: n, pods: n })})`);
  evalIn(ctx, `_renderBanner(${JSON.stringify({ sources: { grid: { configured: true, reachable: false, error: H0 } },
    grid_runs_skipped: n, grid_runs_capped: n, grid_runs_examined: n, grid_runs_matched: n, runs: [] })})`);
  evalIn(ctx, `_renderFilters(${JSON.stringify({ environments: [H0], browsers: [H1], pods: [H2] })})`);
  const chunk = { chunk_id: H2, browser: H0, pod: H1, status: H4, state: H5, passed: n, failed: n, broken: n, skipped: n,
    duration_s: n, has_log: true, tests: [{ name: H0, outcome: H1, duration_s: n, uid: H2, has_report: true }] };
  evalIn(ctx, `_renderDetail(${JSON.stringify({ run: { id: H3, source: 'grid', status: H4, environment: H0, requested_by: H1, repo: H2,
    sha: H3, started_ms: n, duration_s: n, has_report: true }, chunks: [chunk], hidden_chunks: 0 })}, 'grid', ${JSON.stringify(H3)})`);
  evalIn(ctx, `_dash.logs = { stdout: '', stderr: '', tests: ${JSON.stringify([{ nodeid: H0, outcome: H1, duration: n, message: H2 },
    { nodeid: H3, outcome: H4, duration: [1], message: { a: 1 } }])} }; dashLogTab('tests')`);

  const parts = { pods: els.dashPodBody.innerHTML, runs: els.dashRunBody.innerHTML,
    testReports: els.dashTestReportBody.innerHTML, kpis: els.dashKpis.innerHTML,
    banner: els.dashBanner.innerHTML, chips: els.dashChips.innerHTML, filters: els.dfEnv.innerHTML + els.dfBrowser.innerHTML + els.dfPod.innerHTML,
    chunks: els.dashChunkBody.innerHTML, logTests: els.dashLogTests.innerHTML };
  for (const [name, html] of Object.entries(parts)) {
    if (!html && name !== 'chips') problems.push(`dashboard ${name}: nothing was rendered`);
    audit(html, `dashboard ${name}`);
    if (name !== 'chips') mustContainEscaped(html, `dashboard ${name}`);
  }
  els.dashRunToggle.setAttribute('aria-expanded', 'false');
  els.dashRunView.hidden = true;
  evalIn(ctx, 'dashToggleRuns()');
  if (els.dashRunToggle.getAttribute('aria-expanded') !== 'true' || els.dashRunView.hidden
      || els.dashRunToggle.textContent !== '▼ Collapse') {
    problems.push('dashboard runs: expand did not reveal the run view');
  }
  evalIn(ctx, 'dashToggleRuns()');
  if (els.dashRunToggle.getAttribute('aria-expanded') !== 'false' || !els.dashRunView.hidden
      || els.dashRunToggle.textContent !== '▶ Expand') {
    problems.push('dashboard runs: collapse did not hide the run view');
  }
  evalIn(ctx, 'dashToggleTestReports()');
  if (els.dashTestReportToggle.getAttribute('aria-expanded') !== 'true' || els.dashTestReportView.hidden
      || els.dashTestReportToggle.textContent !== '▼ Collapse') {
    problems.push('dashboard test reports: expand did not reveal the report view');
  }
  evalIn(ctx, 'dashToggleTestReports()');
  if (els.dashTestReportToggle.getAttribute('aria-expanded') !== 'false' || !els.dashTestReportView.hidden
      || els.dashTestReportToggle.textContent !== '▶ Expand') {
    problems.push('dashboard test reports: collapse did not hide the report view');
  }
}

function checkScheduler() {
  const [H0, H1, H2, H3] = HOSTILE_TEXT;
  const { ctx, els } = makeContext({ respond: () => json({}) });
  load(ctx, 'scheduler.js');
  evalIn(ctx, `_sJobs = ${JSON.stringify([
    { id: H0, name: H1, enabled: true, calendar: { enabled: true, timezone: H2, weekdays: [0], times: ['09:00'] },
      hook: { enabled: true, has_secret: true, token_hint: H3 }, config: { tests: [H0] }, next_run: '2026-11-25T09:00:00+00:00' }
  ])}; _sRenderList();`);
  evalIn(ctx, `_sExecutions = ${JSON.stringify([
    { id: H2, job_name: H0, trigger_type: H1, created_at: '2026-11-25T09:00:00+00:00',
      status: 'completed', run_id: H2, run_status: 'completed', error: H3,
      notification_status: 'failed', notification_error: H3 }
  ])}; _sRenderExecutions();`);
  const text = (node) => [node?.textContent || '', ...(node?.children || []).map(text)].join('');
  if (!text(els.schedList).includes(H1)) problems.push('scheduler list: hostile schedule name was not rendered as text');
  if (!text(els.schedList).includes('Run now')) problems.push('scheduler list: schedule cards lack Run now');
  if (!text(els.schedExecutionBody).includes(H3)) problems.push('scheduler executions: hostile error was not rendered as text');
  if (!text(els.schedExecutionBody).includes(H2)) problems.push('scheduler executions: execution id was not rendered as text');
  if (!text(els.schedExecutionBody).includes('View report')) {
    problems.push('scheduler executions: completed Grid runs have no report action');
  }
  if ((els.schedList.children || []).some(node => node.innerHTML)) problems.push('scheduler list: unexpected HTML rendering');
  evalIn(ctx, `_sArgDefs = ${JSON.stringify([
    { flag: '--env', label: H0, kind: 'choice', style: 'separate', values: ['int', 'prod'], default: 'int' },
    { flag: '--hidden', label: 'Hidden option', kind: 'choice', style: 'separate',
      values: ['fixed'], default: 'fixed', visible: false },
  ])}; _sRenderArgs({ '--env': 'prod' }); _sUpdatePreview();`);
  const argsText = text(els.schedArgs);
  if (!argsText.includes(H0) || !els.schedArgs.children.length) {
    problems.push('scheduler args: visible Grid arguments were not rendered');
  }
  if (argsText.includes('Hidden option')) problems.push('scheduler args: hidden Grid arguments became visible');
  if (els.schedConfigPreview.textContent !== '0 test selections · coordinator default browser · pytest --env prod') {
    problems.push('scheduler args: the selected pytest option was not included in the preview');
  }
  const envSelect = els.schedArgs.children[0]?.children.find(node => node.dataset?.schedArg === '--env');
  if (!envSelect || envSelect.style.width !== '16ch' || envSelect.style.maxWidth !== '100%') {
    problems.push(`scheduler args: choice width was not sized from its values (${JSON.stringify({
      found: !!envSelect, width: envSelect?.style.width, maxWidth: envSelect?.style.maxWidth,
    })})`);
  }
}

(async () => {
  try {
    await checkGrid();
    checkDashboard();
    checkScheduler();
  } catch (e) {
    problems.push(`the check itself crashed: ${e && e.stack || e}`);
  }
  if (problems.length) {
    console.log(`${problems.length} problem(s):\n- ${[...new Set(problems)].slice(0, 25).join('\n- ')}`);
    process.exit(1);
  }
  console.log('OK');
})();
