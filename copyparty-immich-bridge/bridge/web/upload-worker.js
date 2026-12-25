// Upload engine for the bridge's upload page (a Web Worker). Speaks up2k to copyparty THROUGH the bridge
// (/api/upload/handshake, /api/upload/chunk), with the same rules as the phone app
// (mobile/lib/services/copyparty/copyparty_uploader.service.dart, copyparty_network_watch.dart):
// - chunk size = copyparty's up2k_chunksize, exactly (a protocol invariant, never tuned)
// - chunk id = base64url(sha512(chunk)[:33]); each chunk is read from File.slice and hashed on its own
// - handshake -> send the needed chunks -> handshake again until nothing is needed; a FIRST handshake that needs
//   nothing means the file is already there: no confirm is sent (a confirm would make copyparty add a duplicate name)
// - a needed chunk id we did not compute is reported loudly, never dropped
// - network: wait 5 s, 10 s, 30 s, then every 60 s; after the network comes back, 5 quick checks 2 s apart; give up
//   after 30 min; a refused login stops at once. Stall: no bytes for 15 s -> probe; abort after 45 s without progress;
//   3 recoveries without progress on one file -> needs attention.
'use strict';

var H = {};            // auth headers for the bridge (X-Immich-Token, or X-Bridge-Token)
var UQ = '';           // ?user=<id> for the admin
var PAR = 4;           // parallel chunk POSTs
var jobs = [];         // queue, in upload order
var running = false, paused = false, stopped = false;
var online = true, netEvent = 0;
var current = null;    // the job being uploaded

var STALL_PROBE_MS = 15000, STALL_ABORT_MS = 45000, MAX_RECOVERIES = 3;
var WAIT_STEPS = [5000, 10000, 30000], WAIT_EVERY = 60000, WAIT_GIVE_UP = 30 * 60000;
var QUICK_CHECKS = 5, QUICK_GAP = 2000, BUSY_RETRIES = 3;

function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
function post(m) { self.postMessage(m); }

function chunkSize(size) {
  var cs = 1048576, step = 524288;
  for (;;) {
    for (var mul = 1; mul <= 2; mul++) {
      var n = size <= 0 ? 0 : Math.ceil(size / cs);
      if (n <= 256 || (cs >= 33554432 && n <= 4096)) { return cs; }
      cs += step; step *= mul;
    }
  }
}
function b64url(u8) {
  var s = '';
  for (var i = 0; i < u8.length; i++) { s += String.fromCharCode(u8[i]); }
  return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}
async function chunkId(blob) {
  var d = new Uint8Array(await crypto.subtle.digest('SHA-512', await blob.arrayBuffer()));
  return b64url(d.subarray(0, 33));
}
async function hashFile(job, onPct) {
  var cs = chunkSize(job.size), ids = [];
  for (var pos = 0; pos < job.size; pos += cs) {
    if (job.cancel) { throw stopErr(); }
    ids.push(await chunkId(job.file.slice(pos, Math.min(job.size, pos + cs))));
    if (onPct) { onPct(Math.min(job.size, pos + cs) / Math.max(1, job.size)); }
  }
  return ids;
}

function err(kind, text, detail, extra) { var e = new Error(text); e.kind = kind; e.detail = detail || ''; e.extra = extra || {}; return e; }
function stopErr() { return err('cancelled', 'Stopped'); }
var NET_KINDS = { unreachable: 1, timeout: 1, server: 1, network: 1, aborted: 1, stall: 1 };

// A sign-in gate in front of the bridge (a forward-auth proxy) answers for it once its session ends: browsers get a
// redirect to another site, other clients a 401 naming the login page. Neither is the bridge's own answer.
function gateSaysNo(r) { return r.type === 'opaqueredirect' || (r.status === 401 && !!r.headers.get('x-tinyauth-location')); }
function gateErr() { return err('gate', 'Your home sign-in ended.'); }
function attentionFor(p) { return p === 'gate' ? gateErr() : err(p === 'password' ? 'needs_password' : 'auth_bridge', 'Sign in again to carry on.'); }

