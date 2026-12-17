// AI 主页 —— 纯静态、无依赖。数据全部运行时从私有仓 review 的 home-data 分支读，页面本身不含任何数据。
// 鉴权：localStorage 键 `zhupi.token`（键名沿用 menxia/src/github.js 的 getToken/setToken）。
// 2026-10-19 门下迁到 menxia-reader.github.io（Q10），本页仍在 charliezong18.github.io，两边不再同源、token 各存各的。
// 呈现：邸报（review #185 批定）。三问顺序：今天什么需要我（头条 + 到期）→ 手头的事到哪了（折务 / 项目）→ 有什么值得读。
'use strict';

const API = 'https://api.github.com';
const TOKEN_KEY = 'zhupi.token';
const DATA_PATH = '/repos/charliezong18/review/contents/home.json?ref=home-data';
const STALE_H = { menxia: 4, dashboard: 4, readings: 4 };   // 3h 心跳 + 30min 采集周期 + 余量
const MENXIA = 'https://menxia-reader.github.io/menxia/';
// 每栏封顶条数（宽屏 1280×800 一屏放下），超出显示「还有 N 条 →」，不做无限滚动
const CAP = { due: 8, proj: 6, lib: 5, links: 3, overdue: 8 };
const TAB_KEY = 'dibao.tab';
const DUE_ICON = { countdown: '📅', backlog: '⏰', calendar: '📅', gmail: '📅' };   // due[] 来源小图标；recur 的统一用 🔁
const FOLDER_GROUPS = [['你拍', '待你拍', 5], ['你读', '待你读', 3], ['agent', '等 agent', 2]];
const DUE_DAYS = 14;        // 到期栏窗口；过期超过 14 天的项目卡 deadline 视为卡片没更新，不上栏
const LEAD_DAYS = 30;       // 头条候选的截止窗口
const OVERDUE_AFTER = 14;   // 过期超过此天数的项目卡 / 折不自动清，统一进「过期待处理」分区（#192 Q6=C）；与 DUE_DAYS 同值但语义独立
// 编辑流：弹窗「保存」= 往 home-data 的 edits.jsonl 追加一行；Mac mini 每 5 分钟落进 vault 卡（collectors/apply_edits.py）
const EDITS_PATH = '/repos/charliezong18/review/contents/edits.jsonl';
// 读物状态行（读完 / 不读了）走同一条路：追加到 home-data 的 readings.jsonl，同 id 后者生效；dibao 拉回后重算
const READINGS_PATH = '/repos/charliezong18/review/contents/readings.jsonl';
// 今日待办勾完成 / 撤销：同一条路追加到 home-data 的 todo-actions.jsonl；Mac mini 的 dibao 每分钟拉回，执行 gog tasks done|undo 后重采
const TODO_ACTIONS_PATH = '/repos/charliezong18/review/contents/todo-actions.jsonl';
const UNDO_MS = 6000;
// 用量 tab：home-data 的 usage.json（collectors/collect_usage.py 每 30 分钟），只有数字和 task id
const USAGE_PATH = '/repos/charliezong18/review/contents/usage.json?ref=home-data';
const USAGE_STALE_H = 2;
const USAGE_SRC = [['worker', 'worker'], ['hermes_cron_heartbeat', '巡检'], ['hermes_cron_other', '其他 cron'], ['hermes_main', '主会话'], ['hermes_local', 'local']];
const WASTE_LABEL = { 'R-CRON-IDLE': '巡检空转（回 [SILENT]）', 'R-RESUME-HEAVY': '重灌上下文只做一点事', 'R-MAXTURNS': '撞回合上限', 'R-DENY': '权限被拒', 'R-REFETCH': '重复抓网页', 'R-REREAD': '重复读大文件' };
let lastUsage = null;
let usageSel = null;   // 选中的日期（点 7 天柱切换）；null = 最新一天
const DEMO = new URLSearchParams(location.search).has('demo');
const TIER = { now: 'now', build: 'build', learn: 'learn', ice: 'ice' };
const STATUS = { active: '推进中', waiting: '等别人', you: '卡在你', ice: '冷冻', done: '完成' };
let lastData = null;
const localReadings = {};   // id → done|dropped：已点过、home.json 还没反映的读物状态；render 时据此隐藏
const localEdits = [];    // 已保存、home.json 还没反映的编辑；重新读取时叠回去，免得乐观更新被旧数据冲掉
const localTodos = {};    // task_id → { ts }：已勾、todos 还没反映的待办；render 时显示为已完成（划线、灰）
const todoQueue = {};     // task_id → Promise：同一任务的写入串行，撤销一定排在勾选之后
const todoWritten = {};   // task_id → 最后一次写成功的 op（complete|undo）；勾选没写成功就没有可撤销的

const $ = (id) => document.getElementById(id);
const getToken = () => { try { return localStorage.getItem(TOKEN_KEY) || ''; } catch { return ''; } };
const setToken = (t) => localStorage.setItem(TOKEN_KEY, t.trim());

// 只用 textContent 建节点，数据里的任何字符串都不会被当 HTML 解析
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'onclick') el.addEventListener('click', v);
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

const safeUrl = (u) => (/^(https?:|obsidian:)/i.test(u || '') ? u : null);

function ago(iso) {
  if (!iso) return '未知';
  const min = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (min < 1) return '刚刚';
  if (min < 60) return `${min} 分钟前`;
  if (min < 48 * 60) return `${Math.round(min / 60)} 小时前`;
  return `${Math.round(min / 1440)} 天前`;
}

const daysUntil = (d) => Math.round((new Date(`${d}T00:00:00`) - new Date(new Date().toDateString())) / 86400000);
const daysSince = (iso) => (iso ? Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 86400000)) : NaN);
const waited = (d) => (!Number.isFinite(d) ? '' : d === 0 ? '今天' : `${d} 天`);
const md = (d) => d.slice(5);   // YYYY-MM-DD → MM-DD

function dueText(d) {
  if (d < 0) return `已过期 ${-d} 天`;
  return ['今天', '明天', '后天'][d] || `${d} 天后`;
}

// 报头日期：二〇二六年十月十三日 · 周二
function cnDate(dt) {
  const D = '〇一二三四五六七八九';
  const n2 = (n) => (n < 10 ? D[n] : `${n >= 20 ? D[Math.floor(n / 10)] : ''}十${n % 10 ? D[n % 10] : ''}`);
  const y = String(dt.getFullYear()).split('').map((c) => D[+c]).join('');
  return `${y}年${n2(dt.getMonth() + 1)}月${n2(dt.getDate())}日 · 周${'日一二三四五六'[dt.getDay()]}`;
}

function setStatus(msg, isErr) { const s = $('status'); s.textContent = msg || ''; s.classList.toggle('err', !!isErr); }

function showAuth(msg) {
  $('grid').hidden = true;
  $('auth').hidden = false;
  $('auth-err').textContent = msg || '';
  $('auth-input').focus();
}

