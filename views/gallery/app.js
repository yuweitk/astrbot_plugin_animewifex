// 老婆图库管理页。通过 window.AstrBotPluginPage 桥与后端通信。
const bridge = window.AstrBotPluginPage;

const state = {
  tab: "pending",
  pending: [],
  library: [],
  rejected: [],
  trash: [],
  dupes: [],
  page: 1,
  pages: 1,
  selected: new Set(),
  filterSource: "",
  search: "",
  total: 0,
  current: null,
  pollTimer: null,
};

const $ = (sel) => document.querySelector(sel);

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]),
  );
}

async function call(method, endpoint, payload) {
  return method === "GET"
    ? await bridge.apiGet(endpoint, payload || {})
    : await bridge.apiPost(endpoint, payload || {});
}

let toastTimer = null;
function toast(text) {
  const el = $("#toast");
  el.textContent = text;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 2800);
}

// 页面内确认框，替代原生 confirm()。
// 微信/QQ 内置浏览器常屏蔽 confirm()，会直接返回 false，
// 导致删除等操作被静默取消（点了完全没反应）。
function ask(message, icon) {
  return new Promise((resolve) => {
    const box = $("#ask");
    const msg = $("#ask-msg");
    const yes = $("#ask-yes");
    const no = $("#ask-no");
    const ic = $("#ask-icon");
    if (!box || !msg || !yes || !no) { resolve(window.confirm(message)); return; }
    msg.textContent = message;
    if (ic) ic.textContent = icon || "⚠️";
    box.classList.remove("hidden");
    const done = (val) => {
      box.classList.add("hidden");
      yes.removeEventListener("click", onYes);
      no.removeEventListener("click", onNo);
      box.removeEventListener("click", onBackdrop);
      resolve(val);
    };
    const onYes = (e) => { e.stopPropagation(); done(true); };
    const onNo = (e) => { e.stopPropagation(); done(false); };
    const onBackdrop = (e) => { if (e.target === box) done(false); };
    yes.addEventListener("click", onYes);
    no.addEventListener("click", onNo);
    box.addEventListener("click", onBackdrop);
  });
}

const SOURCE_LABEL = { vision: "AI 认出", tag: "仅标签", manual: "手动" };
const TAB_LABEL = { pending: "待审核", library: "已入库", rejected: "拒绝区", dupes: "重复图" };

// ---------------------------------------------------------------- 渲染

function renderStats(data) {
  const lib = (data && data.library) || {};
  const stats = [
    ["待审核", state.tab === "pending" ? state.total : (lib.pending_count ?? 0)],
    ["已入库", lib.library_count ?? 0],
    ["图库体积", lib.library_size ?? "-"],
    ["已拒绝", lib.rejected_count ?? 0],
  ];
  $("#stats").innerHTML = stats
    .map(
      ([label, value]) =>
        `<div class="stat"><span class="num">${esc(value)}</span><span class="label">${esc(label)}</span></div>`,
    )
    .join("");
}

function currentRows() {
  const kw = state.search.trim().toLowerCase();
  let rows = [];
  if (state.tab === "pending") rows = state.pending;
  else if (state.tab === "library") rows = state.library;
  else if (state.tab === "rejected") rows = state.rejected;
  else if (state.tab === "trash") rows = state.trash;
  else rows = state.dupes;
  if (state.tab === "dupes") return rows;
  // library / rejected 的搜索在服务端按全库过滤，前端不再二次过滤当前页
  if (state.tab === "library" || state.tab === "rejected") return rows;
  if (state.tab === "trash") return rows;
  return rows.filter((item) => {
    if (state.tab === "pending" && state.filterSource && item.source !== state.filterSource) {
      return false;
    }
    if (!kw) return true;
    const tags = (item.tags || []).join(" ");
    const hay = `${item.character} ${item.series} ${item.author || ""} ${item.title || ""} ${tags}`.toLowerCase();
    return hay.includes(kw);
  });
}

