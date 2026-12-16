/*
 * baTrader 纯前端回测引擎：与 Python strategy/backtest.py 逐位对齐。
 *
 * 只做三件事：
 *   1) 解析 /api/backtest-data 的 BTRD 二进制
 *   2) 按 load_panel 口径重建面板（ffill limit=6 / start 截断 / dropna all）
 *   3) px_ma 动量 + 滞回状态机 + 净值/指标/年度收益
 *
 * 既可在浏览器当全局 BaBacktest，也可在 Node 里 require 做形式化对拍。
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.BaBacktest = factory();
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const BARS_PER_YEAR = {
    '1h': 24 * 365,
    '4h': 6 * 365,
    '6h': 4 * 365,
    '8h': 3 * 365,
    '12h': 2 * 365,
    '1d': 365,
  };
  const SEC_DAY = 86400;
  const SEC_YEAR = 365.25 * SEC_DAY;

  function parseSeries(buffer) {
    const dv = new DataView(buffer);
    const magic = String.fromCharCode(dv.getUint8(0), dv.getUint8(1), dv.getUint8(2), dv.getUint8(3));
    if (magic !== 'BTRD') throw new Error('数据格式错误（magic=' + magic + '）');
    const version = dv.getUint8(4);
    if (version !== 1) throw new Error('不支持的序列版本: ' + version);
    const nSym = dv.getUint8(5);
    const nRows = dv.getUint32(8, true);
    const intervalSec = dv.getUint32(12, true);
    const symbols = [];
    for (let i = 0; i < nSym; i += 1) {
      let s = '';
      const base = 16 + i * 16;
      for (let k = 0; k < 16; k += 1) {
        const c = dv.getUint8(base + k);
        if (c === 0) break;
        s += String.fromCharCode(c);
      }
      symbols.push(s);
    }
    const timesOffset = 16 + nSym * 16;
    const times = new Float64Array(nRows);
    for (let i = 0; i < nRows; i += 1) times[i] = dv.getUint32(timesOffset + i * 4, true);
    const valuesOffset = Math.ceil((timesOffset + nRows * 4) / 8) * 8;
    const columns = {};
    for (let j = 0; j < nSym; j += 1) {
      const off = valuesOffset + j * nRows * 8;
      columns[symbols[j]] = new Float64Array(buffer, off, nRows);
    }
    return { symbols, times, columns, nRows, intervalSec, version };
  }

  // 与 data/pipeline.py:load_panel 一致：按选中标的并集建时间轴、ffill(limit)、>= start、dropna(all)
  function buildPanel(series, selected, startMs, limitFfill) {
    limitFfill = limitFfill === undefined ? 6 : limitFfill;
    const chosen = [];
    const selectedSet = new Set(selected);
    for (const sym of series.symbols) if (selectedSet.has(sym)) chosen.push(sym);
    if (!chosen.length) return { symbols: [], times: new Float64Array(0), columns: [], n: 0 };

    const cols = chosen.map((sym) => series.columns[sym]);
    const allTimes = series.times;
    const nAll = series.nRows;
    const keepIdx = [];
    for (let i = 0; i < nAll; i += 1) {
      let any = false;
      for (let j = 0; j < cols.length; j += 1) {
        if (Number.isFinite(cols[j][i])) { any = true; break; }
      }
      if (any) keepIdx.push(i);
    }
    const n = keepIdx.length;
    const times = new Float64Array(n);
    const outCols = chosen.map(() => new Float64Array(n));
    for (let i = 0; i < n; i += 1) {
      const src = keepIdx[i];
      times[i] = allTimes[src];
      for (let j = 0; j < cols.length; j += 1) outCols[j][i] = cols[j][src];
    }
    for (let j = 0; j < outCols.length; j += 1) {
      const col = outCols[j];
      let last = NaN;
      let miss = 0;
      for (let i = 0; i < n; i += 1) {
        const v = col[i];
        if (Number.isFinite(v)) { last = v; miss = 0; }
        else {
          miss += 1;
          col[i] = (miss <= limitFfill && Number.isFinite(last)) ? last : NaN;
        }
      }
    }
    const keep = [];
    for (let i = 0; i < n; i += 1) {
      if (times[i] * 1000 < startMs) continue;
      let any = false;
      for (let j = 0; j < outCols.length; j += 1) {
        if (Number.isFinite(outCols[j][i])) { any = true; break; }
      }
      if (any) keep.push(i);
    }
    const m = keep.length;
    const fTimes = new Float64Array(m);
    const finalCols = chosen.map((sym, j) => {
      const arr = new Float64Array(m);
      const src = outCols[j];
      for (let i = 0; i < m; i += 1) arr[i] = src[keep[i]];
      return { symbol: sym, values: arr };
    });
    for (let i = 0; i < m; i += 1) fTimes[i] = times[keep[i]];
    return { symbols: chosen, times: fTimes, columns: finalCols, n: m };
  }

  // px_ma = close / SMA(n) - 1；Kahan 滑动求和贴近 pandas rolling 的数值路径
  function momentumColumn(values, n) {
    const len = values.length;
    const out = new Float64Array(len).fill(NaN);
    let sum = 0;
    let comp = 0;
    let bad = 0;
    for (let i = 0; i < len; i += 1) {
      const v = values[i];
      if (Number.isFinite(v)) {
        const y = v - comp;
        const t = sum + y;
        comp = (t - sum) - y;
        sum = t;
      } else {
        bad += 1;
      }
      if (i >= n) {
        const old = values[i - n];
        if (Number.isFinite(old)) {
          const y = -old - comp;
          const t = sum + y;
          comp = (t - sum) - y;
          sum = t;
        } else {
          bad -= 1;
        }
      }
      if (i >= n - 1 && bad === 0 && Number.isFinite(values[i])) {
        const ma = sum / n;
        if (Number.isFinite(ma) && ma !== 0) out[i] = values[i] / ma - 1;
      }
    }
    return out;
  }

  function computeMomentum(panel, n) {
    return panel.columns.map((c) => ({ symbol: c.symbol, values: momentumColumn(c.values, n) }));
  }

  function computeWeights(momentumCols, nRows, topK, entry, exit) {
    const nCols = momentumCols.length;
    const weights = momentumCols.map(() => new Float64Array(nRows));
    const heldCounts = new Uint8Array(nRows);
    let held = [];
    const mom = new Float64Array(nCols);
    const rank = new Float64Array(nCols);
    let order = [];
    for (let t = 0; t < nRows; t += 1) {
      order = [];
      for (let j = 0; j < nCols; j += 1) {
        const v = momentumCols[j].values[t];
        mom[j] = v;
        if (Number.isFinite(v)) order.push(j);
      }
      order.sort((a, b) => (mom[b] - mom[a]) || (a - b));
      rank.fill(Infinity);
      for (let k = 0; k < order.length; k += 1) rank[order[k]] = k + 1;

      const kept = [];
      for (let k = 0; k < held.length; k += 1) {
        const j = held[k];
        if (Number.isFinite(mom[j]) && rank[j] <= topK && mom[j] >= exit) kept.push(j);
      }
      held = kept;
      if (held.length < topK) {
        for (let k = 0; k < order.length && held.length < topK; k += 1) {
          const j = order[k];
          if (held.indexOf(j) >= 0) continue;
          if (mom[j] > entry) held.push(j);
        }
      }
      if (held.length) {
        const w = 1 / held.length;
        for (let k = 0; k < held.length; k += 1) weights[held[k]][t] = w;
      }
      heldCounts[t] = held.length;
    }
    return { weights, heldCounts };
  }

  function drawdownMin(nav) {
    let peak = nav[0];
    let mdd = 0;
    for (let i = 0; i < nav.length; i += 1) {
      if (nav[i] > peak) peak = nav[i];
      const dd = peak > 0 ? nav[i] / peak - 1 : 0;
      if (dd < mdd) mdd = dd;
    }
    return mdd;
  }

  function windowMetrics(nav, times, interval) {
    if (nav.length < 2) {
      return { total: null, wealth: null, cagr: null, mdd: null, calmar: null, sharpe: null };
    }
    const n = nav.length;
    const total = nav[n - 1] - 1;
    const wealth = nav[n - 1];
    const years = (times[n - 1] - times[0]) / SEC_YEAR;
    const cagr = years > 0 ? Math.pow(nav[n - 1], 1 / years) - 1 : 0;
    const mdd = drawdownMin(nav);
    const calmar = mdd < 0 ? cagr / Math.abs(mdd) : null;
    const rets = new Float64Array(n - 1);
    for (let i = 1; i < n; i += 1) rets[i - 1] = nav[i] / nav[i - 1] - 1;
    let mean = 0;
    for (let i = 0; i < rets.length; i += 1) mean += rets[i];
    mean /= rets.length;
    let ss = 0;
    for (let i = 0; i < rets.length; i += 1) { const d = rets[i] - mean; ss += d * d; }
    const std = Math.sqrt(ss / (rets.length - 1));
    const ann = BARS_PER_YEAR[interval] || 2190;
    const sharpe = std > 0 ? (mean / std) * Math.sqrt(ann) : null;
    return {
      total, wealth, cagr, mdd, calmar: Number.isFinite(calmar) ? calmar : null, sharpe,
    };
  }

  function yearlyReturns(nav, times) {
    const lastByYear = new Map();
    let lastYear = null;
    for (let i = 0; i < nav.length; i += 1) {
      const y = new Date(times[i] * 1000).getUTCFullYear();
      lastByYear.set(y, nav[i]);
      lastYear = y;
    }
    const out = {};
    let prev = 1;
    const years = Array.from(lastByYear.keys()).sort((a, b) => a - b);
    for (const y of years) {
      const v = lastByYear.get(y);
      out[String(y)] = v / prev - 1;
      prev = v;
    }
    return out;
  }

  function runBacktest(panel, cfg, costBps) {
    const n = panel.n;
    const interval = cfg.interval;
    if (!n) throw new Error('价格面板为空');
    const momentumCols = computeMomentum(panel, cfg.n);
    const { weights, heldCounts } = computeWeights(
      momentumCols, n, cfg.top_k || 1, cfg.entry, cfg.exit,
    );
    const nCols = panel.columns.length;
    const closes = panel.columns.map((c) => c.values);
    const rate = (costBps === undefined || costBps === null ? 10.0 : costBps) / 1e4;
    const nav = new Float64Array(n);
    const turnover = new Float64Array(n);
    const prevW = new Float64Array(nCols);
    let curNav = 1;
    for (let t = 0; t < n; t += 1) {
      let gross = 0;
      let turn = 0;
      for (let j = 0; j < nCols; j += 1) {
        const w = weights[j][t];
        if (t === 0) {
          turn += Math.abs(w);
        } else {
          turn += Math.abs(w - prevW[j]);
          const wp = prevW[j];
          if (wp !== 0) {
            const c0 = closes[j][t - 1];
            const c1 = closes[j][t];
            const ret = (Number.isFinite(c0) && Number.isFinite(c1) && c0 !== 0) ? c1 / c0 - 1 : 0;
            gross += wp * ret;
          }
        }
        prevW[j] = w;
      }
      turnover[t] = turn;
      const cost = turn * rate;
      const net = (1 + gross) * (1 - cost) - 1;
      curNav *= 1 + net;
      nav[t] = curNav;
    }
    const full = windowMetrics(nav, panel.times, interval);
    const oosStartSec = cfg.oos_start_ms / 1000;
    let oosIdx = 0;
    while (oosIdx < n && panel.times[oosIdx] < oosStartSec) oosIdx += 1;
    let oos = {};
    if (n - oosIdx > 1) {
      const base = nav[oosIdx];
      const oNav = new Float64Array(n - oosIdx);
      for (let i = oosIdx; i < n; i += 1) oNav[i - oosIdx] = nav[i] / base;
      oos = windowMetrics(oNav, panel.times.subarray(oosIdx), interval);
    }
    const years = Math.max((panel.times[n - 1] - panel.times[0]) / SEC_YEAR, 1e-9);
    let exposureSum = 0;
    let switches = 0;
    let turnoverTotal = 0;
    for (let t = 0; t < n; t += 1) {
      if (heldCounts[t] > 0) exposureSum += 1;
      if (turnover[t] > 1e-12) switches += 1;
      turnoverTotal += turnover[t];
    }
    const metrics = {
      ...full,
      bars: n,
      first_sec: panel.times[0],
      last_sec: panel.times[n - 1],
      years: Math.round(years * 1000) / 1000,
      exposure: exposureSum / n,
      switches,
      turnover_total: turnoverTotal,
      turnover_annual: turnoverTotal / years,
      cost_bps: costBps === undefined || costBps === null ? 10.0 : costBps,
      oos,
    };
    return {
      nav,
      metrics,
      yearly: yearlyReturns(nav, panel.times),
      weights: weights.map((w) => w),
    };
  }

  return {
    BARS_PER_YEAR,
    parseSeries,
    buildPanel,
    momentumColumn,
    computeMomentum,
    computeWeights,
    windowMetrics,
    yearlyReturns,
    runBacktest,
  };
});
