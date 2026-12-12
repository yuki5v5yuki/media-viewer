"use strict";
/* メディアビューア（画面側）。外部のものは何も読み込まない。 */

const $ = (s) => document.querySelector(s);
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
};
/* Media Viewer.app（ネイティブの窓）の中で動いているか。窓とはこれでやり取りする */
const NATIVE = !!(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.mv);
const native = (msg) => NATIVE ? window.webkit.messageHandlers.mv.postMessage(msg) : Promise.resolve(null);
const PARAMS = new URLSearchParams(location.search);
const URL_ROOT = PARAMS.get("root");
const rootUrl = (root) => "/?root=" + encodeURIComponent(root);

const api = async (path, body) => {
  const opt = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  let r;
  try {
    r = await fetch(path, opt);
  } catch (e) {
    throw new Error(NATIVE
      ? "ビューアの裏方（サーバー）につながりません。Media Viewer を一度終了（⌘Q）して開き直してください。"
      : "ビューアの裏方（サーバー）につながりません。止まっているかもしれないので、Media Viewer.app をもう一度ダブルクリックしてください。");
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
};

let LIB = null;        // サーバーからの一覧
let ITEMS = [];        // 通しの一覧 {i,name,kind,w,h,cloud,ch}
let CHAPS = [];        // {title, name, path, depth, first, count, cloud}
let cur = 0;           // いま見ている通し番号
let curFrac = 0;       // 縦読みで、その画像のどのあたりか (0..1)
let mode = "scroll";
let prefs = {};
let pageEls = [];      // 縦読みの各ページ要素
let chapEls = [];
let tocEls = [];
let defaultAspect = 1.414;
const pendingCloud = new Set();

/* ------------------------------------------------------------ 起動 */

async function boot() {
  let data;
  try {
    if (PARAMS.has("start")) data = { root: null, ...(await api("/api/recent")) };
    else data = await api("/api/library" + (URL_ROOT ? "?root=" + encodeURIComponent(URL_ROOT) : ""));
  } catch (e) {
    showStart("サーバーにつながりません。アプリをもう一度開いてください。");
    native({ action: "root", root: null }).catch(() => {});
    return;
  }
  if (!data.root) {
    showStart(data.error || "", data.recent);
    native({ action: "root", root: null }).catch(() => {});
    return;
  }
  LIB = data;
  if (URL_ROOT !== LIB.root) history.replaceState(null, "", rootUrl(LIB.root));
  prefs = data.prefs || {};
  buildModel();
  $("#start").hidden = true;
  $("#app").hidden = false;
  document.title = baseName(LIB.root) + " — メディアビューア";
  $("#rootName").textContent = baseName(LIB.root);
  $("#rootName").title = LIB.root;
  applyPrefs();
  buildToc();
  buildScroll();
  const st = data.state || {};
  cur = Math.min(Math.max(0, st.index || 0), Math.max(0, ITEMS.length - 1));
  curFrac = st.frac || 0;
  setMode(st.mode === "single" ? "single" : "scroll", true);
  native({ action: "root", root: LIB.root, index: cur, total: ITEMS.length }).catch(() => {});
  if (cur > 0 || curFrac > 0) toast(`前回の続き（${cur + 1} 枚目）から`);
}

function showStart(msg, recent) {
  $("#app").hidden = true;
  $("#start").hidden = false;
  $("#startMsg").textContent = msg || "";
  const ul = $("#recent");
  ul.innerHTML = "";
  (recent || []).forEach((r) => {
    const li = el("li");
    li.append(el("div", null, baseName(r.root)));
    const sub = r.total ? `　${r.index + 1} / ${r.total} 枚目まで` : "";
    li.append(el("div", "rp", r.root + sub));
    li.onclick = () => openRoot(r.root);
    ul.append(li);
  });
  $("#recentTitle").hidden = !(recent && recent.length);
}

async function openRoot(root) {
  $("#startMsg").textContent = "読み込み中…";
  try {
    if (NATIVE) {  // 窓側で開く（同じ作品の窓があればそれを前に出す）
      const r = await native({ action: "open", root });
      $("#startMsg").textContent = (r && r.error) || "";
      return;
    }
    const r = await api("/api/open", { root });
    location.href = rootUrl(r.root);
  } catch (e) {
    $("#startMsg").textContent = e.message;
  }
}

async function chooseFolder() {
  if (NATIVE) {  // 窓側の「開く…」（⌘O と同じ）
    $("#startMsg").textContent = "";
    native({ action: "choose" }).catch(() => {});
    return;
  }
  $("#startMsg").textContent = "フォルダを選ぶ画面を出しています…（ほかのウィンドウの後ろに出ることがあります）";
  try {
    const r = await api("/api/choose", { root: LIB && LIB.root });
    if (r.ok) location.href = rootUrl(r.root);
    else $("#startMsg").textContent = r.error || (r.cancelled ? "キャンセルしました。" : "");
    if (r.error && !$("#app").hidden) toast(r.error);
  } catch (e) {
    $("#startMsg").textContent = e.message;
    toast(e.message);
  }
}

function baseName(p) { return (p || "").replace(/\/+$/, "").split("/").pop(); }

function buildModel() {
  ITEMS = []; CHAPS = [];
  const aspects = [];
  LIB.chapters.forEach((c, ci) => {
    const first = ITEMS.length;
    let cloud = 0;
    c.items.forEach(([i, name, kind, w, h, cl]) => {
      ITEMS.push({ i, name, kind, w, h, cloud: !!cl, ch: ci });
      if (cl) cloud++;
      if (w && h) aspects.push(h / w);
    });
    CHAPS.push({ title: c.title, name: c.name, path: c.path, depth: c.depth, first, count: c.items.length, cloud });
  });
  if (aspects.length) {
    aspects.sort((a, b) => a - b);
    defaultAspect = aspects[Math.floor(aspects.length / 2)];
  }
}

function mediaUrl(it, w) {
  return `/media/${LIB.gen}/${it.i}` + (w ? `?w=${w}` : "");
}

/* ------------------------------------------------------------ 目次 */

function buildToc() {
  const ol = $("#tocList");
  ol.innerHTML = "";
  tocEls = CHAPS.map((c, ci) => {
    const li = el("li");
    const th = el("div", "thumb");
    const meta = el("div", "tmeta");
    meta.append(el("div", "tname", c.name));
    const sub = `${c.count}枚` + (c.cloud ? `・☁未DL ${c.cloud}` : "") +
      (c.depth > 0 ? `・${c.path.split("/").slice(0, -1).join(" / ")}` : "");
    meta.append(el("div", "tsub", sub));
    li.title = c.title;
    if (c.depth) li.style.paddingLeft = 10 + c.depth * 12 + "px";
    const ord = el("div", "ord");
    const up = el("button", null, "▲"), dn = el("button", null, "▼");
    up.onclick = (e) => { e.stopPropagation(); moveToc(li, -1); };
    dn.onclick = (e) => { e.stopPropagation(); moveToc(li, 1); };
    ord.append(up, dn);
    li.append(ord, th, meta);
    li.dataset.path = c.path;
    li.onclick = () => { if (!$("#toc").classList.contains("ordering")) goTo(c.first, 0, true); };
    ol.append(li);
    return li;
  });
  // 目次のサムネイルは見えたものだけ読む
  const io = new IntersectionObserver((ents) => {
    ents.forEach((en) => {
      if (!en.isIntersecting) return;
      const ci = tocEls.indexOf(en.target);
      io.unobserve(en.target);
      const c = CHAPS[ci];
      const it = ITEMS.slice(c.first, c.first + c.count).find((x) => !x.cloud && x.kind === "image");
      if (it) en.target.querySelector(".thumb").style.backgroundImage = `url("${mediaUrl(it, 240)}")`;
    });
  }, { root: $("#tocList"), rootMargin: "200px" });
  tocEls.forEach((li) => io.observe(li));
}

function moveToc(li, d) {
  const sib = d < 0 ? li.previousElementSibling : li.nextElementSibling;
  if (!sib) return;
  if (d < 0) sib.before(li); else sib.after(li);
  li.scrollIntoView({ block: "nearest" });
}

function startOrdering(on) {
  $("#toc").classList.toggle("ordering", on);
  $("#orderBar").hidden = !on;
  $("#orderBtn").hidden = on;
  if (!on) buildToc();
}

async function saveOrder(reset) {
  const order = reset ? null : [...$("#tocList").children].map((li) => li.dataset.path);
  await api("/api/order", { root: LIB.root, order });
  await saveState(true);
  location.reload();
}

/* ------------------------------------------------------------ 縦読み */

let nearIO = null, farIO = null;

function buildScroll() {
  const main = $("#scroll");
  main.innerHTML = "";
  pageEls = new Array(ITEMS.length);
  chapEls = [];
  const frag = document.createDocumentFragment();
  CHAPS.forEach((c, ci) => {
    const h = el("div", "chap");
    h.append(el("h2", null, c.title));
    h.append(el("span", "cnt", `${c.count}枚` + (c.cloud ? `（☁ 未ダウンロード ${c.cloud}）` : "")));
    h.dataset.ch = ci;
    chapEls.push(h);
    frag.append(h);
    for (let k = c.first; k < c.first + c.count; k++) {
      const it = ITEMS[k];
      const d = el("div", "pg");
      d.dataset.k = k;
      setAspect(d, it);
      if (it.cloud) markCloud(d, it);
      pageEls[k] = d;
      frag.append(d);
    }
  });
  main.append(frag);

  nearIO && nearIO.disconnect();
  farIO && farIO.disconnect();
  nearIO = new IntersectionObserver((ents) => {
    ents.forEach((en) => { if (en.isIntersecting) loadPage(+en.target.dataset.k); });
  }, { rootMargin: "150% 0px 250% 0px" });
  farIO = new IntersectionObserver((ents) => {
    ents.forEach((en) => { if (!en.isIntersecting) unloadPage(+en.target.dataset.k); });
  }, { rootMargin: "800% 0px 800% 0px" });
  pageEls.forEach((d) => { nearIO.observe(d); farIO.observe(d); });
}

function setAspect(d, it) {
  const ratio = it.w && it.h ? it.h / it.w : (it.kind === "video" ? 9 / 16 : defaultAspect);
  d.style.aspectRatio = `1 / ${ratio}`;
}

function markCloud(d, it) {
  d.classList.add("cloud");
  let ph = d.querySelector(".ph");
  if (!ph) { ph = el("div", "ph"); d.append(ph); }
  ph.innerHTML = "";
  ph.append(el("div", null, "☁ iCloud にだけあるファイルです（まだこのMacにありません）"));
  ph.append(el("div", null, "近くまで来たら自動でダウンロードします…"));
  ph.append(el("div", "fname", it.name));
}

function colPixelWidth() {
  const w = Math.min(prefs.width || 900, $("#scroll").clientWidth || window.innerWidth);
  return Math.round(w * (window.devicePixelRatio || 1));
}

function loadPage(k) {
  const d = pageEls[k], it = ITEMS[k];
  if (!d || d.dataset.loaded) return;
  if (it.cloud) { requestCloud(k); return; }
  d.dataset.loaded = "1";
  if (it.kind === "video") {
    const v = el("video");
    v.controls = true; v.preload = "metadata"; v.playsInline = true;
    v.src = mediaUrl(it);
    v.onloadedmetadata = () => {
      if (v.videoWidth) { it.w = v.videoWidth; it.h = v.videoHeight; keepAnchor(() => setAspect(d, it)); }
    };
    d.append(v);
    return;
  }
  const img = el("img");
  img.decoding = "async";
  img.alt = it.name;
  img.onload = () => {
    if (!it.w && img.naturalWidth) {
      it.w = img.naturalWidth; it.h = img.naturalHeight;
      keepAnchor(() => setAspect(d, it));
    }
  };
  img.onerror = () => { delete d.dataset.loaded; img.remove(); checkMissing(k); };
  img.src = mediaUrl(it, colPixelWidth());
  d.append(img);
}

function unloadPage(k) {
  const d = pageEls[k];
  if (!d || !d.dataset.loaded) return;
  const m = d.querySelector("img,video");
  if (m && !(m.tagName === "VIDEO" && !m.paused)) {
    m.removeAttribute("src");
    m.remove();
    delete d.dataset.loaded;
  }
}

/* ページの高さが変わっても、見ている位置がずれないようにする */
function keepAnchor(fn) {
  if (mode !== "scroll") { fn(); return; }
  const a = pageEls[cur];
  const before = a ? a.getBoundingClientRect().top : 0;
  fn();
  if (a) {
    const after = a.getBoundingClientRect().top;
    if (Math.abs(after - before) > 0.5) window.scrollBy(0, after - before);
  }
}

/* ------------------------------------------------------------ iCloud */

function requestCloud(k) {
  if (pendingCloud.has(k)) return;
  pendingCloud.add(k);
  fetch(mediaUrl(ITEMS[k]) + "?dl=1", { method: "HEAD" }).catch(() => {});
  scheduleCloudPoll();
}

async function checkMissing(k) {
  // 読めなかった: 見ている間に iCloud へ戻された可能性
  try {
    const r = await api(`/api/cloud?gen=${LIB.gen}&ids=${ITEMS[k].i}`);
    const v = r[ITEMS[k].i];
    if (v === 1) {
      ITEMS[k].cloud = true;
      if (pageEls[k]) markCloud(pageEls[k], ITEMS[k]);
      requestCloud(k);
    } else if (pageEls[k]) {
      const ph = el("div", "ph", "この画像は開けませんでした");
      ph.append(el("div", "fname", ITEMS[k].name));
      pageEls[k].append(ph);
    }
  } catch (e) { /* 一覧が古い */ }
}

let cloudTimer = null;
function scheduleCloudPoll() {
  if (cloudTimer) return;
  cloudTimer = setTimeout(pollCloud, 2500);
}

async function pollCloud() {
  cloudTimer = null;
  if (!pendingCloud.size) return;
  const ks = [...pendingCloud].slice(0, 200);
  try {
    const r = await api(`/api/cloud?gen=${LIB.gen}&ids=${ks.map((k) => ITEMS[k].i).join(",")}`);
    ks.forEach((k) => {
      const v = r[ITEMS[k].i];
      if (v === undefined || v === 1) return;
      pendingCloud.delete(k);
      const it = ITEMS[k];
      it.cloud = false;
      if (Array.isArray(v)) { it.w = v[1]; it.h = v[2]; }
      const d = pageEls[k];
      if (d) {
        d.classList.remove("cloud");
        const ph = d.querySelector(".ph");
        if (ph) ph.remove();
        keepAnchor(() => setAspect(d, it));
        delete d.dataset.loaded;
        if (mode === "scroll" && isNear(d)) loadPage(k);
      }
      if (mode === "single" && k === cur) renderSingle();
      const c = CHAPS[it.ch];
      c.cloud = Math.max(0, c.cloud - 1);
    });
  } catch (e) { /* 次回 */ }
  if (pendingCloud.size) scheduleCloudPoll();
}

function isNear(d) {
  const r = d.getBoundingClientRect();
  return r.bottom > -window.innerHeight * 2 && r.top < window.innerHeight * 3;
}

/* ------------------------------------------------------------ 1枚ずつ */

const preloadCache = new Map();

function singleWidth() {
  const s = $("#single");
  return Math.round(Math.max(s.clientWidth, s.clientHeight * 0.75) * (window.devicePixelRatio || 1));
}

function renderSingle() {
  const stage = $("#singleStage");
  stage.innerHTML = "";
  const it = ITEMS[cur];
  if (!it) return;
  if (it.cloud) {
    const ph = el("div", "ph");
    ph.append(el("div", null, "☁ iCloud からダウンロードしています…"));
    ph.append(el("div", "fname", it.name));
    stage.append(ph);
    requestCloud(cur);
  } else if (it.kind === "video") {
    const v = el("video");
    v.controls = true; v.autoplay = true; v.playsInline = true;
    v.src = mediaUrl(it);
    stage.append(v);
  } else {
    const img = el("img");
    img.alt = it.name;
    img.src = mediaUrl(it, singleWidth());
    img.onerror = () => checkMissing(cur);
    stage.append(img);
  }
  // 前後を先読み
  for (const k of [cur + 1, cur + 2, cur - 1]) {
    const n = ITEMS[k];
    if (!n) continue;
    if (n.cloud) { requestCloud(k); continue; }
    if (n.kind !== "image") continue;
    const url = mediaUrl(n, singleWidth());
    if (!preloadCache.has(url)) {
      const im = new Image(); im.src = url; preloadCache.set(url, im);
      if (preloadCache.size > 8) preloadCache.delete(preloadCache.keys().next().value);
    }
  }
  updateInfo();
}

/* ------------------------------------------------------------ 移動・表示 */

function setMode(m, initial) {
  mode = m;
  $("#modeScroll").classList.toggle("on", m === "scroll");
  $("#modeSingle").classList.toggle("on", m === "single");
  $("#scroll").hidden = m !== "scroll";
  $("#single").hidden = m !== "single";
  $("#widthBox").style.visibility = m === "scroll" ? "visible" : "hidden";
  if (m === "scroll") {
    requestAnimationFrame(() => scrollToIndex(cur, initial ? curFrac : 0));
  } else {
    renderSingle();
  }
  if (!initial) saveState();
}

let fixTimer = null;
function scrollToIndex(k, frac) {
  const d = pageEls[k];
  if (!d) return;
  clearTimeout(fixTimer);
  const barH = document.body.classList.contains("fs") ? 0 : 48;
  const top = d.getBoundingClientRect().top + window.scrollY - barH - 6 + (frac || 0) * d.offsetHeight;
  window.scrollTo(0, Math.max(0, top));
  // 画像が読み込まれて高さが決まった後にもう一度合わせる
  fixTimer = setTimeout(() => {
    const t2 = d.getBoundingClientRect().top + window.scrollY - barH - 6 + (frac || 0) * d.offsetHeight;
    if (Math.abs(t2 - window.scrollY) > 2) window.scrollTo(0, Math.max(0, t2));
    cur = k; updateInfo();
  }, 120);
  cur = k;
  updateInfo();
}

function goTo(k, frac, fromToc) {
  k = Math.max(0, Math.min(ITEMS.length - 1, k));
  if (mode === "scroll") {
    if (fromToc && ITEMS[k] && CHAPS[ITEMS[k].ch].first === k) {
      clearTimeout(fixTimer);
      const h = chapEls[ITEMS[k].ch];
      const barH = document.body.classList.contains("fs") ? 0 : 48;
      window.scrollTo(0, h.getBoundingClientRect().top + window.scrollY - barH - 4);
      cur = k; curFrac = 0; updateInfo(); saveState();
      return;
    }
    scrollToIndex(k, frac || 0);
  } else {
    cur = k;
    renderSingle();
  }
  saveState();
}

let lastChap = -1;
function updateInfo() {
  const it = ITEMS[cur];
  if (!it) return;
  const c = CHAPS[it.ch];
  $("#pos").textContent = `${cur + 1} / ${ITEMS.length}`;
  $("#chapterName").textContent = `${c.title}　${cur - c.first + 1} / ${c.count}`;
  $("#progressFill").style.width = ((cur + 1) / ITEMS.length * 100) + "%";
  $("#singleCaption").textContent = `${c.title} — ${it.name}（${cur - c.first + 1} / ${c.count}）`;
  if (lastChap !== it.ch) {
    tocEls.forEach((li, ci) => {
      li.classList.toggle("cur", ci === it.ch);
      li.classList.toggle("done", ci < it.ch);
    });
    const li = tocEls[it.ch];
    if (li && !$("#toc").classList.contains("ordering")) li.scrollIntoView({ block: "nearest" });
    lastChap = it.ch;
  }
}

/* 縦読み: 画面の上から 1/3 あたりにある画像を「いま見ている」とする */
let scrollRaf = 0;
function onScroll() {
  if (mode !== "scroll" || scrollRaf) return;
  scrollRaf = requestAnimationFrame(() => {
    scrollRaf = 0;
    const main = $("#scroll");
    const mr = main.getBoundingClientRect();
    const x = mr.left + (parseFloat(getComputedStyle(main).paddingLeft) + main.clientWidth) / 2;
    const y = window.innerHeight * 0.33;
    let e = document.elementFromPoint(Math.min(x, window.innerWidth - 5), y);
    let pg = e && e.closest(".pg");
    if (!pg) {
      // 見出しの上など: 次のページを探す
      pg = pageEls.find((d) => d.getBoundingClientRect().bottom > y) || null;
    }
    if (pg) {
      const k = +pg.dataset.k;
      const r = pg.getBoundingClientRect();
      curFrac = Math.max(0, Math.min(1, (y - r.top) / r.height));
      if (k !== cur) { cur = k; updateInfo(); }
      saveState();
    }
  });
}

function step(d) {
  if (mode === "single") { goTo(cur + d); return; }
  const k = Math.max(0, Math.min(ITEMS.length - 1, cur + d));
  scrollToIndex(k, 0);
  saveState();
}

function stepChapter(d) {
  const ch = ITEMS[cur].ch + d;
  if (ch < 0 || ch >= CHAPS.length) return;
  goTo(CHAPS[ch].first, 0, true);
}

/* ------------------------------------------------------------ 記録 */

let saveTimer = null;
function saveState(now) {
  clearTimeout(saveTimer);
  const send = () => fetch("/api/state", {
    method: "POST", headers: { "Content-Type": "application/json" }, keepalive: true,
    body: JSON.stringify({ root: LIB.root, index: cur, frac: mode === "scroll" ? curFrac : 0, mode }),
  }).catch(() => {});
  if (now) return send();
  saveTimer = setTimeout(send, 1200);
}

function savePrefs() {
  fetch("/api/state", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ prefs }),
  }).catch(() => {});
}

