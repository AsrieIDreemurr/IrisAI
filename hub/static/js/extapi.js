// 设置页的“外部调用 API”卡片（2026-11-23）：给本机（可选局域网）的其他程序发密钥，按 OpenAI 的格式调用这里的对话模型。
// 每把密钥：启用 / 停用、允许局域网、能用哪些模型、默认参数（调用方没传的就用它）、调用次数。完整密钥只在新建、换密钥时显示一次。
// 后端：/api/extapi（管理）、/v1/chat/completions 和 /v1/models（调用），代码在 app/extapi.py。
import { api, esc, on, toast } from './api.js';
import { confirmBox, promptBox } from './ui.js';

let card, body, data = null, open = null, fresh = null, active = false;

const THINK = [['', '跟随调用方'], ['off', '不思考'], ['short', '短（约 1500 字）'], ['auto', '自动'], ['long', '长（约 16000 字）']];
const NUMS = [['temperature', '温度', '0～2', 0.05], ['top_p', 'top_p', '0～1', 0.05], ['top_k', 'top_k', '0～200', 1],
  ['min_p', 'min_p', '0～1', 0.01], ['max_tokens', '最多输出', 'token 数', 256], ['presence_penalty', 'presence_penalty', '-2～2', 0.1],
  ['repeat_penalty', 'repeat_penalty', '0.5～2', 0.05]];

export const EXTAPI_CARD = `<section class="set-card xa-card" id="xa-card">
    <div class="set-h st-h">API<button type="button" class="chip xa-master" data-xa="pause" title="一键暂时关掉 / 打开所有外部调用，各密钥的设置不动">开放中</button><span class="sp"></span><button type="button" class="btn sm" data-xa="new">新建密钥</button></div>
    <div class="xa-body"><div class="hint">读取中……</div></div></section>`;

export function initExtApi(root) {
  card = root.querySelector('#xa-card'); body = card.querySelector('.xa-body');
  on('mod', m => { active = m === 'set'; if (active) load(); });
  card.querySelector('[data-xa=new]').addEventListener('click', create);
  card.querySelector('[data-xa=pause]').addEventListener('click', togglePause);
  body.addEventListener('click', click);
  body.addEventListener('change', change);
}

async function load() {
  try { data = await api('/api/extapi', { quiet: true }); render(); }
  catch (e) { body.innerHTML = `<div class="hint">${esc(e.message)}</div>`; }
}