async function api(path, body) {
  var r;
  try {
    r = await fetch(path + UQ, { method: 'POST', redirect: 'manual', headers: Object.assign({ 'Content-Type': 'application/json' }, H), body: JSON.stringify(body) });
  } catch (e) {
    throw err('network', "Can't reach the bridge. Check you are on home Wi-Fi or that the VPN is connected.", String(e && e.message || e));
  }
  if (gateSaysNo(r)) { throw gateErr(); }
  var j = {};
  try { j = await r.json(); } catch (e) { j = {}; }
  if (!r.ok) { throw fromAnswer(r.status, j); }
  return j;
}
function fromAnswer(status, j) {
  var kind = j.kind || (status >= 500 ? 'server' : 'other');
  if (status === 401 && kind !== 'needs_password') { kind = 'auth_bridge'; }
  return err(kind, j.error || ('HTTP ' + status), j.detail || ('HTTP ' + status), { retry_after: j.retry_after, partial_at: j.partial_at, status: status });
}

async function probe() {
  try {
    var r = await fetch('/api/upload/me' + UQ, { headers: H, cache: 'no-store', redirect: 'manual' });
    if (gateSaysNo(r)) { return 'gate'; }
    if (r.status === 401) {
      var j = {}; try { j = await r.json(); } catch (e) { /* none */ }
      return j.kind === 'needs_password' ? 'password' : 'signin';
    }
    return r.ok ? 'ok' : 'down';
  } catch (e) { return 'down'; }
}

// Waits until the bridge answers again (the app's CopypartyNetworkWaiter). Returns 'ok', or throws needs-attention.
async function waitForNetwork(why) {
  var start = Date.now(), i = 0, seenEvent = netEvent;
  for (;;) {
    if (stopped) { throw stopErr(); }
    var delay = i < WAIT_STEPS.length ? WAIT_STEPS[i] : WAIT_EVERY;
    post({ t: 'run', st: 'waiting', why: why, next: Date.now() + delay });
    var until = Date.now() + delay;
    while (Date.now() < until) {
      if (stopped || paused) { throw stopErr(); }
      if (netEvent !== seenEvent) { break; }
      await sleep(250);
    }
    if (netEvent !== seenEvent) {
      seenEvent = netEvent;
      for (var q = 0; q < QUICK_CHECKS; q++) {
        var p1 = await probe();
        if (p1 === 'ok') { post({ t: 'run', st: 'running' }); return; }
        if (p1 !== 'down') { throw attentionFor(p1); }
        await sleep(QUICK_GAP);
      }
    }
    var p = await probe();
    if (p === 'ok') { post({ t: 'run', st: 'running' }); return; }
    if (p !== 'down') { throw attentionFor(p); }
    if (Date.now() - start > WAIT_GIVE_UP) {
      throw err('attention', 'No connection to the bridge for 30 minutes. Check Wi-Fi or the VPN, then press Resume.');
    }
    i++;
  }
}

function sendChunk(job, wark, cid, start, end, onLoaded) {
  return new Promise(function (resolve, reject) {
    var x = new XMLHttpRequest();
    job.xhrs.add(x);
    x.open('POST', '/api/upload/chunk' + UQ);
    for (var k in H) { x.setRequestHeader(k, H[k]); }
    x.setRequestHeader('Content-Type', 'application/octet-stream');
    x.setRequestHeader('X-Up2k-Wark', wark);
    x.setRequestHeader('X-Up2k-Hash', cid);
    x.upload.onprogress = function (e) { onLoaded(e.loaded); };
    x.onload = function () {
      job.xhrs.delete(x);
      if (x.status === 401 && x.getResponseHeader('x-tinyauth-location')) { reject(gateErr()); return; }
      var j = {}; try { j = JSON.parse(x.responseText || '{}'); } catch (e) { j = {}; }
      if (x.status === 200) { onLoaded(end - start); resolve(); } else { reject(fromAnswer(x.status, j)); }
    };
    x.onerror = function () { job.xhrs.delete(x); reject(err('network', "Can't reach the bridge.", 'chunk upload failed')); };
    x.onabort = function () { job.xhrs.delete(x); reject(job.abortWhy || err('aborted', 'Interrupted')); };
    x.send(job.file.slice(start, end));
  });
}

function abortJob(job, why) {
  job.abortWhy = why;
  job.xhrs.forEach(function (x) { try { x.abort(); } catch (e) { /* gone */ } });
}

