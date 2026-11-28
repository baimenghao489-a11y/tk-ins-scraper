// Scope 前端：无框架，单文件状态机 + fetch。
// 构建号：改了 js/css 就 +1，配合 index.html 的 ?v= 让浏览器不再吃到旧脚本。
const BUILD = "2.8";

// 元素不存在时返回一个「哑元素」：读写属性和绑事件都不报错。
// 以前某个 id 写错就会在顶层抛 TypeError，整份脚本停止执行，
// 结果是面板全空、按钮全失灵，而页面上看不出任何原因。
const GHOST = new Proxy({}, {
  get: (t, k) => {
    if (k === "value" || k === "textContent" || k === "innerHTML" || k === "title") return "";
    if (k === "checked" || k === "disabled" || k === "hidden") return false;
    if (k === "style" || k === "dataset" || k === "classList" || k === "options") return GHOST;
    if (k === "querySelector") return () => null;
    if (k === "querySelectorAll") return () => [];
    if (k === "then") return undefined;          // 别让 await 把 GHOST 当 thenable
    return () => {};
  },
  set: () => true,
});

const $ = (s, r = document) => (r && r.querySelector ? r.querySelector(s) : null) || GHOST;
const $$ = (s, r = document) => (r && r.querySelectorAll ? [...r.querySelectorAll(s)] : []);

// 把脚本错误直接摊在页面上，省得只能靠控制台猜
function reportError(msg) {
  let bar = document.getElementById("js-error");
  if (!bar) {
    bar = document.createElement("div");
    bar.id = "js-error";
    bar.style.cssText = "position:fixed;left:0;right:0;bottom:0;z-index:99999;background:#7a1f1f;"
      + "color:#fff;padding:8px 14px;font:12px/1.5 ui-monospace,Menlo,monospace;white-space:pre-wrap";
    document.body.appendChild(bar);
  }
  bar.textContent = "页面脚本出错（前端 v" + BUILD + "）：" + msg;
}
window.addEventListener("error", e =>
  reportError((e.message || "未知错误") + " @" + String(e.filename || "").split("/").pop() + ":" + (e.lineno || 0)));
window.addEventListener("unhandledrejection", e =>
  reportError(String((e.reason && e.reason.message) || e.reason || "未捕获的 Promise 异常")));

const state = {
  view: "dashboard",
  offset: 0,
  limit: 60,
  total: 0,
  jobId: null,
  es: null,
  drawerId: null,
  setupEdit: false,
  filters: { q: "", platform: "", brand: "", sort: "play_count", media: false },
  // 日志按节点筛：空 = 全部。集群下才有意义，单机只有一台机器不用筛。
  logNode: "",
  // 分片数据缓存：日志流每 0.6s 推一次分片，节点下拉要能跟着更新
  shards: [],
};

// 页面形态。同一套前端要伺候两种部署：
//   solo    —— 这个进程既建任务又采集，「运行状态」讲的就是本机；
//   cluster —— 这个进程只建任务，采集在 agent 上，「进度」得按节点拆开看。
// 判断依据是后端 /api/meta（本进程跑不跑采集 + 在线几台），不是让用户手选。
const META = {
  form: "solo", mode: "embedded", node_id: "",
  online_nodes: 1, total_nodes: 1, embedded: true, version: "",
};

/* ------------------------------------------------------------ 工具 */
function fmt(n) {
  if (n === null || n === undefined || n === "") return "—";
  n = Number(n);
  if (!isFinite(n)) return "—";
  if (Math.abs(n) >= 1e8) return (n / 1e8).toFixed(1).replace(/\.0$/, "") + "亿";
  if (Math.abs(n) >= 1e4) return (n / 1e4).toFixed(1).replace(/\.0$/, "") + "万";
  return n.toLocaleString("zh-CN");
}
function pct(n) {
  if (n === null || n === undefined) return "—";
  return Number(n).toFixed(2) + "%";
}
function bytes(n) {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0, v = n;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return v.toFixed(v >= 10 || i === 0 ? 0 : 1) + " " + u[i];
}
function dt(s) {
  if (!s) return "—";
  return String(s).slice(0, 16);
}
function ts(t) {
  if (!t) return "—";
  const d = new Date(Number(t) * 1000);
  if (isNaN(d)) return "—";
  return d.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function toast(msg, ms = 2400) {
  const el = $("#toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(el._t);
  el._t = setTimeout(() => (el.hidden = true), ms);
}
async function api(path, opts) {
  const r = await fetch(path, opts);
  if (r.status === 401) {
    // 会话过期或被踢：整页跳登录，带回跳地址。比在页面里弹红条好——
    // 用户看不懂「HTTP 401」，但看得懂要输密码。
    const next = location.pathname + location.search + location.hash;
    location.href = "/login?next=" + encodeURIComponent(next || "/");
    throw new Error("需要登录");
  }
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (e) {}
    throw new Error(msg);
  }
  return r.json();
}

/* ------------------------------------------------------------ 路由 */
const TITLES = {
  dashboard: ["概览", "抓取 · 下载 · 分析，一条流水线"],
  collect: ["新建采集", "粘贴链接，系统自动分平台、抓数据、下视频"],
  data: ["数据看板", "所有平台归一成一张表"],
  // 「注册中心」是独立服务，本身有自己的页面；这里管的是节点，
  // 所以菜单叫「节点管理」——不然容易以为关掉这个页面注册中心就没了。
  registry: ["节点管理", "所有客户端的注册信息、出口分配与启停"],
  settings: ["设置", "网络、节奏与登录态"],
};

/* ------------------------------------------------------------ 形态
   一个页面两种部署形态。差别不在功能，而在「这块面板讲的是谁」：
   单机讲本机，集群讲分发。所有差异都从 applyForm() 派生，不散在各个渲染函数里，
   将来加第三种形态（比如注册中心旁挂只读看板）也只改这一处。 */
async function loadMeta() {
  try {
    Object.assign(META, await api("/api/meta"));
  } catch (e) {
    // 探测失败就按单机渲染：形态猜错只是文案不准，不能让整页白屏
    console.warn("形态探测失败，按单机渲染", e);
  }
  applyForm();
  return META;
}

function isCluster() { return META.form === "cluster"; }

function applyForm() {
  const cluster = isCluster();
  document.body.dataset.form = META.form;

  // 采集页右侧：单机是「本机在跑什么」，集群是「这些活分给谁了」
  $("#run-title").textContent = cluster ? "分发视图" : "运行状态";
  $("#run-scope").textContent = cluster
    ? `${META.online_nodes} 台在线 · 自动领取`
      + (META.total_nodes > META.online_nodes ? ` · ${META.total_nodes - META.online_nodes} 台失联` : "")
    : `本机 · ${META.node_id || "—"}`;
  $("#log-tools").hidden = !cluster;

  // 节点管理：单机下也能看到部署入口，所以面板不删，只换说法
  TITLES.registry[1] = cluster
    ? "任务由各客户端领取，点节点看它领了多少、跑成什么样"
    : "单机节点也在这张表里；加一台机器就自动变成集群";
  TITLES.collect[1] = cluster
    ? "粘贴链接入队，由在线节点自动分走，进度按节点拆开看"
    : "粘贴链接，系统自动分平台、抓数据、下视频";
  TITLES.dashboard[1] = cluster
    ? "集群产出：谁在跑、跑成什么样，都汇总到这张表"
    : "抓取 · 下载 · 分析，一条流水线";

  // 出口这块最容易误解：集群下管理端配的出口没人用
  $("#net-tip").innerHTML = cluster
    ? "集群形态下这台机器不执行采集，这里的出口只对<b>管理端自己</b>发请求时生效。"
      + "各节点的出口在「<b>节点管理</b>」里按节点配；"
      + "IG 登录态在各自采集机器上维护（登录窗口开在那台机器上）。"
    : "出口池填了就以池为准：每个账号只走一个出口，失败的出口冷却 3 分钟并自动换下一个。"
      + "只有一个出口时行为和以前完全一样。<br>"
      + "这里是<b>本机全局默认</b>。单台机器的出口、启停、接入令牌在左侧「<b>节点管理</b>」里管。";

  // 设置页：这台机器参不参与采集，决定了下面几块面板有没有用
  $("#h-title").textContent = cluster ? "管理端健康" : "本机健康";
  $("#h-hint").textContent = cluster
    ? "这里只看数据库与磁盘；采集健康度在节点探针里"
    : "重启不会丢任务，未跑完的会自动续跑";
  $("#net-hint").textContent = cluster ? "仅单机模式生效" : "";
  $("#panel-logon").hidden = cluster;     // 登录态在生产机上，不在管理端

  // 那块「本机出口与队列」在集群下容易误读：队列是全局的，出口却只是管理端自己的
  $("#n-q-title").textContent = cluster ? "集群队列与出口" : "本机出口与队列";

  if (cluster) {
    $("#txt-proxy").textContent = "出口在各自节点上配置";
    $("#txt-ig").textContent = "登录态由采集节点维护";
    $("#dot-proxy").className = "dot";
    $("#dot-ig").className = "dot";
  }
  // 从集群退回单机（节点全掉线后只剩本机），分片就没有意义了
  if (!cluster) {
    $("#run-shards").hidden = true;
    $("#run-shards").innerHTML = "";
    state.shards = [];
  }
  // 当前视图若已渲染过，标题/副标题重设一次，否则要等下次切页才生效
  const [t, s] = TITLES[state.view] || [];
  if (t) { $("#page-title").textContent = t; $("#page-sub").textContent = s; }
}

function go(view) {
  // 切页时把抽屉收掉：它盖在右侧，留着会挡住新页面的内容
  closeDrawer();
  closeNode();
  state.view = view;
  $$(".nav-item").forEach(b => b.classList.toggle("active", b.dataset.view === view));
  $$(".view").forEach(v => v.classList.toggle("active", v.id === "view-" + view));
  const [t, s] = TITLES[view] || ["", ""];
  $("#page-title").textContent = t;
  $("#page-sub").textContent = s;
  location.hash = "#/" + view;
  if (view === "dashboard") loadDashboard();
  if (view === "data") { state.offset = 0; loadData(true); }
  if (view === "registry") { loadConn(); loadSetup(); loadNodes(); }
  if (view === "settings") loadSettings();
  // 节点上下线会改变右侧面板的形态，切到采集页时重探一次
  if (view === "collect") loadMeta();
  regAutoTick(view === "registry");
}

$$(".nav-item").forEach(b => b.addEventListener("click", () => go(b.dataset.view)));
// 地址栏直接改 #/registry、或浏览器前进后退，也要跟着切视图
window.addEventListener("hashchange", () => {
  const v = (location.hash || "").replace("#/", "");
  if (v && v !== state.view && TITLES[v]) go(v);
});
$$("[data-view]").forEach(el => {
  if (!el.classList.contains("nav-item")) el.addEventListener("click", () => go(el.dataset.view));
});
$("#btn-new").addEventListener("click", () => go("collect"));
$("#btn-go-data").addEventListener("click", () => go("data"));

/* ------------------------------------------------------------ 概览 */
async function loadDashboard() {
  try {
    const [s, jobs, top] = await Promise.all([
      api("/api/stats"), api("/api/jobs?limit=6"), api("/api/videos?sort=play_count&limit=10"),
    ]);
    const cl = s.cluster || {};
    const kpis = [
      ["作品总数", fmt(s.n), `${s.with_media || 0} 条已存视频`],
      ["播放合计", fmt(s.play), "跨平台累计"],
      ["点赞合计", fmt(s.likes), `评论 ${fmt(s.cmts)}`],
      ["评论存档", fmt(s.comments_saved), "可直接用于内容分析"],
      ["磁盘占用", bytes(s.bytes), `media 目录 ${s.disk ? s.disk.files : 0} 个文件`],
      // 集群下「任务数」这一格的落脚点变成队列：还有多少链接没人领，
      // 比「一共建过几单」更能说明现在忙不忙。
      ["任务数", fmt(s.jobs), isCluster()
        ? `${cl.online || 0} 台在线 · ${fmt(cl.pending_targets || 0)} 条待领`
        : (s.failed ? `${s.failed} 条数据缺失` : "全部有效")],
    ];
    $("#kpis").innerHTML = kpis.map(([l, v, f]) => `
      <div class="kpi"><div class="k-label">${l}</div>
      <div class="k-value">${v}</div><div class="k-foot">${f}</div></div>`).join("");

    const brands = (s.by_brand || []).slice(0, 7);
    const max = Math.max(1, ...brands.map(b => b.play || 0));
    $("#brand-bars").innerHTML = brands.length ? brands.map(b => `
      <div class="bar-row">
        <div class="b-name">${esc(b.brand)}<small>${b.platform} · ${b.n} 条</small></div>
        <div class="bar-track"><div class="bar-fill" style="width:${Math.max(2, (b.play / max) * 100)}%"></div></div>
        <div class="b-val">${fmt(b.play)}</div>
      </div>`).join("") : `<div class="empty">还没有数据</div>`;

    $("#recent-jobs").innerHTML = jobs.items.length ? jobs.items.map(j => `
      <div class="job-row" data-job="${j.id}">
        <span class="pill ${j.status}">${j.status}</span>
        <div style="flex:1;min-width:0">
          <div class="j-id">${j.id}</div>
          <div class="j-meta">${j.done}/${j.total} 链接 · ${dt(j.created_at)}${
            (j.nodes || []).length > 1 ? ` · ${j.nodes.length} 台并行` : ""}${
            j.t_running ? ` · 进行中 ${j.t_running}` : ""}${
            j.t_failed ? ` · 失败 ${j.t_failed}` : ""}</div>
        </div>
        ${(j.status === "failed" || j.status === "interrupted")
          ? `<button class="btn ghost mini-btn" data-retry="${j.id}">重试</button>` : `<span class="hint">→</span>`}
      </div>`).join("") : `<div class="empty">还没有任务</div>`;
    $$("#recent-jobs [data-retry]").forEach(b => b.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      b.disabled = true;
      try {
        const r = await api(`/api/jobs/${b.dataset.retry}/retry`, { method: "POST" });
        toast(`已重新入队 ${r.retried} 个链接，成功过的 ${r.kept} 个不动`);
        go("collect");
        watchJob(b.dataset.retry);
      } catch (e) { toast("重试失败：" + e.message); b.disabled = false; }
    }));
    $$("#recent-jobs .job-row").forEach(r => r.addEventListener("click", () => {
      go("collect");
      watchJob(r.dataset.job);
    }));

    $("#top-videos").innerHTML = (top.items || []).map(v => `
      <div class="mini" data-id="${v.id}">
        <div class="m-thumb">
          <img loading="lazy" src="/api/videos/${v.id}/thumb" onerror="this.remove()" alt="">
          <div class="m-play">▶ ${fmt(v.play_count)}</div>
        </div>
        <div class="m-meta"><b>${esc(v.author || "—")}</b><span>${fmt(v.like_count)}♥</span></div>
      </div>`).join("") || `<div class="empty">还没有数据</div>`;
    $$("#top-videos .mini").forEach(m => m.addEventListener("click", () => openDrawer(+m.dataset.id)));
  } catch (e) {
    console.error(e);
  }
}