// ?demo=1 本地预览夹具（不读网络、不要 token）；&nodue=1 去掉 due[]，用来截「改前」图
function demoData() {
  const day = (n) => { const d = new Date(); d.setDate(d.getDate() + n); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`; };
  const ok = { updated: new Date().toISOString(), ok: true, consecutive_failures: 0, last_error: '' };
  const due = [
    { id: 'd:countdown-示例家人生日', title: '🎂 示例：家人生日', date: day(6), note: '🔁 年度', source: 'countdown', recur: true },
    { id: 'd:backlog-示例续护照', title: '示例：续护照', date: day(24), note: '窗口 前', source: 'backlog', url: 'obsidian://open?vault=Demo&file=Backlog' },
    { id: 'd:countdown-示例面试', title: '🎯 示例：面试', date: day(-3), note: '', source: 'countdown' },
    { id: 'd:backlog-示例核对行程', title: '⚠️ 示例：核对行程', date: '', note: '遗留核对项', source: 'backlog', url: 'obsidian://open?vault=Demo&file=Backlog' },
  ];
  return {
    schema: 1, generated: new Date().toISOString(),
    sources: { menxia: ok, dashboard: ok, readings: ok, countdown: ok, backlog: ok },
    folders: { total: 3, counts: { 你拍: 1, 你读: 1 }, oldest: { 你拍: [{ n: 190, title: '示例折', url: MENXIA, created: day(-4) }, { n: 150, title: '示例旧折', url: `${MENXIA}?pr=150`, created: day(-60), deadline: day(-25), deadline_note: '截止' }], 你读: [{ n: 191, title: '示例读物', url: MENXIA, created: day(-2) }] } },
    library: [],
    readings: [
      { id: 'link-demo-0001', rid: 'r:demo-0001', title: '示例文章甲', url: 'https://example.com/a', why: '示例用途', added: day(-1), status: 'new', folded: false },
      { id: 'link-demo-0002', rid: 'r:demo-0002', title: '示例文章乙', url: 'https://example.com/b', why: '', added: day(-3), status: 'new', folded: false },
      { id: 'link-demo-0003', rid: 'r:demo-0003', title: '示例文章丙', url: 'https://example.com/c', why: '', added: day(-5), status: 'new', folded: false },
    ],
    projects: [
      { id: 'p:示例项目', title: '示例项目', icon: '🧪', tier: 'now', status: 'you', state: 'you', next: '交材料', obsidian: 'obsidian://open?vault=Demo&file=x', deadline: day(2), deadline_note: '截止', updated: day(-1), progress: 40, sections: {} },
      { id: 'p:示例-过期甲', title: '示例过期甲', icon: '📦', tier: 'build', status: 'waiting', state: 'waiting', next: '等回信', deadline: day(-45), deadline_note: '截止', updated: day(-50), progress: 30, sections: {} },
      { id: 'p:示例-过期乙', title: '示例过期乙', icon: '🧾', tier: 'build', status: 'active', state: 'active', next: '补材料', deadline: day(-30), deadline_note: '截止', updated: day(-33), progress: 60, sections: {} },
      { id: 'p:示例-过期丙', title: '示例过期丙', icon: '🔧', tier: 'now', status: 'you', state: 'you', next: '决定要不要继续', deadline: day(-20), deadline_note: '提交', updated: day(-21), progress: 10, sections: {} },
      { id: 'p:示例-刚过期', title: '示例刚过期（不进分区）', icon: '⏳', tier: 'build', status: 'active', state: 'active', next: '收尾', deadline: day(-5), deadline_note: '截止', updated: day(-6), progress: 80, sections: {} },
    ],
    due: new URLSearchParams(location.search).has('nodue') ? undefined : due,
    // &notodos=1 去掉 todos（旧数据：栏应整块不显示）；&todoserr=1 模拟采集失败（保留上次数据 + 提示）
    todos: new URLSearchParams(location.search).has('notodos') ? undefined : {
      source: 'google-tasks', list: 'My Tasks', synced_at: new Date().toISOString(),
      error: new URLSearchParams(location.search).has('todoserr') ? 'gtasks FAIL: 示例错误' : null,
      today: [{ id: 'demo-t1', title: '示例：交周报', due: day(0) }, { id: 'demo-t2', title: '示例：回邮件', due: day(0) }],
      overdue: [{ id: 'demo-t3', title: '示例：续订会员', due: day(-9) }, { id: 'demo-t4', title: '示例：取快递', due: day(-1) }],
      nodate: [{ id: 'demo-t5', title: '示例：整理照片', due: null }, { id: 'demo-t6', title: '示例：换灯泡', due: null }],
      counts: { today: 2, overdue: 2, nodate: 23 },
    },
  };
}

async function load() {
  if (new URLSearchParams(location.search).has('demo')) {
    $('auth').hidden = true;
    $('grid').hidden = false;
    lastData = demoData();
    render(lastData);
    lastUsage = demoUsage();
    renderUsage(lastUsage);
    return handleDeepLink(lastData);
  }
  const token = getToken();
  if (!token) return showAuth('');
  setStatus('读取中…');
  let res;
  try {
    res = await fetch(API + DATA_PATH, {
      cache: 'no-store',
      headers: { Authorization: `Bearer ${token}`, Accept: 'application/vnd.github.raw+json', 'X-GitHub-Api-Version': '2022-11-28' },
    });
  } catch (e) {
    return setStatus(`网络错误：${e.message}`, true);
  }
  if (res.status === 401) return showAuth('token 已失效（401），请换一把。门下那边也需要同步换。');
  if (res.status === 404) return showAuth('读不到 review 仓的 home-data（404）：这把 token 可能没授权 review 仓的 Contents: Read。');
  if (!res.ok) return setStatus(`GitHub ${res.status}：${res.statusText}${res.status === 403 ? '（可能限流，稍后再试）' : ''}`, true);
  let data;
  try { data = await res.json(); } catch { return setStatus('home.json 不是合法 JSON', true); }
  $('auth').hidden = true;
  $('grid').hidden = false;
  overlayEdits(data);
  lastData = data;
  render(data);
  setStatus('');
  handleDeepLink(data);
  loadUsage(token);
}

// usage.json 独立读：失败只影响用量 tab，不打扰主页
async function loadUsage(token) {
  try {
    const res = await fetch(API + USAGE_PATH, {
      cache: 'no-store',
      headers: { Authorization: `Bearer ${token}`, Accept: 'application/vnd.github.raw+json', 'X-GitHub-Api-Version': '2022-11-28' },
    });
    if (res.status === 404) { lastUsage = null; return renderUsage(null, '还没有用量数据：Mac mini 的 dibao 跑过 collect_usage 后出现。'); }
    if (!res.ok) return renderUsage(lastUsage, `读 usage.json 失败：GitHub ${res.status}`);
    lastUsage = await res.json();
    renderUsage(lastUsage);
  } catch (e) {
    renderUsage(lastUsage, `读 usage.json 失败：${e.message}`);
  }
}

const usd = (x) => `$${(+x || 0).toFixed((+x || 0) >= 100 ? 0 : (+x || 0) >= 10 ? 1 : 2)}`;
const tokM = (x) => `${(+x || 0).toFixed(1)}M`;
const hermesCost = (d) => USAGE_SRC.filter(([k]) => k !== 'worker').reduce((s, [k]) => s + (+((d.by_source || {})[k] || {}).cost_usd || 0), 0);

// 用量 tab 渲染：全部 textContent / CSSOM，不拼 HTML
function renderUsage(u, err) {
  const emptyEl = $('u-empty');
  const body = $('u-body');
  const days = (u && Array.isArray(u.days)) ? u.days.filter((d) => d && typeof d.date === 'string') : [];
  emptyEl.hidden = !err && days.length > 0;
  emptyEl.textContent = err || (days.length ? '' : '用量数据为空。');
  body.hidden = !days.length;
  const fresh = $('u-fresh');
  if (!days.length) { fresh.textContent = ''; return; }
  const hours = u.generated ? (Date.now() - new Date(u.generated)) / 3600000 : Infinity;
  fresh.textContent = `数据更新于 ${u.generated ? ago(u.generated) : '未知'}${hours > USAGE_STALE_H ? ' ⚠' : ''}`;
  fresh.title = `usage.json generated ${u.generated || '未知'}`;
  fresh.classList.toggle('stale', hours > USAGE_STALE_H);
  const d = days.find((x) => x.date === usageSel) || days[0];
  const isLatest = d === days[0];
  const tot = d.total || {};
  const worker = +((d.by_source || {}).worker || {}).cost_usd || 0;
  // schema 2：credits 额度卡 + 本月回本；schema 1（没有 credits 数组）仍按旧 quota 一行显示
  const q = u.quota || {};
  const quota = Number.isFinite(+q.seven_day_pct) && q.seven_day_pct != null
    ? `周额度 7d：${Math.round(+q.seven_day_pct)}%${q.resets_at ? `（重置 ${String(q.resets_at).slice(5, 16).replace('T', ' ')}）` : ''}`
    : '额度待标定';
  const quotaEls = Array.isArray(u.credits)
    ? [h('div', { class: 'u-credits' }, ...u.credits.filter((c) => c && typeof c === 'object').map(creditRow)), payoffRow(u.payoff)]
    : [h('p', { class: `u-quota${quota === '额度待标定' ? ' muted' : ''}` }, quota)];
  $('u-today').replaceChildren(
    h('div', { class: 'kicker' }, `${isLatest ? '今日' : md(d.date)} · 订阅等价（API 价目估算）`),
    h('div', { class: 'u-big' }, h('b', {}, usd(tot.cost_usd)), h('span', {}, ` / ${tokM(tot.tokens_m)} token`)),
    h('p', { class: 'u-split' }, `Hermes ${usd(hermesCost(d))} · worker ${usd(worker)} · ${tot.runs || 0} 个任务 · ${tot.sessions || 0} 个 cron/local 会话`),
    ...quotaEls,
    u.week ? h('p', { class: 'u-split muted' }, `本周 ${u.week.iso || ''} ${usd(u.week.cost_usd)}${u.week.vs_last_week_pct != null ? `（比上周同期 ${u.week.vs_last_week_pct > 0 ? '+' : ''}${u.week.vs_last_week_pct}%）` : ''}${+u.week.fable_cost_usd ? ` · Fable ${usd(u.week.fable_cost_usd)}` : ''}`) : null);

  // 近 7 天堆叠柱（旧→新，左→右）：高度按 7 天最大值归一，段高用 CSSOM 赋值（CSP style-src 'self'）
  const week = days.slice(0, 7).reverse();
  const max = Math.max(0.01, ...week.map((x) => +(x.total || {}).cost_usd || 0));
  $('u-bars').replaceChildren(...week.map((x) => {
    const stack = h('div', { class: 'u-stack' });
    for (const [k] of USAGE_SRC) {
      const c = +((x.by_source || {})[k] || {}).cost_usd || 0;
      if (c <= 0) continue;
      const seg = h('i', { class: `u-s-${k}` });
      seg.style.height = `${(c / max) * 100}%`;
      stack.append(seg);
    }
    return h('button', { type: 'button', role: 'listitem', class: `u-col${x === d ? ' sel' : ''}`, 'aria-label': `${x.date} ${usd((x.total || {}).cost_usd)}`,
      onclick: () => { usageSel = x.date; renderUsage(lastUsage); } },
    h('span', { class: 'u-v' }, usd((x.total || {}).cost_usd)), stack, h('span', { class: 'u-d' }, md(x.date)));
  }));
  $('u-legend').replaceChildren(...USAGE_SRC.map(([k, l]) => h('span', {}, h('i', { class: `u-s-${k}`, 'aria-hidden': 'true' }), l)));

  // 模型占比
  const models = Object.entries(d.by_model || {}).filter(([, v]) => v && +v.cost_usd > 0);
  const mt = models.reduce((s, [, v]) => s + +v.cost_usd, 0) || 1;
  $('u-day-m').textContent = md(d.date);
  $('u-models').replaceChildren(...(models.length ? models.map(([m, v]) => {
    const fill = h('i', {});
    fill.style.width = `${(+v.cost_usd / mt) * 100}%`;
    return h('div', { class: 'u-model' },
      h('div', { class: 'n' }, h('span', {}, m), h('span', { class: 'v' }, `${usd(v.cost_usd)} · ${Math.round((+v.cost_usd / mt) * 100)}% · ${tokM(v.tokens_m)}`)),
      h('div', { class: 'bar', 'aria-hidden': 'true' }, fill));
  }) : [empty('这天没有用量。')]));

  // Top 10（worker 任务）：task_id 可点复制，粘给 Hermes 问「这个为什么贵」
  $('u-day-t').textContent = md(d.date);
  const top = Array.isArray(d.top_tasks) ? d.top_tasks.slice(0, 10) : [];
  $('u-top').replaceChildren(...(top.length ? top.map((t) => h('div', { class: 'row wide u-task' },
    idBtn(String(t.task_id || ''), 'k'),
    h('span', { class: 't' }, [t.model, `${t.turns ?? 0} 回合`, t.denials ? `拒 ${t.denials}` : '', t.subtype && t.subtype !== 'success' ? t.subtype : ''].filter(Boolean).join(' · ')),
    h('span', { class: 'v' }, usd(t.cost_usd)))) : [empty('这天没有 worker 任务。')]));

  // 浪费信号
  const waste = Array.isArray(d.waste) ? d.waste : [];
  $('u-waste').replaceChildren(...(waste.length ? waste.map((w) => h('div', { class: 'row wide' },
    h('span', { class: 'k' }, String(w.rule || '')),
    h('span', { class: 't' }, `${WASTE_LABEL[w.rule] || ''} · ${w.count ?? 0} 次${Array.isArray(w.ids) && w.ids.length ? ` · ${w.ids.slice(0, 3).join(', ')}` : ''}`),
    h('span', { class: 'v' }, w.cost_usd != null ? usd(w.cost_usd) : '—'))) : [empty('这天没有命中浪费规则。')]),
  h('p', { class: 'more muted' }, 'R-REFETCH / R-REREAD 的次数 = 同任务内多余的重复次数（网页 ≥2 次、整读文件 ≥3 次），不含金额。'));

  // 失败 / 拒绝
  const f = d.failures || {};
  const ids = Array.isArray(f.ids) ? f.ids : [];
  const kindText = { error_max_turns: '撞回合上限', permission_denials: '权限被拒', exit_nonzero: '非零退出' };
  $('u-fail').replaceChildren(
    h('p', { class: 'u-split' }, `max_turns ${f.error_max_turns || 0} · 拒绝 ${f.permission_denials || 0} 次 · exit≠0 ${f.exit_nonzero || 0}`),
    ...ids.map((x) => h('div', { class: 'row wide' }, idBtn(String(x.task_id || ''), 'k'),
      h('span', { class: 't' }, `${kindText[x.kind] || x.kind || ''}${x.count ? ` ×${x.count}` : ''}${x.code != null ? ` (exit ${x.code})` : ''}`), h('span', { class: 'v' }, ''))));
}

// 额度卡一行：ok 显示百分比 / 余额；读不到（unavailable / error）变灰写原因
const fmtReset = (s) => (s ? `（重置 ${String(s).slice(5, 16).replace('T', ' ')}）` : '');
function creditRow(c) {
  const ok = c.status === 'ok';
  let v;
  if (!ok) v = `读不到${c.note ? `：${c.note}` : ''}`;
  else if (c.kind === 'balance') v = `余额 ${c.currency === 'CNY' ? '¥' : c.currency === 'USD' ? '$' : ''}${(+c.balance || 0).toFixed(2)}${c.currency && c.currency !== 'CNY' && c.currency !== 'USD' ? ` ${c.currency}` : ''}`;
  else v = `${Math.round(+c.used_pct || 0)}%${fmtReset(c.resets_at)}`;
  return h('div', { class: `u-credit${ok ? '' : ' muted'}`, title: c.as_of ? `as_of ${c.as_of}` : '' },
    h('span', { class: 'k' }, String(c.label || c.id || '')), h('span', { class: 'v' }, v));
}

function payoffRow(p) {
  if (!p || typeof p !== 'object') return h('p', { class: 'u-payoff muted' }, '本月回本：暂无数据');
  if (p.status !== 'ok') return h('p', { class: 'u-payoff muted' }, `本月回本：读不到${p.note ? `（${p.note}）` : ''}`);
  return h('p', { class: 'u-payoff', title: p.note || '' },
    `本月回本 ${p.month || ''}：API 等价 ${usd(p.api_equiv_usd)} / 月费 ${usd(p.fee_usd)}${p.ratio != null ? ` = ${(+p.ratio).toFixed(1)}×` : ''}`);
}

// ?demo=1 用量夹具：虚构数字，不读网络
function demoUsage() {
  const day = (n) => { const x = new Date(); x.setDate(x.getDate() - n); return `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, '0')}-${String(x.getDate()).padStart(2, '0')}`; };
  const days = [...Array(30)].map((_, i) => {
    const w = [36, 41, 52, 1, 38, 79, 4][i % 7] * (i < 7 ? 1 : 0.8);
    const hb = 24 + (i % 3);
    const o = 3 + (i % 2);
    const m = i % 4 ? 0 : 6;
    return {
      date: day(i),
      total: { cost_usd: w + hb + o + m, tokens_m: (w + hb + o + m) * 1.2, runs: Math.round(w / 1.5), sessions: 50 },
      by_source: { worker: { cost_usd: w, runs: Math.round(w / 1.5) }, hermes_cron_heartbeat: { cost_usd: hb, sessions: 47 },
        hermes_cron_other: { cost_usd: o, sessions: 3 }, hermes_main: { cost_usd: m, turns: m ? 40 : 0 }, hermes_local: { cost_usd: 0, sessions: 0 } },
      by_model: { 'opus-5-5': { cost_usd: (w + hb + o + m) * 0.8, tokens_m: 70 }, 'fable-5-1': { cost_usd: (w + hb + o + m) * 0.13, tokens_m: 3.5 },
        'sonnet-5-5': { cost_usd: (w + hb + o + m) * 0.06, tokens_m: 6 }, 'haiku-5-5': { cost_usd: 0.2, tokens_m: 0.3 } },
      turns: 900,
      failures: { error_max_turns: 1, permission_denials: 4, exit_nonzero: 0, ids: [{ task_id: 'demo-max-turns', kind: 'error_max_turns' }, { task_id: 'demo-denied', kind: 'permission_denials', count: 4 }] },
      top_tasks: [...Array(10)].map((__, k) => ({ task_id: `demo-task-${k + 1}`, model: k < 3 ? 'fable-5-1' : 'opus-5-5', cost_usd: 6 - k * 0.5, turns: 30 + k, denials: k === 1 ? 4 : 0, template: 'build', subtype: k === 2 ? 'error_max_turns' : 'success' })),
      waste: [{ rule: 'R-CRON-IDLE', count: 43, cost_usd: hb - 2 }, { rule: 'R-RESUME-HEAVY', count: 1, cost_usd: 4.2, ids: ['demo-task-4'] }, { rule: 'R-REFETCH', count: 9, ids: ['demo-task-2'] }, { rule: 'R-REREAD', count: 11, ids: ['demo-task-4'] }, { rule: 'R-DENY', count: 4, cost_usd: 5.5, ids: ['demo-denied'] }],
      billing_api_runs: 0,
    };
  });
  const asOf = new Date().toISOString();
  const reset = new Date(Date.now() + 3 * 86400e3).toISOString();
  return { schema: 2, generated: asOf, quota: { seven_day_pct: 43.2, resets_at: reset, five_hour_pct: null, source: 'oauth', as_of: asOf },
    credits: [
      { id: 'claude', label: 'Claude 订阅 · 周额度', kind: 'weekly_pct', used_pct: 43.2, resets_at: reset, balance: null, currency: null, status: 'ok', note: null, as_of: asOf },
      { id: 'codex', label: 'Codex · 周额度', kind: 'weekly_pct', used_pct: null, resets_at: null, balance: null, currency: null, status: 'unavailable', note: '没找到凭据：Codex auth 文件', as_of: asOf },
      { id: 'deepseek', label: 'DeepSeek · 余额', kind: 'balance', used_pct: null, resets_at: null, balance: 110.5, currency: 'CNY', status: 'ok', note: null, as_of: asOf },
    ],
    payoff: { month: day(0).slice(0, 7), fee_usd: 200, api_equiv_usd: 1830, ratio: 9.15, status: 'ok', note: 'worker $1200.00 · Hermes Claude $500.00 · 本地会话 $130.00', as_of: asOf },
    days, week: { iso: '2026-W48', cost_usd: 420, vs_last_week_pct: -12, fable_cost_usd: 30 } };
}

function srcBadge(data, name) {
  const s = (data.sources || {})[name] || {};
  const hours = s.updated ? (Date.now() - new Date(s.updated)) / 3600000 : Infinity;
  const stale = !s.ok || hours > (STALE_H[name] || 4);
  const title = s.ok ? `数据更新于 ${s.updated || '未知'}` : `数据停在 ${ago(s.updated)}，Mac mini 下一轮会重试（已失败 ${s.consecutive_failures} 次：${s.last_error || ''}）`;
  return { text: s.ok ? ago(s.updated) : `停在 ${ago(s.updated)}`, stale, title };
}

const more = (n, unit, href) => (n > 0 ? h(href ? 'a' : 'p', { class: 'more', href }, `还有 ${n} ${unit}${href ? ' → 门下' : ''}`) : null);
const empty = (b, rest) => h('p', { class: 'empty' }, h('b', {}, b), rest || null);

// 可复制 ID：点一下进剪贴板，成功短暂变「已复制」。三级：
// 1) 同步 textarea + execCommand('copy')（须在点击手势内同步跑；showModal 的 dialog 会让外部节点 inert，所以 textarea 挂在按钮所在的 dialog 里）
// 2) navigator.clipboard.writeText  3) 都失败才回退 prompt() 让人手动复制
function copyId(btn, id) {
  const done = () => {
    const old = btn.dataset.id;
    btn.textContent = '已复制';
    setTimeout(() => { btn.textContent = old; }, 1200);
  };
  const fallback = () => { window.prompt('复制这个 ID：', id); };
  const legacyCopy = () => {
    const ta = document.createElement('textarea');
    ta.value = id;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0;pointer-events:none';
    (btn.closest('dialog') || document.body).appendChild(ta);
    let ok = false;
    try { ta.focus({ preventScroll: true }); ta.select(); ta.setSelectionRange(0, id.length); ok = document.execCommand('copy'); } catch (_) { ok = false; }
    ta.remove();
    btn.focus({ preventScroll: true });
    return ok;
  };
  if (legacyCopy()) { done(); return; }
  if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(id).then(done, fallback);
  else fallback();
}

function idBtn(id, cls = '') {
  if (!id) return null;
  return h('button', { type: 'button', class: `cid ${cls}`.trim(), 'data-id': id, title: '点击复制 ID', 'aria-label': `复制 ID ${id}`,
    onclick: (e) => { e.stopPropagation(); copyId(e.currentTarget, id); } }, id);
}

// 单行：编号 · 标题 · 天数（样稿 C 的密度）。opts.id = 可复制 ID，占编号列（折 = #PR号，读物 = r:…）
function row(k, title, href, v, opts = {}) {
  const ext = /^https?:/i.test(href || '') && !href.startsWith(MENXIA);
  return h('div', { class: `row${opts.old ? ' old' : ''}${opts.wide ? ' wide' : ''}` },
    opts.id ? idBtn(opts.id, 'k') : h('span', { class: 'k' }, k),
    h('a', { class: 't', href: safeUrl(href), 'aria-label': `${opts.label || title}${ext ? '（新窗口打开）' : ''}`,
      target: ext ? '_blank' : null, rel: ext ? 'noopener noreferrer' : null }, title),
    h('span', { class: 'v', 'aria-hidden': 'true' }, v),
    opts.actions || null);
}

// 读物行的「读完 / 不读了」：乐观隐藏，账本追加失败则回滚并在行内提示
function readingActions(r) {
  const label = r.title || r.url || r.id;
  const err = h('span', { class: 'rerr', role: 'alert' });
  const btn = (text, status) => h('button', { type: 'button', class: 'mini', 'aria-label': `${text}：${label}`, onclick: (e) => markReading(r, status, e.currentTarget.closest('.row'), err) }, text);
  return h('span', { class: 'acts' }, err, btn('读完', 'done'), btn('不读了', 'dropped'));
}

async function markReading(r, status, rowEl, err) {
  err.textContent = '';
  localReadings[r.id] = status;
  rowEl.hidden = true;
  if (DEMO) { if (lastData) render(lastData); return; }
  const rec = { id: r.id, status, ts: new Date().toISOString().replace(/\.\d+Z$/, 'Z'), from: 'web' };
  try {
    if (!getToken()) throw new Error('这台设备没有 token。');
    await appendLine(READINGS_PATH, JSON.stringify(rec), `readings: ${r.id} ${status}`);
  } catch (e) {
    delete localReadings[r.id];
    rowEl.hidden = false;
    err.textContent = e.message;
    return;
  }
  if (lastData) render(lastData);
}

// 头条规则（#185 第 3 条）：需要你做判断、且有硬截止 → 截止最近的一件。
// 候选 = 折务 wait=你拍 且带 deadline 的折 + 卡在你（state=you）且带 deadline 的项目卡。付账等「动作」不进头条。
function pickLead(data, live) {
  const folders = ((data.folders || {}).oldest || {})['你拍'] || [];
  return [
    ...folders.filter((f) => f.deadline).map((f) => ({ days: daysUntil(f.deadline), deadline: f.deadline, note: f.deadline_note || '截止',
      title: `#${f.n} ${f.title}`, href: f.url, act: `去门下拍 #${f.n} →`, dek: `${f.kind || '折'} · 已挂 ${waited(daysSince(f.created))}` })),
    ...live.filter((p) => p.state === 'you' && p.deadline).map((p) => ({ days: daysUntil(p.deadline), deadline: p.deadline, note: p.deadline_note || '截止',
      title: `${p.icon || ''} ${p.title}`.trim(), href: p.obsidian, act: '在 Obsidian 打开 →', dek: p.next ? `下一步：${p.next}` : (p.summary || '') })),
  ].filter((c) => Number.isFinite(c.days) && c.days >= -DUE_DAYS && c.days <= LEAD_DAYS).sort((a, b) => a.days - b.days)[0] || null;
}

