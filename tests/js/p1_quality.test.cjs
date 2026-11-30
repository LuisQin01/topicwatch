'use strict';

// Execute the shipped script with a minimal DOM and manually settled API calls.
// No browser/network or third-party JS packages are involved.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const script = readFileSync(path.join(__dirname, '../../src/topicwatch/static/p1.js'), 'utf8');

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}

function harness() {
  class Element {
    constructor() {
      this.value = '';
      this.textContent = '';
      this.disabled = false;
      this.dataset = {topicId: 'topic'};
      this.listeners = new Map();
      this.children = new Map();
      this.nodes = [];
    }
    append(...nodes) { this.nodes.push(...nodes); }
    replaceChildren(...nodes) { this.nodes = nodes; }
    addEventListener(type, handler) { this.listeners.set(type, handler); }
    querySelector(selector) {
      if (!this.children.has(selector)) this.children.set(selector, new Element());
      return this.children.get(selector);
    }
    dispatch(type) {
      // Deliberately allow submit dispatch even on a disabled button: the
      // handler must protect keyboard/programmatic submissions as well.
      return this.listeners.get(type)?.({preventDefault() {}});
    }
  }
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const reads = [], writes = [], notifications = [], requests = [];
  const document = {
    querySelector: () => get('p1-workspace'),
    getElementById: get,
    createElement: tag => Object.assign(new Element(), {tag}),
    createTextNode: text => Object.assign(new Element(), {textContent: text}),
  };
  class FormData {
    constructor() {
      this.values = new Map([
        ['document_id', get('quality-document').value],
        ['label', get('quality-label').value],
        ['note', get('quality-note').value],
      ]);
    }
    get(name) { return this.values.get(name); }
  }
  vm.runInNewContext(script, {
    document, FormData,
    api(url) {
      const request = {url, ...deferred()};
      requests.push(request);
      if (url.endsWith('/quality')) reads.push(request);
      return request.promise;
    },
    write(url, payload, method) {
      const request = {url, payload: JSON.parse(JSON.stringify(payload)), method, ...deferred()};
      writes.push(request);
      return request.promise;
    },
    notify: message => notifications.push(message),
    setInterval: () => 1, clearInterval() {}, window: {addEventListener() {}},
  }, {filename: 'p1.js'});
  return {
    get, reads, writes, notifications, requests,
    button: get('p1-quality').querySelector('button[type=submit]'),
    error: get('p1-quality').querySelector('.form-error'),
    select(id) { get('quality-document').value = id; get('quality-document').dispatch('change'); },
    submit() { return get('p1-quality').dispatch('submit'); },
  };
}
test('only a successfully loaded selection can be edited and submitted', async () => {
  const h = harness();
  assert.equal(h.button.disabled, true);
  h.select('A');
  assert.equal(h.button.disabled, true);
  assert.equal(h.get('quality-note').disabled, true);
  await h.submit();
  assert.equal(h.writes.length, 0);
  assert.equal(h.button.disabled, true);
  h.reads[0].resolve(response('A note'));
  await flush();
  assert.equal(h.button.disabled, false);
  h.select('B');
  assert.equal(h.get('quality-note').value, '');
  assert.equal(h.get('quality-label').value, '');
  assert.equal(h.button.disabled, true);
  await h.submit();
  assert.equal(h.writes.length, 0);
  h.reads[1].reject(new Error('B load failed'));
  await flush();
  assert.equal(h.button.disabled, true);
  assert.match(h.error.textContent, /B load failed/);
  await h.submit();
  assert.equal(h.writes.length, 0);
  assert.equal(h.button.disabled, true);
  h.select('B');
  h.reads[2].resolve(response('B note'));
  await flush();
  assert.equal(h.button.disabled, false);
  assert.equal(h.get('quality-note').disabled, false);
  // Even a changed selection without its change event must not write A/B fields.
  h.get('quality-document').value = 'C';
  await h.submit();
  assert.equal(h.writes.length, 0);
  h.select('');
  assert.equal(h.get('quality-note').value, '');
  assert.equal(h.get('quality-detail').textContent.includes('B note'), false);
  assert.equal(h.button.disabled, true);
});

for (const outcome of ['success', 'failure']) {
  for (const destination of ['loading B', 'loaded B', 'empty', 'reselected A']) {
    test(`save ${outcome} cannot refresh or report errors on ${destination}`, async () => {
      const h = harness();
      h.select('A');
      h.reads[0].resolve(response('A note'));
      await flush();
      h.get('quality-note').value = 'edited A';
      const saving = h.submit();
      await h.submit();
      assert.equal(h.writes.length, 1, 'duplicate submit is ignored');
      assert.deepEqual(h.writes[0].payload, {labels: ['needs_verification'], note: 'edited A'});
      h.select(destination === 'empty' ? '' : 'B');
      if (destination === 'reselected A') h.select('A');
      if (destination === 'loaded B' || destination === 'reselected A') {
        h.reads.at(-1).resolve(response('current note'));
        await flush();
      }
      const readCount = h.reads.length;
      if (outcome === 'success') h.writes[0].resolve({});
      else h.writes[0].reject(new Error('old A save failed'));
      await flush();
      assert.equal(h.reads.length, readCount, 'old save must not reload current selection');
      await saving;
      assert.equal(h.error.textContent, '', 'old save errors belong to old selection');
      assert.equal(h.button.disabled, destination === 'loading B' || destination === 'empty');
      if (destination === 'loaded B' || destination === 'reselected A') {
        assert.equal(h.get('quality-note').value, 'current note');
      }
      if (destination === 'loading B') {
        await h.submit();
        assert.equal(h.writes.length, 1);
        h.reads.at(-1).resolve(response('B note'));
        await flush();
        assert.equal(h.button.disabled, false);
      }
    });
  }
}