/* ------------------------------------------------------------ 采集 */
$("#btn-run").addEventListener("click", async () => {
  const links = $("#links").value.trim();
  if (!links) return toast("先粘贴至少一个链接");
  const body = {
    links,
    brand: $("#brand").value.trim(),
    videos: +$("#videos").value || 12,
    comments: +$("#comments").value || 0,
    download: $("#download").checked,
    thumbnail: $("#thumb").checked,
  };
  try {
    const r = await api("/api/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    toast(`已提交 ${r.targets.length} 个链接`);
    watchJob(r.id);
  } catch (e) { toast("提交失败：" + e.message); }
});

/* ------------------------------------------------------------ 表格导入
   几千条链接不可能手粘。这里两步走：先解析出条数让人确认，再真正建单——
   确认之前不落库，免得把「表头的说明行」「重复行」也算进去跑一晚上。 */
$("#btn-import").addEventListener("click", () => $("#import-file").click());

function importForm(file, preview) {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("brand", $("#brand").value.trim());
  fd.append("videos", +$("#videos").value || 12);
  fd.append("comments", +$("#comments").value || 0);
  fd.append("download", $("#download").checked);
  fd.append("thumbnail", $("#thumb").checked);
  fd.append("preview", preview ? "true" : "false");
  return fd;
}

$("#import-file").addEventListener("change", async (ev) => {
  const f = ev.target.files && ev.target.files[0];
  ev.target.value = "";                       // 允许重复选同一个文件
  if (!f) return;
  const note = $("#import-note");
  note.hidden = false;
  note.className = "import-note";
  note.textContent = `正在解析 ${f.name} …`;
  try {
    const r = await api("/api/jobs/import", { method: "POST", body: importForm(f, true) });
    const dedup = r.rows && r.rows !== r.total ? `表格 ${r.rows} 行，去重后 ` : "";
    const sample = (r.sample || []).slice(0, 3)
      .map(t => `${t.brand ? t.brand + " " : ""}${t.url.replace(/^https?:\/\/(www\.)?/, "").slice(0, 34)}`)
      .join("、");
    note.innerHTML = `<b>${esc(f.name)}</b> · ${dedup}<b>${r.total}</b> 个有效链接`
      + (sample ? `<span class="dim"> · ${esc(sample)}…</span>` : "")
      + ` <button class="mini-btn" id="import-go" type="button">导入并开始</button>`
      + ` <button class="mini-btn" id="import-cancel" type="button">取消</button>`;
    $("#import-cancel").addEventListener("click", () => { note.hidden = true; });
    $("#import-go").addEventListener("click", async (e2) => {
      e2.target.disabled = true;
      try {
        const job = await api("/api/jobs/import", { method: "POST", body: importForm(f, false) });
        note.hidden = true;
        toast(`已导入 ${job.total} 个链接，按每批 20 条分给在线节点`);
        watchJob(job.id);
      } catch (err) {
        e2.target.disabled = false;
        toast("导入失败：" + err.message);
      }
    });
  } catch (err) {
    note.className = "import-note bad";
    note.textContent = `解析失败：${err.message}`;
  }
});

$("#btn-cancel").addEventListener("click", async () => {
  if (!state.jobId) return;
  await api(`/api/jobs/${state.jobId}/cancel`, { method: "POST" });
  toast("已请求取消");
});

function watchJob(jid) {
  if (state.es) state.es.close();
  state.jobId = jid;
  state.logNode = "";                 // 换任务就取消上一单的节点筛选
  $("#run-node-filter").value = "";
  $("#run-id").textContent = jid;
  $("#run-log").innerHTML = "";
  $("#run-targets").innerHTML = "";
  $("#run-shards").hidden = true;
  $("#run-shards").innerHTML = "";
  $("#run-status").textContent = "排队中…";
  $("#run-count").textContent = "";
  $("#run-bar").style.width = "0%";
  $("#btn-cancel").disabled = false;

  const es = new EventSource(`/api/events/${jid}`);
  state.es = es;
  es.onmessage = ev => {
    const d = JSON.parse(ev.data);
    if (d.type === "log") {
      appendLog(d);
    } else if (d.type === "job") {
      renderJobState(d);
    } else if (d.type === "end") {
      es.close();
      state.es = null;
      $("#btn-cancel").disabled = true;
      loadDashboard();
    }
  };
  es.onerror = () => { es.close(); state.es = null; $("#btn-cancel").disabled = true; };
}

// 日志是混流：多台机器同时往同一条 SSE 里写。集群形态下不打节点名，
// 三千条并联跑起来报错后根本不知道该远程登哪台机器。
function appendLog(d) {
  const box = $("#run-log");
  const node = d.node_id || "";
  const div = document.createElement("div");
  div.className = "lv-" + (d.level || "info");
  div.dataset.node = node;
  const tag = isCluster() && node ? `<span class="log-node">${esc(node)}</span>` : "";
  div.innerHTML = `${tag}<b>${(d.ts || "").slice(11)}</b> ${esc(d.message)}`;
  if (state.logNode && node !== state.logNode) div.hidden = true;
  box.appendChild(div);
  // 只留最近 400 行：几千条链接的日志全塞进 DOM，浏览器会先于采集挂掉
  while (box.children.length > 400) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

function applyLogFilter() {
  const want = state.logNode;
  $$("#run-log > div").forEach(d => { d.hidden = !!(want && d.dataset.node !== want); });
  $("#run-log-note").textContent = want ? `只看 ${want}` : "";
}

function syncNodeFilter() {
  const sel = $("#run-node-filter");
  const names = state.shards.map(s => s.node_id).filter(Boolean);
  const cur = state.logNode;
  sel.innerHTML = `<option value="">全部节点</option>` + names.map(n =>
    `<option value="${esc(n)}"${n === cur ? " selected" : ""}>${esc(n)}</option>`).join("");
  if (cur && !names.includes(cur)) { state.logNode = ""; sel.value = ""; }
  applyLogFilter();
}

// 整单进度在集群下说明不了问题：120/3000 可能是三台各跑 40，
// 也可能是一台跑 120、两台在睡。分片就是为这个差别准备的。
function renderShards(list) {
  state.shards = (list || []).filter(s => s.total > 0);
  const box = $("#run-shards");
  // 没有节点在线时任务会一直排队。不说清楚，用户会以为系统卡住了。
  if (isCluster() && !META.online_nodes) {
    box.hidden = false;
    box.innerHTML = `<div class="shard-nodes-empty">没有采集节点在线，任务会一直排队；
      节点上线后会自动领走，不用重新提交。</div>`;
    state.shards = [];
    syncNodeFilter();
    return;
  }
  if (!isCluster() || !state.shards.length) {
    box.hidden = true;
    box.innerHTML = "";
    syncNodeFilter();
    return;
  }
  box.hidden = false;
  box.innerHTML = state.shards.map(r => {
    const w = r.total ? (r.done / r.total) * 100 : 0;
    const cls = r.running ? "run" : (r.failed && !r.done ? "bad" : "");
    return `<div class="shard ${cls}">
      <div class="shard-head"><b>${esc(r.node_id || "未分配")}</b>
        <span class="shard-num">${r.done}/${r.total}</span></div>
      <div class="shard-track"><div class="shard-fill" style="width:${w.toFixed(1)}%"></div></div>
      <div class="shard-foot">在跑 ${r.running}${
        r.pending ? ` · 待领 ${r.pending}` : ""}${
        r.failed ? ` · 失败 ${r.failed}` : ""}${
        r.skipped ? ` · 跳过 ${r.skipped}` : ""}</div>
      ${r.current_url ? `<div class="shard-now">→ ${esc(r.current_url)}</div>` : ""}
    </div>`;
  }).join("");
  syncNodeFilter();
}

function renderJobState(d) {
  const map = { queued: "排队中", running: "运行中", done: "已完成", failed: "失败",
                cancelled: "已取消", interrupted: "已挂起·待续跑" };
  $("#run-status").textContent = map[d.status] || d.status;
  $("#run-count").textContent = `${d.done}/${d.total}`;
  $("#run-bar").style.width = d.total ? (d.done / d.total) * 100 + "%" : "0%";
  renderShards(d.shards);
  renderTargets(d.targets || []);
  if (d.status === "done") $("#btn-cancel").disabled = true;
}

// 只画一个有限窗口。几千条链接的单子如果把每条都建成 DOM，
// 每 0.6 秒重建一次，页面会先于采集卡死。
function renderTargets(list) {
  const box = $("#run-targets");
  if (!list.length) { box.innerHTML = ""; return; }
  const running = list.filter(t => t.status === "running").slice(0, 8);
  const finished = list.filter(t => t.status === "done" || t.status === "failed")
    .slice(-6).reverse();
  const pick = [...running, ...finished];
  const rest = list.length - pick.length;
  const row = t => `<div class="t-row">
      <span class="t-dot ${t.status}"></span>
      <span style="width:66px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(t.brand || "—")}</span>
      <span class="t-url">${esc(t.url)}</span>
      <span>${t.videos || 0} 条</span>
      ${isCluster() && t.node_id ? `<span class="t-node">${esc(t.node_id)}</span>` : ""}
    </div>`;
  box.innerHTML = pick.map(row).join("")
    + (rest > 0 ? `<div class="t-more">另有 ${rest} 条未在此列出（只显示在跑与刚完成的）</div>` : "");
}

$("#run-node-filter").addEventListener("change", ev => {
  state.logNode = ev.target.value || "";
  applyLogFilter();
});

/* ------------------------------------------------------------ 数据 */
async function loadData(reset = false) {
  if (reset) { state.offset = 0; $("#data-body").innerHTML = ""; }
  const p = new URLSearchParams({
    q: state.filters.q, platform: state.filters.platform, brand: state.filters.brand,
    sort: state.filters.sort, order: "desc", only_media: state.filters.media,
    limit: state.limit, offset: state.offset,
  });
  const r = await api("/api/videos?" + p);
  state.total = r.total;
  $("#data-count").textContent = `共 ${r.total} 条 · 已显示 ${Math.min(state.offset + r.items.length, r.total)}`;

  const brandSel = $("#f-brand");
  if (brandSel.options.length <= 1 && r.brands) {
    brandSel.innerHTML = `<option value="">全部分组</option>` +
      r.brands.map(b => `<option value="${esc(b)}">${esc(b)}</option>`).join("");
  }

  const rows = r.items.map(v => {
    const med = v.media_status === "ok" && v.media_path ? `<span class="med ok">已下载 ${bytes(v.media_bytes)}</span>`
      : v.media_status === "failed" ? `<span class="med failed" title="${esc(v.media_error)}">失败</span>`
      : `<span class="med none">未下载</span>`;
    return `<tr data-id="${v.id}">
      <td><div class="th-cell"><img loading="lazy" src="/api/videos/${v.id}/thumb" onerror="this.parentNode.innerHTML=''"></div></td>
      <td>
        <div class="a-name">${esc(v.author || "—")}</div>
        <div class="a-sub">
          <span class="badge ${v.platform === "tiktok" ? "tt" : "ig"}">${v.platform === "tiktok" ? "TT" : "IG"}</span>
          ${esc(v.brand || "")} · ${fmt(v.author_followers)} 粉
        </div>
      </td>
      <td class="num">${fmt(v.play_count)}</td>
      <td class="num">${fmt(v.like_count)}</td>
      <td class="num">${fmt(v.comment_count)}</td>
      <td class="num">${pct(v.engagement_rate)}</td>
      <td>${dt(v.published_at)}</td>
      <td>${med}</td>
    </tr>`;
  }).join("");

  $("#data-body").insertAdjacentHTML("beforeend", rows);
  $("#data-empty").hidden = state.total > 0;
  refreshMissing();
  refreshComments();
  $("#btn-more").style.display = state.offset + r.items.length < state.total ? "" : "none";
  state.offset += r.items.length;
}

$("#btn-more").addEventListener("click", () => loadData(false));
let fTimer = null;
$("#f-q").addEventListener("input", e => {
  clearTimeout(fTimer);
  fTimer = setTimeout(() => { state.filters.q = e.target.value.trim(); loadData(true); }, 350);
});
["platform", "brand", "sort"].forEach(k => {
  $("#f-" + k).addEventListener("change", e => {
    state.filters[k] = e.target.value;
    loadData(true);
  });
});
$("#f-media").addEventListener("change", e => {
  state.filters.media = e.target.checked;
  loadData(true);
});

/* ---- 批量补下缺失视频 ---- */
let bfTimer = null;
async function refreshMissing() {
  const btn = $("#btn-backfill");
  try {
    const d = await api("/api/media/missing");
    if (d.backfill && d.backfill.running) {
      btn.disabled = true;
      btn.textContent = `补下中 ${d.backfill.done}/${d.backfill.total}`;
      clearTimeout(bfTimer);
      bfTimer = setTimeout(refreshMissing, 2500);
      return d;
    }
    btn.disabled = d.missing === 0;
    btn.textContent = d.missing ? `补下视频 (${d.missing})` : "视频已全部下载";
    return d;
  } catch (e) { return null; }
}

/* ---- 检查下载：库里的记录 vs 磁盘文件 ---- */
const VB_LABEL = {
  missing: ["缺失", "err"], broken: ["损坏", "err"], size_diff: ["大小不符", "warn"],
  relinked: ["路径已修", "warn"], ok: ["正常", "ok"], untried: ["未下载", "warn"],
};

function renderVerify(r) {
  const box = $("#verify-box");
  const bad = r.missing + r.broken + r.size_diff;
  $("#vb-sum").textContent =
    `核对 ${r.checked} 条 · 正常 ${r.ok + r.relinked} · 异常 ${bad}` +
    (r.repaired ? ` · 已修复 ${r.repaired}` : "") +
    ` · 共 ${bytes(r.bytes)}` +
    (r.untried ? ` · ${r.untried} 条从未下载` : "") +
    (r.orphan_files ? ` · 磁盘上另有 ${r.orphan_files} 个无记录文件（${bytes(r.orphan_bytes)}）` : "");

  const body = $("#vb-body");
  const rows = (r.items || []).slice(0, 20);
  if (!rows.length) {
    body.innerHTML = `<div class="vb-empty">✓ 已下载的文件都在、都能读，记录与磁盘一致。</div>`;
  } else {
    body.innerHTML = rows.map(it => {
      const [label, cls] = VB_LABEL[it.state] || [it.state, "warn"];
      const who = (it.author ? "@" + it.author : it.platform) + " · " + ((it.video_id || "").slice(-8));
      return `<div class="vb-row"><span class="tag ${cls}">${label}</span>` +
             `<span class="who">${who}</span>` +
             `<span class="why">${it.why || ""}</span></div>`;
    }).join("");
  }
  box.hidden = false;
}

$("#vb-close").addEventListener("click", () => { $("#verify-box").hidden = true; });

$("#btn-verify").addEventListener("click", async () => {
  const btn = $("#btn-verify");
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = "检查中…";
  try {
    const r = await api("/api/media/verify", { method: "POST" });
    renderVerify(r);
    const bad = r.missing + r.broken + r.size_diff;
    toast(bad ? `发现 ${bad} 条文件对不上，已标回待补下` : `校验通过：${r.checked} 条文件都在`, 5000);
    if (r.repaired) { loadData(true); loadDashboard(); }
  } catch (e) {
    toast("检查失败：" + e.message);
  } finally {
    btn.disabled = false; btn.textContent = old;
  }
});

/* ---- 批量补抓评论（免登录通道） ---- */
let cmtTimer = null;
async function refreshComments() {
  const btn = $("#btn-cmts");
  try {
    const d = await api("/api/comments/missing");
    if (d.backfill && d.backfill.running) {
      btn.disabled = true;
      btn.textContent = `补评论 ${d.backfill.done}/${d.backfill.total}`;
      clearTimeout(cmtTimer);
      cmtTimer = setTimeout(refreshComments, 2500);
      return d;
    }
    btn.disabled = d.missing === 0;
    btn.textContent = d.missing ? `补抓评论 (${d.missing})` : "评论已补齐";
    return d;
  } catch (e) { return null; }
}

$("#btn-cmts").addEventListener("click", async () => {
  try {
    const r = await api("/api/comments/backfill?limit=30", { method: "POST" });
    if (r.status === "empty" || r.status === "busy") return toast(r.note || "无需补抓");
    toast(`开始补抓 ${r.total} 条作品的评论`, 4000);
    refreshComments();
    const watch = setInterval(async () => {
      const d = await refreshComments();
      if (!d || !d.backfill.running) {
        clearInterval(watch);
        toast(`补抓结束：${d ? d.backfill.ok : 0} 条作品、共 ${d ? d.backfill.comments : 0} 条评论`, 5000);
        loadData(true);
        loadDashboard();
      }
    }, 2600);
  } catch (e) { toast("启动失败：" + e.message); }
});

$("#btn-backfill").addEventListener("click", async () => {
  try {
    const r = await api("/api/media/backfill?limit=30", { method: "POST" });
    if (r.status === "empty") return toast(r.note || "没有需要补下的");
    toast(`开始补下 ${r.total} 条（按播放量优先）`);
    refreshMissing();
    const watch = setInterval(async () => {
      const d = await refreshMissing();
      if (!d || !d.backfill.running) {
        clearInterval(watch);
        toast(`补下结束：成功 ${d ? d.backfill.ok : 0}，失败 ${d ? d.backfill.fail : 0}`);
        loadData(true);
        loadDashboard();
      }
    }, 2600);
  } catch (e) { toast("启动失败：" + e.message); }
});

/* ------------------------------------------------------------ 抽屉 */
async function openDrawer(id) {
  state.drawerId = id;
  $("#drawer").hidden = false;
  $("#drawer-mask").hidden = false;
  $("#d-body").innerHTML = `<div class="empty">加载中…</div>`;
  const v = await api(`/api/videos/${id}`);
  const [t, s] = [v.author || "作品详情", `${v.platform === "tiktok" ? "TikTok" : "Instagram"} · ${v.brand || "未分组"}`];
  $("#d-title").textContent = t;
  $("#d-sub").textContent = s;

  const media = v.has_media
    ? `<video class="player" controls playsinline preload="metadata"
         ${v.has_thumb ? `poster="/api/videos/${v.id}/thumb"` : ""} src="/api/videos/${v.id}/file"></video>`
    : `<div class="no-player">本地还没有视频文件<br>
        <button class="btn ghost sm-btn" id="d-dl" style="margin-top:10px">下载到本地</button>
        <div class="hint" id="d-dlmsg" style="margin-top:8px">${esc(v.media_error || "")}</div></div>`;

  const metrics = [
    ["播放量", fmt(v.play_count)], ["点赞", fmt(v.like_count)], ["评论", fmt(v.comment_count)],
    ["分享", fmt(v.share_count)], ["收藏", fmt(v.collect_count)], ["互动率", pct(v.engagement_rate)],
  ].map(([l, val]) => `<div class="metric"><div class="m-l">${l}</div><div class="m-v">${val}</div></div>`).join("");

  const comments = (v.comments || []).map(c => `
    <div class="cmt">
      <div class="c-av">${esc((c.user || "?")[0] || "?")}</div>
      <div class="c-body">
        <div class="c-top"><span>${esc(c.user || "匿名")}</span><span>♥ ${fmt(c.likes)} · ${ts(c.created_at)}</span></div>
        <div class="c-txt">${esc(c.text)}</div>
      </div>
    </div>`).join("") || `<div class="hint">这条作品还没采到评论（TikTok 评论需登录态，或超出采集条数）</div>`;

  $("#d-body").innerHTML = `
    ${media}
    <div class="metric-grid">${metrics}</div>
    <div>
      <div class="sec-title"><span>文案</span><span>${dt(v.published_at)} · ${v.duration_s ? Math.round(v.duration_s) + "s" : "—"}</span></div>
      <div class="caption" style="margin-top:8px">${esc(v.caption || "（无文案）")}</div>
    </div>
    <div>
      <div class="sec-title"><span>评论区 · ${v.comments ? v.comments.length : 0} 条</span>
        <a class="link" href="${esc(v.url)}" target="_blank" rel="noreferrer">打开原帖 ↗</a></div>
      <div style="margin-top:6px">${comments}</div>
    </div>
    <div class="hint">抓取通道 ${esc(v.method || "—")} · ${esc(v.scraped_at || "")}
      ${v.error ? `<br><span style="color:var(--warn)">备注：${esc(v.error)}</span>` : ""}</div>`;

  const dl = $("#d-dl");
  if (dl) dl.addEventListener("click", async () => {
    dl.disabled = true;
    $("#d-dlmsg").textContent = "下载中，请稍候…";
    await api(`/api/videos/${v.id}/download`, { method: "POST" });
    let tries = 0;
    const timer = setInterval(async () => {
      tries++;
      const nv = await api(`/api/videos/${v.id}`);
      if (nv.has_media) {
        clearInterval(timer);
        toast("下载完成");
        openDrawer(id);
        loadData(true);
      } else if (nv.media_status === "failed" || tries > 40) {
        clearInterval(timer);
        $("#d-dlmsg").textContent = nv.media_error || "下载失败，可能要登录或换代理节点";
        dl.disabled = false;
      }
    }, 2500);
  });
}

function closeDrawer() {
  $("#drawer").hidden = true;
  $("#drawer-mask").hidden = true;
  state.drawerId = null;
}
$("#d-close").addEventListener("click", closeDrawer);
$("#drawer-mask").addEventListener("click", closeDrawer);
document.addEventListener("keydown", e => {
  if (e.key === "Escape") { closeDrawer(); closeNode(); }
});

$("#data-body").addEventListener("click", e => {
  const tr = e.target.closest("tr[data-id]");
  if (tr) openDrawer(+tr.dataset.id);
});

/* ------------------------------------------------------------ 设置 */
async function loadHealth() {
  try {
    const h = await api("/api/health");
    const el = (id, v) => { const n = $(id); if (n) n.textContent = v; };
    el("#h-state", h.ok ? `正常 · 已运行 ${Math.floor(h.uptime_s / 60)} 分钟` : "异常，见日志");
    el("#h-db", `${h.db.ok ? "可读写" : "异常"} · 剩余 ${h.disk.free_gb}GB / ${h.disk.total_gb}GB`);
    el("#h-worker", h.worker.net_paused_s
      ? `出口异常，队列暂停 ${h.worker.net_paused_s}s`
      : h.worker.current
        ? `运行中 ${h.worker.current}，排队 ${h.worker.queued}`
        : `空闲，排队 ${h.worker.queued}`);
    el("#h-gaps", `视频缺 ${h.gaps.media} · 评论缺 ${h.gaps.comments} · 待备份 ${h.gaps.oss}`);
    const st = $("#h-state");
    if (st) st.style.color = h.ok ? "" : "#d9534f";
    return h;
  } catch (e) {
    const st = $("#h-state");
    if (st) { st.textContent = "无法连接服务"; st.style.color = "#d9534f"; }
    return null;
  }
}

async function loadOss() {
  try {
    const o = await api("/api/oss/status");
    const cfg = $("#o-cfg");
    if (!o.ready) {
      cfg.textContent = "未启用（" + (o.reason || "缺少配置") + "）";
      cfg.style.color = "#999";
    } else {
      cfg.textContent = `已连接 ${o.bucket} · ${o.endpoint.replace(/^https?:\/\//, "")}`;
      cfg.style.color = "";
    }
    const b = o.batch || {};
    $("#o-prog").textContent = b.running
      ? `上传中 ${b.done}/${b.total}（成功 ${b.ok}，失败 ${b.fail}）`
      : `已备份 ${o.ok} / 本地 ${o.local}，待备份 ${o.pending}`;
    $("#o-bytes").textContent = bytes(o.bytes);
    return o;
  } catch (e) { return null; }
}

/* ------------------------------------------------------------ 注册中心连通状态 */
// 以前只有进「注册中心」页才知道连没连上，地址写错了也看不出来。
// 现在顶栏常驻一个状态点（15 秒刷一次），页内再加一条状态带。
let CONN = { ready: false, ok: false, ms: 0, setup_done: false, url: "", public_url: "", error: "" };

function renderConn() {
  const pill = $("#conn-pill");
  const txt = $("#conn-text");
  if (!CONN.ready) {
    txt.textContent = "注册中心检测中…";
    pill.className = "conn-pill";
  } else if (CONN.ok) {
    txt.textContent = CONN.setup_done ? `注册中心 · ${CONN.ms}ms` : "注册中心 · 待初始化";
    pill.className = "conn-pill " + (CONN.setup_done ? "ok" : "warn");
    pill.title = `已连接 ${CONN.url}（往返 ${CONN.ms} ms）· 点击进入节点管理`;
  } else {
    txt.textContent = "注册中心未连接";
    pill.className = "conn-pill bad";
    pill.title = (CONN.error || "业务端连不上注册中心") + " · 点击查看";
  }

  const strip = $("#reg-conn");
  if (!strip) return;
  if (!CONN.ready) { strip.hidden = true; return; }
  strip.hidden = false;
  strip.className = "reg-conn " + (CONN.ok ? (CONN.setup_done ? "ok" : "warn") : "bad");
  strip.innerHTML = CONN.ok
    ? `<span class="conn-dot"></span><b>注册中心已连接</b>
       <span>往返 ${CONN.ms} ms</span>
       ${CONN.public_url ? `<span>· 节点接入 <code>${esc(CONN.public_url)}</code></span>` : ""}`
      + (CONN.setup_done ? "" : '<span class="conn-hint">还没初始化接入地址 / 令牌，别的机器连不上</span>')
    : `<span class="conn-dot"></span><b>注册中心未连接</b>
       <span>${esc((CONN.error || "").replace(/^注册中心未连接（.*?）：/, ""))}</span>
       <span class="conn-hint">页面其余功能正常，只是节点注册不上</span>`;
}

async function loadConn() {
  try {
    const h = await api("/api/health");
    const r = h.registry || {};
    CONN = { ready: true, ok: !!r.ok, ms: r.ms || 0, setup_done: !!r.setup_done,
             url: r.url || "", public_url: r.public_url || "", error: r.error || "" };
  } catch (e) {
    CONN = { ready: true, ok: false, ms: 0, setup_done: false, url: "", public_url: "", error: "业务端无响应" };
  }
  renderConn();
  return CONN;
}

// 探测一个地址通不通：由服务端去探，避开浏览器跨域，也更接近别的机器看到的结果
async function probeOne(url, kind) {
  if (!url) return null;
  try {
    return await api("/api/registry/probe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, kind }),
    });
  } catch (e) {
    return { ok: false, url, ms: 0, error: e.message || String(e) };
  }
}

async function probeBoth(regUrl, apiUrl) {
  const [r1, r2] = await Promise.all([probeOne(regUrl, "registry"), probeOne(apiUrl, "api")]);
  const parts = [];
  if (r1) parts.push(r1.ok ? `注册中心 ✓ ${r1.ms}ms` : `注册中心 ✗ ${r1.error}`);
  if (r2) parts.push(r2.ok ? `业务端 ✓ ${r2.ms}ms` : `业务端 ✗ ${r2.error}`);
  const bad = (r1 && !r1.ok) || (r2 && !r2.ok);
  return { text: parts.join(" · ") || "地址留空 = 自动探测", bad, r1, r2 };
}

/* ------------------------------------------------------------ 注册中心初始化 */
// 注册中心是独立进程，它的「接入地址 / 令牌」是第一次打开页面就该能改的东西。
// 所以这里做成一张卡片：没初始化就引导填，初始化完就收起来，随时可点「修改」再打开。
let SETUP = null;

function genToken() {
  const a = new Uint8Array(16);
  crypto.getRandomValues(a);
  return btoa(String.fromCharCode(...a)).replace(/[+/=]/g, "").slice(0, 18);
}

function renderSetup(s) {
  const box = document.getElementById("reg-setup");
  if (!box) return;

  if (!s) { box.hidden = true; return; }

  if (s.offline) {
    box.hidden = false;
    box.className = "panel setup-card bad";
    box.innerHTML = `<div class="su-head"><h2>注册中心未连接</h2><span class="su-badge err">离线</span></div>
      <p class="su-desc">页面能打开，说明业务端（8777）正常，但它连不上注册中心。注册中心是独立进程，
      需要单独跑一条命令；也可以直接重启服务，启动脚本会自动把它拉起来。</p>
      <pre class="su-cmd">python registry_server.py</pre>
      <p class="su-desc su-err">${esc(s.error || "")}</p>
      <div class="row"><button class="btn primary" id="su-retry" type="button">重新连接</button></div>`;
    return;
  }

  if (s.setup_done && !state.setupEdit) { box.hidden = true; return; }

  const first = !s.setup_done;
  box.hidden = false;
  box.className = "panel setup-card";
  box.innerHTML = `
    <div class="su-head">
      <h2>${first ? "第一次使用，先确认这台注册中心的接入信息" : "接入设置"}</h2>
      <span class="su-badge ${first ? "" : "ok"}">${first ? "待初始化" : "已就绪"}</span>
    </div>
    <p class="su-desc">
      ${first
        ? "这几项决定「别的机器怎么连上来、走哪个出口」。地址留空就用自动探测的局域网地址；令牌是节点注册并领任务的钥匙，只在内网分发。采集机只连节点接口（8779），管理页（8777）不需要对它开放。"
        : `当前生效：节点接入 <code>${esc(s.effective_url)}</code>${s.collapsed ? "" : `，业务端 <code>${esc(s.effective_api_url || "")}</code>`}，令牌 <code>${esc(s.token_masked)}</code>。令牌留空表示不修改。`}
    </p>
    <div class="su-grid">
      <label class="field"><span>节点接入地址（节点接口 8779）</span>
        <input id="su-url" spellcheck="false" value="${esc(s.public_url || "")}"
               placeholder="${esc(s.suggested_url || "")}" />
      </label>
      <label class="field" id="su-api-wrap" ${s.collapsed ? "hidden" : ""}><span>业务端地址（页面 8777）</span>
        <input id="su-api" spellcheck="false" value="${esc(s.api_url || "")}"
               placeholder="${esc(s.suggested_api_url || "")}" />
      </label>
    </div>
    <label class="field"><span>接入令牌</span>
      <div class="su-token">
        <input id="su-token" spellcheck="false" autocomplete="off"
               value="${esc(first ? (s.token || "") : "")}"
               placeholder="${esc(first ? "" : (s.token_masked || "留空不修改"))}" />
        <button class="mini-btn" id="su-gen" type="button">随机</button>
      </div>
    </label>
    <div class="row su-probe-row">
      <button class="btn ghost" id="su-test" type="button">测试连通</button>
      <span class="su-probe" id="su-probe">填完地址先点一下：通得过再保存，省得别的机器连不上才发现写错</span>
    </div>
    <label class="field"><span>共享出口池（新节点继承，可留空）</span>
      <textarea id="su-pool" rows="2" spellcheck="false"
        placeholder="http://user:pass@1.2.3.4:8000&#10;留空 = 直连">${esc(s.default_proxy_pool || "")}</textarea>
    </label>
    <div class="su-grid su-pool-row">
      <label class="field"><span>下发方式</span>
        <select id="su-pmode">
          <option value="all"${s.proxy_mode === "split" ? "" : " selected"}>整池下发：每台机器都用这几条</option>
          <option value="split"${s.proxy_mode === "split" ? " selected" : ""}>按节点均分：出口互不重叠</option>
        </select>
      </label>
      <p class="su-desc su-pool-hint">出口 IP 被两台机器同时使用最容易招风控。<b>均分</b>会按节点名排序把池子切开，
      机器多于出口时循环共用，页面上会标「共用」。</p>
    </div>
    <div class="row" style="margin-top:12px">
      <button class="btn primary" id="su-save" type="button">${first ? "完成初始化" : "保存"}</button>
      <button class="btn ghost" id="su-default" type="button">用自动探测地址</button>
      ${first ? "" : '<button class="btn ghost" id="su-cancel" type="button">取消</button>'}
      <div class="grow"></div>
      <span class="hint">地址留空 = ${esc(s.suggested_url || "")}</span>
    </div>`;
}

async function loadSetup(force) {
  if (SETUP && !force) { renderSetup(SETUP); return SETUP; }
  try {
    SETUP = await api("/api/registry/setup");
  } catch (e) {
    SETUP = { offline: true, error: (e.message || String(e)) };
  }
  renderSetup(SETUP);
  return SETUP;
}

async function saveSetup() {
  const u = document.getElementById("su-url");
  const a = document.getElementById("su-api");
  const t = document.getElementById("su-token");
  const p = document.getElementById("su-pool");
  const m = document.getElementById("su-pmode");
  const norm = (v) => {
    let x = (v || "").trim();
    if (x && !/^https?:\/\//i.test(x)) x = "http://" + x.replace(/^\/+/, "");
    return x.replace(/\/+$/, "");
  };
  const body = {
    public_url: norm(u && u.value),
    api_url: norm(a && a.value),
    default_proxy_pool: ((p && p.value) || "").trim(),
    proxy_mode: (m && m.value) === "split" ? "split" : "all",
  };
  const tok = ((t && t.value) || "").trim();
  if (tok) body.token = tok;                     // 留空 = 不改令牌

  const btn = document.getElementById("su-save");
  if (btn) btn.disabled = true;
  try {
    const r = await api("/api/registry/setup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    state.setupEdit = false;
    SETUP = r.setup || null;
    renderSetup(SETUP);
    loadNodes(true);
    loadConn();
    // 保存后再探一次「实际生效地址」：留空走自动探测时，用户看不到会填成什么
    const pr = await probeBoth((SETUP && SETUP.effective_url) || "", (SETUP && SETUP.effective_api_url) || "");
    toast(pr.bad
      ? `已保存，但连通测试没过：${pr.text} —— 别的机器很可能连不上，改完再点保存`
      : `已保存 · ${pr.text}`, pr.bad ? 8000 : 4600);
    if (pr.bad) { state.setupEdit = true; renderSetup(SETUP); }
  } catch (e) {
    toast("保存失败：" + (e.message || e));
    if (btn) btn.disabled = false;
  }
}

async function testSetup() {
  const box = document.getElementById("su-probe");
  let u = ((document.getElementById("su-url") || {}).value || "").trim();
  let a = ((document.getElementById("su-api") || {}).value || "").trim();
  const auto = [];
  if (!u && SETUP && SETUP.effective_url) { u = SETUP.effective_url; auto.push("注册中心"); }
  if (!a && SETUP && SETUP.effective_api_url) { a = SETUP.effective_api_url; auto.push("业务端"); }
  if (box) { box.className = "su-probe"; box.textContent = "正在测试，最多等 4 秒…"; }
  const pr = await probeBoth(u, a);
  if (!box) return;
  box.className = "su-probe " + (pr.bad ? "bad" : "ok");
  box.textContent = pr.text
    + (auto.length ? `（${auto.join("、")}用的是自动探测地址）` : "")
    + (pr.bad ? " —— 这里连不通，别的机器也连不上" : "");
}

$("#reg-setup").addEventListener("click", async (e) => {
  const btn = e.target.closest("button");
  if (!btn) return;
  if (btn.id === "su-save") return saveSetup();
  if (btn.id === "su-test") return testSetup();
  if (btn.id === "su-cancel") { state.setupEdit = false; renderSetup(SETUP); return; }
  if (btn.id === "su-default") {
    ["su-url", "su-api"].forEach(id => { const el = document.getElementById(id); if (el) el.value = ""; });
    return;
  }
  if (btn.id === "su-gen") { const t = document.getElementById("su-token"); if (t) t.value = genToken(); return; }
  if (btn.id === "su-retry") {
    SETUP = null;
    const s = await loadSetup(true);
    if (s && !s.offline) { loadNodes(); toast("注册中心已连上"); }
    else toast("还是连不上，确认 registry_server.py 在运行", 4000);
  }
});

$("#btn-setup-edit").addEventListener("click", async () => {
  state.setupEdit = true;
  await loadSetup(true);
  const box = document.getElementById("reg-setup");
  if (box && !box.hidden) box.scrollIntoView({ behavior: "smooth", block: "center" });
});

let REG = { masked: "", token: "", server: "" };   // 令牌只缓存显示用，不落 localStorage
let REG_TIMER = null;

// 只有停在注册中心页才轮询，切走就停，别让后台标签页一直打接口
function regAutoTick(on) {
  clearInterval(REG_TIMER);
  REG_TIMER = null;
  const box = document.getElementById("reg-auto");
  if (!on || !box || !box.checked) return;
  REG_TIMER = setInterval(() => {
    if (state.view === "registry" && !document.hidden) loadNodes(true);
  }, 8000);
}

async function copyText(t) {
  try { await navigator.clipboard.writeText(t); return true; } catch (e) { /* 非 https 会失败 */ }
  const ta = document.createElement("textarea");
  ta.value = t;
  ta.style.cssText = "position:fixed;left:-9999px;top:0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  ta.remove();
  return ok;
}

// 触发下载：接口回的是 Content-Disposition: attachment，用临时 a 比 location 更稳
function downloadUrl(url) {
  const a = document.createElement("a");
  a.href = url;
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

// 心跳距今多久：节点卡片上「在线 12s」不如「12s 前」直观
function ageText(s) {
  if (s === null || s === undefined || s === "") return "";
  s = Number(s);
  if (!isFinite(s)) return "";
  if (s < 90) return `${Math.round(s)} 秒前`;
  if (s < 5400) return `${Math.round(s / 60)} 分钟前`;
  return `${Math.round(s / 3600)} 小时前`;
}

// 出口从哪来：单独指定 > 共享池分配 > 继承整池。三种说法必须能一眼分清，
// 否则用户改了半天「节点出口」，实际被共享池覆盖了也不知道。
function proxySourceText(it, defPool) {
  const n = it.proxy_count || 0;
  const total = String(defPool || "").split(/[\n,;]/).filter(x => x.trim()).length;
  if (it.proxy_source === "own") return `单独指定 ${n} 条`;
  if (it.proxy_source === "assigned") return `共享池均分 ${n} 条 / 池共 ${total} 条`;
  if (!n) return total ? "未分到出口" : "直连（未配置出口池）";
  return `继承整池 ${n} 条`;
}

function nodeCard(it, defPool) {
  const inherit = (it.inherited || []).includes("proxy_pool");
  const eff = it.effective || {};
  const pd = it.polite_delay === null || it.polite_delay === undefined ? "" : it.polite_delay;
  const hl = it.headless === null || it.headless === undefined ? "" : (it.headless ? "1" : "0");
  const src = it.proxy_source || "default";
  const srcBadge = { own: "单独出口", assigned: "共享池分配", default: "继承默认" }[src] || "继承默认";
  const effTxt = [
    proxySourceText(it, defPool),
    `间隔 ${eff.polite_delay ?? "—"}s`,
    eff.headless ? "无头" : "有窗口",
  ].join(" · ");
  const beat = it.online
    ? (it.age_s === null || it.age_s === undefined ? "在线" : `在线 · 心跳 ${ageText(it.age_s)}`)
    : `失联${it.age_s === null || it.age_s === undefined ? "" : " · 心跳 " + ageText(it.age_s)}`;

  // 注册信息：主机 / 来源 IP / 系统 / 客户端版本 / PID
  const reg = [
    it.host ? `主机 <b>${esc(it.host)}</b>` : "",
    it.ip ? `IP <code>${esc(it.ip)}</code>` : "",
    it.os ? esc(it.os) : "",
    it.version ? `客户端 v${esc(it.version)}` : "",
    it.pid ? `PID ${esc(it.pid)}` : "",
  ].filter(Boolean).join(" · ") || "注册信息待上报（客户端版本过旧）";
  const seen = [
    it.first_seen ? `首次注册 ${dt(it.first_seen)}` : "",
    it.heartbeat_at ? `最后心跳 ${dt(it.heartbeat_at)}` : "",
    it.updated_at ? `配置更新 ${dt(it.updated_at)}` : "",
  ].filter(Boolean).join(" · ");

  // 探针：心跳只说明进程活着，这一行才说明「它能不能真的干活」
  const pb = it.probe || { state: "none" };
  const probeTxt = {
    ok: "正常", degraded: "出口异常", down: "出不了网",
    stale: "数据过期", none: "未探测",
  }[pb.state] || "未探测";
  const probeCls = { ok: "ok", degraded: "warn", down: "bad", stale: "muted", none: "muted" }[pb.state] || "muted";
  const layers = pb.state && pb.state !== "none"
    ? [
        `直连 ${pb.local_ok ? "✓" : "✗"} ${pb.local_ms || 0}ms`,
        `出口 ${pb.exit_ok ? "✓" : "✗"} ${pb.exit_ip ? esc(pb.exit_ip) : "—"} ${pb.exit_ms || 0}ms`,
        `目标站 ${pb.target_ok ? "✓" : "✗"} ${pb.target_ms || 0}ms`,
      ].join(" · ")
    : "还没有探测记录：节点启动后每 5 分钟自检一次";
  const probeAge = pb.age_s === null || pb.age_s === undefined ? "" : ` · ${ageText(pb.age_s)}`;
  const drift = pb.drift
    ? `<div class="cfg-probe drift">⚠ 出口 IP 变化：${esc(pb.prev_ip)} → ${esc(pb.exit_ip)}（同账号跨地区最易触发风控）</div>`
    : "";
  const probeNote = pb.note ? `<div class="cfg-probe-note">${esc(pb.note)}</div>` : "";
  const canProbe = MY_NODE && it.node_id === MY_NODE;
  const probeBtn = canProbe
    ? `<button class="mini-btn cfg-probe-now" type="button" title="立即探测本机网络（约 3~20 秒）">立即探测</button>`
    : `<span class="hint" title="出口在那台机器上，只能由它自己探测">探针由该机器自检</span>`;

  return `<div class="cfg-row ${it.online ? "on" : "off"}" data-node="${esc(it.node_id)}" data-pd="${pd}" data-hl="${hl}">
    <div class="cfg-head">
      <span class="cfg-name ${it.online ? "on" : "off"}"><i class="beat"></i>${esc(it.node_id)}</span>
      <span class="cfg-badge">${it.enabled ? "启用" : "停用"}</span>
      <span class="cfg-badge src-${src}">${srcBadge}</span>
      <label class="check cfg-en-wrap"><input type="checkbox" class="cfg-en" ${it.enabled ? "checked" : ""}/> 领任务</label>
    </div>
    <div class="cfg-reg">${reg}</div>
    <div class="cfg-meta">${beat} · 配置 v${it.version_cfg}${it.current_job ? ` · 正在跑 <code>${esc(it.current_job)}</code>` : ""}${it.running_targets ? ` · 手上 ${it.running_targets} 条链接` : ""}${it.reported_proxy ? ` · 上报出口 ${esc(it.reported_proxy)}` : ""}</div>
    <div class="cfg-meta">${seen}</div>
    <div class="cfg-meta ${probeCls}">探针 <b>${probeTxt}</b> · ${layers}${probeAge}</div>
    ${probeNote}${drift}
    <div class="cfg-eff">生效：${effTxt}${inherit ? "（出口来自服务端分配）" : ""}</div>
    <textarea class="cfg-pool" rows="2" spellcheck="false"
      placeholder="留空 = ${src === "assigned" ? `共享池均分 ${it.proxy_count || 0} 条` : "继承共享池"}（单独填则这台机器只用这里列出的出口）">${esc(it.proxy_pool || "")}</textarea>
    <div class="cfg-actions">
      <button class="mini-btn cfg-detail" type="button" title="这台机器领了多少、最近在跑什么、报过什么错">详情</button>
      <button class="mini-btn cfg-save" type="button">保存</button>
      <button class="mini-btn cfg-reset" type="button">恢复继承</button>
      <button class="mini-btn cfg-cmd" type="button">复制启动命令</button>
      <button class="mini-btn cfg-bundle" type="button">部署包</button>
      ${probeBtn}
      <button class="mini-btn danger cfg-drop" type="button">移除</button>
      <span class="hint cfg-msg">${it.note ? esc(it.note) : "出口：" + proxySourceText(it, defPool)}</span>
    </div>
  </div>`;
}

let LAST_NODES = [];        // 「清理失联」要知道当前哪些是离线的
let MY_NODE = "";           // 本机节点名：只有它自己能探测自己的出口

async function loadNodes(silent) {
  try {
    const n = await api("/api/registry/nodes");
    const el = (id, v) => { const x = $(id); if (x) x.textContent = v; };
    const q = n.queue || {};
    const items = n.items || [];
    LAST_NODES = items;
    const online = items.filter(x => x.online).length;
    const offline = items.length - online;
    const ex = n.exits || {};
    const pool = n.pool || {};
    const entries = pool.entries || [];
    const defPool = (n.defaults || {}).proxy_pool || "";
    const split = pool.mode === "split";
    const byProxy = pool.by_proxy || {};

    // 「运行模式」讲的是这台机器参不参与采集。集群下先说分发，
    // 因为用户关心的是「活分给谁了」，不是「本进程是什么模式」。
    el("#n-mode", isCluster()
      ? (n.mode === "external" ? "分发模式（这台机器只入队）"
                               : "混合（本机也领任务，另有节点分担）")
      : "单进程（页面与采集同进程）");
    el("#n-id", n.current_node || "—");
    MY_NODE = n.current_node || "";
    el("#n-exits", ex.mode === "pool"
      ? `${ex.size} 个出口 · 可用 ${ex.healthy} · 当前 ${ex.current}`
      : ex.mode === "single" ? `单出口 ${ex.current}` : "直连（未配代理）");
    el("#n-queue", `排队 ${q.queued || 0} · 运行 ${q.running || 0}`);
    el("#reg-count", `${items.length} 台注册 · ${online} 台在线` + (offline ? ` · ${offline} 台失联` : ""));
    el("#reg-lease", `心跳超过 ${n.lease_min ?? 3} 分钟未更新即判失联`);

    $("#reg-kpis").innerHTML = [
      ["在线节点", `${online}<small> / ${items.length}</small>`, online ? "有机器可以领任务" : "没有机器在领任务", online ? "ok" : "warn"],
      ["排队任务", fmt(q.queued || 0), q.running ? `正在跑 ${q.running} 个` : "当前空闲", q.queued ? "warn" : ""],
      ["共享出口池", entries.length ? `${entries.length}<small> 条</small>` : "未配置",
        entries.length ? (split ? `均分给 ${Object.keys(pool.assignment || {}).length} 台` : "整池下发") : "节点走直连",
        entries.length ? "" : "warn"],
      ["运行模式", isCluster() ? "分发" : "单进程",
        isCluster() ? `${online} 台分担任务` : "页面兼做执行器", ""],
    ].map(([l, v, f, cls]) => `<div class="kpi ${cls}"><div class="k-label">${l}</div>
      <div class="k-value">${v}</div><div class="k-foot">${f}</div></div>`).join("");

    REG.masked = n.token_masked || "未配置";
    REG.server = n.server || "";
    el("#r-server", n.server || "—");
    el("#r-api", n.api || "—");
    const rowApi = $("#row-api");
    if (rowApi) rowApi.hidden = true;   // 领任务和注册同走节点接口，业务端地址不再单独展示
    el("#r-token", REG.token || REG.masked);
    el("#r-default", entries.length
      ? `${entries.length} 条 · ${split ? "按节点均分" : "整池下发"}`
      : "未设置（新节点默认直连）");

    const open = document.getElementById("r-open");
    if (open) {
      open.href = n.server ? n.server.replace(/\/+$/, "") + "/" : "#";
      open.title = n.server ? `打开注册中心自身的状态页 ${n.server}` : "注册中心地址未配置";
    }

    // 自动刷新时如果正在编辑某个节点的出口，就别把这行重绘掉
    const editing = document.activeElement && document.activeElement.closest
      && document.activeElement.closest(".cfg-row");
    if (!(silent && editing)) {
      const noNode = (q.queued || 0) > 0 && !online;
      const warn = noNode
        ? '<div class="reg-warn">有任务在排队，但没有在线节点 —— 在任意一台机器上启动 <code>python agent.py</code></div>'
        : "";
      $("#n-list").innerHTML = warn + (items.map(it => nodeCard(it, defPool)).join("")
        || `<div class="reg-empty"><b>还没有节点注册</b>
            <span>节点第一次启动时就会自动出现在这里。右边已备好接入地址、令牌和启动命令。</span></div>`);

      const poolRows = (ex.exits || []).filter(e => e.url).map(e =>
        `<div class="kv"><span>出口 ${esc(e.exit)}</span><b>成功 ${e.ok} / 失败 ${e.fail}`
        + (e.cooldown_s ? ` · 冷却 ${e.cooldown_s}s` : "")
        + (e.last_error ? ` · ${esc(e.last_error)}` : "") + "</b></div>");
      $("#reg-exits").innerHTML = poolRows.join("")
        || '<div class="hint" style="padding:8px 0">没有配置出口池，所有节点都走直连。</div>';
      renderPool(pool, entries, byProxy, split);
    }
    return n;
  } catch (e) {
    $("#n-list").innerHTML = '<div class="reg-warn">读取注册中心失败：'
      + esc(e.message || e) + " —— 检查服务是否还在运行。</div>";
    return null;
  }
}

// 共享出口池：谁分到了哪条。均分模式下「共用」要显式标出来，
// 因为那正好是最容易被风控的用法。
function renderPool(pool, entries, byProxy, split) {
  if (!entries || !entries.length) {
    $("#reg-pool-mode").textContent = "未配置";
    $("#reg-pool").innerHTML = '<div class="hint" style="padding:4px 0">还没有共享出口池。'
      + '可以点「修改地址 / 令牌 / 出口池」统一填，也可以给单台机器单独指定。</div>';
    return;
  }
  $("#reg-pool-mode").textContent = split ? `按节点均分 · ${entries.length} 条` : `整池下发 · ${entries.length} 条`;
  const rows = entries.map(p => {
    const who = (byProxy || {})[p] || [];
    const label = split
      ? (who.length ? who.map(esc).join("、") : '<span class="off">未分配</span>')
      : '<span class="off">全部节点</span>';
    return `<div class="pool-row"><code>${esc(p)}</code><span>${label}`
      + (split && who.length > 1 ? ' <i class="pool-share">共用</i>' : "") + "</span></div>";
  }).join("");
  const tip = split
    ? '<div class="hint" style="padding:4px 0 8px">每个出口只给一台机器；出口少于机器时循环共用。</div>'
    : '<div class="hint" style="padding:4px 0 8px">同一批出口下发给每台机器，各节点自己轮换。</div>';
  $("#reg-pool").innerHTML = tip + rows;
}

/* ------------------------------------------------------------ 节点下钻
   管理端永远打不开客户端的 8791（那只绑回环），所以「这台机器刚才在干嘛」
   只能由服务端用库里的租约、日志和探针记录来回答——数据早就有，缺的是入口。 */
async function openNode(nid) {
  $("#n-drawer").hidden = false;
  $("#n-mask").hidden = false;
  $("#nd-title").textContent = nid;
  $("#nd-sub").textContent = "读取中…";
  $("#nd-body").innerHTML = `<div class="empty">加载中…</div>`;

  let d;
  try {
    d = await api(`/api/nodes/${encodeURIComponent(nid)}/detail`);
  } catch (e) {
    $("#nd-body").innerHTML = `<div class="empty">读取失败：${esc(e.message || e)}</div>`;
    return;
  }
  const n = d.node || {}, st = d.stats || {};
  const online = !!n.online;
  $("#nd-sub").textContent = [online ? "在线" : "已失联", n.host || "", n.os || "",
    n.version ? "客户端 v" + n.version : ""].filter(Boolean).join(" · ") || "—";

  const kv = (k, v) => `<div class="kv"><span>${k}</span><b>${v}</b></div>`;
  const beat = n.age_s === null || n.age_s === undefined ? "—" : ageText(n.age_s);

  const head = `<div class="nd-stat">
      <div><b>${st.targets || 0}</b><span>累计领到</span></div>
      <div><b>${st.done || 0}</b><span>跑完</span></div>
      <div><b class="${st.failed ? "bad" : ""}">${st.failed || 0}</b><span>失败</span></div>
      <div><b>${st.running || 0}</b><span>在跑</span></div>
      <div><b>${st.jobs || 0}</b><span>参与任务</span></div>
    </div>`;

  const info = `<div class="panel nd-panel">
      <div class="panel-head"><h2>状态</h2></div>
      ${kv("心跳", esc(beat) + (online ? "" : "（超过租期，手上的链接已被回收）"))}
      ${kv("当前任务", n.current_job ? `<code>${esc(n.current_job)}</code>` : "空闲")}
      ${kv("出口", n.reported_proxy ? esc(n.reported_proxy) : "直连")}
      ${kv("IP / PID", `${esc(n.ip || "—")} / ${n.pid || "—"}`)}
      ${kv("首次注册", dt(n.first_seen))}
    </div>`;

  const jobs = (d.jobs || []).length
    ? `<div class="panel nd-panel"><div class="panel-head"><h2>参与的任务</h2>
         <span class="hint">只算这台机器自己那一份</span></div>
       ${d.jobs.map(j => `<div class="nd-job">
          <div class="nd-job-head"><code>${esc(j.job_id)}</code>
            <span class="pill ${esc(j.status)}">${esc(j.status)}</span></div>
          <div class="nd-job-meta">${j.done}/${j.total} · 失败 ${j.failed}${j.running ? ` · 在跑 ${j.running}` : ""}</div>
          <div class="shard-track"><div class="shard-fill" style="width:${
            j.total ? (j.done / j.total * 100).toFixed(1) : 0}%"></div></div>
        </div>`).join("")}</div>`
    : `<div class="panel nd-panel"><div class="panel-head"><h2>参与的任务</h2></div>
       <div class="empty">还没领过任务。任务由节点自动领取，不用手工派。</div></div>`;

  const probes = (d.probes || []).slice(0, 6).map(p => `<div class="nd-probe ${esc(p.verdict)}">
      <span>${esc(ts(p.ts))}</span>
      <b>${p.verdict === "ok" ? "正常" : p.verdict === "degraded" ? "出口异常" : "出不了网"}</b>
      <span>${esc(p.exit_ip || "—")}</span>
    </div>`).join("") || `<div class="empty">还没有探测记录</div>`;

  const logs = (d.logs || []).slice(-60).map(l => `<div class="lv-${esc(l.level)}">
      <b>${(l.ts || "").slice(11)}</b> ${esc(l.message)}</div>`).join("")
    || `<div class="log-empty">这台机器还没写过日志</div>`;

  $("#nd-body").innerHTML = head + info + jobs
    + `<div class="panel nd-panel"><div class="panel-head"><h2>最近探测</h2>
        <span class="hint">心跳只说明进程活着</span></div>${probes}</div>`
    + `<div class="panel nd-panel"><div class="panel-head"><h2>这台机器的日志</h2>
        <span class="hint">最近 60 条，跨任务</span></div>
       <div class="log nd-log">${logs}</div></div>`;
}

function closeNode() {
  $("#n-drawer").hidden = true;
  $("#n-mask").hidden = true;
}
$("#nd-close").addEventListener("click", closeNode);
$("#n-mask").addEventListener("click", closeNode);

// 卡片里的按钮用事件委托，避免每次重绘都重复绑定
$("#n-list").addEventListener("click", async (e) => {
  const btn = e.target.closest("button");
  const row = btn && btn.closest(".cfg-row");
  if (!btn || !row) return;
  const node = row.dataset.node;
  const poolEl = row.querySelector(".cfg-pool");
  const enEl = row.querySelector(".cfg-en");

  if (btn.classList.contains("cfg-detail")) {
    openNode(node);
    return;
  }

  if (btn.classList.contains("cfg-save")) {
    btn.disabled = true;
    try {
      const r = await api("/api/registry/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          node_id: node,
          proxy_pool: poolEl.value.trim(),
          enabled: enEl.checked,
          polite_delay: row.dataset.pd === "" ? null : +row.dataset.pd,
          headless: row.dataset.hl === "" ? null : row.dataset.hl === "1",
        }),
      });
      toast(`${node} 已保存（v${r.version}），节点 15 秒内生效`, 3600);
      loadNodes();
    } catch (err) {
      toast("保存失败：" + (err.message || err));
    } finally {
      btn.disabled = false;
    }
    return;
  }

  if (btn.classList.contains("cfg-reset")) {
    try {
      const r = await api("/api/registry/config/" + encodeURIComponent(node), { method: "DELETE" });
      toast(`${node} 已恢复继承（v${r.version}）`);
      loadNodes();
    } catch (err) {
      toast("恢复失败：" + (err.message || err));
    }
    return;
  }

  if (btn.classList.contains("cfg-cmd")) {
    try {
      const r = await api("/api/registry/command?node_id=" + encodeURIComponent(node));
      const ok = await copyText(r.command);
      toast(ok ? "启动命令已复制，粘到新机器执行即可" : r.command, ok ? 3200 : 12000);
    } catch (err) {
      toast("生成命令失败：" + (err.message || err));
    }
    return;
  }

  // 立即探测：只有本机节点能探自己（出口在那台机器上），按钮也只在它卡片上出现。
  // 探测最坏 20 秒，期间按钮转圈并禁用，避免连点堆出一串请求。
  if (btn.classList.contains("cfg-probe-now")) {
    const old = btn.textContent;
    btn.disabled = true;
    btn.textContent = "探测中…";
    try {
      const r = await api(`/api/nodes/${encodeURIComponent(node)}/probe`, { method: "POST" });
      const res = r.result || {};
      const msg = res.verdict === "ok"
        ? `网络正常 · 出口 ${(res.exit || {}).ip || "—"} ${(res.exit || {}).ms || 0}ms`
        : `${res.verdict === "down" ? "出不了网" : "出口异常"}：${res.note || ""}`;
      toast(msg + (r.drift ? ` · ${r.drift}` : ""), res.verdict === "ok" ? 4200 : 9000);
      loadNodes(true);
    } catch (err) {
      toast("探测失败：" + (err.message || err), 9000);
    } finally {
      btn.disabled = false;
      btn.textContent = old;
    }
    return;
  }

  // 一键部署包：源码 + 预填 node.json + 双击就开的 bat，解压即可用
  if (btn.classList.contains("cfg-bundle")) {
    downloadUrl("/api/nodes/" + encodeURIComponent(node) + "/bundle");
    toast(`${node} 的接入包开始下载：解压 → pip install -r requirements.txt → 双击启动`, 6000);
    return;
  }

  // 移除：只删注册痕迹和配置，作品/任务一概不动，顶多重新注册一次
  if (btn.classList.contains("cfg-drop")) {
    if (!confirm(`从注册中心移除 ${node}？\n\n只删除注册记录与配置，已抓的作品和任务不受影响。`)) return;
    try {
      await api("/api/registry/nodes/" + encodeURIComponent(node), { method: "DELETE" });
      toast(`${node} 已移除`);
      loadNodes();
    } catch (err) {
      toast("移除失败：" + (err.message || err));
    }
  }
});