// Uploads the needed chunks of one handshake, parallel, with the stall watch.
async function sendNeeded(job, hs) {
  var cs = hs.chunk_size, ids = job.ids, todo = [];
  var seen = {};
  hs.need.forEach(function (h) {
    if (seen[h]) { return; }
    seen[h] = 1;
    var i = ids.indexOf(h);
    todo.push({ h: h, start: i * cs, end: Math.min(job.size, (i + 1) * cs) });
  });
  var need = todo.reduce(function (a, c) { return a + (c.end - c.start); }, 0);
  var already = job.size - need, loaded = {}, lastBytes = -1;
  job.lastProgress = Date.now();
  function bytes() { var s = already; for (var k in loaded) { s += loaded[k]; } return s; }
  var t0 = Date.now(), b0 = bytes();
  function report() {
    var b = bytes(), dt = (Date.now() - t0) / 1000, speed = dt > 1 ? (b - b0) / dt : 0;
    if (b !== lastBytes) { lastBytes = b; job.lastProgress = Date.now(); job.progressed = true; }
    post({ t: 'file', key: job.key, st: 'uploading', sent: b, total: job.size, speed: speed,
      eta: speed > 0 ? (job.size - b) / speed : null });
  }
  var watch = setInterval(async function () {
    var quiet = Date.now() - job.lastProgress;
    if (quiet > STALL_ABORT_MS) { abortJob(job, err('stall', 'No progress for 45 s')); return; }
    if (quiet > STALL_PROBE_MS && !job.probing) {
      job.probing = true;
      var p = await probe();
      job.probing = false;
      if (p !== 'ok') { abortJob(job, err('stall', 'The connection dropped')); }
    }
  }, 5000);
  var tick = setInterval(report, 1000);
  try {
    var next = 0, firstErr = null;
    async function lane() {
      while (next < todo.length && !firstErr) {
        var c = todo[next++];
        try {
          await sendChunk(job, hs.wark, c.h, c.start, c.end, function (n) { loaded[c.h] = n; });
        } catch (e) { if (!firstErr) { firstErr = e; abortJob(job, e); } }
      }
    }
    var lanes = [];
    for (var l = 0; l < Math.max(1, PAR); l++) { lanes.push(lane()); }
    await Promise.all(lanes);
    if (firstErr) { throw firstErr; }
    report();
  } finally {
    clearInterval(watch); clearInterval(tick);
  }
}

async function uploadJob(job) {
  job.xhrs = new Set(); job.cancel = false; job.abortWhy = null;
  if (!job.ids) {
    post({ t: 'file', key: job.key, st: 'hashing', sent: 0, total: job.size });
    job.ids = await hashFile(job, function (f) { post({ t: 'file', key: job.key, st: 'hashing', pct: f, total: job.size }); });
    post({ t: 'hashed', key: job.key, ids: job.ids });
  }
  var body = { folder: job.folder, name: job.name, size: job.size, lmod: Math.floor(job.lastModified / 1000), hash: job.ids,
    local_path: job.localPath, device: job.device, mtime_ms: job.lastModified };
  var first = true, rounds = 0, busy = 0;
  for (;;) {
    if (job.cancel || stopped || paused) { throw job.skip ? err('skipped', 'Skipped') : stopErr(); }
    var hs;
    try {
      hs = await api('/api/upload/handshake', body);
    } catch (e) {
      if (e.kind === 'busy' && busy < BUSY_RETRIES) { busy++; await sleep((e.extra.retry_after || 30) * 1000); continue; }
      throw e;
    }
    if (hs.unmatched && hs.unmatched.length) {
      throw err('other', 'copyparty asked for parts of this file the page did not compute. It was NOT marked as uploaded.',
        hs.unmatched.length + ' unknown chunk ids');
    }
    if (!hs.need.length) {
      post({ t: 'file', key: job.key, st: 'done', sent: job.size, total: job.size, receipt: hs.receipt, already: first,
        name: hs.name });
      return;
    }
    if (++rounds > 4) { throw err('other', 'copyparty still needs parts of this file after they were sent.', 'confirm did not complete'); }
    first = false;
    post({ t: 'file', key: job.key, st: 'uploading', sent: 0, total: job.size });
    await sendNeeded(job, hs);
    post({ t: 'file', key: job.key, st: 'confirming', sent: job.size, total: job.size });
  }
}