test('imports offer original downloads only when original bytes are available', async () => {
  const h = harness();
  h.requests.find(item => item.url.endsWith('/imports')).resolve({items: [
    {id: 'new/id', filename: 'new.pdf', original_available: true},
    {id: 'archived', filename: 'archived.pdf', original_available: 1, run_id: 'run'},
    {id: 'old', filename: 'old.pdf', original_available: 0},
    {id: 'legacy', filename: 'legacy.pdf'},
  ]});
  await flush();
  const rows = h.get('import-list').nodes;
  assert.equal(rows.length, 4);
  for (const [index, id] of [[0, 'new%2Fid'], [1, 'archived']]) {
    const download = rows[index].nodes.find(node => node.textContent === '下载原件');
    assert.ok(download, 'retained originals need a download link');
    assert.equal(download.href, `/api/topics/topic/imports/${id}/original`);
  }
  for (const row of rows.slice(2)) {
    assert.equal(row.nodes.some(node => node.textContent === '下载原件'), false);
    assert.ok(row.nodes.some(node => node.textContent.includes('旧导入仅保留解析结果')));
  }
});

for (const outcome of ['success', 'failure']) {
  for (const destination of ['empty', 'reselected A']) {
    test(`late load ${outcome} is ignored after selecting ${destination}`, async () => {
      const h = harness();
      h.select('A');
      h.select('');
      if (destination === 'reselected A') {
        h.select('A');
        h.reads[1].resolve(response('new A'));
        await flush();
      }
      if (outcome === 'success') h.reads[0].resolve(response('old A'));
      else h.reads[0].reject(new Error('old load failed'));
      await flush();
      assert.equal(h.get('quality-note').value, destination === 'empty' ? '' : 'new A');
      assert.equal(h.button.disabled, destination === 'empty');
      assert.equal(h.error.textContent, '');
      assert.deepEqual(h.notifications, []);
    });
  }
}

test('save failure preserves the current draft for retry', async () => {
  const h = harness();
  h.select('A');
  h.reads[0].resolve(response('original'));
  await flush();
  h.get('quality-note').value = 'draft';
  const saving = h.submit();
  h.writes[0].reject(new Error('save failed'));
  await saving;
  assert.match(h.error.textContent, /save failed/);
  assert.equal(h.get('quality-note').value, 'draft');
  assert.equal(h.button.disabled, false);
});

test('failed post-save reload leaves saving disabled', async () => {
  const h = harness();
  h.select('A');
  h.reads[0].resolve(response('original'));
  await flush();
  const saving = h.submit();
  h.writes[0].resolve({});
  await flush();
  assert.equal(h.button.disabled, true);
  h.reads[1].reject(new Error('reload failed'));
  await saving;
  assert.equal(h.button.disabled, true);
  assert.match(h.error.textContent, /reload failed/);
  await h.submit();
  assert.equal(h.writes.length, 1);
});

test('switching during the post-save reload cannot restore old fields', async () => {
  const h = harness();
  h.select('A');
  h.reads[0].resolve(response('A note'));
  await flush();
  const saving = h.submit();
  h.writes[0].resolve({});
  await flush();
  assert.match(h.reads[1].url, /\/documents\/A\/quality$/);
  h.select('B');
  h.reads[2].resolve(response('B note'));
  await flush();
  h.reads[1].resolve(response('saved A note'));
  await saving;
  assert.equal(h.get('quality-note').value, 'B note');
  assert.equal(h.button.disabled, false);
  assert.equal(h.error.textContent, '');
});

const flush = () => new Promise(resolve => setImmediate(resolve));
const response = (note, label = 'needs_verification') => ({
  automatic_labels: [], annotation: {labels: [label], note}, link: null,
});

test('late A response cannot replace B fields or be saved to B', async () => {
  const h = harness();
  h.select('A');
  h.select('B');
  h.reads[1].resolve(response('B note', 'primary_source'));
  await flush();
  h.reads[0].resolve(response('A note'));
  await flush();
  assert.equal(h.get('quality-note').value, 'B note');
  assert.equal(h.get('quality-label').value, 'primary_source');
  assert.match(h.get('quality-detail').textContent, /B note/);
  const saving = h.submit();
  assert.equal(h.writes.length, 1);
  assert.match(h.writes[0].url, /\/documents\/B\/quality$/);
  assert.deepEqual(h.writes[0].payload, {labels: ['primary_source'], note: 'B note'});
  h.writes[0].resolve({});
  await flush();
  h.reads.at(-1).resolve(response('B note', 'primary_source'));
  await saving;
});
