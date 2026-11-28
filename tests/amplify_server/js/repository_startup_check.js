'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = process.argv[2];
const template = fs.readFileSync(path.join(root, 'src/amplify_server/templates/base.html'), 'utf8');
const tick = () => new Promise((resolve) => setImmediate(resolve));
const errors = [];
process.on('unhandledRejection', (error) => errors.push(error));

function element(id = '') {
  const classes = new Set(id === 'navbtn-executor' ? ['active'] : []);
  const children = [];
  return {
    id, value: '', textContent: '', innerHTML: '', className: '', style: {}, dataset: {}, children, options: children,
    classList: {
      contains: (name) => classes.has(name),
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      toggle: (name, force) => force ? classes.add(name) : classes.delete(name),
    },
    addEventListener() {},
    append(...items) { children.push(...items); },
    appendChild(item) { children.push(item); },
    replaceChildren(...items) { children.splice(0, children.length, ...items); },
  };
}

async function checkLanding(executorVisible, autoSelect = false, delayFirstWorkspace = false, empty = false, saveFails = false) {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, element(id));
    return elements.get(id);
  };
  const buttons = [get('navbtn-executor'), get('navbtn-repository')];
  const document = {
    body: element('body'), getElementById: get, createElement: () => element(),
    addEventListener() {},
    querySelector: (query) => query === '.tab-btn.active' ? buttons.find((b) => b.classList.contains('active')) : null,
    querySelectorAll: (query) => query === '.tab-btn' ? buttons : [],
  };
  const requests = [];
  let activeSaved = !autoSelect && !saveFails;
  let workspaceRequests = 0;
  const loggedErrors = [];
  let releaseSave;
  let releaseWorkspace;
  const context = vm.createContext({
    document, console: { error: (...args) => loggedErrors.push(args) },
    window: {}, localStorage: { getItem: () => null }, setTimeout, setInterval, clearInterval,
    fetch: async (url, opts = {}) => {
      requests.push(url);
      let data;
      if (url === '/api/config') data = { default_tab: 'repository', ui_tabs: { executor: executorVisible } };
      else if (url === '/api/repos') data = { repos: empty ? [] : [{ name: 'qe', path: '/workspace/repos/qe' }] };
      else if (url === '/api/config/repo-root' && opts.method === 'POST') {
        if (saveFails) return { ok: false, status: 500 };
        if (autoSelect) await new Promise((resolve) => { releaseSave = resolve; });
        activeSaved = true;
        data = { ok: true };
      }
      else if (url === '/api/repo/workspace') {
        const active = activeSaved;
        workspaceRequests += 1;
        if (delayFirstWorkspace && workspaceRequests === 1) {
          await new Promise((resolve) => { releaseWorkspace = resolve; });
        }
        data = { repos: empty ? [] : [{ name: 'qe', path: '/workspace/repos/qe', active, branch: 'main', head: {} }], saved: [] };
      }
      else if (url === '/api/repo/branches') data = { branches: ['main'], current: 'main' };
      else throw new Error(`Unexpected request: ${url}`);
      return { ok: true, json: async () => data };
    },
  });
  const scripts = template.matchAll(/<script(?:\s+src="([^"]+)")?\s*>([\s\S]*?)<\/script>/g);
  for (const [, src, code] of scripts) {
    if (code.includes('// ── Shared state')) {
      vm.runInContext(code, context, { filename: 'base.html' });
    } else if (src === '/static/js/executor.js') {
      vm.runInContext(fs.readFileSync(path.join(root, 'src/amplify_server/static/js/executor.js'), 'utf8'), context);
      Object.assign(context, {
        renderExtraOptions() {}, loadPinnedRepos() {}, connectStream() {},
        loadConfigInfo() {}, loadRepoStatus() {}, checkVenvStatus() {}, discoverTests() {},
      });
    } else if (src === '/static/js/repository.js') {
      vm.runInContext(fs.readFileSync(path.join(root, 'src/amplify_server/static/js/repository.js'), 'utf8'), context);
    } else if (!src && code.trim() === 'init();') {
      vm.runInContext(code, context, { filename: 'base.html startup' });
    }
    await tick();
  }
  if (autoSelect) {
    assert.equal(typeof releaseSave, 'function', `save did not start: ${requests.join(', ')}; ${errors.map(String)}`);
    releaseSave();
    await tick();
  }
  if (delayFirstWorkspace) {
    assert.equal(workspaceRequests, 2);
    releaseWorkspace();
    await tick();
  }
  await tick();
  assert.deepEqual(errors.map(String), []);
  assert.ok(requests.includes('/api/repo/workspace'), 'repository should load on the landing page');
  if (empty || saveFails) {
    if (saveFails) {
      assert.equal(loggedErrors.length, 1);
      assert.ok(get('log').children.some((entry) => entry.textContent.includes('Could not save the active repository')));
    }
    assert.equal(get('repoActiveEmpty').style.display, '');
    assert.equal(get('repoActive').style.display, 'none');
    return;
  }
  assert.equal(get('repoActName').textContent, 'qe');
  assert.equal(get('repoActPath').textContent, '/workspace/repos/qe');
  assert.equal(get('repoActive').style.display, '');
  if (executorVisible && !autoSelect) {
    const before = workspaceRequests;
    context.switchTab('executor');
    context.switchTab('repository');
    await tick();
    assert.equal(workspaceRequests, before + 1);
    assert.equal(get('repoActName').textContent, 'qe');
  }
}

(async () => {
  await checkLanding(true);
  await checkLanding(false);
  await checkLanding(true, true);
  await checkLanding(false, true, true);
  await checkLanding(true, false, false, true);
  await checkLanding(true, false, false, false, true);
  console.log('OK');
})().catch((error) => { console.error(error); process.exitCode = 1; });
