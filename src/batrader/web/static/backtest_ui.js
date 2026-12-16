/*
 * 纯前端回测交互：参数/币种/预设选择 → BTRD 二进制数据（IndexedDB + 内存缓存，
 * 后台 If-None-Match 校验）→ BaBacktest 本地计算（10bp/20bp）→ 指标、年度、净值图。
 *
 * 与 Python 引擎的一致性由 scripts/verify_web_backtest.py 形式化对拍验收。
 */
(() => {
  'use strict';

  const CFG = window.BA_BACKTEST;
  const BT = window.BaBacktest;
  const $ = (id) => document.getElementById(id);
  if (!CFG || !BT || !$('frontendBacktest')) return;

  const D = CFG.defaults;
  const PRESET_MAP = new Map((CFG.presets || []).map((p) => [p.id, p]));
  const DEFAULT_NOTE = $('btPresetNote') ? $('btPresetNote').textContent : '';

  const MEM = new Map();       // interval -> entry（解析后的序列）
  const PENDING = new Map();   // interval -> Promise（并发请求合并）
  const PANELS = new Map();    // interval|etag|symbols -> panel（避免重复构建）
  const state = { runToken: 0, rendered: null };

  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
  const trimNum = (v) => {
    const x = Number(v);
    if (!Number.isFinite(x)) return '—';
    return String(Math.round(x * 1e6) / 1e6);
  };
  const signCls = (v) => (v > 0 ? 'pos' : (v < 0 ? 'neg' : ''));
  const fmtPct = (v, d = 2) => {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—';
    const x = Number(v) * 100;
    return x.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d }) + '%';
  };
  const fmtNum = (v, d = 2) => {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—';
    return Number(v).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  };
  const fmtMult = (v) => {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—';
    return Number(v).toLocaleString('en-US', { maximumFractionDigits: 1 }) + '×';
  };
  const fmtBytes = (bytes) => {
    if (!Number.isFinite(bytes)) return '—';
    if (bytes >= 1024 * 1024) return (bytes / 1024 / 1024).toFixed(2) + ' MB';
    return (bytes / 1024).toFixed(1) + ' KB';
  };
  const fmtTime = (sec) => new Date(sec * 1000).toISOString().slice(0, 16).replace('T', ' ');
  const fmtPctInput = (pct) => trimNum(pct) + '%';

  // ---------- IndexedDB 本地缓存（可用时） ----------

  const DB_NAME = 'batrader-backtest';
  const DB_VERSION = 1;
  const STORE = 'series';
  let dbPromise = null;

  function openDb() {
    if (!('indexedDB' in window)) return Promise.resolve(null);
    if (!dbPromise) {
      dbPromise = new Promise((resolve) => {
        let req;
        try { req = indexedDB.open(DB_NAME, DB_VERSION); } catch (e) { resolve(null); return; }
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE, { keyPath: 'key' });
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => resolve(null);
        req.onblocked = () => resolve(null);
      });
    }
    return dbPromise;
  }

  async function idbGet(key) {
    const db = await openDb();
    if (!db) return null;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(STORE, 'readonly');
        const req = tx.objectStore(STORE).get(key);
        req.onsuccess = () => resolve(req.result || null);
        req.onerror = () => resolve(null);
      } catch (e) { resolve(null); }
    });
  }

  async function idbPut(rec) {
    const db = await openDb();
    if (!db) return;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(STORE, 'readwrite');
        tx.objectStore(STORE).put(rec);
        tx.oncomplete = () => resolve();
        tx.onerror = () => resolve();
        tx.onabort = () => resolve();
      } catch (e) { resolve(); }
    });
  }

  // ---------- 数据加载：内存 → IndexedDB → 网络；后台 ETag 校验 ----------

  function makeEntry(interval, series, bytes, etag, origin, fetchMs) {
    return {
      interval,
      series,
      bytes,
      etag: etag || null,
      origin,
      fetchMs: fetchMs || 0,
      rows: series.nRows,
      loadedAt: Date.now(),
      verified: false,
      revalidated: origin === 'network',
      revalidating: false,
      revalidateError: null,
    };
  }

  async function requestSeries(interval, etag) {
    const headers = {};
    if (etag) headers['If-None-Match'] = etag;
    const t0 = performance.now();
    const url = '/api/backtest-data?interval=' + encodeURIComponent(interval);
    const resp = await fetch(url, { headers, cache: 'no-store' });
    if (resp.status === 304) return { notModified: true, fetchMs: performance.now() - t0 };
    if (!resp.ok) {
      let detail = 'HTTP ' + resp.status;
      try {
        const j = await resp.json();
        if (j && (j.detail || j.error)) detail = j.detail || j.error;
      } catch (e) { /* 非 JSON 错误响应 */ }
      throw new Error(detail);
    }
    const buffer = await resp.arrayBuffer();
    const fetchMs = performance.now() - t0;
    const series = BT.parseSeries(buffer);
    return {
      notModified: false,
      fetchMs,
      buffer,
      etag: resp.headers.get('etag'),
      series,
    };
  }

  function fetchSeries(interval, etag) {
    if (PENDING.has(interval)) return PENDING.get(interval);
    const p = (async () => {
      let out = await requestSeries(interval, etag);
      if (out.notModified) {
        const cur = MEM.get(interval);
        if (cur) {
          cur.fetchMs = out.fetchMs;
          cur.verified = true;
          cur.revalidated = true;
          return { entry: cur, notModified: true, fetchMs: out.fetchMs };
        }
        out = await requestSeries(interval, null);
      }
      const entry = makeEntry(interval, out.series, out.buffer.byteLength, out.etag, 'network', out.fetchMs);
      MEM.set(interval, entry);
      idbPut({
        key: interval,
        etag: out.etag,
        buffer: out.buffer,
        bytes: out.buffer.byteLength,
        rows: out.series.nRows,
        savedAt: Date.now(),
      }).catch(() => {});
      return { entry, notModified: false, fetchMs: out.fetchMs };
    })();
    PENDING.set(interval, p);
    return p.finally(() => PENDING.delete(interval));
  }

  function backgroundRevalidate(interval, entry) {
    if (entry.revalidating || entry.revalidated) return;
    entry.revalidating = true;
    updateStatusOnly(interval);
    fetchSeries(interval, entry.etag).then((res) => {
      entry.revalidating = false;
      if (res.notModified) {
        entry.revalidated = true;
        entry.verified = true;
        updateStatusOnly(interval);
      } else if (state.rendered && state.rendered.interval === interval) {
        // 数据已更新：静默重算并重绘
        run();
      }
    }).catch((err) => {
      entry.revalidating = false;
      entry.revalidateError = err && err.message ? err.message : String(err);
      updateStatusOnly(interval);
    });
  }

  async function ensureSeries(interval) {
    const mem = MEM.get(interval);
    if (mem) {
      if (!mem.revalidated && !mem.revalidating) backgroundRevalidate(interval, mem);
      return { entry: mem, source: 'memory' };
    }
    const rec = await idbGet(interval);
    if (rec && rec.buffer) {
      try {
        const series = BT.parseSeries(rec.buffer);
        const entry = makeEntry(interval, series, rec.buffer.byteLength, rec.etag, 'idb', 0);
        MEM.set(interval, entry);
        backgroundRevalidate(interval, entry);
        return { entry, source: 'idb' };
      } catch (e) { /* 缓存损坏，回退网络 */ }
    }
    const res = await fetchSeries(interval, null);
    return { entry: res.entry, source: 'network' };
  }

  // ---------- 表单 ----------

  function setField(id, value) {
    const node = $(id);
    if (!node) return;
    node.value = String(value);
  }

  function applyParams(interval, n, entryPct, exitPct, topK) {
    const ivSel = $('btInterval');
    if (ivSel && [...ivSel.options].some((o) => o.value === interval)) ivSel.value = interval;
    setField('btN', n);
    setField('btEntry', trimNum(entryPct));
    setField('btExit', trimNum(exitPct));
    setField('btTopK', topK);
  }

  function applyDefault() {
    applyParams(D.interval, D.n, D.entry * 100, D.exit * 100, D.top_k);
    document.querySelectorAll('#btSymbols input[type=checkbox]').forEach((box) => {
      box.checked = D.universe.includes(box.value);
    });
    const presetEl = $('btPreset');
    if (presetEl) presetEl.value = '__default';
    if ($('btPresetNote')) $('btPresetNote').textContent = DEFAULT_NOTE;
  }

  function applyPreset(id) {
    if (id === '__default') {
      applyDefault();
      return;
    }
    const p = PRESET_MAP.get(id);
    if (!p) return;
    applyParams(p.interval, p.n, p.entry * 100, p.exit * 100, p.top_k);
    if ($('btPresetNote')) {
      $('btPresetNote').textContent =
        `${p.label} · ${p.note}；成本按 ${trimNum(D.cost_bps)}bp / ${trimNum(D.cost_bps_stress)}bp 双口径计算。`;
    }
  }

  function customNote() {
    return `自定义参数；信号在 bar 收盘产生、下一根生效，成本按 ${trimNum(D.cost_bps)}bp / ${trimNum(D.cost_bps_stress)}bp 双口径计算。`;
  }

  function markCustom() {
    const presetEl = $('btPreset');
    if (presetEl && presetEl.value !== '__custom') presetEl.value = '__custom';
    if ($('btPresetNote')) $('btPresetNote').textContent = customNote();
  }

  function readInput() {
    const symbols = [...document.querySelectorAll('#btSymbols input[type=checkbox]:checked')]
      .map((box) => box.value);
    if (!symbols.length) throw new Error('至少选择一个币种');
    const interval = $('btInterval').value;
    if (!CFG.intervals.includes(interval)) throw new Error('周期不可用：' + interval);
    const n = Number($('btN').value);
    if (!Number.isFinite(n) || Math.floor(n) !== n || n < 2) throw new Error('N 需为不小于 2 的整数');
    if (n > 20000) throw new Error('N 过大（上限 20000）');
    const entryPct = Number($('btEntry').value);
    const exitPct = Number($('btExit').value);
    if (!Number.isFinite(entryPct) || !Number.isFinite(exitPct)) throw new Error('开仓/平仓阈值需为数字');
    if (Math.abs(entryPct) > 1000 || Math.abs(exitPct) > 1000) throw new Error('开仓/平仓阈值超出合理范围（±1000%）');
    const topK = Number($('btTopK').value);
    if (!Number.isFinite(topK) || Math.floor(topK) !== topK || topK < 1) throw new Error('Top K 需为正整数');
    if (topK > symbols.length) throw new Error(`Top K（${topK}）不能超过所选币种数（${symbols.length}）`);
    return {
      symbols,
      interval,
      n,
      entry: entryPct / 100,
      exit: exitPct / 100,
      top_k: topK,
    };
  }

  // ---------- 计算与渲染 ----------

  function getPanel(entry, input) {
    const key = `${input.interval}|${entry.etag || entry.loadedAt}|${input.symbols.join(',')}|${D.start_ms}`;
    let panel = PANELS.get(key);
    if (!panel) {
      panel = BT.buildPanel(entry.series, input.symbols, D.start_ms, 6);
      if (PANELS.size >= 32) PANELS.delete(PANELS.keys().next().value);
      PANELS.set(key, panel);
    }
    if (!panel.n) throw new Error('所选币种与起点区间内没有可用数据');
    return panel;
  }

  function showError(msg) {
    const box = $('btError');
    if (!box) return;
    box.textContent = msg;
    box.hidden = false;
  }

  function sourceLabel(entry, source) {
    if (source === 'network') {
      return '网络下载' + (entry.fetchMs ? ` ${entry.fetchMs.toFixed(0)}ms` : '');
    }
    const base = source === 'idb' ? 'IndexedDB 本地缓存' : '内存缓存';
    if (entry.revalidating) return base + ' · 后台校验中';
    if (entry.revalidateError) return `${base} · 校验失败，使用本地缓存`;
    return base + (entry.verified ? ' · 已校验 304' : '');
  }

  function renderMeta(r) {
    const { panel, entry, source, input } = r;
    const first = fmtTime(panel.times[0]);
    const last = fmtTime(panel.times[panel.n - 1]);
    const src = sourceLabel(entry, source)
      + (entry.revalidateError ? `（${entry.revalidateError}）` : '');
    $('btMeta').innerHTML = [
      `<span>区间 ${first} → ${last}（${panel.n} 根 ${esc(input.interval)} bar）</span>`,
      `<span>数据 ${entry.rows} 行 / ${fmtBytes(entry.bytes)}</span>`,
      `<span>来源 ${esc(src)}</span>`,
      `<span>参数 N${input.n} · ${fmtPctInput(input.entry * 100)} / ${fmtPctInput(input.exit * 100)} · top${input.top_k} · ${esc(input.symbols.join(' / '))}</span>`,
    ].join('');
  }

  function renderMetrics(m10, m20) {
    const rows = [
      ['总收益', fmtPct(m10.total), fmtPct(m20.total), signCls(m10.total), signCls(m20.total)],
      ['终值倍数', fmtMult(m10.wealth), fmtMult(m20.wealth), 'teal', ''],
      ['CAGR', fmtPct(m10.cagr), fmtPct(m20.cagr), signCls(m10.cagr), signCls(m20.cagr)],
      ['最大回撤', fmtPct(m10.mdd), fmtPct(m20.mdd), 'neg', 'neg'],
      ['Calmar', fmtNum(m10.calmar, 2), fmtNum(m20.calmar, 2), '', ''],
      ['Sharpe', fmtNum(m10.sharpe, 2), fmtNum(m20.sharpe, 2), '', ''],
      ['样本外总收益', fmtPct(m10.oos && m10.oos.total), fmtPct(m20.oos && m20.oos.total),
        signCls(m10.oos && m10.oos.total), signCls(m20.oos && m20.oos.total)],
      ['样本外最大回撤', fmtPct(m10.oos && m10.oos.mdd), fmtPct(m20.oos && m20.oos.mdd), 'neg', 'neg'],
      ['持仓占比', fmtPct(m10.exposure, 1), fmtPct(m20.exposure, 1), '', ''],
      ['年换手', fmtNum(m10.turnover_annual, 1) + '×', fmtNum(m20.turnover_annual, 1) + '×', '', ''],
      ['调仓次数', String(m10.switches), String(m20.switches), '', ''],
      ['回测 bar 数', String(m10.bars), String(m20.bars), '', ''],
    ];
    $('btMetrics').innerHTML =
      '<thead><tr><th>指标</th><th>10bp</th><th>20bp</th></tr></thead><tbody>'
      + rows.map(([k, a, b, ca, cb]) =>
        `<tr><td>${k}</td><td class="${ca}">${a}</td><td class="${cb}">${b}</td></tr>`).join('')
      + '</tbody>';
  }

  function renderYearly(y10, y20) {
    const years = [...new Set([...Object.keys(y10), ...Object.keys(y20)])]
      .sort((a, b) => Number(a) - Number(b));
    if (!years.length) { $('btYearly').innerHTML = ''; return; }
    const maxAbs = Math.max(1e-9, ...years.flatMap((y) => [
      Math.abs(y10[y] || 0), Math.abs(y20[y] || 0),
    ]));
    const body = years.map((y) => {
      const a = y10[y];
      const b = y20[y];
      const width = Math.max(2, Math.round(Math.abs(a || 0) / maxAbs * 110));
      return `<tr>
        <td>${y}</td>
        <td class="${signCls(a)}">${fmtPct(a)}</td>
        <td class="${signCls(b)}">${fmtPct(b)}</td>
        <td><span class="bt-yrbar${(a || 0) < 0 ? ' down' : ''}" style="width:${width}px"></span></td>
      </tr>`;
    }).join('');
    $('btYearly').innerHTML = `<div class="panel-head"><b>年度收益</b><span class="hint">10bp / 20bp 双口径</span></div>
      <div class="tablewrap"><table>
        <thead><tr><th>年度</th><th>10bp</th><th>20bp</th><th style="width:130px">10bp 年度柱</th></tr></thead>
        <tbody>${body}</tbody>
      </table></div>`;
  }

  function drawChart(times, nav10, nav20) {
    const cv = $('btChart');
    if (!cv) return;
    const cssW = Math.max(240, Math.floor(cv.clientWidth || 420));
    const cssH = 190;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    cv.width = Math.round(cssW * dpr);
    cv.height = Math.round(cssH * dpr);
    const ctx = cv.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);
    const padL = 42, padR = 10, padT = 10, padB = 20;
    const w = cssW - padL - padR;
    const h = cssH - padT - padB;
    const n = nav10.length;
    if (n < 2) return;

    let lo = Infinity, hi = -Infinity;
    for (let i = 0; i < n; i += 1) {
      const a = Math.log(nav10[i]);
      if (a < lo) lo = a;
      if (a > hi) hi = a;
      const b = Math.log(nav20[i]);
      if (b < lo) lo = b;
      if (b > hi) hi = b;
    }
    if (!(hi > lo)) hi = lo + 1;
    const x = (i) => padL + (i / (n - 1)) * w;
    const y = (v) => padT + (1 - (Math.log(v) - lo) / (hi - lo)) * h;

    ctx.font = '10px -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif';
    ctx.strokeStyle = '#171f2c';
    ctx.fillStyle = '#5d6b80';
    ctx.lineWidth = 1;
    for (let k = 0; k <= 3; k += 1) {
      const yy = padT + (k / 3) * h;
      ctx.beginPath();
      ctx.moveTo(padL, yy);
      ctx.lineTo(padL + w, yy);
      ctx.stroke();
      const val = Math.exp(hi - (k / 3) * (hi - lo));
      ctx.textBaseline = 'middle';
      ctx.fillText((val >= 10 ? val.toFixed(0) : val.toFixed(1)) + '×', 4, yy);
    }
    ctx.textBaseline = 'top';
    const y0 = new Date(times[0] * 1000).getUTCFullYear();
    const y1 = new Date(times[n - 1] * 1000).getUTCFullYear();
    ctx.fillText(String(y0), padL, padT + h + 4);
    const y1Text = String(y1);
    ctx.fillText(y1Text, padL + w - ctx.measureText(y1Text).width, padT + h + 4);

    const stride = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(w * 2))));
    const line = (arr, color, width) => {
      ctx.strokeStyle = color;
      ctx.lineWidth = width;
      ctx.lineJoin = 'round';
      ctx.beginPath();
      let first = true;
      for (let i = 0; i < n; i += stride) {
        const px = x(i), py = y(arr[i]);
        if (first) { ctx.moveTo(px, py); first = false; } else ctx.lineTo(px, py);
      }
      if ((n - 1) % stride !== 0) ctx.lineTo(x(n - 1), y(arr[n - 1]));
      ctx.stroke();
    };
    line(nav20, 'rgba(45,212,191,.85)', 1.2);
    line(nav10, '#f5b84b', 1.8);
  }

  function updateStatusOnly(interval) {
    const r = state.rendered;
    if (!r || r.interval !== interval) return;
    const entry = r.entry;
    const suffix = entry.revalidating
      ? ' · 后台校验中…'
      : (entry.revalidateError ? ' · 校验失败，使用本地缓存' : (entry.verified ? ' · 已校验 304' : ''));
    const statusEl = $('btStatus');
    if (statusEl) {
      statusEl.className = 'hint';
      statusEl.textContent = `计算 ${r.computeMs.toFixed(1)}ms · ${r.panel.n} 根 bar · 纯浏览器本地计算${suffix}`;
    }
    if ($('btMeta')) renderMeta(r);
  }

  function renderResult() {
    const r = state.rendered;
    if (!r) return;
    const { panel, res10, res20, input, entry, source } = r;
    $('btError').hidden = true;
    $('btResult').hidden = false;
    const statusEl = $('btStatus');
    const suffix = (source === 'idb' || source === 'memory')
      ? (entry.revalidating ? ' · 后台校验中…'
        : (entry.revalidateError ? ' · 校验失败，使用本地缓存' : (entry.verified ? ' · 已校验 304' : '')))
      : '';
    statusEl.className = 'hint';
    statusEl.textContent = `计算 ${r.computeMs.toFixed(1)}ms · ${panel.n} 根 bar · 纯浏览器本地计算${suffix}`;
    renderMeta(r);
    renderMetrics(res10.metrics, res20.metrics);
    renderYearly(res10.yearly, res20.yearly);
    $('btChartNote').textContent =
      `${fmtTime(panel.times[0])} → ${fmtTime(panel.times[panel.n - 1])} · `
      + `${panel.n} 根 ${input.interval} bar · 对数轴起点归一`;
    drawChart(panel.times, res10.nav, res20.nav);
  }

  async function run() {
    const token = ++state.runToken;
    const runBtn = $('btRun');
    const statusEl = $('btStatus');
    if (runBtn) runBtn.disabled = true;
    if ($('btError')) $('btError').hidden = true;

    let input;
    try {
      input = readInput();
    } catch (err) {
      if (token === state.runToken && runBtn) runBtn.disabled = false;
      if (statusEl) { statusEl.textContent = '参数待修正'; statusEl.className = 'hint bt-status-err'; }
      showError(err.message);
      return;
    }
    if (statusEl) { statusEl.textContent = `加载 ${input.interval} 数据…`; statusEl.className = 'hint'; }

    let loaded;
    try {
      loaded = await ensureSeries(input.interval);
    } catch (err) {
      if (token !== state.runToken) return;
      if (runBtn) runBtn.disabled = false;
      if (statusEl) { statusEl.textContent = '数据加载失败'; statusEl.className = 'hint bt-status-err'; }
      showError('数据加载失败：' + (err && err.message ? err.message : String(err)));
      return;
    }
    if (token !== state.runToken) return;

    let entry = loaded.entry;
    let source = loaded.source;
    let missing = input.symbols.filter((s) => !entry.series.columns[s]);
    if (missing.length) {
      try {
        const res = await fetchSeries(input.interval, null);
        entry = res.entry;
        source = 'network';
      } catch (err) {
        if (token !== state.runToken) return;
        if (runBtn) runBtn.disabled = false;
        showError('数据加载失败：' + (err && err.message ? err.message : String(err)));
        return;
      }
      missing = input.symbols.filter((s) => !entry.series.columns[s]);
      if (missing.length) {
        if (token !== state.runToken) return;
        if (runBtn) runBtn.disabled = false;
        showError('该周期数据不含币种：' + missing.join(', '));
        return;
      }
    }
    if (token !== state.runToken) return;

    const t0 = performance.now();
    let panel, res10, res20;
    try {
      panel = getPanel(entry, input);
      const cfg = {
        interval: input.interval,
        n: input.n,
        entry: input.entry,
        exit: input.exit,
        top_k: input.top_k,
        oos_start_ms: D.oos_start_ms,
      };
      res10 = BT.runBacktest(panel, cfg, D.cost_bps);
      res20 = BT.runBacktest(panel, cfg, D.cost_bps_stress);
    } catch (err) {
      if (token !== state.runToken) return;
      if (runBtn) runBtn.disabled = false;
      if (statusEl) { statusEl.textContent = '计算失败'; statusEl.className = 'hint bt-status-err'; }
      showError(err && err.message ? err.message : String(err));
      return;
    }
    const computeMs = performance.now() - t0;
    if (token !== state.runToken) return;
    if (runBtn) runBtn.disabled = false;

    state.rendered = {
      interval: input.interval,
      entry,
      source,
      input,
      panel,
      res10,
      res20,
      computeMs,
    };
    renderResult();
  }

  // ---------- 事件绑定 ----------

  const presetEl = $('btPreset');
  if (presetEl) {
    presetEl.addEventListener('change', () => {
      const id = presetEl.value;
      if (id === '__custom') {
        if ($('btPresetNote')) $('btPresetNote').textContent = customNote();
        return;
      }
      applyPreset(id);
      run();
    });
  }
  const intervalEl = $('btInterval');
  if (intervalEl) {
    intervalEl.addEventListener('change', () => { markCustom(); run(); });
  }
  ['btN', 'btEntry', 'btExit', 'btTopK'].forEach((id) => {
    const node = $(id);
    if (!node) return;
    node.addEventListener('change', () => { markCustom(); run(); });
  });
  document.querySelectorAll('#btSymbols input[type=checkbox]').forEach((box) => {
    box.addEventListener('change', () => { markCustom(); run(); });
  });
  const runBtn = $('btRun');
  if (runBtn) runBtn.addEventListener('click', () => { run(); });

  let resizeTimer = null;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      const r = state.rendered;
      if (r && !$('btResult').hidden) {
        drawChart(r.panel.times, r.res10.nav, r.res20.nav);
      }
    }, 120);
  });

  applyDefault();
  run();
})();