// 过期待处理（#192 Q6=C）：deadline 早于今天超过 OVERDUE_AFTER 天的项目卡 + 折，原样保留日期，过期最久在前
function pickOverdue(data, live) {
  const folders = Object.values((data.folders || {}).oldest || {}).flat();
  return [
    ...live.filter((p) => p.deadline).map((p) => ({ kind: 'project', id: p.id, title: `${p.icon || ''} ${p.title}`.trim(), deadline: p.deadline,
      days: daysUntil(p.deadline), note: p.deadline_note || '', href: null, p })),
    ...folders.filter((f) => f.deadline).map((f) => ({ kind: 'folder', id: `#${f.n}`, title: `#${f.n} ${f.title}`, deadline: f.deadline,
      days: daysUntil(f.deadline), note: f.deadline_note || '', href: f.url })),
  ].filter((x) => Number.isFinite(x.days) && x.days < -OVERDUE_AFTER).sort((a, b) => a.days - b.days);
}

function renderLead(data, live, counts) {
  const oldest = (data.folders || {}).oldest || {};
  const lead = pickLead(data, live);
  const nYou = counts['你拍'] || 0;
  const kids = [];
  if (lead) {
    const remain = lead.days < 0 ? `已过期 ${-lead.days} 天` : lead.days === 0 ? '今天截止' : `还剩 ${lead.days} 天`;
    kids.push(h('div', { class: 'kicker hot' }, `头条 · 卡在你 · ${remain}`),
      h('h2', {}, h('a', { href: safeUrl(lead.href) }, `${lead.title}：${lead.note} ${md(lead.deadline)}，${remain}`)),
      lead.dek ? h('p', { class: 'dek' }, lead.dek) : null,
      safeUrl(lead.href) ? h('a', { class: 'act', href: safeUrl(lead.href) }, lead.act) : null);
  } else {
    kids.push(h('div', { class: 'kicker' }, '头条'),
      h('h2', {}, '今天没有硬截止'),
      h('p', { class: 'dek' }, nYou
        ? `门下有 ${nYou} 折等你拍，没有一件带硬截止；按等得最久的先拍。`
        : '门下没有等你拍的折。'),
      h('a', { class: 'act', href: MENXIA }, nYou ? `去门下拍 ${nYou} 折 →` : '去门下 →'));
  }
  // 次条：等你拍 / 等你读 各最旧一折（头条已占的那折不重复）
  const second = [['你拍', '等你拍 · 最旧'], ['你读', '等你读 · 最旧']].map(([k, label]) => {
    const f = (oldest[k] || [])[0];
    if (!f || (lead && lead.href === f.url)) return null;
    const d = daysSince(f.created);
    return h('div', {},
      h('div', { class: `kicker${d > 3 ? ' soon' : ''}` }, label),
      h('h3', {}, h('a', { href: safeUrl(f.url), 'aria-label': `#${f.n} ${f.title}，已挂 ${waited(d)}` }, `#${f.n} ${f.title}`)),
      h('p', {}, `${f.kind || '折'} · 已挂 ${waited(d)}`));
  }).filter(Boolean);
  if (second.length) kids.push(h('div', { class: 'second' }, second));
  $('lead').replaceChildren(...kids);
}

