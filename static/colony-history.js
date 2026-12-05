const _colonyHistoryLabels = {
  extraction: 'Scheduled yield',
  program_average: 'Program average',
  production: 'Estimated output',
  capacity: 'Installed capacity',
};
const _colonyHistoryNumber = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 });
const _colonyHistoryCompact = new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 });
const _colonyHistoryDay = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
const _colonyHistoryHour = new Intl.DateTimeFormat(undefined, {
  month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZone: 'UTC',
});

function _colonyHistoryButton(characterId, planetId) {
  return `<button type="button" class="colony-history-trigger" aria-haspopup="dialog" data-history-character="${Number(characterId)}" data-history-planet="${Number(planetId)}">History</button>`;
}

function _renderColonyHistoryChart(el, series, payload) {
  const { step, end } = payload;
  const first = Math.min(...series.map(s => s.points[0][0]));
  const last = Math.floor((end - 1) / step) * step;
  const count = 1 + (last - first) / step;
  const max = Math.max(1, ...series.flatMap(s => s.points.map(([, value]) => value)));
  const left = 72, right = 632, width = 640;
  const x = at => count === 1 ? (left + right) / 2 : left + (at - first) / (last - first) * (right - left);
  const y = value => 155 - (value / max) * 136;
  const date = at => (step < 86400 ? _colonyHistoryHour : _colonyHistoryDay).format(at * 1000);

  const grid = [0, max / 2, max].map(value =>
    `<path class="colony-history-grid" d="M${left} ${y(value)}H${right}"/><text x="${left - 7}" y="${y(value) + 4}" text-anchor="end">${_colonyHistoryCompact.format(value)}</text>`).join('');
  const marks = series.map(s => {
    let path = '', prior = -Infinity;
    const dots = [];
    for (const [at, value] of s.points) {
      const px = x(at).toFixed(2), py = y(value).toFixed(2);
      path += `${at - prior === step ? 'L' : 'M'}${px} ${py}`;
      if (count < 70 || at - prior > step) dots.push(`<circle cx="${px}" cy="${py}" r="2.6"/>`);
      prior = at;
    }
    return `<g class="colony-history-series is-${s.kind}"><path d="${path}"/>${dots.join('')}</g>`;
  }).join('');
  const bucketName = step === 1800 ? '30 minutes' : step === 21600 ? '6 hours' : 'day';
  el.innerHTML = `
    <div class="colony-history-legend">
      <span>Units per ${bucketName}</span>
      ${series.map(s => `<span class="colony-history-key is-${s.kind}">${_colonyHistoryLabels[s.kind]}</span>`).join('')}
    </div>
    <svg viewBox="0 0 ${width} 164" aria-hidden="true">${grid}${marks}<path class="colony-history-cursor" d=""/></svg>
    <div class="colony-history-dates"><span>${date(first)}</span>${first !== last ? `<span>${date(last)}</span>` : ''}</div>
    <div class="colony-history-inspect">
      <label>Inspect a period <input type="range" min="0" max="${count - 1}" step="1" value="${count - 1}" ${count === 1 ? 'disabled' : ''}></label>
      <output></output>
    </div>`;
  const values = series.map(s => new Map(s.points));
  const partialBuckets = series.map(s => new Set(s.partial || []));
  const select = el.querySelector('input');
  const svg = el.querySelector('svg');
  const cursor = svg.querySelector('.colony-history-cursor');
  const output = el.querySelector('output');
  function show(index) {
    const at = first + index * step;
    cursor.setAttribute('d', `M${x(at)} 10V155`);
    const labels = series.flatMap((s, i) => values[i].has(at)
      ? [`${_colonyHistoryLabels[s.kind]} ${_colonyHistoryNumber.format(values[i].get(at))}${partialBuckets[i].has(at) ? ' (partial data)' : ''}`] : []);
    const partial = at + step > end ? ' (in progress)' : '';
    output.textContent = `${date(at)}${partial} · ${labels.join(' · ') || 'No observation'}`;
    select.setAttribute('aria-valuetext', output.textContent);
  }
  select.addEventListener('input', () => show(Number(select.value)));
  svg.addEventListener('pointermove', event => {
    if (event.pointerType === 'touch' || count < 2) return;
    const bounds = svg.getBoundingClientRect();
    const plotX = (event.clientX - bounds.left) * width / bounds.width;
    const index = Math.max(0, Math.min(count - 1, Math.round((plotX - left) / (right - left) * (count - 1))));
    select.value = index;
    show(index);
  });
  const latest = Math.max(...series.map(s => s.points[s.points.length - 1][0]));
  select.value = (latest - first) / step;
  show(Number(select.value));
}

