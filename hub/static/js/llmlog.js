// 日志页（2026-12-05 用户要的）：每次请求模型发了什么、回了什么。来源有对话 / Agent、验收员、标题、翻译、识字、记忆、
// 图像提示词、外部调用 API（API · 密钥名，包括图片、视频请求）。后端 app/llmlog.py。
// 实时：/api/llmlog/events（SSE）推 start / delta / done / deleted / cleared；开始就出现在列表里，选中进行中的那条，回答和思考边生成边显示。
// 删除：每条右边的 ×、详情里的“删除”；有筛选时“清空”变成“删除筛选出的”。
import { $, api, esc, on, saveSettings, toast } from './api.js';
import { confirmBox } from './ui.js';

let active = false, es = null, cur = null, live = true, items = [], reloadT = null;
const ROLE = { system: '系统', user: '用户', assistant: '模型', tool: '工具结果' };
const hms = t => new Date(t * 1000).toLocaleTimeString(undefined, { hour12: false });
const secs = ms => ms == null ? '' : ms < 1000 ? ms + ' 毫秒' : (ms / 1000).toFixed(ms < 10000 ? 1 : 0) + ' 秒';
const num = n => n == null ? '—' : n >= 10000 ? (n / 1000).toFixed(1) + 'k' : String(n);
const text = c => typeof c === 'string' ? c : Array.isArray(c) ? c.map(p => p.text || '').join('\n') : c == null ? '' : JSON.stringify(c);
const filt = () => ({ src: $('#log-src').value, q: $('#log-q').value.trim() });

export function initLlmLog() {
  on('mod', m => { active = m === 'log'; if (active) load(); connect(); });
  $('#log-src').addEventListener('change', () => { load(); clearLabel(); });
  let qt; $('#log-q').addEventListener('input', () => { clearLabel(); clearTimeout(qt); qt = setTimeout(load, 300); });
  $('#log-live').addEventListener('click', () => { live = !live; $('#log-live').classList.toggle('on', live); if (live) load(); connect(); });
  $('#log-on').addEventListener('click', async () => {
    const v = !$('#log-on').classList.contains('on');
    try { await saveSettings({ llmlog_enabled: v }); $('#log-on').classList.toggle('on', v); toast(v ? '开始记录' : '已停止记录'); } catch (e) { toast(e.message); }
  });
  $('#log-clear').addEventListener('click', clearMatching);
  $('#log-list').addEventListener('click', e => {
    const d = e.target.closest('[data-del]');
    if (d) { e.stopPropagation(); del(+d.dataset.del); return; }
    const r = e.target.closest('[data-id]'); if (r) pick(+r.dataset.id);
  });
  $('#log-detail').addEventListener('click', e => {
    if (e.target.closest('[data-del]') && cur) { del(cur.id); return; }
    if (!e.target.closest('[data-copy-json]') || !cur) return;
    navigator.clipboard.writeText(JSON.stringify(cur, null, 1)).then(() => toast('已复制'), () => toast('复制失败'));
  });
  clearLabel();
}

function clearLabel() {
  const f = filt();
  $('#log-clear').textContent = f.src || f.q ? '删除筛选出的' : '清空';
}

// ---------------------------------------------------------------- 实时
function connect() {
  if (es) { es.close(); es = null; }
  if (!active || !live) return;
  es = new EventSource('/api/llmlog/events');
  es.onopen = () => load();              // 断线重连后对一遍列表
  es.onmessage = e => { try { onEvent(JSON.parse(e.data)); } catch (err) {} };
}

function onEvent(ev) {
  const f = filt();
  if (ev.type === 'delta') return onDelta(ev);
  if (ev.type === 'cleared') { cur = null; showDetail(null); return load(); }
  if (ev.type === 'deleted') {
    items = items.filter(r => !ev.ids.includes(r.id));
    if (cur && ev.ids.includes(cur.id)) { cur = null; showDetail(null); }
    return render();
  }
  if (ev.type !== 'start' && ev.type !== 'done') return;
  if (f.q) { clearTimeout(reloadT); reloadT = setTimeout(load, 500); return; }      // 有搜索词：交给后端筛
  const it = ev.item;
  if (f.src && it.src !== f.src) return;
  const i = items.findIndex(r => r.id === it.id);
  if (i >= 0) items[i] = it; else items.unshift(it);
  items.sort((a, b) => b.id - a.id);
  render();
  if (ev.type === 'done' && cur?.id === it.id) pick(it.id);       // 选着的那条结束了：换成完整内容（含 token、工具调用）
}