function applyPrefs() {
  const w = prefs.width || 900;
  document.documentElement.style.setProperty("--col-w", w + "px");
  $("#width").value = w;
  document.body.classList.toggle("toc-hidden", !!prefs.tocHidden);
}

/* ------------------------------------------------------------ その他 */

let toastTimer = null;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 3000);
}

function toggleFull() {
  if (NATIVE) { native({ action: "fullscreen" }).catch(() => {}); return; }  // 窓ごと全画面
  if (document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen().catch(() => document.body.classList.toggle("fs"));
}

function toggleToc() {
  prefs.tocHidden = !document.body.classList.contains("toc-hidden");
  const k = cur, f = curFrac;
  document.body.classList.toggle("toc-hidden", prefs.tocHidden);
  savePrefs();
  if (mode === "scroll") requestAnimationFrame(() => scrollToIndex(k, f));
}

function wire() {
  $("#choose").onclick = chooseFolder;
  $("#pathForm").onsubmit = (e) => { e.preventDefault(); const v = $("#pathInput").value.trim(); if (v) openRoot(v); };
  $("#modeScroll").onclick = () => setMode("scroll");
  $("#modeSingle").onclick = () => setMode("single");
  $("#tocBtn").onclick = toggleToc;
  $("#fullBtn").onclick = toggleFull;
  $("#orderBtn").onclick = () => startOrdering(true);
  $("#orderCancel").onclick = () => startOrdering(false);
  $("#orderSave").onclick = () => saveOrder(false);
  $("#orderReset").onclick = () => saveOrder(true);
  $("#helpClose").onclick = () => { $("#help").hidden = true; };
  $("#menuBtn").onclick = (e) => { e.stopPropagation(); $("#menu").hidden = !$("#menu").hidden; };
  document.addEventListener("click", () => { $("#menu").hidden = true; });
  $("#menu").onclick = async (e) => {
    const act = e.target.dataset.act;
    if (!act) return;
    $("#menu").hidden = true;
    if (act === "choose") { await saveState(true); chooseFolder(); }
    if (act === "home") {
      if (NATIVE) { native({ action: "start" }).catch(() => {}); return; }  // 新しい窓で一覧
      await saveState(true); const r = await api("/api/recent"); showStart("", r.recent);
    }
    if (act === "rescan") { await saveState(true); await api("/api/rescan", { root: LIB.root }); location.reload(); }
    if (act === "reveal") api("/api/reveal", { root: LIB.root, index: ITEMS[cur].i });
    if (act === "help") $("#help").hidden = false;
    if (act === "quit" && NATIVE) { await saveState(true); native({ action: "quit" }).catch(() => {}); return; }
    if (act === "quit") { await saveState(true); await api("/api/quit", {}); document.body.innerHTML = "<p style='padding:40px'>終了しました。このタブは閉じて大丈夫です。</p>"; }
  };
  let wTimer = null;
  $("#width").oninput = (e) => {
    const k = cur, f = curFrac;
    prefs.width = +e.target.value;
    document.documentElement.style.setProperty("--col-w", prefs.width + "px");
    scrollToIndex(k, f);
    clearTimeout(wTimer);
    wTimer = setTimeout(savePrefs, 500);
  };
  $("#single").addEventListener("click", (e) => {
    if (e.target.tagName === "VIDEO") return;
    const r = $("#single").getBoundingClientRect();
    step(e.clientX - r.left < r.width / 3 ? -1 : 1);
  });
  window.addEventListener("scroll", onScroll, { passive: true });
  let rTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(rTimer);
    const k = cur, f = curFrac;
    rTimer = setTimeout(() => { if (mode === "scroll") scrollToIndex(k, f); else renderSingle(); }, 150);
  });
  document.addEventListener("fullscreenchange", () => {
    document.body.classList.toggle("fs", !!document.fullscreenElement);
    const k = cur, f = curFrac;
    setTimeout(() => { if (mode === "scroll") scrollToIndex(k, f); else renderSingle(); }, 100);
  });
  document.addEventListener("visibilitychange", () => { if (document.hidden && LIB) saveState(true); });
  window.addEventListener("pagehide", () => { if (LIB) saveState(true); });
  setInterval(() => { if (LIB && !document.hidden) saveState(true); }, 5 * 60 * 1000);

  document.addEventListener("keydown", (e) => {
    if (!LIB || $("#app").hidden) return;
    if (e.target.tagName === "INPUT" || e.metaKey || e.ctrlKey || e.altKey) return;
    const k = e.key;
    if (k === "Escape") { $("#help").hidden = true; $("#menu").hidden = true; return; }
    if (k === "v" || k === "V") setMode(mode === "scroll" ? "single" : "scroll");
    else if (k === "f" || k === "F") toggleFull();
    else if (k === "t" || k === "T") toggleToc();
    else if (k === "?") $("#help").hidden = !$("#help").hidden;
    else if (k === "ArrowRight") step(1);
    else if (k === "ArrowLeft") step(-1);
    else if (k === "]") stepChapter(1);
    else if (k === "[") stepChapter(-1);
    else if (k === "Home") goTo(0);
    else if (k === "End") goTo(ITEMS.length - 1);
    else if (mode === "single" && (k === " " || k === "ArrowDown" || k === "PageDown")) step(e.shiftKey && k === " " ? -1 : 1);
    else if (mode === "single" && (k === "ArrowUp" || k === "PageUp")) step(-1);
    else return;
    e.preventDefault();
  });
}

/* 窓（Media Viewer.app）から呼ばれる */
window.mvFlush = () => (LIB ? saveState(true) : Promise.resolve());  // 閉じる前に位置を保存
window.mvFsChanged = (on) => {  // 窓が全画面になった / 戻った
  document.body.classList.toggle("fs", !!on);
  const k = cur, f = curFrac;
  setTimeout(() => { if (!LIB) return; if (mode === "scroll") scrollToIndex(k, f); else renderSingle(); }, 100);
};

if (NATIVE) {  // メニューの文言を窓に合わせる
  const lab = (act, t) => { const b = document.querySelector(`#menu [data-act="${act}"]`); if (b) b.textContent = t; };
  lab("choose", "開く…（新しい窓）  ⌘O");
  lab("home", "最近のフォルダ一覧（新しい窓）  ⌘N");
  lab("quit", "Media Viewer を終了  ⌘Q");
}

wire();
boot();
