/* Incident Lab page.
   Everything shown is read from window.INCIDENT_LAB (docs/design.md, "Run record").
   No figure is written in this file: a value that is missing or null is shown as "n/a".
   Data text reaches the page only as text nodes and attributes, never as markup. */
(function () {
  'use strict';

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const NA = 'n/a';
  const DECORATIVE = { 'aria-hidden': 'true', focusable: 'false' };

  // Colour and shape per event role. The same marker stands for a role in the verdict, the
  // figures, the strip chart and the timeline, so colour never carries the meaning alone.
  const ROLES = {
    inject: { name: 'Failure injected', tone: 'broken', shape: 'triangle' },
    symptom: { name: 'Symptom', tone: 'broken', shape: 'cross' },
    detect: { name: 'Noticed', tone: 'handled', shape: 'diamond' },
    mitigate: { name: 'Mitigated', tone: 'handled', shape: 'square' },
    operator: { name: 'Runbook step', tone: 'handled', shape: 'frame' },
    recover: { name: 'Recovered', tone: 'recovered', shape: 'disc' },
    info: { name: 'Note', tone: 'quiet', shape: 'dot' },
  };
  // Shapes in a 12 by 12 box: [element, attributes, drawn as an outline].
  const SHAPES = {
    triangle: ['polygon', { points: '1,2 11,2 6,11' }],
    cross: ['path', { d: 'M2.5 2.5l7 7M9.5 2.5l-7 7' }, true],
    diamond: ['polygon', { points: '6,0.5 11.5,6 6,11.5 0.5,6' }],
    square: ['rect', { x: 1.5, y: 1.5, width: 9, height: 9 }],
    frame: ['rect', { x: 2.4, y: 2.4, width: 7.2, height: 7.2 }, true],
    disc: ['circle', { cx: 6, cy: 6, r: 5 }],
    dot: ['circle', { cx: 6, cy: 6, r: 2.25 }],
  };
  // The marks of a run: key in run.marks, the role that draws it, its label on the strip chart.
  const MARKS = [
    ['injected', 'inject', 'Injected'], ['detected', 'detect', 'Noticed'],
    ['mitigated', 'mitigate', 'Mitigated'], ['recovered', 'recover', 'Recovered'],
  ];
  // focus.unit: "percent" and "ratio" hold 0 to 1, "ms" and "s" the plain quantity, "x" a burn rate.
  const UNITS = {
    percent: { factor: 100, suffix: '%', words: 'percent' },
    ratio: { factor: 100, suffix: '%', words: 'percent of limit' },
    ms: { factor: 1, suffix: ' ms', words: 'milliseconds' },
    s: { factor: 1, suffix: ' s', words: 'seconds' },
    x: { factor: 1, suffix: 'x', words: 'multiple of the sustainable rate' },
  };

  // Chart geometry in pixels.
  const CHAR_WIDTH = 6.8; // one 11px monospace character, rounded up
  const TICK_STEPS = [1, 2, 5, 10, 20, 30, 60, 120, 300, 600]; // seconds between axis ticks
  const MIN_TICK_GAP = 46;
  const BAR = { height: 40, left: 6, right: 8, axis: 34 };
  const STRIP = { plot: 190, labelRow: 16, footer: 40, right: 10, ruleGap: 4, labelGap: 6 };
  // Thresholds for switching the strip chart to a logarithmic axis, see stripModel.
  const LOG_AXIS = { range: 100, floor: 0.05 };
  // A drill records a long, uneventful baseline before it injects (the alert windows need one).
  // The chart shows only its last seconds, so the incident is not squeezed into a corner.
  const LEAD_IN_S = 15;

  // ---- Helpers -------------------------------------------------------------------------------

  const byId = (id) => document.getElementById(id);
  const isNum = (value) => typeof value === 'number' && Number.isFinite(value);
  const crisp = (x) => Math.round(x) + 0.5; // centre of a pixel, so a 1px rule stays sharp
  const wide = (from, to) => Math.max(0, to - from);
  const kids = (children) => children.flat(Infinity).filter(Boolean);

  function el(tag, className, ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.append(...kids(children));
    return node;
  }

  function svg(tag, attrs, ...children) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
    node.append(...kids(children));
    return node;
  }

  const fixed = (value, digits) => value.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  const count = (value) => (isNum(value) ? fixed(value, 0) : NA);
  const tenths = (value) => fixed(Math.round(value * 10) / 10 || 0, 1); // "|| 0" keeps -0 from printing as "-0.0"
  const seconds = (value) => (isNum(value) ? `${tenths(value)} s` : NA);
  const sinceInjection = (value) => (isNum(value) ? `${value >= 0.05 ? '+' : ''}${tenths(value)} s` : NA);
  const percentage = (value) => (isNum(value) ? `${parseFloat((value * 100).toFixed(3))}%` : NA);
  const plural = (n, one, many) => `${count(n)} ${n === 1 ? one : many}`;
  const sheetNumber = (index) => String(index + 1).padStart(2, '0');

  function quantity(value, unit) {
    if (!isNum(value)) return NA;
    const { factor = 1, suffix = '' } = UNITS[unit] ?? {};
    const scaled = Math.round(value * factor * 10) / 10;
    return fixed(scaled, Math.abs(scaled) < 100 && !Number.isInteger(scaled) ? 1 : 0) + suffix;
  }

  function stamp(iso) {
    const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?Z$/.exec(iso ?? '');
    return match ? `${match[1]} ${match[2]} UTC` : iso || NA;
  }

  function markerShape(role) {
    const { tone, shape } = ROLES[role] ?? ROLES.info;
    const [tag, attrs, outline] = SHAPES[shape];
    return svg(tag, { ...attrs, class: `c-${tone} ${outline ? 'c-open' : 'c-solid'}` });
  }
  const marker = (role) => svg('svg', { class: 'marker', viewBox: '0 0 12 12', ...DECORATIVE }, markerShape(role));

  // ---- Charts are redrawn at the real pixel width of their holder, so chart text is never scaled

  const charts = new Map(); // holder element -> { draw, width }
  const observer = new ResizeObserver((entries) => {
    // Drawing changes the height of the observed holder. Done inside this callback that would
    // count as a resize loop, so the drawing waits for the next frame.
    requestAnimationFrame(() => {
      for (const { target, contentRect } of entries) redraw(target, Math.floor(contentRect.width));
    });
  });

  function chart(holder, draw) {
    charts.set(holder, { draw, width: 0 });
    observer.observe(holder);
  }

  function redraw(holder, width) {
    const { draw, width: drawn } = charts.get(holder);
    if (width < 1 || width === drawn) return; // not laid out yet, or only the height changed
    charts.set(holder, { draw, width });
    holder.replaceChildren(draw(width));
  }

  function ticks(from, to, pixels) {
    const step = TICK_STEPS.find((candidate) => (candidate / (to - from)) * pixels >= MIN_TICK_GAP) ?? TICK_STEPS.at(-1);
    const out = [];
    for (let tick = Math.ceil(from / step) * step; tick <= to; tick += step) out.push(tick);
    return out;
  }

  // ---- Masthead ------------------------------------------------------------------------------

  function renderMasthead(data, scenarios) {
    const runs = scenarios.map((scenario) => scenario.run ?? {});
    const withMark = (key) => runs.filter((run) => isNum(run.marks?.[key])).length;
    const failed = runs.filter((run) => run.passed === false).length;
    const sentence = (role, text, className) => el('span', className, marker(role), text);
    byId('verdict').replaceChildren(...kids([
      sentence('inject', `${plural(scenarios.length, 'failure', 'failures')} injected.`),
      sentence('detect', `${count(withMark('detected'))} detected.`),
      sentence('recover', `${count(withMark('recovered'))} recovered.`),
      failed > 0 && sentence('symptom', `${count(failed)} of ${plural(runs.length, 'run', 'runs')} did not pass ${failed === 1 ? 'its' : 'their'} checks.`, 'verdict-failed'),
    ]));
    const time = el('time', '', stamp(data.generated_at));
    if (typeof data.generated_at === 'string') time.dateTime = data.generated_at;
    byId('generated').replaceChildren('Generated ', time, ', commit ', el('code', '', data.commit ?? NA));
  }

  // ---- Overview: one bar per scenario, all on one axis that starts at injection ---------------

  const barScale = (end, width) => (s) => BAR.left + (end ? s / end : 0) * (width - BAR.left - BAR.right);

  function drawBar(row, end, width) {
    const x = barScale(end, width);
    const mid = BAR.height / 2;
    // Never noticed: it stays "broken" until it recovered, or to the end of the axis.
    const noticed = [row.detect, row.recover, end].find(isNum);
    const until = isNum(row.recover) ? row.recover : end;
    return svg('svg', { width, height: BAR.height, ...DECORATIVE },
      ticks(0, end, width).map((tick) => svg('line', { class: tick ? 'c-grid' : 'c-axis', x1: crisp(x(tick)), x2: crisp(x(tick)), y1: 0, y2: BAR.height })),
      svg('rect', { class: 'c-broken c-solid', x: x(0), y: mid - 5, width: wide(x(0), x(noticed)), height: 10 }),
      svg('rect', { class: 'c-handled c-solid', x: x(noticed), y: mid - 2, width: wide(x(noticed), x(until)), height: 4 }),
      isNum(row.recover) && svg('circle', { class: 'c-recovered c-solid', cx: x(row.recover), cy: mid, r: 5 }));
  }

  function drawAxis(end, width) {
    const x = barScale(end, width);
    return svg('svg', { width, height: BAR.axis, ...DECORATIVE },
      svg('line', { class: 'c-axis', x1: x(0), x2: x(end), y1: 0.5, y2: 0.5 }),
      ticks(0, end, width).map((tick) => [
        svg('line', { class: 'c-axis', x1: crisp(x(tick)), x2: crisp(x(tick)), y1: 0, y2: 4 }),
        svg('text', { x: x(tick), y: 16, 'text-anchor': 'middle' }, String(tick)),
      ]),
      svg('text', { x: x(0) - 3, y: 30 }, 'seconds since injection'));
  }

  function renderOverview(scenarios) {
    const rows = scenarios.map((scenario, index) => ({
      id: scenario.id,
      number: sheetNumber(index),
      title: scenario.title ?? scenario.id,
      detect: scenario.run?.durations?.detect_s,
      recover: scenario.run?.durations?.recover_s,
    }));
    // The shared axis ends at the slowest recovery.
    const end = Math.max(0, ...rows.flatMap((row) => [row.detect, row.recover]).filter(isNum));
    // Padded to one width, so the figures line up down the column.
    const aligned = (texts) => texts.map((text) => text.padStart(Math.max(...texts.map((t) => t.length))));
    const noticed = aligned(rows.map((row) => seconds(row.detect)));
    const recovered = aligned(rows.map((row) => seconds(row.recover)));

    byId('overview-rows').replaceChildren(...rows.map((row, index) => {
      const bar = el('span', 'plot');
      chart(bar, (width) => drawBar(row, end, width));
      const link = el('a', 'overview-grid overview-row',
        el('span', 'overview-title', el('span', 'hang-number num', row.number), ` ${row.title}`, el('span', 'visually-hidden', ': ')),
        bar,
        el('span', 'overview-times num', `noticed in ${noticed[index]}, recovered in ${recovered[index]}`));
      link.href = `#${row.id}`;
      return el('li', 'hang', link);
    }));
    chart(byId('overview-axis'), (width) => drawAxis(end, width));
  }

  // ---- Strip chart: the focus series of one run against time -----------------------------------

  function stripModel(run) {
    const focus = run.focus ?? {};
    const times = run.series?.t ?? [];
    const values = run.series?.[focus.series] ?? [];
    const origin = isNum(run.marks?.injected) ? run.marks.injected : null;
    const from = origin === null ? -Infinity : origin - LEAD_IN_S;
    const points = times.map((time, index) => [time, values[index]]).filter(([time]) => isNum(time) && time >= from);
    const present = points.map(([, value]) => value).filter(isNum);
    const threshold = isNum(focus.threshold) ? focus.threshold : null;
    const low = Math.min(...present, ...(threshold === null ? [] : [threshold]));
    const high = Math.max(...present, ...(threshold === null ? [] : [threshold]));
    return {
      focus, points, threshold, low, high,
      empty: present.length === 0,
      missing: points.length - present.length,
      dataLow: Math.min(...present),
      dataHigh: Math.max(...present),
      start: points[0]?.[0],
      end: points.at(-1)?.[0],
      origin,
      recorded: times.length,
      marks: MARKS.filter(([key]) => isNum(run.marks?.[key])).map(([key, role, label]) => ({ role, label, at: run.marks[key] })),
      // A stretch far below the rest (a certificate with seconds left, next to one with an hour
      // left) would lie flat on the floor of a linear axis, together with its threshold. When the
      // threshold sits in the bottom twentieth of a range of two orders of magnitude, the axis is
      // logarithmic, and the caption says so. Minimum and maximum are labelled either way.
      log: threshold !== null && low > 0 && high / low >= LOG_AXIS.range && (threshold - low) / (high - low) < LOG_AXIS.floor,
    };
  }

  // Mark labels sit in rows above the plot, right of their rule or, where that would leave the
  // chart, left of it. Labels on one row keep the order of their marks and do not touch, and no
  // rule runs through a label on a lower row. With at most four marks every arrangement can be
  // tried, and the flattest one wins.
  function placeLabels(marks, width) {
    const side = (mark, left) => (left ? mark.x - STRIP.ruleGap - mark.w : mark.x + STRIP.ruleGap);
    const cost = (placed) => placed.reduce((sum, p) => sum + 10 * p.row + p.left, 100 * Math.max(0, ...placed.map((p) => p.row)));
    const clear = (a, b) => {
      if (a.row === b.row) {
        const [earlier, later] = a.x < b.x ? [a, b] : [b, a]; // b was placed first, so it wins a tie
        return earlier.x1 + STRIP.labelGap <= later.x0;
      }
      const [upper, lower] = a.row > b.row ? [a, b] : [b, a];
      return upper.x < lower.x0 || upper.x > lower.x1;
    };
    let best = null;
    (function search(placed) {
      if (best && cost(placed) >= cost(best)) return;
      const mark = marks[placed.length];
      if (!mark) { best = placed; return; }
      for (let row = 0; row < marks.length; row += 1) {
        for (const left of [0, 1]) {
          const x0 = side(mark, left);
          const candidate = { ...mark, row, left, x0, x1: x0 + mark.w };
          if (x0 >= 0 && candidate.x1 <= width && placed.every((other) => clear(candidate, other))) search([...placed, candidate]);
        }
      }
    })([]);
    // Too narrow for a clean arrangement: one row each, earlier marks higher, kept inside the chart.
    return best ?? marks.map((mark, index) => {
      const x0 = Math.max(0, Math.min(side(mark, 0), width - mark.w));
      return { ...mark, row: marks.length - 1 - index, left: 0, x0, x1: x0 + mark.w };
    });
  }

  function drawStrip(model, width) {
    if (model.empty) return el('p', 'small-print', 'No samples were recorded for this series.');
    const { unit } = model.focus;
    const flat = model.high === model.low;
    const scale = flat ? [model.high] : [model.high, model.low];
    const left = Math.max(...scale.map((value) => quantity(value, unit).length)) * CHAR_WIDTH + 12;
    const right = width - STRIP.right;
    const x = (time) => left + ((time - model.start) / (model.end - model.start || 1)) * (right - left);
    const labels = placeLabels(model.marks.map((mark) => ({ ...mark, x: x(mark.at), w: 16 + mark.label.length * CHAR_WIDTH })), width);
    const top = (Math.max(-1, ...labels.map((label) => label.row)) + 1) * STRIP.labelRow + 14;
    const bottom = top + STRIP.plot;
    const level = model.log ? Math.log : (value) => value;
    const y = (value) => (flat ? top + STRIP.plot / 2
      : bottom - ((level(value) - level(model.low)) / (level(model.high) - level(model.low))) * STRIP.plot);
    const at = Object.fromEntries(model.marks.map((mark) => [mark.role, x(mark.at)]));
    const origin = model.origin ?? model.start;
    const until = at.recover ?? right; // not recovered: the incident runs to the end of the recording
    const noticed = at.detect ?? until;
    // Straight segments between samples, a new subpath after every gap. Nothing is smoothed.
    const path = model.points.map(([time, value], index, all) => {
      if (!isNum(value)) return '';
      const starts = !isNum(all[index - 1]?.[1]);
      const alone = starts && !isNum(all[index + 1]?.[1]);
      return `${starts ? 'M' : 'L'}${x(time).toFixed(1)} ${y(value).toFixed(1)}${alone ? 'h0' : ''}`;
    }).join('');
    const thresholdY = model.threshold === null ? null : crisp(y(model.threshold));

    return svg('svg', { width, height: bottom + STRIP.footer, ...DECORATIVE },
      isNum(at.inject) && [
        svg('rect', { class: 'c-shade', x: at.inject, y: top, width: wide(at.inject, until), height: STRIP.plot }),
        // The same bar as in the overview: thick while unnoticed, thin while being handled.
        svg('rect', { class: 'c-broken c-solid', x: at.inject, y: top - 7, width: wide(at.inject, noticed), height: 5 }),
        svg('rect', { class: 'c-handled c-solid', x: noticed, y: top - 5.5, width: wide(noticed, until), height: 2 }),
      ],
      ticks(model.start - origin, model.end - origin, right - left).map((tick) => {
        const tickX = crisp(x(tick + origin));
        return [
          svg('line', { class: 'c-grid', x1: tickX, x2: tickX, y1: top, y2: bottom }),
          svg('line', { class: 'c-axis', x1: tickX, x2: tickX, y1: bottom, y2: bottom + 4 }),
          svg('text', { x: tickX, y: bottom + 17, 'text-anchor': 'middle' }, tick === 0 ? '0' : `${tick > 0 ? '+' : ''}${tick}`),
        ];
      }),
      svg('line', { class: 'c-grid', x1: left, x2: right, y1: top + 0.5, y2: top + 0.5 }),
      svg('line', { class: 'c-axis', x1: left, x2: right, y1: bottom + 0.5, y2: bottom + 0.5 }),
      svg('text', { x: right, y: bottom + 33, 'text-anchor': 'end' }, model.origin === null ? 'seconds since the recording started' : 'seconds since injection'),
      scale.map((value) => svg('text', { x: left - 8, y: y(value), dy: '0.32em', 'text-anchor': 'end' }, quantity(value, unit))),
      thresholdY !== null && svg('line', { class: 'c-threshold', x1: left, x2: right, y1: thresholdY, y2: thresholdY }),
      svg('path', { class: 'c-line', d: path }),
      labels.map((label) => {
        const centre = top - 16 - label.row * STRIP.labelRow;
        return [
          svg('line', { class: 'c-mark', x1: crisp(label.x), x2: crisp(label.x), y1: centre - 6, y2: bottom }),
          svg('g', { transform: `translate(${label.x0.toFixed(1)} ${centre - 6})` }, markerShape(label.role)),
          svg('text', { class: 'c-strong', x: (label.x0 + 16).toFixed(1), y: centre, dy: '0.32em' }, label.label),
        ];
      }),
      // Above the line where there is room, below it at the top of the plot.
      // At the left, over the quiet baseline, where the line is least likely to cross it.
      thresholdY !== null && svg('text', { class: 'c-strong c-halo', x: left + 6, y: thresholdY - top < 18 ? thresholdY + 14 : thresholdY - 6 },
        `threshold ${quantity(model.threshold, unit)}`));
  }

  // Caption under the chart and the text alternative read out in its place.
  function stripWords(model, durations) {
    const { label = NA, unit } = model.focus;
    const words = UNITS[unit]?.words ?? unit ?? NA;
    if (model.empty) return { caption: `${label}, ${words}.`, summary: `${label}: no samples were recorded.` };
    const caption = [
      `${label}, ${words}. One sample a second`,
      model.missing ? `, ${count(model.missing)} missing and left as gaps.` : '.',
      model.recorded > model.points.length ? ` Shown from ${count(LEAD_IN_S)} s before injection; the record holds the whole baseline.` : '',
      model.log ? ' The vertical axis is logarithmic, so the stretch near the threshold stays readable.' : '',
    ].join('');
    const summary = [
      `${label}, ${words}, recorded over ${seconds(model.end - model.start)}.`,
      `Lowest ${quantity(model.dataLow, unit)}, highest ${quantity(model.dataHigh, unit)}.`,
      model.threshold !== null && `Threshold ${quantity(model.threshold, unit)}.`,
      `Noticed after ${seconds(durations.detect_s)}, mitigated after ${seconds(durations.mitigate_s)}, recovered after ${seconds(durations.recover_s)}.`,
    ].filter(Boolean).join(' ');
    return { caption, summary };
  }

  // ---- Incident sheet --------------------------------------------------------------------------

  function impactSentence(impact) {
    if (!isNum(impact?.requests) || !isNum(impact?.failed)) return NA;
    const slow = isNum(impact.slow) ? ` ${count(impact.slow)} ${impact.slow === 1 ? 'was' : 'were'} slow.` : '';
    const during = isNum(impact.window_s) ? ` in the ${seconds(impact.window_s)} incident window` : '';
    return `${count(impact.failed)} of ${count(impact.requests)} requests failed${during}.${slow}`;
  }

  function historyLine(history) {
    if (!isNum(history?.runs) || history.runs <= 1) return '';
    const spread = (verb, stats) => (isNum(stats?.min) && isNum(stats?.max)
      ? ` ${verb} in ${tenths(stats.min)} to ${seconds(stats.max)} (median ${seconds(stats.median)}).` : '');
    const aborted = history.aborted ? `, ${count(history.aborted)} could not be carried out` : '';
    return `${count(history.runs)} recorded runs, ${count(history.passed)} passed${aborted}.${spread('Noticed', history.detect_s)}${spread('Recovered', history.recover_s)}`;
  }

  // Alert names inside event text are set in monospace, like everywhere else on the page.
  function withCode(text, names) {
    const known = names.filter(Boolean).map((name) => name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    const parts = known.length ? String(text).split(new RegExp(`(${known.join('|')})`)) : [String(text)];
    return el('span', 'event-text', parts.map((part, index) => (index % 2 ? el('code', '', part) : part)));
  }

  // Runbook steps come from Markdown: text between backticks is set as code.
  const inlineCode = (text) => String(text).split('`').map((part, index) => (index % 2 ? el('code', '', part) : part));

  function eventItem(event, origin, alert) {
    const role = ROLES[event.role] ? event.role : 'info';
    const offset = isNum(event.t) && isNum(origin) ? event.t - origin : null;
    return el('li', 'event',
      el('span', 'event-time num', sinceInjection(offset)),
      marker(role),
      el('span', 'event-body',
        el('span', 'event-source', event.source ?? NA),
        el('span', 'visually-hidden', ` ${ROLES[role].name}: `),
        withCode(event.text ?? NA, [alert, event.alert])));
  }

  function checkRow(check) {
    const [role, word] = { true: ['recover', 'Pass'], false: ['symptom', 'Fail'] }[check.passed] ?? ['info', NA];
    const name = el('th', '', check.name ?? NA);
    name.scope = 'row';
    // The labels are shown by the narrow layout, where the column headings are gone.
    const cell = (label, text) => {
      const node = el('td', 'num', text ?? NA);
      node.dataset.label = label;
      return node;
    };
    return el('tr', '',
      el('td', 'check-result', marker(role), word),
      name,
      cell('Observed', check.observed),
      cell('Limit', check.limit));
  }

  function renderSheet(template, scenario, index, slos) {
    const sheet = template.content.firstElementChild.cloneNode(true);
    const run = scenario.run ?? {};
    const durations = run.durations ?? {};
    const slot = (name) => sheet.querySelector(`[data-slot="${name}"]`);
    const titleId = `${scenario.id}-title`;

    sheet.id = scenario.id;
    sheet.setAttribute('aria-labelledby', titleId);
    slot('title').id = titleId;
    slot('number').textContent = sheetNumber(index);
    for (const key of ['title', 'what_breaks', 'mechanism', 'expected_alert', 'runbook_path', 'command']) {
      slot(key).textContent = scenario[key] ?? NA;
    }
    for (const node of sheet.querySelectorAll('[data-marker]')) node.prepend(marker(node.getAttribute('data-marker')));

    const slo = slos.find((candidate) => candidate?.name === scenario.protects);
    slot('protects').append(...kids([el('code', '', scenario.protects ?? NA), slo && el('span', 'num', `objective ${percentage(slo.objective)}`)]));
    const healing = { self: ['recover', 'Healed itself'], runbook: ['operator', 'Needed a runbook step'] }[scenario.healing];
    slot('healing').append(...(healing ? [marker(healing[0]), healing[1]] : [NA]));

    for (const key of ['detect_s', 'mitigate_s', 'recover_s']) {
      slot(key).append(...(isNum(durations[key]) ? [tenths(durations[key]), el('span', 'unit', ' s')] : [NA]));
    }
    // The contract: "mitigated" is null when recovery needed no separate mitigation.
    if (run.marks?.mitigated === null) slot('mitigate_s').after(el('dd', 'figure-note', 'No separate mitigation step.'));
    slot('impact').textContent = impactSentence(run.impact);
    slot('scripted').hidden = scenario.healing !== 'runbook';
    const history = historyLine(scenario.history);
    slot('history').textContent = history;
    slot('history').hidden = !history;

    const model = stripModel(run);
    const words = stripWords(model, durations);
    slot('chart').setAttribute('aria-label', words.summary);
    slot('caption').textContent = words.caption;
    chart(slot('chart'), (width) => drawStrip(model, width));

    slot('events').append(...(run.events ?? []).map((event) => eventItem(event, run.marks?.injected, scenario.expected_alert)));
    slot('checks').append(...(run.checks ?? []).map(checkRow));
    slot('steps').append(...(scenario.runbook_first_steps ?? []).map((step) => el('li', '', inlineCode(step))));
    return sheet;
  }

  // ---- How to read this page -------------------------------------------------------------------

  function renderReading(environment, slos) {
    const facts = [
      ['Runtime', environment.runtime], ['Machine', environment.machine], ['Python', environment.python], ['Load', environment.load],
      ['Time compression', isNum(environment.time_compression) ? `${count(environment.time_compression)} to 1` : null],
      ['Machine load average', isNum(environment.load_average) ? fixed(environment.load_average, 1) : null],
    ];
    byId('environment-note').textContent = environment.note ?? NA;
    byId('environment').replaceChildren(...facts.map(([name, value]) => el('div', '', el('dt', '', name), el('dd', 'num', value ?? NA))));
    byId('slos').replaceChildren(...slos.map((slo) => {
      const name = el('th', '', el('code', '', slo?.name ?? NA));
      name.scope = 'row';
      return el('tr', '', name, el('td', 'num', percentage(slo?.objective)), el('td', '', slo?.description ?? NA));
    }));
    byId('marker-key').replaceChildren(...Object.entries(ROLES).map(([role, { name }]) => el('li', '', marker(role), name)));
  }

  // ---- Start -----------------------------------------------------------------------------------

  function render(data) {
    const scenarios = data.scenarios.filter((scenario) => scenario && typeof scenario.id === 'string');
    const slos = Array.isArray(data.slos) ? data.slos : [];
    if (data.sample === true) {
      // Invented numbers must never pass for measured ones: banner on, provenance claim replaced.
      byId('sample-banner').hidden = false;
      byId('provenance').textContent = byId('sample-banner').textContent;
    }
    renderMasthead(data, scenarios);
    renderOverview(scenarios);
    const template = byId('sheet-template');
    byId('sheets').replaceChildren(...scenarios.map((scenario, index) => renderSheet(template, scenario, index, slos)));
    renderReading(data.environment ?? {}, slos);
  }

  // Say plainly why there is nothing to read, instead of showing an empty page.
  function stop(message) {
    for (const id of ['main', 'reading']) byId(id).hidden = true;
    byId('notice').textContent = message;
    byId('notice').hidden = false;
  }

  function start() {
    const data = window.INCIDENT_LAB;
    if (!data || !Array.isArray(data.scenarios)) {
      stop('No recorded runs yet. Run `make drills`, which records the five drills and writes data/runs.js for this page.');
      return;
    }
    try {
      render(data);
    } catch (error) {
      stop(`The run data could not be drawn: ${error.message}`);
      throw error;
    }
  }

  // index.html loads data/runs.js, written by `lab publish` from the recorded runs, before this
  // file. There is no fallback to invented numbers: without recorded runs the page says so.
  start();
})();