// 一键清理：只清失联的，在线的绝不动（在线节点删了也会因心跳自己回来，没意义）
$("#btn-drop-off").addEventListener("click", async () => {
  const off = LAST_NODES.filter(x => !x.online);
  if (!off.length) { toast("没有失联节点"); return; }
  if (!confirm(`清理 ${off.length} 台失联节点？\n\n${off.map(x => x.node_id).join("\n")}\n\n只删注册记录与配置，已抓数据不受影响。`)) return;
  let ok = 0;
  for (const x of off) {
    try {
      await api("/api/registry/nodes/" + encodeURIComponent(x.node_id), { method: "DELETE" });
      ok++;
    } catch (e) { /* 单台失败不阻塞其它，最后统一报数 */ }
  }
  toast(`已清理 ${ok} / ${off.length} 台失联节点`);
  loadNodes();
});

$("#btn-token-show").addEventListener("click", async () => {
  if (REG.token) {                       // 已经是明文 → 收起
    REG.token = "";
    $("#r-token").textContent = REG.masked;
    $("#btn-token-show").textContent = "显示";
    return;
  }
  try {
    const r = await api("/api/registry/token");
    if (r.masked) {                       // 远程打开页面时后端只给掩码
      $("#r-token").textContent = r.token || "未配置";
      toast(r.hint || "远程访问只显示掩码，请在服务端本机打开页面复制", 5200);
      return;
    }
    REG.token = r.token || "";
    $("#r-token").textContent = REG.token || "未配置";
    $("#btn-token-show").textContent = "隐藏";
  } catch (e) {
    toast("读取令牌失败：" + (e.message || e));
  }
});

