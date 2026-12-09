// 图像模块：分“图片”和“视频”两部分。
// 图片：生成（中文描述可先转标签、画风预设、LoRA）、改图（Qwen-Image）、放大（RealESRGAN）；视频：MiniMax H3（带声音，首帧图可选，LoRA 里有加速 LoRA）。
// 尺寸、张数、秒数可以自定义（下拉的“自定义…”）。
// 下面是最近生成的图库，跟着当前部分只显示图片或只显示视频。
import { $, api, emit, esc, fname, md, on, reconnectNote, settings, toast, watchStream } from './api.js';
import { confirmBox, popMenu, promptBox } from './ui.js';

const LS = 'img';
let info = { models: [], presets: [], history: [], video_models: [], video_folders: [] };
let job = null, tab = 't2i', active = false, viewFile = null;
const src = { edit: null, up: null, vid: null };     // {path} 或 {data}，显示用 url
let sref = null;                                      // 风格参考图：{path | data, url}
const sfile = Object.assign(document.createElement('input'), { type: 'file', accept: 'image/*' });
const isVideo = () => tab === 'video';
const BASES = { image: '图片', video: '视频' };       // 沙箱下的文件夹
const live = [];                          // 这次任务已出的图
const IMG = /\.(png|jpe?g|webp|gif|bmp)$/i;
const DRAG = 'application/x-hub-path';    // 和文件管理器约定的拖动数据类型

function load() { try { return JSON.parse(localStorage.getItem(LS) || '{}'); } catch (e) { return {}; } }
function save(p) { try { localStorage.setItem(LS, JSON.stringify({ ...load(), ...p })); } catch (e) {} }
const raw = p => '/api/files/raw?path=' + encodeURIComponent(p);

async function refresh() {
  info = await api('/api/img/info');
  const s = load();
  modelSelect(s.model);
  vmodelSelect(s.vmodel);
  writerSelect(s.vwriter);
  presetSelect(s.preset);
  folderSelect();
  gallery(); loraBox();
}

// 模型下拉：内置的三个，加上用户放进 ComfyUI checkpoints 文件夹的 SDXL 底模（切到图像页时重新扫，放进去不用重启）
function modelSelect(cur) {
  $('#img-model').innerHTML = info.models.map(m => `<option value="${esc(m.id)}"${m.ok ? '' : ' disabled'} data-desc="${esc(m.user ? '自己放的底模' : '')}">${esc(m.name)}${m.ok ? '' : '（没下载）'}</option>`).join('');
  $('#img-model').title = window.I18N?.lang === 'en' ? `Model. Put SDXL checkpoints (.safetensors) in ${info.ckpt_dir}; they show up when you come back to this page`
    : `模型。把 SDXL 底模（.safetensors）放进 ${info.ckpt_dir}，切回这页就会出现`;
  if (cur && info.models.some(m => m.id === cur && m.ok)) $('#img-model').value = cur;
  modelHint();
}

// Qwen-Image 直接读中文句子：不显示“转成标签”，提示也换掉
const T2I_HINT = $('#img-prompt').placeholder;
// H3 Image：同样直接写句子，另有“扩写”开关；按 2048×2048 的面积出图，尺寸下拉里的数字跟着翻倍
function curKind() { return info.models.find(m => m.id === $('#img-model').value)?.kind; }
function canStyleRef() { const k = curKind(); return (k === 'sdxl' && info.style_ref_ok !== false) || k === 'h3img'; }

function srefRender() {
  const btn = $('#img-sref-btn'), box = $('#img-sref-box'), card = $('#img-sref-card');
  if (!btn || !box || !card) return;
  const ok = canStyleRef(), sdxl = curKind() === 'sdxl';
  btn.hidden = !ok;
  if (!ok) { box.classList.remove('open'); return; }
  const st = load(), w = +(st.srefWeight ?? 0.85), mode = st.srefMode === 'standard' ? 'standard' : 'precise';
  btn.classList.toggle('on', !!sref);
  btn.textContent = sref ? (sdxl ? `风格参考 ${w.toFixed(2).replace(/0$/, '')}` : '风格参考 ✓') : '风格参考';
  card.innerHTML = `<div class="lp-head"><b>风格参考</b><span class="hint">${sdxl ? 'NoobAI IP-Adapter（仅迁光影与材质，不抄人物）' : 'H3 Image 视觉参考（仅迁光影与材质）'}</span>
    <span class="sp"></span><button type="button" class="btn sm" data-sref-close>收起</button></div>
    <div class="sref-row">
      ${sref ? `<img class="sref-thumb" src="${esc(sref.url)}" alt="" data-zoom-src="${esc(sref.url)}">
        <button type="button" class="btn sm" data-sref-pick>换图</button>
        <button type="button" class="btn sm" data-sref-clear>清除</button>`
        : `<button type="button" class="sref-drop" data-sref-pick>选图 / 拖进来 / Ctrl+V 粘贴参考图</button>`}
      ${sdxl ? `<label class="sref-ctl" title="越大越贴近参考图的光影与材质（推荐 0.70–0.95）">强度
        <input type="range" min="0.2" max="1.2" step="0.05" value="${w}" data-sref-w>
        <span data-sref-wv>${w.toFixed(2)}</span></label>
        <select data-sref-mode title="精准风格（K+V）保质感更强；标准风格（V only）自由度略高">
          <option value="precise"${mode === 'precise' ? ' selected' : ''}>精准风格</option>
          <option value="standard"${mode === 'standard' ? ' selected' : ''}>标准风格</option>
        </select>` : ''}
    </div>`;
}

function srefOpen(force) {
  const box = $('#img-sref-box');
  if (!box || !canStyleRef()) return;
  const open = force === undefined ? !box.classList.contains('open') : !!force;
  if (open) $('#img-lora-box')?.classList.remove('open');
  box.classList.toggle('open', open);
  srefRender();
}

function setSrefBlob(blob) {
  if (!blob?.type?.startsWith('image/')) { toast('这不是图片'); return; }
  const r = new FileReader();
  r.onload = () => { sref = { data: r.result, url: r.result }; srefRender(); };
  r.readAsDataURL(blob);
}

function modelHint() {
  const kind = curKind();
  const q = kind === 'qwen' || kind === 'h3img', h3 = kind === 'h3img';
  $('#img-totags').hidden = q;
  $('#img-hires').hidden = h3;
  $('#img-hires').classList.toggle('on', !!load().hires);
  $('#img-enhance').hidden = !h3;
  $('#img-enhance').classList.toggle('on', load().enhance !== false);
  srefRender();
  $('#img-prompt').placeholder = q ? '描述画面，直接写中文句子；画面里要出现的字写在引号里。Ctrl+Enter 生成' : T2I_HINT;
  for (const o of $('#img-size').options) {
    o.dataset.base ??= o.textContent;
    o.textContent = h3 ? o.dataset.base.replace(/(\d+)×(\d+)/, (m, a, b) => `${a * 2}×${b * 2}`) : o.dataset.base;
  }
}

function vmodelSelect(cur) {
  $('#img-vmodel').innerHTML = info.video_models.map(m => `<option value="${m.id}"${m.ok ? '' : ' disabled'}>${esc(m.name)}${m.ok ? '' : '（没下载）'}</option>`).join('');
  if (cur && info.video_models.some(m => m.id === cur && m.ok)) $('#img-vmodel').value = cur;
}

// 视频导演和扩写用的模型（2026-12-05）：常驻小模型在前，然后是对话菜单里的模型；显卡上的写完要先让出显卡
function writerSelect(cur) {
  const ws = info.writers || [];
  $('#img-vwriter').innerHTML = ws.map(w => `<option value="${esc(w.id)}">${esc(w.name)}${w.gpu ? '' : '（常驻）'}</option>`).join('');
  $('#img-vwriter').value = ws.some(w => w.id === cur) ? cur : info.writer_default;
}

// “存到”：沙箱\图片（视频是 沙箱\视频）或它下面的子文件夹；最后一项新建。图片和视频各记各的
const NEW_FOLDER = '*new';          // 文件夹名里不能有 *，不会和真的文件夹重名
const folderKey = () => isVideo() ? 'vfolder' : 'folder';
function folderSelect(cur = load()[folderKey()] || '') {
  const list = (isVideo() ? info.video_folders : info.folders) || [], b = BASES[isVideo() ? 'video' : 'image'];
  if (cur && !list.includes(cur)) cur = '';
  $('#img-folder').title = '保存位置';
  $('#img-folder').innerHTML = `<option value="" data-short="存到 ${b}">${b}</option>` +
    list.map(f => `<option value="${esc(f)}" data-short="存到 ${esc(f)}">${b}\\${esc(f)}</option>`).join('') +
    `<option value="${NEW_FOLDER}" data-desc="建在 沙箱\\${b} 下">新建文件夹…</option>`;
  $('#img-folder').value = cur;
}
const folder = () => $('#img-folder').value || null;

async function reloadInfo() {
  const d = await api('/api/img/info').catch(() => null);
  if (!d) return;
  info = d; modelSelect($('#img-model').value || load().model); presetSelect($('#img-preset').value || load().preset); vmodelSelect($('#img-vmodel').value || load().vmodel); folderSelect(); gallery(); loraBox();
}

function presetSelect(cur) {
  $('#img-preset').innerHTML = '<option value="">不用预设</option>' + info.presets.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
  $('#img-preset').value = info.presets.some(p => p.id === cur) ? cur : '';
  note();
}

function note() {
  const p = info.presets.find(x => x.id === $('#img-preset').value);
  $('#img-preset-note').textContent = p ? [p.artists?.length ? `画师 ${p.artists.length} 位` : '', p.note || ''].filter(Boolean).join(' · ') : '';
}