function onDelta(ev) {
  const it = items.find(r => r.id === ev.id);
  if (it && ev.kind === 'content') {
    it.out = (it.out + ev.text).slice(-140);
    const el = document.querySelector(`#log-list .log-row[data-id="${ev.id}"] .l2.out`);
    if (el) el.textContent = it.out;
  }
  if (cur?.id !== ev.id) return;
  const box = document.querySelector(ev.kind === 'think' ? '#log-live-think' : '#log-live-content');
  if (!box) return;
  box.hidden = false;                                   // 不思考时思考块先藏着，来了思考再显示
  const pre = box.querySelector('pre');
  const atEnd = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 30;
  pre.textContent += ev.text;
  if (atEnd) pre.scrollTop = pre.scrollHeight;          // 停在底部时跟着滚；往上翻着看时不打扰
  box.querySelector('.n').textContent = pre.textContent.length + ' 字';
}

// ---------------------------------------------------------------- 列表
async function load() {
  const f = filt();
  const qs = new URLSearchParams({ limit: 300, src: f.src, q: f.q });
  let d;
  try { d = await api('/api/llmlog?' + qs, { quiet: true }); } catch (e) { $('#log-list').innerHTML = `<div class="hint log-empty">${esc(e.message)}</div>`; return; }
  $('#log-on').classList.toggle('on', d.enabled);
  const sel = $('#log-src');
  if ([...sel.options].map(o => o.value).slice(1).join('|') !== d.sources.join('|')) {
    const v = sel.value;
    sel.innerHTML = '<option value="">全部来源</option>' + d.sources.map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join('');
    sel.value = d.sources.includes(v) ? v : '';
  }
  items = d.items;
  render(d.enabled);
}

function render(enabled = $('#log-on').classList.contains('on')) {
  $('#log-sub').textContent = items.length ? `${items.length} 条` : '';
  $('#log-list').innerHTML = items.map(row).join('') || `<div class="hint log-empty">${enabled ? '还没有记录' : '记录已关闭'}</div>`;
}

function row(r) {
  const going = r.status === '进行中';
  const st = r.status === '完成' ? '' : `<span class="log-st ${r.status === '出错' ? 'bad' : going ? 'run' : ''}">${going ? '<span class="spin"></span>' : ''}${esc(r.status)}</span>`;
  const tok = r.prompt_tokens != null ? `${num(r.prompt_tokens)} → ${num(r.out_tokens)}` : '';
  return `<div class="log-row${cur?.id === r.id ? ' on' : ''}" data-id="${r.id}">
    <div class="l1"><span class="num">${hms(r.t)}</span><span class="log-src">${esc(r.src)}</span><span class="log-model" data-noi18n>${esc(r.model)}</span>
      <span class="sp"></span>${st}<span class="num">${going ? '' : secs(r.ms)}</span>${going ? '' : `<button type="button" class="log-del" data-del="${r.id}" title="删除这条">×</button>`}</div>
    <div class="l2" data-noi18n>${esc(r.in || '')}</div>
    <div class="l2 out" data-noi18n>${esc(r.out || '')}</div>
    <div class="l3 num">${tok}${r.cache_n ? ` · 复用 ${num(r.cache_n)}` : ''}${r.think_chars ? ` · 思考 ${num(r.think_chars)} 字` : ''}${r.n_msgs ? ` · ${r.n_msgs} 条消息` : ''}</div></div>`;
}

// ---------------------------------------------------------------- 删除
async function del(id) {
  try { await api('/api/llmlog/' + id, { method: 'DELETE' }); }
  catch (e) { toast(e.message); return; }
  items = items.filter(r => r.id !== id);           // 推送也会来一条 deleted，这里先删掉免得等
  if (cur?.id === id) { cur = null; showDetail(null); }
  render();
}

async function clearMatching() {
  const f = filt(), part = f.src || f.q;
  const n = items.filter(r => r.status !== '进行中').length;
  if (!await confirmBox(part ? `删除筛选出的 ${n} 条？` : '清空日志？', part ? '内存里和 data\\llmlog 里的这些记录都会删掉。' : '内存里和 data\\llmlog 里的记录都会删掉。',
    { ok: part ? '删除' : '清空', danger: true })) return;
  try {
    const r = await api('/api/llmlog?' + new URLSearchParams(f), { method: 'DELETE' });
    toast(`删了 ${r.deleted} 条`);
    cur = null; showDetail(null); load();
  } catch (e) { toast(e.message); }
}

// ---------------------------------------------------------------- 详情
async function pick(id) {
  document.querySelectorAll('#log-list .log-row').forEach(x => x.classList.toggle('on', +x.dataset.id === id));
  try { cur = await api('/api/llmlog/' + id, { quiet: true }); showDetail(cur); }
  catch (e) { toast(e.message); }
}