function _renderColonyHistorySection(container, payload, title, kinds, note) {
  const products = new Map();
  for (const series of payload.series) {
    if (!kinds.includes(series.kind) || !series.points.length) continue;
    if (!products.has(series.type_id)) products.set(series.type_id, []);
    products.get(series.type_id).push(series);
  }
  if (!products.size) return;
  const choices = [...products.values()].sort((a, b) => a[0].name.localeCompare(b[0].name));
  const section = document.createElement('section');
  section.className = 'colony-history-panel';
  section.innerHTML = `
    <div class="colony-history-panel-header">
      <h3>${title}</h3>
      ${choices.length === 1 ? `<span>${_esc(choices[0][0].name)}</span>`
        : `<select aria-label="${title} material">${choices.map((s, index) =>
          `<option value="${index}">${_esc(s[0].name)}</option>`).join('')}</select>`}
    </div>
    <div class="colony-history-plot"></div>
    <p>${note}</p>`;
  const plot = section.querySelector('.colony-history-plot');
  section.querySelector('select')?.addEventListener('change', event =>
    _renderColonyHistoryChart(plot, choices[Number(event.target.value)], payload));
  container.append(section);
  _renderColonyHistoryChart(plot, choices[0], payload);
}

(() => {
  const dialog = document.getElementById('colonyHistoryDialog');
  const title = document.getElementById('colonyHistoryTitle');
  const owner = document.getElementById('colonyHistoryOwner');
  const range = document.getElementById('colonyHistoryRange');
  const status = document.getElementById('colonyHistoryStatus');
  const charts = document.getElementById('colonyHistoryCharts');
  let colonyPath, controller;

  async function load(days) {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    for (const button of range.querySelectorAll('button')) {
      button.setAttribute('aria-pressed', Number(button.dataset.days) === days);
    }
    status.textContent = 'Loading history…';
    charts.replaceChildren();
    try {
      const payload = await api(`${colonyPath}?days=${days}`, { signal: request.signal });
      if (request.signal.aborted || !dialog.open) return;
      const { colony } = payload;
      const location = [colony.system, colony.planet_num != null ? `P${colony.planet_num}` : ''].filter(Boolean).join(' ');
      title.textContent = location || 'Colony history';
      owner.textContent = colony.character_name;
      status.textContent = payload.series.length ? '' : 'No history in this range. Rescan the colony after opening it in EVE to record an observation.';
      _renderColonyHistorySection(charts, payload, 'Extraction', ['extraction', 'program_average'],
        'Scheduled yield from observed extractor programs. Program averages use older records.');
      _renderColonyHistorySection(charts, payload, 'Production', ['production', 'capacity'],
        'Estimated from extractor cycles, routed supplies, and known stock. Gaps and partial periods indicate missing observations or uncertain refills. The model shares routed stock between factories.');
    } catch (error) {
      if (!request.signal.aborted && dialog.open) {
        status.textContent = error.status === 404 ? error.message : 'Could not load colony history. Select a range to try again.';
      }
    }
  }

  document.addEventListener('click', event => {
    const button = event.target.closest('[data-history-planet]');
    if (!button) return;
    colonyPath = `/api/characters/${button.dataset.historyCharacter}/planets/${button.dataset.historyPlanet}/history`;
    title.textContent = 'Colony history';
    owner.textContent = '';
    if (!dialog.open) dialog.showModal();
    load(365);
  });
  range.addEventListener('click', event => {
    const button = event.target.closest('[data-days]');
    if (button) load(Number(button.dataset.days));
  });
  dialog.addEventListener('keydown', event => {
    // Let the browser close this dialog without also dismissing the Settings modal beneath it.
    if (event.key === 'Escape') event.stopPropagation();
  });
  dialog.addEventListener('close', () => {
    if (!dialog.open) controller?.abort();
  });
})();
