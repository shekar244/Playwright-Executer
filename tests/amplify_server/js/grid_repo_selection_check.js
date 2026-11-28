'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

async function exercise({ activePath = '', treePath, loadTree = true, failReload = false, changeActivePath = '', holdTree = false }) {
  const elements = new Map();
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, { value: '', textContent: '', className: '', style: {}, disabled: false });
    return elements.get(id);
  };
  element('repo').value = activePath;
  element('gridTests').value = 'tests/ui/test_login.py';
  element('gridChunk').value = '3';
  const requests = [];
  let failTree = false;
  let releaseTree;
  const document = {
    getElementById: element,
    addEventListener() {},
    querySelectorAll: (selector) => selector === '#gridBrowsers input:checked' ? [{ value: 'edge' }] : [],
  };
  const context = vm.createContext({
    document, console, URLSearchParams, setInterval() {}, clearInterval() {},
    fetch: async (url, opts = {}) => {
      requests.push({ url, opts });
      if (url.startsWith('/api/grid/test-tree')) {
        if (failTree) return { ok: false, status: 500, json: async () => ({ error: 'tree unavailable' }) };
        if (holdTree) await new Promise((resolve) => { releaseTree = resolve; });
        return { ok: true, json: async () => ({ path: treePath, repo: 'qe', sha: '1234567', tree: { path: 'tests' } }) };
      }
      if (url === '/api/grid/runs' && opts.method === 'POST') {
        return { ok: true, json: async () => ({ run_id: 'run-1', chunks_queued: 1, browsers: ['edge'] }) };
      }
      throw new Error(`Unexpected request: ${url}`);
    },
  });
  for (const file of ['grid.js', 'grid_picker.js']) {
    vm.runInContext(fs.readFileSync(path.join(process.argv[2], file), 'utf8'), context, { filename: file });
  }
  context._gridSelFromText = () => {};
  context._gridRenderTree = () => {};
  context._gridLoadPods = async () => {};
  context._gridLoadRuns = async () => {};
  context._gridLoadRunDetail = () => {};
  const treeLoading = loadTree ? context.gridLoadTree(false) : null;
  if (treeLoading && !holdTree) await treeLoading;
  if (holdTree) {
    await context.gridLoadTree(false);
    assert.equal(requests.filter((entry) => entry.url.startsWith('/api/grid/test-tree')).length, 1);
  }
  if (failReload) {
    failTree = true;
    await context.gridLoadTree(true);
  }
  if (changeActivePath) element('repo').value = changeActivePath;
  await context.gridStartRun();
  if (holdTree) {
    releaseTree();
    await treeLoading;
  }
  const request = requests.find((entry) => entry.url === '/api/grid/runs');
  return { payload: request && JSON.parse(request.opts.body), message: element('gridStartMsg').textContent };
}

(async () => {
  const fallback = await exercise({ treePath: '/workspaces/1/repos/qe' });
  assert.equal(fallback.payload.repo_path, '/workspaces/1/repos/qe');

  const explicit = await exercise({ activePath: '/workspaces/1/repos/active', treePath: '/resolved/active' });
  assert.equal(explicit.payload.repo_path, '/workspaces/1/repos/active');

  const missing = await exercise({});
  assert.equal(missing.payload, undefined);
  assert.match(missing.message, /repository/i);

  const changed = await exercise({ treePath: '/workspaces/1/repos/qe', changeActivePath: '/workspaces/1/repos/other' });
  assert.equal(changed.payload, undefined);
  assert.match(changed.message, /repository changed/i);

  const loading = await exercise({ treePath: '/workspaces/1/repos/qe', holdTree: true });
  assert.equal(loading.payload, undefined);
  assert.match(loading.message, /finish loading/i);

  const failed = await exercise({ treePath: '/workspaces/1/repos/qe', failReload: true });
  assert.equal('repo_path' in failed.payload, false);

  const baked = await exercise({ loadTree: false });
  assert.equal('repo_path' in baked.payload, false);
  console.log('OK');
})().catch((error) => { console.error(error); process.exitCode = 1; });
