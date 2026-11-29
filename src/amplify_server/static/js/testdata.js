let _tdFiles = [];
let _tdInitialized = false;
let _tdSelectedSpace = 'grid';
let _tdSelectedFolder = '.';
let _tdExpandedFolders = new Set(['.']);
let _tdRootLabel = 'Repository root';
let _tdJson = null;
let _tdJsonRequest = 0;
let _tdJsonSaving = false;
let _tdJsonSummaries = [];

function _tdFormatBytes(size) {
  if (!size) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = size;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index++;
  }
  return `${value >= 10 || index === 0 ? value.toFixed(0) : value.toFixed(1)} ${units[index]}`;
}

function _tdSetStatus(message, isError) {
  const el = document.getElementById('tdStatus');
  if (!el) return;
  el.textContent = message;
  el.style.color = isError ? 'var(--red)' : 'var(--green)';
}

function _tdSetSelected(files) {
  _tdFiles = Array.from(files || []);
  const selected = document.getElementById('tdSelected');
  const button = document.getElementById('tdUploadBtn');
  if (!selected || !button) return;
  selected.textContent = _tdFiles.length
    ? _tdFiles.map(file => file.name).join(', ')
    : 'Drop files here or choose files from your computer';
  button.disabled = _tdFiles.length === 0;
}

async function _tdLoad() {
  const folder = _tdSelectedFolder || '.';
  const response = await fetch(
    `/api/testdata/tree?space=${encodeURIComponent(_tdSelectedSpace)}&folder=${encodeURIComponent(folder)}`
  );
  const data = await response.json().catch(() => ({ error: 'Could not load Test Data' }));
  if (!response.ok) {
    _tdSetStatus(data.error || 'Could not load Test Data', true);
    return;
  }

  _tdSelectedFolder = data.folder || '.';
  _tdRootLabel = data.label || 'Repository root';
  _tdRenderFolderTree(data.folders || []);
  const current = document.getElementById('tdCurrentFolder');
  if (current) {
    current.textContent = data.server_path || (_tdSelectedFolder === '.'
      ? (data.label || 'Repository root')
      : `${data.label || 'Test Data'} / ${_tdSelectedFolder}`);
  }
  const hint = document.getElementById('tdSpaceHint');
  if (hint) {
    hint.textContent = _tdSelectedSpace === 'grid'
      ? `Grid runs snapshot this user folder automatically. Runner path: ${data.runner_path || '/tmp/grid_test_data'}`
      : 'Repository uploads stay in this worktree; Grid uses only committed repository files.';
  }
  document.querySelectorAll('[data-space]').forEach(button => {
    const selected = button.dataset.space === _tdSelectedSpace;
    button.classList.toggle('active', selected);
    button.setAttribute('aria-pressed', String(selected));
  });

  const rows = document.getElementById('tdFileRows');
  if (!rows) return;
  const files = data.files || [];
  rows.innerHTML = files.length ? files.map(file => `
    <tr>
      <td style="font-family:var(--mono);">${escHtml(file.name)}</td>
      <td>${escHtml(_tdFormatBytes(file.size))}</td>
      <td>${escHtml(file.modified ? new Date(file.modified * 1000).toLocaleString() : '')}</td>
      <td>${file.name.toLowerCase().endsWith('.json')
        ? `<button type="button" class="btn btn-sm td-json-open" data-name="${escHtml(file.name)}">View / edit JSON</button> `
        : ''}<button type="button" class="btn btn-sm td-delete" data-name="${escHtml(file.name)}">Delete</button></td>
    </tr>
  `).join('') : '<tr><td colspan="4" class="hint">This folder has no files.</td></tr>';
  _tdSetStatus(`${data.server_path || data.repo || 'Test Data'}: ${files.length} file(s)`, false);
}

