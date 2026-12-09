// 日志页（2026-12-05 初版；2026-12-09 重构）：每次模型调用的完整请求、响应、耗时、token 与缓存复用统计。
// 放弃逐 token 实时输出，仅通过轻量 SSE（start / done / deleted / cleared）同步列表状态，保留进行中条目的本地计时。
// 支持 7 天按日查看、来源/模型/状态/关键词多维筛选、汇总统计条、分页加载、导出、单块复制、展开/折叠、Markdown 渲染、搜索高亮、键盘切换与窄屏单栏。
import { $, api, esc, md, on, saveSettings, toast } from './api.js';
import { confirmBox } from './ui.js';

let active = false, es = null, cur = null, items = [], nextBefore = null, hasMore = false;
let reloadT = null, timer = null, mdView = false;
const blockTexts = new Map();
const ROLE = { system: '系统', user: '用户', assistant: '模型', tool: '工具结果' };
const hms = t => new Date(t * 1000).toLocaleTimeString(undefined, { hour12: false });
const secs = ms => ms == null ? '' : ms < 1000 ? ms + ' 毫秒' : (ms / 1000).toFixed(ms < 10000 ? 1 : 0) + ' 秒';
const num = n => n == null ? '—' : n >= 1000000 ? (n / 1000000).toFixed(2) + 'M' : n >= 10000 ? (n / 1000).toFixed(1) + 'k' : String(n);
const text = c => typeof c === 'string' ? c : Array.isArray(c) ? c.map(p => p.text || '').join('\n') : c == null ? '' : JSON.stringify(c);
const todayStr = () => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`; };
const filt = () => ({
  day: $('#log-day').value,
  src: $('#log-src').value,
  model: $('#log-model').value,
  status: $('#log-status').value,
  q: $('#log-q').value.trim(),
});
const hasFilter = f => !!(f.day || f.src || f.model || f.status || f.q);

try { mdView = localStorage.getItem('log_md') === '1'; } catch (e) {}

export function initLlmLog() {
  initSplitter();
  on('mod', m => {
    active = m === 'log';
    if (active) load();
    connect();
    syncTimer();
  });
  for (const id of ['#log-day', '#log-src', '#log-model', '#log-status']) {
    $(id).addEventListener('change', () => { clearLabel(); load(); });
  }
  let qt;
  $('#log-q').addEventListener('input', () => { clearLabel(); clearTimeout(qt); qt = setTimeout(load, 260); });
  $('#log-refresh').addEventListener('click', () => load());
  $('#log-on').addEventListener('click', async () => {
    const v = !$('#log-on').classList.contains('on');
    try { await saveSettings({ llmlog_enabled: v }); $('#log-on').classList.toggle('on', v); toast(v ? '开始记录' : '已停止记录'); } catch (e) { toast(e.message); }
  });
  $('#log-export').addEventListener('click', () => exportLogs());
  $('#log-clear').addEventListener('click', clearMatching);

  $('#log-list').addEventListener('click', e => {
    if (e.target.closest('#log-more')) { loadMore(); return; }
    const d = e.target.closest('[data-del]');
    if (d) { e.stopPropagation(); del(+d.dataset.del); return; }
    const r = e.target.closest('[data-id]');
    if (r) pick(+r.dataset.id);
  });

  $('#log-detail').addEventListener('click', e => {
    if (e.target.closest('[data-log-back]')) { $('#log-body').classList.remove('detail-open'); return; }
    const cb = e.target.closest('[data-copy-block]');
    if (cb) {
      e.preventDefault(); e.stopPropagation();
      const s = blockTexts.get(cb.dataset.copyBlock) ?? '';
      navigator.clipboard.writeText(s).then(() => toast('已复制'), () => toast('复制失败'));
      return;
    }
    if (e.target.closest('[data-toggle-all]')) {
      const ds = [...document.querySelectorAll('#log-detail details.log-msg')];
      const openAll = ds.some(x => !x.open);
      ds.forEach(x => { x.open = openAll; });
      const b = e.target.closest('[data-toggle-all]');
      b.textContent = openAll ? '全部折叠' : '全部展开';
      return;
    }
    if (e.target.closest('[data-md-mode]')) {
      mdView = !mdView;
      try { localStorage.setItem('log_md', mdView ? '1' : '0'); } catch (err) {}
      if (cur) showDetail(cur);
      return;
    }
    if (e.target.closest('[data-export-one]') && cur) { exportLogs(cur.id); return; }
    if (e.target.closest('[data-del]') && cur) { del(cur.id); return; }
    if (e.target.closest('[data-copy-json]') && cur) {
      navigator.clipboard.writeText(JSON.stringify(cur, null, 2)).then(() => toast('已复制'), () => toast('复制失败'));
    }
  });

  // 键盘 ↑ / ↓ 切换日志条目，Esc 在窄屏返回列表
  document.addEventListener('keydown', e => {
    if (!active || e.defaultPrevented || !items.length) return;
    if (/INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName || '')) return;
    if (e.key === 'Escape' && $('#log-body').classList.contains('detail-open')) {
      $('#log-body').classList.remove('detail-open');
      return;
    }
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    e.preventDefault();
    const idx = cur ? items.findIndex(r => r.id === cur.id) : -1;
    const next = e.key === 'ArrowDown' ? Math.min(items.length - 1, idx + 1) : Math.max(0, idx <= 0 ? 0 : idx - 1);
    const id = items[next]?.id;
    if (id != null && id !== cur?.id) {
      pick(id);
      document.querySelector(`#log-list .log-row[data-id="${id}"]`)?.scrollIntoView({ block: 'nearest' });
    }
  });

  clearLabel();
}