$("#btn-token-copy").addEventListener("click", async () => {
  try {
    if (!REG.token) {
      const r = await api("/api/registry/token");
      if (r.masked) {
        toast("远程访问只显示掩码；要复制完整令牌，请在服务端本机打开页面", 5200);
        return;
      }
      REG.token = r.token || "";
    }
    const ok = await copyText(REG.token);
    toast(ok ? "令牌已复制" : "复制失败，请点『显示』后手动选中", 3000);
  } catch (e) {
    toast("复制失败：" + (e.message || e));
  }
});

async function loadSettings() {
  // 设置读取失败也要继续刷下面三块，否则一个接口挂了整页空白
  try {
    const s = await api("/api/settings");
    $("#s-proxy").value = s.proxy || "";
    $("#s-proxy-pool").value = s.proxy_pool || "";
    $("#s-delay").value = s.polite_delay ?? 25;
    $("#s-headless").checked = !!s.headless;
    $("#s-ig").textContent = s.has_ig_login ? "已登录（" + s.ig_sessionid_masked + "）" : "未登录";
    $("#s-tt").textContent = s.sessions.tiktok_cookies ? "已登录" : "未登录";
    $("#s-out").textContent = s.out_dir;
    const st = await api("/api/stats");
    $("#s-disk").textContent = bytes(st.disk ? st.disk.bytes : 0);
  } catch (e) {
    $("#s-out").textContent = "读取失败：" + (e.message || e);
    reportError("读取设置失败：" + (e.message || e));
  }
  $("#s-build").textContent = "前端 v" + BUILD;
  loadAuthState();
  loadHealth();
  loadOss();
}

