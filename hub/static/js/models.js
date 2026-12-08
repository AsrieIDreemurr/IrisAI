// 设置页的“模型”卡片：模型清单（config/models.yaml）里每个模型的用途、能力、上下文、占用，现在加载了没有（GET /api/models）。
// 下面是下载区：按功能分组勾选下载，缺的程序（llama.cpp、llama-swap、ComfyUI）一起装（/api/models/downloads）。
// 打开设置页时取一次，点“刷新”再取。改模型在清单里改。
import { api, esc, on, toast } from './api.js';
import { confirmBox } from './ui.js';

const ROLE = { chat: '对话默认', write: '精写', fast: '快速 / 随手问', ja_zh: '日→中翻译', translate: '翻译', ocr: '识字',
  embed: '知识库向量', rerank: '知识库重排', image: '图像' };
const k = n => n >= 1048576 ? Math.round(n / 1048576) + 'M' : n >= 1024 ? Math.round(n / 1024) + 'K' : String(n);
let card, body, loading = false;

export const MODELS_CARD = `<section class="set-card mt-card" id="mt-card">
    <div class="set-h st-h" title="换模型、改参数：改 config\models.yaml，再重启服务">模型<span class="sp"></span><button type="button" class="btn sm" data-mt="restart" title="等没有对话和任务在跑时重启网页服务，模型清单、配置的改动才会生效">重启服务</button><button type="button" class="btn sm" data-mt="refresh">刷新</button></div>
    <div class="mt-body"><div class="hint">读取中……</div></div>
    <div class="set-h st-h mt-dl-h">添加</div>
    <div class="mt-add"><div class="hint">读取中……</div></div>
    <div class="set-h st-h mt-dl-h">下载</div>
    <div class="mt-dl"><div class="hint">读取中……</div></div></section>`;

export function initModels(root) {
  card = root.querySelector('#mt-card'); body = card.querySelector('.mt-body');
  dl = card.querySelector('.mt-dl');
  add = card.querySelector('.mt-add');
  on('mod', m => { active = m === 'set'; if (active) { load(); loadDl(); loadAdd(); } });
  card.querySelector('[data-mt=refresh]').addEventListener('click', () => { load(); loadDl(); loadAdd(); });
  card.querySelector('[data-mt=restart]').addEventListener('click', restartNow);
  add.addEventListener('click', addClick);
  body.addEventListener('click', removeClick);
  dl.addEventListener('click', dlClick);
  dl.addEventListener('change', dlSum);
}

// ---------------------------------------------------------------- 下载
let dl, active = false, dlData = null, poll = null;
const GB = n => (n / 1e9).toFixed(n >= 1e10 ? 0 : 1) + ' GB';

async function loadDl() {
  try { dlData = await api('/api/models/downloads', { quiet: true }); renderDl(); }
  catch (e) { dl.innerHTML = `<div class="hint">${esc(e.message)}</div>`; }
}

function renderDl() {
  const d = dlData, p = d.progress, running = p?.state === 'running';
  const progs = Object.entries(d.programs || {}).filter(([, v]) => !v.present).map(([k]) => k);
  const rows = d.groups.map(g => {
    const done = !g.missing;
    return `<label class="mt-dl-row${done ? ' done' : ''}" title="${esc(g.desc)}"><input type="checkbox" value="${esc(g.id)}" ${done || running ? 'disabled' : ''} ${!done && g.required ? 'checked' : ''}>
      <b>${esc(g.id)}</b><span class="sp"></span>
      <span class="mt-st${done ? ' on' : ''}">${done ? '已下载' : '缺 ' + GB(g.missing_size)}</span></label>`;
  }).join('');
  let bar = '';
  if (p && (running || p.state !== 'done' || Date.now() / 1000 - p.started < 600)) {
    const pct = p.total ? Math.min(100, p.done / p.total * 100) : 0;
    const st = running ? `${p.index}/${p.count} ${esc(p.file)}${p.phase && p.phase !== '下载' ? ' · ' + esc(p.phase) : ''} · ${GB(p.done)} / ${GB(p.total)}`
      : p.state === 'done' ? '下载完成' : p.state === 'stopped' ? `已停止 · ${GB(p.done)} / ${GB(p.total)}` : esc(p.message || '下载失败');
    bar = `<div class="mt-prog"><div class="mt-bar"><i style="width:${pct.toFixed(1)}%"></i></div><div class="hint">${st}</div></div>`;
  }
  // 全部下好时收成一行，点开才列出各组（2026-12-05 精简）
  const miss = d.groups.filter(g => g.missing).length;
  dl.innerHTML = `<details class="mt-dl-box"${miss || running ? ' open' : ''}><summary>${miss ? `缺 ${miss} 组` : '全部已下载'}</summary>
    <div class="mt-dl-list">${rows}</div></details>${bar}
    ${miss || running || progs.length ? `<div class="mt-dl-act">${progs.length ? `<span class="hint">还会装：${progs.map(esc).join('、')}</span>` : ''}<span class="sp"></span>
      ${running ? '<button type="button" class="btn sm" data-dl="stop">停止</button>' : '<span class="hint" id="mt-dl-sum"></span><button type="button" class="btn sm primary" data-dl="go">下载</button>'}</div>` : ''}`;
  dlSum();
  clearTimeout(poll);
  if (running && active) poll = setTimeout(async () => {
    try { dlData.progress = (await api('/api/models/downloads', { quiet: true })).progress; } catch (e) {}
    if (dlData.progress?.state === 'running') renderDl(); else loadDl();
  }, 2000);
}