function block(title, body, open, cls = '', id = '', hide = false) {
  return `<details class="log-msg ${cls}"${open ? ' open' : ''}${id ? ` id="${id}"` : ''}${hide ? ' hidden' : ''}><summary>${title}</summary><pre data-noi18n>${esc(body)}</pre></details>`;
}

function calls(list) {
  return (list || []).map(c => {
    let a = c.function?.arguments || '';
    try { a = JSON.stringify(JSON.parse(a), null, 1); } catch (e) {}
    return block(`调用 <b data-noi18n>${esc(c.function?.name || '')}</b>`, a, true, 'call');
  }).join('');
}

function showDetail(r) {
  const box = $('#log-detail');
  if (!r) { box.innerHTML = '<div class="hint log-empty">选一条看详情</div>'; return; }
  const going = r.status === '进行中';
  const u = r.usage || {}, tm = r.timings || {}, res = r.res || {};
  const meta = [
    ['来源', esc(r.src)], ['模型', `<span data-noi18n>${esc(r.model)}</span>`], ['时间', new Date(r.t * 1000).toLocaleString()],
    ...(going ? [['状态', '<span class="spin"></span> 进行中']] : [['用时', secs(r.ms)], ['状态', esc(r.status) + (res.finish ? ` · ${esc(res.finish)}` : '')],
      ['输入', num(u.prompt_tokens ?? tm.prompt_n) + ' token' + (tm.cache_n != null ? `（复用 ${num(tm.cache_n)}，重算 ${num(tm.prompt_n)}）` : '')],
      ['输出', num(u.completion_tokens ?? tm.predicted_n) + ' token'],
      ...(tm.prompt_per_second ? [['速度', `读入 ${Math.round(tm.prompt_per_second)} · 生成 ${tm.predicted_per_second?.toFixed(1)} token/秒`]] : [])]),
  ].map(([k, v]) => `<div><span class="k">${k}</span>${v}</div>`).join('');
  const params = Object.entries(r.req.params || {}).filter(([k]) => k !== 'chat_template_kwargs')
    .map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : v}`).join('  ');
  const ctk = r.req.params?.chat_template_kwargs ? '  ' + JSON.stringify(r.req.params.chat_template_kwargs) : '';
  const msgs = r.req.messages || [], n = msgs.length;
  const mhtml = msgs.map((m, i) => {
    const t = text(m.content);
    const head = `${ROLE[m.role] || esc(m.role)}<span class="hint">${m.name ? ' · ' + esc(m.name) : ''} · ${t.length} 字</span>`;
    return block(head, t, i >= n - 2 && m.role !== 'system', 'r-' + esc(m.role)) + (m.tool_calls ? calls(m.tool_calls) : '');
  }).join('');
  // 进行中：思考、回答两块都先放出来（带编号），推送来的文字往里加
  const out = going
    ? block('思考<span class="hint"> · <span class="n">' + (res.reasoning || '').length + ' 字</span></span>', res.reasoning || '', true, 'think', 'log-live-think', !res.reasoning) +
      block('回答<span class="hint"> · <span class="n">' + (res.content || '').length + ' 字</span></span>', res.content || '', true, 'r-assistant', 'log-live-content')
    : (res.reasoning ? block(`思考<span class="hint"> · ${res.reasoning.length} 字</span>`, res.reasoning, false, 'think') : '') +
      (res.content ? block('回答', res.content, true, 'r-assistant') : '') + calls(res.tool_calls) +
      (!res.content && !res.reasoning && !res.tool_calls?.length ? '<div class="hint">（没有输出）</div>' : '');
  box.innerHTML = `<div class="log-meta">${meta}<span class="sp"></span><button type="button" class="btn sm" data-copy-json>复制 JSON</button>${going ? '' : '<button type="button" class="btn sm" data-del>删除</button>'}</div>
    ${r.error ? `<div class="err-line" data-noi18n>${esc(r.error)}</div>` : ''}
    <div class="log-sec">参数</div><div class="log-params" data-noi18n>${esc(params + ctk) || '—'}</div>
    ${r.req.tools?.length ? `<div class="log-sec">工具（${r.req.tools.length}）</div><div class="log-params" data-noi18n>${esc(r.req.tools.join('  '))}</div>` : ''}
    <div class="log-sec">输入 · ${n} 条消息</div>${mhtml}
    <div class="log-sec">输出</div>${out}`;
  box.scrollTop = 0;
}