// ---------------------------------------------------------------- LoRA
// ---------------------------------------------------------------- LoRA 与参数（2026-11-22）
// 每个 LoRA 一行：强度滑块；点“参数”展开，可以给它指定步数和 shift（视频）或步数和 CFG（图片），不指定就跟随模型。
// 几个 LoRA 指定了同一项时，排在上面的生效。最下面一栏是模型自己的参数（视频还有时长）。
// 每个滑块下的 ▲ 标出默认值：用户“设为默认”存的（服务端 tune.model / tune.lora），没有就是内置的
// （模型的步数、shift、CFG，时长 5 秒；LoRA 强度 1，已知 LoRA 带自己的步数和 shift）。
// 当前值：LoRA 的跟着所选列表存在本机（vloras / loras），模型的按模型存在本机（mt）。
const lsel = { image: [], video: [] };        // [{name, strength, steps?, shift_video?, shift_audio?, cfg?}]
let loraOpen = false, loraUp = '';            // 面板开着没；正在上传的提示
const loraExp = new Set();                    // 展开了“参数”的 LoRA（文件名）
let loraNew = '';                             // 刚加进来的 LoRA：只有它播放淡入动画
const part = () => isVideo() ? 'video' : 'image';
const modelOf = m => m === 'video' ? $('#img-vmodel').value : $('#img-model').value;
const archOf = m => info.model_arch?.[modelOf(m)] || '';
const loraBy = n => (info.loras || []).find(x => x.name === n);
const fits = (x, arch) => x && (!x.arch || x.arch === arch);
const activeItems = m => lsel[m].filter(x => fits(loraBy(x.name), archOf(m)));
const activeLoras = m => activeItems(m).map(x => ({ name: x.name, strength: x.strength }));
const nameOf = m => (m === 'video' ? info.video_models : info.models).find(x => x.id === modelOf(m))?.name.replace(/（.*/, '') || '';
const titleOf = n => loraBy(n)?.title || n;
function saveLoras() { save({ loras: lsel.image, vloras: lsel.video }); }

const F = {
  strength: { label: '强度', min: -1, max: 2, step: 0.05, lo: -2, hi: 2, unit: '' },
  secs: { label: '时长', min: 1, max: 20, step: 1, lo: 1, hi: 20, unit: '秒' },
  steps: { label: '步数', min: 1, max: 40, step: 1, lo: 1, hi: 100, unit: '步' },
  shift_video: { label: '画面 shift', min: 1, max: 20, step: 0.5, lo: 0.5, hi: 30, unit: '' },
  shift_audio: { label: '声音 shift', min: 1, max: 10, step: 0.5, lo: 0.5, hi: 30, unit: '' },
  cfg: { label: 'CFG', min: 0, max: 15, step: 0.5, lo: 0, hi: 30, unit: '' },
};
const MODEL_F = { video: ['secs', 'steps', 'shift_video', 'shift_audio'], image: ['steps', 'cfg'] };
const LORA_F = { video: ['steps', 'shift_video', 'shift_audio'], image: ['steps', 'cfg'] };
const ITEM_F = ['strength', 'steps', 'shift_video', 'shift_audio', 'cfg'];
const tune = () => info.tune || { model: {}, lora: {} };

function modelBuiltin(m) {
  if (m === 'video') return { ...(info.video_base?.[modelOf(m)] || { secs: 5, steps: 20, shift_video: 12, shift_audio: 3 }) };
  const d = info.image_defaults?.[modelOf(m)] || {};
  return { steps: d.steps, cfg: d.cfg };
}
const modelDef = m => ({ ...modelBuiltin(m), ...(tune().model[modelOf(m)] || {}) });
const modelCur = m => ({ ...modelDef(m), ...(load().mt?.[modelOf(m)] || {}) });
function modelSet(m, patch) { const mt = { ...(load().mt || {}) }; mt[modelOf(m)] = { ...(mt[modelOf(m)] || {}), ...patch }; save({ mt }); }
function modelReset(m) { const mt = { ...(load().mt || {}) }; delete mt[modelOf(m)]; save({ mt }); }
function loraBuiltin(name) {
  const L = loraBy(name) || {}, d = { strength: 1 };
  if (L.steps) d.steps = L.steps;
  if (L.shift) { d.shift_video = L.shift[0]; d.shift_audio = L.shift[1]; }
  return d;
}
// 用户设的默认是整套（包括“不指定步数”），有就整个替换内置的
const loraDef = name => ({ strength: 1, ...(tune().lora[name] || loraBuiltin(name)) });
const newItem = name => ({ name, ...loraDef(name), _t: 1 });
const itemVals = x => Object.fromEntries(ITEM_F.filter(k => x[k] != null).map(k => [k, x[k]]));
const sameVals = (a, b) => [...new Set([...Object.keys(a), ...Object.keys(b)])].every(k => (a[k] == null && b[k] == null) || +a[k] === +b[k]);

// 实际用的值：模型的，再被 LoRA 指定的覆盖（排在上面的优先）。from 记下每一项是哪个 LoRA 定的
function effective(m) {
  const v = modelCur(m), from = {};
  for (const k of LORA_F[m]) {
    const x = activeItems(m).find(i => i[k] != null);
    if (x) { v[k] = x[k]; from[k] = x.name; }
  }
  return { v, from };
}
const params = m => { const { v } = effective(m); return Object.fromEntries(MODEL_F[m].map(k => [k, v[k]])); };

const fmt = (k, v) => v == null ? '' : F[k].step < 1 ? String(+(+v).toFixed(2)) : String(v);
// 一行滑块：标签 | 滑块（▲ 标出默认值）| 数字框带单位 | 可选的 ×（去掉 LoRA 的这一项）
function slider(scope, k, cur, def, opts = {}) {
  const f = F[k], pct = (Math.min(f.max, Math.max(f.min, def ?? f.min)) - f.min) / (f.max - f.min) * 100;
  const mark = def == null ? '' :
    `<i class="vt-def" style="left:calc(${pct.toFixed(2)}% + ${(7 - pct * 0.14).toFixed(2)}px)" title="默认 ${fmt(k, def)}${f.unit ? ' ' + f.unit : ''}"></i>`;
  return `<div class="vt-row${opts.dim ? ' dim' : ''}" data-scope="${scope}" data-f="${k}"${opts.dim ? ` title="${esc(opts.dim)}"` : ''}>
    <span class="vt-lb">${f.label}${opts.dim ? '<em>未生效</em>' : ''}</span>
    <span class="vt-track"><input type="range" min="${f.min}" max="${f.max}" step="${f.step}" value="${cur ?? f.min}" data-r>${mark}</span>
    <label class="vt-v"><input value="${fmt(k, cur)}" data-n inputmode="decimal">${f.unit ? `<span>${f.unit}</span>` : ''}</label>
    ${opts.rm ? `<button type="button" class="vt-x" data-rm-f title="不再指定，跟随模型">×</button>` : '<span></span>'}</div>`;
}
const dot = (cur, def) => sameVals(cur, def) ? '' : '<i class="lp-dot" title="和默认值不同"></i>';
const ico = (id, title, attr, extra = '', cls = '') => `<button type="button" class="icon-btn lp-ib${cls ? ' ' + cls : ''}" ${attr} title="${title}">${id.startsWith('#') ? `<svg class="i"><use href="${id}"/></svg>` : id}${extra}</button>`;

function loraBtns() {
  for (const [id, m] of [['#img-lora-btn', 'image'], ['#img-vlora-btn', 'video']]) {
    const n = activeLoras(m).length;
    $(id).textContent = n ? `LoRA · ${n}` : 'LoRA'; $(id).classList.toggle('on', n > 0);
  }
  const v = effective('video').v;
  $('#img-vtune-btn').textContent = `${v.secs} 秒 · ${v.steps} 步`;
}

function loraBox() {
  loraBtns();
  const box = $('#img-lora-box'), card = $('#img-lora-card');
  box.classList.toggle('open', loraOpen && ['t2i', 'video'].includes(tab));
  const m = part(), arch = archOf(m), eff = effective(m);
  const rows = lsel[m].map((x, k) => {
    const L = loraBy(x.name), bad = !L ? '文件缺失' : !fits(L, arch) ? '与模型不匹配' : '';
    const def = loraDef(x.name), open = loraExp.has(x.name);
    const set = LORA_F[m].filter(f => x[f] != null);
    const trig = L?.triggers?.length ? `<div class="lp-trig">${L.triggers.map(t => `<button type="button" class="tag" data-trig="${esc(t)}" title="加进提示词">${esc(t)}</button>`).join('')}</div>` : '';
    const ps = set.map(f => {
      const by = eff.from[f];
      return slider(k, f, x[f], def[f] ?? null, { rm: true, dim: by && by !== x.name && !bad ? `被上面的「${titleOf(by)}」覆盖` : '' });
    }).join('');
    const adds = LORA_F[m].filter(f => x[f] == null).map(f => `<button type="button" class="lp-add" data-add-f="${f}">+ ${F[f].label}</button>`).join('');
    return `<div class="lp-lora${bad ? ' bad' : ''}${x.name === loraNew ? ' new' : ''}" data-k="${k}">
      <div class="lp-top"><span class="lora-name" title="${esc(x.name)}">${esc(L?.title || x.name)}</span>${dot(itemVals(x), itemVals(def))}
        ${bad ? `<span class="err-line">${bad}</span>` : ''}<span class="sp"></span>
        ${ico('#ic-set', '参数：给这个 LoRA 指定' + (m === 'video' ? '步数、shift' : '步数、CFG'), 'data-lora-exp', set.length ? `<b class="lp-n">${set.length}</b>` : '', open ? 'on' : '')}
        ${ico('⋯', '默认值', `data-menu="${k}"`)}${ico('×', '移除', 'data-lora-del')}</div>
      ${slider(k, 'strength', x.strength, def.strength)}
      ${open ? `<div class="lp-params">${ps}${adds ? `<div class="lp-adds">${ps ? '' : '<span class="hint">不指定的跟随模型</span>'}${adds}</div>` : ''}</div>` : ''}${trig}</div>`;
  }).join('');
  // 模型一栏：被 LoRA 决定的项不显示
  const md = modelDef(m), mc = modelCur(m), own = MODEL_F[m].filter(f => !eff.from[f]);
  const pick = (o, fs) => fs.reduce((r, f) => (r[f] = o[f], r), {});
  card.innerHTML = `<div class="lp-head"><b>LoRA 与参数</b><span class="hint">▲ 默认值</span><span class="sp"></span>
      ${ico('#ic-plus', '添加 LoRA', 'data-lora-add')}${ico('#ic-dir', '打开 LoRA 文件夹：' + esc(info.lora_dir || ''), 'data-lora-open')}${ico('#ic-refresh', '重新读取 LoRA', 'data-lora-refresh')}</div>
    ${rows || (loraUp ? '' : `<div class="lp-empty">没有选 LoRA。点 + 添加，或把 .safetensors 拖到这里</div>`)}
    ${loraUp ? `<div class="lp-empty"><span class="spin"></span> ${esc(loraUp)}</div>` : ''}
    ${own.length ? `<div class="lp-model"><div class="lp-top"><span class="lp-mt">模型 · ${esc(nameOf(m))}</span>${dot(pick(mc, own), pick(md, own))}<span class="sp"></span>
      ${ico('⋯', '默认值', 'data-menu="m"')}</div>${own.map(f => slider('m', f, mc[f], md[f])).join('')}</div>` : ''}`;
  loraNew = '';
}

