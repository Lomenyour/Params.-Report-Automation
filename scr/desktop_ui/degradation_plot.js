"use strict";

// Draw the chart in data coordinates. Only committed filters cross the WebChannel.
window.GtuDegradation = (() => {
  const DAY = 86400000;
  const WIDTH = 1120, HEIGHT = 510;
  const X0 = 78, X1 = 1042, Y0 = 44, Y1 = 460;
  const formatter = new Intl.DateTimeFormat('ru-RU', {timeZone:'UTC'});
  const number = value => value.toLocaleString('ru-RU', {maximumFractionDigits:3});
  const element = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  };
  const button = label => element('button', 'gtu-action', label);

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
    const {periods, metrics} = plot;
    const controls = element('div', 'gtu-degradation-controls');
    const periodChoice = element('select', 'gtu-field gtu-degradation-period');
    const metricChoice = element('select', 'gtu-field gtu-degradation-metric');
    periodChoice.setAttribute('aria-label', 'Период фильтра');
    metricChoice.setAttribute('aria-label', 'Показатель фильтра');
    periods.forEach(item => {
      const count = plot.bands.filter(band => band.period === item.number).length + Number(item.vna_mode !== 'auto');
      periodChoice.add(new Option(`Период ${item.number}${count ? ` · фильтров ${count}` : ''}`, item.number));
    });
    metrics.forEach(item => metricChoice.add(new Option(item.label, item.key)));
    periodChoice.value = String(periods.some(item => item.number === selection.period) ? selection.period : periods[0].number);
    metricChoice.value = selection.metric || 'fuel_specific';
    const add = button('Добавить фильтр'), apply = button('Применить'), cancel = button('Отмена');
    const reset = button('Сбросить фильтр'), hints = button('Хампель');
    add.dataset.filterAction='add'; apply.dataset.filterAction='apply';
    cancel.dataset.filterAction='cancel'; reset.dataset.filterAction='reset'; hints.dataset.filterAction='hampel';
    hints.title = 'Отметить возможные выбросы в выбранном показателе';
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
    const ctx = canvas.getContext('2d');
    ctx.scale(2,2);
    const legend = element('div', 'gtu-degradation-legend');
    for (const metric of metrics) {
      const item = element('span', '', metric.label);
      const swatch = element('i'); swatch.style.backgroundColor = metric.color; item.prepend(swatch);
      legend.append(item);
    }
    controls.append(periodChoice, metricChoice, add, ...inputs.map(field => field.field), apply, cancel, reset, hints, showLabel);
    const toolbar = element('div', 'gtu-degradation-toolbar');
    toolbar.append(controls, status);
    host.append(toolbar, canvas, legend);

    const trends = new Map(periods.map(period => [period.number, metrics.map((_, index) => trend(period.points, index))]));
    const [minTime, maxTime, timeStep] = plot.time;
    const x = time => X0 + (time-minTime)/(maxTime-minTime)*(X1-X0);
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
    let left, right;

    function updateAxes() {
      left = [...plot.left];
      right = draft && column() === 3 ? [0,100] : [...plot.right];
      if (!show.checked) return;
      for (const item of periods) for (const row of item.points) {
        for (const value of row.slice(2,5)) if (value !== null) {
          left[0] = Math.min(left[0], value);
          left[1] = Math.max(left[1], value);
        }
      }
      left[2] = Math.max(left[2], Math.ceil((left[1]-left[0])/(7*left[2]))*left[2]);
      left[0] = Math.floor(left[0]/left[2])*left[2];
      left[1] = Math.ceil(left[1]/left[2])*left[2];
    }

    function y(value, index) {
      const [low, high] = index === 3 ? right : left;
      return Y1 - (value-low)/(high-low)*(Y1-Y0);
    }

    function line(x1,y1,x2,y2,color,width=1) {
      ctx.strokeStyle=color; ctx.lineWidth=width; ctx.beginPath();
      ctx.moveTo(x1,y1); ctx.lineTo(x2,y2); ctx.stroke();
    }

    function axes() {
      ctx.fillStyle='#fff'; ctx.fillRect(0,0,WIDTH,HEIGHT);
      ctx.font='15px "Times New Roman", serif'; ctx.fillStyle='#111'; ctx.textAlign='center';
      for (let t=minTime; t<=maxTime; t+=timeStep/5) {
        const major = Math.round((t-minTime)/(timeStep/5)) % 5 === 0;
        line(x(t),Y0,x(t),Y1,major?'#aaa':'#dedede');
        if (major) ctx.fillText(formatter.format(t),x(t),Y1+19);
      }
      ctx.textAlign='right';
      for (let i=0; left[0]+i*left[2]/5 <= left[1]+1e-8; i++) {
        const value = left[0]+i*left[2]/5, axisY=y(value,0);
        line(X0,axisY,X1,axisY,i%5===0?'#aaa':'#dedede');
        if (i%5===0) ctx.fillText(number(value),X0-8,axisY+5);
      }
      ctx.textAlign='left';
      const rightStep = right[0] >= 50 ? 5 : 10;
      for (let value=right[0]; value<=right[1]; value+=rightStep) ctx.fillText(number(value),X1+7,y(value,3)+5);
      ctx.textAlign='center';
      ctx.fillText('Дата',(X0+X1)/2,HEIGHT-8);
      ctx.save(); ctx.translate(21,(Y0+Y1)/2); ctx.rotate(-Math.PI/2);
      ctx.fillText('Nприв, МВт · bприв, нм³/МВт·ч · ηГТУ, %',0,0); ctx.restore();
      ctx.save(); ctx.translate(WIDTH-15,(Y0+Y1)/2); ctx.rotate(-Math.PI/2);
      ctx.fillText('Положение ВНА, %',0,0); ctx.restore();
      ctx.strokeStyle='#777'; ctx.strokeRect(X0,Y0,X1-X0,Y1-Y0);
    }

    function dot(time, value, index, color, radius=1.6) {
      ctx.fillStyle=color; ctx.beginPath(); ctx.arc(x(time),y(value,index),radius,0,Math.PI*2); ctx.fill();
    }

    function points(item) {
      const editing = draft && item === period(), index = column();
      for (let i=0; i<metrics.length; i++) {
        const color = metrics[i].color;
        if (editing && i===3 && index===3) {
          for (const [time,value] of item.vna_points) dot(time,value,i,inside(value) ? color : '#9aa0a8');
        } else {
          for (const row of item.points) {
            const value = row[i+2];
            if (value === null) continue;
            const usable = Boolean(row[1] & (1 << i));
            const inEdit = editing && index===i && (i!==1 || value<plot.fuel_max);
            if (inEdit) dot(row[0],value,i,inside(value) ? color : '#9aa0a8');
            else if (usable || show.checked) dot(row[0],value,i,usable ? color : '#9aa0a8');
            if (item===period() && index===i && proposed?.has(row[0])) dot(row[0],value,i,'#a66300',3);
          }
        }
        const fit = trends.get(item.number)[i];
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
      return {from:Math.max(X0,middle-halfWidth), to:Math.min(X1,middle+halfWidth),
              pos:current.map(value => Math.max(Y0,Math.min(Y1,y(value,column()))))};
    }

    function draw() {
      axes();
      ctx.save(); ctx.beginPath(); ctx.rect(X0,Y0,X1-X0,Y1-Y0); ctx.clip();
      const geometry = filterGeometry();
      if (geometry) {
        ctx.fillStyle='rgba(192,0,0,0.07)';
        ctx.fillRect(geometry.from,geometry.pos[1],geometry.to-geometry.from,geometry.pos[0]-geometry.pos[1]);
      }
      periods.forEach(points);
      if (geometry) {
        ctx.setLineDash([6,4]);
        geometry.pos.forEach(axisY => line(geometry.from,axisY,geometry.to,axisY,'#B42318',2));
        ctx.setLineDash([]);
      }
      ctx.restore();
      ctx.font='bold 14px "Times New Roman", serif';
      const placed=[];
      periods.forEach(item => {
        const labelX=(x(item.start)+x(item.end))/2;
        item.labels.forEach((text,i) => {
          const level=item.levels[i];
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
        const values = draft || applied();
        label(`${index ? 'Верх' : 'Низ'} ${number(values[index])}`,geometry.to,axisY);
      });
    }

    function ruleValues() {
      const index=column();
      if(index===3) return period().vna_points.map(row => row[1]);
      return period().points.map(row => row[index+2]).filter(value => value!==null && (index!==1 || value<plot.fuel_max));
    }

    function validDraft() {
      return draft?.every(Number.isFinite) && (column()===3 ?
        draft[0]>=0 && draft[1]<=100 && draft[0]<draft[1] : draft[0]<=draft[1]);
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
      if (proposed) status.textContent += ` Подсказки Хампеля ${proposed.size}.`;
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
      if(column()===3 && draft[0]===draft[1]) draft=[0,100];
      updateAxes(); refresh(true);
    };
    apply.onclick=() => commit(false);
    reset.onclick=() => commit(true);
    cancel.onclick=() => { draft=null; updateAxes(); refresh(); };
    hints.onclick=() => { proposed=proposed ? null : hampel(period().points,column()); refresh(); };
    show.onchange=() => { updateAxes(); refresh(); };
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
    function handleAt(px,py) {
      const geometry=filterGeometry();
      if (!draft || !geometry || px<geometry.from-8 || px>geometry.to+8) return -1;
      const distances=geometry.pos.map(axisY=>Math.abs(py-axisY));
      return Math.min(...distances)<=10 ? (distances[0]<distances[1] ? 0 : 1) : -1;
    }
    canvas.onpointerdown=event => {
      if (busy || !validDraft() || event.button!==0) return;
      const bound=handleAt(...pointer(event));
      if(bound<0) return;
      drag={id:event.pointerId,bound}; canvas.setPointerCapture(event.pointerId);
      event.preventDefault();
    };
    canvas.onpointermove=event => {
      const [px,py]=pointer(event);
      canvas.style.cursor=handleAt(px,py)>=0 ? 'ns-resize' : '';
      if (busy || drag?.id!==event.pointerId) return;
      const [low,high]=column()===3 ? right : left;
      const value=low+Math.max(0,Math.min(1,(Y1-py)/(Y1-Y0)))*(high-low);
      const rounded=Math.round(value*1000)/1000;
      const gap=column()===3 ? .001 : 0;
      const other=draft[1-drag.bound];
      draft[drag.bound]=drag.bound===0 ? Math.max(low,Math.min(other-gap,rounded)) :
        Math.min(high,Math.max(other+gap,rounded));
      refresh(true);
    };
    canvas.onlostpointercapture=canvas.onpointercancel=canvas.onpointerup=() => {drag=null;};
    updateAxes(); refresh();
    return {setBusy(value) { if(busy!==value) {busy=value; refresh();} }};
  }

  return {mount};
})();