function render(data) {
  $('today-date').textContent = cnDate(new Date());
  $('gen-age').textContent = `生成于 ${ago(data.generated)}`;
  $('fresh').textContent = [['menxia', '折务'], ['dashboard', '项目'], ['readings', '链接']]
    .map(([k, l]) => `${l} ${srcBadge(data, k).text}`).join(' · ');

  document.querySelectorAll('.src').forEach((el) => {
    const b = srcBadge(data, el.dataset.src);
    el.textContent = b.text;
    el.title = b.title;
    el.setAttribute('aria-label', b.title);
    el.classList.toggle('stale', b.stale);
  });

  const counts = (data.folders || {}).counts || {};
  const oldest = (data.folders || {}).oldest || {};
  const projects = data.projects || [];
  const live = projects.filter((p) => p.status !== 'done' && p.status !== 'ice' && p.tier !== 'ice');
  // 到期栏 = 项目卡 deadline（14 天窗口）+ home.json 的 due[]（build_home 已按 [-14, +60] 过滤；无日期的排最后）
  const projDue = live.filter((p) => p.deadline)
    .map((p) => ({ ...p, date: p.deadline, days: daysUntil(p.deadline), note: p.deadline_note, proj: true }))
    .filter((p) => Number.isFinite(p.days) && p.days >= -DUE_DAYS && p.days <= DUE_DAYS);
  const listed = (data.due || []).filter((x) => x && typeof x.id === 'string' && x.id.startsWith('d:'))
    .map((x) => ({ ...x, days: /^\d{4}-\d{2}-\d{2}$/.test(x.date || '') ? daysUntil(x.date) : NaN }));
  const rankDays = (x) => (Number.isFinite(x.days) ? x.days : Infinity);
  const due = [...projDue, ...listed].sort((a, b) => (rankDays(a) === rankDays(b) ? 0 : rankDays(a) < rankDays(b) ? -1 : 1));   // 稳定排序：同日项目在前
  const dueNear = due.filter((x) => Number.isFinite(x.days) && x.days >= -DUE_DAYS && x.days <= DUE_DAYS);
  const lib = data.library || [];
  const links = (data.readings || []).filter((r) => !r.folded && !localReadings[r.id]);   // 刚点过读完/不读了的，home.json 还没反映时先藏着
  const newLinks = links.filter((r) => r.status === 'new');

  // 计数条（≤5 个）：点数字直达对应 tab
  const countBtn = (label, n, tab, cls) => h('button', { type: 'button', class: `count ${cls || ''}`, onclick: () => setTab(tab), 'aria-label': `${label} ${n}` }, h('b', {}, n), label);
  const overdue = dueNear.some((p) => p.days < 0);
  const overdueItems = pickOverdue(data, live);
  $('counts').replaceChildren(
    countBtn('待你拍', counts['你拍'] || 0, 'folders', counts['你拍'] ? 'hot' : ''),
    countBtn('待你读', counts['你读'] || 0, 'folders'),
    countBtn(`${DUE_DAYS} 天内到期`, dueNear.length, 'today', overdue ? 'hot' : dueNear.some((p) => p.days <= 3) ? 'soon' : ''),
    countBtn('过期待处理', overdueItems.length, 'today', overdueItems.length ? 'hot' : ''),
    countBtn('新读物', newLinks.length, 'reading'),
  );

  // Q1 头条 + 到期栏
  renderLead(data, live, counts);
  $('due').replaceChildren(...(due.length ? due.slice(0, CAP.due).map((p) => {
    const dated = Number.isFinite(p.days);
    const title = p.proj ? `${p.icon || ''} ${p.title}`.trim() : p.title;
    const href = p.proj ? null : safeUrl(p.url);
    return h('li', { class: dated && p.days < 0 ? 'over' : dated && p.days <= 3 ? 'soon' : '', 'data-id': p.id },
      h('span', { class: 'd' }, dated ? md(p.date) : '待定'),
      h('span', { class: 't' }, p.proj ? null : h('span', { class: 'si', 'aria-hidden': 'true' }, p.recur ? null : `${DUE_ICON[p.source] || '📅'} `),
        href ? h('a', { href }, title) : title, h('span', { class: 'm' }, [dated ? dueText(p.days) : '', p.note].filter(Boolean).join(' · '))));
  })
    : [h('li', { class: 'empty' }, `${DUE_DAYS} 天内没有到期的事。`)]),
  ...(due.length > CAP.due ? [h('li', { class: 'empty' }, `还有 ${due.length - CAP.due} 件 · 见 Obsidian Dashboard / Backlog`)] : []));

  // 过期待处理：不自动清，卡片与日期原样保留
  $('overdue-n').textContent = String(overdueItems.length);
  $('overdue').replaceChildren(...(overdueItems.length ? overdueItems.slice(0, CAP.overdue).map((x) => {
    const href = x.kind === 'folder' ? safeUrl(x.href) : null;
    const title = x.kind === 'project'
      ? h('button', { type: 'button', class: 'lnk', onclick: () => openProject(x.p), 'aria-label': `${x.title}，已过期 ${-x.days} 天，打开详情` }, x.title)
      : (href ? h('a', { href }, x.title) : x.title);
    return h('li', { class: 'over', 'data-id': x.id },
      h('span', { class: 'd' }, md(x.deadline)),
      h('span', { class: 't' }, title, h('span', { class: 'm' }, [`已过 ${-x.days} 天`, x.note].filter(Boolean).join(' · '))));
  })
    : [h('li', { class: 'empty' }, '没有过期待处理的事。')]),
  ...(overdueItems.length > CAP.overdue ? [h('li', { class: 'empty' }, `还有 ${overdueItems.length - CAP.overdue} 件 · 见 Obsidian Dashboard`)] : []));

  renderTodos(data);

  // Q2 折务：待你拍 / 待你读 / 等 agent，等得久的在前，单行
  $('folder-sum').textContent = `共 ${(data.folders || {}).total ?? 0} 折`;
  const fkids = [];
  for (const [k, label, cap] of FOLDER_GROUPS) {
    const n = counts[k] || 0;
    if (!n && k !== '你拍') continue;
    fkids.push(h('h3', { class: 'sub' }, `${label} ${n}`));
    if (!n) { fkids.push(empty('门下没有等你拍的折。')); continue; }
    const list = (oldest[k] || []).slice(0, cap);
    for (const f of list) {
      const d = daysSince(f.created);
      fkids.push(row(`#${f.n}`, f.title, f.url, waited(d), { id: `#${f.n}`, old: k !== 'agent' && d > 3, label: `#${f.n} ${f.title}，${label}，已等 ${waited(d)}` }));
    }
    fkids.push(more(n - list.length, '折', MENXIA));
  }
  $('folders').replaceChildren(...fkids.filter(Boolean));

  // Q2 项目：now / build，卡在你优先，封顶
  const rank = { you: 0, waiting: 1, active: 2, ice: 3, done: 4 };
  const active = live.filter((p) => ['now', 'build'].includes(p.tier))
    .sort((a, b) => ((rank[a.state] ?? 9) - (rank[b.state] ?? 9)) || (a.tier === b.tier ? 0 : a.tier === 'now' ? -1 : 1));
  const shown = active.slice(0, CAP.proj);
  $('proj-sum').textContent = `${projects.length} 张卡 · now/build ${active.length}`;
  $('projects').replaceChildren(...shown.map((p) => {
    const pct = Number.isFinite(+p.progress) && p.progress != null ? Math.max(0, Math.min(100, +p.progress)) : null;
    const fill = h('i', {});
    fill.style.width = `${pct ?? 0}%`;   // CSSOM 赋值，不走 style 属性（CSP style-src 'self'）
    const dust = p.dusty ? daysSince(p.updated) : NaN;
    return h('div', { class: `proj${p.dusty ? ' dust' : ''}` },
      h('div', { class: 'n' },
        h('button', { type: 'button', onclick: () => openProject(p), 'aria-label': `${p.title}，进度 ${pct ?? '未知'}%${pendMark(p) ? `，${pendMark(p)}` : ''}，打开详情` }, `${p.icon || ''} ${p.title}`.trim()),
        h('span', {}, pendMark(p) ? h('span', { class: 'pend', title: pendMark(p), 'aria-hidden': 'true' }, '● ') : null, p.state === 'you' ? h('span', { class: 'you' }, '卡在你 ') : null, pct == null ? '—' : `${pct}%`)),
      h('div', { class: 'bar', 'aria-hidden': 'true' }, fill),
      h('div', { class: 'nx' }, h('em', {}, p.dusty ? `蒙尘${Number.isFinite(dust) ? ` ${dust} 天` : ''}` : 'next'), p.next || '—'));
  }),
  ...(active.length ? [] : [empty('没有进行中的项目卡。')]),
  ...(projects.length > shown.length ? [h('p', { class: 'more' }, `还有 ${projects.length - shown.length} 张（learn / ice / done 或超出封顶）→ Obsidian Dashboard`)] : []));

  // Q3 读物：永不催——不进朱色、不显示逾期
  $('read-sum').textContent = `弘文馆 ${lib.length} · 新链接 ${newLinks.length}`;
  $('lib-count').textContent = String(lib.length);
  $('library').replaceChildren(...(lib.length
    ? lib.slice(0, CAP.lib).map((f) => row(`#${f.n}`, f.title, f.url, waited(daysSince(f.created)), { id: `#${f.n}`, label: `弘文馆 #${f.n} ${f.title}` }))
    : [empty('弘文馆空着', '门下 kind:读物 的折会出现在这里。')]),
  ...[more(lib.length - CAP.lib, '篇', MENXIA)].filter(Boolean));
  $('links-count').textContent = `新 ${newLinks.length}`;
  $('links').replaceChildren(...(links.length
    ? links.slice(0, CAP.links).map((r) => row('link', `${r.title || r.url}${r.why ? ` —「${r.why}」` : ''}`, r.url, r.added ? md(r.added) : '', { id: r.rid, wide: !!r.rid, label: r.title || r.url, actions: r.id ? readingActions(r) : null }))
    : [empty('还没丢过链接', '在任何 App 分享给 Telegram 里的 Hermes，会出现在这里。')]),
  ...[more(links.length - CAP.links, '条')].filter(Boolean));
}