function cardHtml(item) {
  const key = item.item_id || item.file;
  const selected = state.selected.has(key);
  const name = item.character || "未命名";
  const sub = item.series ? `${item.series}` : "";
  const badge =
    state.tab === "pending"
      ? `<span class="badge ${esc(item.source || "tag")}">${SOURCE_LABEL[item.source] || "待定"}</span>`
      : "";
  const conf =
    state.tab === "pending" && item.character
      ? `<span class="conf">${Math.round((item.confidence || 0) * 100)}%</span>`
      : "";
  const check = selected ? `<span class="badge check">✓</span>` : "";
  const kind = state.tab;
  const img = item.thumb
    ? `src="${item.thumb}"`
    : `data-kind="${esc(kind)}" data-file="${esc(item.file || "")}" data-id="${esc(item.item_id || "")}"`;
  const del =
    state.tab === "pending"
      ? `<button type="button" class="card-del" data-kind="pending" data-file="" data-id="${esc(item.item_id || "")}" title="删掉这张（进拒绝区）">×</button>`
      : `<button type="button" class="card-del" data-kind="${esc(kind === "dupes" ? "library" : kind)}" data-file="${esc(item.file || "")}" title="删除">×</button>`;
  return `<div class="card${selected ? " selected" : ""}" data-key="${esc(key)}" data-kind="${esc(kind)}" data-file="${esc(item.file || "")}">
      ${badge}${check}${conf}${del}
      <img class="thumb" loading="lazy" ${img} alt="${esc(name)}" />
      <div class="info">
        <div class="name" title="${esc(name)}">${esc(name)}</div>
        <div class="sub" title="${esc(sub)}">${esc(sub)}</div>
      </div>
    </div>`;
}

function renderGrid() {
  const grid = $("#grid");
  if (state.tab === "dupes") {
    if (!state.dupes.length) {
      grid.innerHTML = `<p class="empty">没有发现重复图</p>`;
      return;
    }
    grid.innerHTML = state.dupes
      .map((group) => {
        const items = group.items
          .map((it) => {
            const key = `dupe:${it.file}`;
            const sel = state.selected.has(key);
            return `<div class="card${sel ? " selected" : ""}" data-key="${esc(key)}" data-kind="library" data-file="${esc(it.file)}">
              ${sel ? `<span class="badge check">✓</span>` : ""}
              <button type="button" class="card-del" data-kind="library" data-file="${esc(it.file)}" title="删除">×</button>
              <img class="thumb" ${it.thumb ? `src="${it.thumb}"` : `data-kind="library" data-file="${esc(it.file)}"`} alt="" />
              <div class="info"><div class="name">${esc(it.character)}</div><div class="sub">${esc(it.file)}</div></div>
            </div>`;
          })
          .join("");
        return `<div class="dupe-group"><h3>重复 ×${group.count}</h3><div class="dupe-row">${items}</div></div>`;
      })
      .join("");
    return;
  }
  const rows = currentRows();
  if (!rows.length) {
    const msg =
      state.tab === "pending"
        ? "待审区是空的，点右上角抓一批新图试试"
        : state.tab === "library"
          ? "图库里还没有图片"
          : state.tab === "trash"
            ? "回收站是空的"
            : "拒绝区是空的";
    grid.innerHTML = `<p class="empty">${msg}</p>`;
    return;
  }
  grid.innerHTML = rows.map(cardHtml).join("");
}

function renderPager() {
  const el = $("#pager");
  if (state.pages <= 1) {
    el.innerHTML = "";
    return;
  }
  el.innerHTML = `<button type="button" id="pg-prev" ${state.page <= 1 ? "disabled" : ""}>上一页</button>
    <span>${state.page} / ${state.pages}</span>
    <button type="button" id="pg-next" ${state.page >= state.pages ? "disabled" : ""}>下一页</button>`;
  const prev = $("#pg-prev");
  const next = $("#pg-next");
  if (prev) prev.onclick = () => loadTab(state.tab, state.page - 1);
  if (next) next.onclick = () => loadTab(state.tab, state.page + 1);
}

function renderTools() {
  const tab = state.tab;
  const show = (id, on) => {
    const el = $(id);
    if (el) el.style.display = on ? "" : "none";
  };
  show("#btn-approve", tab === "pending");
  show("#btn-reject", tab === "pending");
  show("#btn-reclaim", tab === "library" || tab === "dupes");
  show("#btn-restore", tab === "rejected");
  show("#btn-purge", tab === "rejected");
  show("#btn-trash-restore", tab === "trash");
  show("#btn-trash-purge", tab === "trash");
  show("#btn-trash-clear", tab === "trash");
  show("#btn-dupes", tab === "library");
  show("#btn-select-all", tab !== "dupes" && tab !== "trash");
  show("#filter-source-wrap", tab === "pending");
}

