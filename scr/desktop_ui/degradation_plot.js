"use strict";

// Draw the chart in data coordinates. Only committed filters cross the WebChannel.
window.GtuDegradation = (() => {
  const DAY = 86400000;
  const HALF_HOUR = DAY / 48;
  const WIDTH = 1120, HEIGHT = 510;
  const X0 = 78, X1 = 1042, Y0 = 44, Y1 = 460;
  const formatter = new Intl.DateTimeFormat('ru-RU', {timeZone:'UTC'});
  const timeFormatter = new Intl.DateTimeFormat('ru-RU', {timeZone:'UTC', day:'2-digit', month:'2-digit', hour:'2-digit', minute:'2-digit'});
  const number = (value, digits=3) => value.toLocaleString('ru-RU', {maximumFractionDigits:digits});
  const fullView = () => ({time:[0,1], values:[0,1]});
  const clamp = (value, low, high) => Math.max(low, Math.min(high, value));
  const element = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  };
  const button = label => {
    const control = element('button', 'gtu-action', label);
    control.type = 'button';
    return control;
  };

  const viewRange = ([low, high], fraction) => fraction.map(value => low + value * (high - low));

  function windowAt(span, start) {
    const low = clamp(start, 0, 1 - span);
    return [low, low + span];
  }

  function tickStep(span, count) {
    const target = span / count;
    const base = 10 ** Math.floor(Math.log10(target));
    return ([1, 2, 5].find(unit => unit * base >= target) ?? 10) * base;
  }

  function axisTicks([low, high], step, visit) {
    const first = Math.ceil(low / step), count = Math.min(80, Math.floor(high / step) - first + 1);
    for (let i=0; i<count; i++) visit((first+i)*step, first+i);
  }

  function median(values) {
    const ordered = [...values].sort((a,b) => a-b);
    const mid = Math.floor(ordered.length / 2);
    return ordered.length % 2 ? ordered[mid] : (ordered[mid-1] + ordered[mid]) / 2;
  }

  function hampel(points, column) {
    const usable = points.filter(row => row[2] !== null && (row[1] & (1 << column)));
    const marked = new Set();
    let start = 0, end = 0;
    for (const row of usable) {
      const [time,,power] = row;
      while (usable[start][0] < time - DAY / 2) start++;
      while (end < usable.length && usable[end][0] <= time + DAY / 2) end++;
      const local = usable.slice(start, end).filter(other => Math.abs(other[2] - power) <= 10)
        .map(other => other[column + 2]);
      if (local.length < 9) continue;
      const center = median(local);
      const deviation = median(local.map(value => Math.abs(value - center)));
      if (deviation > 0 && Math.abs(row[column + 2] - center) > 5 * 1.4826 * deviation) marked.add(time);
    }
    return marked;
  }

  function trend(points, column) {
    const valid = points.filter(row => row[1] & (1 << column));
    if (valid.length < 2 || valid[0][0] === valid.at(-1)[0]) return null;
    const first = valid[0][0], last = valid.at(-1)[0];
    let sumX = 0, sumY = 0;
    for (const row of valid) { sumX += (row[0]-first)/DAY; sumY += row[column+2]; }
    const xCenter = sumX/valid.length, yCenter = sumY/valid.length;
    let covariance = 0, variance = 0;
    for (const row of valid) {
      const dx = (row[0]-first)/DAY-xCenter;
      covariance += dx*(row[column+2]-yCenter);
      variance += dx*dx;
    }
    const slope = covariance/variance;
    return [[first,yCenter-slope*xCenter], [last,yCenter+slope*((last-first)/DAY-xCenter)]];
  }

  function mount(host, plot, {send, revision, selection, busy}) {
    const {periods, metrics, vna_percent_max: vnaPercentMax} = plot;
    const rightIndex = metrics.findIndex(item => item.key === plot.right_metric);
    const controls = element('div', 'gtu-degradation-controls');
    const periodChoice = element('select', 'gtu-field gtu-degradation-period');
    const metricChoice = element('select', 'gtu-field gtu-degradation-metric');
    periodChoice.setAttribute('aria-label', 'Период фильтра');
    metricChoice.setAttribute('aria-label', 'Показатель фильтра');
    periods.forEach(item => {
      const count = plot.bands.filter(band => band.period === item.number).length + Number(item.vna_mode !== 'auto');
      periodChoice.add(new Option(`Период ${item.number}${count ? ` · ${count} ${count===1 ? 'фильтр' : 'фильтра'}` : ''}`, item.number));
    });
    metrics.forEach(item => metricChoice.add(new Option(item.label, item.key)));
    periodChoice.value = String(periods.some(item => item.number === selection.period) ? selection.period : periods[0].number);
    metricChoice.value = selection.metric || 'fuel_specific';
    const add = button('Добавить фильтр'), apply = button('Применить'), cancel = button('Отмена');
    const reset = button('Сбросить фильтр'), hints = button('Хампель');
    add.dataset.filterAction='add'; apply.dataset.filterAction='apply';
    cancel.dataset.filterAction='cancel'; reset.dataset.filterAction='reset'; hints.dataset.filterAction='hampel';
    hints.title = 'Подсветить возможные выбросы среди соседних замеров на близкой мощности. Для исключения примените границы.';
    const show = element('input'); show.type = 'checkbox';
    const showLabel = element('label', 'gtu-degradation-option', 'Все точки'); showLabel.prepend(show);
    const inputs = ['Нижняя граница', 'Верхняя граница'].map((label,index) => {
      const input = element('input', 'gtu-field'); input.type='number'; input.step='any';
      input.setAttribute('aria-label', label);
      const field = element('label', 'gtu-degradation-bound', index ? 'Верх' : 'Низ'); field.append(input);
      return {input, field};
    });
    const status = element('div', 'gtu-caption gtu-degradation-status');
    status.setAttribute('aria-live', 'polite');
    const canvas = element('canvas', 'gtu-degradation-chart');
    canvas.width = WIDTH * 2; canvas.height = HEIGHT * 2;
    canvas.setAttribute('aria-label', 'График деградации ГТУ с границами фильтра');
    canvas.title = 'Колесо — приблизить значения, Shift+колесо — даты. Потяните фон, чтобы сдвинуть увеличенный график.';
    const ctx = canvas.getContext('2d');
    ctx.scale(2,2);
    const legend = element('div', 'gtu-degradation-legend');
    for (const metric of metrics) {
      const item = element('span', '', metric.label);
      item.dataset.metric = metric.key;
      const swatch = element('i'); swatch.style.backgroundColor = metric.color; item.prepend(swatch);
      legend.append(item);
    }
    controls.append(periodChoice, metricChoice, add, ...inputs.map(field => field.field), apply, cancel, reset, hints, showLabel);
    const zoom = element('div', 'gtu-degradation-zoom');
    zoom.setAttribute('role', 'group'); zoom.setAttribute('aria-label', 'Масштаб графика');
    const zoomOut = button('−'), zoomIn = button('+'), fit = button('Вписать');
    zoomOut.setAttribute('aria-label', 'Уменьшить масштаб значений');
    zoomIn.setAttribute('aria-label', 'Увеличить масштаб значений');
    fit.title = 'Показать весь график для текущего режима просмотра';
    zoom.append(zoomOut, zoomIn, fit);
    const foot = element('div', 'gtu-degradation-foot');
    foot.append(status, zoom);
    const toolbar = element('div', 'gtu-degradation-toolbar');
    toolbar.append(controls, foot);
    host.append(toolbar, canvas, legend);

    const trends = new Map(periods.map(period => [period.number, metrics.map((_, index) => trend(period.points, index))]));
    const x = value => X0 + (value - time[0]) / (time[1] - time[0]) * (X1-X0);
    const period = () => periods.find(item => item.number === Number(periodChoice.value));
    const column = () => metrics.findIndex(item => item.key === metricChoice.value);
    const band = () => plot.bands.find(item => item.period === period().number && item.metric === metricChoice.value);
    const applied = () => {
      const manual = band(), item = period();
      if (manual) return [manual.lower, manual.upper];
      if (column()===3 && item.vna_mode!=='auto' && item.vna_bounds.every(Number.isFinite)) return item.vna_bounds;
      return null;
    };
    let draft = null, drag = null, proposed = null;
    let overview = fullView(), detail = fullView();
    const view = () => draft ? detail : overview;
    let domain, time, left, right;

    function updateAxes() {
      domain = {time:plot.time.slice(0,2), left:plot.left.slice(0,2), right:plot.right.slice(0,2),
                step:plot.left[2], rightStep:plot.right[2]};
      if (draft) {
        const item = period(), index = column();
        const timesPadding = Math.max(HALF_HOUR, (item.end - item.start) * .04);
        domain.time = [item.start - timesPadding, item.end + timesPadding];
        const values = index === 3 || !show.checked ? ruleValues() :
          item.points.map(row => row[index+2]).filter(value => value !== null);
        const low = values.reduce((min, value) => Math.min(min, value), Infinity);
        const high = values.reduce((max, value) => Math.max(max, value), -Infinity);
        const padding = Math.max(.01, (high - low) * .05, Math.max(Math.abs(low),Math.abs(high)) * 1e-12);
        domain.left = domain.right = index === 3 && plot.vna_unit !== '°' ? [Math.max(0, low - padding), Math.min(vnaPercentMax, high + padding)] :
          [low - padding, high + padding];
        return;
      }
      if (!show.checked) return;
      let rightLow = domain.right[0], rightHigh = domain.right[1];
      let [low, high] = domain.left;
      for (const item of periods) for (const row of item.points) {
        for (let index=0; index<metrics.length; index++) {
          const value = row[index+2];
          if (value === null) continue;
          if (index === rightIndex) {
            rightLow = Math.min(rightLow, value);
            rightHigh = Math.max(rightHigh, value);
          } else {
            low = Math.min(low, value);
            high = Math.max(high, value);
          }
        }
      }
      domain.step = Math.max(domain.step, Math.ceil((high-low)/(7*domain.step))*domain.step);
      domain.left = [Math.floor(low/domain.step)*domain.step, Math.ceil(high/domain.step)*domain.step];
      if (rightLow < domain.right[0] || rightHigh > domain.right[1]) {
        domain.rightStep = tickStep(rightHigh-rightLow, 7);
        domain.right = [Math.floor(rightLow/domain.rightStep)*domain.rightStep,
                        Math.ceil(rightHigh/domain.rightStep)*domain.rightStep];
      }
    }

    function y(value, index) {
      const [low, high] = index === rightIndex ? right : left;
      return Y1 - (value-low)/(high-low)*(Y1-Y0);
    }

    function line(x1,y1,x2,y2,color,width=1) {
      ctx.strokeStyle=color; ctx.lineWidth=width; ctx.beginPath();
      ctx.moveTo(x1,y1); ctx.lineTo(x2,y2); ctx.stroke();
    }

    function axes() {
      ctx.fillStyle='#fff'; ctx.fillRect(0,0,WIDTH,HEIGHT);
      ctx.font='15px "Times New Roman", serif'; ctx.fillStyle='#111'; ctx.textAlign='center';
      const timeSpan = time[1] - time[0];
      const overviewDates = !draft && view().time[0] === 0 && view().time[1] === 1;
      const dateStep = overviewDates ? plot.time[2] : timeSpan >= 5 * DAY ? tickStep(timeSpan / DAY, 7) * DAY :
        DAY / 24 * ([.5,1,2,4,6,12,24].find(hours => hours * DAY / 24 >= timeSpan / 7) ?? 24);
      const dateMinor = dateStep >= DAY ? 5 : 1;
      const origin = overviewDates ? domain.time[0] : Math.floor(time[0] / dateStep) * dateStep;
      const tickSpacing = dateStep / dateMinor;
      for (let i = Math.ceil((time[0] - origin) / tickSpacing); origin + i*tickSpacing <= time[1]; i++) {
        const t = origin + i*tickSpacing, major = i % dateMinor === 0;
        line(x(t),Y0,x(t),Y1,major?'#aaa':'#dedede');
        if (major) ctx.fillText((dateStep < DAY ? timeFormatter : formatter).format(t),x(t),Y1+19);
      }
      ctx.textAlign='right';
      const overviewValues = !draft && view().values[0] === 0 && view().values[1] === 1;
      const step = overviewValues ? domain.step : tickStep(left[1]-left[0], 7);
      const digits = Math.max(3, Math.min(8, -Math.floor(Math.log10(step))));
      axisTicks(left, step/5, (value,i) => {
        const axisY=y(value,0);
        line(X0,axisY,X1,axisY,i%5===0?'#aaa':'#dedede');
        if (i%5===0) ctx.fillText(number(value,digits),X0-8,axisY+5);
      });
      if (!draft) {
        ctx.textAlign='left';
        const rightStep = overviewValues ? domain.rightStep : tickStep(right[1]-right[0], 7);
        axisTicks(right, rightStep, value => ctx.fillText(number(value),X1+7,y(value,rightIndex)+5));
      }
      ctx.textAlign='center';
      ctx.fillText('Дата',(X0+X1)/2,HEIGHT-8);
      ctx.save(); ctx.translate(21,(Y0+Y1)/2); ctx.rotate(-Math.PI/2);
      ctx.fillText(draft ? metrics[column()].label : plot.axis_titles[0],0,0); ctx.restore();
      if (!draft) {
        ctx.save(); ctx.translate(WIDTH-15,(Y0+Y1)/2); ctx.rotate(-Math.PI/2);
        ctx.fillText(plot.axis_titles[1],0,0); ctx.restore();
      }
      ctx.strokeStyle='#777'; ctx.strokeRect(X0,Y0,X1-X0,Y1-Y0);
    }

    function dot(date, value, index, color, radius=1.6) {
      const [low, high] = index === rightIndex ? right : left;
      if (date < time[0] || date > time[1] || value < low || value > high) return;
      ctx.fillStyle=color; ctx.beginPath(); ctx.arc(x(date),y(value,index),radius,0,Math.PI*2); ctx.fill();
    }

    function points(item) {
      const index = column();
      for (let i=0; i<metrics.length; i++) {
        if (draft && i !== index) continue;
        const color = metrics[i].color;
        if (draft && i===3) {
          for (const [time,value] of item.vna_points) dot(time,value,i,inside(value) ? color : '#9aa0a8');
        } else {
          for (const row of item.points) {
            const value = row[i+2];
            if (value === null) continue;
            const usable = Boolean(row[1] & (1 << i));
            const inEdit = draft && (i!==1 || value<plot.fuel_max);
            if (inEdit) dot(row[0],value,i,inside(value) ? color : '#9aa0a8');
            else if (usable || show.checked) dot(row[0],value,i,usable ? color : '#9aa0a8');
            if (item===period() && index===i && proposed?.has(row[0])) dot(row[0],value,i,'#a66300',3);
          }
        }
        const fit = draft ? null : trends.get(item.number)[i];
        if (fit) line(x(fit[0][0]),y(fit[0][1],i),x(fit[1][0]),y(fit[1][1],i),color,1.7);
      }
    }

    function inside(value) { return value>=draft[0] && value<=draft[1]; }
    function label(text, atX, atY) {
      ctx.textAlign='center';
      const width = ctx.measureText(text).width + 12;
      atX = Math.max(X0+width/2,Math.min(X1-width/2,atX));
      ctx.fillStyle='#fff'; ctx.fillRect(atX-width/2,atY-14,width,20);
      ctx.strokeStyle='#777'; ctx.strokeRect(atX-width/2,atY-14,width,20);
      ctx.fillStyle='#171717'; ctx.fillText(text,atX,atY);
    }

    function filterGeometry() {
      const current = draft || applied();
      if (!current || !current.every(Number.isFinite)) return null;
      const item = period(), middle = (x(item.start)+x(item.end))/2;
      const halfWidth = Math.max(10,(x(item.end)-x(item.start))/2);
      const from = Math.max(X0,middle-halfWidth), to = Math.min(X1,middle+halfWidth);
      if (from >= to) return null;
      const positions = current.map(value => y(value,column()));
      return {from, to, pos:positions.map(pixel=>clamp(pixel,Y0,Y1)), values:current,
              edges:positions.map(pixel=>pixel<Y0 ? ' ↑' : pixel>Y1 ? ' ↓' : '')};
    }

    function draw() {
      time = viewRange(domain.time, view().time);
      left = viewRange(domain.left, view().values);
      right = viewRange(domain.right, view().values);
      axes();
      ctx.save(); ctx.beginPath(); ctx.rect(X0,Y0,X1-X0,Y1-Y0); ctx.clip();
      const geometry = filterGeometry();
      if (geometry) {
        ctx.fillStyle='rgba(192,0,0,0.07)';
        ctx.fillRect(geometry.from,geometry.pos[1],geometry.to-geometry.from,geometry.pos[0]-geometry.pos[1]);
      }
      const shown = draft ? [period()] : periods;
      shown.filter(item=>item.end>=time[0] && item.start<=time[1]).forEach(points);
      if (geometry) {
        ctx.setLineDash([6,4]);
        geometry.pos.forEach(axisY => line(geometry.from,axisY,geometry.to,axisY,'#B42318',2));
        ctx.setLineDash([]);
      }
      ctx.restore();
      ctx.font='bold 14px "Times New Roman", serif';
      const placed=[];
      if (!draft) shown.forEach(item => {
        if (item.end<time[0] || item.start>time[1]) return;
        const labelX=clamp((x(item.start)+x(item.end))/2,X0+40,X1-40);
        item.labels.forEach((text,i) => {
          const level=item.levels[i];
          const [low,high]=i===rightIndex ? right : left;
          if (level!==null && (level<low || level>high)) return;
          const preferred=level===null ? Y0+22+i*24 : y(level,i)-23;
          const base=Math.max(Y0+18,Math.min(Y1-10,preferred<Y0+18 ? preferred+48 : preferred));
          const width=ctx.measureText(text).width+12;
          const center=Math.max(X0+width/2,Math.min(X1-width/2,labelX));
          const offsets=[0,-24,24,-48,48,-72,72,-96,96];
          const position=offsets.map(offset=>base+offset).find(atY=>atY>=Y0+16 && atY<=Y1-8 &&
            placed.every(entry=>Math.abs(center-entry.x)>(width+entry.width)/2+3 || Math.abs(atY-entry.y)>=22)) ?? base;
          placed.push({x:center,y:position,width}); label(text,center,position);
        });
        ctx.fillStyle='#222'; ctx.textAlign='center'; ctx.fillText(`Период ${item.number}`,labelX,Y0-12);
      });
      if (geometry) geometry.pos.forEach((axisY,index) => {
        const together = Math.abs(geometry.pos[0]-geometry.pos[1]) < 22;
        const middle = (geometry.from+geometry.to)/2;
        const offset = Math.max(72,(geometry.to-geometry.from)/4);
        const labelX = together ? middle+(index ? offset : -offset) : geometry.to;
        label(`${index ? 'Верх' : 'Низ'} ${number(geometry.values[index],6)}${geometry.edges[index]}`,
              labelX,clamp(axisY-4,Y0+16,Y1-8));
      });
    }

    function ruleValues() {
      const index=column();
      if(index===3) return period().vna_points.map(row => row[1]);
      return period().points.map(row => row[index+2]).filter(value => value!==null && (index!==1 || value<plot.fuel_max));
    }

    function validDraft() {
      return draft?.every(Number.isFinite) && (column()===3 ?
        draft[0]<draft[1] && (plot.vna_unit==='°' || (draft[0]>=0 && draft[1]<=vnaPercentMax)) : draft[0]<=draft[1]);
    }

    const span = range => range[1] - range[0];
    const magnified = () => span(view().time) < 1 || span(view().values) < 1;
    const minSpan = axis => axis === 'time' ? Math.max(.005, HALF_HOUR/span(domain.time)) : .005;

    function scale(axis, factor, anchor) {
      const current = view()[axis], width = span(current);
      const next = clamp(width*factor, minSpan(axis), 1);
      if (Math.abs(next-width) < 1e-9) return false;
      view()[axis] = windowAt(next, current[0] + (width-next)*anchor);
      refresh();
      return true;
    }

    function refresh(syncInputs=false) {
      const current = band(), editing = Boolean(draft), vna = column()===3;
      const values = ruleValues();
      add.textContent = current || (vna && period().vna_mode !== 'auto') ? 'Изменить фильтр' : 'Добавить фильтр';
      add.hidden=editing; apply.hidden=cancel.hidden=!editing;
      reset.hidden=editing || !(current || (vna && period().vna_mode !== 'auto'));
      add.disabled=busy || !values.length; apply.disabled=busy || !validDraft();
      periodChoice.disabled=metricChoice.disabled=reset.disabled=cancel.disabled=busy;
      hints.disabled=vna || !values.length;
      hints.setAttribute('aria-pressed',String(Boolean(proposed)));
      zoomIn.disabled=span(view().values)<=minSpan('values')+1e-9;
      zoomOut.disabled=span(view().values)>=1;
      fit.disabled=!magnified();
      for (const item of legend.children) item.hidden=editing && item.dataset.metric!==metricChoice.value;
      canvas.setAttribute('aria-label', editing ? `${metrics[column()].label} · Период ${period().number} · границы фильтра` :
        'График деградации ГТУ с границами фильтра');
      inputs.forEach(({input,field},index) => {
        field.hidden=!editing; input.disabled=busy;
        if (editing && syncInputs) input.value=draft[index];
      });
      const accepted = editing ? values.filter(inside).length : null;
      const rejected = period().points.filter(row => row[column()+2]!==null && !(row[1] & (1<<column()))).length;
      status.textContent = editing ? (validDraft() ?
        `В пределах границ ${accepted} из ${values.length}. ${accepted<2 ? 'Недостаточно точек для регрессии.' : ''}` :
        'Проверьте значения нижней и верхней границ.') :
        `Исключено в показанном режиме ${rejected}${current ? ` · ручных исключений в периоде ${current.count}` : ''}.`;
      if (proposed) status.textContent += ` Хампель отметил ${proposed.size} возможных выбросов. Для исключения примените границы.`;
      draw();
    }

    function commit(resetFilter) {
      if (busy || (!resetFilter && !validDraft())) return;
      busy=true; refresh();
      send('degradationFilter',{revision, period:period().number, metric:metricChoice.value,
                               reset:resetFilter, lower:draft?.[0], upper:draft?.[1]});
    }

    add.onclick=() => {
      const current = band(), values=ruleValues();
      draft = current ? [current.lower,current.upper] : (column()===3 && period().vna_bounds[0]!==null ?
        [...period().vna_bounds] : [values.reduce((low,value)=>Math.min(low,value),Infinity),
                                     values.reduce((high,value)=>Math.max(high,value),-Infinity)]);
      if(column()===3 && draft[0]===draft[1]) draft=plot.vna_unit==='°' ? [draft[0]-.1,draft[1]+.1] : [0,vnaPercentMax];
      detail=fullView();
      updateAxes(); refresh(true);
    };
    apply.onclick=() => commit(false);
    reset.onclick=() => commit(true);
    cancel.onclick=() => { draft=null; updateAxes(); refresh(); };
    hints.onclick=() => { proposed=proposed ? null : hampel(period().points,column()); refresh(); };
    show.onchange=() => { view().values=[0,1]; updateAxes(); refresh(); };
    periodChoice.onchange=metricChoice.onchange=() => {
      selection.period=period().number; selection.metric=metricChoice.value;
      draft=null; proposed=null; updateAxes(); refresh();
    };
    inputs.forEach(({input},index) => {
      input.oninput=() => { draft[index]=input.valueAsNumber; refresh(); };
    });

    function pointer(event) {
      const rect=canvas.getBoundingClientRect();
      return [(event.clientX-rect.left)/rect.width*WIDTH,(event.clientY-rect.top)/rect.height*HEIGHT];
    }
    const inPlot = (px,py) => px>=X0 && px<=X1 && py>=Y0 && py<=Y1;

    zoomIn.onclick=() => scale('values', 1/1.35, .5);
    zoomOut.onclick=() => scale('values', 1.35, .5);
    fit.onclick=() => { Object.assign(view(), fullView()); refresh(); };
    canvas.addEventListener('wheel', event => {
      const [px,py]=pointer(event);
      if (drag || !inPlot(px,py) || event.deltaY===0) return;
      const axis=event.shiftKey ? 'time' : 'values';
      const anchor=event.shiftKey ? (px-X0)/(X1-X0) : (Y1-py)/(Y1-Y0);
      if (scale(axis, event.deltaY<0 ? 1/1.35 : 1.35, anchor)) event.preventDefault();
    }, {passive:false});

    function handleAt(px,py) {
      const geometry=filterGeometry();
      if (!draft || !geometry || px<geometry.from-8 || px>geometry.to+8) return -1;
      const distances=geometry.pos.map(axisY=>Math.abs(py-axisY));
      if (Math.min(...distances)>10) return -1;
      if (Math.abs(distances[0]-distances[1])<=2) return px<(geometry.from+geometry.to)/2 ? 0 : 1;
      return distances[0]<distances[1] ? 0 : 1;
    }
    canvas.onpointerdown=event => {
      const [px,py]=pointer(event);
      if (event.button!==0 || !inPlot(px,py)) return;
      const bound=busy || !validDraft() ? -1 : handleAt(px,py);
      if (bound<0 && !magnified()) return;
      drag={id:event.pointerId,bound,px,py,frame:{...view()}};
      canvas.setPointerCapture(event.pointerId);
      event.preventDefault();
    };
    canvas.onpointermove=event => {
      const [px,py]=pointer(event);
      canvas.style.cursor=(!busy && handleAt(px,py)>=0) || drag?.bound>=0 ? 'ns-resize' :
        drag ? 'grabbing' : magnified() && inPlot(px,py) ? 'grab' : '';
      if (drag?.id!==event.pointerId) return;
      if (drag.bound<0) {
        const frame=drag.frame, width=span(frame.time), height=span(frame.values);
        view().time=windowAt(width,frame.time[0]-(px-drag.px)*width/(X1-X0));
        view().values=windowAt(height,frame.values[0]+(py-drag.py)*height/(Y1-Y0));
        refresh();
        return;
      }
      if (busy) return;
      const [low,high]=column()===rightIndex ? right : left;
      const value=low+clamp((Y1-py)/(Y1-Y0),0,1)*(high-low);
      const digits=Math.max(3,Math.min(8,Math.ceil(-Math.log10((high-low)/(Y1-Y0)))));
      const rounded=Number(value.toFixed(digits));
      const gap=column()===3 ? 10**-digits : 0;
      const other=draft[1-drag.bound];
      draft[drag.bound]=drag.bound===0 ? Math.min(other-gap,rounded) : Math.max(other+gap,rounded);
      refresh(true);
    };
    canvas.onlostpointercapture=canvas.onpointercancel=canvas.onpointerup=() => {drag=null;};
    updateAxes(); refresh();
    return {setBusy(value) { if(busy!==value) {busy=value; refresh();} }};
  }

  return {mount};
})();