const picked = () => [...dl.querySelectorAll('input:checked')].map(x => x.value);
function dlSum() {
  const s = dl.querySelector('#mt-dl-sum'); if (!s || !dlData) return;
  const n = dlData.groups.filter(g => picked().includes(g.id)).reduce((a, g) => a + g.missing_size, 0);
  s.textContent = n ? '共 ' + GB(n) : '';
}

async function dlClick(e) {
  const b = e.target.closest('[data-dl]'); if (!b) return;
  try {
    if (b.dataset.dl === 'go') {
      const g = picked(); if (!g.length) { toast('先勾选要下载的'); return; }
      await api('/api/models/downloads', { method: 'POST', body: { groups: g } });
    } else await api('/api/models/downloads/stop', { method: 'POST' });
    setTimeout(loadDl, 800);
  } catch (err) { toast(err.message, 4000); }
}


async function load() {
  if (loading) return;
  loading = true;
  try {
    render(await api('/api/models', { quiet: true }));
  } catch (e) {
    body.innerHTML = `<div class="hint">读不到模型表：${esc(e.message)}</div>`;
  } finally { loading = false; }
}

function state(m, ok) {
  if (m.files_ok === false) return '<span class="mt-st bad" title="清单里写的模型文件不在">文件不全</span>';
  if (!ok) return '';
  if (m.state === 'ready') return '<span class="mt-st on">已加载</span>';
  if (m.state) return `<span class="mt-st">${m.state === 'starting' ? '加载中' : esc(m.state)}</span>`;
  return '';
}

function render(d) {
  body.innerHTML = (d.ok ? '' : '<div class="hint">调度器没连上，加载状态看不到。</div>') + '<ul class="mt-list">' + d.models.map(m => {
    const tags = m.roles.map(r => `<span class="mt-tag">${ROLE[r] || esc(r)}</span>`).join('') +
      (m.user ? `<button type="button" class="chip mt-menu${m.menu ? ' on' : ''}" data-menu-tog="${esc(m.id)}" title="出不出现在对话页的模型列表里（改完服务会自动重启）">对话可选</button>`
        : m.menu ? '<span class="mt-tag soft">对话可选</span>' : '') + (m.user ? '<span class="mt-tag soft">自己添加</span>' : '');
    const ctx = m.ctx ? '上下文 ' + k(m.ctx) + (m.agent_ctx && m.agent_ctx !== m.ctx ? `（Agent 用 ${k(m.agent_ctx)}）` : '')
      : m.agent_ctx ? 'Agent 上下文 ' + k(m.agent_ctx) : '';
    const info = [m.device === 'cpu' ? '内存常驻' : '显卡', m.vision ? '能看图' : '', ctx, m.size || ''].filter(Boolean).map(esc).join(' · ');
    return `<li title="${esc(m.title + '\n' + m.id)}"><div class="mt-l1"><b>${esc(m.name)}</b>${tags}<span class="sp"></span>${state(m, d.ok)}${m.user ? `<button type="button" class="btn sm" data-rm="${esc(m.id)}" data-name="${esc(m.name)}">移除</button>` : ''}</div>
      <div class="mt-l2">${info}</div></li>`;
  }).join('') + '</ul>';
}

// ---------------------------------------------------------------- 添加模型（自己下载的 GGUF）
// 模型文件夹里没登记的 GGUF 列在这里，点“添加”填名字、上下文等，写进 config/models.user.yaml。
// 加完调度器自己重新读配置；网页服务等没有任务在跑时自动重启，对话页的模型列表才会更新
let add, addData = null, form = null, waitTimer = null;