const when = t => new Date(t * 1000).toLocaleString(undefined, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
const copyBtn = (text, label = '复制') => `<button type="button" class="btn sm" data-copy="${esc(text)}">${label}</button>`;

const CAP = { chat: '对话', image: '图片', video: '视频' };

function render() {
  const d = data;
  const m = card.querySelector('[data-xa=pause]');
  m.classList.toggle('on', !d.paused); m.classList.toggle('xa-paused', !!d.paused);
  m.textContent = d.paused ? '已全部暂停' : '开放中';
  const urls = `<div class="xa-urls">
      <div><span class="xa-k">本机地址</span><code data-noi18n>${esc(d.local_url)}</code>${copyBtn(d.local_url)}</div>
      ${d.lan_url ? `<div title="要在密钥里打开“局域网”"><span class="xa-k">局域网地址</span><code data-noi18n>${esc(d.lan_url)}</code>${copyBtn(d.lan_url)}</div>` : ''}
      <details class="xa-doc"><summary>用法</summary><div class="hint">兼容 OpenAI 的格式：<code>POST /chat/completions</code>、<code>GET /models</code>，请求头带 <code>Authorization: Bearer 密钥</code>。
        model 填下面的模型 id（或 <code>default</code>）。思考可以用 <code>reasoning_effort</code>：none 不思考、low 短、medium 自动、high 长。</div>
      <div class="hint">图片：<code>POST /images/generations</code>（文生图）、<code>POST /images/edits</code>（改图）；视频：<code>POST /videos</code> 提交，
        <code>GET /videos/{id}</code> 查进度，<code>GET /videos/{id}/content</code> 取 mp4。图片、视频的模型 id 用 <code>GET /models?type=all</code> 查，生成的文件也存在沙箱的“外部调用”文件夹里。</div></details></div>`;
  const pausedLine = d.paused ? '<div class="xa-pausedline" title="所有密钥的请求都会被拒绝（返回 503），点标题旁的开关恢复">已全部暂停</div>' : '';
  const keyBox = fresh ? `<div class="xa-fresh"><b title="关掉就看不到了">新密钥（只显示一次）</b>
      <div class="xa-keyline"><code data-noi18n>${esc(fresh.key)}</code>${copyBtn(fresh.key)}<button type="button" class="btn sm" data-xa-dismiss>我已保存</button></div>
      <div class="hint">试一下：</div><pre class="xa-ex" data-noi18n>${esc(example(fresh.key))}</pre></div>` : '';
  const rows = d.clients.map(c => {
    const st = [c.calls ? `调用 ${c.calls} 次` : '', c.tokens ? `${(c.tokens / 1000).toFixed(c.tokens < 10000 ? 1 : 0)}k token` : '', c.last ? '最近 ' + when(c.last) : '还没用过']
      .filter(Boolean).join(' · ');
    const lim = c.models?.length ? `只能用 ${c.models.length} 个模型` : '所有对话模型';
    return `<li data-id="${esc(c.id)}" class="${c.enabled ? '' : 'off'}"><div class="mt-l1"><b data-noi18n>${esc(c.name)}</b>
        <span class="mt-tag soft" data-noi18n>…${esc(c.tail)}</span>
        <button type="button" class="chip mt-menu${c.enabled ? ' on' : ''}" data-tog="enabled" title="停用后这把密钥的调用都会被拒绝">启用</button>
        <button type="button" class="chip mt-menu${c.lan ? ' on' : ''}" data-tog="lan" title="允许局域网里的其他设备用这把密钥调用（默认只允许本机）">局域网</button>
        <span class="xa-caps">${Object.entries(CAP).map(([k, t]) => `<button type="button" class="chip mt-menu${c.caps?.[k] !== false ? ' on' : ''}" data-cap="${k}" title="这把密钥能不能用${t}">${t}</button>`).join('')}</span>
        <span class="sp"></span>
        <button type="button" class="btn sm${open === c.id ? ' on' : ''}" data-xa-open>参数</button>
        <button type="button" class="btn sm" data-xa-rotate title="生成新密钥，旧的马上失效，设置照旧">换密钥</button>
        <button type="button" class="btn sm" data-xa-del>删除</button></div>
      <div class="mt-l2">${esc(lim)} · ${esc(st)}</div>${open === c.id ? form(c) : ''}</li>`;
  }).join('');
  body.innerHTML = pausedLine + keyBox + urls + (rows ? `<ul class="mt-list xa-list">${rows}</ul>` : '<div class="hint mt-none">还没有密钥</div>');
}

function example(key) {
  const m = data.default_model || data.models[0]?.id || 'default';
  return `curl ${data.local_url}/chat/completions -H "Authorization: Bearer ${key}" -H "Content-Type: application/json" ` +
    `-d "{\\"model\\": \\"${m}\\", \\"messages\\": [{\\"role\\": \\"user\\", \\"content\\": \\"你好\\"}], \\"reasoning_effort\\": \\"none\\"}"`;
}

function form(c) {
  const df = c.defaults || {}, sel = new Set(c.models || []);
  const fmtCtx = n => !n ? '' : n >= 1048576 ? Math.round(n / 1048576) + 'M' : n >= 1024 ? Math.round(n / 1024) + 'K' : String(n);
  const mLabel = m => m.ctx ? `${m.name} · ${fmtCtx(m.ctx)}` : m.name;
  const opt = (v, t, cur) => `<option value="${esc(v)}"${cur === v ? ' selected' : ''}>${esc(t)}</option>`;
  return `<div class="mt-form xa-form">
    <label>名字<input type="text" data-f="name" value="${esc(c.name)}" maxlength="40"></label>
    <div class="xa-models"><span class="xa-k" title="都不勾 = 所有对话模型">能用的模型</span>
      ${data.models.map(m => `<label class="ck"><input type="checkbox" data-m="${esc(m.id)}"${sel.has(m.id) ? ' checked' : ''}><span data-noi18n>${esc(mLabel(m))}</span> <code data-noi18n>${esc(m.id)}</code></label>`).join('')}</div>
    <div class="xa-k" title="调用方没传的参数用这里的；空着 = 模型自己的默认">默认值</div>
    <div class="xa-grid">
      <label>模型<select data-f="model">${opt('', '用对话页的默认模型', df.model || '')}${data.models.map(m => opt(m.id, mLabel(m), df.model || '')).join('')}</select></label>
      <label>思考<select data-f="think_mode">${THINK.map(([v, t]) => opt(v, t, df.think_mode || '')).join('')}</select></label>
      <label>图片模型<select data-f="image_model">${opt('', '自动（H3 Image 优先）', df.image_model || '')}${data.image_models.map(m => opt(m.id, m.name, df.image_model || '')).join('')}</select></label>
      <label>视频模型<select data-f="video_model">${opt('', '自动（H3 优先）', df.video_model || '')}${data.video_models.map(m => opt(m.id, m.name, df.video_model || '')).join('')}</select></label>
      ${NUMS.map(([k, t, ph, step]) => `<label>${esc(t)}<input type="number" data-f="${k}" step="${step}" placeholder="${esc(ph)}" value="${df[k] ?? ''}"></label>`).join('')}
    </div>
    <div class="mt-form-act"><span class="sp"></span><button type="button" class="btn sm" data-xa-close>收起</button>
      <button type="button" class="btn sm primary" data-xa-save>保存</button></div></div>`;
}

async function create() {
  const name = await promptBox('新建密钥', { placeholder: '给调用的程序起个名字，例如 MaiBot', ok: '新建' });
  if (!name) return;
  try { const r = await api('/api/extapi', { method: 'POST', body: { name } }); fresh = { id: r.client.id, key: r.key }; await load(); }
  catch (e) { toast(e.message, 4000); }
}

async function put(id, patch) {
  try { await api(`/api/extapi/${id}`, { method: 'PUT', body: patch }); await load(); }
  catch (e) { toast(e.message, 4000); }
}

async function click(e) {
  const cp = e.target.closest('[data-copy]');
  if (cp) { navigator.clipboard.writeText(cp.dataset.copy).then(() => toast('已复制'), () => toast('复制失败，请手动选中')); return; }
  if (e.target.closest('[data-xa-dismiss]')) { fresh = null; render(); return; }
  const li = e.target.closest('li[data-id]'); if (!li) return;
  const id = li.dataset.id, c = data.clients.find(x => x.id === id);
  const cp2 = e.target.closest('[data-cap]');
  if (cp2) { put(id, { caps: { ...c.caps, [cp2.dataset.cap]: c.caps?.[cp2.dataset.cap] === false } }); return; }
  const t = e.target.closest('[data-tog]');
  if (t) { put(id, { [t.dataset.tog]: !c[t.dataset.tog] }); return; }
  if (e.target.closest('[data-xa-open]')) { open = open === id ? null : id; render(); return; }
  if (e.target.closest('[data-xa-close]')) { open = null; render(); return; }
  if (e.target.closest('[data-xa-save]')) {
    const f = li.querySelector('.xa-form'), v = k => f.querySelector(`[data-f=${k}]`).value;
    const defaults = { model: v('model'), think_mode: v('think_mode'), image_model: v('image_model'), video_model: v('video_model') };
    for (const [k] of NUMS) defaults[k] = v(k);
    await put(id, { name: v('name'), models: [...f.querySelectorAll('[data-m]:checked')].map(x => x.dataset.m), defaults });
    toast('已保存'); return;
  }
  if (e.target.closest('[data-xa-rotate]')) {
    if (!await confirmBox('换一把新密钥？', `“${c.name}”的旧密钥会马上失效，用它的程序要换成新密钥。`, { ok: '换密钥' })) return;
    try { const r = await api(`/api/extapi/${id}/rotate`, { method: 'POST' }); fresh = { id, key: r.key }; await load(); }
    catch (err) { toast(err.message, 4000); }
    return;
  }
  if (e.target.closest('[data-xa-del]')) {
    if (!await confirmBox('删除这把密钥？', `用“${c.name}”调用的程序会马上被拒绝。`, { ok: '删除', danger: true })) return;
    try { await api(`/api/extapi/${id}`, { method: 'DELETE' }); if (fresh?.id === id) fresh = null; await load(); }
    catch (err) { toast(err.message, 4000); }
  }
}

function change() {}

// 总开关：暂停时所有密钥的调用都返回 503，各密钥的设置不动
async function togglePause() {
  if (!data) return;
  try { const r = await api('/api/extapi/pause', { method: 'PUT', body: { paused: !data.paused } }); data.paused = r.paused; render();
        toast(r.paused ? '外部调用已全部暂停' : '外部调用已恢复'); }
  catch (e) { toast(e.message, 4000); }
}