// ⋯ 菜单：恢复默认、设为默认、用内置默认（用不上的灰掉）
function tuneMenu(btn, m, scope) {
  const isM = scope === 'm', x = isM ? null : lsel[m][+scope];
  const cur = isM ? MODEL_F[m].reduce((o, f) => (o[f] = modelCur(m)[f], o), {}) : itemVals(x);
  const def = isM ? MODEL_F[m].reduce((o, f) => (o[f] = modelDef(m)[f], o), {}) : itemVals(loraDef(x.name));
  const mine = isM ? !!tune().model[modelOf(m)] : !!tune().lora[x.name], same = sameVals(cur, def);
  popMenu(btn, [
    { value: 'reset', label: '恢复默认', desc: '当前值拉回 ▲ 的位置', off: same },
    { value: 'save', label: '设为默认', desc: '存成' + (isM ? '这个模型' : '这个 LoRA') + '的默认，换设备也一样', off: same },
    { value: 'clear', label: '用内置默认', desc: '删掉你设的默认', off: !mine },
  ], v => tuneAct(m, v, scope), { title: isM ? nameOf(m) : titleOf(x.name) });
}

function loraAdd(btn) {
  const m = part(), arch = archOf(m), have = new Set(lsel[m].map(x => x.name));
  const list = (info.loras || []).filter(x => fits(x, arch) && !have.has(x.name));
  if (!list.length) { toast('没有可添加的 LoRA'); return; }
  popMenu(btn, list.map(x => ({ value: x.name, label: x.title, desc: [x.arch ? x.arch_name : '类型未知', x.size_mb + ' MB'].join(' · ') })),
    v => { lsel[m].push(newItem(v)); loraNew = v; saveLoras(); loraBox(); }, { title: '添加 LoRA' });
}

function loraUpload(files) {
  const f = files.find(x => /\.(safetensors|sft)$/i.test(x.name));
  if (!f) { toast('只支持 .safetensors'); return; }
  const x = new XMLHttpRequest();
  x.open('POST', '/api/img/loras?name=' + encodeURIComponent(f.name));
  x.upload.onprogress = e => { if (e.lengthComputable) { loraUp = `${f.name} ${Math.round(e.loaded / e.total * 100)}%`; loraBox(); } };
  x.onload = async () => {
    loraUp = '';
    let r = {}; try { r = JSON.parse(x.responseText); } catch (e) {}
    if (x.status !== 200) { toast(r.detail || '保存失败', 4500); loraBox(); return; }
    info.loras = r.loras;
    const L = loraBy(r.name), m = part();
    if (fits(L, archOf(m))) { lsel[m].push(newItem(r.name)); loraNew = r.name; saveLoras(); toast('已添加'); }
    else toast('已保存，但与当前模型不匹配', 4000);
    loraBox();
  };
  x.onerror = () => { loraUp = ''; toast('保存失败'); loraBox(); };
  loraUp = f.name; loraBox();
  x.send(f);
}

// 从记录填回（“再来一次”）：LoRA 按记录的强度，记录里的步数、shift、CFG 填到实际决定它的地方（指定了它的 LoRA，或者模型）
function fillFrom(m, rec) {
  const { from } = effective(m);
  const mp = {};
  for (const f of MODEL_F[m]) {
    const v = f === 'secs' ? rec.length : rec[f];
    if (v == null) continue;
    const x = from[f] && lsel[m].find(i => i.name === from[f]);
    if (x) x[f] = v; else mp[f] = v;
  }
  if (Object.keys(mp).length) modelSet(m, mp);
  saveLoras();
}

function initLora() {
  const s = load();
  // 以前存的是 {name, strength}：补上这个 LoRA 的默认参数（加速 LoRA 的步数、shift 以前是自动带的）
  const up = x => x._t ? x : { ...newItem(x.name), strength: x.strength ?? 1 };
  lsel.image = (Array.isArray(s.loras) ? s.loras : []).map(up);
  lsel.video = Array.isArray(s.vloras) ? s.vloras.map(up)
    : (info.loras || []).filter(x => x.arch === 'h3' && x.steps).map(x => newItem(x.name));     // 第一次用：默认开着加速 LoRA
  if ((s.steps || s.cfg) && !s.mt) modelSet('image', { ...(s.steps ? { steps: +s.steps } : {}), ...(s.cfg ? { cfg: +s.cfg } : {}) });   // 以前图片的步数、CFG 输入框
  saveLoras();
  for (const id of ['#img-lora-btn', '#img-vlora-btn', '#img-vtune-btn']) $(id).onclick = () => { loraOpen = !loraOpen; loraBox(); };
  const box = $('#img-lora-card');
  box.addEventListener('click', e => {
    const t = e.target, m = part();
    const mb = t.closest('[data-menu]');
    if (mb) { tuneMenu(mb, m, mb.dataset.menu); return; }
    const af = t.closest('[data-add-f]'), rf = t.closest('[data-rm-f]');
    if (af || rf) {             // 给 LoRA 加上 / 去掉某一项（加上时从当前实际用的值开始）
      const x = lsel[m][+t.closest('.lp-lora').dataset.k];
      if (af) x[af.dataset.addF] = effective(m).v[af.dataset.addF]; else delete x[rf.closest('.vt-row').dataset.f];
      saveLoras(); loraBox(); return;
    }
    if (t.closest('[data-lora-add]')) loraAdd(t.closest('button'));
    else if (t.closest('[data-lora-refresh]')) reloadInfo().then(() => toast(`${(info.loras || []).length} 个 LoRA`));
    else if (t.closest('[data-lora-open]')) api('/api/img/loras/open', { method: 'POST' }).catch(err => toast(err.message));
    else if (t.closest('[data-lora-del]')) { lsel[m].splice(+t.closest('.lp-lora').dataset.k, 1); saveLoras(); loraBox(); }
    else if (t.closest('[data-lora-exp]')) { const n = lsel[m][+t.closest('.lp-lora').dataset.k].name; loraExp.has(n) ? loraExp.delete(n) : loraExp.add(n); loraBox(); }
    else if (t.closest('[data-trig]')) {
      const ta = $(isVideo() ? '#img-vid-text' : '#img-prompt'), w = t.closest('[data-trig]').dataset.trig;
      if (!ta.value.includes(w)) { ta.value = ta.value.trim() ? ta.value.trim().replace(/[,，]$/, '') + ', ' + w : w; ta.dispatchEvent(new Event('input')); }
      ta.focus();
    }
  });
  // 拖动时只改值和旁边的数字框（不重画面板，免得打断拖动）；松手（change）再重画，更新“覆盖”说明和按钮
  box.addEventListener('input', e => {
    const t = e.target, row = t.closest('.vt-row');
    if (!row || !(t.matches('[data-r]') || t.matches('[data-n]'))) return;
    const m = part(), f = row.dataset.f, spec = F[f], v = parseFloat(t.value);
    if (isNaN(v)) return;
    let val = Math.min(t.matches('[data-n]') ? spec.hi : spec.max, Math.max(t.matches('[data-n]') ? spec.lo : spec.min, v));
    val = spec.step < 1 ? Math.round(val * 100) / 100 : Math.round(val);
    if (row.dataset.scope === 'm') modelSet(m, { [f]: val });
    else { lsel[m][+row.dataset.scope][f] = val; saveLoras(); }
    if (t.matches('[data-r]')) row.querySelector('[data-n]').value = fmt(f, val); else row.querySelector('[data-r]').value = val;
    loraBtns();
  });
  box.addEventListener('change', e => {
    if (e.target.closest('.vt-row')) loraBox();
  });
  box.addEventListener('dragover', e => { if (e.dataTransfer.types.includes('Files')) { e.preventDefault(); box.classList.add('over'); } });
  box.addEventListener('dragleave', () => box.classList.remove('over'));
  box.addEventListener('drop', e => { if (!e.dataTransfer.files.length) return; e.preventDefault(); box.classList.remove('over'); loraUpload([...e.dataTransfer.files]); });
  $('#img-model').addEventListener('change', loraBox);
  $('#img-model').addEventListener('change', modelHint);
  $('#img-vmodel').addEventListener('change', loraBox);
}

// 恢复默认、设为默认、用内置默认。scope 是 m（模型）或 LoRA 在列表里的下标
async function tuneAct(m, act, scope) {
  const isM = scope === 'm', x = isM ? null : lsel[m][+scope];
  if (act === 'reset') {
    if (isM) modelReset(m); else { Object.keys(x).forEach(k => ITEM_F.includes(k) && delete x[k]); Object.assign(x, loraDef(x.name)); saveLoras(); }
    loraBox(); return;
  }
  const body = isM ? { scope: 'model', key: modelOf(m), values: act === 'clear' ? null : MODEL_F[m].reduce((o, f) => (o[f] = modelCur(m)[f], o), {}) }
    : { scope: 'lora', key: x.name, values: act === 'clear' ? null : itemVals(x) };
  try {
    const r = await api('/api/img/tune', { method: 'PUT', body });
    info.tune = r.tune;
    if (act === 'clear') { if (isM) modelReset(m); else { Object.keys(x).forEach(k => ITEM_F.includes(k) && delete x[k]); Object.assign(x, loraDef(x.name)); saveLoras(); } }
    else if (isM) modelReset(m);          // 存成默认后，当前值就等于默认
    loraBox();
    toast(act === 'clear' ? '已回到内置默认' : isM ? `已设为 ${nameOf(m)} 的默认` : `已设为「${titleOf(x.name)}」的默认`);
  } catch (err) { toast(err.message, 4000); }
}