async function loadAdd() {
  try { addData = await api('/api/models/local', { quiet: true }); renderAdd(); }
  catch (e) { add.innerHTML = `<div class="hint">${esc(e.message)}</div>`; }
}

const KIND = { embed: '向量模型', rerank: '重排模型' };
const NOT_LLM = { mmproj: '这是看图用的投影文件（mmproj），请填对话模型本身',
  embed: '这是向量模型。换知识库的向量模型要改 config\\models.yaml', rerank: '这是重排模型。换知识库的重排模型要改 config\\models.yaml' };

function renderAdd() {
  const d = addData;
  const rows = d.found.map((f, i) => {
    const info = [f.arch, f.ctx_train ? '训练上下文 ' + k(f.ctx_train) : '', GB(f.size), f.mmproj ? '能看图' : '', KIND[f.kind] || '']
      .filter(Boolean).map(esc).join(' · ');
    const act = f.kind === 'llm' ? `<button type="button" class="btn sm" data-add="${i}">添加</button>`
      : `<span class="mt-st" title="${esc(NOT_LLM[f.kind])}">要改清单</span>`;
    return `<li><div class="mt-l1"><b data-noi18n>${esc(f.name)}</b><span class="sp"></span>${act}</div>
      <div class="mt-l2"><span data-noi18n>${esc(f.file)}</span> · ${info}</div>${form?.i === i ? formHtml(form) : ''}</li>`;
  }).join('');
  add.innerHTML = (d.errors.length ? `<div class="hint mt-err">${d.errors.map(esc).join('<br>')}</div>` : '') +
    (d.pending ? '<div class="hint mt-wait" title="等没有任务在跑时服务会自动重启。一直没变可以点上面的“重启服务”"><span class="spin"></span>等待重启</div>' : '') +
    (rows ? `<ul class="mt-list">${rows}</ul>` : `<div class="hint mt-none" title="把下载的 GGUF 放进这个文件夹（子文件夹也行；看图用的 mmproj 放在同一个文件夹），再点“刷新”">没有新的模型文件 · <code data-noi18n>${esc(d.dir)}</code></div>`) +
    (d.local ? `<div class="mt-path"><input type="text" placeholder="别处的 .gguf 路径" data-path value="${esc(form?.i === 'path' ? form.file : '')}">
      <button type="button" class="btn sm" data-inspect>读取</button></div>${form?.i === 'path' ? formHtml(form) : ''}` : '') +
    '';   // SDXL 底模放 ComfyUI 的 checkpoints 文件夹，图像页自己会列出来，这里不再写说明（2026-12-05 精简）
  if (d.pending) waitRestart();
}

function formHtml(f) {
  const ctx = Math.min(f.ctx_train || 32768, 32768);
  const mm = f.mmproj ? f.mmproj.split(/[\\/]/).pop() : '';
  return `<div class="mt-form">
    <label>名字<input type="text" data-f="name" value="${esc(f.name)}" maxlength="40"></label>
    <label title="越大越占显存，不确定就用默认的">上下文<input type="number" data-f="ctx" value="${ctx}" min="2048" max="${f.ctx_train || 262144}" step="1024"></label>
    <label>放在<select data-f="device"><option value="gpu">显卡</option><option value="cpu">内存（不占显卡，慢）</option></select></label>
    <label>额外参数<input type="text" data-f="args" placeholder="可不填，例如 --temp 0.7"></label>
    ${mm ? `<label class="ck"><input type="checkbox" data-f="mmproj" checked>带上看图文件 <span data-noi18n>${esc(mm)}</span></label>` : ''}
    <label class="ck" title="出现在对话页的模型列表里"><input type="checkbox" data-f="menu" checked>对话可选</label>
    <div class="mt-form-act"><span class="sp"></span>
      <button type="button" class="btn sm" data-cancel>取消</button><button type="button" class="btn sm primary" data-save>添加</button></div></div>`;
}

