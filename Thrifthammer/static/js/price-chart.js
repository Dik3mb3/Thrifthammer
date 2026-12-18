/*
 * Price history chart (product pages).
 *
 * Reads the JSON the server puts in #ph-chart-data (see prices/chart.py) and draws an
 * inline SVG chart: the Best, Typical and Average price per day as step lines (a shop's
 * price holds until it changes) plus a dashed MSRP line, with range tabs, a crosshair
 * tooltip, keyboard support and a table view of the same numbers. Every name that comes
 * from the data is written with textContent, never innerHTML.
 */
(function () {
  'use strict';

  const NS = 'http://www.w3.org/2000/svg';
  const DAY_MS = 86400000;
  const MARGIN = { top: 16, right: 64, bottom: 28, left: 50 };
  const RANGES = [['30 Days', 30], ['90 Days', 90], ['180 Days', 180], ['Annual', 365], ['Historic', null]];
  const SERIES = [
    { key: 'average', label: 'Average Price', cls: 'ph-s-average' },
    { key: 'typical', label: 'Typical Price', cls: 'ph-s-typical' },
    { key: 'best', label: 'Best Price', cls: 'ph-s-best' },
  ];
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const TABLE_ROWS = 60;

  function svgEl(name, attrs, parent) {
    const node = document.createElementNS(NS, name);
    Object.keys(attrs || {}).forEach((key) => node.setAttribute(key, attrs[key]));
    if (parent) { parent.appendChild(node); }
    return node;
  }

  function svgText(parent, attrs, text) {
    const node = svgEl('text', attrs, parent);
    node.textContent = text;
    return node;
  }

  function htmlEl(name, className, text, parent) {
    const node = document.createElement(name);
    if (className) { node.className = className; }
    if (text !== undefined && text !== null) { node.textContent = text; }
    if (parent) { parent.appendChild(node); }
    return node;
  }

  function niceTicks(min, max, target) {
    const raw = ((max - min) || 1) / target;
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
    const ticks = [];
    for (let v = Math.floor(min / step) * step; ; v += step) {
      ticks.push(Math.round(v * 100) / 100);
      if (v >= max - step * 0.001) { break; }
    }
    return ticks;
  }

  function dateAt(ctx, index) { return new Date(ctx.startMs + index * DAY_MS); }

  function formatDate(date, withYear) {
    return date.getUTCDate() + ' ' + MONTHS[date.getUTCMonth()] + (withYear ? ' ' + date.getUTCFullYear() : '');
  }

  function money(ctx, value) {
    return ctx.data.symbol + value.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function visibleSeries(ctx) { return SERIES.filter((s) => !ctx.hidden[s.key]); }

  function firstIndex(ctx) { return ctx.days === null ? 0 : Math.max(0, ctx.n - 1 - ctx.days); }

  /* ---------- scales ---------- */

  function buildScales(ctx, width, height) {
    const lo = firstIndex(ctx);
    const hi = ctx.n - 1;
    const values = [];
    visibleSeries(ctx).forEach((s) => {
      for (let i = lo; i <= hi; i++) { if (ctx.data[s.key][i] !== null) { values.push(ctx.data[s.key][i]); } }
    });
    if (ctx.data.msrp) { values.push(ctx.data.msrp); }
    if (!values.length) { values.push(0, 1); }
    const min = Math.min.apply(null, values);
    const max = Math.max.apply(null, values);
    const pad = ((max - min) || max || 1) * 0.12;
    const ticks = niceTicks(Math.max(0, min - pad), max + pad, 4);
    const top = ticks[ticks.length - 1];
    const bottom = ticks[0];
    const plotW = width - MARGIN.left - MARGIN.right;
    const plotH = height - MARGIN.top - MARGIN.bottom;
    return {
      lo: lo, hi: hi, ticks: ticks, plotW: plotW, plotH: plotH, width: width, height: height,
      x: (i) => MARGIN.left + (hi === lo ? 0 : ((i - lo) / (hi - lo)) * plotW),
      y: (v) => MARGIN.top + (1 - (v - bottom) / ((top - bottom) || 1)) * plotH,
    };
  }

  /* ---------- drawing ---------- */

  function drawGrid(ctx, svg, sc) {
    const whole = sc.ticks.every((t) => Math.round(t) === t);
    sc.ticks.forEach((tick) => {
      svgEl('line', { x1: MARGIN.left, x2: sc.width - MARGIN.right, y1: sc.y(tick), y2: sc.y(tick), class: 'ph-grid' }, svg);
      const label = whole ? String(tick) : tick.toFixed(2);
      svgText(svg, { x: MARGIN.left - 8, y: sc.y(tick) + 4, class: 'ph-tick', 'text-anchor': 'end' }, ctx.data.symbol + label);
    });
    const count = Math.max(2, Math.min(6, Math.floor(sc.plotW / 90)));
    const withYear = (sc.hi - sc.lo) > 300;
    for (let k = 0; k < count; k++) {
      const index = Math.round(sc.lo + ((sc.hi - sc.lo) * k) / (count - 1));
      const anchor = k === 0 ? 'start' : (k === count - 1 ? 'end' : 'middle');
      svgText(svg, { x: sc.x(index), y: sc.height - 8, class: 'ph-tick', 'text-anchor': anchor },
        formatDate(dateAt(ctx, index), withYear));
    }
  }

  function segments(values, sc) {
    const out = [];
    let current = [];
    for (let i = sc.lo; i <= sc.hi; i++) {
      if (values[i] === null) {
        if (current.length) { out.push(current); }
        current = [];
      } else {
        current.push([sc.x(i), sc.y(values[i])]);
      }
    }
    if (current.length) { out.push(current); }
    return out;
  }

  /* A price holds until the next reading, so the line runs flat and then steps. */
  function stepPath(points) {
    return points.map((p, i) => (i
      ? 'H' + p[0].toFixed(1) + 'V' + p[1].toFixed(1)
      : 'M' + p[0].toFixed(1) + ' ' + p[1].toFixed(1))).join('');
  }

  function drawSeries(ctx, svg, sc) {
    visibleSeries(ctx).forEach((s) => {
      segments(ctx.data[s.key], sc).forEach((points) => {
        svgEl('path', { d: stepPath(points), class: 'ph-line ' + s.cls }, svg);
      });
    });
  }

  function drawMsrp(ctx, svg, sc) {
    if (!ctx.data.msrp) { return; }
    const y = sc.y(ctx.data.msrp);
    svgEl('line', { x1: MARGIN.left, x2: sc.width - MARGIN.right, y1: y, y2: y, class: 'ph-msrp' }, svg);
    svgText(svg, { x: MARGIN.left + 6, y: y - 6, class: 'ph-msrp-label' }, 'MSRP ' + money(ctx, ctx.data.msrp));
  }

  function lastWithValue(values, sc) {
    for (let i = sc.hi; i >= sc.lo; i--) { if (values[i] !== null) { return i; } }
    return null;
  }

  /*
   * The low for the range being shown (the same figure as the "lowest price" table), drawn
   * where the price first reached it. Skipped when it was reached before the range starts.
   */
  function lowIndex(ctx, sc, best) {
    const low = ctx.data.lows.find((item) => item.days === ctx.days);
    if (!low) { return null; }
    const index = Math.round((Date.parse(low.since + 'T00:00:00Z') - ctx.startMs) / DAY_MS);
    return (index >= sc.lo && index <= sc.hi && best[index] === low.price) ? index : null;
  }

  function drawMarkers(ctx, svg, sc) {
    if (ctx.hidden.best) { return; }
    const best = ctx.data.best;
    const end = lastWithValue(best, sc);
    const low = lowIndex(ctx, sc, best);
    if (low !== null && low !== end) {
      const x = sc.x(low);
      svgEl('circle', { cx: x, cy: sc.y(best[low]), r: 4.5, class: 'ph-ring' }, svg);
      const anchor = x > sc.width - MARGIN.right - 90 ? 'end' : 'start';
      svgText(svg, { x: anchor === 'end' ? x + 4 : x - 4, y: sc.y(best[low]) + 18, class: 'ph-low-label', 'text-anchor': anchor },
        'Lowest ' + money(ctx, best[low]));
    }
    if (end !== null) {
      svgEl('circle', { cx: sc.x(end), cy: sc.y(best[end]), r: 4, class: 'ph-dot ph-s-best-fill' }, svg);
      svgText(svg, { x: sc.x(end) + 9, y: sc.y(best[end]) + 4, class: 'ph-end-label' }, money(ctx, best[end]));
    }
  }

  /* ---------- crosshair and tooltip ---------- */

  function showAt(ctx, index) {
    const sc = ctx.sc;
    ctx.cursor = Math.max(sc.lo, Math.min(sc.hi, index));
    const x = sc.x(ctx.cursor);
    ctx.cross.setAttribute('x1', x);
    ctx.cross.setAttribute('x2', x);
    ctx.cross.style.display = '';
    ctx.dots.forEach((dot) => {
      const value = ctx.data[dot.key][ctx.cursor];
      dot.node.style.display = (value === null || ctx.hidden[dot.key]) ? 'none' : '';
      if (value !== null) { dot.node.setAttribute('cx', x); dot.node.setAttribute('cy', sc.y(value)); }
    });
    fillTooltip(ctx);
    placeTooltip(ctx, x);
  }

  /* Beside the crosshair, on whichever side has room, and never outside the chart. */
  function placeTooltip(ctx, x) {
    const tip = ctx.tip;
    tip.hidden = false;
    const room = ctx.plot.clientWidth;
    const width = tip.offsetWidth;
    const left = (x + 14 + width <= room) ? x + 14 : x - 14 - width;
    tip.style.right = 'auto';
    tip.style.left = Math.max(0, Math.min(left, room - width)) + 'px';
  }

  function fillTooltip(ctx) {
    const tip = ctx.tip;
    tip.textContent = '';
    htmlEl('div', 'ph-tip-date', formatDate(dateAt(ctx, ctx.cursor), true), tip);
    let any = false;
    SERIES.slice().reverse().forEach((s) => {
      const value = ctx.data[s.key][ctx.cursor];
      if (value === null || ctx.hidden[s.key]) { return; }
      any = true;
      const row = htmlEl('div', 'ph-tip-row', null, tip);
      htmlEl('span', 'ph-key ' + s.cls, null, row);
      htmlEl('strong', 'ph-tip-value', money(ctx, value), row);
      let name = s.label;
      if (s.key === 'best') { name += ' at ' + ctx.data.retailers[ctx.data.bestAt[ctx.cursor]]; }
      htmlEl('span', 'ph-tip-name', name, row);
    });
    if (!any) { htmlEl('div', 'ph-tip-name', 'Nothing in stock', tip); }
  }

  function hideCursor(ctx) {
    ctx.cursor = null;
    ctx.tip.hidden = true;
    ctx.cross.style.display = 'none';
    ctx.dots.forEach((dot) => { dot.node.style.display = 'none'; });
  }

  function drawOverlay(ctx, svg, sc) {
    ctx.cross = svgEl('line', { y1: MARGIN.top, y2: MARGIN.top + sc.plotH, class: 'ph-cross', style: 'display:none' }, svg);
    ctx.dots = SERIES.map((s) => ({
      key: s.key, node: svgEl('circle', { r: 4, class: 'ph-dot ' + s.cls + '-fill', style: 'display:none' }, svg),
    }));
    const hit = svgEl('rect', { x: MARGIN.left, y: MARGIN.top, width: sc.plotW, height: sc.plotH, class: 'ph-hit' }, svg);
    hit.addEventListener('pointermove', (event) => {
      const box = svg.getBoundingClientRect();
      const px = (event.clientX - box.left) * (sc.width / box.width);
      showAt(ctx, Math.round(sc.lo + ((px - MARGIN.left) / sc.plotW) * (sc.hi - sc.lo)));
    });
    hit.addEventListener('pointerleave', () => hideCursor(ctx));
  }

  /* ---------- table view ---------- */

  function renderTable(ctx) {
    const box = ctx.tableBox;
    box.textContent = '';
    const table = htmlEl('table', 'ph-data', null, box);
    const head = htmlEl('tr', '', null, htmlEl('thead', '', null, table));
    ['Date', 'Best Price', 'Retailer', 'Typical Price', 'Average Price'].forEach((h) => {
      const th = htmlEl('th', '', h, head);
      th.scope = 'col';
    });
    const body = htmlEl('tbody', '', null, table);
    const lo = firstIndex(ctx);
    const step = Math.max(1, Math.ceil((ctx.n - lo) / TABLE_ROWS));
    for (let i = ctx.n - 1; i >= lo; i -= step) {
      if (ctx.data.best[i] === null) { continue; }
      const row = htmlEl('tr', '', null, body);
      [formatDate(dateAt(ctx, i), true), money(ctx, ctx.data.best[i]), ctx.data.retailers[ctx.data.bestAt[i]],
        money(ctx, ctx.data.typical[i]), ctx.data.average[i] === null ? 'n/a' : money(ctx, ctx.data.average[i])]
        .forEach((value) => htmlEl('td', '', value, row));
    }
  }

  /* ---------- assembly ---------- */

  function render(ctx) {
    const width = Math.max(280, Math.floor(ctx.plot.clientWidth));
    const height = width < 520 ? 250 : 300;
    const sc = buildScales(ctx, width, height);
    ctx.sc = sc;
    const svg = svgEl('svg', { viewBox: '0 0 ' + width + ' ' + height, width: width, height: height, class: 'ph-svg', role: 'img', 'aria-label': ctx.summary });
    drawGrid(ctx, svg, sc);
    drawMsrp(ctx, svg, sc);
    drawSeries(ctx, svg, sc);
    drawMarkers(ctx, svg, sc);
    drawOverlay(ctx, svg, sc);
    if (ctx.svg) { ctx.plot.replaceChild(svg, ctx.svg); } else { ctx.plot.insertBefore(svg, ctx.plot.firstChild); }
    ctx.svg = svg;
    hideCursor(ctx);
    renderTable(ctx);
  }

  function buildRangeButtons(ctx, root) {
    const holder = root.querySelector('[data-ph-ranges]');
    const options = RANGES.filter((r) => r[1] === null || ctx.n - 1 > r[1]);
    if (options.length < 2) { return; }
    options.forEach((range) => {
      const button = htmlEl('button', 'ph-range', range[0], holder);
      button.type = 'button';
      button.setAttribute('aria-pressed', String(range[1] === ctx.days));
      button.addEventListener('click', () => {
        ctx.days = range[1];
        Array.prototype.forEach.call(holder.children, (b) => b.setAttribute('aria-pressed', String(b === button)));
        render(ctx);
      });
    });
  }

  function buildLegend(ctx, root) {
    const holder = root.querySelector('[data-ph-legend]');
    SERIES.slice().reverse().forEach((s) => {
      const button = htmlEl('button', 'ph-legend-item', null, holder);
      button.type = 'button';
      button.setAttribute('aria-pressed', 'true');
      htmlEl('span', 'ph-key ' + s.cls, null, button);
      htmlEl('span', '', s.label, button);
      button.addEventListener('click', () => {
        ctx.hidden[s.key] = !ctx.hidden[s.key];
        button.setAttribute('aria-pressed', String(!ctx.hidden[s.key]));
        render(ctx);
      });
    });
    if (ctx.data.msrp) {
      const note = htmlEl('span', 'ph-legend-item ph-legend-static', null, holder);
      htmlEl('span', 'ph-key ph-key-msrp', null, note);
      htmlEl('span', '', 'MSRP', note);
    }
  }

  function attachKeys(ctx) {
    ctx.plot.addEventListener('keydown', (event) => {
      const step = event.shiftKey ? 7 : 1;
      const from = ctx.cursor === null ? ctx.sc.hi : ctx.cursor;
      if (event.key === 'ArrowLeft') { showAt(ctx, from - step); } else if (event.key === 'ArrowRight') { showAt(ctx, from + step); } else if (event.key === 'Home') { showAt(ctx, ctx.sc.lo); } else if (event.key === 'End') { showAt(ctx, ctx.sc.hi); } else if (event.key === 'Escape') { hideCursor(ctx); } else { return; }
      event.preventDefault();
    });
    ctx.plot.addEventListener('blur', () => hideCursor(ctx));
  }

  function init(root) {
    const node = root.querySelector('#ph-chart-data');
    if (!node) { return; }
    const data = JSON.parse(node.textContent);
    const ctx = {
      data: data, n: data.best.length, startMs: Date.parse(data.start + 'T00:00:00Z'),
      days: data.best.length > 366 ? 365 : null, hidden: {}, cursor: null, svg: null,
      plot: root.querySelector('[data-ph-plot]'), tableBox: root.querySelector('[data-ph-table]'),
      summary: root.getAttribute('data-summary') || 'Price history chart',
    };
    ctx.tip = htmlEl('div', 'ph-tip', null, ctx.plot);
    ctx.tip.hidden = true;
    ctx.tip.setAttribute('aria-live', 'polite');
    buildRangeButtons(ctx, root);
    buildLegend(ctx, root);
    attachKeys(ctx);
    render(ctx);
    root.classList.add('ph-ready');
    if (window.ResizeObserver) {
      let width = ctx.plot.clientWidth;
      new ResizeObserver(() => {
        if (Math.abs(ctx.plot.clientWidth - width) > 1) { width = ctx.plot.clientWidth; render(ctx); }
      }).observe(ctx.plot);
    }
  }

  document.querySelectorAll('[data-ph-chart]').forEach(init);
})();