// ---------------------------------------------------------------- 自定义尺寸、张数、秒数
// 下拉最后一项“自定义…”：弹框填值，填好的值作为新选项留在下拉里。尺寸存成“宽x高”，按模型要求取整
function wh(v, lo, hi, step) {
  const m = String(v).match(/(\d+)\s*[x×*,，\s]\s*(\d+)/i); if (!m) return null;
  const r = n => Math.min(hi, Math.max(lo, Math.round(n / step) * step));
  return `${r(+m[1])}x${r(+m[2])}`;
}
function int(v, lo, hi) { const n = Math.round(+String(v).replace(/[^\d.]/g, '')); return n ? String(Math.min(hi, Math.max(lo, n))) : null; }
const CUSTOM = {
  '#img-size': { ask: '尺寸（宽×高）', ph: '1024×1536', parse: v => wh(v, 512, 2048, 64), label: v => v.replace('x', '×') },
  '#img-count': { ask: '张数（1～16）', ph: '6', parse: v => int(v, 1, 16), label: v => v + ' 张' },
  '#img-vsize': { ask: '尺寸（宽×高）', ph: '768×768', parse: v => wh(v, 256, 1280, 32), label: v => v.replace('x', '×') },
};
function setOpt(sel, v) {
  if (v == null || v === '' || v === '*custom') return;
  v = String(v);
  if (![...sel.options].some(o => o.value === v)) {
    const c = CUSTOM['#' + sel.id], ok = c?.parse(v);
    if (!ok || ok !== v) return;
    sel.querySelector('[value="*custom"]').before(new Option(c.label(v), v));
  }
  sel.value = v;
}
function initCustom() {
  for (const id in CUSTOM) {
    const sel = $(id), c = CUSTOM[id];
    let prev = sel.value;
    sel.addEventListener('change', async () => {
      if (sel.value !== '*custom') { prev = sel.value; save({ [id.slice(5)]: prev }); return; }
      const t = await promptBox(c.ask, { placeholder: c.ph, ok: '确定' });
      const v = t && c.parse(t);
      if (!v) { if (t) toast('格式不对'); sel.value = prev; return; }
      setOpt(sel, v); prev = v; save({ [id.slice(5)]: v });
    });
  }
}
const numOrNull = v => (v ?? '').toString().trim() === '' ? null : +v;