// 管理端登录态：只显示「要不要登录 / 多久免登录」，不显示任何密码信息
async function loadAuthState() {
  try {
    const a = await api("/api/auth/state");
    $("#a-state").textContent = a.enabled
      ? `已开启 · 登录后 ${a.session_days} 天免登录`
      : "已关闭（AUTH=off）";
  } catch (e) {
    $("#a-state").textContent = "状态未知";
  }
}

$("#btn-pw").addEventListener("click", async () => {
  const old = $("#a-old").value;
  const nw = $("#a-new").value;
  if (!nw || nw.length < 8) { toast("新密码至少 8 位"); return; }
  const btn = $("#btn-pw");
  btn.disabled = true;
  try {
    await api("/api/auth/password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ old, new: nw }),
    });
    toast("密码已更新，请用新密码重新登录", 5000);
    setTimeout(() => { location.href = "/login"; }, 1200);
  } catch (e) {
    toast("改密码失败：" + (e.message || e), 6000);
  } finally {
    btn.disabled = false;
  }
});

$("#reg-auto").addEventListener("change", () => regAutoTick(state.view === "registry"));

// 「加一台机器」：没填名字就按 win-02、win-03 顺延，生成命令直接进剪贴板
$("#btn-add-node").addEventListener("click", async () => {
  const box = document.getElementById("reg-new-id");
  let name = (box && box.value.trim()) || "";
  const n = await loadNodes(true);
  if (!name) {
    const used = new Set(((n && n.items) || []).map(x => x.node_id));
    let i = 2;
    while (used.has("win-0" + i) || used.has("win-" + i)) i++;
    name = "win-0" + i;
  }
  try {
    const r = await api("/api/registry/command?node_id=" + encodeURIComponent(name));
    const ok = await copyText(r.command);
    if (box) box.value = "";
    toast(ok ? `已复制 ${name} 的启动命令，粘到新机器执行即可` : r.command, ok ? 4200 : 16000);
  } catch (e) {
    toast("生成命令失败：" + (e.message || e));
  }
});