function initSplitter() {
  const body = $('#log-body'), sp = $('#log-splitter');
  if (!body || !sp) return;
  try {
    const saved = localStorage.getItem('logw');
    if (saved) body.style.setProperty('--logw', saved);
  } catch (e) {}
  sp.addEventListener('pointerdown', e => {
    sp.setPointerCapture(e.pointerId);
    sp.classList.add('drag');
    const r = body.getBoundingClientRect();
    const move = ev => {
      const w = Math.round(Math.min(Math.max(ev.clientX - r.left, 260), Math.max(320, r.width * 0.6)));
      body.style.setProperty('--logw', w + 'px');
    };
    const up = () => {
      sp.classList.remove('drag');
      sp.removeEventListener('pointermove', move);
      sp.removeEventListener('pointerup', up);
      try { localStorage.setItem('logw', body.style.getPropertyValue('--logw')); } catch (err) {}
    };
    sp.addEventListener('pointermove', move);
    sp.addEventListener('pointerup', up);
  });
}

function clearLabel() {
  const f = filt();
  $('#log-clear').textContent = hasFilter(f) ? '删除筛选出的' : '清空';
}

function exportLogs(rid = 0) {
  const f = filt();
  const qs = new URLSearchParams();
  if (rid) qs.set('rid', String(rid));
  if (f.day) qs.set('day', f.day);
  if (!rid) {
    if (f.src) qs.set('src', f.src);
    if (f.model) qs.set('model', f.model);
    if (f.status) qs.set('status', f.status);
    if (f.q) qs.set('q', f.q);
  }
  const a = document.createElement('a');
  a.href = '/api/llmlog/export?' + qs;
  a.download = '';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

// ---------------------------------------------------------------- 轻量事件同步（不推逐 token 实时输出）
function connect() {
  if (es) { es.close(); es = null; }
  if (!active) return;
  es = new EventSource('/api/llmlog/events');
  es.onmessage = e => { try { onEvent(JSON.parse(e.data)); } catch (err) {} };
}

function onEvent(ev) {
  if (ev.type === 'cleared') {
    cur = null; showDetail(null);
    return load();
  }
  if (ev.type === 'deleted') {
    items = items.filter(r => !ev.ids.includes(r.id));
    if (cur && ev.ids.includes(cur.id)) { cur = null; showDetail(null); }
    render();
    scheduleReload();
    return;
  }
  if (ev.type !== 'start' && ev.type !== 'done') return;
  const f = filt();
  if (f.day && f.day !== todayStr()) return;         // 正在看往日归档时不打扰
  if (f.q) { scheduleReload(); return; }
  const it = ev.item;
  if ((f.src && it.src !== f.src) || (f.model && it.model !== f.model) || (f.status && it.status !== f.status)) {
    scheduleReload();
    return;
  }
  const i = items.findIndex(r => r.id === it.id);
  if (i >= 0) items[i] = it; else items.unshift(it);
  items.sort((a, b) => b.id - a.id);
  render();
  syncTimer();
  if (ev.type === 'done') {
    scheduleReload();                                // 刷新顶部统计条与下拉列表
    if (cur?.id === it.id) pick(it.id);              // 选中的进行中条目完成后自动展示完整输出
  }
}

function scheduleReload() {
  clearTimeout(reloadT);
  reloadT = setTimeout(() => { if (active) load(true); }, 450);
}

// 进行中条目本地每秒更新耗时，不产生网络开销
function syncTimer() {
  const need = active && items.some(r => r.status === '进行中');
  if (need && !timer) {
    timer = setInterval(() => {
      const now = Date.now() / 1000;
      let any = false;
      for (const r of items) {
        if (r.status !== '进行中') continue;
        any = true;
        const txt = secs(Math.max(0, Math.round((now - r.t) * 1000)));
        const el = document.querySelector(`#log-list .log-row[data-id="${r.id}"] .log-elapsed`);
        if (el) el.textContent = txt;
        if (cur?.id === r.id) {
          const d = document.querySelector('#log-detail .log-elapsed');
          if (d) d.textContent = txt;
        }
      }
      if (!any) { clearInterval(timer); timer = null; }
    }, 1000);
  } else if (!need && timer) {
    clearInterval(timer); timer = null;
  }
}

// ---------------------------------------------------------------- 列表、筛选与统计
function syncSelect(id, opts, firstLabel, keepVal) {
  const sel = $(id);
  const want = opts.join('|');
  if (sel.dataset.opts === want) return;
  sel.dataset.opts = want;
  const v = keepVal ?? sel.value;
  sel.innerHTML = `<option value="">${esc(firstLabel)}</option>` + opts.map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join('');
  sel.value = opts.includes(v) ? v : '';
}

function renderStats(st) {
  const box = $('#log-stats');
  if (!st || !st.matched) { box.hidden = true; box.innerHTML = ''; return; }
  const parts = [
    `<span class="ls-it">共 <b>${st.matched}</b> 条</span>`,
    st.errors ? `<span class="ls-it bad">出错 <b>${st.errors}</b></span>` : '',
    st.running ? `<span class="ls-it run">进行中 <b>${st.running}</b></span>` : '',
    (st.prompt_tokens || st.out_tokens) ? `<span class="ls-it num">token <b>${num(st.prompt_tokens)} → ${num(st.out_tokens)}</b></span>` : '',
    st.cache_pct != null ? `<span class="ls-it num">缓存命中 <b>${st.cache_pct}%</b></span>` : '',
    st.avg_tps != null ? `<span class="ls-it num">均速 <b>${st.avg_tps} token/秒</b></span>` : '',
    st.total_ms ? `<span class="ls-it num">累计 <b>${secs(st.total_ms)}</b></span>` : '',
  ].filter(Boolean);
  box.innerHTML = parts.join('');
  box.hidden = false;
}

async function load(quietStatsOnly = false) {
  const f = filt();
  const qs = new URLSearchParams({ limit: '100' });
  for (const [k, v] of Object.entries(f)) if (v) qs.set(k, v);
  let d;
  try {
    d = await api('/api/llmlog?' + qs, { quiet: true });
  } catch (e) {
    if (!quietStatsOnly) $('#log-list').innerHTML = `<div class="hint log-empty">${esc(e.message)}</div>`;
    return;
  }
  $('#log-on').classList.toggle('on', d.enabled);
  syncSelect('#log-day', d.days || [], '最近', f.day);
  syncSelect('#log-src', d.sources || [], '全部来源', f.src);
  syncSelect('#log-model', d.models || [], '全部模型', f.model);
  renderStats(d.stats);
  items = d.items || [];
  hasMore = !!d.has_more;
  nextBefore = d.next_before || null;
  render(d.enabled);
  syncTimer();
}

async function loadMore() {
  if (!hasMore || !nextBefore) return;
  const btn = $('#log-more');
  if (btn) { btn.disabled = true; btn.textContent = '加载中……'; }
  const f = filt();
  const qs = new URLSearchParams({ limit: '100', before: String(nextBefore) });
  for (const [k, v] of Object.entries(f)) if (v) qs.set(k, v);
  try {
    const d = await api('/api/llmlog?' + qs, { quiet: true });
    const seen = new Set(items.map(x => x.id));
    for (const it of d.items || []) if (!seen.has(it.id)) items.push(it);
    hasMore = !!d.has_more;
    nextBefore = d.next_before || null;
    render();
  } catch (e) { toast(e.message); if (btn) { btn.disabled = false; btn.textContent = '加载更多'; } }
}

function render(enabled = $('#log-on').classList.contains('on')) {
  $('#log-sub').textContent = items.length ? `${items.length}${hasMore ? '+' : ''} 条` : '';
  const rows = items.map(row).join('');
  const more = hasMore ? `<div class="log-more-wrap"><button type="button" class="btn sm" id="log-more">加载更多</button></div>` : '';
  $('#log-list').innerHTML = rows ? rows + more : `<div class="hint log-empty">${enabled ? '还没有符合条件的记录' : '记录已关闭'}</div>`;
}

function row(r) {
  const going = r.status === '进行中';
  const st = r.status === '完成' ? '' : `<span class="log-st ${r.status === '出错' ? 'bad' : going ? 'run' : ''}">${going ? '<span class="spin"></span>' : ''}${esc(r.status)}</span>`;
  const tok = r.prompt_tokens != null ? `${num(r.prompt_tokens)} → ${num(r.out_tokens)}` : '';
  const hit = (r.cache_n != null && r.prompt_n != null && (r.cache_n + r.prompt_n) > 0)
    ? ` · 复用 ${Math.round(r.cache_n * 100 / (r.cache_n + r.prompt_n))}%` : (r.cache_n ? ` · 复用 ${num(r.cache_n)}` : '');
  const dur = going ? `<span class="num log-elapsed">${secs(Math.max(0, Math.round(Date.now() - r.t * 1000)))}</span>` : `<span class="num">${secs(r.ms)}</span>`;
  return `<div class="log-row${cur?.id === r.id ? ' on' : ''}${r.status === '出错' ? ' is-err' : ''}" data-id="${r.id}">
    <div class="l1"><span class="num">${hms(r.t)}</span><span class="log-src">${esc(r.src)}</span><span class="log-model" data-noi18n>${esc(r.model)}</span>
      <span class="sp"></span>${st}${dur}${going ? '' : `<button type="button" class="log-del" data-del="${r.id}" title="删除这条">×</button>`}</div>
    <div class="l2" data-noi18n>${esc(r.in || '')}</div>
    <div class="l2 out" data-noi18n>${esc(going ? '模型生成中，完成后可查看完整输出' : (r.out || ''))}</div>
    <div class="l3 num">${tok}${hit}${r.tps ? ` · ${r.tps} t/s` : ''}${r.think_chars ? ` · 思考 ${num(r.think_chars)} 字` : ''}${r.n_msgs ? ` · ${r.n_msgs} 条消息` : ''}</div></div>`;
}

// ---------------------------------------------------------------- 删除
async function del(id) {
  const f = filt(), qs = f.day ? '?' + new URLSearchParams({ day: f.day }) : '';
  try { await api('/api/llmlog/' + id + qs, { method: 'DELETE' }); }
  catch (e) { toast(e.message); return; }
  items = items.filter(r => r.id !== id);
  if (cur?.id === id) { cur = null; showDetail(null); }
  render();
  scheduleReload();
}

async function clearMatching() {
  const f = filt(), part = hasFilter(f);
  const n = items.filter(r => r.status !== '进行中').length;
  if (!await confirmBox(part ? `删除筛选出的记录（当前列表 ${n} 条）？` : '清空全部日志？',
    part ? '内存和 data\\llmlog 中符合当前筛选的记录都会删掉。' : '内存和 data\\llmlog 中全部 7 天记录都会删掉。',
    { ok: part ? '删除' : '清空', danger: true })) return;
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(f)) if (v) qs.set(k, v);
  try {
    const r = await api('/api/llmlog?' + qs, { method: 'DELETE' });
    toast(`删了 ${r.deleted} 条`);
    cur = null; showDetail(null); load();
  } catch (e) { toast(e.message); }
}

