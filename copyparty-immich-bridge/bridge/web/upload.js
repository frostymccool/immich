// The bridge's upload page: sign in with Immich, pick or drop files/folders, plan folders like the phone app,
// upload through the bridge to copyparty (the Web Worker in upload-worker.js), follow each file into Immich, and
// on desktop Chrome/Edge delete originals once they are safe. Plain JS, no build step.
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var LS = { get: function (k) { try { return localStorage.getItem(k) || ''; } catch (e) { return ''; } },
    set: function (k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
    del: function (k) { try { localStorage.removeItem(k); } catch (e) { /* private mode */ } } };

  var params = new URLSearchParams(location.search);
  var adminUser = params.get('user') || '';
  var bridgeToken = adminUser ? LS.get('bridgeToken') : '';
  var immichToken = LS.get('immichUploadToken');
  var me = null, worker = null, wake = null;
  var picked = [];          // {file, rel, handle?, dir?} of the current pick
  var plan = null;          // the bridge's plan for the current pick
  var rows = {};            // key -> {job, el, state, receipt, stage, ...}
  var canDelete = typeof window.showDirectoryPicker === 'function';
  var deleteThisRun = false;
  // Android share target (PWA): Share -> Immich Bridge posts the files to /upload/share, the service worker keeps them
  // and redirects here with ?share=1; the page asks the service worker for them and plans them once signed in.
  var shareMode = params.get('share'), shared = null, shareLost = shareMode === 'lost';
  if (shareMode) {
    try { params.delete('share'); history.replaceState(null, '', location.pathname + (params.toString() ? '?' + params.toString() : '')); } catch (e) { /* old browser */ }
    if (shareMode === '1' && 'serviceWorker' in navigator) {
      navigator.serviceWorker.addEventListener('message', function (e) {
        if (!e.data || e.data.t !== 'share-files') { return; }
        shared = e.data.files || [];
        if (!shared.length) { shared = null; shareLost = true; }
        deliverShare();
      });
      navigator.serviceWorker.ready.then(function (reg) { (navigator.serviceWorker.controller || reg.active).postMessage({ t: 'share-files' }); });
    }
  }
  function deliverShare() {
    if (!worker) { return; }   // not signed in yet: delivered once the upload screen is open
    if (shareLost) { shareLost = false; banner('warn', 'Nothing arrived from the share. Open the app once, then share the files again.'); }
    if (shared) { var list = shared.map(function (f) { return { file: f, rel: f.name }; }); shared = null; take(list); }
  }
  var device = (navigator.userAgentData && navigator.userAgentData.platform) || (/Android/.test(navigator.userAgent) ? 'Android' : /iPhone|iPad/.test(navigator.userAgent) ? 'iOS' : 'browser');

  function el(tag, attrs, text) {
    var e = document.createElement(tag);
    for (var k in (attrs || {})) { if (k === 'class') { e.className = attrs[k]; } else { e.setAttribute(k, attrs[k]); } }
    if (text !== undefined) { e.textContent = text; }
    return e;
  }
  function show(id, on) { $(id).classList.toggle('hidden', !on); }
  function size(n) {
    if (n < 1024) { return n + ' B'; }
    var u = ['KB', 'MB', 'GB', 'TB'], i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
    return n.toFixed(n < 10 ? 1 : 0) + ' ' + u[i];
  }
  function dur(s) {
    if (s == null || !isFinite(s)) { return ''; }
    s = Math.round(s);
    if (s < 60) { return s + ' s'; }
    if (s < 3600) { return Math.floor(s / 60) + ' min ' + (s % 60) + ' s'; }
    return Math.floor(s / 3600) + ' h ' + Math.floor((s % 3600) / 60) + ' min';
  }
  function localDay(ms) {
    var d = new Date(ms), p = function (n) { return (n < 10 ? '0' : '') + n; };
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
  }
  var house = false;        // the sign-in proxy in front of the bridge says who this is; no password on this page
  function headers() {
    var h = { 'X-Upload-Page': '1' };
    if (bridgeToken) { h['X-Bridge-Token'] = bridgeToken; } else if (!house && immichToken) { h['X-Immich-Token'] = immichToken; }
    return h;
  }
  function uq() { return adminUser ? '?user=' + encodeURIComponent(adminUser) : ''; }
  function call(method, path, body) {
    var opt = { method: method, headers: headers(), redirect: 'manual' };
    if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(adminUser ? Object.assign({ user: adminUser }, body) : body); }
    var sep = path.indexOf('?') >= 0 ? '&' : '?';
    return fetch(path + (adminUser && method === 'GET' ? sep + 'user=' + encodeURIComponent(adminUser) : ''), opt).then(function (r) {
      // a sign-in gate in front of the bridge answered instead of the bridge: its session has ended
      if (r.type === 'opaqueredirect' || (r.status === 401 && r.headers.get('x-tinyauth-location'))) {
        gateEnded();
        var g = new Error('Your home sign-in ended.'); g.kind = 'gate'; throw g;
      }
      if (gateBanner && !gatePaused) { gateBanner = false; banner('', ''); }
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) { var e = new Error(j.error || ('HTTP ' + r.status)); e.status = r.status; e.kind = j.kind; e.body = j; throw e; }
        return j;
      });
    });
  }

  // The page can sign in again just by reloading, but a reload forgets the chosen files (browsers don't let a page
  // reopen them), so it reloads by itself only when nothing is chosen. Otherwise: sign in in a second tab, then Resume.
  var gateBanner = false, gatePaused = false;
  function gateEnded() {
    if (!picked.length && !Object.keys(rows).length && !shared) {
      var last = 0, now = Date.now();
      try { last = +sessionStorage.getItem('gateReload') || 0; sessionStorage.setItem('gateReload', String(now)); } catch (e) { last = now; }
      if (now - last > 30000) { location.reload(); return; }
    }
    gateBanner = true;
    banner('bad', 'Your home sign-in ended. Keep this page open so your chosen files are not lost. ');
    var a = el('a', { href: location.pathname, target: '_blank', rel: 'noopener' }, 'Sign in in a new tab');
    $('runBanner').appendChild(a);
    $('runBanner').appendChild(document.createTextNode(gatePaused ? ', then come back and press Resume.' : ', then come back and try again.'));
  }

  // ---- IndexedDB: the queue on this device (a convenience; the receipts on the bridge are the record) --------------
  var dbp = null;
  function db() {
    if (dbp) { return dbp; }
    dbp = new Promise(function (res) {
      try {
        var rq = indexedDB.open('bridge-upload', 1);
        rq.onupgradeneeded = function () { rq.result.createObjectStore('q', { keyPath: 'key' }); };
        rq.onsuccess = function () { res(rq.result); };
        rq.onerror = function () { res(null); };
      } catch (e) { res(null); }
    });
    return dbp;
  }
  function qPut(rec) { return db().then(function (d) { if (!d) { return; } try { d.transaction('q', 'readwrite').objectStore('q').put(rec); } catch (e) { /* full or blocked */ } }); }
  function qAll() {
    return db().then(function (d) {
      if (!d) { return []; }
      return new Promise(function (res) {
        try { var rq = d.transaction('q').objectStore('q').getAll(); rq.onsuccess = function () { res(rq.result || []); }; rq.onerror = function () { res([]); }; } catch (e) { res([]); }
      });
    });
  }
  function qClear(keys) { return db().then(function (d) { if (!d) { return; } try { var s = d.transaction('q', 'readwrite').objectStore('q'); keys.forEach(function (k) { s.delete(k); }); } catch (e) { /* ignore */ } }); }
  function owner() { return adminUser || (me && me.user) || ''; }
  function keyOf(rel, f) { return owner() + '|' + rel + '|' + f.size + '|' + f.lastModified; }

  // ---- start-up -------------------------------------------------------------------------------------------------
  function boot() {
    if (!window.isSecureContext || !(window.crypto && crypto.subtle)) {
      $('hereUrl').textContent = location.origin; show('insecure', true); return;
    }
    var lostAdmin = adminUser && !bridgeToken;
    if (lostAdmin) { adminUser = ''; }
    if (bridgeToken) { loadMe(); return; }
    call('GET', '/api/upload/mode').then(function (j) {
      if (j.signin === 'house') {
        if (immichToken) { call('DELETE', '/api/session').catch(function () { /* ended anyway */ }); }   // from before the home sign-in
        house = true; LS.del('immichUploadToken'); immichToken = '';
      }
      if (lostAdmin && !house) {
        show('signin', true); $('signinErr').textContent = 'Open this page from the bridge page (signed in with the bridge token) to upload for someone, or sign in as yourself.'; show('signinErr', true);
      } else if (house || immichToken) { loadMe(); } else { show('signin', true); }
    }).catch(function (e) { if (e.kind !== 'gate') { banner('bad', e.message); } });
  }
  function loadMe() {
    return call('GET', '/api/upload/me').then(function (j) {
      me = j;
      $('who').textContent = (j.name || j.user) + (adminUser ? ' (admin)' : '');
      show('signOut', !adminUser && !house); show('signin', false);
      show('cpChange', !j.identity_login);
      fillSettings(j.settings);
      if (j.needs_password) { askPassword(); return; }
      show('cplogin', false); show('app', true);
      if (j.no_volume) { banner('bad', 'The bridge can\'t tell which copyparty folder is yours, so nothing can be uploaded yet. Ask whoever runs the bridge.'); }
      startWorker(); checkResume(); deliverShare();
    }).catch(function (e) {
      if (e.kind === 'gate') { return; }   // gateEnded() has said so
      if (house) { show('app', false); banner('bad', e.message); return; }
      if (e.status === 401 && !adminUser) { LS.del('immichUploadToken'); immichToken = ''; show('signin', true); show('app', false); }
      else if (e.status === 404 && e.kind === undefined) { show('signin', true); $('signinErr').textContent = 'This Immich account is not set up as a person on the bridge.'; show('signinErr', true); }
      else { banner('bad', e.message); }
    });
  }
  $('signinForm').onsubmit = function (ev) {
    ev.preventDefault(); show('signinErr', false);
    call('POST', '/api/session', { email: $('email').value.trim(), password: $('password').value }).then(function (j) {
      immichToken = j.token; LS.set('immichUploadToken', j.token); $('password').value = ''; adminUser = ''; bridgeToken = '';
      loadMe();
    }).catch(function (e) { $('signinErr').textContent = e.message; show('signinErr', true); });
  };
  $('signOut').onclick = function () {
    call('DELETE', '/api/session').catch(function () { /* signed out anyway */ });
    LS.del('immichUploadToken'); location.reload();
  };
  function askPassword() {
    show('app', !!worker); show('cplogin', true);
    $('cpUser').textContent = me.cp_user; $('cpVol').textContent = me.volume; $('cpUserIn').value = me.cp_user;
    $('cpPw').focus();
  }
  $('cpForm').onsubmit = function (ev) {
    ev.preventDefault(); show('cpErr', false);
    call('POST', '/api/upload/login', { password: $('cpPw').value, cp_user: $('cpUserIn').value.trim() }).then(function (j) {
      me = j; $('cpPw').value = ''; show('cplogin', false); show('app', true);
      if (!worker) { startWorker(); checkResume(); deliverShare(); } else { banner('', ''); worker.postMessage({ t: 'start' }); }
    }).catch(function (e) { $('cpErr').textContent = e.message; show('cpErr', true); });
  };
  $('cpChange').onclick = function () { askPassword(); };

  // ---- settings -------------------------------------------------------------------------------------------------
  function fillSettings(s) {
    $('setPar').value = String(s.parallel); $('setAuto').checked = s.auto_folders; $('setRecreate').checked = s.recreate_structure;
    $('setSmall').checked = s.smallest_first; $('setDel').checked = s.delete_originals; $('setTrig').value = (s.trigger_extensions || []).join(', ');
    $('optSmallest').checked = s.smallest_first;
    show('setDelWrap', canDelete); show('pickFolderRw', canDelete);
    $('pickNote').textContent = canDelete ? '' : 'This browser can upload but cannot delete your originals; you get a "safe to delete" list instead.';
  }
  $('setSave').onclick = function () {
    var trig = $('setTrig').value.split(/[\s,]+/).filter(Boolean);
    call('PUT', '/api/upload/settings', { parallel: +$('setPar').value, auto_folders: $('setAuto').checked, recreate_structure: $('setRecreate').checked,
      smallest_first: $('setSmall').checked, delete_originals: $('setDel').checked, trigger_extensions: trig }).then(function (j) {
      me = j; fillSettings(j.settings); $('setMsg').textContent = 'Saved.';
      if (worker) { worker.postMessage({ t: 'settings', parallel: j.settings.parallel }); }
    }).catch(function (e) { $('setMsg').textContent = e.message; });
  };

  // ---- worker -----------------------------------------------------------------------------------------------------
  function startWorker() {
    worker = new Worker('/upload/worker.js');
    worker.postMessage({ t: 'auth', headers: headers(), uq: uq() });
    worker.postMessage({ t: 'settings', parallel: me.settings.parallel });
    worker.onmessage = function (ev) { onWorker(ev.data); };
    window.addEventListener('online', function () { worker.postMessage({ t: 'net', online: true }); });
    window.addEventListener('offline', function () { worker.postMessage({ t: 'net', online: false }); });
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'visible') { worker.postMessage({ t: 'net', online: navigator.onLine }); if (running()) { keepAwake(); } }
    });
    window.__uploadWorker = worker;
  }
  function running() { return Object.keys(rows).some(function (k) { return ['pending', 'hashing', 'uploading', 'confirming'].indexOf(rows[k].st) >= 0; }); }
  function keepAwake() {
    if (!('wakeLock' in navigator) || wake) { return; }
    navigator.wakeLock.request('screen').then(function (w) { wake = w; w.addEventListener('release', function () { wake = null; }); }).catch(function () { /* not allowed now */ });
  }
  function letSleep() { if (wake) { wake.release().catch(function () {}); wake = null; } }

  function banner(kind, text) {
    var b = $('runBanner');
    b.className = 'banner' + (kind ? ' ' + kind : '');
    b.textContent = text || '';
    show('runBanner', !!text);
  }
  function onWorker(m) {
    if (m.t === 'run') {
      if (m.st === 'waiting') {
        banner('warn', 'Waiting for the network: ' + (m.why || '') + ' Next check ' + new Date(m.next).toLocaleTimeString() + '. If the bridge is on your home network, check Wi-Fi or the VPN.');
      } else if (m.st === 'attention') {
        if (m.why === 'needs_password') { banner('bad', 'copyparty refused your login. Enter your copyparty password again; nothing more is sent until then.'); askPassword(); }
        else if (m.why === 'gate') { gatePaused = true; gateEnded(); }
        else if (m.why === 'auth_bridge' && house) { banner('bad', 'The bridge no longer recognises you. Reload this page.'); }
        else if (m.why === 'auth_bridge') { banner('bad', 'Your sign-in ended. Sign in again, then press Resume.'); LS.del('immichUploadToken'); show('signin', true); }
        else { banner('bad', 'Needs attention: ' + m.text); }
        setRun('paused');
      } else if (m.st === 'paused') { banner('warn', 'Paused by you.'); setRun('paused'); }
      else if (m.st === 'stopped') { banner('', ''); setRun('stopped'); }
      else if (m.st === 'done') { banner('', ''); setRun('done'); }
      else { gateBanner = gatePaused = false; banner('', ''); setRun('running'); }
      return;
    }
    var row = rows[m.key];
    if (!row) { return; }
    if (m.t === 'hashed') { row.job.ids = m.ids; save(row); return; }
    if (m.t === 'reread') { if (row.onReread) { row.onReread(m); } return; }
    if (m.t === 'file') {
      row.st = m.st;
      if (m.st === 'done') { row.receipt = m.receipt; row.already = m.already; save(row); pollSoon(); }
      if (m.st === 'failed') { row.err = m.err; save(row); }
      if (m.st === 'skipped') { save(row); }
      row.sent = m.sent; row.total = m.total; row.speed = m.speed; row.eta = m.eta; row.pct = m.pct; row.note = m.note;
      paint(row); summary();
    }
  }
  function setRun(st) {
    show('pause', st === 'running'); show('resume', st === 'paused' || st === 'stopped'); show('stop', st === 'running' || st === 'paused');
    if (st === 'running') { keepAwake(); } else { letSleep(); }
    $('wakeNote').textContent = st === 'running'
      ? ('wakeLock' in navigator ? 'The screen is kept on while uploading. ' : '') + 'Keep this page open: switching apps or locking the phone pauses the upload; it carries on when you come back.'
      : '';
  }
  function save(row) {
    var j = row.job;
    qPut({ key: j.key, rel: j.rel, size: j.size, lastModified: j.lastModified, folder: j.folder, name: j.name, ids: j.ids || null,
      st: row.st, receipt: row.receipt || null, owner: owner(), at: Date.now() });
  }

  // ---- picking ----------------------------------------------------------------------------------------------------
  $('pickFiles').onclick = function () { $('fileIn').click(); };
  $('pickFolder').onclick = function () { $('dirIn').click(); };
  $('fileIn').onchange = function () { take(Array.prototype.map.call(this.files, function (f) { return { file: f, rel: f.name }; })); this.value = ''; };
  $('dirIn').onchange = function () { take(Array.prototype.map.call(this.files, function (f) { return { file: f, rel: f.webkitRelativePath || f.name }; })); this.value = ''; };
  function takeDirectory(dir) {
    var out = [];
    function walk(d, prefix) {
      var tasks = [];
      return (async function () {
        for await (var entry of d.values()) {
          if (entry.kind === 'file') { tasks.push(entry.getFile().then(function (h, f) { out.push({ file: f, rel: prefix + h.name, handle: h, dir: d }); }.bind(null, entry))); }
          else if (entry.kind === 'directory' && entry.name[0] !== '.') { tasks.push(walk(entry, prefix + entry.name + '/')); }
        }
        await Promise.all(tasks);
      })();
    }
    return walk(dir, (dir.name || 'picked') + '/').then(function () { take(out, true); });
  }
  $('pickFolderRw').onclick = function () {
    window.showDirectoryPicker({ mode: 'readwrite' }).then(takeDirectory)
      .catch(function (e) { if (e && e.name !== 'AbortError') { banner('bad', 'Could not open that folder: ' + e.message); } });
  };
  // For the page tests (headless Chromium has no folder dialog): a folder handle from the origin's private file system
  // behaves like a picked one, removeEntry included.
  window.__bridgeUploadTest = { takeDirectory: takeDirectory, rows: function () { return rows; } };
  var drop = $('drop');
  ['dragenter', 'dragover'].forEach(function (n) { drop.addEventListener(n, function (e) { e.preventDefault(); drop.classList.add('over'); }); });
  ['dragleave', 'drop'].forEach(function (n) { drop.addEventListener(n, function (e) { e.preventDefault(); drop.classList.remove('over'); }); });
  document.addEventListener('dragover', function (e) { e.preventDefault(); });
  document.addEventListener('drop', function (e) { e.preventDefault(); });
  drop.addEventListener('drop', function (e) {
    var items = e.dataTransfer.items, entries = [];
    if (items && items.length && items[0].webkitGetAsEntry) {
      for (var i = 0; i < items.length; i++) { var en = items[i].webkitGetAsEntry(); if (en) { entries.push(en); } }
      readEntries(entries).then(function (out) { take(out); });
    } else {
      take(Array.prototype.map.call(e.dataTransfer.files, function (f) { return { file: f, rel: f.name }; }));
    }
  });
  function readEntries(entries) {
    var out = [];
    function one(en) {
      if (en.isFile) { return new Promise(function (res) { en.file(function (f) { out.push({ file: f, rel: en.fullPath.replace(/^\//, '') }); res(); }, function () { res(); }); }); }
      if (en.isDirectory) {
        var rd = en.createReader();
        return new Promise(function (res) {
          var all = [];
          (function more() {
            rd.readEntries(function (batch) {
              if (!batch.length) { Promise.all(all.map(one)).then(res); return; }
              all = all.concat(Array.prototype.slice.call(batch)); more();
            }, function () { Promise.all(all.map(one)).then(res); });
          })();
        });
      }
      return Promise.resolve();
    }
    return Promise.all(entries.map(one)).then(function () { return out; });
  }

  // ---- plan -------------------------------------------------------------------------------------------------------
  function b64(buf) {
    var u8 = new Uint8Array(buf), s = '', step = 0x8000;
    for (var i = 0; i < u8.length; i += step) { s += String.fromCharCode.apply(null, u8.subarray(i, i + step)); }
    return btoa(s);
  }
  function take(list, writable) {
    list = list.filter(function (x) { return x.file && x.rel; });
    if (!list.length) { return; }
    picked = list; deleteThisRun = false;
    show('planCard', true); $('groups').textContent = ''; $('planNote').textContent = 'Looking at ' + list.length + ' file' + (list.length === 1 ? '' : 's') + '…';
    show('optDelWrap', !!writable && canDelete); $('optDelete').checked = !!writable && me.settings.delete_originals;
    var tz = ''; try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (e) { tz = ''; }
    // the first 16 bytes of each file: the bridge leaves out files that are not what their name says (camera-app
    // thumbnails named like footage), as the phone app does
    Promise.all(list.map(function (x) { return x.file.slice(0, 16).arrayBuffer().then(b64).catch(function () { return null; }); })).then(function (heads) {
    var files = list.map(function (x, i) { var f = { id: String(i), path: x.rel, size: x.file.size, mtime: x.file.lastModified, mday: localDay(x.file.lastModified) }; if (heads[i] !== null) { f.head = heads[i]; } return f; });
    var body = { files: files, today: localDay(Date.now()), utc_offset_min: -new Date().getTimezoneOffset(), tz: tz };
    return (function round(b, n) {
      return call('POST', '/api/upload/plan', b).then(function (ans) {
        if (!ans.need) { return ans; }
        if (n > 60) { throw new Error('planning took too many rounds'); }
        return Promise.all(ans.need.map(function (r) {
          return list[+r.id].file.slice(r.pos, r.pos + r.len).arrayBuffer().then(function (buf) { return { id: r.id, pos: r.pos, data: b64(buf) }; });
        })).then(function (ranges) { return round({ plan_id: ans.plan_id, ranges: ranges }, n + 1); });
      });
    })(body, 0); }).then(function (ans) { plan = ans; return showPlan(); }).catch(function (e) { $('planNote').textContent = 'Could not plan this upload: ' + e.message; });
  }
  function destOf(g) {
    if (me.settings.auto_folders) { return g.folder; }
    if (me.settings.recreate_structure) { return g.dir; }
    return '';
  }
  function showPlan() {
    var box = $('groups'); box.textContent = '';
    var grouped = 0, folders = {};
    plan.groups.forEach(function (g) { grouped += g.files.length; g.dest = destOf(g); folders[g.dest] = 1; });
    var notMedia = (plan.not_media || []).length, skipped = picked.length - grouped - notMedia;
    $('planNote').textContent = plan.groups.length + ' group' + (plan.groups.length === 1 ? '' : 's') + ', ' + grouped + ' file' + (grouped === 1 ? '' : 's') +
      (skipped ? ' · ' + skipped + ' not camera files (skipped)' : '') + (plan.not_media_note ? ' · ' + plan.not_media_note : '') + '. Checking what is already on the server…';
    // what is already there: a final file with the same size and no .PARTIAL
    return Promise.all(Object.keys(folders).map(function (f) {
      return call('GET', '/api/upload/ls?folder=' + encodeURIComponent(f)).then(function (j) { return [f, j]; }).catch(function () { return [f, null]; });
    })).then(function (lists) {
      var there = {};
      lists.forEach(function (p) { if (p[1]) { p[1].files.forEach(function (x) { if (!x.partial) { there[p[0] + '/' + x.name] = x.size; } }); } });
      var byFolder = {};
      plan.groups.forEach(function (g) { (byFolder[g.folder] = byFolder[g.folder] || []).push(g); });
      plan.groups.forEach(function (g) {
        g.files.forEach(function (f) { f.there = there[g.dest + '/' + f.name] === f.size; });
        g.on = g.files.some(function (f) { return !f.there; });
        var d = el('div', { class: 'group' });
        var head = el('label', { class: 'row' });
        var cb = el('input', { type: 'checkbox' }); cb.checked = g.on; cb.onchange = function () { g.on = cb.checked; };
        head.appendChild(cb);
        head.appendChild(el('b', {}, g.dir || '(top)'));
        head.appendChild(el('span', { class: 'muted' }, g.files.length + ' file' + (g.files.length === 1 ? '' : 's') + ' · ' + size(g.files.reduce(function (a, f) { return a + f.size; }, 0))));
        d.appendChild(head);
        if (me.settings.auto_folders) {
          var r = el('div', { class: 'row', style: 'flex-wrap:nowrap' });
          r.appendChild(el('span', { class: 'muted' }, '→'));
          var sel = el('select', { 'aria-label': 'Destination folder', style: 'flex:1 1 auto;min-width:0' });
          [g.folder].concat(g.alternatives).forEach(function (n) { var o = el('option', {}, n); o.value = n; sel.appendChild(o); });
          var o2 = el('option', {}, 'Type a name…'); o2.value = '\u0000'; sel.appendChild(o2);
          var typed = el('input', { type: 'text', class: 'hidden', placeholder: 'Folder name', 'aria-label': 'Folder name' });
          sel.onchange = function () {
            if (sel.value === '\u0000') { typed.classList.remove('hidden'); typed.value = g.dest; typed.focus(); return; }
            typed.classList.add('hidden'); rename(g.folder, sel.value);
          };
          typed.onchange = function () { var v = clean(typed.value); if (v) { rename(g.folder, v); } };
          r.appendChild(sel);
          d.appendChild(r); d.appendChild(typed);
          g.sel = sel;
        } else {
          d.appendChild(el('div', { class: 'muted' }, '→ /' + (g.dest || '')));
        }
        if (g.earlier) { d.appendChild(el('div', { class: 'muted' }, 'Part of this capture is already in this folder, so the rest goes there too.')); }
        d.appendChild(el('div', { class: 'gfiles muted' }, g.files.map(function (f) { return f.name + (f.there ? ' (already there)' : ''); }).join(' · ')));
        box.appendChild(d);
      });
      function rename(proposed, name) {
        (byFolder[proposed] || []).forEach(function (g) {   // a rename applies to every group in that folder, as in the app
          g.dest = name;
          if (g.sel && g.sel.value !== name && g.sel.value !== '\u0000') {
            if (!Array.prototype.some.call(g.sel.options, function (o) { return o.value === name; })) { var o = el('option', {}, name); o.value = name; g.sel.insertBefore(o, g.sel.lastChild); }
            g.sel.value = name;
          }
        });
      }
      var already = plan.groups.filter(function (g) { return !g.on; }).length;
      $('planNote').textContent = $('planNote').textContent.replace('Checking what is already on the server…', already ? already + ' already on the server (unticked).' : '');
    });
  }
  function clean(s) { return s.replace(/[\\/:*?"<>|\x00-\x1F]/g, ' ').replace(/\s+/g, ' ').trim().replace(/^\.+/, '').trim().slice(0, 100); }
  $('cancelPlan').onclick = function () { show('planCard', false); picked = []; plan = null; };

  $('go').onclick = function () {
    if (!plan) { return; }
    deleteThisRun = !$('optDelWrap').classList.contains('hidden') && $('optDelete').checked;
    var groups = plan.groups.filter(function (g) { return g.on; });
    if ($('optSmallest').checked) { groups = groups.slice().sort(function (a, b) { return tot(a) - tot(b); }); }
    function tot(g) { return g.files.reduce(function (a, f) { return a + f.size; }, 0); }
    qAll().then(function (saved) {
      var old = {}; saved.forEach(function (r) { old[r.key] = r; });
      var jobs = [];
      groups.forEach(function (g) {
        g.files.forEach(function (pf) {
          var p = picked[+pf.id], key = keyOf(p.rel, p.file);
          var prev = old[key];
          var job = { key: key, file: p.file, rel: p.rel, name: pf.name, size: p.file.size, lastModified: p.file.lastModified,
            // an unfinished file keeps the folder it was started in (another folder would meet its own partial: a 422)
            folder: prev && prev.st !== 'done' && typeof prev.folder === 'string' ? prev.folder : g.dest,
            localPath: device + ': ' + p.rel, device: device,
            ids: prev && prev.ids && prev.size === p.file.size ? prev.ids : null };
          var row = rows[key] || { st: 'pending' };
          row.job = job; row.handle = p.handle; row.dir = p.dir; row.immich = pf.immich; row.deleteOn = deleteThisRun && !!p.handle; row.keep = false;
          row.st = 'pending'; rows[key] = row;
          jobs.push(job); save(row);
        });
      });
      show('planCard', false); show('runCard', true); show('resumeCard', false);
      jobs.forEach(function (j) { paint(rows[j.key]); });
      worker.postMessage({ t: 'add', jobs: jobs });
      worker.postMessage({ t: 'start' });
      summary();
    });
  };

  // ---- run controls ----------------------------------------------------------------------------------------------
  $('pause').onclick = function () { worker.postMessage({ t: 'pause' }); };
  $('resume').onclick = function () { worker.postMessage({ t: 'start' }); };
  $('stop').onclick = function () { worker.postMessage({ t: 'stop' }); };
  $('addMore').onclick = function () { $('fileIn').click(); };

  // ---- per-file lines -----------------------------------------------------------------------------------------------
  var STAGES = [['copyparty', 'on copyparty (verified)'], ['nas', 'seen by the bridge'], ['immich', 'in Immich'], ['corrected', 'corrected']];
  function paint(row) {
    if (!row.el) {
      row.el = el('div', { class: 'file' });
      row.el.appendChild(el('div', { class: 'fname' }));
      row.el.appendChild(el('div', { class: 'fact' }));
      var bar = el('div', { class: 'bar' }); bar.appendChild(el('i')); row.el.appendChild(bar);
      row.el.appendChild(el('div', { class: 'fline muted' }));
      row.el.appendChild(el('div', { class: 'stages' }));
      $('files').appendChild(row.el);
    }
    var j = row.job, c = row.el.children;
    c[0].textContent = j.name + '  ·  ' + size(j.size) + (j.folder ? '  →  /' + j.folder : '');
    var line = '', pct = 0;
    if (row.st === 'hashing') { pct = (row.pct || 0) * 100; line = 'Checking the file ' + Math.round(pct) + '%'; }
    else if (row.st === 'uploading') {
      pct = row.total ? row.sent / row.total * 100 : 0;
      line = 'Uploading ' + Math.round(pct) + '% · ' + size(row.sent || 0) + ' / ' + size(row.total || j.size) +
        (row.speed ? ' · ' + size(row.speed) + '/s' : '') + (row.eta ? ' · about ' + dur(row.eta) + ' left' : '');
    } else if (row.st === 'confirming') { pct = 100; line = 'Confirming with copyparty…'; }
    else if (row.st === 'pending') { line = row.note ? 'Waiting: ' + row.note : 'Waiting'; }
    else if (row.st === 'skipped') { line = 'Skipped'; }
    else if (row.st === 'failed') {
      line = (row.err && row.err.text) || 'Failed';
      if (row.err && row.err.detail) { line += ' (' + row.err.detail + ')'; }
    } else if (row.st === 'done') { pct = 100; line = row.already ? 'Already on copyparty (checked chunk by chunk)' : 'Uploaded and checked chunk by chunk'; }
    if (row.stage && row.stage.stage === 'failed') { line += ' · the bridge could not import it: ' + row.stage.detail; }
    if (row.stage && row.stage.stage === 'not_taken') { line += ' · Immich does not take this type; it stays on copyparty'; }
    if (row.delNote) { line += ' · ' + row.delNote; }
    c[2].firstChild.style.width = Math.min(100, pct) + '%';
    c[3].textContent = line;
    c[3].className = 'fline ' + (row.st === 'failed' ? 'bad' : row.st === 'done' ? 'ok' : 'muted');
    // stages
    var s = row.stage ? row.stage.stage : '', on = {
      copyparty: row.st === 'done',
      nas: ['on_nas', 'imported', 'duplicate', 'corrected', 'not_taken'].indexOf(s) >= 0,
      immich: ['imported', 'duplicate', 'corrected'].indexOf(s) >= 0,
      corrected: s === 'corrected' };
    c[4].textContent = '';
    STAGES.forEach(function (st) {
      if (st[0] === 'corrected' && !on.corrected) { return; }
      if ((st[0] === 'immich' || st[0] === 'corrected') && row.stage && !row.stage.immich_type) { return; }
      c[4].appendChild(el('span', { class: on[st[0]] ? 'on' : '' }, (on[st[0]] ? '✓ ' : '· ') + st[1]));
    });
    // actions
    c[1].textContent = '';
    if (['pending', 'hashing', 'uploading', 'confirming'].indexOf(row.st) >= 0) { c[1].appendChild(btn('Skip', function () { worker.postMessage({ t: 'skip', key: j.key }); })); }
    if (row.st === 'failed' || row.st === 'skipped') { c[1].appendChild(btn('Retry', function () { worker.postMessage({ t: 'retry', key: j.key }); })); }
    if (row.deleteOn && !row.deleted && !row.keep && !row.delDone && row.st !== 'failed') { c[1].appendChild(btn('Keep original', function () { row.keep = true; row.delNote = 'original kept (you chose to)'; paint(row); })); }
  }
  function btn(t, f) { var b = el('button', {}, t); b.onclick = f; return b; }
  function summary() {
    var k = Object.keys(rows), c = { done: 0, failed: 0, left: 0 }, bytes = 0;
    k.forEach(function (x) { var r = rows[x]; if (r.st === 'done') { c.done++; } else if (r.st === 'failed') { c.failed++; } else if (r.st !== 'skipped') { c.left++; bytes += r.job.size - (r.sent || 0); } });
    $('runSum').textContent = c.done + ' done · ' + c.left + ' left' + (bytes ? ' (' + size(bytes) + ')' : '') + (c.failed ? ' · ' + c.failed + ' failed' : '');
  }

  // ---- status from the bridge: on copyparty -> on the NAS -> in Immich -> corrected --------------------------------
  var pollT = null;
  function pollSoon() { if (!pollT) { pollT = setTimeout(poll, 3000); } }
  function poll() {
    pollT = null;
    var want = Object.keys(rows).filter(function (k) { var r = rows[k]; return r.receipt && !(r.stage && (r.stage.stage === 'corrected' || r.final)); });
    if (!want.length) { return; }
    call('POST', '/api/upload/status', { ids: want.map(function (k) { return rows[k].receipt; }) }).then(function (j) {
      want.forEach(function (k) {
        var r = rows[k], st = j.files[String(r.receipt)];
        if (!st) { return; }
        r.stage = st;
        r.final = ['corrected', 'failed', 'not_taken'].indexOf(st.stage) >= 0 || ((st.stage === 'imported' || st.stage === 'duplicate') && !st.detail);
        paint(r);
        if (st.safe_to_delete) { safeNow(r); }
      });
      renderSafe();
    }).catch(function () { /* next poll */ }).then(function () { if (Object.keys(rows).some(function (k) { var r = rows[k]; return r.receipt && !r.final && !(r.stage && r.stage.stage === 'corrected'); })) { pollT = setTimeout(poll, 10000); } });
  }

  // ---- delete originals (desktop Chrome/Edge, folder picked with "allow deleting") --------------------------------
  var delChain = Promise.resolve();
  function safeNow(row) {
    if (row.safeSeen) { return; }
    row.safeSeen = true;
    if (row.deleteOn && row.handle && row.dir) { delChain = delChain.then(function () { return deleteOriginal(row); }); }
  }
  function deleteOriginal(row) {
    if (row.keep) { return Promise.resolve(); }
    var j = row.job;
    row.delNote = 'checking the original before deleting it…'; paint(row);
    return row.handle.getFile().then(function (f) {
      if (f.size !== j.size || f.lastModified !== j.lastModified) {
        throw new Error('the original changed after the upload (size or time), so it was kept');
      }
      return new Promise(function (res, rej) {
        row.onReread = function (m) {
          if (m.err) { rej(new Error('could not read the original again (' + m.err + '), so it was kept')); return; }
          if (!m.ids) { row.delNote = 'checking the original ' + Math.round((m.pct || 0) * 100) + '%'; paint(row); return; }
          row.onReread = null; res(m.ids);
        };
        worker.postMessage({ t: 'reread', key: j.key, file: f });
      });
    }).then(function (ids) {
      if (row.keep) { throw new Error('original kept (you chose to)'); }
      return call('POST', '/api/upload/receipts', { id: row.receipt, source_checked: true, chunk_hashes: ids }).catch(function (e) {
        throw new Error(e.status === 409 ? 'the original no longer matches what was uploaded, so it was kept' : 'the bridge did not record the check (' + e.message + '), so it was kept');
      });
    }).then(function () {
      if (row.keep) { throw new Error('original kept (you chose to)'); }
      return row.dir.removeEntry(row.handle.name).catch(function (e) {
        throw new Error('the browser could not delete it (' + (e && e.name === 'NotAllowedError' ? 'permission not given' : e && e.message) + '); it was kept');
      });
    }).then(function () {
      row.deleted = true; row.delDone = true; row.delNote = 'original deleted (checked: it matched the upload)'; paint(row);
      return call('POST', '/api/upload/receipts', { id: row.receipt, source_deleted: true }).catch(function () { /* deleted; the record follows next time */ });
    }).catch(function (e) { row.delDone = true; row.delNote = 'Original kept: ' + e.message.replace(/^original kept: /i, ''); paint(row); });
  }

  // ---- safe-to-delete list (phones, other browsers, or delete switched off) ---------------------------------------
  function renderSafe() {
    var byDir = {};
    Object.keys(rows).forEach(function (k) {
      var r = rows[k];
      if (!r.stage || !r.stage.safe_to_delete || r.deleted) { return; }
      var d = r.job.rel.indexOf('/') >= 0 ? r.job.rel.slice(0, r.job.rel.lastIndexOf('/')) : '(picked files)';
      (byDir[d] = byDir[d] || []).push(r.job.name);
    });
    var dirs = Object.keys(byDir);
    show('safeCard', dirs.length > 0);
    $('safeList').value = dirs.map(function (d) { return d + '/\n' + byDir[d].sort().map(function (n) { return '  ' + n; }).join('\n'); }).join('\n\n');
  }
  $('safeCopy').onclick = function () { navigator.clipboard.writeText($('safeList').value).catch(function () { $('safeList').select(); }); };
  $('safeSave').onclick = function () {
    var a = el('a', { download: 'safe-to-delete.txt', href: URL.createObjectURL(new Blob([$('safeList').value], { type: 'text/plain' })) });
    document.body.appendChild(a); a.click(); a.remove();
  };

  // ---- resume after a reload -------------------------------------------------------------------------------------
  function checkResume() {
    qAll().then(function (saved) {
      var mine = saved.filter(function (r) { return r.owner === owner() && ['done', 'skipped'].indexOf(r.st) < 0; });
      if (!mine.length) { return; }
      var bytes = mine.reduce(function (a, r) { return a + r.size; }, 0);
      $('resumeText').textContent = mine.length + ' file' + (mine.length === 1 ? '' : 's') + ' (' + size(bytes) + ') did not finish, for example ' + mine[0].rel + '.';
      show('resumeCard', true);
      $('resumeForget').onclick = function () { qClear(mine.map(function (r) { return r.key; })); show('resumeCard', false); };
    });
  }

  boot();
})();