// 一键部署包：新机器连节点名都还没定，所以先起个名字再打包
$("#btn-bundle-new").addEventListener("click", async () => {
  const box = document.getElementById("reg-new-id");
  let name = (box && box.value.trim()) || "";
  if (!name) {
    const n = await loadNodes(true);
    const used = new Set(((n && n.items) || []).map(x => x.node_id));
    let i = 2;
    while (used.has("win-0" + i) || used.has("win-" + i)) i++;
    name = "win-0" + i;
  }
  if (!/^[A-Za-z0-9_.-]{1,60}$/.test(name)) {
    return toast("节点名只能用字母、数字、下划线、点和短横线");
  }
  downloadUrl("/api/nodes/" + encodeURIComponent(name) + "/bundle");
  if (box) box.value = "";
  toast(`已生成 ${name} 的接入包：解压 → pip install -r requirements.txt → 双击「启动 ${name}.bat」`, 7000);
});

$("#btn-nodes").addEventListener("click", async () => {  const n = await loadNodes();
  toast(n ? `节点 ${n.items.filter(x => x.online).length} 个在线，排队 ${n.queue.queued} 个任务`
          : "读取节点状态失败");
});

$("#btn-health").addEventListener("click", async () => {
  const h = await loadHealth();
  toast(h ? (h.ok ? "服务正常" : "发现异常，详见 out/logs/app.log") : "服务未响应");
});