// ---------------------------------------------------------------- 图库（按子文件夹分层显示，点文件夹卡片可进入）
// 归一化子文件夹相对路径（根目录返回空串 ""，子目录用 \ 分隔）
const normSub = s => (s || '').replace(/\//g, '\\').replace(/^\\+|\\+$/g, '');
const subOf = r => {
  const s = (r.show || '').replace(/^沙箱\\(图片|视频)\\?/, '');
  return s.includes('\\') ? normSub(s.slice(0, s.lastIndexOf('\\'))) : '';
};
const galKey = () => isVideo() ? 'vgalDir' : 'galDir';
const curGalDir = () => normSub(load()[galKey()] || '');
function setGalDir(dir) { save({ [galKey()]: normSub(dir) }); gallery(); }

// 卡片说明：留在当前目录里时不再重复显示目录名
const metaHtml = (r, meta) => {
  const sub = subOf(r), cur = curGalDir();
  const showSub = sub && sub.toLowerCase() !== cur.toLowerCase();
  return (showSub ? `<span data-noi18n>${esc(sub)}</span>${meta ? ' · ' : ''}` : '') + esc(meta);
};

function vcard(r) {
  const ls = r.model === 'h3turbo' ? [{ name: '加速' }] : r.loras || [], fast = ls.filter(x => x.name === '加速' || loraBy(x.name)?.steps).length;
  const mname = (info.video_models.find(m => m.id === (r.model === 'h3turbo' ? 'h3' : r.model))?.name.replace(/（.*/, '') || r.model) +
    (fast ? ' 加速' : '') + (ls.length > fast ? ` + LoRA ${ls.length - fast}` : '');
  const meta = [mname, r.size, r.length ? r.length + ' 秒' : '',
                r.refs?.length ? r.refs.map(x => ROLE[x] || x).join(' + ') : r.first_frame ? '有首帧' : '', r.secs != null ? '用时 ' + r.secs + ' 秒' : ''].filter(Boolean).join(' · ');
  // 缩略图：鼠标移上去静音预览，点一下在右边播放（有完整的进度条、音量）
  return `<div class="card" title="${esc(r.prompt || '')}"><div class="vthumb" data-vpath="${esc(r.path)}"><video src="${raw(r.path)}" muted loop preload="metadata" playsinline></video>
    <svg class="i vplay"><use href="#ic-play"/></svg></div>
    <div class="meta2">${metaHtml(r, meta)}</div>
    <div class="acts" data-path="${esc(r.path)}">
      <button data-act="open">播放</button><button data-act="vagain">同参数</button><button data-act="copy">复制提示词</button><button data-act="del" class="del">删除</button></div></div>`;
}

function card(r) {
  if (r.kind === 'video') return vcard(r);
  const meta = [r.kind === 'edit' ? '改图' : r.kind === 'upscale' ? '放大' : (info.models.find(m => m.id === r.model)?.name || r.model) + (r.loras?.length ? ` + LoRA ${r.loras.length}` : '') + (r.style_ref ? ' + 风格参考' : '') + (r.hires ? ' + 高清精绘' : ''),
                r.seed != null ? '种子 ' + r.seed : '', r.secs != null ? r.secs + ' 秒' : ''].filter(Boolean).join(' · ');
  return `<div class="card" title="${esc(r.prompt || '')}"><img src="${raw(r.path)}" alt="" loading="lazy" data-zoom-src="${esc(r.path)}" draggable="true">
    <div class="meta2">${metaHtml(r, meta)}</div>
    <div class="acts" data-path="${esc(r.path)}">
      <button data-act="open">打开</button><button data-act="edit">改图</button><button data-act="up">放大</button><button data-act="vid">做视频</button>
      ${r.kind === 't2i' ? '<button data-act="again">同参数</button><button data-act="copy">复制提示词</button>' : ''}<button data-act="del" class="del">删除</button></div></div>`;
}

function folderCard(path, name, recs, subCount, v) {
  const covers = recs.slice(0, v ? 1 : 4);
  let thumb = `<div class="fthumb empty"><svg class="i"><use href="#ic-dir"/></svg></div>`;
  if (covers.length) {
    const cls = !v && covers.length >= 2 ? 'fthumb mosaic' : 'fthumb single';
    const media = covers.map(r => v
      ? `<video src="${raw(r.path)}" muted preload="metadata" playsinline></video>`
      : `<img src="${raw(r.path)}" alt="" loading="lazy">`).join('');
    thumb = `<div class="${cls}">${media}<span class="fbadge"><svg class="i"><use href="#ic-dir"/></svg>${recs.length}</span></div>`;
  }
  const sub = [recs.length ? `${recs.length} ${v ? '个视频' : '张图片'}` : '', subCount ? `${subCount} 个子文件夹` : ''].filter(Boolean).join(' · ') || '空文件夹';
  return `<div class="card fcard" data-gal-dir="${esc(path)}" title="点开文件夹：${esc(path)}">${thumb}
    <div class="fname" data-noi18n>${esc(name)}</div><div class="fsub">${esc(sub)}</div></div>`;
}

function gallery() {
  const v = isVideo(), mine = r => (r.kind === 'video') === v, baseName = v ? '视频' : '图片';
  const seen = new Set(live.map(r => r.path));
  const allRecs = [...live.filter(mine).slice().reverse(), ...info.history.filter(r => !seen.has(r.path) && mine(r))];

  // 收集真实目录（含空文件夹与多级目录）+ 历史记录里出现的目录
  const dirMap = new Map();        // lower -> canonical relative path
  const addDir = d => {
    const n = normSub(d);
    if (!n) return;
    const parts = n.split('\\');
    for (let i = 1; i <= parts.length; i++) {
      const p = parts.slice(0, i).join('\\'), k = p.toLowerCase();
      if (!dirMap.has(k)) dirMap.set(k, p);
    }
  };
  ((v ? info.video_folders : info.folders) || []).forEach(addDir);
  allRecs.forEach(r => addDir(subOf(r)));

  // 若当前浏览目录已被删/改名，自动回退到最近的尚存父目录或根目录
  let cur = curGalDir();
  while (cur && !dirMap.has(cur.toLowerCase())) {
    const idx = cur.lastIndexOf('\\');
    cur = idx > 0 ? cur.slice(0, idx) : '';
  }
  if (cur !== curGalDir()) save({ [galKey()]: cur });
  const curCanon = cur ? dirMap.get(cur.toLowerCase()) : '';
  const curLow = curCanon.toLowerCase();
  const prefix = curLow ? curLow + '\\' : '';

  // 当前目录的直接子文件夹
  const childDirs = [...dirMap.values()].filter(d => {
    const dl = d.toLowerCase();
    if (!curLow) return !dl.includes('\\');
    return dl.startsWith(prefix) && !dl.slice(prefix.length).includes('\\');
  }).sort((a, b) => a.localeCompare(b, 'zh-CN'));

  // 属于当前目录的直接文件（不再把子文件夹文件平铺出来）
  const directRecs = allRecs.filter(r => subOf(r).toLowerCase() === curLow);

  // 顶部面包屑导航 + 返回上级
  const segs = curCanon ? curCanon.split('\\') : [];
  const parentDir = segs.length > 1 ? segs.slice(0, -1).join('\\') : '';
  const crumbs = [`<button type="button" class="gal-crumb${curCanon ? '' : ' cur'}" data-gal-dir="">${baseName}</button>`];
  segs.forEach((seg, i) => {
    const p = segs.slice(0, i + 1).join('\\'), last = i === segs.length - 1;
    crumbs.push(`<span class="gal-sep">/</span><button type="button" class="gal-crumb${last ? ' cur' : ''}" data-gal-dir="${esc(p)}" data-noi18n>${esc(seg)}</button>`);
  });
  const stat = [childDirs.length ? `${childDirs.length} 个文件夹` : '', directRecs.length ? `${directRecs.length} ${v ? '个视频' : '张'}` : ''].filter(Boolean).join(' · ');
  $('#img-gal-label').className = 'label gal-head';
  $('#img-gal-label').innerHTML = `${curCanon ? `<button type="button" class="btn sm" data-gal-dir="${esc(parentDir)}">返回上级</button>` : ''}
    <div class="gal-crumbs">${crumbs.join('')}</div>${stat ? `<span class="gal-stat">${esc(stat)}</span>` : ''}`;

  // 渲染子文件夹卡片（按最新文件时间降序，空文件夹排后）
  const folderHtml = childDirs.map(d => {
    const dl = d.toLowerCase(), dp = dl + '\\';
    const inside = allRecs.filter(r => { const s = subOf(r).toLowerCase(); return s === dl || s.startsWith(dp); });
    const subCnt = [...dirMap.values()].filter(x => x.toLowerCase().startsWith(dp)).length;
    return { d, inside, subCnt, latest: inside[0]?.time || 0 };
  }).sort((a, b) => (b.latest - a.latest) || a.d.localeCompare(b.d, 'zh-CN'))
    .map(x => folderCard(x.d, x.d.split('\\').pop(), x.inside, x.subCnt, v)).join('');

  const targetDir = normSub(folder() || '').toLowerCase();
  const pending = job && jobKind === (v ? 'video' : 'image') && targetDir === curLow
    ? `<div class="card pending"><span class="spin"></span><span id="img-pending-text">生成中</span></div>` : '';
  $('#img-gallery').classList.toggle('vids', v);
  $('#img-gallery').innerHTML = pending + folderHtml + directRecs.map(card).join('') ||
    `<div class="hint">${curCanon ? '这个文件夹里还没有' : '还没有'}${v ? '视频' : '图片'}</div>`;
}

// 删除：移到 沙箱\.回收站（和文件管理器的删除一样，能找回来）
async function delRec(p) {
  try { await api('/api/files/trash', { method: 'POST', body: { path: p } }); } catch (e) { toast(e.message); return; }
  for (const list of [live, info.history]) { const i = list.findIndex(r => r.path === p); if (i >= 0) list.splice(i, 1); }
  emit('files-trashed', { path: p }); emit('files-refresh');
  gallery(); toast('已移到回收站');
}

const findRec = p => live.find(r => r.path === p) || info.history.find(r => r.path === p);

// ---------------------------------------------------------------- 任务
function status(html) { $('#img-status').innerHTML = html; }

function onEvent(ev) {
  if (ev.type === 'status') status(`<div><span class="spin"></span> ${esc(ev.text)}</div>`);
  else if (ev.type === 'tags') { status(`<div>${ev.label === 'expand' ? '扩写结果：' : '转成的标签：'}</div><div class="tags">${esc(ev.text)}</div>`); }
  else if (ev.type === 'start') {
    const prev = $('#img-status').querySelector('.tags')?.outerHTML || '';
    status(`${prev}<div>${esc(ev.model)}${ev.size ? ' · ' + esc(ev.size) : ''}${jobKind === 'video' ? '' : ` · 共 ${ev.n} 张`}</div>` +
      (ev.positive ? `<details><summary>实际发给模型的提示词</summary><div class="tags">${esc(ev.positive)}</div><div class="tags">负面：${esc(ev.negative)}</div></details>` : ''));
    $('#img-sub').textContent = ev.model;
  } else if (ev.type === 'image') {
    live.push(ev); gallery(); emit('files-refresh');
  } else if (ev.type === 'done' || ev.type === 'error' || ev.type === 'lost') {
    stopNote?.(); stopNote = null;
    job = null; save({ job: null }); syncBtns();
    if (ev.type === 'error') status(`<div class="err-line">${esc(ev.message)}</div>`);
    if (ev.type === 'lost') status('<div class="err-line">和服务的连接断了</div>');
    if (ev.type === 'done') $('#img-status').insertAdjacentHTML('beforeend', `<div>完成，${ev.secs} 秒${ev.stopped ? '（已停止）' : ''}</div>`);
    gallery(); emit('status-refresh');
    api('/api/img/info').then(d => { info.history = d.history; gallery(); });
  }
}

let stopNote = null, netSaved = '', jobKind = 'image';
function follow(id, kind = load().jobKind || 'image') {
  job = id; jobKind = kind; syncBtns(); gallery();
  const es = new EventSource(`/api/jobs/${id}/events`);
  es.onmessage = e => { const ev = JSON.parse(e.data); onEvent(ev); if (['done', 'error'].includes(ev.type)) es.close(); };
  es.onerror = () => { if (es.readyState === EventSource.CLOSED && job === id) { stopNote?.(); stopNote = null; onEvent({ type: 'lost' }); } };
  // 断了、浏览器在重连：显示重连提示，连上后换回原来的状态
  watchStream(es, s => {
    stopNote?.(); stopNote = null;
    if (s.state === 'reconnecting') { netSaved = $('#img-status').innerHTML; stopNote = reconnectNote(s.last, status); }
    else status(netSaved);
  });
}

async function start(body) {
  if (job) { toast('上一个任务还没完成'); return; }
  status('<div><span class="spin"></span> 准备中</div>');
  live.length = 0;
  try {
    const r = await api('/api/img/jobs', { method: 'POST', body });
    if (r.agent_busy) toast(`Agent 正在运行：生成${body.kind === 'video' ? '视频' : '图片'}要换显卡上的模型，Agent 下一步会重新加载`, 4500);
    const kind = body.kind === 'video' ? 'video' : 'image';
    save({ job: r.job, jobKind: kind, [kind === 'video' ? 'vgalDir' : 'galDir']: normSub(body.folder || '') });
    follow(r.job, kind);
  } catch (e) { status(`<div class="err-line">${esc(e.message)}</div>`); }
}

// 片长装不下脚本里写的镜头时间时要多长（和后端 image.script_secs 同一套：离片尾不到 1 秒就算装不下）；装得下返回 0。
// 2026-12-05：脚本按 10 秒排、片长 5 秒，镜头被压缩，四个季节只拍出三个
const SHOT_AT = /^\s*[[【]\s*(?:镜头|shot)\s*\d+\s*(?:(?:[,，:：@]|\bat\b|从)?\s*(\d+(?:\.\d+)?)\s*(?:秒|s|secs?|seconds?)?\s*(?:开始|起)?)?\s*[\]】]/gim;
function scriptNeed(text, cur) {
  const marks = [...text.matchAll(SHOT_AT)];
  const starts = marks.slice(1).map(m => m[1]).filter(x => x != null).map(Number);
  if (marks.length < 2 || !starts.length) return 0;
  const a = Math.max(5, Math.round(cur * 24)), dur = (a + ((5 - a % 17) % 17 + 17) % 17) / 24, last = Math.max(...starts);
  if (last <= dur - 1) return 0;
  return Math.min(20, Math.ceil(last + Math.max(1.5, last / (marks.length - 1))));
}

async function vidGo() {
  const cur = params('video').secs, need = scriptNeed($('#img-vid-text').value, cur);
  if (need) {
    if (!await confirmBox(`片长改成 ${need} 秒？`, `脚本里的镜头排到了 ${need} 秒左右，现在片长只有 ${cur} 秒，不改的话镜头会被压缩、平均分配。想按 ${cur} 秒拍，就把脚本里的秒数改小或者删掉。`,
      { ok: `改成 ${need} 秒并生成`, cancel: '先不生成' })) return;
    modelSet('video', { secs: need }); loraBtns();
  }
  start(vidBody());
}

function vidBody() {
  const seed = $('#img-vseed').value.trim();
  return { kind: 'video', prompt: $('#img-vid-text').value, model: $('#img-vmodel').value, size: $('#img-vsize').value, ...params('video'),
           seed: seed === '' ? null : +seed, folder: folder(), loras: activeLoras('video'), enhance: load().venhance !== false,
           writer: $('#img-vwriter').value,
           ...(vrefs.length ? { refs: vrefs.map(x => ({ ...(x.path ? { path: x.path } : { image: x.data }), role: x.role })) } : {}) };
}

// ---------------------------------------------------------------- 视频的图：首帧、尾帧，或只当参考（2026-11-22）
// 最多 9 张，顺序就是描述里的 <图N>（英文写 <Picture N>）。有“参考”的图后端走官方全参考模式，只有首尾帧照旧图生视频。
const MAX_VREFS = 9;
const vrefs = [];            // [{path} 或 {data}, url, role: 'first' | 'last' | 'ref'}]
const ROLE = { first: '首帧', last: '尾帧', ref: '参考' };
const TAG_RE = /([<[【]\s*(?:图片?|picture|pic|image|img)\s*)(\d+)(\s*[>\]】])|(@\s*(?:图片?|picture|pic|image|img)\s*)(\d+)/gi;
const vfile = Object.assign(document.createElement('input'), { type: 'file', accept: 'image/*', multiple: true });

function addVref(s) {
  if (vrefs.length >= MAX_VREFS) { toast(`最多 ${MAX_VREFS} 张`); return; }
  vrefs.push({ ...s, role: vrefs.length ? 'ref' : 'first' });       // 第一张默认当首帧（和以前一样），后面的默认当参考
  renderVrefs();
}

function renderVrefs() {
  const box = document.querySelector('.img-src[data-src="vid"]');
  box.classList.toggle('has', vrefs.length > 0);
  if (!vrefs.length) {
    box.innerHTML = `<div class="ocr-empty"><div title="可选，最多 ${MAX_VREFS} 张。第一张默认当首帧；也可以设成尾帧，或只当参考（人物、场景、画风），在描述里用 &lt;图1&gt; 指代">参考图</div>
      <div class="vr-acts"><button class="btn" data-vref-pick>选择图片</button>${viewFile ? `<button class="btn" data-use-view="vid">用右边打开的图片</button>` : ''}</div></div>`;
    return;
  }
  const full = vrefs.some(x => x.role === 'ref');
  const hint = full ? '有参考图：按官方的全参考模式生成。在描述里用 &lt;图1&gt;、&lt;图2&gt; 说清每张图怎么用，点图就能插入'
    : vrefs.length === 1 ? (vrefs[0].role === 'first' ? '图生视频：从这张图开始' : '视频最后落在这张图上') : '从首帧过渡到尾帧';
  box.innerHTML = `<div class="vr-list">${vrefs.map((x, i) => `
    <div class="vr" data-i="${i}">
      <img src="${esc(x.url)}" alt="" data-vref-tag title="点一下把 <图${i + 1}> 加进描述">
      <b class="vr-n">图${i + 1}</b>
      <button type="button" class="vr-x" data-vref-del title="移除">×</button>
      <button type="button" class="vr-role ${x.role}" data-vref-role title="这张图的用途">${ROLE[x.role]}<i>▾</i></button>
    </div>`).join('')}
    ${vrefs.length < MAX_VREFS ? `<button type="button" class="vr vr-add" data-vref-pick title="添加图片（也可以粘贴、拖进来）"><svg class="i"><use href="#ic-plus"/></svg></button>` : ''}</div>
    <div class="vid-hint">${hint}</div>`;
}

function vrefRole(btn, i) {
  const x = vrefs[i];
  popMenu(btn, [
    { value: 'first', label: '首帧', desc: '视频从这张图开始', on: x.role === 'first' },
    { value: 'last', label: '尾帧', desc: '视频最后落在这张图上', on: x.role === 'last' },
    { value: 'ref', label: '参考', desc: '只借人物、场景或画风，在描述里用 <图N> 说怎么用', on: x.role === 'ref' },
  ], v => {
    if (v !== 'ref') vrefs.forEach(y => { if (y !== x && y.role === v) y.role = 'ref'; });     // 首帧、尾帧各一张
    x.role = v; renderVrefs();
  }, { title: `图${i + 1} 的用途` });
}

// 把 <图N> 插到光标处：描述是纯英文（或英文界面、还空着）就插 <Picture N>
function vrefTag(i) {
  const ta = $('#img-vid-text'), v = ta.value;
  const en = v.trim() ? !/[぀-ヿ一-鿿]/.test(v) : window.I18N?.lang === 'en';
  const tag = en ? `<Picture ${i + 1}>` : `<图${i + 1}>`;
  const a = ta.selectionStart ?? v.length, b = ta.selectionEnd ?? v.length;
  ta.value = v.slice(0, a) + tag + v.slice(b);
  ta.focus(); ta.setSelectionRange(a + tag.length, a + tag.length);
  ta.dispatchEvent(new Event('input'));
}

// 移除第 i 张：描述里后面的编号跟着减一；被移除的那张还被提到就提醒一下
function vrefDel(i) {
  vrefs.splice(i, 1);
  const ta = $('#img-vid-text'), n = i + 1;
  let hit = false;
  ta.value = ta.value.replace(TAG_RE, (m, a, k1, c, at, k2) => {
    const k = +(k1 || k2);
    if (k === n) { hit = true; return m; }
    return k > n ? (a ? a + (k - 1) + c : at + (k - 1)) : m;
  });
  ta.dispatchEvent(new Event('input'));
  renderVrefs();
  if (hit) toast(`描述里还提到了图${n}，记得改一下`, 3500);
}

function genBody(extra = {}) {
  const seed = $('#img-seed').value.trim(), st = load();
  const sr = sref && canStyleRef() ? { style_ref: { ...(sref.path ? { path: sref.path } : { image: sref.data }),
                                                    weight: +(st.srefWeight ?? 0.85), mode: st.srefMode === 'standard' ? 'standard' : 'precise' } } : {};
  return { kind: 't2i', prompt: $('#img-prompt').value, model: $('#img-model').value, preset: $('#img-preset').value || null,
           size: $('#img-size').value, count: +$('#img-count').value, seed: seed === '' ? null : +seed, folder: folder(),
           loras: activeLoras('image'), ...params('image'), enhance: st.enhance !== false, hires: !!st.hires, ...sr, ...extra };
}

function srcBody(which) {
  const s = src[which];
  if (!s) { toast('先放一张图'); return null; }
  return s.path ? { path: s.path } : { image: s.data };
}

// ---------------------------------------------------------------- 改图、放大的原图
function setSrc(which, s) {
  src[which] = s;
  const box = document.querySelector(`.img-src[data-src="${which}"]`);
  box.classList.toggle('has', !!s);
  if (which === 'vid') {        // 视频的图：多张，见 addVref
    src.vid = null;
    if (s) addVref(s); else renderVrefs();
    return;
  }
  box.innerHTML = s ? `<img src="${esc(s.url)}" alt="">` :
    `<div class="ocr-empty"><div>粘贴图片（Ctrl+V）、拖进来，或者在下面的图库里点“${which === 'edit' ? '改图' : '放大'}”</div>
     ${viewFile ? `<button class="btn" data-use-view="${which}">用右边打开的图片</button>` : ''}</div>`;
}

function fromBlob(which, blob) {
  if (!blob?.type.startsWith('image/')) { toast('这不是图片'); return; }
  const r = new FileReader();
  r.onload = () => setSrc(which, { data: r.result, url: r.result });
  r.readAsDataURL(blob);
}

// 底部输入框三个标签共用：只显示当前标签的文本框、选项和发送按钮；任务进行中发送换成停止
function syncBtns() {
  document.querySelectorAll('#img-composer [data-for]').forEach(x => { x.hidden = x.dataset.for !== tab || (!!job && x.classList.contains('send')); });
  $('#img-stop').hidden = !job;
}

function switchTab(t) {
  const was = isVideo();
  tab = t;
  document.querySelectorAll('#img-tabs b').forEach(b => b.classList.toggle('on', b.dataset.tab === t));
  document.querySelectorAll('#img-mode b').forEach(b => b.classList.toggle('on', b.dataset.mode === (isVideo() ? 'video' : 'image')));
  $('#img-tabs').hidden = isVideo();
  document.querySelectorAll('.img-tab').forEach(x => { x.hidden = x.dataset.tab !== t; });
  syncBtns();
  if (t !== 't2i') $('#img-sref-box')?.classList.remove('open');
  save(isVideo() ? { tab: t } : { tab: t, imgTab: t });
  if (was !== isVideo()) { folderSelect(); gallery(); }
  if (info.loras) loraBox();
  emit('img-mode', isVideo() ? 'video' : 'image');      // 左边文件管理器跟着换到 沙箱\视频 / 沙箱\图片
  dirShow();
}

// ---------------------------------------------------------------- 视频导演侧栏（2026-12-05）
// 多轮对话改分镜：每轮把对话、描述框里当前的脚本、片长、尺寸、图的用途发给 /api/img/director；
// 回复走任务事件流，导演说的话边写边显示，<分镜> 里的脚本写完后整段换进描述框（insertText，Ctrl+Z 能撤回）。对话记在本机。
let dirJob = null, dirES = null;
const dirMsgs = () => load().dirMsgs || [];
const dirSave = msgs => save({ dirMsgs: msgs.slice(-40) });
const SHOT_MARK = /^\s*[[【]\s*(?:镜头|shot)\s*\d+/gim;
const noteOf = t => { const i = t.search(/<\s*分镜\s*>/); return i < 0 ? t : t.slice(0, i); };   // 流式中只显示 <分镜> 前面的话

function dirShow() {
  const on = isVideo() && load().dirOpen === true;
  $('#img-dir').hidden = !on;
  $('#mod-img').classList.toggle('dir-on', on);
  $('#img-vdirect').classList.toggle('primary', on);
  if (on) dirRender();
}

function dirRender() {
  const msgs = dirMsgs(), list = $('#img-dir-list');
  if (!msgs.length) { list.innerHTML = '<div class="vdir-empty">说一句想法开始</div>'; return; }
  const cur = $('#img-vid-text').value.trim();
  let v = 0;
  list.innerHTML = msgs.map((m, i) => {
    if (m.role === 'user') return `<div class="u">${esc(m.text)}</div>`;
    const say = (m.pending ? noteOf(m.text) : m.text).trim();
    let body = say ? `<div class="md-body">${m.err ? esc(say) : md(say)}</div>` : '';
    if (m.pending) body += /<\s*分镜/.test(m.text) ? '<div class="vd-ver"><span class="spin"></span>写分镜中……</div>' : say ? '' : '<span class="spin"></span>';
    if (m.script) {
      v += 1;
      const n = (m.script.match(SHOT_MARK) || []).length || 1, same = m.script.trim() === cur;
      body += `<div class="vd-ver${same ? ' cur' : ''}">分镜 v${v} · ${n} 个镜头${same ? ' · 当前' : ` <button class="btn sm" data-dir-use="${i}">用这版</button>`}</div>`;
    }
    // 每条回复标出是哪个模型（中途可以换模型）
    return `<div class="a${m.err ? ' err' : ''}">${m.name ? `<div class="who">${esc(m.name)}</div>` : ''}${body}</div>`;
  }).join('');
  list.scrollTop = list.scrollHeight;
}

function setScript(text) {
  const ta = $('#img-vid-text');
  ta.focus(); ta.select();
  if (!document.execCommand('insertText', false, text)) ta.value = text;
  ta.setSelectionRange(0, 0); ta.scrollTop = 0;
  ta.dispatchEvent(new Event('input'));
}

function dirBtns() { $('#img-dir-go').hidden = !!dirJob; $('#img-dir-stop').hidden = !dirJob; }

function dirFinish(patch) {
  const msgs = dirMsgs(), last = msgs[msgs.length - 1];
  if (last?.pending) { Object.assign(last, patch); delete last.pending; }
  dirSave(msgs); save({ dirJob: null });
  dirJob = null; dirES?.close(); dirES = null;
  dirBtns(); dirRender();
}

function dirFollow(id) {
  dirJob = id; dirBtns();
  let text = '';
  const es = dirES = new EventSource(`/api/jobs/${id}/events`);
  es.onmessage = e => {
    const ev = JSON.parse(e.data);
    if (ev.type === 'delta') {
      text += ev.text;
      const msgs = dirMsgs(), last = msgs[msgs.length - 1];
      if (last?.pending) { last.text = text; dirSave(msgs); dirRender(); }
    } else if (ev.type === 'result') {
      if (ev.script) setScript(ev.script);
      // 导演定了片长（或镜头排到了片长外面）：片长设置跟着改，免得生成时镜头被压缩
      if (ev.secs) { modelSet('video', { secs: ev.secs }); loraBtns(); toast(`片长改成 ${ev.secs} 秒`, 3500); }
      dirFinish({ text: (ev.note || '') + (ev.secs ? `\n\n（片长已改成 ${ev.secs} 秒）` : '') + (ev.stopped ? '（已停止）' : ''),...(ev.script ? { script: ev.script } : {}), ...(ev.name ? { name: ev.name } : {}) });
      $('#img-dir-text').focus();
    } else if (ev.type === 'error') dirFinish({ text: '出错：' + ev.message, err: true });
    else if (ev.type === 'done' && dirJob === id) dirFinish({ text: noteOf(text) || '（没有回复）' });
  };
  es.onerror = () => { if (es.readyState === EventSource.CLOSED && dirJob === id) dirFinish({ text: noteOf(text) + '（连接断了）', err: !text }); };
}

async function dirSend() {
  const ta = $('#img-dir-text'), text = ta.value.trim();
  if (!text || dirJob) return;
  const msgs = dirMsgs();
  msgs.push({ role: 'user', text });
  const hist = msgs.map(m => ({ role: m.role, text: m.text, updated: !!m.script }));
  msgs.push({ role: 'assistant', text: '', pending: true, name: ($('#img-vwriter').selectedOptions[0]?.textContent || '').replace(/（常驻）$/, '') });
  ta.value = '';
  dirSave(msgs); dirRender();
  dirJob = 'pending'; dirBtns();
  try {
    const r = await api('/api/img/director', { method: 'POST', body: { messages: hist, script: $('#img-vid-text').value, secs: params('video').secs,
      size: $('#img-vsize').value, roles: vrefs.map(x => x.role), model: $('#img-vwriter').value } });
    if (r.agent_busy) toast('Agent 正在运行：导演用了别的模型，Agent 下一步会重新加载', 4500);
    save({ dirJob: r.job });
    dirFollow(r.job);
  } catch (e) { dirJob = null; dirFinish({ text: e.message, err: true }); }
}

function initDirector() {
  $('#img-vdirect').onclick = () => { save({ dirOpen: load().dirOpen !== true }); dirShow(); if (load().dirOpen) $('#img-dir-text').focus(); };
  $('#img-dir-close').onclick = () => { save({ dirOpen: false }); dirShow(); };
  $('#img-dir-go').onclick = dirSend;
  $('#img-dir-stop').onclick = () => { if (dirJob && dirJob !== 'pending') api(`/api/jobs/${dirJob}/stop`, { method: 'POST' }).catch(() => {}); };
  $('#img-dir-new').onclick = () => {
    if (dirJob && dirJob !== 'pending') api(`/api/jobs/${dirJob}/stop`, { method: 'POST' }).catch(() => {});
    dirES?.close(); dirES = null; dirJob = null; dirBtns();
    save({ dirMsgs: [], dirJob: null }); dirRender(); $('#img-dir-text').focus();
  };
  $('#img-dir-text').addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); dirSend(); }
  });
  $('#img-dir-list').addEventListener('click', e => {
    const b = e.target.closest('[data-dir-use]');
    if (b) { setScript(dirMsgs()[+b.dataset.dirUse].script); dirRender(); }
  });
  $('#img-vwriter').addEventListener('change', dirRender);
  // 刷新前导演还在写：接着跟（事件从头重放）；服务重启过任务没了就标成断开
  const last = dirMsgs().slice(-1)[0];
  if (load().dirJob && last?.pending) { last.text = ''; dirSave(dirMsgs().slice(0, -1).concat(last)); dirFollow(load().dirJob); }
  else if (last?.pending) dirFinish({ text: '（上次没写完）', err: true });
  dirBtns(); dirShow();
}