// ---------------------------------------------------------------- 详情、高亮、单块复制与 Markdown 切换
async function pick(id) {
  document.querySelectorAll('#log-list .log-row').forEach(x => x.classList.toggle('on', +x.dataset.id === id));
  const f = filt(), qs = f.day ? '?' + new URLSearchParams({ day: f.day }) : '';
  try {
    cur = await api('/api/llmlog/' + id + qs, { quiet: true });
    showDetail(cur);
    $('#log-body').classList.add('detail-open');
  } catch (e) { toast(e.message); }
}

function hiText(str, q) {
  const s = esc(str || '');
  if (!q) return s;
  const re = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi');
  return s.replace(re, m => `<mark class="log-hl">${m}</mark>`);
}

let blockSeq = 0;
function block(title, body, open, cls = '', q = '', allowMd = false) {
  const id = 'b' + (++blockSeq);
  blockTexts.set(id, body || '');
  const hit = q && (body || '').toLowerCase().includes(q.toLowerCase());
  const isOpen = open || hit;
  const inner = allowMd && mdView && !q
    ? `<div class="log-md md-body" data-noi18n>${md(body || '')}</div>`
    : `<pre data-noi18n>${hiText(body || '', q)}</pre>`;
  return `<details class="log-msg ${cls}${hit ? ' has-hit' : ''}"${isOpen ? ' open' : ''}>
    <summary><span class="lm-t">${title}</span>${hit ? '<span class="log-hit-tag">命中</span>' : ''}
      <span class="sp"></span><button type="button" class="log-copy" data-copy-block="${id}" title="复制这一块内容">复制</button></summary>${inner}</details>`;
}