$("#btn-oss-probe").addEventListener("click", async () => {
  toast("正在检测 OSS 连通性…", 4000);
  try {
    const r = await api("/api/oss/probe", { method: "POST" });
    toast(r.ok ? `连通正常（写入 ${r.bytes} 字节并已删除）` : "不通：" + (r.error || "未知原因"), 7000);
  } catch (e) { toast("检测失败：" + e.message); }
});

$("#btn-oss-backup").addEventListener("click", async () => {
  const btn = $("#btn-oss-backup");
  btn.disabled = true;
  try {
    const r = await api("/api/oss/backup?limit=20", { method: "POST" });
    toast(r.status === "started" ? `已开始备份，待备份 ${r.pending} 个`
      : r.status === "busy" ? "上一批还在传" : (r.note || r.status));
    let n = 0;
    const timer = setInterval(async () => {
      const o = await loadOss();
      if (!o || !o.batch.running || ++n > 120) {
        clearInterval(timer);
        btn.disabled = false;
        loadHealth();
      }
    }, 1500);
  } catch (e) { toast("启动失败：" + e.message); btn.disabled = false; }
});
$("#btn-save-settings").addEventListener("click", async () => {
  try {
    await api("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        proxy: $("#s-proxy").value.trim(),
        proxy_pool: $("#s-proxy-pool").value.trim(),
        polite_delay: +$("#s-delay").value || 0,
        headless: $("#s-headless").checked,
      }),
    });
    toast("已保存，下个任务生效");
    loadSettings();
    refreshStatus();
  } catch (e) { toast("保存失败：" + e.message); }
});
$$("[data-login]").forEach(b => b.addEventListener("click", async () => {
  try {
    const mode = b.dataset.mode || "login";
    const r = await api(`/api/login/${b.dataset.login}?mode=${mode}`, { method: "POST" });
    toast(r.note || "已打开登录窗口", 6000);
  } catch (e) { toast(e.message); }
}));

