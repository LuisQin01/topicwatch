'use strict';
const $ = (selector) => document.querySelector(selector);
const labels = {queued:'排队中',running:'运行中',stopping:'正在停止',cancelled:'已停止',interrupted:'已中断',completed:'已完成',completed_with_warnings:'完成（有警告）',failed:'失败',planning:'规划',searching:'搜索',reading:'读取正文',evaluating:'筛选与证据核对',reviewing:'逐条证据审查',archiving:'归档',finalizing:'生成简报',new:'新增',updated:'更新',duplicate:'重复',excluded:'排除',failed_items:'失败',needs_review:'待确认',pending:'未完成'};
const label = (key) => labels[key] || key;
function notify(message) { $('#feedback').textContent = message; }
async function api(path, options = {}) {
  const response = await fetch(path, {credentials:'same-origin', ...options});
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error?.message || '请求失败，请稍后重试');
    error.detail = data.error?.detail;
    error.status = response.status;
    throw error;
  }
  return data;
}
const write = (path, body = {}, method = 'POST', headers = {}) => api(path, {method, headers:{'Content-Type':'application/json', ...headers}, body:JSON.stringify(body)});
const topicForm = $('#topic-form');
if (topicForm) topicForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = topicForm.querySelector('button[type=submit]');
  const errorBox = topicForm.querySelector('.form-error');
  button.disabled = true; errorBox.textContent = '';
  const values = new FormData(topicForm);
  const payload = {title:values.get('title'),description:values.get('description'),language_preference:values.get('language_preference'),max_new_items:Number(values.get('max_new_items')),allowed_domains:values.get('allowed_domains').split(/[,，\s]+/).filter(Boolean)};
  try {
    const id = topicForm.dataset.topicId;
    const topic = await write(id ? `/api/topics/${encodeURIComponent(id)}` : '/api/topics', payload, id ? 'PATCH' : 'POST');
    location.assign(`/topics/${encodeURIComponent(topic.id)}`);
  } catch (error) { errorBox.textContent = error.message; button.disabled = false; }
});
const startButton = $('[data-start-topic]');
if (startButton) {
  const key = crypto.randomUUID();
  startButton.addEventListener('click', async () => {
    startButton.disabled = true;
    try {
      const run = await write(`/api/topics/${encodeURIComponent(startButton.dataset.startTopic)}/runs`, {}, 'POST', {'Idempotency-Key':key});
      location.assign(`/runs/${encodeURIComponent(run.id)}`);
    } catch (error) {
      if (error.detail?.run_id) location.assign(`/runs/${encodeURIComponent(error.detail.run_id)}`);
      else { notify(error.message); startButton.disabled = false; }
    }
  });
}
const runPage = $('#run-page');
if (runPage) {
  const path = `/api/runs/${encodeURIComponent(runPage.dataset.runId)}`;
  let afterSeq = 0, timer = null, polling = false, stopped = false;
  const active = new Set(['queued','running','stopping']);
  async function poll() {
    if (polling || stopped) return;
    polling = true;
    let again = true;
    try {
      const run = await api(path);
      $('#run-status').textContent = label(run.status);
      $('#run-phase').textContent = label(run.phase);
      $('#stop-reason').textContent = run.stop_reason || '';
      $('#cancel-run').hidden = !active.has(run.status);
      $('#cancel-run').disabled = run.status === 'stopping';
      $('#resume-run').hidden = run.status !== 'interrupted';
      $('#budget').textContent = JSON.stringify(run.budget, null, 2);
      const metrics = $('#counters'); metrics.replaceChildren();
      for (const [key,value] of Object.entries(run.counters || {})) {
        const dt = document.createElement('dt'), dd = document.createElement('dd');
        dt.textContent = label(key); dd.textContent = String(value); metrics.append(dt, dd);
      }
      // Drain one page per tick: large histories remain responsive and ordered.
      const events = await api(`${path}/events?after_seq=${afterSeq}&limit=100`);
      for (const item of events.items) {
        const li = document.createElement('li');
        li.textContent = `${item.seq} · ${item.timestamp || ''} · ${item.type} ${JSON.stringify(item.payload || {})}`;
        $('#events').append(li);
      }
      afterSeq = events.next_seq;
      try {
        const brief = await api(`${path}/brief`);
        $('#brief').textContent = brief.text;
        $('#brief-marker').textContent = brief.partial ? '（部分结果）' : '（完整）';
      } catch (error) { if (error.status === 404) $('#brief').textContent = '简报尚未生成'; else throw error; }
      again = active.has(run.status) || events.has_more;
      $('#poll-status').textContent = again ? '每秒读取一次实际运行状态' : '已读取保存的最终状态';
    } catch (error) {
      $('#poll-status').textContent = `${error.message}；3 秒后重试。`;
      timer = setTimeout(poll, 3000); polling = false; return;
    }
    polling = false;
    if (again) timer = setTimeout(poll, 1000);
  }
  for (const action of ['cancel','resume']) $(`#${action}-run`).addEventListener('click', async (event) => {
    event.currentTarget.disabled = true;
    try { await write(`${path}/${action}`); clearTimeout(timer); await poll(); }
    catch (error) { notify(error.message); }
    finally { $(`#${action}-run`).disabled = false; }
  });
  window.addEventListener('pagehide', () => { stopped = true; clearTimeout(timer); });
  poll();
}
