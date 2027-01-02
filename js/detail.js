(function () {
  "use strict";

  var $ = function (selector, root) { return (root || document).querySelector(selector); };
  var detailEl = $("#detail");
  var loadingEl = $("#loading");
  var errorEl = $("#error");
  var toastEl = $("#toast");
  var toastTimer = 0;
  var currentItem = null;
  var currentCatalog = null;
  var currentLinks = [];

  function routeCode() {
    var match = location.pathname.match(/^\/movie\/([^/]+)\/?$/i);
    var raw = match ? match[1] : new URLSearchParams(location.search).get("code");
    try { raw = decodeURIComponent(raw || ""); } catch (err) {}
    return String(raw || "").trim().toUpperCase();
  }
  var code = routeCode();

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[ch];
    });
  }

  function toast(message) {
    toastEl.textContent = message;
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.classList.remove("show"); }, 2800);
  }

  // The main page's disclaimer is stored under ltx.disclaimer = "1".
  (function setupGate() {
    var gate = $("#gate");
    var accepted = false;
    try { accepted = localStorage.getItem("ltx.disclaimer") === "1"; } catch (err) {}
    if (!accepted && gate && typeof gate.showModal === "function") {
      document.documentElement.style.overflow = "hidden";
      gate.showModal();
    }
    gate.addEventListener("cancel", function (event) { event.preventDefault(); });
    $("#gateAgree").addEventListener("click", function () {
      try { localStorage.setItem("ltx.disclaimer", "1"); } catch (err) {}
      document.documentElement.style.overflow = "";
      gate.close();
    });
    $("#gateLeave").addEventListener("click", function () { location.replace("about:blank"); });
  })();

  (function setupBackLink() {
    try {
      if (!document.referrer) return;
      var ref = new URL(document.referrer);
      if (ref.origin === location.origin && !/^\/movie\//i.test(ref.pathname)) {
        $("#backLink").href = ref.pathname + ref.search + ref.hash;
      }
    } catch (err) {}
  })();

  function openCacheDb() {
    return new Promise(function (resolve) {
      var request;
      try { request = indexedDB.open("jasna_db", 1); } catch (err) { resolve(null); return; }
      request.onupgradeneeded = function () {
        try { request.result.createObjectStore("cache"); } catch (err) {}
      };
      request.onsuccess = function () { resolve(request.result); };
      request.onerror = function () { resolve(null); };
    });
  }

  async function readCache() {
    var db = await openCacheDb();
    if (!db) return null;
    return new Promise(function (resolve) {
      try {
        var request = db.transaction("cache", "readonly").objectStore("cache").get("live_movies");
        request.onsuccess = function () { resolve(request.result || null); };
        request.onerror = function () { resolve(null); };
      } catch (err) { resolve(null); }
    });
  }

  function writeCache(value) {
    return new Promise(function (resolve) {
      openCacheDb().then(function (db) {
        if (!db) { resolve(false); return; }
        try {
          var tx = db.transaction("cache", "readwrite");
          tx.objectStore("cache").put(value, "live_movies");
          tx.oncomplete = function () { resolve(true); };
          tx.onerror = function () { resolve(false); };
        } catch (err) { resolve(false); }
      });
    });
  }

  async function fetchRuntime() {
    var parts = ["data/app/00.json", "data/app/01.json", "data/app/02.json", "data/app/03.json"];
    var controller = new AbortController();
    var timer = setTimeout(function () { controller.abort(); }, 60000);
    try {
      var responses = await Promise.all(parts.map(function (url) {
        return fetch("/" + url, { signal: controller.signal, cache: "no-cache" });
      }));
      if (!responses.every(function (response) { return response && response.ok; })) {
        throw new Error("HTTP " + (responses.find(function (r) { return !r.ok; }) || {}).status);
      }
      var buffers = await Promise.all(responses.map(function (response) { return response.arrayBuffer(); }));
      var total = buffers.reduce(function (sum, buf) { return sum + buf.byteLength; }, 0);
      var bytes = new Uint8Array(total);
      var offset = 0;
      buffers.forEach(function (buf) {
        bytes.set(new Uint8Array(buf), offset);
        offset += buf.byteLength;
      });
      return JSON.parse(new TextDecoder("utf-8").decode(bytes));
    } finally {
      clearTimeout(timer);
    }
  }

  function showError(title, message) {
    loadingEl.hidden = true;
    detailEl.hidden = true;
    errorEl.hidden = false;
    $("#errorTitle").textContent = title;
    $("#errorText").textContent = message;
    document.title = code + " 未找到 · Jasna-LTX 资源库";
  }

  function findItem(data) {
    if (!data || !Array.isArray(data.items)) return null;
    return data.items.find(function (item) { return String(item.code || "").toUpperCase() === code; }) || null;
  }

  function genreLabel(catalog, key) {
    var entry = catalog && catalog.genres ? catalog.genres[key] : null;
    return Array.isArray(entry) && entry.length ? entry[0] : "";
  }

  function bigCover(item) {
    var url = item.cover || "";
    if (!url || url.indexOf("/api/img?") !== 0) return url;
    var query = new URLSearchParams(url.slice(url.indexOf("?") + 1));
    if (!query.has("u")) return url;
    query.set("w", "900");
    query.delete("h");
    query.delete("a");
    return "/api/img?" + query.toString();
  }

  function parseLink(link) {
    var text = String(link || "");
    if (/^ed2k:\/\//i.test(text)) {
      var parts = text.split("|");
      var name = parts[2] || "";
      try { name = decodeURIComponent(name); } catch (err) {}
      return { type: "ed2k", name: name, size: Number(parts[3]) || 0, raw: text };
    }
    if (/^magnet:\?/i.test(text)) {
      var query = new URLSearchParams(text.slice(text.indexOf("?") + 1));
      return { type: "magnet", name: query.get("dn") || "", size: Number(query.get("xl")) || 0, raw: text };
    }
    return { type: "link", name: "", size: 0, raw: text };
  }

  function fmtSize(bytes) {
    var value = Number(bytes) || 0;
    if (!value) return "大小未知";
    if (value >= 1e9) return (value / 1e9).toFixed(2) + " GB";
    if (value >= 1e6) return (value / 1e6).toFixed(1) + " MB";
    if (value >= 1e3) return (value / 1e3).toFixed(0) + " KB";
    return value + " B";
  }

  function fmtAddedAgo(timestamp) {
    var diff = Date.now() - Number(timestamp || 0);
    if (!isFinite(diff) || diff < 0) return "";
    var minutes = Math.floor(diff / 60000);
    if (minutes < 1) return "刚刚入库";
    if (minutes < 60) return minutes + " 分钟前入库";
    var hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + " 小时前入库";
    var days = Math.floor(hours / 24);
    if (days < 45) return days + " 天前入库";
    return fmtDate(timestamp) + " 入库";
  }

  function fmtDate(timestamp) {
    var date = new Date(Number(timestamp || 0));
    if (isNaN(date.getTime())) return "";
    var month = String(date.getMonth() + 1).padStart(2, "0");
    var day = String(date.getDate()).padStart(2, "0");
    return date.getFullYear() + "-" + month + "-" + day;
  }

  function siteName(url) {
    try {
      var host = new URL(url).hostname.toLowerCase();
      if (host.indexOf("javdb") >= 0) return "JavDB";
      if (host.indexOf("javbus") >= 0) return "JavBus";
      return host.replace(/^www\./, "");
    } catch (err) { return "原始页面"; }
  }

  function wantedCodes() {
    try {
      var parsed = JSON.parse(localStorage.getItem("ltx.want") || "[]");
      return Array.isArray(parsed) ? parsed : [];
    } catch (err) { return []; }
  }

  function isWanted(itemCode) { return wantedCodes().indexOf(itemCode) >= 0; }

  function toggleWanted(itemCode) {
    var codes = wantedCodes().filter(function (x) { return typeof x === "string"; });
    var index = codes.indexOf(itemCode);
    if (index >= 0) codes.splice(index, 1); else codes.push(itemCode);
    try { localStorage.setItem("ltx.want", JSON.stringify(codes)); } catch (err) { return index < 0; }
    return index < 0;
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (err) {}
    try {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
      document.body.appendChild(area);
      area.select();
      var ok = document.execCommand("copy");
      area.remove();
      return ok;
    } catch (err) { return false; }
  }

  function similarItems(item, catalog, limit) {
    var actors = new Set(item.actors || []);
    var genres = new Set(item.genres || []);
    var scored = [];
    catalog.items.forEach(function (other) {
      if (other.code === item.code || !other.cover) return;
      var score = 0;
      if (item.maker && other.maker === item.maker) score += 1;
      (other.actors || []).forEach(function (actor) { if (actors.has(actor)) score += 3; });
      (other.genres || []).forEach(function (genre) { if (genres.has(genre)) score += 1; });
      if (score > 0) scored.push([score, other]);
    });
    scored.sort(function (a, b) {
      return b[0] - a[0] || Number(b[1].score || 0) - Number(a[1].score || 0);
    });
    return scored.slice(0, limit).map(function (entry) { return entry[1]; });
  }

  function render(item, catalog) {
    currentItem = item;
    currentCatalog = catalog;
    currentLinks = (item.links || []).map(parseLink).filter(function (link) { return link.raw; });
    var links = currentLinks;
    var actors = (item.actors || []).filter(Boolean);
    var genres = (item.genres || []).map(function (key) {
      return { key: key, label: genreLabel(catalog, key) };
    }).filter(function (genre) { return genre.label; });
    var rating = Number(item.score);
    var hasRating = isFinite(rating) && rating > 0;
    var votes = Number(item.votes) || 0;
    var firstLink = links[0] || null;
    var resourceSummary = links.length === 1 && firstLink
      ? firstLink.type.toUpperCase() + " · " + fmtSize(firstLink.size)
      : links.length + " 个资源";
    var subtitle = item.title_zh && item.title_zh !== item.title ? item.title_zh : "";
    var addedAgo = fmtAddedAgo(item.added_at);
    var addedDate = fmtDate(item.added_at);
    var url = item.url || "";
    var cover = bigCover(item);
    var wanted = isWanted(item.code);
    var sourceName = siteName(url);

    var coverHtml = cover
      ? '<img id="detailCover" src="' + esc(cover) + '" alt="' + esc(item.code) + ' 完整封面" width="900" height="605">'
      : '<div class="cover-empty">暂无封面</div>';
    var signals = '<span class="signal">' + esc(item.date || "发行日期未知") + '</span>';
    if (hasRating) {
      signals = '<span class="signal score">★ ' + rating.toFixed(2) +
        (votes ? ' <small>' + esc(votes.toLocaleString("zh-CN")) + ' 人评价</small>' : "") + '</span>' + signals;
    }
    signals += '<span class="signal">' + (item.pending ? "待确认资源" : "已确认资源") + '</span>';

    var primaryButtons = links.length
      ? '<div class="primary-row">' +
          '<button class="btn primary" type="button" data-action="download">＋ 添加到下载</button>' +
          '<button class="btn" type="button" data-action="copy-link" data-index="0">⧉ 复制 ' + esc(firstLink.type) +
          (firstLink.size ? ' · ' + fmtSize(firstLink.size) : "") + '</button>' +
        '</div>'
      : '<div class="primary-row"><span class="btn">这部作品暂无下载资源</span></div>';

    var subActions = '<div class="sub-actions">' +
      '<button class="mini' + (wanted ? ' wanted' : '') + '" id="wantButton" type="button" data-action="want" aria-pressed="' + wanted + '">' +
        (wanted ? '♥ 已加入想看' : '♡ 加入想看') + '</button>' +
      '<button class="mini" type="button" data-action="copy-code">复制番号</button>' +
      (item.shot ? '<a class="mini" href="' + esc(item.shot) + '" target="_blank" rel="noopener noreferrer">查看截图 ↗</a>' : "") +
      (url ? '<a class="mini" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(sourceName) + ' 页面 ↗</a>' : "") +
      '</div>';

    var facts = '<dl class="facts">' +
      '<div class="fact"><dt>演员</dt><dd lang="ja">' + (actors.length ? actors.map(esc).join("、") : "未知") + '</dd></div>' +
      '<div class="fact"><dt>发行日期</dt><dd>' + esc(item.date || "未知") + '</dd></div>' +
      '<div class="fact"><dt>片商</dt><dd lang="ja">' + esc(item.maker || "未知") + '</dd></div>' +
      '<div class="fact"><dt>导演</dt><dd lang="ja">' + esc(item.director || "—") + '</dd></div>' +
      '<div class="fact"><dt>资源</dt><dd>' + esc(resourceSummary) + '</dd></div>' +
      '<div class="fact"><dt>入库时间</dt><dd>' + esc(addedDate || "未知") + '</dd></div>' +
      '</dl>';

    var actorChips = actors.length
      ? '<div class="section-label">演员</div><div class="chips">' + actors.map(function (actor) {
          return '<a class="chip actor" lang="ja" href="/?actor=' + encodeURIComponent(actor) + '">' + esc(actor) + '</a>';
        }).join("") + '</div>'
      : "";
    var genreChips = genres.length
      ? '<div class="section-label">影片标签</div><div class="chips">' + genres.map(function (genre) {
          return '<a class="chip" href="/?genre=' + encodeURIComponent(genre.key) + '">' + esc(genre.label) + '</a>';
        }).join("") + '</div>'
      : "";
    var footerLeft = "完整封面 · 演职员信息 · 本地化标签";

    var resourceRows = links.map(function (link, index) {
      var displayName = link.name || item.code + " 资源 #" + (index + 1);
      return '<div class="resource">' +
        '<span class="type">' + esc(link.type) + '</span>' +
        '<span class="name" title="' + esc(displayName) + '">' + esc(displayName) + '</span>' +
        '<span class="size">' + esc(fmtSize(link.size)) + '</span>' +
        '<button class="mini copy-res" type="button" data-action="copy-link" data-index="' + index + '">复制链接</button>' +
        '</div>';
    }).join("");
    if (!resourceRows) resourceRows = '<p class="note">暂无可下载资源。</p>';

    var related = similarItems(item, catalog, 4);
    var relatedHtml = related.length
      ? '<div class="sim-grid">' + related.map(function (other) {
          return '<a class="sim-card" href="/movie/' + encodeURIComponent(other.code) + '">' +
            '<div class="sim-thumb"><img loading="lazy" src="' + esc(other.cover) + '" alt=""></div>' +
            '<div class="sim-body"><div class="sim-code">' + esc(other.code) + '</div>' +
            '<div class="sim-title">' + esc(other.title_zh || other.title || "") + '</div></div></a>';
        }).join("") + '</div>'
      : '<p class="note">暂时没有可推荐的相似影片。</p>';

    detailEl.innerHTML =
      '<div class="hero">' +
        '<div class="cover-card">' + coverHtml +
          '<div class="cover-caption"><span>完整封面 · 不裁切</span><span>' + esc(item.code) + '</span></div>' +
        '</div>' +
        '<aside class="detail">' +
          '<div class="detail-main">' +
            '<div class="eyebrow"><span class="code-pill">' + esc(item.code) + '</span>' +
              '<span class="status-pill' + (item.pending ? " pending" : "") + '">' + (item.pending ? "待确认" : "已确认") + '</span>' +
              (addedAgo ? '<span class="mini-date">' + esc(addedAgo) + '</span>' : "") +
            '</div>' +
            '<h1 lang="ja">' + esc(item.title || item.title_zh || item.code) + '</h1>' +
            (subtitle ? '<p class="title-zh" lang="zh-CN">' + esc(subtitle) + '</p>' : "") +
            '<div class="signals">' + signals + '</div>' +
            primaryButtons + subActions + facts + actorChips + genreChips +
          '</div>' +
          '<div class="detail-foot"><span>' + footerLeft + '</span>' +
            (url ? '<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">在 ' + esc(sourceName) + ' 查看详情 ↗</a>' : '<span></span>') +
          '</div>' +
        '</aside>' +
      '</div>' +
      '<div class="below">' +
        '<section class="section"><h2>资源下载 <b>' + links.length + '</b></h2><div class="resource-list">' + resourceRows + '</div>' +
          '<p class="note" style="margin:12px 0 0">链接来自公开数据快照，复制后可用于支持 ed2k / 磁力链接的下载工具。</p></section>' +
        '<section class="section"><h2>相似影片 <b>' + related.length + '</b></h2>' + relatedHtml + '</section>' +
      '</div>';

    loadingEl.hidden = true;
    errorEl.hidden = true;
    detailEl.hidden = false;
    $("#crumb").textContent = item.code + " · 作品详情";
    document.title = item.code + " · " + (item.title_zh || item.title || "作品详情") + " · Jasna-LTX";
  }

  detailEl.addEventListener("click", async function (event) {
    var button = event.target.closest("[data-action]");
    if (!button || !currentItem) return;
    var action = button.getAttribute("data-action");
    if (action === "copy-code") {
      var copiedCode = await copyText(currentItem.code);
      toast(copiedCode ? "已复制番号 " + currentItem.code : "复制失败，请手动选择番号");
      return;
    }
    if (action === "copy-link") {
      var index = Number(button.getAttribute("data-index")) || 0;
      var link = currentLinks[index];
      if (!link) return;
      var copied = await copyText(link.raw);
      toast(copied ? "已复制 " + link.type + " 链接" : "复制失败，请打开资源链接手动复制");
      return;
    }
    if (action === "want") {
      var wanted = toggleWanted(currentItem.code);
      button.textContent = wanted ? "♥ 已加入想看" : "♡ 加入想看";
      button.classList.toggle("wanted", wanted);
      button.setAttribute("aria-pressed", String(wanted));
      toast(wanted ? "已加入想看，可在资源库的「想看」里找到" : "已从想看移除");
      return;
    }
    if (action === "download") {
      var primary = currentLinks[0];
      if (!primary) { toast("这部作品暂时没有可用资源"); return; }
      var ok = await copyText(primary.raw);
      toast(ok ? "已复制 " + primary.type + " 链接，可直接粘贴到下载工具" : "复制失败，请点击下方资源旁的「复制链接」");
    }
  });

  async function boot() {
    if (!code) {
      showError("链接里没有作品番号", "请从资源库点击封面进入作品详情。");
      return;
    }
    var cached = null;
    try { cached = await readCache(); } catch (err) {}
    var cachedItem = findItem(cached);
    var shownVersion = null;
    if (cachedItem) {
      render(cachedItem, cached);
      shownVersion = cached.runtime_version;
    }
    try {
      var fresh = await fetchRuntime();
      if (!cached || fresh.runtime_version !== cached.runtime_version) {
        writeCache(fresh).catch(function () {});
      }
      var freshItem = findItem(fresh);
      if (!freshItem) {
        showError("没有找到这部作品", "它可能已从当前数据快照中移除，或链接里的番号写错了。");
        return;
      }
      if (!cachedItem || fresh.runtime_version !== shownVersion) render(freshItem, fresh);
    } catch (err) {
      if (!cachedItem) {
        showError("读取作品数据失败", "请检查网络连接后重试。");
      }
    }
  }

  boot();
})();