// 今日待办（Google Tasks，home.json 的 todos）：今天到期 / 已过期 / 无截止日（默认折叠）。
// 没有 todos 键（旧数据）→ 整块隐藏；error 非空 → 显示上次成功的数据 + 一行提示；某段缺失按空处理。
// 每行前一个勾选框：勾 = 完成、取消勾 / 点「撤销」= 撤销（todoToggle）；只此两种操作，不建、不删、不改标题。
function renderTodos(data) {
  const t = data.todos;
  const wrap = $('todos-wrap');
  if (!wrap) return;
  if (!t || typeof t !== 'object') { wrap.hidden = true; return; }
  wrap.hidden = false;
  const list = (k) => (Array.isArray(t[k]) ? t[k].filter((x) => x && typeof x.title === 'string') : []);
  // 本地已勾的：todos 里已经没有了（Mac mini 处理完重采）或采集已比勾选晚 5 分钟以上 → 以数据为准，丢掉本地标记
  const ids = new Set(['today', 'overdue', 'nodate'].flatMap((k) => list(k).map((x) => x.id)));
  const synced = new Date(t.synced_at || 0).getTime();
  for (const [id, v] of Object.entries(localTodos)) if (!ids.has(id) || synced - new Date(v.ts).getTime() > 300000) delete localTodos[id];
  const counts = t.counts || {};
  const n = (k) => (Number.isFinite(+counts[k]) && counts[k] != null ? +counts[k] : list(k).length);
  const src = $('todos-src');
  const syncedAgo = t.synced_at ? ago(t.synced_at) : '未同步';
  src.textContent = t.error ? `停在 ${syncedAgo}` : syncedAgo;
  src.title = t.error ? `Google Tasks 同步失败，显示的是上次成功的数据（${t.error}）` : `Google Tasks 同步于 ${t.synced_at || '未知'}`;
  src.setAttribute('aria-label', src.title);
  src.classList.toggle('stale', !!t.error || !t.synced_at);
  const err = $('todos-err');
  err.hidden = !t.error;
  err.textContent = t.error ? `⚠ 同步失败，显示上次的数据：${t.error}` : '';
  const fill = (k, emptyText, cls) => {
    const items = list(k);
    $(`todos-${k}-n`).textContent = String(n(k));
    $(`todos-${k}`).replaceChildren(...(items.length ? items.map((x) => {
      const dated = /^\d{4}-\d{2}-\d{2}$/.test(x.due || '');
      const days = dated ? daysUntil(x.due) : NaN;
      const done = !!(x.id && localTodos[x.id]);
      const ck = x.id ? h('input', { type: 'checkbox', class: 'tck', checked: done ? '' : null,
        'aria-label': `${done ? '撤销完成' : '勾完成'}：${x.title}`, onclick: (e) => todoToggle(x, e.currentTarget.checked) }) : null;
      return h('li', { class: `${cls}${ck ? ' ck' : ''}${done ? ' done' : ''}`.trim() || null, 'data-id': x.id || null },
        ck,
        h('span', { class: 'd' }, dated ? md(x.due) : '—'),
        h('span', { class: 't' }, x.title, k === 'overdue' && Number.isFinite(days) && days < 0 ? h('span', { class: 'm' }, `已过 ${-days} 天`) : null));
    }) : [h('li', { class: 'empty' }, emptyText)]),
    ...(n(k) > items.length ? [h('li', { class: 'empty' }, `还有 ${n(k) - items.length} 件 · 见 Google Tasks`)] : []));
  };
  fill('today', '今天没有到期的待办。', 'soon');
  fill('overdue', '没有过期的待办。', 'over');
  fill('nodate', '没有无截止日的待办。', '');
}