// ---------------------------------------------------------------- 画风预设
function peFill(id) {
  const p = info.presets.find(x => x.id === id) || { id: '', name: '', artists: [], style: '', negative: '' };
  $('#img-pe-pick').value = p.id;
  $('#img-pe-name').value = p.name; $('#img-pe-artists').value = (p.artists || []).join('\n');
  $('#img-pe-style').value = p.style || ''; $('#img-pe-neg').value = p.negative || '';
}

function peOpen() {
  $('#img-pe-pick').innerHTML = info.presets.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('') + '<option value="">新建预设</option>';
  peFill($('#img-preset').value || (info.presets[0]?.id ?? ''));
  $('#img-preset-box').hidden = false;
}

async function peSave() {
  const name = $('#img-pe-name').value.trim();
  if (!name) { toast('写个名字'); return; }
  const id = $('#img-pe-pick').value || 'p' + Date.now().toString(36);
  const item = { ...(info.presets.find(x => x.id === id) || {}), id, name,
                 artists: $('#img-pe-artists').value.split('\n').map(s => s.trim()).filter(Boolean),
                 style: $('#img-pe-style').value.trim(), negative: $('#img-pe-neg').value.trim() };
  const list = info.presets.some(x => x.id === id) ? info.presets.map(x => x.id === id ? item : x) : [...info.presets, item];
  info.presets = (await api('/api/img/presets', { method: 'PUT', body: { presets: list } })).presets;
  presetSelect(id); save({ preset: id }); peOpen(); peFill(id); toast('已保存');
}

