/* UI layer: file ingest, persistence, charts. Analysis lives in analysis.js. */
(function () {
  'use strict';

  var A = window.ACAnalysis;
  var KEY = 'ac-coil-efficiency-v1';
  var DAY = 86400000;

  var store = load();
  var view = { hours: null, result: null };

  function blank() {
    return { version: 1, nights: {}, freefloat: [], cleanings: [], files: [], step: 300000, thermostat: null };
  }

  function load() {
    try {
      var raw = localStorage.getItem(KEY);
      if (!raw) return blank();
      var s = JSON.parse(raw);
      var b = blank();
      Object.keys(b).forEach(function (k) { if (s[k] === undefined) s[k] = b[k]; });
      return s;
    } catch (e) { return blank(); }
  }

  function save() {
    try {
      localStorage.setItem(KEY, JSON.stringify(store));
      return true;
    } catch (e) {
      flash('Could not save to this browser’s storage (it may be full or disabled). ' +
        'The analysis below still works for this visit — use Export to keep a copy.', 'err');
      return false;
    }
  }

  /* ------------------------------------------------------------- helpers */

  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function fmt(n, k) {
    if (n === null || n === undefined || !isFinite(n)) return '–';
    return n.toFixed(k).replace('-', '−');   // true minus, matching signed()
  }
  function signed(n, k) { return (n > 0 ? '+' : '−') + Math.abs(n).toFixed(k); }
  var MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  function shortDate(ts) { var d = new Date(ts); return MON[d.getMonth()] + ' ' + d.getDate(); }
  function longDate(s) {
    var p = String(s).split('-');
    return MON[+p[1] - 1] + ' ' + (+p[2]) + ', ' + p[0];
  }

  function flash(text, kind) {
    var box = $('msgs');
    var m = el('div', 'msg' + (kind ? ' ' + kind : ''), text);
    box.appendChild(m);
    if (kind === 'ok') setTimeout(function () { m.remove(); }, 9000);
  }

  /* -------------------------------------------------------------- ingest */

  function handleFiles(fileList) {
    $('msgs').innerHTML = '';
    var files = Array.prototype.slice.call(fileList);
    if (!files.length) return;
    var done = 0, anyOk = false;

    files.forEach(function (file) {
      var reader = new FileReader();
      reader.onload = function () {
        try {
          var parsed = A.parseReport(reader.result, file.name);
          var res = A.ingest(store, parsed);
          store.files.push({
            name: file.name, start: res.start, end: res.end,
            readings: res.readings, nights: res.added + res.updated,
            added: new Date().toISOString().slice(0, 10)
          });
          anyOk = true;
          flash(file.name + ': ' + res.readings.toLocaleString() + ' readings, ' +
            res.added + ' new night' + (res.added === 1 ? '' : 's') +
            (res.updated ? ', ' + res.updated + ' extended' : '') +
            ' (' + res.start + ' → ' + res.end + ')', 'ok');
          if (res.stage2) {
            flash(file.name + ' records second-stage cooling. This tool assumes a single-stage ' +
              'system, so nights that ran on stage 2 are not directly comparable to stage-1 nights.', 'err');
          }
        } catch (e) {
          flash(file.name + ': ' + e.message, 'err');
        }
        if (++done === files.length) {
          if (anyOk) { save(); view.hours = null; render(); }
        }
      };
      reader.onerror = function () {
        flash(file.name + ': could not be read.', 'err');
        if (++done === files.length && anyOk) { save(); view.hours = null; render(); }
      };
      reader.readAsText(file);
    });
  }

  /* -------------------------------------------------------------- charts */

  function niceTimeTicks(t0, t1) {
    var span = (t1 - t0) / DAY, out = [];
    var d = new Date(t0); d.setHours(0, 0, 0, 0);
    if (span <= 120) {
      // roughly fortnightly, anchored to the 1st and 15th
      var c = new Date(d.getFullYear(), d.getMonth(), 1);
      while (c.getTime() <= t1) {
        [1, 15].forEach(function (day) {
          var x = new Date(c.getFullYear(), c.getMonth(), day).getTime();
          if (x >= t0 && x <= t1) out.push([x, shortDate(x)]);
        });
        c.setMonth(c.getMonth() + 1);
      }
    } else if (span <= 800) {
      var m = new Date(d.getFullYear(), d.getMonth(), 1);
      var stepM = span <= 400 ? 1 : 2;
      while (m.getTime() <= t1) {
        if (m.getTime() >= t0) out.push([m.getTime(), MON[m.getMonth()] + (m.getMonth() === 0 ? ' ’' + String(m.getFullYear()).slice(2) : '')]);
        m.setMonth(m.getMonth() + stepM);
      }
    } else {
      var q = new Date(d.getFullYear(), 0, 1);
      while (q.getTime() <= t1) {
        if (q.getTime() >= t0) out.push([q.getTime(), MON[q.getMonth()] + ' ’' + String(q.getFullYear()).slice(2)]);
        q.setMonth(q.getMonth() + 3);
      }
    }
    if (out.length > 7) {
      var keep = Math.ceil(out.length / 6);
      out = out.filter(function (_, i) { return i % keep === 0; });
    }
    if (!out.length) out = [[t0, shortDate(t0)], [t1, shortDate(t1)]];
    return out;
  }

  /* The domain is snapped OUT to whole tick steps, never in — a tick list
   * narrower than the data would push marks outside the plot area. */
  function niceY(lo, hi) {
    if (!isFinite(lo) || !isFinite(hi) || hi <= lo) return { lo: 0, hi: 1, ticks: [0, 1], dec: 1 };
    var pad = (hi - lo) * 0.06 || 0.5;
    var plo = lo - pad, phi = hi + pad;
    var raw = (phi - plo) / 5;
    var mag = Math.pow(10, Math.floor(Math.log10(raw)));
    var step = [1, 2, 2.5, 5, 10].map(function (m) { return m * mag; })
      .filter(function (s) { return s >= raw; })[0] || 10 * mag;

    var a = Math.floor(plo / step) * step;
    var b = Math.ceil(phi / step) * step;
    var ticks = [];
    for (var i = 0; a + i * step <= b + step * 1e-6; i++) ticks.push(a + i * step);

    // fewest decimals that render every tick exactly
    var dec = 0;
    while (dec < 3 && ticks.some(function (v) { return Math.abs(v - +v.toFixed(dec)) > 1e-9; })) dec++;
    return { lo: ticks[0], hi: ticks[ticks.length - 1], ticks: ticks, dec: dec };
  }

  /* pts: [{ts, y, tip:[[label,value],...]}]; lines: [{pts:[[ts,y]...]}] */
  function drawChart(hostId, tipId, pts, lines, yLabel, markers) {
    var host = $(hostId), tip = $(tipId);
    if (!host) return;
    var W = Math.max(300, host.clientWidth || 600);
    var H = W < 520 ? 240 : 290;
    var mL = 50, mR = 14, mT = 14, mB = 32;
    var iw = W - mL - mR, ih = H - mT - mB;

    var t0 = pts[0].ts, t1 = pts[pts.length - 1].ts;
    if (t1 === t0) { t1 = t0 + DAY; t0 -= DAY; }
    var ys = pts.map(function (p) { return p.y; });
    lines.forEach(function (l) { l.pts.forEach(function (p) { ys.push(p[1]); }); });
    var Y = niceY(Math.min.apply(null, ys), Math.max.apply(null, ys));

    var xs = function (ts) { return mL + (ts - t0) / (t1 - t0) * iw; };
    var yp = function (v) { return mT + (1 - (v - Y.lo) / (Y.hi - Y.lo)) * ih; };

    var s = '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="' + yLabel +
      ' from ' + shortDate(t0) + ' to ' + shortDate(t1) + '">';
    Y.ticks.forEach(function (v) {
      s += '<line x1="' + mL + '" x2="' + (W - mR) + '" y1="' + yp(v).toFixed(1) + '" y2="' + yp(v).toFixed(1) +
        '" stroke="var(--grid)" stroke-width="1"/>' +
        '<text x="' + (mL - 9) + '" y="' + (yp(v) + 4).toFixed(1) + '" text-anchor="end" font-family="var(--mono)" ' +
        'font-size="11" fill="var(--muted)">' + v.toFixed(Y.dec) + '</text>';
    });
    s += '<line x1="' + mL + '" x2="' + (W - mR) + '" y1="' + (mT + ih) + '" y2="' + (mT + ih) +
      '" stroke="var(--axis)" stroke-width="1"/>';
    niceTimeTicks(t0, t1).forEach(function (t) {
      s += '<text x="' + xs(t[0]).toFixed(1) + '" y="' + (H - 11) + '" text-anchor="middle" ' +
        'font-family="var(--mono)" font-size="11" fill="var(--muted)">' + t[1] + '</text>';
    });
    s += '<text transform="translate(12,' + (mT + ih / 2) + ') rotate(-90)" text-anchor="middle" ' +
      'font-family="var(--mono)" font-size="10.5" fill="var(--muted)" letter-spacing="0.07em">' + yLabel + '</text>';

    (markers || []).forEach(function (mk) {
      var x = xs(mk.ts);
      if (x < mL || x > W - mR) return;
      s += '<line x1="' + x.toFixed(1) + '" x2="' + x.toFixed(1) + '" y1="' + mT + '" y2="' + (mT + ih) +
        '" stroke="var(--mark)" stroke-width="1.5" stroke-dasharray="4 3"/>';
    });

    lines.forEach(function (l) {
      var d = '';
      l.pts.forEach(function (p) { d += (d ? 'L' : 'M') + xs(p[0]).toFixed(1) + ' ' + yp(p[1]).toFixed(1); });
      if (d) s += '<path d="' + d + '" fill="none" stroke="var(--fit)" stroke-width="2" stroke-linecap="round"/>';
    });

    pts.forEach(function (p, i) {
      s += '<circle cx="' + xs(p.ts).toFixed(1) + '" cy="' + yp(p.y).toFixed(1) + '" r="4.2" ' +
        'fill="var(--series)" stroke="var(--surface)" stroke-width="2" data-i="' + i + '"/>';
    });
    s += '<line class="cross" x1="0" x2="0" y1="' + mT + '" y2="' + (mT + ih) +
      '" stroke="var(--axis)" stroke-width="1" opacity="0"/>';
    s += '<rect class="hit" x="' + mL + '" y="' + mT + '" width="' + iw + '" height="' + ih + '" fill="transparent"/></svg>';

    Array.prototype.forEach.call(host.querySelectorAll('svg'), function (n) { n.remove(); });
    host.insertAdjacentHTML('afterbegin', s);

    var cross = host.querySelector('.cross');
    var hit = host.querySelector('.hit');
    function move(clientX) {
      var r = host.getBoundingClientRect(), sc = W / r.width;
      var dx = (clientX - r.left) * sc, best = 0, bd = Infinity;
      pts.forEach(function (p, i) { var d = Math.abs(xs(p.ts) - dx); if (d < bd) { bd = d; best = i; } });
      var p = pts[best];
      cross.setAttribute('x1', xs(p.ts)); cross.setAttribute('x2', xs(p.ts)); cross.setAttribute('opacity', '1');
      tip.innerHTML = '<b>' + p.label + '</b><br>' + p.tip.map(function (t) {
        return t[0] + '&nbsp; <b>' + t[1] + '</b>';
      }).join('<br>');
      tip.style.opacity = '1';
      var px = xs(p.ts) / sc, py = yp(p.y) / sc;
      tip.style.left = Math.min(Math.max(px + 13, 4), r.width - tip.offsetWidth - 4) + 'px';
      tip.style.top = Math.max(py - 50, 2) + 'px';
    }
    hit.addEventListener('mousemove', function (e) { move(e.clientX); });
    hit.addEventListener('touchstart', function (e) { move(e.touches[0].clientX); }, { passive: true });
    hit.addEventListener('touchmove', function (e) { move(e.touches[0].clientX); }, { passive: true });
    function hide() { tip.style.opacity = '0'; cross.setAttribute('opacity', '0'); }
    hit.addEventListener('mouseleave', hide);
    hit.addEventListener('touchend', hide);
  }

  /* -------------------------------------------------------------- render */

  function render() {
    var nightCount = Object.keys(store.nights).length;
    $('empty').classList.toggle('hidden', nightCount > 0);
    $('results').classList.toggle('hidden', nightCount === 0);
    renderFiles();
    if (!nightCount) { view.result = null; return; }

    var res = A.analyze(store, view.hours ? { hours: view.hours } : {});
    view.result = res;
    if (!view.hours) view.hours = res.hours;

    renderWindowPicker(res);
    renderCleanings();

    if (!res.trend) {
      $('summary').innerHTML = '';
      $('summary').appendChild(msgBlock(
        'Not enough usable nights yet. This needs at least 8 nights where the compressor ran ' +
        'continuously for ' + res.hours + ' hours. You have ' + res.rows.length + '. ' +
        'Upload more months, or pick a shorter window above.'));
      $('charts').classList.add('hidden');
      $('interp').classList.add('hidden');
      renderTable(res);
      return;
    }
    $('charts').classList.remove('hidden');
    $('interp').classList.remove('hidden');

    renderSummary(res);
    renderCharts(res);
    renderInterp(res);
    renderTable(res);
  }

  function msgBlock(text) { var d = el('div', 'msg'); d.textContent = text; return d; }

  function renderWindowPicker(res) {
    var sel = $('hours');
    var avail = res.availableHours;
    sel.innerHTML = '';
    [3, 4, 5, 6, 7, 8].forEach(function (h) {
      if (!avail[h]) return;
      var o = el('option', null, h + ' hours — ' + avail[h] + ' nights');
      o.value = h;
      if (h === res.hours) o.selected = true;
      sel.appendChild(o);
    });
  }

  function renderSummary(res) {
    var t = res.trend, box = $('summary');
    box.innerHTML = '';

    var span = (res.rows[res.rows.length - 1].ts - res.rows[0].ts) / DAY;
    var total = (Math.exp(t.g * span) - 1) * 100;
    var runtime = (Math.exp(-t.g * span) - 1) * 100;
    var declining = t.pctPerMonth < 0;
    var solid = Math.abs(t.tStat) >= 2;

    var v = el('div', 'verdict ' + (declining && solid ? 'bad' : (!declining && solid ? 'good' : '')));
    v.appendChild(el('span', 'dot'));
    var vb = el('div');
    var head, body;
    if (!solid) {
      head = 'No clear trend yet';
      body = 'Capacity is drifting ' + signed(t.pctPerMonth, 1) + '%/month, but the noise is as large as ' +
        'the signal (t = ' + fmt(t.tStat, 1) + '). Another month or two of data should settle it.';
    } else if (declining) {
      head = 'Cooling capacity is falling';
      body = 'Down <strong>' + fmt(Math.abs(t.pctPerMonth), 1) + '% per month</strong>, ' +
        fmt(Math.abs(total), 0) + '% across the ' + fmt(span, 0) + ' days on record. ' +
        (Math.abs(t.pctPerMonth) > 5
          ? 'That is faster than coil dust alone usually explains, so check refrigerant charge and the condenser alongside cleaning.'
          : 'Consistent with gradual fouling — a clean is worth scheduling.');
    } else {
      head = 'Cooling capacity is holding or improving';
      body = 'Up <strong>' + fmt(t.pctPerMonth, 1) + '% per month</strong> over the ' + fmt(span, 0) +
        ' days on record. If you cleaned recently, this is the recovery showing up.';
    }
    vb.appendChild(el('h3', null, head));
    var p = el('p'); p.innerHTML = body; vb.appendChild(p);
    v.appendChild(vb);
    box.appendChild(v);

    var stats = el('div', 'stats');
    function tile(k, val, cls, note) {
      var d = el('div', 'stat');
      d.appendChild(el('span', 'k', k));
      d.appendChild(el('span', 'v' + (cls ? ' ' + cls : ''), val));
      var n = el('span', 'n'); n.innerHTML = note; d.appendChild(n);
      return d;
    }
    stats.appendChild(tile('Trend', signed(t.pctPerMonth, 1) + '%',
      t.pctPerMonth < 0 ? 'neg' : 'pos',
      'per month, weather-normalized<br>(t = ' + fmt(t.tStat, 1) + ')'));
    stats.appendChild(tile('Change on record', signed(total, 0) + '%',
      total < 0 ? 'neg' : 'pos',
      shortDate(res.rows[0].ts) + ' → ' + shortDate(res.rows[res.rows.length - 1].ts) + '<br>' +
      fmt(t.intercept, 2) + ' → ' + fmt(t.intercept * Math.exp(t.g * span), 2) + ' °F/hr'));
    stats.appendChild(tile('Runtime penalty', signed(runtime, 0) + '%',
      runtime > 0 ? 'neg' : 'pos',
      'change in run time needed<br>for the same cooling'));
    stats.appendChild(tile('Evidence', String(res.rows.length),
      null, 'nights with a ' + res.hours + '-hour<br>full-load pull-down'));
    box.appendChild(stats);

    if (t.steps && t.steps.length) {
      var sb = el('div', 'note');
      sb.appendChild(el('h3', null, 'Effect of each cleaning'));
      var ul = el('ul');
      t.steps.forEach(function (st) {
        var li = el('li');
        var verdict = st.t > 1.5 ? 'capacity stepped up — the cleaning worked'
          : (st.t < -1.5 ? 'capacity stepped down, which is not what cleaning should do'
            : 'no measurable step — if the loss were fouling, cleaning should have restored it');
        li.innerHTML = '<b>' + longDate(st.date) + ':</b> ' + signed(st.pct, 1) + '% ' +
          '(t = ' + fmt(st.t, 1) + ') — ' + verdict + '.';
        ul.appendChild(li);
      });
      sb.appendChild(ul);
      sb.appendChild(el('p', null,
        'A step is the jump in normalized capacity across the cleaning date, holding the ' +
        'underlying decay rate fixed. A flat step after a thorough clean points at refrigerant ' +
        'charge or the compressor rather than dirt.'));
      box.appendChild(sb);
    }
  }

  function renderCharts(res) {
    var t = res.trend;
    var markers = (store.cleanings || []).map(function (c) {
      return { ts: new Date(c + 'T12:00:00').getTime() };
    });

    var capPts = res.rows.map(function (r, i) {
      return {
        ts: r.ts, y: t.normalized[i], label: longDate(r.day),
        tip: [['Capacity', fmt(t.normalized[i], 2) + ' °F/hr'],
              ['Drop', fmt(r.drop, 1) + ' °F in ' + res.hours + 'h'],
              ['Outdoor', fmt(r.tout, 1) + ' °F']]
      };
    });

    // Fitted decay, drawn per cleaning segment.
    var cuts = (store.cleanings || []).slice().sort().map(function (c) {
      return new Date(c + 'T12:00:00').getTime();
    });
    var segs = [], cur = [];
    res.rows.forEach(function (r, i) {
      if (cur.length && cuts.some(function (c) { return res.rows[i - 1].ts < c && r.ts >= c; })) {
        segs.push(cur); cur = [];
      }
      cur.push({ ts: r.ts, y: t.normalized[i] });
    });
    if (cur.length) segs.push(cur);

    var lines = segs.filter(function (s) { return s.length >= 3; }).map(function (s) {
      // level each segment at its own mean, sharing the fitted decay rate
      var mt = s.reduce(function (a, p) { return a + p.ts; }, 0) / s.length;
      var lm = s.reduce(function (a, p) { return a + Math.log(p.y); }, 0) / s.length;
      return {
        pts: [s[0].ts, s[s.length - 1].ts].map(function (x) {
          return [x, Math.exp(lm + t.g * (x - mt) / DAY)];
        })
      };
    });

    drawChart('c1', 't1', capPts, lines, '°F PER HOUR', markers);

    var rawPts = res.rows.map(function (r) {
      return {
        ts: r.ts, y: r.drop, label: longDate(r.day),
        tip: [['Drop', fmt(r.drop, 1) + ' °F'],
              ['Outdoor', fmt(r.tout, 1) + ' °F'],
              ['Start', fmt(r.tin0, 1) + ' °F']]
      };
    });
    var k = Math.min(7, Math.max(3, Math.round(res.rows.length / 9)));
    var ma = res.rows.map(function (_, i) {
      var lo = Math.max(0, i - Math.floor(k / 2)), hi = Math.min(res.rows.length, lo + k), s = 0;
      for (var j = lo; j < hi; j++) s += res.rows[j].drop;
      return [res.rows[i].ts, s / (hi - lo)];
    });
    $('malabel').textContent = k + '-night average';
    drawChart('c2', 't2', rawPts, [{ pts: ma }], '°F IN ' + res.hours + ' HOURS', markers);
  }

  function renderInterp(res) {
    var t = res.trend;
    $('envelope').innerHTML =
      'Envelope coefficient fitted from ' + res.envelope.n + ' compressor-off drift windows: ' +
      '<code>b = ' + fmt(res.envelope.b, 4) + '/hr</code> (time constant ' +
      fmt(1 / res.envelope.b, 1) + ' hr)' +
      (res.envelope.fallback ? ' — <b>not enough clean drift data, so a default was used</b>.' : '.');

    var lat = $('latent');
    if (res.latentTrend && Math.abs(t.pctPerMonth) > 1) {
      var sens = t.pctPerMonth, latp = res.latentTrend.pctPerMonth;
      var proportional = Math.abs(latp - sens) < Math.max(4, Math.abs(sens) * 0.6);
      lat.innerHTML = 'Sensible cooling is moving ' + signed(sens, 1) + '%/month and moisture removal ' +
        signed(latp, 1) + '%/month. ' + (proportional
          ? 'Those are roughly proportional, which points away from an airflow restriction ' +
            '(a clogged filter or evaporator makes the coil run colder and shifts the balance ' +
            '<em>toward</em> moisture removal) and toward the condenser, refrigerant charge, or the compressor.'
          : 'The two are diverging, which is the signature of an airflow problem — check the filter ' +
            'and the evaporator coil first.');
    } else {
      lat.textContent = 'Not enough data yet to split the loss between cooling and dehumidification.';
    }

    var sens2 = $('sens');
    if (res.sensitivity && res.sensitivity.length > 1) {
      sens2.innerHTML = 'Measured over different window lengths, the trend reads: ' +
        res.sensitivity.map(function (s) {
          return '<code>' + s.hours + 'h</code> ' + signed(s.pctPerMonth, 1) + '%/mo (n=' + s.n + ')';
        }).join(', ') +
        '. Longer windows are more reliable — the temperature drop is larger relative to the ' +
        'thermostat’s 0.1 °F logging resolution, and the building mass has caught up with ' +
        'the air, so less of the reading is start-up transient.';
    } else {
      sens2.textContent = 'Only one window length is available in this data.';
    }
  }

  function renderTable(res) {
    var tb = $('tbody');
    tb.innerHTML = '';
    var t = res.trend;
    res.rows.forEach(function (r, i) {
      var tr = el('tr');
      [r.day, fmt(t ? t.normalized[i] : r.cap, 2), fmt(r.cap, 2), fmt(r.drop, 1),
       fmt(r.tin0, 1), fmt(r.tout, 1), fmt(r.dp0, 1),
       r.latent === null ? '–' : fmt(r.latent, 2)].forEach(function (v) {
        tr.appendChild(el('td', null, v));
      });
      tb.appendChild(tr);
    });
    $('tcount').textContent = res.rows.length + ' rows';
  }

  function renderFiles() {
    var box = $('filelist');
    box.innerHTML = '';
    if (!store.files.length) { box.appendChild(el('p', null, 'No files loaded yet.')); return; }
    store.files.forEach(function (f) {
      var t = el('span', 'tag');
      t.appendChild(document.createTextNode(f.name.length > 34 ? f.name.slice(0, 31) + '…' : f.name));
      var s = el('span', null, ' ' + (f.start || '?') + '→' + (f.end || '?'));
      s.style.color = 'var(--muted)';
      t.appendChild(s);
      box.appendChild(t);
    });
  }

  function renderCleanings() {
    var box = $('cleanlist');
    box.innerHTML = '';
    if (!store.cleanings.length) {
      box.appendChild(el('p', null, 'None logged. Add the date of a coil cleaning or service visit and ' +
        'the chart will show whether capacity actually recovered.'));
      return;
    }
    store.cleanings.slice().sort().forEach(function (c) {
      var t = el('span', 'tag');
      t.appendChild(document.createTextNode(longDate(c)));
      var b = el('button', null, '×');
      b.title = 'Remove ' + c;
      b.setAttribute('aria-label', 'Remove cleaning on ' + longDate(c));
      b.onclick = function () {
        store.cleanings = store.cleanings.filter(function (x) { return x !== c; });
        save(); render();
      };
      t.appendChild(b);
      box.appendChild(t);
    });
  }

  /* ---------------------------------------------------------------- wiring */

  function init() {
    var drop = $('drop'), input = $('file');
    $('pick').onclick = function () { input.click(); };
    input.onchange = function () { handleFiles(input.files); input.value = ''; };

    ['dragenter', 'dragover'].forEach(function (ev) {
      drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.add('over'); });
    });
    ['dragleave', 'drop'].forEach(function (ev) {
      drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.remove('over'); });
    });
    drop.addEventListener('drop', function (e) {
      if (e.dataTransfer && e.dataTransfer.files) handleFiles(e.dataTransfer.files);
    });

    $('hours').onchange = function () { view.hours = +this.value; render(); };

    $('addclean').onclick = function () {
      var d = $('cleandate').value;
      if (!d) { flash('Pick a date first.', 'err'); return; }
      if (store.cleanings.indexOf(d) < 0) store.cleanings.push(d);
      $('cleandate').value = '';
      save(); render();
    };

    $('export').onclick = function () {
      var blob = new Blob([JSON.stringify(store)], { type: 'application/json' });
      var a = el('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'ac-efficiency-data.json';
      a.click();
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
    };

    $('importbtn').onclick = function () { $('importfile').click(); };
    $('importfile').onchange = function () {
      var f = this.files[0];
      if (!f) return;
      var r = new FileReader();
      r.onload = function () {
        try {
          var s = JSON.parse(r.result);
          if (!s || typeof s !== 'object' || !s.nights) throw new Error('not an export from this tool');
          store = s;
          var b = blank();
          Object.keys(b).forEach(function (k) { if (store[k] === undefined) store[k] = b[k]; });
          save(); view.hours = null; render();
          flash('Restored ' + Object.keys(store.nights).length + ' nights from backup.', 'ok');
        } catch (e) { flash('Could not read that backup: ' + e.message, 'err'); }
      };
      r.readAsText(f);
      this.value = '';
    };

    $('clear').onclick = function () {
      if (!confirm('Delete all stored nights, cleaning dates and file history from this browser? ' +
        'This cannot be undone — export a backup first if you want to keep it.')) return;
      store = blank();
      try { localStorage.removeItem(KEY); } catch (e) { /* nothing to do */ }
      view.hours = null;
      $('msgs').innerHTML = '';
      render();
    };

    var rt;
    window.addEventListener('resize', function () {
      clearTimeout(rt);
      rt = setTimeout(function () { if (view.result && view.result.trend) renderCharts(view.result); }, 140);
    });

    render();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