async function run() {
  if (running) { return; }
  running = true; stopped = false;
  post({ t: 'run', st: 'running' });
  try {
    for (;;) {
      if (paused) { post({ t: 'run', st: 'paused' }); return; }
      if (stopped) { post({ t: 'run', st: 'stopped' }); return; }
      var job = jobs.find(function (j) { return j.st === 'pending'; });
      if (!job) { post({ t: 'run', st: 'done' }); return; }
      current = job;
      job.recoveries = job.recoveries || 0;
      try {
        job.progressed = false;
        await uploadJob(job);
        job.st = 'done';
      } catch (e) {
        if (e.kind === 'cancelled' && !job.skip) { job.st = 'pending'; continue; }
        if (job.skip || e.kind === 'skipped') { job.st = 'skipped'; post({ t: 'file', key: job.key, st: 'skipped' }); continue; }
        if (e.kind === 'needs_password' || e.kind === 'auth_bridge' || e.kind === 'gate') {
          job.st = 'pending'; paused = true;
          post({ t: 'file', key: job.key, st: 'pending' });
          post({ t: 'run', st: 'attention', why: e.kind, text: e.message, detail: e.detail });
          return;
        }
        if (e.kind === 'guard') {
          job.st = 'pending';
          post({ t: 'run', st: 'waiting', why: e.message, next: Date.now() + (e.extra.retry_after || 60) * 1000 });
          await sleep((e.extra.retry_after || 60) * 1000);
          continue;
        }
        if (e.kind === 'rehandshake') { job.st = 'pending'; continue; }
        if (NET_KINDS[e.kind]) {
          job.st = 'pending';
          job.recoveries = job.progressed ? 1 : job.recoveries + 1;
          if (job.recoveries > MAX_RECOVERIES) {
            paused = true;
            post({ t: 'run', st: 'attention', why: 'stall', text: 'The upload keeps stopping without progress (' + job.name +
              '). A VPN or link that drops large transfers can do this. Check the connection, then press Resume.' });
            return;
          }
          post({ t: 'file', key: job.key, st: 'pending', note: e.message });
          try { await waitForNetwork(e.message); } catch (w) {
            if (w.kind === 'cancelled') { continue; }
            paused = true;
            post({ t: 'run', st: 'attention', why: w.kind, text: w.message });
            return;
          }
          continue;
        }
        job.st = 'failed';
        post({ t: 'file', key: job.key, st: 'failed', err: { kind: e.kind, text: e.message, detail: e.detail, partial_at: e.extra.partial_at } });
      }
    }
  } finally {
    running = false; current = null;
  }
}

async function reread(m) {
  // The delete check: read the original again and compute every chunk id; the page compares with the receipt.
  try {
    var ids = await hashFile({ file: m.file, size: m.file.size, cancel: false }, function (f) { post({ t: 'reread', key: m.key, pct: f }); });
    post({ t: 'reread', key: m.key, ids: ids });
  } catch (e) {
    post({ t: 'reread', key: m.key, err: String(e && e.message || e) });
  }
}

self.onmessage = function (ev) {
  var m = ev.data;
  if (m.t === 'auth') { H = m.headers || {}; UQ = m.uq || ''; return; }
  if (m.t === 'settings') { PAR = Math.max(1, Math.min(8, m.parallel || 4)); return; }
  if (m.t === 'add') {
    m.jobs.forEach(function (j) {
      if (jobs.some(function (x) { return x.key === j.key && x.st !== 'failed' && x.st !== 'skipped'; })) { return; }
      jobs = jobs.filter(function (x) { return x.key !== j.key; });
      j.st = 'pending'; jobs.push(j);
    });
    return;
  }
  if (m.t === 'start') { paused = false; stopped = false; run(); return; }
  if (m.t === 'pause') { paused = true; if (current) { abortJob(current, stopErr()); current.cancel = true; } return; }
  if (m.t === 'stop') {
    stopped = true;
    if (current) { abortJob(current, stopErr()); current.cancel = true; }
    if (!running) { post({ t: 'run', st: 'stopped' }); }
    return;
  }
  if (m.t === 'retry') {
    jobs.forEach(function (j) { if (j.key === m.key && (j.st === 'failed' || j.st === 'skipped')) { j.st = 'pending'; j.skip = false; } });
    if (!running && !paused) { run(); }
    return;
  }
  if (m.t === 'skip') {
    jobs.forEach(function (j) {
      if (j.key !== m.key) { return; }
      if (j === current) { j.skip = true; j.cancel = true; abortJob(j, err('skipped', 'Skipped')); }
      else if (j.st === 'pending') { j.st = 'skipped'; post({ t: 'file', key: j.key, st: 'skipped' }); }
    });
    return;
  }
  if (m.t === 'net') { online = m.online; if (m.online) { netEvent++; } return; }
  if (m.t === 'reread') { reread(m); return; }
  if (m.t === 'selftest') {
    // for the page tests: the chunk size and ids computed here must equal copyparty's own
    Promise.all((m.blobs || []).map(function (b) { return chunkId(b); })).then(function (ids) {
      post({ t: 'selftest', sizes: (m.sizes || []).map(chunkSize), ids: ids });
    });
  }
};
