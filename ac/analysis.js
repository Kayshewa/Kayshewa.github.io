/* AC coil-efficiency analysis.
 *
 * The method: when the compressor runs continuously at full load, the indoor
 * temperature obeys
 *
 *     dTin/dt = b * (Tout - Tin) - a
 *
 * where b = UA/C is the envelope coefficient and a is the delivered sensible
 * cooling, expressed in degF/hr of house thermal mass. Rearranged, a nightly
 * capacity measurement falls out of the observed pull-down:
 *
 *     a = b * mean(Tout - Tin) + (Tin_start - Tin_end) / hours
 *
 * b is fitted from compressor-OFF free-float periods, never from the pull-down
 * itself: fitting b on the pull-down lets it absorb the lag of furniture and
 * structure catching up with the air, which drives it roughly an order of
 * magnitude too high and inverts the sign of the resulting trend.
 */
(function (global) {
  'use strict';

  var MS_PER_HOUR = 3600000;
  var DEFAULT_B = 0.0549;        // fallback envelope coefficient, /hr
  var B_MIN = 0.01, B_MAX = 0.30;

  /* ---------------------------------------------------------------- parsing */

  var REQUIRED = ['Date', 'Time', 'Current Temp (F)', 'Cool Stage 1 (sec)'];

  function splitLine(line) {
    var out = [], cur = '', quoted = false;
    for (var i = 0; i < line.length; i++) {
      var ch = line[i];
      if (quoted) {
        if (ch === '"' && line[i + 1] === '"') { cur += '"'; i++; }
        else if (ch === '"') quoted = false;
        else cur += ch;
      } else if (ch === '"') quoted = true;
      else if (ch === ',') { out.push(cur); cur = ''; }
      else cur += ch;
    }
    out.push(cur);
    return out;
  }

  function num(v) {
    if (v === undefined || v === null) return null;
    var s = String(v).trim();
    if (s === '') return null;
    var n = Number(s);
    return isFinite(n) ? n : null;
  }

  /* Ecobee runtime reports carry a few "#,Thermostat,..." preamble lines, a
   * blank line, then the header. Every data row ends with a trailing comma, so
   * rows have one more field than the header. */
  function parseReport(text, fileName) {
    var lines = String(text).replace(/\r\n?/g, '\n').split('\n');
    var meta = { name: null, identifier: null, file: fileName || null };
    var headerIdx = -1;

    for (var i = 0; i < lines.length; i++) {
      var l = lines[i];
      if (l.indexOf('Date,Time,') === 0) { headerIdx = i; break; }
      if (l.charAt(0) === '#') {
        var p = splitLine(l);
        if (p[1] === 'Thermostat' && p[2] === 'name') meta.name = p[3] || null;
        if (p[1] === 'Thermostat' && p[2] === 'identifier') meta.identifier = p[3] || null;
      }
    }
    if (headerIdx < 0) {
      throw new Error('No ecobee header row found. Expected a line starting with "Date,Time,". ' +
        'Use the runtime report CSV that ecobee emails you, not a usage or billing export.');
    }

    var header = splitLine(lines[headerIdx]).map(function (h) { return h.trim(); });
    var col = {};
    header.forEach(function (h, idx) { if (!(h in col)) col[h] = idx; });

    var missing = REQUIRED.filter(function (c) { return !(c in col); });
    if (missing.length) throw new Error('Missing expected column(s): ' + missing.join(', ') + '.');

    var hasStage2 = 'Cool Stage 2 (sec)' in col;
    var readings = [], stage2Seen = false, badDates = 0;

    for (var r = headerIdx + 1; r < lines.length; r++) {
      var raw = lines[r];
      if (!raw || raw.charAt(0) === '#') continue;
      var f = splitLine(raw);
      var date = (f[col['Date']] || '').trim();
      var time = (f[col['Time']] || '').trim();
      if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || !/^\d{2}:\d{2}/.test(time)) { badDates++; continue; }

      // Local time, matching how the thermostat recorded it.
      var ts = new Date(
        +date.slice(0, 4), +date.slice(5, 7) - 1, +date.slice(8, 10),
        +time.slice(0, 2), +time.slice(3, 5), 0, 0
      ).getTime();

      var cool = num(f[col['Cool Stage 1 (sec)']]);
      if (hasStage2) {
        var s2 = num(f[col['Cool Stage 2 (sec)']]);
        if (s2 > 0) stage2Seen = true;
      }
      readings.push({
        ts: ts,
        cool: cool === null ? 0 : cool,
        tin: num(f[col['Current Temp (F)']]),
        tout: 'Outdoor Temp (F)' in col ? num(f[col['Outdoor Temp (F)']]) : null,
        rh: 'Current Humidity (%RH)' in col ? num(f[col['Current Humidity (%RH)']]) : null
      });
    }

    if (!readings.length) throw new Error('Header parsed, but no data rows were readable.');
    return { meta: meta, readings: readings, stage2Seen: stage2Seen, skipped: badDates };
  }

  /* ------------------------------------------------------------ psychro bits */

  function dewpointF(tF, rh) {
    if (tF === null || rh === null) return null;
    var t = (tF - 32) * 5 / 9, a = 17.625, b = 243.04;
    var g = Math.log(Math.min(100, Math.max(1, rh)) / 100) + a * t / (b + t);
    return (b * g / (a - g)) * 9 / 5 + 32;
  }

  /* Humidity ratio, g water per kg dry air, at sea-level pressure. */
  function humidityRatio(tF, rh) {
    if (tF === null || rh === null) return null;
    var t = (tF - 32) * 5 / 9;
    var es = 610.94 * Math.exp(17.625 * t / (243.04 + t));
    var e = es * Math.min(100, Math.max(1, rh)) / 100;
    return 622 * e / (101325 - e);
  }

  /* -------------------------------------------------------- linear algebra */

  function solve(A, b) {
    var n = b.length, M = A.map(function (row, i) { return row.slice().concat([b[i]]); });
    for (var c = 0; c < n; c++) {
      var piv = c;
      for (var r = c + 1; r < n; r++) if (Math.abs(M[r][c]) > Math.abs(M[piv][c])) piv = r;
      if (Math.abs(M[piv][c]) < 1e-12) return null;
      var t = M[c]; M[c] = M[piv]; M[piv] = t;
      for (var r2 = 0; r2 < n; r2++) {
        if (r2 === c) continue;
        var fct = M[r2][c] / M[c][c];
        for (var k = c; k <= n; k++) M[r2][k] -= fct * M[c][k];
      }
    }
    return M.map(function (row, i) { return row[n] / M[i][i]; });
  }

  function inverse(A) {
    var n = A.length, out = [];
    for (var j = 0; j < n; j++) {
      var e = new Array(n).fill(0); e[j] = 1;
      var col = solve(A, e);
      if (!col) return null;
      out.push(col);
    }
    // out[j] is column j; transpose into row-major.
    return out[0].map(function (_, i) { return out.map(function (c) { return c[i]; }); });
  }

  function matMulT(X) {          // X'X
    var k = X[0].length, out = [];
    for (var i = 0; i < k; i++) {
      out.push(new Array(k).fill(0));
      for (var j = 0; j < k; j++) {
        var s = 0;
        for (var r = 0; r < X.length; r++) s += X[r][i] * X[r][j];
        out[i][j] = s;
      }
    }
    return out;
  }

  /* OLS with Newey-West standard errors (observations are serially correlated
   * from one night to the next, so plain OLS errors run optimistic). */
  function ols(y, X, lag) {
    var n = y.length, k = X[0].length;
    if (n <= k + 1) return null;
    var XtX = matMulT(X);
    var Xty = [];
    for (var i = 0; i < k; i++) {
      var s = 0;
      for (var r = 0; r < n; r++) s += X[r][i] * y[r];
      Xty.push(s);
    }
    var beta = solve(XtX, Xty);
    if (!beta) return null;

    var resid = y.map(function (yi, r) {
      var f = 0;
      for (var j = 0; j < k; j++) f += X[r][j] * beta[j];
      return yi - f;
    });

    var u = X.map(function (row, r) { return row.map(function (v) { return v * resid[r]; }); });
    var S = matMulT(u);                       // lag-0 term, already symmetric
    var L = lag === undefined ? Math.min(6, n - k - 1) : lag;
    for (var l = 1; l <= L && l < n; l++) {
      var w = 1 - l / (L + 1);
      for (var a = 0; a < k; a++) {
        for (var b2 = 0; b2 < k; b2++) {
          var g = 0;
          for (var r3 = l; r3 < n; r3++) g += u[r3][a] * u[r3 - l][b2];
          // S += w * (G + G'): add this element and its transpose partner.
          S[a][b2] += w * g;
          S[b2][a] += w * g;
        }
      }
    }

    var XtXi = inverse(XtX);
    if (!XtXi) return null;
    var V = [];
    for (var p = 0; p < k; p++) {
      V.push([]);
      for (var q = 0; q < k; q++) {
        var v = 0;
        for (var x = 0; x < k; x++) {
          for (var z = 0; z < k; z++) v += XtXi[p][x] * S[x][z] * XtXi[z][q];
        }
        V[p][q] = v * n / (n - k);
      }
    }
    var se = V.map(function (row, i2) { return Math.sqrt(Math.max(0, row[i2])); });

    var ybar = y.reduce(function (s2, v) { return s2 + v; }, 0) / n;
    var ssr = resid.reduce(function (s2, v) { return s2 + v * v; }, 0);
    var sst = y.reduce(function (s2, v) { return s2 + (v - ybar) * (v - ybar); }, 0);

    return { beta: beta, se: se, resid: resid, r2: sst > 0 ? 1 - ssr / sst : 0, n: n };
  }

  /* -------------------------------------------------- segment extraction */

  function medianStep(readings) {
    var d = [];
    for (var i = 1; i < readings.length && i < 400; i++) {
      var gap = readings[i].ts - readings[i - 1].ts;
      if (gap > 0) d.push(gap);
    }
    if (!d.length) return 300000;
    d.sort(function (a, b) { return a - b; });
    return d[Math.floor(d.length / 2)] || 300000;
  }

  /* Free-float: compressor fully off, evening only so solar gain is out of the
   * picture. Each sample is one hour of drift. */
  function freeFloatSamples(readings, step) {
    var perHour = Math.round(MS_PER_HOUR / step);
    var out = [];
    for (var i = 0; i + perHour <= readings.length; i++) {
      var w = readings.slice(i, i + perHour), ok = true;
      var d0 = new Date(w[0].ts);
      // one clock-aligned window per hour, evenings only (no solar gain)
      if (d0.getMinutes() !== 0) continue;
      var hour = d0.getHours();
      if (hour < 19 || hour > 22) continue;
      for (var j = 0; j < w.length; j++) {
        var s = w[j];
        if (s.cool !== 0 || s.tin === null || s.tout === null) { ok = false; break; }
        if (j && w[j].ts - w[j - 1].ts !== step) { ok = false; break; }
      }
      if (!ok) continue;
      var xs = [], ys = [], dt = 0;
      for (var q = 0; q < w.length; q++) {
        xs.push(q / perHour); ys.push(w[q].tin); dt += w[q].tout - w[q].tin;
      }
      out.push({ rate: slope(xs, ys), dT: dt / w.length });
    }
    return out;
  }

  function slope(xs, ys) {
    var n = xs.length, mx = 0, my = 0;
    for (var i = 0; i < n; i++) { mx += xs[i]; my += ys[i]; }
    mx /= n; my /= n;
    var sxy = 0, sxx = 0;
    for (var j = 0; j < n; j++) { sxy += (xs[j] - mx) * (ys[j] - my); sxx += (xs[j] - mx) * (xs[j] - mx); }
    return sxx === 0 ? 0 : sxy / sxx;
  }

  function fitEnvelope(samples) {
    if (samples.length < 12) return { b: DEFAULT_B, n: samples.length, fallback: true };
    var y = samples.map(function (s) { return s.rate; });
    var X = samples.map(function (s) { return [1, s.dT]; });
    var fit = ols(y, X, 2);
    if (!fit) return { b: DEFAULT_B, n: samples.length, fallback: true };
    var b = fit.beta[1];
    if (!(b > B_MIN && b < B_MAX)) return { b: DEFAULT_B, n: samples.length, fallback: true };
    return { b: b, n: samples.length, fallback: false, se: fit.se[1] };
  }

  /* One pull-down per calendar day: the first continuous full-load block long
   * enough to measure. Stored raw so the window length stays adjustable later. */
  function extractPulldowns(readings, step, maxHours) {
    var perHour = MS_PER_HOUR / step;
    var need = Math.round(maxHours * perHour) + 1;
    var full = (step / 1000) * 0.99;      // runtime is seconds; step is ms
    var nights = {}, i = 0;

    while (i < readings.length) {
      if (readings[i].cool < full || readings[i].tin === null) { i++; continue; }
      var j = i;
      while (j + 1 < readings.length &&
             readings[j + 1].ts - readings[j].ts === step &&
             readings[j + 1].cool >= full &&
             readings[j + 1].tin !== null) j++;

      var len = j - i + 1;
      if (len >= perHour * 2 + 1) {
        // Attribute to the day the run started, shifting pre-dawn runs back so
        // a 23:00 start and its 02:00 continuation land on one night.
        var startTs = readings[i].ts;
        var key = dayKey(startTs - 6 * MS_PER_HOUR);
        var take = Math.min(len, need);
        var seg = [];
        for (var q = 0; q < take; q++) {
          var s = readings[i + q];
          seg.push([s.tin, s.tout, s.rh]);
        }
        var existing = nights[key];
        if (!existing || seg.length > existing.seg.length) {
          nights[key] = { day: key, t0: startTs, seg: seg };
        }
      }
      i = j + 1;
    }
    return nights;
  }

  function dayKey(ts) {
    var d = new Date(ts);
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
  }
  function pad(n) { return (n < 10 ? '0' : '') + n; }

  /* --------------------------------------------------------- night metrics */

  function nightMetrics(night, hours, b, step) {
    var perHour = MS_PER_HOUR / step;
    var need = Math.round(hours * perHour);
    var seg = night.seg;
    if (seg.length < need + 1) return null;

    var tin0 = seg[0][0], tinEnd = seg[need][0];
    if (tin0 === null || tinEnd === null) return null;

    var sumDT = 0, sumTout = 0, nDT = 0;
    for (var i = 0; i <= need; i++) {
      if (seg[i][1] === null || seg[i][0] === null) continue;
      sumDT += seg[i][1] - seg[i][0];
      sumTout += seg[i][1];
      nDT++;
    }
    if (!nDT) return null;

    var mdT = sumDT / nDT, tout = sumTout / nDT;
    var drop = tin0 - tinEnd;
    var cap = b * mdT + drop / hours;
    if (!isFinite(cap) || cap <= 0.2) return null;   // not a real cooling run

    var dp0 = dewpointF(seg[0][0], seg[0][2]);
    var w0 = humidityRatio(seg[0][0], seg[0][2]);
    var wEnd = humidityRatio(seg[need][0], seg[need][2]);

    return {
      day: night.day,
      ts: night.t0,
      cap: cap,
      drop: drop,
      tin0: tin0,
      tout: tout,
      mdT: mdT,
      dp0: dp0,
      latent: (w0 !== null && wEnd !== null) ? w0 - wEnd : null
    };
  }

  function mean(a) { return a.reduce(function (s, v) { return s + v; }, 0) / a.length; }

  /* ----------------------------------------------------------- the model */

  /* log(capacity) regressed on conditions, a shared decay slope, and one
   * intercept per cleaning segment. The segment intercepts are what answer
   * "did the cleaning actually restore capacity?". */
  function fitTrend(rows, cleanings) {
    if (rows.length < 8) return null;

    var t0 = rows[0].ts;
    var day = rows.map(function (r) { return (r.ts - t0) / (24 * MS_PER_HOUR); });
    var mTout = mean(rows.map(function (r) { return r.tout; }));
    var mTin = mean(rows.map(function (r) { return r.tin0; }));
    var haveDp = rows.every(function (r) { return r.dp0 !== null; });
    var mDp = haveDp ? mean(rows.map(function (r) { return r.dp0; })) : 0;

    var cuts = (cleanings || []).slice().sort();
    var segOf = rows.map(function (r) {
      var s = 0;
      for (var i = 0; i < cuts.length; i++) if (r.day >= cuts[i]) s = i + 1;
      return s;
    });
    // Drop segments too small to support their own intercept.
    var counts = {};
    segOf.forEach(function (s) { counts[s] = (counts[s] || 0) + 1; });
    var segIds = Object.keys(counts).filter(function (s) { return counts[s] >= 4; })
      .map(Number).sort(function (a, b) { return a - b; });
    var usable = segIds.length > 1;

    var y = [], X = [], keep = [];
    rows.forEach(function (r, i) {
      if (usable && segIds.indexOf(segOf[i]) < 0) return;
      var row = [1, r.tout - mTout, r.tin0 - mTin];
      if (haveDp) row.push(r.dp0 - mDp);
      row.push(day[i]);
      if (usable) {
        for (var s = 1; s < segIds.length; s++) row.push(segOf[i] === segIds[s] ? 1 : 0);
      }
      y.push(Math.log(r.cap)); X.push(row); keep.push(i);
    });

    var fit = ols(y, X, 6);
    if (!fit) return null;

    var dayIdx = haveDp ? 4 : 3;
    var g = fit.beta[dayIdx];
    var seG = fit.se[dayIdx];

    var steps = [];
    if (usable) {
      for (var s2 = 1; s2 < segIds.length; s2++) {
        var idx = dayIdx + s2;
        steps.push({
          date: cuts[segIds[s2] - 1],
          pct: (Math.exp(fit.beta[idx]) - 1) * 100,
          se: fit.se[idx] * 100,
          t: fit.se[idx] > 0 ? fit.beta[idx] / fit.se[idx] : 0
        });
      }
    }

    // Condition-normalised capacity, for plotting on one comparable axis.
    var normalized = rows.map(function (r) {
      var adj = fit.beta[1] * (r.tout - mTout) + fit.beta[2] * (r.tin0 - mTin);
      if (haveDp) adj += fit.beta[3] * (r.dp0 - mDp);
      return r.cap * Math.exp(-adj);
    });

    return {
      pctPerMonth: (Math.exp(g * 30) - 1) * 100,
      tStat: seG > 0 ? g / seG : 0,
      ciLow: (Math.exp((g - 1.96 * seG) * 30) - 1) * 100,
      ciHigh: (Math.exp((g + 1.96 * seG) * 30) - 1) * 100,
      g: g,
      intercept: Math.exp(fit.beta[0]),
      r2: fit.r2,
      n: fit.n,
      t0: t0,
      steps: steps,
      normalized: normalized,
      segmented: usable
    };
  }

  /* -------------------------------------------------------------- pipeline */

  /* The longest window most nights still reach. Longer is better: the total
   * drop grows against the 0.1F logging resolution, and the house mass has
   * caught up with the air, so the measurement is less transient-dominated.
   * Capped by how long the compressor actually runs before the schedule
   * releases it. */
  function chooseHours(avail) {
    var hs = [3, 4, 5, 6, 7, 8], base = avail[3] || 0, best = 3;
    if (!base) return 3;
    hs.forEach(function (h) {
      if (avail[h] >= Math.max(10, base * 0.6)) best = h;
    });
    return best;
  }

  function analyze(store, opts) {
    opts = opts || {};
    var nights = Object.keys(store.nights || {}).map(function (k) { return store.nights[k]; });
    nights.sort(function (a, b) { return a.t0 - b.t0; });

    var step = store.step || 300000;
    var avail = hoursAvailable(nights, step);
    var hours = opts.hours || chooseHours(avail);
    var env = fitEnvelope(store.freefloat || []);
    var rows = [];
    nights.forEach(function (n) {
      var m = nightMetrics(n, hours, env.b, step);
      if (m) rows.push(m);
    });

    var trend = fitTrend(rows, store.cleanings || []);
    var latentTrend = null;
    var lat = rows.filter(function (r) { return r.latent !== null && r.latent > 0.05; });
    if (lat.length >= 10) {
      var lt0 = lat[0].ts;
      var lf = ols(
        lat.map(function (r) { return Math.log(r.latent); }),
        lat.map(function (r) { return [1, r.tout, r.dp0 === null ? 0 : r.dp0, (r.ts - lt0) / (24 * MS_PER_HOUR)]; }),
        6
      );
      if (lf) latentTrend = { pctPerMonth: (Math.exp(lf.beta[3] * 30) - 1) * 100, t: lf.se[3] > 0 ? lf.beta[3] / lf.se[3] : 0 };
    }

    // How the headline moves with the one discretionary choice in the method.
    var sensitivity = [3, 4, 5, 6, 7, 8].filter(function (h) { return avail[h] >= 10; })
      .map(function (h) {
        var rs = [];
        nights.forEach(function (n) { var m = nightMetrics(n, h, env.b, step); if (m) rs.push(m); });
        var f = fitTrend(rs, store.cleanings || []);
        return { hours: h, n: rs.length, pctPerMonth: f ? f.pctPerMonth : null, t: f ? f.tStat : null };
      });

    return {
      rows: rows,
      envelope: env,
      trend: trend,
      latentTrend: latentTrend,
      hours: hours,
      availableHours: avail,
      sensitivity: sensitivity
    };
  }

  function hoursAvailable(nights, step) {
    var perHour = MS_PER_HOUR / step, out = {};
    [3, 4, 5, 6, 7, 8].forEach(function (h) {
      out[h] = nights.filter(function (n) { return n.seg.length >= Math.round(h * perHour) + 1; }).length;
    });
    return out;
  }

  /* Fold a freshly parsed report into the persistent store. */
  function ingest(store, parsed) {
    var readings = parsed.readings.slice().sort(function (a, b) { return a.ts - b.ts; });
    var dedup = [];
    for (var i = 0; i < readings.length; i++) {
      if (i && readings[i].ts === readings[i - 1].ts) continue;
      dedup.push(readings[i]);
    }
    var step = medianStep(dedup);
    store.step = step;

    var nights = extractPulldowns(dedup, step, 8);
    var added = 0, updated = 0;
    Object.keys(nights).forEach(function (k) {
      var incoming = nights[k], existing = store.nights[k];
      if (!existing) { store.nights[k] = incoming; added++; }
      else if (incoming.seg.length > existing.seg.length) { store.nights[k] = incoming; updated++; }
    });

    var ff = freeFloatSamples(dedup, step);
    store.freefloat = (store.freefloat || []).concat(ff);
    if (store.freefloat.length > 4000) store.freefloat = store.freefloat.slice(-4000);

    if (parsed.meta.name && !store.thermostat) {
      store.thermostat = { name: parsed.meta.name, id: parsed.meta.identifier };
    }

    return {
      added: added,
      updated: updated,
      nights: Object.keys(nights).length,
      readings: dedup.length,
      freefloat: ff.length,
      start: dedup.length ? dayKey(dedup[0].ts) : null,
      end: dedup.length ? dayKey(dedup[dedup.length - 1].ts) : null,
      stage2: parsed.stage2Seen
    };
  }

  global.ACAnalysis = {
    parseReport: parseReport,
    ingest: ingest,
    analyze: analyze,
    dewpointF: dewpointF,
    humidityRatio: humidityRatio,
    dayKey: dayKey,
    ols: ols,
    DEFAULT_B: DEFAULT_B
  };
})(this);