function _tdRenderFolderTree(folders) {
  const tree = document.getElementById('tdFolderTree');
  if (!tree) return;
  tree.innerHTML = '';

  const root = { path: '.', name: _tdRootLabel, children: [] };
  const nodes = new Map([[ '.', root ]]);

  (folders || [])
    .filter(folderEntry => folderEntry.path !== '.')
    .sort((a, b) => a.path.localeCompare(b.path))
    .forEach(folderEntry => {
      const parts = folderEntry.path.split('/').filter(Boolean);
      let parentPath = '.';
      let parent = root;

      parts.forEach((part, index) => {
        const path = index === 0 ? part : `${parts.slice(0, index + 1).join('/')}`;
        let node = nodes.get(path);
        if (!node) {
          node = { path, name: part, children: [] };
          nodes.set(path, node);
          parent.children.push(node);
        }
        parent = node;
        parentPath = path;
      });
    });

  function addNode(node, depth) {
    const row = document.createElement('div');
    row.className = 'td-folder-row';
    row.style.paddingLeft = `${depth * 14}px`;

    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'td-folder-toggle';
    if (!node.children.length) toggle.classList.add('empty');
    toggle.textContent = _tdExpandedFolders.has(node.path) ? '▾' : '▸';
    toggle.setAttribute('aria-label', _tdExpandedFolders.has(node.path) ? 'Collapse folder' : 'Expand folder');
    toggle.onclick = event => {
      event.stopPropagation();
      if (_tdExpandedFolders.has(node.path)) _tdExpandedFolders.delete(node.path);
      else _tdExpandedFolders.add(node.path);
      _tdRenderFolderTree(folders);
    };

    const folder = document.createElement('button');
    folder.type = 'button';
    folder.className = 'td-folder';
    if (node.path === _tdSelectedFolder) folder.classList.add('selected');
    folder.style.flex = '1';

    const icon = document.createElement('span');
    icon.textContent = '📁';
    const name = document.createElement('span');
    name.className = 'td-folder-name';
    name.textContent = node.name;
    name.title = node.path;
    folder.appendChild(icon);
    folder.appendChild(name);
    folder.onclick = () => {
      _tdSelectedFolder = node.path;
      _tdLoad();
    };

    row.appendChild(toggle);
    row.appendChild(folder);
    tree.appendChild(row);

    if (_tdExpandedFolders.has(node.path)) {
      node.children
        .sort((a, b) => a.name.localeCompare(b.name))
        .forEach(child => addNode(child, depth + 1));
    }
  }

  root.children.sort((a, b) => a.name.localeCompare(b.name));
  addNode(root, 0);
}

async function _tdUpload() {
  if (!_tdFiles.length) return;
  const folder = _tdSelectedFolder || '.';
  const form = new FormData();
  form.append('folder', folder);
  _tdFiles.forEach(file => form.append('files', file));
  form.append('space', _tdSelectedSpace);

  const button = document.getElementById('tdUploadBtn');
  if (button) button.disabled = true;
  const response = await fetch('/api/testdata/upload', { method: 'POST', body: form });
  const data = await response.json().catch(() => ({ error: 'Upload failed' }));
  if (!response.ok) {
    _tdSetStatus(data.error || 'Upload failed', true);
  } else {
    const parts = [];
    if (data.uploaded?.length) parts.push(`${data.uploaded.length} uploaded`);
    if (data.replaced?.length) parts.push(`${data.replaced.length} replaced`);
    _tdSetStatus(parts.join(', ') || 'Upload complete', false);
  }
  _tdSetSelected([]);
  await _tdLoad();
  if (button) button.disabled = _tdFiles.length === 0;
}

async function _tdDelete(name) {
  const folder = _tdSelectedFolder || '.';
  const response = await fetch('/api/testdata/file', {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ space: _tdSelectedSpace, folder, name }),
  });
  const data = await response.json().catch(() => ({ error: 'Delete failed' }));
  if (!response.ok) {
    _tdSetStatus(data.error || 'Delete failed', true);
  } else {
    _tdSetStatus(`Deleted ${name}`, false);
  }
  await _tdLoad();
}