function calls(list, q) {
  return (list || []).map(c => {
    let a = c.function?.arguments || '';
    try { a = JSON.stringify(JSON.parse(a), null, 2); } catch (e) {}
    return block(`调用 <b data-noi18n>${esc(c.function?.name || '')}</b>`, a, true, 'call', q);
  }).join('');
}

function showDetail(r) {
  const box = $('#log-detail');
  blockTexts.clear(); blockSeq = 0;
  if (!r) {
    box.classList.add('empty');
    box.innerHTML = '<div class="hint log-empty">选一条看详情</div>';
    $('#log-body').classList.remove('detail-open');
    return;
  }
  box.classList.remove('empty');
  const q = $('#log-q').value.trim();
  const going = r.status === '进行中';
  const u = r.usage || {}, tm = r.timings || {}, res = r.res || {};
  const cachePct = (tm.cache_n != null && tm.prompt_n != null && (tm.cache_n + tm.prompt_n) > 0)
    ? ` · 命中 ${Math.round(tm.cache_n * 100 / (tm.cache_n + tm.prompt_n))}%` : '';
  const stCls = r.status === '出错' ? 'bad' : going ? 'run' : 'ok';
  const meta = [
    ['来源', esc(r.src)],
    ['模型', `<span data-noi18n>${esc(r.model)}</span>`],
    ['时间', new Date(r.t * 1000).toLocaleString()],
    ['状态', `<span class="log-st ${stCls}">${going ? '<span class="spin"></span>' : ''}${esc(r.status)}${res.finish ? ` · ${esc(res.finish)}` : ''}</span>`],
    ...(going
      ? [['已耗时', `<span class="num log-elapsed">${secs(Math.max(0, Math.round(Date.now() - r.t * 1000)))}</span>`]]
      : [
          ['用时', secs(r.ms)],
          ['输入', `${num(u.prompt_tokens ?? tm.prompt_n)} token` + (tm.cache_n != null ? `（复用 ${num(tm.cache_n)}，重算 ${num(tm.prompt_n)}${cachePct}）` : '')],
          ['输出', `${num(u.completion_tokens ?? tm.predicted_n)} token`],
          ...(tm.prompt_per_second ? [['速度', `读入 ${Math.round(tm.prompt_per_second)} · 生成 ${tm.predicted_per_second?.toFixed(1)} token/秒`]] : []),
        ]),
  ].map(([k, v]) => `<div class="lm-kv"><span class="k">${k}</span><span class="v">${v}</span></div>`).join('');

  const params = Object.entries(r.req?.params || {}).filter(([k]) => k !== 'chat_template_kwargs')
    .map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : v}`).join('  ');
  const ctk = r.req?.params?.chat_template_kwargs ? '  ' + JSON.stringify(r.req.params.chat_template_kwargs) : '';
  const msgs = r.req?.messages || [], n = msgs.length;
  const mhtml = msgs.map((m, i) => {
    const t = text(m.content);
    const head = `${ROLE[m.role] || esc(m.role)}<span class="hint">${m.name ? ' · ' + esc(m.name) : ''} · ${t.length} 字</span>`;
    return block(head, t, i >= n - 2 && m.role !== 'system', 'r-' + esc(m.role), q) + (m.tool_calls ? calls(m.tool_calls, q) : '');
  }).join('');

  const out = going
    ? '<div class="log-pending"><span class="spin"></span> 模型正在生成，完成后自动刷新完整输出（已关闭实时流式预览）</div>'
    : (res.reasoning ? block(`思考<span class="hint"> · ${res.reasoning.length} 字</span>`, res.reasoning, false, 'think', q, true) : '') +
      (res.content ? block(`回答<span class="hint"> · ${res.content.length} 字</span>`, res.content, true, 'r-assistant', q, true) : '') +
      calls(res.tool_calls, q) +
      (!res.content && !res.reasoning && !res.tool_calls?.length ? '<div class="hint">（没有输出）</div>' : '');

  box.innerHTML = `<div class="log-detail-bar">
      <button type="button" class="btn sm log-back" data-log-back>‹ 返回列表</button>
      <button type="button" class="btn sm" data-toggle-all>全部展开</button>
      <button type="button" class="btn sm${mdView ? ' primary' : ''}" data-md-mode title="切换回答与思考的 Markdown 渲染 / 原文视图">${mdView ? 'Markdown ✓' : '原文视图'}</button>
      <span class="sp"></span>
      <button type="button" class="btn sm" data-copy-json>复制 JSON</button>
      <button type="button" class="btn sm" data-export-one>导出</button>
      ${going ? '' : '<button type="button" class="btn sm" data-del>删除</button>'}
    </div>
    <div class="log-meta">${meta}</div>
    ${r.error ? `<div class="err-line" data-noi18n>${hiText(r.error, q)}</div>` : ''}
    <div class="log-sec">参数</div><div class="log-params" data-noi18n>${hiText(params + ctk || '—', q)}</div>
    ${r.req?.tools?.length ? `<div class="log-sec">工具（${r.req.tools.length}）</div><div class="log-params" data-noi18n>${hiText(r.req.tools.join('  '), q)}</div>` : ''}
    <div class="log-sec">输入 · ${n} 条消息</div>${mhtml}
    <div class="log-sec">输出</div>${out}`;
  box.scrollTop = 0;
}
