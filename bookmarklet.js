/* erobook 擷取腳本：讀取目前頁面的標題、作者、標籤，開啟 erobook 並帶入新增表單。
   只在使用者的瀏覽器裡執行，資料放在網址的 # 後面交給本機的 erobook，不經過任何外部伺服器。
   註解一律用這種寫法（不用雙斜線），因為整段會被放進書籤的網址裡。 */
(function () {
  var BASE = '__BASE__';

  function text(el) {
    return el ? el.textContent.replace(/\s+/g, ' ').trim() : '';
  }
  function texts(root, selector) {
    return Array.prototype.map.call(root.querySelectorAll(selector), text).filter(Boolean);
  }
  function meta(doc, selector) {
    var el = doc.querySelector(selector);
    return el ? (el.getAttribute('content') || '').replace(/\s+/g, ' ').trim() : '';
  }
  function cleanUrl(doc, loc) {
    var canonical = doc.querySelector('link[rel="canonical"]');
    var href = canonical && canonical.getAttribute('href');
    if (href && /^https?:\/\//.test(href)) return href;
    return loc.origin + loc.pathname + loc.search.replace(/([?&])(utm_[^=&]*|fbclid|gclid)=[^&]*/g, '$1').replace(/[?&]+$/, '');
  }

  /* ---------- DMM（FANZA 同人） ---------- */
  var DMM_CREATOR_LABELS = ['シナリオ', 'イラスト', '原作', '原画', '漫画', '作画', '声優', '音楽'];

  function dmm(doc, d) {
    var h1 = doc.querySelector('h1.productTitle__txt');
    if (h1) {
      var copy = h1.cloneNode(true);
      Array.prototype.forEach.call(copy.querySelectorAll('span'), function (s) { s.remove(); });
      d.title = text(copy);
    }
    if (!d.title) d.title = meta(doc, 'meta[property="og:title"]');
    var circle = text(doc.querySelector('.circleName__txt'));
    if (circle) d.creators.push({ role: 'サークル', name: circle });

    Array.prototype.forEach.call(doc.querySelectorAll('.productInformation dt, dl.informationList dt'), function (dt) {
      var label = text(dt);
      var dd = dt.nextElementSibling;
      if (!dd) return;
      var values = texts(dd, 'a');
      if (!values.length && text(dd)) values = [text(dd)];
      if (label === '作者') d.authors = d.authors.concat(values);
      else if (DMM_CREATOR_LABELS.indexOf(label) >= 0) values.forEach(function (v) { d.creators.push({ role: label, name: v }); });
      else if (label === 'ジャンル' || label === '題材') d.tags = d.tags.concat(values);
      else if (label === 'シリーズ') d.notes.push('系列：' + values.join('、'));
    });
  }

  /* ---------- wnacg ----------
     標題格式：(活動) [社團 (作者)] 日文原名｜中文譯名 (原作) [語言] [漢化組] */
  function splitNames(s) {
    return s.split(/\s*[、，,]\s*/).map(function (x) { return x.trim(); }).filter(Boolean);
  }
  function stripTail(s, parens, brackets) {
    var m;
    for (;;) {
      if ((m = /\s*\[([^\]]*)\]\s*$/.exec(s))) { brackets.unshift(m[1].trim()); s = s.slice(0, m.index); continue; }
      if ((m = /\s*[(（]([^)）]*)[)）]\s*$/.exec(s))) { parens.unshift(m[1].trim()); s = s.slice(0, m.index); continue; }
      return s.trim();
    }
  }
  function wnacgTitle(raw, d) {
    var s = raw.replace(/\s+/g, ' ').trim();
    var m;
    var parens = [];
    var brackets = [];
    var lead = [];
    while ((m = /^[(（]([^)）]*)[)）]\s*/.exec(s))) { lead.push(m[1].trim()); s = s.slice(m[0].length); }
    if ((m = /^\[([^\]]+)\]\s*/.exec(s))) {
      var who = m[1].trim();
      s = s.slice(m[0].length);
      var inner = /^(.*?)\s*[(（]([^)）]+)[)）]\s*$/.exec(who);
      if (inner) {
        if (inner[1].trim()) d.creators.push({ role: '社團', name: inner[1].trim() });
        who = inner[2];
      }
      d.authors = splitNames(who);
    }
    s = stripTail(s, parens, brackets);
    var parts = s.split(/\s*[｜|]\s*/).map(function (p) { return stripTail(p, parens, brackets); }).filter(Boolean);
    d.title = parts[0] || s;
    if (parts.length > 1) d.notes.push('譯名：' + parts.slice(1).join('｜'));
    brackets = lead.concat(brackets).filter(Boolean);
    if (brackets.length) d.notes.push('版本：' + brackets.join('、'));
    parens.filter(Boolean).forEach(function (p) { d.tags.push(p); });
  }
  function wnacg(doc, d) {
    wnacgTitle(text(doc.querySelector('#bodywrap h2')), d);
    d.tags = d.tags.concat(texts(doc, '.uwconn a.tagshow'));
  }

  /* ---------- 主流程 ---------- */
  function extract(doc, loc) {
    var d = {
      v: 1,
      site: loc.hostname.replace(/^www\./, ''),
      url: cleanUrl(doc, loc),
      title: '',
      authors: [],
      creators: [],
      tags: [],
      notes: [],
      rule: 'generic'
    };
    try {
      if (doc.querySelector('h1.productTitle__txt') && /(^|\.)dmm\.co\.jp$/.test(loc.hostname)) {
        d.rule = 'dmm';
        dmm(doc, d);
      } else if (doc.querySelector('#bodywrap h2') && doc.querySelector('.uwconn')) {
        d.rule = 'wnacg';
        wnacg(doc, d);
      }
    } catch (e) {
      d.error = String(e);
    }
    if (!d.title) d.title = meta(doc, 'meta[property="og:title"]') || (doc.title || '').replace(/\s+/g, ' ').trim();
    return d;
  }

  /* 測試用：有掛這個函式時只交出 extract，不開分頁 */
  if (typeof window.__erobookTest === 'function') {
    window.__erobookTest(extract);
    return;
  }
  var data = extract(document, location);
  window.open(BASE + '#capture=' + encodeURIComponent(JSON.stringify(data)), '_blank', 'noopener');
})();