async function peDel() {
  const id = $('#img-pe-pick').value;
  if (!id || !await confirmBox('删除这个画风预设？', '', { ok: '删除', danger: true })) return;
  info.presets = (await api('/api/img/presets', { method: 'PUT', body: { presets: info.presets.filter(x => x.id !== id) } })).presets;
  presetSelect(''); peOpen();
}

// ---------------------------------------------------------------- 初始化
export async function initImage() {
  const s = load();
  $('#img-prompt').value = s.prompt || '';
  setOpt($('#img-size'), s.size); setOpt($('#img-count'), s.count);
  $('#img-vid-text').value = s.vprompt || '';
  setOpt($('#img-vsize'), s.vsize);
  initCustom();
  switchTab(s.tab || 't2i');
  setSrc('edit', null); setSrc('up', null); setSrc('vid', null);
  await refresh();
  initLora(); loraBox();

  $('#img-tabs').onclick = e => { const b = e.target.closest('b'); if (b) switchTab(b.dataset.tab); };
  $('#img-mode').onclick = e => { const b = e.target.closest('b'); if (b) switchTab(b.dataset.mode === 'video' ? 'video' : (load().imgTab || 't2i')); };
  $('#img-vid-text').addEventListener('input', () => save({ vprompt: $('#img-vid-text').value }));
  $('#img-vid-text').addEventListener('keydown', e => { if (e.key === 'Enter' && e.ctrlKey) { e.preventDefault(); vidGo(); } });
  $('#img-vid-go').onclick = vidGo;
  for (const id of ['#img-vmodel']) $(id).onchange = () => save({ [id.slice(5)]: $(id).value });
  $('#img-prompt').addEventListener('input', () => save({ prompt: $('#img-prompt').value }));
  $('#img-prompt').addEventListener('keydown', e => { if (e.key === 'Enter' && e.ctrlKey) { e.preventDefault(); start(genBody()); } });
  $('#img-go').onclick = () => start(genBody());
  $('#img-stop').onclick = async () => { if (job) await api(`/api/jobs/${job}/stop`, { method: 'POST' }); toast(jobKind === 'video' ? '已停止' : '这张画完就停'); };
  for (const id of ['#img-model']) $(id).onchange = () => save({ [id.slice(5)]: $(id).value });
  $('#img-preset').onchange = () => {
    const p = info.presets.find(x => x.id === $('#img-preset').value);
    if (p?.model && info.models.some(m => m.id === p.model && m.ok)) { $('#img-model').value = p.model; save({ model: p.model }); modelHint(); }
    save({ preset: $('#img-preset').value }); note();
  };
  $('#img-hires').onclick = () => { save({ hires: !load().hires }); modelHint(); };
  $('#img-enhance').onclick = () => { save({ enhance: load().enhance === false }); modelHint(); };
  $('#img-sref-btn').onclick = () => srefOpen();
  sfile.onchange = () => { if (sfile.files[0]) setSrefBlob(sfile.files[0]); };
  const scard = $('#img-sref-card');
  scard.addEventListener('click', e => {
    if (e.target.closest('[data-sref-close]')) { srefOpen(false); return; }
    if (e.target.closest('[data-sref-pick]')) { sfile.value = ''; sfile.click(); return; }
    if (e.target.closest('[data-sref-clear]')) { sref = null; srefRender(); return; }
    const z = e.target.closest('img[data-zoom-src]'); if (z) emit('zoom', z.src);
  });
  scard.addEventListener('input', e => {
    const r = e.target.closest('[data-sref-w]');
    if (r) {
      const v = +r.value; save({ srefWeight: v });
      const lb = scard.querySelector('[data-sref-wv]'); if (lb) lb.textContent = v.toFixed(2);
      if (sref) $('#img-sref-btn').textContent = `风格参考 ${v.toFixed(2).replace(/0$/, '')}`;
    }
  });
  scard.addEventListener('change', e => {
    const m = e.target.closest('[data-sref-mode]');
    if (m) { save({ srefMode: m.value }); srefRender(); }
  });
  scard.addEventListener('dragover', e => { e.preventDefault(); scard.classList.add('over'); });
  scard.addEventListener('dragleave', () => scard.classList.remove('over'));
  scard.addEventListener('drop', e => {
    e.preventDefault(); scard.classList.remove('over');
    const p = e.dataTransfer.getData(DRAG);
    if (p) { if (IMG.test(p)) { sref = { path: p, url: raw(p) }; srefRender(); } else toast('这不是图片'); return; }
    if (e.dataTransfer.files[0]) setSrefBlob(e.dataTransfer.files[0]);
  });
  // 视频：扩写开关；“加镜头”在描述末尾加一行 [镜头N]（已经有一段没标镜头的文字时，先把它标成 [镜头1]）
  const venh = () => $('#img-venhance').classList.toggle('on', load().venhance !== false);
  venh();
  $('#img-venhance').onclick = () => { save({ venhance: load().venhance === false }); venh(); };
  $('#img-vwriter').onchange = () => save({ vwriter: $('#img-vwriter').value });
  initDirector();
  $('#img-vshot').onclick = () => {
    const ta = $('#img-vid-text'), MARK = /^\s*[[【]\s*(?:镜头|shot)\s*\d+/gim;
    let v = ta.value.replace(/\s+$/, '');
    let n = (v.match(MARK) || []).length;
    // 已经用了 [shot1] 写法、描述是纯英文、或者英文界面（空着时）：插英文标记
    const en = /^\s*\[\s*shot/im.test(v) || (!/^\s*[[【]\s*镜头/m.test(v) && (v ? !/[぀-ヿ一-鿿]/.test(v) : window.I18N?.lang === 'en'));
    const mark = i => en ? `[shot${i}]` : `[镜头${i}]`;
    if (!n && v) { v = mark(1) + ' ' + v; n = 1; }
    ta.value = (v ? v + '\n' : '') + mark(n + 1) + ' ';
    ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length);
    ta.dispatchEvent(new Event('input'));
  };
  $('#img-totags').onclick = async () => {
    const text = $('#img-prompt').value.trim();
    if (!text) return;
    $('#img-totags').textContent = '转换中……';
    try {
      const r = await api('/api/img/tags', { method: 'POST', body: { text, model: $('#img-model').value } });
      $('#img-prompt').value = r.tags; save({ prompt: r.tags });
    } catch (e) { toast(e.message, 4000); }
    $('#img-totags').textContent = '转成标签';
  };
  $('#img-preset-edit').onclick = peOpen;
  $('#img-pe-pick').onchange = () => peFill($('#img-pe-pick').value);
  $('#img-pe-save').onclick = () => peSave().catch(e => toast(e.message));
  $('#img-pe-del').onclick = () => peDel().catch(e => toast(e.message));
  $('#img-pe-close').onclick = () => { $('#img-preset-box').hidden = true; };

  $('#img-edit-go').onclick = () => { const b = srcBody('edit'); if (b) start({ kind: 'edit', instruction: $('#img-edit-text').value, folder: folder(), ...b }); };
  $('#img-edit-text').addEventListener('keydown', e => { if (e.key === 'Enter' && e.ctrlKey) { e.preventDefault(); $('#img-edit-go').click(); } });
  $('#img-up-go').onclick = () => { const b = srcBody('up'); if (b) start({ kind: 'upscale', scale: +$('#img-scale').value, folder: folder(), ...b }); };

  $('#img-body').addEventListener('click', e => {
    const gd = e.target.closest('[data-gal-dir]'); if (gd) { if (!gd.classList.contains('cur')) setGalDir(gd.dataset.galDir); return; }
    const z = e.target.closest('img[data-zoom-src]'); if (z) { emit('zoom', z.src); return; }
    const u = e.target.closest('[data-use-view]'); if (u && viewFile) { setSrc(u.dataset.useView, { path: viewFile, url: raw(viewFile) }); return; }
    const vr = e.target.closest('.vr[data-i]'), vi = vr ? +vr.dataset.i : -1;
    if (e.target.closest('[data-vref-pick]')) { vfile.value = ''; vfile.click(); return; }
    if (e.target.closest('[data-vref-del]')) { vrefDel(vi); return; }
    if (e.target.closest('[data-vref-role]')) { vrefRole(e.target.closest('[data-vref-role]'), vi); return; }
    if (e.target.closest('[data-vref-tag]')) { vrefTag(vi); return; }
    const vt = e.target.closest('.vthumb'); if (vt) { emit('open-file', { path: vt.dataset.vpath }); return; }
    const b = e.target.closest('.acts button'); if (!b) return;
    const p = b.parentElement.dataset.path, r = findRec(p) || { path: p };
    if (b.dataset.act === 'open') emit('open-file', { path: p });
    if (b.dataset.act === 'del') delRec(p);
    if (b.dataset.act === 'edit') { setSrc('edit', { path: p, url: raw(p) }); switchTab('edit'); $('#img-edit-text').focus(); }
    if (b.dataset.act === 'up') { setSrc('up', { path: p, url: raw(p) }); switchTab('up'); }
    if (b.dataset.act === 'vid') { setSrc('vid', { path: p, url: raw(p) }); switchTab('video'); $('#img-vid-text').focus(); }
    if (b.dataset.act === 'vagain') {
      $('#img-vid-text').value = r.prompt || ''; $('#img-vseed').value = r.seed ?? '';
      const vm = r.model === 'h3turbo' ? 'h3' : r.model;          // 11-22 的“H3 加速”= H3 + 加速 LoRA
      if (vm && info.video_models.some(m => m.id === vm && m.ok)) $('#img-vmodel').value = vm;
      lsel.video = r.model === 'h3turbo' ? (info.loras || []).filter(x => x.arch === 'h3' && x.steps).map(x => newItem(x.name))
        : (r.loras || []).map(x => ({ ...newItem(x.name), strength: x.strength ?? 1 }));
      save({ vmodel: $('#img-vmodel').value }); saveLoras();
      fillFrom('video', r);           // 记录里有的时长、步数、shift 填回去（旧记录没有的按默认）
      loraBox();
      setOpt($('#img-vsize'), r.sizekey);
      save({ vprompt: r.prompt || '', vsize: $('#img-vsize').value }); toast(r.refs?.length || r.first_frame ? '已填好，图要重新放' : '已填好');
    }
    if (b.dataset.act === 'again') {
      $('#img-prompt').value = r.prompt || ''; $('#img-seed').value = r.seed ?? '';
      save({ hires: !!r.hires });
      if (r.model) { $('#img-model').value = r.model; modelHint(); } else modelHint();
      lsel.image = (r.loras || []).map(x => ({ ...newItem(x.name), strength: x.strength ?? 1 })); saveLoras(); fillFrom('image', r);
      if (r.sizekey) { setOpt($('#img-size'), r.sizekey); save({ size: $('#img-size').value }); }
      switchTab('t2i'); loraBox(); toast('已填好');
    }
    if (b.dataset.act === 'copy') navigator.clipboard.writeText(r.positive || r.prompt || '').then(() => toast('已复制'), () => toast('复制失败'));
  });
  vfile.onchange = () => { for (const f of vfile.files) fromBlob('vid', f); };
  for (const which of ['edit', 'up', 'vid']) {
    const box = document.querySelector(`.img-src[data-src="${which}"]`);
    box.addEventListener('dragover', e => { e.preventDefault(); box.classList.add('over'); });
    box.addEventListener('dragleave', () => box.classList.remove('over'));
    box.addEventListener('drop', e => {
      e.preventDefault(); box.classList.remove('over');
      const p = e.dataTransfer.getData(DRAG);          // 从图库或文件管理器拖来的图
      if (p) { if (IMG.test(p)) setSrc(which, { path: p, url: raw(p) }); else toast('这不是图片'); return; }
      const fs = [...e.dataTransfer.files];
      for (const f of which === 'vid' ? fs : fs.slice(0, 1)) fromBlob(which, f);       // 视频可以一次拖多张
    });
  }
  // 视频缩略图：鼠标移上去静音预览
  $('#img-gallery').addEventListener('pointerover', e => { const v = e.target.closest('.vthumb')?.querySelector('video'); if (v && v.paused) v.play().catch(() => {}); });
  $('#img-gallery').addEventListener('pointerout', e => {
    const t = e.target.closest('.vthumb'); if (!t || t.contains(e.relatedTarget)) return;
    const v = t.querySelector('video'); v.pause(); v.currentTime = 0;
  });
  // 图库里的图可以拖到左边文件管理器的文件夹上（移动），或拖到改图、放大的原图框里
  $('#img-gallery').addEventListener('dragstart', e => {
    const im = e.target.closest('img[data-zoom-src]'); if (!im) return;
    e.dataTransfer.setData(DRAG, im.dataset.zoomSrc); e.dataTransfer.effectAllowed = 'copyMove';
  });
  // 存到哪个文件夹
  $('#img-folder').onchange = async () => {
    if ($('#img-folder').value !== NEW_FOLDER) { save({ [folderKey()]: folder() || '' }); return; }
    const b = BASES[isVideo() ? 'video' : 'image'];
    const name = await promptBox('新建文件夹', { placeholder: '文件夹名字', ok: '新建' });
    if (!name) { folderSelect(); return; }
    try {
      await api('/api/files/mkdir', { method: 'POST', body: { parent: settings.config.sandbox + '\\' + b, name } });
      save({ [folderKey()]: name.trim() }); await reloadInfo(); emit('files-refresh');
    } catch (err) { toast(err.message, 4000); folderSelect(); }
  };
  // 文件管理器里移动、改名、删除之后：图库的路径、改图和放大的原图跟着变
  on('files-moved', ({ src: from, dst }) => {
    const k = from.toLowerCase(), fix = p => p && (p.toLowerCase() === k || p.toLowerCase().startsWith(k + '\\')) ? dst + p.slice(from.length) : p;
    live.forEach(r => { r.path = fix(r.path); });
    for (const w of ['edit', 'up']) if (src[w]?.path && fix(src[w].path) !== src[w].path) { const p = fix(src[w].path); setSrc(w, { path: p, url: raw(p) }); }
    if (vrefs.some(x => x.path && fix(x.path) !== x.path)) { vrefs.forEach(x => { if (x.path) { x.path = fix(x.path); x.url = raw(x.path); } }); renderVrefs(); }
    for (const [key, b] of [['folder', '图片'], ['vfolder', '视频'], ['galDir', '图片'], ['vgalDir', '视频']]) {
      const f = load()[key];
      if (f) { const full = settings.config.sandbox + '\\' + b + '\\' + f, nf = fix(full); if (nf !== full) save({ [key]: nf.replace(new RegExp('^.*?\\\\' + b + '\\\\'), '') }); }
    }
    reloadInfo();
  });
  on('files-trashed', () => reloadInfo());
  on('files-changed', () => reloadInfo());
  document.addEventListener('paste', e => {
    if (!active) return;
    const it = [...(e.clipboardData?.items || [])].find(i => i.type.startsWith('image/'));
    if (!it) return;
    if (tab === 't2i') {
      if (canStyleRef()) { e.preventDefault(); setSrefBlob(it.getAsFile()); srefOpen(true); }
      return;
    }
    e.preventDefault(); fromBlob(tab === 'edit' ? 'edit' : tab === 'video' ? 'vid' : 'up', it.getAsFile());
  });
  on('mod', m => { active = m === 'img'; if (active) reloadInfo(); });
  on('active-file', p => {
    viewFile = p && IMG.test(p) ? p : null;
    for (const w of ['edit', 'up', 'vid']) if (!src[w]) setSrc(w, null);
  });
  if (s.job) follow(s.job);
}