async function addClick(e) {
  const b = e.target.closest('button'); if (!b) return;
  try {
    if (b.dataset.add != null) { form = { ...addData.found[+b.dataset.add], i: +b.dataset.add }; renderAdd(); return; }
    if (b.hasAttribute('data-cancel')) { form = null; renderAdd(); return; }
    if (b.hasAttribute('data-inspect')) {
      const p = add.querySelector('[data-path]').value.trim();
      if (!p) { toast('先填模型文件的完整路径'); return; }
      const f = await api('/api/models/inspect', { method: 'POST', body: { path: p } });
      if (f.kind !== 'llm') { toast(NOT_LLM[f.kind], 5000); return; }
      form = { ...f, i: 'path' }; renderAdd(); return;
    }
    if (b.hasAttribute('data-save')) {
      const box = b.closest('.mt-form'), v = n => box.querySelector(`[data-f=${n}]`);
      b.disabled = true;
      const r = await api('/api/models/user', { method: 'POST', body: {
        file: form.file, name: v('name').value.trim(), ctx: +v('ctx').value, device: v('device').value, args: v('args').value.trim(),
        mmproj: v('mmproj')?.checked ? form.mmproj : '', menu: v('menu').checked } });
      form = null;
      toast(r.restart ? '已添加。服务会在没有任务时自动重启，之后刷新页面就能在对话页选它' : '已添加（测试实例不会自动重启）', 6000);
      load(); loadAdd();
    }
  } catch (err) { toast(err.message, 5000); b.disabled = false; }
}

async function removeClick(e) {
  const t = e.target.closest('[data-menu-tog]');
  if (t) {           // 自己添加的模型：切换“对话可选”
    t.disabled = true;
    try {
      const r = await api('/api/models/user/' + encodeURIComponent(t.dataset.menuTog), { method: 'PATCH', body: { menu: !t.classList.contains('on') } });
      toast(r.restart ? '已改。服务会在没有任务时自动重启，之后刷新页面' : '已改（测试实例不会自动重启）', 5000);
      load(); loadAdd();
    } catch (err) { toast(err.message, 5000); t.disabled = false; }
    return;
  }
  const b = e.target.closest('[data-rm]'); if (!b) return;
  if (!await confirmBox('移除这个模型？', `“${b.dataset.name}”会从模型表和对话页的模型列表里去掉，模型文件不删。`, { ok: '移除' })) return;
  try {
    const r = await api('/api/models/user/' + encodeURIComponent(b.dataset.rm), { method: 'DELETE' });
    toast(r.restart ? '已移除，服务会在没有任务时自动重启' : '已移除', 4000);
    load(); loadAdd();
  } catch (err) { toast(err.message, 5000); }
}

// 等服务重启：重启后正在用的模型表和清单一致，pending 变回 false，提示刷新页面
function waitRestart() {
  clearTimeout(waitTimer);
  if (!active) return;
  waitTimer = setTimeout(async () => {
    try {
      const d = await api('/api/models/local', { quiet: true });
      if (!d.pending) {
        addData = d; renderAdd(); load();
        add.insertAdjacentHTML('afterbegin', '<div class="hint mt-wait">服务已重启，<button type="button" class="btn sm" data-reload>刷新页面</button>后对话页的模型列表会更新</div>');
        add.querySelector('[data-reload]').onclick = () => location.reload();
        return;
      }
    } catch (e) {}
    waitRestart();
  }, 3000);
}

// ---------------------------------------------------------------- 手动重启服务（2026-11-22 用户要的）
// 后台脚本等没有对话、任务在跑再重启（最多等 10 分钟）；这里看服务断开再连上，提示刷新页面
async function restartNow() {
  const btn = card.querySelector('[data-mt=restart]');
  if (!await confirmBox('重启网页服务？', '会等没有对话和任务在跑时再重启，页面断开几秒钟后自己连回来。', { ok: '重启' })) return;
  let r;
  try { r = await api('/api/restart', { method: 'POST' }); } catch (err) { toast(err.message, 5000); return; }
  btn.disabled = true; btn.textContent = r.busy ? '等任务结束……' : '重启中……';
  let down = false;
  const t0 = Date.now();
  const tick = async () => {
    let up = false;
    try { up = (await fetch('/api/health', { cache: 'no-store' })).ok; } catch (e) {}
    if (!up) down = true;
    if (down && up) {
      btn.disabled = false; btn.textContent = '重启服务';
      toast('服务已重启，刷新页面后改动生效', 8000);
      body.insertAdjacentHTML('beforebegin', '<div class="hint mt-wait mt-restarted">服务已重启，<button type="button" class="btn sm">刷新页面</button></div>');
      card.querySelector('.mt-restarted button').onclick = () => location.reload();
      return;
    }
    if (Date.now() - t0 > 11 * 60 * 1000) { btn.disabled = false; btn.textContent = '重启服务'; toast('等了 10 分钟一直有任务在跑，这次没有重启', 6000); return; }
    setTimeout(tick, 1500);
  };
  setTimeout(tick, 1500);
}
