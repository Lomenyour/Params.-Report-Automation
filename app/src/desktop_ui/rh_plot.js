'use strict';

window.GtuRH = (() => {
  const prefixes = ['start', 'end'];
  const colors = {start:'#4472c4', end:'#c00000'};
  const labels = {start:'Условно-чистая', end:'Условно-загрязнённая'};
  const states = {start:'Условно-чистое состояние', end:'Условно-загрязнённое состояние'};
  const dimensions = {width:900, height:468, left:105, top:20, right:877, bottom:407};
  const tickFormat = new Intl.NumberFormat('ru-RU', {maximumFractionDigits:3});
  const clamp = (value, min, max) => Math.max(min, Math.min(value, max));

  function html(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }

  function svg(tag, attributes = {}, text) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    if (text) node.textContent = text;
    return node;
  }

  function placeLine(node, a, b) {
    for (const [name, value] of [['x1', a[0]], ['y1', a[1]], ['x2', b[0]], ['y2', b[1]]])
      node.setAttribute(name, value);
  }

  function button(text, className = 'gtu-action') {
    const result = html('button', className, text);
    result.type = 'button';
    return result;
  }

  function mount(host, data, options) {
    if (!data.periods.length) {
      host.append(html('p', 'gtu-caption', 'Недостаточно пригодных окон для РХ.'));
      return {setBusy() {}};
    }
    const {selection} = options;
    if (selection.revision !== data.revision) {
      selection.revision = data.revision;
      if (!data.retain_selection || !data.periods.some(item => item.period === selection.period)) {
        selection.period = data.periods[0].period;
        selection.prefix = null;
        selection.zoom = 1;
      }
    }
    let busy = options.busy, current, item, plot, draft = null, drag = null;
    const pickers = html('div', 'gtu-rh-pickers');
    const period = html('select', 'gtu-field');
    period.id = 'gtu-rh-period';
    const periodField = html('div', 'gtu-rh-picker');
    const periodLabel = html('label', 'gtu-caption', 'Период');
    periodLabel.htmlFor = period.id;
    periodField.append(periodLabel, period);
    const variant = html('select', 'gtu-field');
    variant.id = 'gtu-rh-variant';
    variant.setAttribute('aria-label', 'Вариант РХ');
    variant.setAttribute('data-choice-title-hidden', '');
    pickers.append(periodField, variant);
    for (const item of data.periods) period.append(new Option(`Период ${item.period}`, item.period));
    period.value = String(selection.period);

    const toolbar = html('div', 'gtu-rh-toolbar');
    const lineChoices = html('div', 'gtu-rh-lines');
    lineChoices.setAttribute('role', 'group');
    lineChoices.setAttribute('aria-label', 'Линия РХ для настройки полосы');
    const lineButtons = {};
    for (const prefix of prefixes) {
      const choice = button(null, 'gtu-action gtu-rh-line');
      choice.dataset.rhLine = prefix;
      const chip = html('span', 'gtu-rh-chip');
      chip.style.background = colors[prefix];
      const count = html('span', 'gtu-rh-count');
      choice.append(chip, html('span', '', labels[prefix]), count);
      choice.onclick = () => chooseLine(prefix);
      lineChoices.append(choice);
      lineButtons[prefix] = {choice, count};
    }
    const fit = button('100 %');
    fit.classList.add('gtu-rh-fit');
    fit.title = 'Вернуть масштаб по ширине. Колесо мыши меняет масштаб графика.';
    fit.onclick = () => {
      setZoom(1);
      stage.scrollLeft = 0;
    };
    lineChoices.append(fit);
    const bounds = html('div', 'gtu-rh-bounds');
    const inputs = ['Ниже, нм³/ч', 'Выше, нм³/ч'].map((label, index) => {
      const field = html('label', 'gtu-rh-bound', label);
      const input = html('input', 'gtu-field');
      input.type = 'number';
      input.step = 'any';
      input.min = '0';
      input.dataset.rhBound = index === 0 ? 'lower' : 'upper';
      input.onchange = () => {
        const value = input.valueAsNumber;
        if (busy || !Number.isFinite(value)) {
          paint();
          return;
        }
        const limits = plot.limits(selection.prefix);
        draft[index] = clamp(index === 0 ? -value : value, limits[0], limits[1]);
        commitBand();
      };
      field.append(input);
      bounds.append(field);
      return input;
    });
    const reset = button('Сбросить полосу');
    reset.dataset.rhReset = '';
    reset.onclick = () => {
      if (busy || !selection.prefix) return;
      const prefix = selection.prefix;
      delete data.display.bands[bandKey(prefix)];
      update({prefix, bounds:null});
      chooseLine(null);
      lineButtons[prefix].choice.focus();
    };
    bounds.append(reset);
    const refitControls = html('div','gtu-rh-refit-controls');
    const refit = button('Пересчитать по видимым', 'gtu-action gtu-primary');
    refit.dataset.rhRefit = '';
    refit.title = 'Исключить скрытые точки из регрессии выбранной линии';
    refit.onclick = () => update({prefix:selection.prefix,fit:'apply'});
    const restore = button('Вернуть точки линии');
    restore.dataset.rhRestore = '';
    restore.onclick = () => update({prefix:selection.prefix,fit:'restore'});
    refitControls.append(refit,restore);
    const hint = html('p', 'gtu-caption gtu-rh-hint');
    const warning = html('p','gtu-caption gtu-rh-fit-warning',
      'После пересчёта красная прямая ниже синей на части диапазона мощности.');
    warning.setAttribute('role','status');
    toolbar.append(lineChoices, bounds, refitControls, hint, warning);
    const stage = html('div', 'gtu-rh-stage');
    host.append(pickers, toolbar, stage);

    function bandKey(prefix) {
      return `${current.period}:${variant.value}:${prefix}`;
    }

    function bandFor(prefix) {
      return data.display.bands[bandKey(prefix)];
    }

    function update(fields = {}) {
      options.send('rhDisplay', {revision:data.revision, period:current.period,
        rank:Number(variant.value), ...fields});
    }

    function chooseLine(prefix) {
      if (busy) return;
      selection.prefix = prefix;
      draft = prefix ? [...(bandFor(prefix) || plot.defaultBand(prefix))] : null;
      paint();
    }

    function commitBand() {
      const prefix = selection.prefix;
      data.display.bands[bandKey(prefix)] = [...draft];
      update({prefix, bounds:draft});
      paint();
    }

    function paint() {
      let visibleCount = 0, activeCount = 0;
      for (const prefix of prefixes) {
        const {choice, count} = lineButtons[prefix];
        const active = selection.prefix === prefix;
        const band = active ? draft : bandFor(prefix);
        const [shown, total] = plot.showPoints(prefix, band);
        if (active) [visibleCount, activeCount] = [shown, total];
        const excluded = item.series[prefix].excluded;
        choice.setAttribute('aria-pressed', String(active));
        choice.disabled = busy;
        count.textContent = `${shown}/${total}${excluded ? ` · исключено ${excluded}` : ''}`;
        choice.title = `Видно ${shown} из ${total} точек, в регрессии исключено ${excluded}`;
      }
      period.disabled = busy;
      variant.disabled = busy;
      bounds.hidden = !draft;
      refitControls.hidden = !draft;
      reset.disabled = busy || !bandFor(selection.prefix);
      refit.disabled = busy || Boolean(drag) || !bandFor(selection.prefix) ||
        visibleCount < 2 || visibleCount >= activeCount;
      restore.hidden = !item.series[selection.prefix]?.excluded;
      restore.disabled = busy;
      warning.hidden = !item.dirty_below;
      inputs.forEach((input, index) => {
        input.disabled = busy;
        if (draft) input.value = String(Number(Math.abs(draft[index]).toFixed(2)));
      });
      hint.textContent = !draft ? 'Выберите линию, чтобы настроить видимость её точек.' :
        visibleCount < 2 ? 'Для пересчёта оставьте хотя бы две точки с разной мощностью.' :
        'Перетащите границы полосы поперёк прямой. Для нового уравнения примените пересчёт.';
      plot.showBand(selection.prefix, draft, busy);
    }

    function loadVariant() {
      item = current.variants.find(entry => entry.rank === Number(variant.value));
      plot = drawPlot(stage, item, chooseLine, startDrag);
      setZoom(selection.zoom);
      draft = selection.prefix ? [...(bandFor(selection.prefix) || plot.defaultBand(selection.prefix))] : null;
      paint();
    }

    function loadPeriod() {
      current = data.periods.find(item => item.period === Number(period.value));
      variant.replaceChildren(...current.variants.map(item => new Option(item.label, item.rank)));
      variant.value = String(data.display.ranks[current.period] ?? current.selected_rank);
      if (!variant.value) variant.selectedIndex = 0;
      loadVariant();
      GtuChoiceField.enhanceSelect(period);
      GtuChoiceField.enhanceSelect(variant);
    }

    function startDrag(event, index) {
      if (busy || !draft || drag || event.button !== 0) return;
      event.preventDefault();
      plot.node.setPointerCapture(event.pointerId);
      drag = {pointer:event.pointerId, index, initial:[...draft], origin:plot.offset(event, selection.prefix)};
    }

    function setZoom(value) {
      selection.zoom = value;
      plot.node.style.width = `${100 * value}%`;
      plot.node.style.maxWidth = value > 1 ? 'none' : '';
      plot.node.style.minWidth = value < 1 ? '0' : '';
      fit.textContent = `${Math.round(100 * value)} %`;
    }

    stage.addEventListener('wheel', event => {
      if (drag || event.deltaY === 0) return;
      event.preventDefault();
      const bounds = plot.node.getBoundingClientRect();
      const ratioX = (event.clientX - bounds.left) / bounds.width;
      const ratioY = (event.clientY - bounds.top) / bounds.height;
      setZoom(clamp(selection.zoom * (event.deltaY < 0 ? 1.15 : 1 / 1.15), .6, 2.5));
      const scaled = plot.node.getBoundingClientRect();
      stage.scrollLeft += scaled.left + scaled.width * ratioX - event.clientX;
      host.scrollTop += scaled.top + scaled.height * ratioY - event.clientY;
    }, {passive:false});

    stage.addEventListener('pointermove', event => {
      if (drag?.pointer !== event.pointerId) return;
      const limits = plot.limits(selection.prefix);
      const offset = plot.offset(event, selection.prefix) - drag.origin;
      const {index, initial} = drag;
      draft[index] = clamp(initial[index] + offset, index === 0 ? limits[0] : 0,
        index === 0 ? 0 : limits[1]);
      paint();
    });
    stage.addEventListener('pointerup', event => {
      if (drag?.pointer !== event.pointerId) return;
      const {index, initial} = drag;
      drag = null;
      if (draft[index] !== initial[index]) commitBand();
    });
    const cancelDrag = () => {
      if (!drag) return;
      draft = drag.initial;
      drag = null;
      paint();
    };
    stage.addEventListener('pointercancel', cancelDrag);
    stage.addEventListener('lostpointercapture', cancelDrag);
    period.onchange = () => {
      cancelDrag();
      selection.period = Number(period.value);
      selection.prefix = null;
      loadPeriod();
    };
    variant.onchange = () => {
      cancelDrag();
      selection.prefix = null;
      data.display.ranks[current.period] = Number(variant.value);
      update();
      loadVariant();
    };
    loadPeriod();
    return {setBusy(value) {
      if (busy === value) return;
      busy = value;
      if (busy) cancelDrag();
      paint();
    }};
  }

  function drawPlot(stage, item, chooseLine, startDrag) {
    const {width, height, left, top, right, bottom} = dimensions;
    const xSpan = right - left, ySpan = bottom - top;
    const [xLow, xHigh, xStep] = item.x_axis, [yLow, yHigh, yStep] = item.y_axis;
    const yRange = yHigh - yLow, xRange = xHigh - xLow;
    const x = value => left + (value - xLow) * xSpan / xRange;
    const y = value => bottom - (value - yLow) * ySpan / yRange;
    const valueOnLine = (prefix, power) => item.series[prefix].slope * power + item.series[prefix].intercept;
    const node = svg('svg', {class:'gtu-rh-chart', viewBox:`0 0 ${width} ${height}`,
      role:'img', 'aria-label':`Расходная характеристика, вариант №${item.number}`});
    const defs = svg('defs');
    const clip = svg('clipPath', {id:'gtu-rh-plot-clip'});
    clip.append(svg('rect', {x:left, y:top, width:xSpan, height:ySpan}));
    defs.append(clip);
    for (const prefix of prefixes) {
      const arrow = svg('marker', {id:`gtu-rh-arrow-${prefix}`, viewBox:'0 0 10 10',
        refX:10, refY:5, markerWidth:8, markerHeight:8, orient:'auto'});
      arrow.append(svg('path', {d:'M 0 0 L 10 5 L 0 10 Z', fill:colors[prefix]}));
      defs.append(arrow);
    }
    node.append(defs, svg('rect', {x:0, y:0, width, height, fill:'#fff'}));

    function ticks(low, high, step, toPixel, horizontal) {
      for (let i = 0; i <= Math.round((high - low) / step) * 5; i++) {
        const value = low + i * step / 5;
        const position = toPixel(value);
        const major = i % 5 === 0;
        const line = svg('line', {stroke:major ? '#c8cdd2' : '#eaedf0'});
        if (horizontal) placeLine(line, [left, position], [right, position]);
        else placeLine(line, [position, top], [position, bottom]);
        node.append(line);
        if (major) node.append(svg('text', horizontal ?
          {x:left - 9, y:position + 5, 'text-anchor':'end'} :
          {x:position, y:bottom + 23, 'text-anchor':'middle'}, tickFormat.format(value)));
      }
    }
    ticks(xLow, xHigh, xStep, x, false);
    ticks(yLow, yHigh, yStep, y, true);
    node.append(svg('rect', {x:left, y:top, width:xSpan, height:ySpan, fill:'none', stroke:'#626a73'}),
      svg('text', {x:(left + right) / 2, y:bottom + 49, 'text-anchor':'middle', class:'gtu-rh-axis'},
        'Приведённая мощность, МВт'),
      svg('text', {transform:`translate(28 ${(top + bottom) / 2}) rotate(-90)`,
        'text-anchor':'middle', class:'gtu-rh-axis'}, 'Приведённый расход газа, нм³/ч'));

    const clipped = svg('g', {'clip-path':'url(#gtu-rh-plot-clip)'});
    const fill = svg('polygon', {'fill-opacity':.13, 'pointer-events':'none'});
    clipped.append(fill);
    const dots = {};
    for (const prefix of prefixes) {
      dots[prefix] = item.series[prefix].points.map(([power, fuel, residual, date]) => {
        const point = svg('circle', {cx:x(power), cy:y(fuel), r:3.5, fill:colors[prefix], 'fill-opacity':.78});
        point.append(svg('title', {}, `${date} · ${tickFormat.format(power)} МВт · ${tickFormat.format(fuel)} нм³/ч`));
        clipped.append(point);
        return {point, residual};
      });
    }
    const lineEnds = (prefix, residual = 0) => item.segment.map(power => [x(power), y(valueOnLine(prefix, power) + residual)]);
    for (const prefix of prefixes) {
      const line = svg('line', {stroke:colors[prefix], 'stroke-width':2.2, 'pointer-events':'none'});
      const hit = svg('line', {stroke:'transparent', 'stroke-width':9, class:'gtu-rh-line-hit'});
      const ends = lineEnds(prefix);
      placeLine(line, ...ends);
      placeLine(hit, ...ends);
      hit.onclick = () => chooseLine(prefix);
      clipped.append(line, hit);
    }
    node.append(clipped);
    const equations = [];
    for (const prefix of ['end', 'start']) {
      const positions = item.arrows[prefix];
      if (!positions) continue;
      const [anchor, target] = positions.map(([power, fuel]) => [x(power), y(fuel)]);
      const group = svg('g', {'pointer-events':'none'});
      const arrow = svg('line', {stroke:colors[prefix], 'stroke-width':1.7,
        'marker-end':`url(#gtu-rh-arrow-${prefix})`});
      placeLine(arrow, anchor, target);
      const boxWidth = Math.min(420, 2 * Math.min(anchor[0] - left - 8, right - anchor[0] - 8));
      const boxHeight = 45;
      const labelX = anchor[0] - boxWidth / 2;
      const labelY = anchor[1] - (prefix === 'end' ? boxHeight : 0);
      const series = item.series[prefix];
      const equation = svg('text', {x:labelX + 9, y:labelY + 35}, series.equation);
      equations.push({equation, textWidth:boxWidth - 18});
      group.append(arrow, svg('rect', {x:labelX, y:labelY, width:boxWidth, height:boxHeight,
        rx:3, fill:'#fff', 'fill-opacity':.96, stroke:colors[prefix]}),
      svg('text', {x:labelX + 9, y:labelY + 17}, `${states[prefix]} · ${series.date}`),
      equation, svg('title', {}, series.window));
      node.append(group);
    }
    const guides = svg('g', {'clip-path':'url(#gtu-rh-plot-clip)'});
    const edges = [0, 1].map(index => {
      const guide = svg('line', {'stroke-width':1.6, 'stroke-dasharray':'7 4', 'pointer-events':'none'});
      const hit = svg('line', {stroke:'transparent', 'stroke-width':13, class:'gtu-rh-band-hit'});
      const handle = svg('circle', {r:6, fill:'#fff', 'stroke-width':2, class:'gtu-rh-band-hit',
        'data-rh-handle':index === 0 ? 'lower' : 'upper'});
      hit.onpointerdown = handle.onpointerdown = event => startDrag(event, index);
      guides.append(guide, hit, handle);
      return {guide, hit, handle};
    });
    node.append(guides);
    stage.replaceChildren(node);
    for (const {equation, textWidth} of equations) {
      if (equation.getComputedTextLength() > textWidth) {
        equation.setAttribute('textLength', textWidth);
        equation.setAttribute('lengthAdjust','spacingAndGlyphs');
      }
    }

    function limits(prefix) {
      const flow = item.segment.map(power => valueOnLine(prefix, power));
      return [Math.min(0, yLow - Math.max(...flow) + yRange * .015),
        Math.max(0, yHigh - Math.min(...flow) - yRange * .015)];
    }

    function placeHandle(handle, a, b, preferred) {
      const dy = b[1] - a[1];
      const cuts = dy ? [(top + 8 - a[1]) / dy, (bottom - 8 - a[1]) / dy].sort((p, q) => p - q) : [0, 1];
      const lo = Math.max(0, cuts[0]), hi = Math.min(1, cuts[1]);
      const t = lo <= hi ? clamp(preferred, lo, hi) : clamp((lo + hi) / 2, 0, 1);
      handle.setAttribute('cx', a[0] + (b[0] - a[0]) * t);
      handle.setAttribute('cy', clamp(a[1] + dy * t, top + 7, bottom - 7));
    }

    return {
      node, limits,
      defaultBand(prefix) {
        const residuals = dots[prefix].map(point => point.residual);
        const [low, high] = limits(prefix);
        return [clamp(Math.min(0, ...residuals) - yRange * .01, low, 0),
          clamp(Math.max(0, ...residuals) + yRange * .01, 0, high)];
      },
      offset(event, prefix) {
        const point = new DOMPoint(event.clientX, event.clientY).matrixTransform(node.getScreenCTM().inverse());
        return -point.y * yRange / ySpan - item.series[prefix].slope * point.x * xRange / xSpan;
      },
      showPoints(prefix, band) {
        let shown = 0;
        for (const {point, residual} of dots[prefix]) {
          const visible = !band || (band[0] <= residual && residual <= band[1]);
          point.style.display = visible ? '' : 'none';
          shown += Number(visible);
        }
        return [shown, dots[prefix].length];
      },
      showBand(prefix, band, busy) {
        fill.style.display = guides.style.display = band ? '' : 'none';
        if (!band) return;
        guides.style.pointerEvents = busy ? 'none' : '';
        const sides = band.map(value => lineEnds(prefix, value));
        fill.setAttribute('fill', colors[prefix]);
        fill.setAttribute('points', [...sides[0], sides[1][1], sides[1][0]].map(pair => pair.join(',')).join(' '));
        edges.forEach(({guide, hit, handle}, index) => {
          guide.setAttribute('stroke', colors[prefix]);
          handle.setAttribute('stroke', colors[prefix]);
          placeLine(guide, ...sides[index]);
          placeLine(hit, ...sides[index]);
          placeHandle(handle, ...sides[index], index === 0 ? .56 : .44);
        });
      },
    };
  }

  return {mount};
})();