/* ------------------------------------------------------------ 状态灯 */
async function refreshStatus() {
  // 集群形态下管理端自己没有出口、也没有采集登录态，侧栏那两行由 applyForm 统一写
  if (isCluster()) return;
  try {
    const s = await api("/api/settings");
    const dp = $("#dot-proxy"), tp = $("#txt-proxy");
    const ex = s.exits || {};
    if (ex.mode === "pool") {
      dp.className = "dot ok";
      tp.textContent = `出口池 ${ex.size} 个（可用 ${ex.healthy}）`;
    } else if (s.proxy) {
      dp.className = "dot ok";
      tp.textContent = "代理 " + s.proxy.replace(/^https?:\/\//, "").replace(/\/\/.*@/, "//***@");
    } else {
      dp.className = "dot";
      tp.textContent = "直连（TUN / 系统代理）";
    }
    const di = $("#dot-ig"), ti = $("#txt-ig");
    if (s.has_ig_login) { di.className = "dot ok"; ti.textContent = "Instagram 已登录"; }
    else { di.className = "dot warn"; ti.textContent = "Instagram 未登录"; }
  } catch (e) {}
}

/* ------------------------------------------------------------ 启动 */
$("#conn-pill").addEventListener("click", () => go("registry"));

(async function boot() {
  // 先定形态再渲染，否则集群下会先闪一下「本机」文案再跳成「分发」
  await loadMeta();
  refreshStatus();
  loadConn();
  setInterval(loadConn, 15000);
  const hash = (location.hash || "").replace("#/", "");
  go(TITLES[hash] ? hash : "dashboard");
  try {
    // 刷新页面后若还有任务在跑，自动接上日志流
    const jobs = await api("/api/jobs?limit=5");
    const live = jobs.items.find(j => j.status === "running" || j.status === "queued");
    if (live) { go("collect"); watchJob(live.id); }
  } catch (e) {}
})();