function render() {
  renderGrid();
  renderPager();
  renderTools();
}

// ---------------------------------------------------------------- 数据

function thumbLoad() {
  const imgs = Array.from(document.querySelectorAll("img.thumb[data-file], img.thumb[data-kind]")).filter(
    (img) => !img.dataset.loaded,
  );
  imgs.forEach((img) => (img.dataset.loaded = "1"));
  if (!imgs.length) return;

  // 一次只放 4 个请求，边补边显示：36 张全塞进去反而会互相拖死
  let next = 0;
  const worker = async () => {
    while (next < imgs.length) {
      const img = imgs[next++];
      const kind = img.dataset.kind || "library";
      const params = { kind };
      if (kind === "pending") params.id = img.dataset.id || "";
      else params.file = img.dataset.file || "";
      try {
        const res = await call("GET", "gallery/thumb", params);
        if (res && res.url) img.src = res.url;
        else img.classList.add("thumb-fail");
      } catch (error) {
        img.classList.add("thumb-fail");
      }
    }
  };
  for (let i = 0; i < 4; i += 1) worker();
}

async function loadTab(tab, page) {
  state.tab = tab;
  state.page = page || 1;
  state.selected.clear();
  document.querySelectorAll(".tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  const grid = $("#grid");
  grid.innerHTML = `<p class="empty">正在加载…</p>`;
  try {
    if (tab === "pending") {
      const data = await call("GET", "gallery/list", { page: page || 1 });
      state.pending = data.pending || [];
      state.total = data.total_pending || 0;
      state.page = data.page || 1;
      state.pages = data.pages || 1;
      renderStats(data);
    } else if (tab === "library") {
      const data = await call("GET", "gallery/library", { page: page || 1, kw: state.search.trim() });
      state.library = data.items || [];
      state.page = data.page || 1;
      state.pages = data.pages || 1;
      state.total = data.total || 0;
    } else if (tab === "rejected") {
      const data = await call("GET", "gallery/rejected", { page: page || 1, kw: state.search.trim() });
      state.rejected = data.items || [];
      state.page = data.page || 1;
      state.pages = data.pages || 1;
      state.total = data.total || 0;
    } else if (tab === "trash") {
      const data = await call("GET", "gallery/trash");
      state.trash = data.items || [];
      state.page = 1;
      state.pages = 1;
      state.total = state.trash.length;
    } else if (tab === "dupes") {
      const data = await call("GET", "gallery/duplicates", { kind: "library", page: page || 1 });
      state.dupes = data.groups || [];
      state.page = data.page || 1;
      state.pages = data.pages || 1;
      state.total = data.total || 0;
    }
    render();
    thumbLoad();
  } catch (error) {
    grid.innerHTML = `<p class="empty">加载失败：${esc(error.message || error)}</p>`;
  }
  refreshStats();
}

async function refreshStats() {
  try {
    const data = await call("GET", "gallery/list");
    const lib = data.library || {};
    renderStats({ library: lib, total_pending: data.total_pending });
  } catch (error) {
    /* 统计失败不影响主流程 */
  }
}

function selectedKeys() {
  return Array.from(state.selected);
}

function keysToIds(keys) {
  return keys.filter((k) => !k.startsWith("dupe:"));
}

function keysToFiles(keys) {
  return keys.map((k) => (k.startsWith("dupe:") ? k.slice(5) : k));
}

// ---------------------------------------------------------------- 操作

async function approveSelected() {
  const ids = keysToIds(selectedKeys());
  if (!ids.length) return toast("先选几张图");
  try {
    const res = await call("POST", "gallery/approve", { ids });
    toast(`已入库 ${res.moved || 0} 张`);
    await loadTab("pending");
  } catch (error) {
    toast(`入库失败：${error.message || error}`);
  }
}

async function rejectSelected() {
  const ids = keysToIds(selectedKeys());
  if (!ids.length) return toast("先选几张图");
  try {
    const res = await call("POST", "gallery/reject", { ids });
    toast(`已拒绝 ${res.moved || 0} 张`);
    await loadTab("pending");
  } catch (error) {
    toast(`操作失败：${error.message || error}`);
  }
}

async function reclaimSelected() {
  const files = keysToFiles(selectedKeys());
  if (!files.length) return toast("先选几张图");
  if (!(await ask(`确定把选中的 ${files.length} 张回收进拒绝区？`, "♻️"))) return;
  try {
    const res = await call("POST", "gallery/reclaim", { files });
    toast(`已回收 ${res.moved || 0} 张`);
    await loadTab(state.tab);
  } catch (error) {
    toast(`回收失败：${error.message || error}`);
  }
}

async function restoreSelected() {
  const files = keysToFiles(selectedKeys());
  if (!files.length) return toast("先选几张图");
  if (!(await ask(`确定把选中的 ${files.length} 张恢复到图库？`, "↩️"))) return;
  try {
    const res = await call("POST", "gallery/restore", { files, to_library: true });
    toast(`已恢复 ${res.moved || 0} 张`);
    await loadTab("rejected");
  } catch (error) {
    toast(`恢复失败：${error.message || error}`);
  }
}

async function purgeSelected() {
  const files = keysToFiles(selectedKeys());
  if (!files.length) return toast("先选几张图");
  if (!(await ask(`永久删除 ${files.length} 张图？此操作不可恢复。`, "🗑️"))) return;
  if (!(await ask("再确认一次：删除后无法找回。", "⚠️"))) return;
  try {
    const res = await call("POST", "gallery/purge", { files, confirm: true });
    toast(`已永久删除 ${res.deleted || 0} 张`);
    await loadTab("rejected");
  } catch (error) {
    toast(`删除失败：${error.message || error}`);
  }
}

// ── 回收站操作 ──

async function trashRestoreSelected() {
  const files = keysToFiles(selectedKeys());
  if (!files.length) return toast("先选几张图");
  if (!(await ask(`把选中的 ${files.length} 张恢复到图库？`, "↩️"))) return;
  try {
    const res = await call("POST", "gallery/trash/restore", { files });
    toast(`已恢复 ${res.restored ? res.restored.length : 0} 张`);
    await loadTab("trash");
  } catch (error) {
    toast(`恢复失败：${error.message || error}`);
  }
}

async function trashPurgeSelected() {
  const files = keysToFiles(selectedKeys());
  if (!files.length) return toast("先选几张图");
  if (!(await ask(`彻底删除 ${files.length} 张图？此操作不可恢复。`, "🔥"))) return;
  if (!(await ask("再确认一次：删除后无法找回。", "⚠️"))) return;
  try {
    const res = await call("POST", "gallery/trash/purge", { files });
    toast(`已彻底删除 ${res.deleted || 0} 张`);
    await loadTab("trash");
  } catch (error) {
    toast(`删除失败：${error.message || error}`);
  }
}

async function trashClearAll() {
  if (!(await ask("清空回收站？里面的图会全部永久删除。", "🔥"))) return;
  if (!(await ask("再确认一次：清空后无法找回。", "⚠️"))) return;
  try {
    const res = await call("POST", "gallery/trash/clear", { confirm: true });
    toast(`已清空回收站，删除 ${res.deleted || 0} 张`);
    await loadTab("trash");
  } catch (error) {
    toast(`清空失败：${error.message || error}`);
  }
}

async function deleteOne(kind, file, itemId, fromModal) {
  try {
    if (kind === "pending") {
      if (!itemId) {
        toast("这张图没有 id，刷新一下再试");
        return;
      }
      await call("POST", "gallery/reject", { ids: [itemId] });
      toast("已移入拒绝区");
    } else if (kind === "library") {
      if (!file) return;
      if (!(await ask(`把「${file.split("/").pop()}」从图库删掉？删了就找不回了。`, "🗑️"))) return;
      await call("POST", "gallery/delete", { file });
      toast("已删除");
    } else {
      if (!file) return;
      if (!(await ask(`永久删除「${file.split("/").pop()}」？拒绝区的图删了也找不回。`, "🔥"))) return;
      await call("POST", "gallery/purge", { files: [file], confirm: true });
      toast("已永久删除");
    }
    if (fromModal) closeModal();
    await loadTab(state.tab);
  } catch (error) {
    toast(`删除失败：${error.message || error}`);
  }
}

async function findDupes() {
  toast("正在查找重复图…");
  try {
    await loadTab("dupes", 1);
    toast(`找到 ${state.total} 组重复`);
  } catch (error) {
    toast(`查找失败：${error.message || error}`);
  }
}

// ---------------------------------------------------------------- 预览

function metaHtml(item) {
  const lines = [];
  if (item.series) lines.push(`作品：${esc(item.series)}`);
  if (item.character) lines.push(`角色：${esc(item.character)}`);
  if (item.author) lines.push(`作者：${esc(item.author)}`);
  if (item.pid) lines.push(`PID：${esc(item.pid)}`);
  if (item.source) lines.push(`来源：${esc(SOURCE_LABEL[item.source] || item.source)}`);
  if (item.confidence) lines.push(`把握：${Math.round(item.confidence * 100)}%`);
  if (item.file) lines.push(`文件：${esc(item.file)}`);
  if (item.size) lines.push(`大小：${(item.size / 1024).toFixed(0)} KB`);
  return lines.join("<br>");
}

function tagsHtml(tags) {
  if (!tags || !tags.length) return `<p class="meta">没有记录标签</p>`;
  return `<div class="tags">${tags.map((t) => `<span class="tag">${esc(t)}</span>`).join("")}</div>`;
}

async function openPreview(kind, file, item) {
  $("#modal-title").textContent = (item && item.character) || "预览";
  $("#modal-meta").innerHTML = metaHtml(item || { file }) + "<br>" + tagsHtml((item && item.tags) || []);
  $("#edit-series").value = (item && item.series) || "";
  $("#edit-character").value = (item && item.character) || "";
  const editable = state.tab === "pending";
  $("#edit-series").disabled = !editable;
  $("#edit-character").disabled = !editable;
  $("#modal-approve").style.display = editable ? "" : "none";
  $("#modal-reject").style.display = editable ? "" : "none";
  $("#modal-delete").style.display = editable ? "none" : "";
  $("#modal").classList.remove("hidden");
  $("#modal-img").src = "";
  try {
    if (item && item.thumb) $("#modal-img").src = item.thumb;
    if (kind === "pending" && item && item.item_id) {
      const res = await call("GET", "gallery/image", { id: item.item_id });
      if (res && res.url) $("#modal-img").src = res.url;
    } else if (file) {
      const res = await call("GET", "gallery/preview", {
        kind: kind === "rejected" ? "rejected" : "library",
        file,
      });
      if (res && res.url) $("#modal-img").src = res.url;
    }
  } catch (error) {
    /* 大图取不到就保留缩略图 */
  }
  state.current = { kind, file, item };
}

function closeModal() {
  $("#modal").classList.add("hidden");
  state.current = null;
}

async function saveEdit() {
  const cur = state.current;
  if (!cur || !cur.item || !cur.item.item_id) return;
  const series = $("#edit-series").value.trim();
  const character = $("#edit-character").value.trim();
  if (!character) return toast("角色名不能为空");
  try {
    const res = await call("POST", "gallery/edit", {
      id: cur.item.item_id,
      series,
      character,
    });
    toast(res && res.file ? `已入库：${res.file}` : "已入库");
    closeModal();
    await loadTab("pending");
  } catch (error) {
    toast(`入库失败：${error.message || error}`);
  }
}

// ---------------------------------------------------------------- 配置

async function openConfig() {
  try {
    const cfg = await call("GET", "gallery/config");
    $("#main-dir").textContent = cfg.main_dir || "";
    $("#extra-dirs").value = (cfg.extra_img_dirs || []).join("\n");
    $("#crawl-tags").value = cfg.crawl_tags || "";
    $("#crawl-keyword").value = cfg.crawl_keyword || "";
    $("#crawl-num").value = cfg.crawl_num || 10;
    $("#crawl-hours").value = cfg.crawl_interval_hours || 24;
    $("#crawl-size").value = cfg.crawl_size || "regular";
    $("#crawl-enabled").checked = !!cfg.crawl_enabled;
    $("#vision-label").textContent = cfg.vision_model
      ? `识别模型：${cfg.vision_model}`
      : "识别模型：未配置（新图只会按标签命名）";
    $("#config-modal").classList.remove("hidden");
  } catch (error) {
    toast(`读取配置失败：${error.message || error}`);
  }
}

async function saveConfig() {
  const payload = {
    extra_img_dirs: $("#extra-dirs").value.split("\n").map((s) => s.trim()).filter(Boolean),
    crawl_tags: $("#crawl-tags").value.trim(),
    crawl_keyword: $("#crawl-keyword").value.trim(),
    crawl_num: Number($("#crawl-num").value) || 10,
    crawl_interval_hours: Number($("#crawl-hours").value) || 24,
    crawl_size: $("#crawl-size").value,
    crawl_enabled: $("#crawl-enabled").checked,
  };
  try {
    await call("POST", "gallery/config", payload);
    toast("已保存");
    $("#config-modal").classList.add("hidden");
  } catch (error) {
    toast(`保存失败：${error.message || error}`);
  }
}

async function startCrawl() {
  try {
    const tags = $("#crawl-tags").value.trim();
    await call("POST", "gallery/crawl", tags ? { tags } : {});
    toast("已开始抓图，抓完会自动刷新");
    $("#btn-crawl").disabled = true;
    if (!state.pollTimer) state.pollTimer = setInterval(pollStatus, 6000);
    pollStatus();
  } catch (error) {
    toast(`抓图失败：${error.message || error}`);
  }
}

async function pollStatus() {
  try {
    const status = await call("GET", "gallery/status");
    if (status.running) {
      $("#btn-crawl").disabled = true;
      $("#btn-crawl").textContent = "正在抓图…";
      return;
    }
    $("#btn-crawl").disabled = false;
    $("#btn-crawl").textContent = "抓一批新图";
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      const rep = status.report;
      if (rep && rep.summary) toast(rep.summary);
      await loadTab(state.tab);
    }
  } catch (error) {
    /* 忽略 */
  }
}