function initTestData() {
  const input = document.getElementById('tdFiles');
  const drop = document.getElementById('tdDrop');
  const upload = document.getElementById('tdUploadBtn');
  const refresh = document.getElementById('tdRefresh');

  if (input) input.onchange = event => _tdSetSelected(event.target.files);
  if (upload) upload.onclick = _tdUpload;
  if (refresh) refresh.onclick = _tdLoad;
  document.querySelectorAll('[data-space]').forEach(button => {
    button.onclick = () => {
      _tdSelectedSpace = button.dataset.space || 'grid';
      _tdSelectedFolder = '.';
      _tdExpandedFolders = new Set(['.']);
      _tdLoad();
    };
  });

  if (drop) {
    drop.ondragover = event => {
      event.preventDefault();
      drop.classList.add('dragging');
    };
    drop.ondragleave = () => drop.classList.remove('dragging');
    drop.ondrop = event => {
      event.preventDefault();
      drop.classList.remove('dragging');
      _tdSetSelected(event.dataTransfer?.files);
    };
  }

  const rows = document.getElementById('tdFileRows');
  if (rows) rows.onclick = event => {
    const json = event.target.closest('.td-json-open');
    if (json) { _tdOpenJson(json.dataset.name); return; }
    const button = event.target.closest('.td-delete');
    if (button) _tdDelete(button.dataset.name);
  };
  document.getElementById('tdJsonSave').onclick = _tdSaveJson;
  document.getElementById('tdJsonClose').onclick = _tdCloseJson;
  document.getElementById('tdJsonCollapse').onclick = () => {
    document.querySelectorAll('#tdJsonRows details').forEach(row => { row.open = false; });
  };

  if (!_tdInitialized) _tdInitialized = true;
  _tdLoad();
}

function _tdJsonStatus(message, error = false) {
  const status = document.getElementById('tdJsonStatus');
  status.textContent = message;
  status.style.color = error ? 'var(--red)' : 'var(--text-muted)';
}

function _tdCloseJson() {
  if (_tdJsonSaving) return false;
  if (_tdJson?.dirty && !confirm('Discard unsaved JSON changes?')) return false;
  _tdJsonRequest++;
  _tdJson = null;
  _tdJsonSummaries = [];
  document.getElementById('tdJsonRows').replaceChildren();
  document.getElementById('tdJsonEditor').hidden = true;
  return true;
}

async function _tdOpenJson(name) {
  if (!_tdCloseJson()) return;
  const request = ++_tdJsonRequest;
  const file = { space: _tdSelectedSpace, folder: _tdSelectedFolder, name };
  document.getElementById('tdJsonEditor').hidden = false;
  document.getElementById('tdJsonTitle').textContent = `${file.space} / ${file.folder} / ${name}`;
  document.getElementById('tdJsonSave').disabled = true;
  _tdJsonStatus('Loading JSON…');
  try {
    const response = await fetch(`/api/testdata/json?${new URLSearchParams(file)}`);
    const data = await response.json();
    if (request !== _tdJsonRequest) return;
    if (!response.ok) throw new Error(data.error || 'Could not load JSON');
    _tdJson = { ...file, version: data.version, holder: { value: JSON.parse(data.content) }, dirty: data.converted === true };
    _tdRenderJson();
    document.getElementById('tdJsonSave').disabled = !_tdJson.dirty;
    _tdJsonStatus(_tdJson.dirty
      ? 'Existing scalar values will be saved as strings. Save JSON to apply.'
      : 'Records and sections start collapsed. Values are saved as strings.');
  } catch (error) {
    if (request === _tdJsonRequest) _tdJsonStatus(error.message, true);
  }
}

function _tdJsonLabel(value, key) {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    for (const name of ['name', 'tag', 'title', 'id']) {
      if (['string', 'number'].includes(typeof value[name]) && String(value[name])) {
        return `${value[name]} · ${key}`;
      }
    }
  }
  return String(key);
}

function _tdJsonChanged() {
  _tdJson.dirty = true;
  document.getElementById('tdJsonSave').disabled = false;
  _tdJsonStatus('Unsaved changes');
  _tdJsonSummaries.forEach(({ summary, parent, key }) => {
    summary.textContent = _tdJsonLabel(parent[key], key);
  });
}