// 勾选 / 撤销一条待办：先乐观改显示，再追加 todo-actions.jsonl 一行；写失败回滚并提示。
// 文案不说「已同步」——要等 Mac mini 的 dibao 执行（≤1–2 分钟），之后下次刷新 todos 里自然消失。
async function todoToggle(x, checked) {
  const op = checked ? 'complete' : 'undo';
  const ts = new Date().toISOString().replace(/\.\d+Z$/, 'Z');
  if (checked) localTodos[x.id] = { ts }; else delete localTodos[x.id];
  if (lastData) renderTodos(lastData);
  if (checked) showUndo(x); else hideUndo();
  try {
    const wrote = await queueTodo(x, op, ts);
    if (wrote) setStatus(DEMO ? `演示模式：已${checked ? '勾' : '撤销'}，不写入。` : `已${checked ? '勾' : '撤销'}，稍后同步到 Google Tasks。`);
  } catch (e) {
    if (checked) delete localTodos[x.id]; else localTodos[x.id] = { ts };
    if (lastData) renderTodos(lastData);
    hideUndo();
    setStatus(`「${x.title}」没${checked ? '勾' : '撤销'}成：${e.message}`, true);
  }
}

function queueTodo(x, op, ts) {
  const run = async () => {
    if (op === 'undo' && todoWritten[x.id] !== 'complete') return false;   // 勾选没写进去 → 没有可撤销的
    const rec = { id: crypto.randomUUID(), ts, task_id: x.id, op, title: String(x.title || '').slice(0, 200), from: 'web', state: 'pending' };
    if (!DEMO) {                                                            // 演示模式（虚构数据）绝不写真实仓
      if (!getToken()) throw new Error('这台设备没有 token。');
      await appendLine(TODO_ACTIONS_PATH, JSON.stringify(rec), `todos: ${op} ${rec.id}`);
    }
    todoWritten[x.id] = op;
    return true;
  };
  const p = (todoQueue[x.id] || Promise.resolve()).catch(() => {}).then(run);
  todoQueue[x.id] = p;
  return p;
}

let undoTimer = null;
function showUndo(x) {
  let t = $('todo-toast');
  if (!t) { t = h('div', { id: 'todo-toast', class: 'toast', role: 'status', 'aria-live': 'polite' }); document.body.append(t); }
  t.replaceChildren(h('span', {}, `已勾「${x.title}」，稍后同步到 Google Tasks`),
    h('button', { type: 'button', class: 'mini', onclick: () => todoToggle(x, false) }, '撤销'));
  t.hidden = false;
  clearTimeout(undoTimer);
  undoTimer = setTimeout(hideUndo, UNDO_MS);
}
function hideUndo() {
  clearTimeout(undoTimer);
  const t = $('todo-toast');
  if (t) t.hidden = true;
}

