'use strict';
(() => {
  const page = document.querySelector('#p1-workspace');
  if (!page) return;
  const topic = encodeURIComponent(page.dataset.topicId);
  const root = `/api/topics/${topic}`;
  const get = id => document.getElementById(id);
  const display = (id, value) => { get(id).textContent = typeof value === 'string' ? value : JSON.stringify(value, null, 2); };
  const localTime = value => value ? new Date(value).toLocaleString() : '未设置';
  const states = {not_run:'尚未执行（fixture模式不调用模型，分组需至少两份资料）', running:'进行中', completed:'已完成', stale:'已过期，请重新生成', unavailable:'服务未返回可用结果', cancelled:'已取消', cleared:'已清除', failed:'失败', not_run_fixture:'fixture 模式未发送网络请求', budget_exhausted:'已到本次预算上限', reachable:'可访问', unavailable_link:'链接不可用', restricted:'访问受限', unknown:'状态未知', local_upload:'本地上传，无公网链接', not_checked_budget:'请求预算已用完，尚未检查'};
  const qualityLabels = {source_not_independently_verified:'来源未独立核验', author_provided:'来源提供作者', author_missing:'缺少作者', published_date_provided:'来源提供发布日期', published_date_missing:'缺少发布日期', local_upload:'本地上传', has_limitations:'有已记录的限制', link_unavailable:'链接不可用', primary_source:'一手来源', peer_reviewed:'经过同行评审', official_documentation:'官方文档', needs_verification:'需要核验', outdated:'内容已过时'};
  let preparedId = null;
  function link(documentId, title) {
    const a = document.createElement('a');
    a.href = `/documents/${encodeURIComponent(documentId)}?topic_id=${topic}`;
    a.textContent = title || documentId;
    return a;
  }
  function form(id, handler) {
    const element = get(id);
    element.addEventListener('submit', async event => {
      event.preventDefault();
      const button = element.querySelector('button[type=submit]');
      button.disabled = true;
      element.querySelector('.form-error').textContent = '';
      try { await handler(new FormData(element)); }
      catch (error) { element.querySelector('.form-error').textContent = error.message; }
      finally { button.disabled = false; }
    });
  }
  function action(id, handler) {
    get(id).addEventListener('click', async () => {
      get(id).disabled = true;
      try { await handler(); } catch (error) { notify(error.message); }
      finally { get(id).disabled = false; }
    });
  }
  async function schedule(populate = true) {
    const data = await api(`${root}/schedule`);
    if (populate) {
      get('p1-schedule').elements.enabled.checked = !!data.enabled;
      get('schedule-interval').value = data.interval_minutes || 1440;
      get('p1-schedule').elements.check_links.checked = !!data.check_links;
    }
    display('schedule-state', `${data.enabled ? '已启用' : '已暂停'} · 下次：${localTime(data.next_run_at)}${data.last_error ? ' · 上次错误：' + data.last_error : ''}`);
    if (data.last_run_id) {
      const a = document.createElement('a'); a.href = `/runs/${encodeURIComponent(data.last_run_id)}`;
      a.textContent = ' 查看最近定时运行'; get('schedule-state').append(a);
    }
  }
  form('p1-schedule', async data => {
    const payload = {enabled: data.has('enabled'), interval_minutes: Number(data.get('interval_minutes')), check_links: data.has('check_links')};
    if (data.get('next_run_at')) payload.next_run_at = new Date(data.get('next_run_at')).toISOString();
    await write(`${root}/schedule`, payload, 'PUT');
    get('schedule-next').value = '';
    await schedule(); notify('计划已保存');
  });
  async function reminders() {
    const data = await api(`${root}/reminders`);
    get('reminder-list').replaceChildren();
    for (const item of data.items) {
      const li = document.createElement('li');
      li.textContent = `${item.title} · ${localTime(item.due_at)} · ${item.acknowledged ? '已处理' : item.due ? '已到期' : '未到期'} `;
      if (!item.acknowledged) {
        const button = document.createElement('button'); button.type = 'button'; button.textContent = '标记已处理';
        button.addEventListener('click', async () => {
          button.disabled = true;
          try { await write(`${root}/reminders/${encodeURIComponent(item.id)}/ack`); await reminders(); }
          catch (error) { notify(error.message); button.disabled = false; }
        }); li.append(button);
      }
      get('reminder-list').append(li);
    }
  }
  form('p1-reminder', async data => {
    await write(`${root}/reminders`, {title: data.get('title'), due_at: new Date(data.get('due_at')).toISOString()});
    get('p1-reminder').reset(); await reminders();
  });
  async function sources() {
    const data = await api(`${root}/sources`);
    get('source-provider').value = data.provider;
    get('source-feeds').value = (data.feed_urls || []).join('\n');
  }
  form('p1-sources', async data => {
    await write(`${root}/sources`, {provider: data.get('provider'), feed_urls: String(data.get('feed_urls')).split(/\s+/).filter(Boolean)}, 'PUT');
    notify('搜索来源已保存，下一次运行生效');
  });
  function preview(item) {
    preparedId = item.id;
    get('import-preview').hidden = false;
    display('import-detail', `${item.filename} · ${item.candidates.length} 个候选 · ${item.paragraph_count} 个段落\n${item.candidates.map(c => c.title || c.url).join('\n')}\n${item.diagnostics.map(d => d.message).join('\n')}\n\n${item.paragraphs.map(p => p.text).join('\n\n')}${item.preview_truncated ? '\n\n（预览已截取；后台保留完整解析结果）' : ''}`);
    get('import-submit').disabled = !!item.run_id;
  }
  async function imports() {
    const data = await api(`${root}/imports`);
    get('import-list').replaceChildren();
    for (const item of data.items) {
      const li = document.createElement('li');
      li.textContent = `${item.filename || item.id} · ${item.status || item.kind} `;
      if (item.run_id) {
        const a = document.createElement('a'); a.href = `/runs/${encodeURIComponent(item.run_id)}`; a.textContent = '查看运行'; li.append(a);
      } else {
        const button = document.createElement('button'); button.type = 'button'; button.textContent = '查看并继续';
        button.addEventListener('click', async () => {
          try { preview(await api(`${root}/imports/${encodeURIComponent(item.id)}`)); }
          catch (error) { notify(error.message); }
        }); li.append(button);
      }
      if (item.original_available) {
        const original = document.createElement('a');
        original.href = `${root}/imports/${encodeURIComponent(item.id)}/original`;
        original.textContent = '下载原件';
        li.append(document.createTextNode(' · '), original);
      } else {
        li.append(document.createTextNode(' · 旧导入仅保留解析结果'));
      }
      get('import-list').append(li);
    }
  }
  form('p1-import', async data => {
    const file = data.get('file');
    if (!file || !file.size || file.size > 10 * 1024 * 1024) throw new Error('请选择不超过10 MiB的非空文件');
    const encoded = await new Promise((resolve, reject) => {
      const reader = new FileReader(); reader.onload = () => resolve(String(reader.result).split(',')[1]);
      reader.onerror = () => reject(new Error('文件读取失败')); reader.readAsDataURL(file);
    });
    const result = await write(`${root}/imports`, {filename: file.name, kind: data.get('kind'), content_base64: encoded});
    preview(result); await imports();
  });
  action('import-submit', async () => {
    if (!preparedId) return;
    const run = await write(`${root}/imports/${encodeURIComponent(preparedId)}/submit`);
    location.assign(`/runs/${encodeURIComponent(run.id)}`);
  });
  form('p1-search', async data => {
    const result = await api(`${root}/search?query=${encodeURIComponent(data.get('query'))}`);
    get('fulltext-results').replaceChildren();
    for (const item of result.items) {
      const article = document.createElement('article'); article.className = 'card';
      article.append(link(item.id || item.document_id, item.title));
      const p = document.createElement('p'); p.textContent = item.match_snippet || ''; article.append(p);
      get('fulltext-results').append(article);
    }
    if (!result.items.length) display('fulltext-results', '当前正文与笔记中没有匹配结果');
    if (result.has_more) get('fulltext-results').append(document.createTextNode('结果较多，请增加关键词缩小范围。'));
  });
  action('near-duplicates', async () => {
    const data = await write(`${root}/similar`);
    get('similarity-results').replaceChildren();
    for (const item of data.items) {
      const p = document.createElement('p');
      p.append(link(item.left_id, item.left_title), document.createTextNode(' ↔ '), link(item.right_id, item.right_title));
      p.append(document.createTextNode(` · 相似度 ${item.score} · ${item.reason || ''}`));
      get('similarity-results').append(p);
    }
    if (!data.items.length) display('similarity-results', '未发现超过相似度阈值的正文对');
  });
  async function clusters() {
    const data = await api(`${root}/clusters`);
    const container = get('cluster-results'); container.replaceChildren();
    const status = document.createElement('p'); status.textContent = states[data.status] || data.status;
    if (data.truncated) status.textContent += ` · 本次选取 ${data.selected_document_ids.length}/${data.total_documents} 份资料；摘录可能截取，未覆盖全部内容。`;
    container.append(status);
    const titles = new Map([...get('quality-document').options].map(option => [option.value, option.textContent]));
    for (const group of data.groups) {
      const article = document.createElement('article'); article.className = 'card';
      const title = document.createElement('h3'); title.textContent = group.label; article.append(title);
      const relation = document.createElement('p');
      relation.textContent = group.relation === 'same_work' ? '同一作品候选 · 保留原件，需人工核验' : '仅主题相关 · 不视为同一资料';
      article.append(relation);
      const reason = document.createElement('p'); reason.textContent = group.reason; article.append(reason);
      for (const evidence of group.evidence) {
        const p = document.createElement('p'); p.append(link(evidence.document_id, titles.get(evidence.document_id)));
        p.append(document.createTextNode(`：${evidence.quote}`)); article.append(p);
      }
      container.append(article);
    }
    if (data.status === 'completed' && !data.groups.length) container.append(document.createTextNode('本次模型没有给出有证据支持的共同主题组。'));
  }
  action('cluster-start', async () => {
    display('cluster-results', '正在分析，完成后显示分组；每次最多一次模型请求。');
    await write(`${root}/clusters`); await clusters();
  });
  action('cluster-clear', async () => { await write(`${root}/clusters`, {}, 'DELETE'); await clusters(); });
  action('check-links', async () => {
    display('link-results', '正在检查来源链接…');
    const data = await write(`${root}/link-checks`);
    renderLinks(data);
  });
  function renderLinks(data) {
    display('link-results', `${states[data.status] || data.status} · ${localTime(data.started_at)}\n已处理 ${data.checked} 份 · ${data.requests} 次请求 · 其余 ${data.remaining} 份尚未处理\n${data.items.map(item => `${get('quality-document').querySelector(`option[value="${item.document_id}"]`)?.textContent || item.document_id}：${item.status === 'unavailable' ? '链接不可用' : states[item.status] || item.status}${item.http_status ? ' HTTP ' + item.http_status : ''}`).join('\n')}`);
  }
  async function linkHistory() {
    const data = await api(`${root}/link-checks`);
    if (data.items.length) renderLinks(data.items[0]);
  }
  let qualityGeneration = 0;
  let qualityDocumentId = null;
  let qualitySaving = false;
  const qualityForm = get('p1-quality');
  const qualityButton = qualityForm.querySelector('button[type=submit]');
  const qualityError = qualityForm.querySelector('.form-error');
  function qualityControls() {
    const disabled = !qualityDocumentId || qualityDocumentId !== get('quality-document').value || qualitySaving;
    qualityButton.disabled = disabled;
    get('quality-label').disabled = disabled;
    get('quality-note').disabled = disabled;
  }
  async function quality() {
    const generation = ++qualityGeneration;
    const id = get('quality-document').value;
    qualityDocumentId = null;
    get('quality-label').value = '';
    get('quality-note').value = '';
    qualityError.textContent = '';
    display('quality-detail', id ? '正在加载质量标注…' : '请选择资料');
    qualityControls();
    if (!id) return;
    let data;
    try {
      data = await api(`${root}/documents/${encodeURIComponent(id)}/quality`);
    } catch (error) {
      if (generation === qualityGeneration && id === get('quality-document').value) {
        qualityError.textContent = error.message;
        display('quality-detail', '质量标注加载失败，请重新选择资料重试');
      }
      return;
    }
    if (generation !== qualityGeneration || id !== get('quality-document').value) return;
    display('quality-detail', `程序观察：${data.automatic_labels.map(value => qualityLabels[value] || value).join('、')}\n用户标注：${(data.annotation?.labels || []).map(value => qualityLabels[value] || value).join('、') || '无'}${data.annotation?.stale ? '（对应旧版本，需重新核验）' : ''}\n依据：${data.annotation?.note || '无'}\n链接：${data.link ? (data.link.status === 'unavailable' ? '不可用' : states[data.link.status] || data.link.status) + ' · ' + localTime(data.link.checked_at) + (data.link.stale ? '（旧版本）' : '') : '未检查'}\n标签记录观察或用户判断，不证明内容真实。`);
    get('quality-label').value = data.annotation?.labels?.[0] || '';
    get('quality-note').value = data.annotation?.note || '';
    qualityDocumentId = id;
    qualityControls();
  }
  get('quality-document').addEventListener('change', () => quality().catch(error => notify(error.message)));
  qualityForm.addEventListener('submit', async event => {
    event.preventDefault();
    const id = qualityDocumentId;
    if (!id || id !== get('quality-document').value || qualitySaving) {
      qualityControls();
      return;
    }
    const generation = qualityGeneration;
    const payload = {
      labels: get('quality-label').value ? [get('quality-label').value] : [],
      note: get('quality-note').value,
    };
    qualitySaving = true;
    qualityError.textContent = '';
    qualityControls();
    try {
      await write(`${root}/documents/${encodeURIComponent(id)}/quality`, payload, 'PUT');
      if (generation === qualityGeneration && id === get('quality-document').value) await quality();
    } catch (error) {
      if (generation === qualityGeneration && id === get('quality-document').value) {
        qualityError.textContent = error.message;
      }
    } finally {
      qualitySaving = false;
      qualityControls();
    }
  });
  quality().catch(error => notify(error.message));
  for (const load of [schedule, reminders, sources, imports, clusters, linkHistory]) load().catch(error => notify(error.message));
  const timer = setInterval(() => {
    reminders().catch(() => {}); schedule(false).catch(() => {});
  }, 30000);
  window.addEventListener('pagehide', () => clearInterval(timer));
})();