function _tdJsonNode(parent, initialKey, editableKey = true) {
  let key = initialKey;
  const value = parent[key];
  if (value !== null && typeof value === 'object') {
    const details = document.createElement('details');
    details.className = 'td-json-node';
    const summary = document.createElement('summary');
    summary.textContent = _tdJsonLabel(value, key);
    details.append(summary);
    _tdJsonSummaries.push({ summary, parent, key });
    let loaded = false;
    details.addEventListener('toggle', () => {
      if (!details.open || loaded) return;
      loaded = true;
      const children = document.createElement('div');
      children.className = 'td-json-children';
      const entries = Object.keys(value);
      entries.forEach(child => children.append(_tdJsonNode(value, child, !Array.isArray(value))));
      if (!entries.length) children.textContent = Array.isArray(value) ? 'Empty array' : 'Empty section';
      details.append(children);
    });
    return details;
  }
  const row = document.createElement('div');
  row.className = 'td-json-field';
  const keyInput = document.createElement('input');
  keyInput.value = key;
  keyInput.readOnly = !editableKey;
  keyInput.setAttribute('aria-label', `Key ${key}`);
  keyInput.addEventListener('input', _tdJsonChanged);
  keyInput.addEventListener('change', () => {
    const next = keyInput.value;
    if (next !== key && Object.hasOwn(parent, next)) {
      keyInput.setCustomValidity('This key already exists in the section.');
      _tdJsonStatus('This key already exists in the section.', true);
      return;
    }
    keyInput.setCustomValidity('');
    if (next === key) return;
    Object.defineProperty(parent, next, { value: parent[key], enumerable: true, writable: true, configurable: true });
    delete parent[key];
    key = next;
    _tdJsonChanged();
  });
  const input = document.createElement('textarea');
  input.setAttribute('aria-label', `Value for ${key}`);
  input.value = value;
  input.addEventListener('input', () => {
    parent[key] = input.value;
    _tdJsonChanged();
  });
  row.append(keyInput, input);
  return row;
}

function _tdRenderJson() {
  const rows = document.getElementById('tdJsonRows');
  rows.replaceChildren();
  _tdJsonSummaries = [];
  const root = _tdJson.holder.value;
  const isRecord = root && !Array.isArray(root) && typeof root === 'object'
    && ['name', 'tag'].some(key => typeof root[key] === 'string');
  if (root !== null && typeof root === 'object' && !isRecord) {
    Object.keys(root).forEach(key => rows.append(_tdJsonNode(root, key, !Array.isArray(root))));
    if (!Object.keys(root).length) rows.textContent = 'Empty JSON';
  } else rows.append(_tdJsonNode(_tdJson.holder, 'value', false));
}

async function _tdSaveJson() {
  if (!_tdJson || _tdJsonSaving) return;
  const invalid = [...document.querySelectorAll('#tdJsonRows input, #tdJsonRows textarea')]
    .find(input => !input.checkValidity());
  if (invalid) {
    _tdJsonStatus('Correct invalid fields before saving.', true);
    invalid.reportValidity();
    return;
  }
  _tdJsonSaving = true;
  document.getElementById('tdJsonSave').disabled = true;
  document.getElementById('tdJsonRows').inert = true;
  try {
    const { space, folder, name, version } = _tdJson;
    const response = await fetch('/api/testdata/json', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ space, folder, name, version, content: JSON.stringify(_tdJson.holder.value, null, 2) + '\n' }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Could not save JSON');
    _tdJson.version = data.version;
    _tdJson.dirty = false;
    _tdJsonStatus('JSON saved.');
  } catch (error) {
    _tdJsonStatus(error.message, true);
  } finally {
    _tdJsonSaving = false;
    document.getElementById('tdJsonRows').inert = false;
    document.getElementById('tdJsonSave').disabled = !_tdJson.dirty;
  }
}

window.addEventListener('beforeunload', event => {
  if (!_tdJson?.dirty) return;
  event.preventDefault();
  event.returnValue = '';
});