// ---------------------------------------------------------------- 事件

function bind() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => loadTab(btn.dataset.tab, 1));
  });

  // ── 移动端：长按进入多选模式 ──
  // 桌面用 shift/ctrl 多选；手机没有修饰键，改为长按卡片切换选中，
  // 长按期间不触发大图预览。
  const grid = $("#grid");
  let longPressTimer = null;
  let longPressed = false;

  const cancelLongPress = () => {
    if (longPressTimer) { clearTimeout(longPressTimer); longPressTimer = null; }
  };

  grid.addEventListener("pointerdown", (event) => {
    const card = event.target.closest(".card");
    if (!card) return;
    if (event.target.closest(".card-del")) return;
    longPressed = false;
    cancelLongPress();
    longPressTimer = setTimeout(() => {
      longPressed = true;
      const key = card.dataset.key;
      if (!key) return;
      if (state.selected.has(key)) state.selected.delete(key);
      else state.selected.add(key);
      render();
      // 触觉反馈（支持的设备）
      try { if (navigator.vibrate) navigator.vibrate(30); } catch (e) {}
    }, 450);
  });
  grid.addEventListener("pointerup", cancelLongPress);
  grid.addEventListener("pointerleave", cancelLongPress);
  grid.addEventListener("pointercancel", cancelLongPress);
  // 长按后阻止后续 click 打开大图
  grid.addEventListener("pointermove", (event) => {
    if (longPressTimer) {
      // 手指滑动（滚动页面）时取消长按
      cancelLongPress();
    }
  }, { passive: true });

  grid.addEventListener("click", (event) => {
    if (longPressed) { longPressed = false; return; }
    const del = event.target.closest(".card-del");
    if (del) {
      event.stopPropagation();
      deleteOne(del.dataset.kind || state.tab, del.dataset.file || "", del.dataset.id || "");
      return;
    }
    const card = event.target.closest(".card");
    if (!card) return;
    const key = card.dataset.key;
    const kind = card.dataset.kind || state.tab;
    const file = card.dataset.file || "";

    // shift / ctrl 点击是多选；移动端长按也已进入多选模式，
    // 选中态非空时点击卡片继续切换选中，而不是打开大图。
    if (event.shiftKey || event.ctrlKey || event.metaKey || state.selected.size > 0) {
      if (state.selected.has(key)) state.selected.delete(key);
      else state.selected.add(key);
      render();
      return;
    }
    if (state.tab === "pending") {
      const item = state.pending.find((i) => i.item_id === key);
      if (item) openPreview("pending", "", item);
    } else if (state.tab === "dupes") {
      openPreview("library", file, (state.dupes.flatMap((g) => g.items)).find((i) => i.file === file));
    } else if (state.tab === "rejected") {
      openPreview("rejected", file, state.rejected.find((i) => i.file === file));
    } else {
      openPreview("library", file, state.library.find((i) => i.file === file));
    }
  });

  $("#btn-refresh").addEventListener("click", () => loadTab(state.tab, state.page));
  $("#btn-crawl").addEventListener("click", startCrawl);
  $("#btn-config").addEventListener("click", openConfig);
  $("#config-save").addEventListener("click", saveConfig);
  $("#config-close").addEventListener("click", () => $("#config-modal").classList.add("hidden"));

  $("#btn-select-all").addEventListener("click", () => {
    const rows = currentRows();
    const keyOf = (it) => it.item_id || it.file;
    const all = rows.length > 0 && rows.every((it) => state.selected.has(keyOf(it)));
    rows.forEach((it) => (all ? state.selected.delete(keyOf(it)) : state.selected.add(keyOf(it))));
    render();
  });

  const clearSel = $("#btn-clear-sel");
  if (clearSel) {
    clearSel.addEventListener("click", () => {
      state.selected.clear();
      render();
    });
  }

  $("#btn-approve").addEventListener("click", approveSelected);
  $("#btn-reject").addEventListener("click", rejectSelected);
  $("#btn-reclaim").addEventListener("click", reclaimSelected);
  $("#btn-restore").addEventListener("click", restoreSelected);
  $("#btn-purge").addEventListener("click", purgeSelected);
  const trs = $("#btn-trash-restore");
  if (trs) trs.addEventListener("click", trashRestoreSelected);
  const trp = $("#btn-trash-purge");
  if (trp) trp.addEventListener("click", trashPurgeSelected);
  const trc = $("#btn-trash-clear");
  if (trc) trc.addEventListener("click", trashClearAll);
  $("#btn-dupes").addEventListener("click", findDupes);

  $("#filter-source").addEventListener("change", (e) => {
    state.filterSource = e.target.value;
    render();
  });
  let searchTimer = null;
  $("#search").addEventListener("input", (e) => {
    state.search = e.target.value;
    if (state.tab === "library" || state.tab === "rejected") {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => { loadTab(state.tab, 1); }, 220);
    } else {
      render();
    }
  });

  $("#modal-close").addEventListener("click", closeModal);
  $("#modal-delete").addEventListener("click", () => {
    const cur = state.current;
    if (!cur) return;
    const kind = cur.kind === "pending" ? "pending" : cur.kind === "rejected" ? "rejected" : "library";
    deleteOne(kind, cur.file, cur.item && cur.item.item_id, true);
  });
  $("#modal-approve").addEventListener("click", saveEdit);
  $("#modal-reject").addEventListener("click", async () => {
    const cur = state.current;
    if (cur && cur.item && cur.item.item_id) {
      try {
        await call("POST", "gallery/reject", { ids: [cur.item.item_id] });
        toast("已拒绝");
        closeModal();
        await loadTab("pending");
      } catch (error) {
        toast(`操作失败：${error.message || error}`);
      }
    }
  });
  $("#modal").addEventListener("click", (e) => {
    if (e.target.id === "modal") closeModal();
  });
  $("#config-modal").addEventListener("click", (e) => {
    if (e.target.id === "config-modal") $("#config-modal").classList.add("hidden");
  });
}

async function main() {
  await bridge.ready();
  bind();
  await loadTab("pending", 1);
}

main().catch((error) => {
  console.error(error);
  $("#grid").innerHTML = `<p class="empty">页面初始化失败：${esc(error.message || error)}</p>`;
});
