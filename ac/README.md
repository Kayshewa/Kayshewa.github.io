# AC coil efficiency tracker

A static, client-side tool that turns ecobee runtime report CSVs into a measurement of
air-conditioner cooling capacity over time, so coil cleaning can be scheduled on evidence
rather than a calendar.

Live at `/ac/`. No build step, no dependencies, no server — open `index.html` directly or
serve the folder. All data stays in the browser's `localStorage`.

## Files

| File | Role |
|---|---|
| `index.html` | Page structure and copy |
| `app.css` | Design tokens, light/dark themes, layout |
| `analysis.js` | CSV parsing, statistics, the thermal model — no DOM access |
| `app.js` | File ingest, persistence, chart rendering, wiring |

`analysis.js` is deliberately DOM-free so it can be exercised from Node:

```js
const A = require('./analysis.js').ACAnalysis;
const store = { nights: {}, freefloat: [], cleanings: [], files: [] };
A.ingest(store, A.parseReport(fs.readFileSync('report.csv', 'utf8'), 'report.csv'));
console.log(A.analyze(store).trend);
```

## How the measurement works

When the compressor runs continuously at full load, indoor temperature follows

```
dTin/dt = b·(Tout − Tin) − a
```

where `b = UA/C` is the envelope coefficient and `a` is delivered sensible cooling, expressed
in °F/hr of house thermal mass. Rearranged, each qualifying night yields one measurement:

```
a = b · mean(Tout − Tin) + (Tin_start − Tin_end) / hours
```

Those nightly values are regressed in logs on outdoor temperature, starting indoor
temperature, indoor dewpoint and elapsed days, with Newey–West standard errors (consecutive
nights are correlated). The day coefficient is the reported trend. Logged cleaning dates add
one intercept per segment, so the jump across a cleaning is estimated while holding the
underlying decay rate fixed.

### Two things that are easy to get wrong

**`b` must come from compressor-off periods.** Fitting it on the pull-down itself lets it
absorb the lag of furniture and structure catching up with the air. On the reference dataset
that yields `b = 0.46/hr` (a 2.2 hr time constant, physically impossible for a house) against
`0.055/hr` (18 hr) from free-float drift — and it inverts the sign of the resulting trend.

**Total runtime is not a usable efficiency metric here.** With a setpoint far below what the
system can reach, the compressor runs ~95% of every night regardless of how well it is
working, so runtime is pinned by the schedule, not by performance. The pull-down *rate* is
the signal that isn't clipped.

## Limits

- Measures **delivered capacity, not COP or EER** — there is no power data in these reports.
- Outdoor temperature is ecobee's hourly weather-station feed, not an on-site sensor.
- Assumes single-stage cooling and constant thermal mass.
- A trend says something is degrading and roughly how fast. Distinguishing fouling from low
  refrigerant needs the cleaning log: clean, then watch for a step.