// 行内 markdown 最小渲染：**粗体** `code` [[wikilink]]→文本 裸 URL→链接。直接建 DOM 节点（textContent），天然不经 HTML 解析
function mdInline(s) {
  const out = []; let i = 0;
  for (const m of String(s || '').matchAll(/\*\*(.+?)\*\*|`([^`]+)`|\[\[([^\]]+)\]\]|(https?:\/\/[^\s<>)\]]+)/g)) {
    out.push(s.slice(i, m.index)); i = m.index + m[0].length;
    out.push(m[1] ? h('strong', {}, m[1]) : m[2] ? h('code', {}, m[2]) : m[3] ? m[3].split('|').pop() : h('a', { href: m[4], target: '_blank', rel: 'noopener noreferrer' }, m[4]));
  }
  out.push(String(s || '').slice(i));
  return out;
}

// 卡行 / 弹窗上的 ● 标记：pending_edits = 还没落进 vault 卡；hermes_edits = 附言等 Hermes 处理（build_home 写入）
const pendMark = (p) => (p.pending_edits ? '编辑待同步' : p.hermes_edits ? '附言待 Hermes 处理' : '');

let curProject = null;

function openProject(p) {
  curProject = p;
  fillProject(p);
  setEditing(false);
  $('pd-msg').hidden = true;
  $('proj-dialog').showModal();
  measureMore();
  setUrlId(p.id);
}

// 地址栏同步当前打开的项目（?id=）；保留其他参数（如 demo=1）
function setUrlId(id) {
  const q = new URLSearchParams(location.search);
  if (id) q.set('id', id); else q.delete('id');
  const s = q.toString();
  history.replaceState(null, '', location.pathname + (s ? `?${s}` : ''));
}

// 深链 ?id=：p:… 开项目弹窗，#n 跳门下，r:… 跳原链接。只在首次数据到达后处理一次
let deepLinkDone = false;
function handleDeepLink(data) {
  if (deepLinkDone) return;
  deepLinkDone = true;
  const id = new URLSearchParams(location.search).get('id');
  if (!id) return;
  if (id.startsWith('p:')) {
    const p = (data.projects || []).find((x) => x.id === id);
    if (p) openProject(p); else setStatus(`深链 ${id} 在当前数据里找不到。`, true);
  } else if (/^#\d+$/.test(id)) {
    location.href = `${MENXIA}?pr=${id.slice(1)}`;
  } else if (id.startsWith('r:')) {
    const r = (data.readings || []).find((x) => x.rid === id);
    const u = r && safeUrl(r.url);
    if (u) location.href = u; else setStatus(`深链 ${id} 在当前数据里找不到。`, true);
  } else {
    setStatus(`不认识的深链 ${id}。`, true);
  }
}

function measureMore() {
  const el = $('pd-status');
  $('pd-more').hidden = el.scrollHeight <= el.clientHeight + 1;   // 须在 showModal 后量
}

function fillProject(p) {
  const S = p.sections || {};
  $('pd-title').textContent = `${p.icon || ''} ${p.title}`;
  const pid = $('pd-id');
  pid.dataset.id = p.id || '';
  pid.textContent = p.id || '';
  pid.hidden = !p.id;
  $('pd-badges').replaceChildren(...[p.tier && TIER[p.tier], STATUS[p.status] || p.status, pendMark(p) && `● ${pendMark(p)}`].filter(Boolean).map((t) => h('span', { class: `pd-badge${t === '卡在你' ? ' you' : ''}${t.startsWith('●') ? ' pend' : ''}` }, t)));
  $('pd-next').replaceChildren(...(p.next ? [h('span', { class: 'pd-lab' }, '下一步'), ...mdInline(p.next)] : []));
  $('pd-next').hidden = !p.next;
  const dl = p.deadline ? daysUntil(p.deadline) : NaN;
  const meta = [];
  if (p.deadline) meta.push(h('span', { class: Number.isFinite(dl) && dl < 0 ? 'late' : '' }, `截止 ${p.deadline}${p.deadline_note ? ` ${p.deadline_note}` : ''}${Number.isFinite(dl) && dl < 0 ? `（已过 ${-dl} 天）` : ''}`));
  meta.push(`更新于 ${p.updated || '未知'}`);
  if (p.dusty) meta.push(`蒙尘 ${daysSince(p.updated)} 天`);
  $('pd-meta').replaceChildren(...meta.flatMap((m, k) => (k ? [' · ', m] : [m])));
  const ms = S.milestones || [];
  $('pd-ms-wrap').hidden = !ms.length;
  $('pd-ms-h').textContent = `里程碑 ${ms.filter((m) => m.done).length}/${ms.length}`;
  $('pd-ms').replaceChildren(...ms.map((m) => h('li', { class: m.done ? 'done' : '' }, h('span', { class: 'ck', 'aria-hidden': 'true' }, m.done ? '☑' : '☐'), h('span', {}, ...mdInline(m.text)))));
  const bl = S.blockers || [];
  $('pd-bl-wrap').hidden = !bl.length;
  $('pd-bl').replaceChildren(...bl.map((b) => h('li', {}, ...mdInline(b))));
  const st = (S.status_text || p.summary || '').split('\n').filter((l) => l.trim());
  $('pd-st-wrap').hidden = !st.length;
  $('pd-status').replaceChildren(...st.map((l) => h('p', {}, ...mdInline(l.replace(/^\s*[-*+]\s+/, '• ')))));
  $('pd-status').classList.add('clamp');
  $('pd-more').hidden = true;
  $('pd-more').textContent = '展开';
  const lg = (S.log || []).slice(-3).reverse();
  $('pd-log-wrap').hidden = !lg.length;
  $('pd-log').replaceChildren(...lg.map((l) => h('li', {}, ...mdInline(l))));
  const ob = safeUrl(p.obsidian);
  $('pd-obsidian').href = ob || '#';
  $('pd-obsidian').hidden = !ob;
  $('pd-edit-btn').hidden = !p.id;   // 没有 ID 的卡无从定位，不给编辑
}

// ---- 编辑 → 保存 → 触发更新 ----
let editInit = {};   // 打开编辑时表单的初值：collectEdit 只收用户真改过的输入框（H6：非标准 deadline 显示为空，不能当成「清空」）
const readForm = () => ({ next: $('pe-next').value.replace(/\s+/g, ' ').trim(), status: $('pe-status').value, tier: $('pe-tier').value, deadline: $('pe-deadline').value });
function setEditing(on) {
  $('proj-dialog').classList.toggle('editing', on);
  $('pd-edit').hidden = !on;
  if (!on) return;
  const p = curProject;
  const opts = (sel, map, cur) => {
    const keys = Object.keys(map);
    if (cur && !keys.includes(cur)) keys.unshift(cur);   // 卡上有非法旧值也照显，不悄悄改掉
    $(sel).replaceChildren(h('option', { value: '' }, '—'), ...keys.map((k) => h('option', { value: k }, map[k] ? `${k} · ${map[k]}` : k)));
    $(sel).value = cur || '';
  };
  $('pe-next').value = p.next || '';
  opts('pe-status', STATUS, p.status);
  opts('pe-tier', TIER, p.tier);
  $('pe-deadline').value = /^\d{4}-\d{2}-\d{2}$/.test(p.deadline || '') ? p.deadline : '';
  const ms = (p.sections || {}).milestones || [];
  $('pe-ms-wrap').hidden = !ms.length;
  $('pe-ms').replaceChildren(...ms.map((m, i) => {
    const cb = h('input', { type: 'checkbox', 'data-i': String(i) });
    cb.checked = !!m.done;
    return h('label', { class: 'pe-ck' }, cb, h('span', {}, m.text));
  }));
  editInit = readForm();
  $('pe-note').value = '';
  $('pe-err').textContent = '';
  $('pe-save').disabled = false;
  $('pe-next').focus();
}

// 只收改动过的字段 / 里程碑
function collectEdit(p) {
  const fields = {};
  const cur = readForm();
  for (const [k, v] of Object.entries(cur)) if (v !== editInit[k] && v !== (p[k] || '')) fields[k] = v;
  if ('status' in fields && !fields.status) delete fields.status;   // 「—」不算改：status / tier 不支持清空
  if ('tier' in fields && !fields.tier) delete fields.tier;
  const ms = (p.sections || {}).milestones || [];
  const milestones = [...$('pe-ms').querySelectorAll('input[type=checkbox]')]
    .map((cb) => ({ m: ms[+cb.dataset.i], done: cb.checked }))
    .filter((x) => x.m && x.done !== !!x.m.done)
    .map((x) => ({ text: x.m.text, done: x.done }));
  return { fields, milestones, note: $('pe-note').value.trim() };
}

const b64enc = (s) => {
  const bytes = new TextEncoder().encode(s);
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
};
const b64bytes = (s) => Uint8Array.from(atob(s.replace(/\s/g, '')), (c) => c.charCodeAt(0));

// 账本追加契约（docs/LEDGER-APPEND.md，iOS DibaoStore 照此实现）：
// 读到的字节数必须等于 Contents API 报的 size，否则拒绝写入——绝不把「读不全」当成「空文件」去覆盖。
// > 1 MB 时 Contents API 给 encoding:"none"、content:""，改走 git/blobs/<sha>（≤100 MB，仍是 base64）。
const LEDGER_MAX = 25 * 1024 * 1024;   // 超过就拒写、要求轮转（PUT 要整份重传，太大手机上传不动）
async function readLedger(path, headers) {
  const name = path.split('/').pop();
  const g = await fetch(`${API}${path}?ref=home-data`, { cache: 'no-store', headers });
  if (g.status === 404) return { text: '', sha: undefined };   // 文件还不存在：建新文件（PUT 不带 sha）
  if (!g.ok) throw new Error(`读 ${name} 失败：GitHub ${g.status}`);
  const j = await g.json();
  const size = Number(j.size);
  if (j.type !== 'file' || !j.sha || !Number.isInteger(size) || size < 0) throw new Error(`读 ${name} 失败：GitHub 返回的不是文件，拒绝写入`);
  if (size > LEDGER_MAX) throw new Error(`${name} 已有 ${(size / 1048576).toFixed(1)} MB，超过上限，需先轮转，拒绝写入`);
  let b64 = j.content || '';
  if (j.encoding !== 'base64' || (!b64 && size > 0)) {
    const b = await fetch(`${API}${path.split('/contents/')[0]}/git/blobs/${j.sha}`, { cache: 'no-store', headers });
    if (!b.ok) throw new Error(`读 ${name} 全文失败：GitHub ${b.status}，拒绝写入`);
    const bj = await b.json();
    if (bj.encoding !== 'base64' || bj.sha !== j.sha) throw new Error(`读 ${name} 全文失败：blob 编码 ${bj.encoding}，拒绝写入`);
    b64 = bj.content || '';
  }
  const bytes = b64bytes(b64);
  if (bytes.length !== size) throw new Error(`读 ${name} 不完整（${bytes.length}/${size} 字节），拒绝写入`);
  let text;
  try { text = new TextDecoder('utf-8', { fatal: true }).decode(bytes); } catch { throw new Error(`${name} 不是合法 UTF-8，拒绝写入`); }
  return { text, sha: j.sha };
}

// 读全文 + sha → 末尾追加一行 → PUT；别人同时写（409/422 sha 不符）重试 2 次
const appendEdit = (rec) => appendLine(EDITS_PATH, JSON.stringify(rec), `edits: ${rec.id} ${rec.target}`);
async function appendLine(path, line, message) {
  const headers = { Authorization: `Bearer ${getToken()}`, Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28' };
  for (let attempt = 0; attempt < 3; attempt++) {
    let { text, sha } = await readLedger(path, headers);
    if (text && !text.endsWith('\n')) text += '\n';
    const r = await fetch(API + path, {
      method: 'PUT', headers: { ...headers, 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, branch: 'home-data', content: b64enc(text + line + '\n'), ...(sha ? { sha } : {}) }),
    });
    if (r.ok) return;
    if (r.status === 409 || r.status === 422) continue;
    if (r.status === 401) throw new Error('token 已失效（401）');
    if (r.status === 403 || r.status === 404) throw new Error(`这把 token 没有 review 仓的 Contents: Write 权限（${r.status}）。到 GitHub fine-grained token 设置里给 review 仓加上 Contents: Read and write。`);
    throw new Error(`写入失败：GitHub ${r.status}`);
  }
  throw new Error('连续 3 次撞上别人同时写入，请稍后再点保存');
}

// 乐观更新：本地数据先改成保存后的样子，并记一笔 pending，直到 home.json 比这次保存新
function applyLocal(p, e) {
  Object.assign(p, e.fields);
  if ('status' in e.fields) p.state = STATUS[e.fields.status] ? e.fields.status : 'active';
  const ms = (p.sections || {}).milestones || [];
  for (const m of e.milestones) { const t = ms.find((x) => x.text === m.text); if (t) t.done = m.done; }
  if (ms.length) {
    const d = ms.filter((x) => x.done).length;
    p.milestones = { done: d, total: ms.length };
  }
  if (e.fields && Object.keys(e.fields).length + e.milestones.length) p.pending_edits = (p.pending_edits || 0) + 1;
  if (e.note) p.hermes_edits = (p.hermes_edits || 0) + 1;
}

function overlayEdits(data) {
  const gen = new Date(data.generated || 0).getTime();
  for (let i = localEdits.length - 1; i >= 0; i--) if (new Date(localEdits[i].ts).getTime() <= gen - 60000) localEdits.splice(i, 1);
  for (const e of localEdits) {
    const p = (data.projects || []).find((x) => x.id === e.target);
    if (p) applyLocal(p, e);
  }
}

async function saveEdit(ev) {
  ev.preventDefault();
  const p = curProject;
  const { fields, milestones, note } = collectEdit(p);
  if (!Object.keys(fields).length && !milestones.length && !note) { $('pe-err').textContent = '没有改动。'; return; }
  if (!getToken()) { $('pe-err').textContent = '这台设备没有 token。'; return; }
  const now = new Date();
  const rnd = [...crypto.getRandomValues(new Uint8Array(2))].map((b) => b.toString(16).padStart(2, '0')).join('');
  const rec = { id: `e:${now.toISOString().replace(/[-:]|\.\d+/g, '')}-${rnd}`, ts: now.toISOString().replace(/\.\d+Z$/, 'Z'),
    target: p.id, fields, milestones, note, state: 'pending', from: 'web' };
  $('pe-save').disabled = true;
  $('pe-err').textContent = '保存中…';
  try {
    await appendEdit(rec);
  } catch (e) {
    $('pe-err').textContent = e.message;
    $('pe-save').disabled = false;
    return;
  }
  localEdits.push(rec);
  applyLocal(p, rec);
  fillProject(p);
  setEditing(false);
  measureMore();
  const msg = `已保存${Object.keys(fields).length || milestones.length ? '，卡片 ≤5 分钟同步' : ''}${note ? '；给 Hermes 的话 ≤15 分钟处理' : ''}。`;
  $('pd-msg').textContent = msg;
  $('pd-msg').hidden = false;
  setStatus(msg);
  if (lastData) render(lastData);
}

function setTab(tab) {
  document.body.dataset.tab = tab;
  document.querySelectorAll('.tabs [role=tab]').forEach((b) => b.setAttribute('aria-selected', String(b.dataset.tab === tab)));
  try { localStorage.setItem(TAB_KEY, tab); } catch { /* 无痕模式存不了就算了 */ }
}

document.querySelectorAll('.tabs [role=tab]').forEach((b) => b.addEventListener('click', () => setTab(b.dataset.tab)));
$('reload').addEventListener('click', load);
$('pd-id').addEventListener('click', (e) => copyId(e.currentTarget, e.currentTarget.dataset.id));
$('pd-more').addEventListener('click', (e) => {
  const open = $('pd-status').classList.toggle('clamp');
  e.currentTarget.textContent = open ? '展开' : '收起';
});
$('pd-close').addEventListener('click', () => $('proj-dialog').close());
$('pd-edit-btn').addEventListener('click', () => { $('pd-msg').hidden = true; setEditing(true); });
$('pe-cancel').addEventListener('click', () => setEditing(false));
$('pd-edit').addEventListener('submit', saveEdit);
$('proj-dialog').addEventListener('click', (e) => { if (e.target === $('proj-dialog')) $('proj-dialog').close(); });
$('auth-form').addEventListener('submit', (e) => {
  e.preventDefault();
  const v = $('auth-input').value.trim();
  if (!v) return;
  try { setToken(v); } catch { $('auth-err').textContent = '存不进 localStorage（无痕模式？）'; return; }
  $('auth-input').value = '';
  load();
});
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible' && !$('grid').hidden) load(); });

// 手机左右滑切 tab
let x0 = null;
const TABS = ['today', 'folders', 'projects', 'reading', 'usage'];
document.addEventListener('touchstart', (e) => { x0 = e.touches[0].clientX; }, { passive: true });
document.addEventListener('touchend', (e) => {
  if (x0 == null || window.matchMedia('(min-width: 700px)').matches) return;
  const dx = e.changedTouches[0].clientX - x0; x0 = null;
  if (Math.abs(dx) < 60) return;
  const i = TABS.indexOf(document.body.dataset.tab);
  setTab(TABS[Math.max(0, Math.min(TABS.length - 1, i + (dx < 0 ? 1 : -1)))]);
}, { passive: true });

// 弹窗关闭（×、点遮罩、Esc 都会触发 close）→ 清掉地址栏的 ?id=
$('proj-dialog').addEventListener('close', () => setUrlId(null));

// 键盘：1–5 切 tab，r 刷新；输入框聚焦或弹窗打开时不触发
document.addEventListener('keydown', (e) => {
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  const t = e.target;
  if (t && (['INPUT', 'TEXTAREA', 'SELECT'].includes(t.tagName) || t.isContentEditable)) return;
  if ($('proj-dialog').open) return;
  if (/^[1-5]$/.test(e.key)) setTab(TABS[+e.key - 1]);
  else if (e.key === 'r') load();
});

const stored = (() => { try { return localStorage.getItem(TAB_KEY); } catch { return null; } })();
const tabParam = new URLSearchParams(location.search).get('tab');   // ?tab=usage 深链（Telegram 里的看板链接）
setTab(TABS.includes(tabParam) ? tabParam : new URLSearchParams(location.search).has('id') ? 'today' : (TABS.includes(stored) ? stored : 'today'));
load();
