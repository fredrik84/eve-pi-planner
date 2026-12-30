// Planet DB tab — split out of planetary.js (2026-06-23) to keep feature files small.
// Constellation/region filter, planet list + chunked table, import modal.
// Loaded as a separate <script> after planetary.js; functions are global, resolve at call
// time. Shared state/util lives in planetary.js (loads first).

// Review results are account-wide, so boot and the global background refresh load them
// even when the Planet DB page is closed. Reading never acknowledges a result.
let _planetReviewsInFlight = null;
function renderPlanetSubmissionReviews(reviews) {
  const el = document.getElementById('planetSubmissionReviews');
  if (!el) return;
  const html = reviews.map(r => {
    const approved = r.status === 'approved';
    const count = `${r.planet_count} planet${r.planet_count === 1 ? '' : 's'}`;
    return `<div class="planet-review">
      <div class="planet-review-message"><b>Your Planet DB submission #${_esc(r.id)} was ${approved ? 'approved' : 'rejected'}.</b>
      <div>${_esc(count)} · Submitted ${_esc(r.created_at)} EVE time.</div>
      <div>${approved ? 'Thank you for contributing to the Planet DB.' : 'This submission was not added to the Planet DB.'}</div></div>
      <button type="button" class="header-login-btn" data-review-id="${_esc(r.id)}">Dismiss</button>
    </div>`;
  }).join('');
  if (el.innerHTML !== html) {
    el.innerHTML = html;
    el.querySelectorAll('[data-review-id]').forEach(btn => {
      btn.addEventListener('click', () => dismissPlanetSubmissionReview(btn.dataset.reviewId, btn));
    });
  }
  el.hidden = !reviews.length;
}

async function refreshPlanetSubmissionReviews() {
  if (!_loggedIn || !_featureActive('planet_submission_reviews')) {
    renderPlanetSubmissionReviews([]);
    return;
  }
  if (_planetReviewsInFlight) return _planetReviewsInFlight;
  _planetReviewsInFlight = (async () => {
    try {
      const data = await api('/api/planet-submissions/reviews');
      if (_loggedIn && _featureActive('planet_submission_reviews')) {
        renderPlanetSubmissionReviews(data.reviews || []);
      }
    } catch (e) { /* preserve unread results during a temporary connection failure */ }
  })();
  try {
    await _planetReviewsInFlight;
  } finally {
    _planetReviewsInFlight = null;
  }
}

async function dismissPlanetSubmissionReview(id, btn) {
  btn.disabled = true;
  try {
    await apiSend('POST', `/api/planet-submissions/${encodeURIComponent(id)}/acknowledge`);
    // A poll started before acknowledgment may still contain the dismissed result.
    // Let it finish before fetching the updated list (including any beyond the first 20).
    if (_planetReviewsInFlight) await _planetReviewsInFlight;
    await refreshPlanetSubmissionReviews();
  } catch (e) {
    toastError(e, 'Could not dismiss the review result');
  } finally {
    btn.disabled = false;
  }
}

// ── Constellation filter ──────────────────────────────────────────────────────

let _ppConstRegions = {};    // constellation -> region
let _ppConstByRegion = {};   // region -> [constellations]  (only regions in the Planet DB)
let _ppRegion = '';          // currently displayed region
let _ppSelected = new Set(); // selected constellation names (the filter)

async function loadConstellations() {
  try {
    const data = await api('/api/constellations');
    _ppConstRegions = data.regions || {};
    _ppConstByRegion = {};
    (data.constellations || []).forEach(c => {
      const r = _ppConstRegions[c] || 'Other';
      (_ppConstByRegion[r] ||= []).push(c);
    });
    Object.values(_ppConstByRegion).forEach(a => a.sort());
    try { _ppSelected = new Set(JSON.parse(localStorage.getItem('ppConstellations') || '[]')); }
    catch { _ppSelected = new Set(); }
    const regions = Object.keys(_ppConstByRegion).sort();
    const savedRegion = localStorage.getItem('ppRegion') || '';
    _ppRegion = regions.includes(savedRegion) ? savedRegion
      : (regions.find(r => _ppConstByRegion[r].some(c => _ppSelected.has(c))) || regions[0] || '');
    renderConstellations();
  } catch (e) { console.error('Failed to load constellations:', e); }
}

// Render the region dropdown + ONLY the chosen region's constellations (10-region
// Planet DBs are too heavy to render all at once).
function renderConstellations() {
  const card = document.getElementById('ppLocationCard');
  const list = document.getElementById('ppConstellationList');
  const filterEl = document.getElementById('ppRegionFilter');
  if (!card || !list) return;
  const regions = Object.keys(_ppConstByRegion).sort();
  if (!regions.length) { card.style.display = 'none'; return; }
  card.style.display = '';

  if (filterEl) {
    filterEl.innerHTML = `<span class="pp-region-label">Region</span>
      <select id="ppRegionSelect" class="pp-region-select">
        ${regions.map(r => `<option value="${_esc(r)}" ${r === _ppRegion ? 'selected' : ''}>${_esc(r)} (${_ppConstByRegion[r].length})</option>`).join('')}
      </select>`;
    filterEl.style.display = '';
    filterEl.querySelector('select').addEventListener('change', e => onRegionChange(e.target.value));
  }

  list.innerHTML = '';
  (_ppConstByRegion[_ppRegion] || []).forEach(c => {
    const label = document.createElement('label');
    label.className = 'pp-const-row';
    label.innerHTML = `<input type="checkbox" class="pp-const-cb" value="${_esc(c)}" ${_ppSelected.has(c) ? 'checked' : ''}> ${_esc(c)}`;
    label.querySelector('input').addEventListener('change', _onConstToggle);
    list.appendChild(label);
  });

  const body = document.getElementById('ppLocationBody');
  if (body && _ppSelected.size) {
    body.classList.remove('collapsed');
    body.style.maxHeight = 'none';
    const toggle = document.getElementById('ppLocationToggle');
    if (toggle) toggle.textContent = '▲';
  }
}

// Choosing a region filters to it: select all of that region's (owned) constellations.
function onRegionChange(region) {
  _ppRegion = region;
  _ppSelected = new Set(_ppConstByRegion[region] || []);
  _persistConstellations();
  renderConstellations();
}

function _onConstToggle(e) {
  if (e.target.checked) _ppSelected.add(e.target.value);
  else _ppSelected.delete(e.target.value);
  _persistConstellations();
}

function ppSelectAllConstellations(checked) {
  (_ppConstByRegion[_ppRegion] || []).forEach(c => {
    if (checked) _ppSelected.add(c); else _ppSelected.delete(c);
  });
  _persistConstellations();
  renderConstellations();
}

function _persistConstellations() {
  localStorage.setItem('ppConstellations', JSON.stringify([..._ppSelected]));
  localStorage.setItem('ppRegion', _ppRegion);
}

// Restore a selection (from a profile or share) and show the region it belongs to.
function _applyConstellationSelection(arr) {
  _ppSelected = new Set(arr || []);
  const owning = (arr || []).map(c => _ppConstRegions[c]).filter(Boolean);
  if (owning.length && _ppConstByRegion[owning[0]]) _ppRegion = owning[0];
  _persistConstellations();
  renderConstellations();
}

function ppToggleLocation() {
  const body   = document.getElementById('ppLocationBody');
  const toggle = document.getElementById('ppLocationToggle');
  if (!body) return;
  const collapsed = body.classList.toggle('collapsed');
  if (toggle) toggle.textContent = collapsed ? '▼' : '▲';
  if (!collapsed) body.style.maxHeight = body.scrollHeight + 'px';
  else body.style.maxHeight = '';
}

function getSelectedConstellations() {
  return [..._ppSelected];
}

// ── Planet list ───────────────────────────────────────────────────────────────

let _ppLoaded = false;

async function loadPlanets(force = false) {
  // Re-render instantly from cache on tab switches; only hit the network when
  // forced (after import/clear) or on the first load.
  if (!force && _ppLoaded) { filterPlanets(); return; }
  _ppLoaded = false;
  _ppRender = null;
  document.getElementById('planetCopyView').disabled = true;
  const container = document.getElementById('planetDbContent');
  container.innerHTML = '<div class="pp-loading"><span class="pp-spinner"></span>Loading planets…</div>';
  try {
    const data = await api('/api/planets');
    _ppPlanets = data.planets || [];
    if (data.planet_p0_map) {
      document.getElementById('ppImportOrderList').innerHTML = Object.entries(data.planet_p0_map)
        .map(([type, names]) => `<li><strong>${_esc(type)}</strong> ${names.map(_esc).join(' → ')}</li>`)
        .join('');
      document.getElementById('ppImportOrder').hidden = false;
    }
    _ppLoaded = true;
    filterPlanets();
  } catch (e) {
    console.error('Failed to load planets:', e);
    container.innerHTML = '<div class="pp-empty">Failed to load planets — check your connection and reopen this tab.</div>';
  }
}

// Debounce search input so we don't re-render the whole table on every keystroke.
let _ppFilterTimer = null;
function filterPlanetsDebounced() {
  document.getElementById('planetCopyView').disabled = true;
  clearTimeout(_ppFilterTimer);
  _ppFilterTimer = setTimeout(filterPlanets, 120);
}

// Filter the Planet DB table by system / planet type / constellation / region.
function filterPlanets() {
  if (!_ppLoaded) return;
  const q = (document.getElementById('planetSearch')?.value || '').trim().toLowerCase();
  // A list of full names must not pull in similarly named systems or constellations.
  const names = q.includes(',') && _featureActive('planet_db_copy')
    ? new Set(q.split(',').map(name => name.trim()).filter(Boolean)) : null;
  const terms = q.split(/\s+/).filter(Boolean);
  const filtered = !terms.length ? _ppPlanets : _ppPlanets.filter(p => {
    if (names) return names.has((p.constellation || '').toLowerCase());
    const region = _ppConstRegions[p.constellation] || '';
    const hay = `${p.system} ${p.planet_type} ${p.constellation} ${region} p${p.planet_num}`.toLowerCase();
    return terms.every(t => hay.includes(t));
  });
  renderPlanetTable(filtered);
  document.getElementById('planetCopyView').disabled = !filtered.length;
  const el = document.getElementById('planetSearchCount');
  if (el) el.textContent = !_ppPlanets.length ? ''
    : (filtered.length === _ppPlanets.length ? `${_ppPlanets.length} planets`
       : `${filtered.length} of ${_ppPlanets.length}`);
}

// Lazy render: large Planet DBs (thousands of rows) freeze the page if built in
// one pass, so we render in chunks and append more as the user scrolls.
const _PP_CHUNK = 200;
let _ppRender = null;  // Complete sorted rows and columns, plus the current render position.
let _ppSortColumn = '';
let _ppSortDescending = false;

function sortPlanetRows(planets, column, descending) {
  const resource = Object.hasOwn(P0_LABEL, column);
  const direction = descending ? -1 : 1;
  return [...planets].sort((a, b) => {
    if (resource) {
      const aDensity = a[column] || 0;
      const bDensity = b[column] || 0;
      // Cells without a submitted density go last in either direction.
      if (aDensity <= 0) return bDensity > 0 ? 1 : 0;
      if (bDensity <= 0) return -1;
      return direction * (aDensity - bDensity);
    }
    if (column === 'planet_num') return direction * (a.planet_num - b.planet_num);
    return direction * (a[column] || '').localeCompare(b[column] || '');
  });
}

function renderPlanetTable(planets) {
  const container = document.getElementById('planetDbContent');
  _ppRender = null;

  if (!planets.length) {
    container.innerHTML = _ppPlanets.length
      ? '<div class="pp-empty">No planets match your search.</div>'
      : '<div class="pp-empty">No planets in database. Use Import to load your remote-sensing data.</div>';
    return;
  }

  const cols = Object.keys(P0_LABEL).filter(col => planets.some(p => (p[col] || 0) > 0));
  const columns = [
    ['system', 'System'], ['planet_num', 'Planet'],
    ['planet_type', 'Type'], ['constellation', 'Constellation'],
    ...cols.map(col => [col, P0_LABEL[col]]),
  ];
  const head = columns.map(([col, label]) => {
    const resource = Object.hasOwn(P0_LABEL, col);
    const active = _ppSortColumn === col;
    const sort = _ppSortDescending ? 'descending' : 'ascending';
    const arrow = active ? (_ppSortDescending ? '▼' : '▲') : '↕';
    return `<th scope="col"${resource ? '' : ' class="left"'}${active ? ` aria-sort="${sort}"` : ''}>
      <button type="button" class="pp-planet-sort" data-sort-column="${col}"${resource ? ' title="Sort by submitted density"' : ''}>
        ${_esc(label)} <span aria-hidden="true">${arrow}</span>
      </button></th>`;
  }).join('');

  container.innerHTML =
    `<div class="pp-planet-table-wrap"><table class="pp-planet-table">` +
    `<thead><tr>${head}</tr></thead><tbody></tbody></table></div>` +
    `<div class="pp-db-toolbar"><span>${planets.length} planet${planets.length !== 1 ? 's' : ''}</span></div>`;

  const wrap = container.querySelector('.pp-planet-table-wrap');
  const tbody = container.querySelector('tbody');
  const rows = columns.some(([col]) => col === _ppSortColumn)
    ? sortPlanetRows(planets, _ppSortColumn, _ppSortDescending)
    : planets;
  // The pooled real-world measured-yield annotation (app/yield_stats.py) shown alongside each
  // planet's static submitted richness value. Permanent since the flag was retired.
  const showMeasured = true;
  _ppRender = { rows, cursor: 0, tbody, columns, cols, wrap, showMeasured };
  _ppRenderChunk();

  container.querySelectorAll('.pp-planet-sort').forEach(button => {
    button.addEventListener('click', () => {
      const col = button.dataset.sortColumn;
      _ppSortDescending = _ppSortColumn === col ? !_ppSortDescending : Object.hasOwn(P0_LABEL, col);
      _ppSortColumn = col;
      const scrollLeft = wrap.scrollLeft;
      renderPlanetTable(planets);
      _ppRender.wrap.scrollLeft = scrollLeft;
      _ppRender.wrap.querySelector(`[data-sort-column="${col}"]`).focus({ preventScroll: true });
    });
  });

  wrap.onscroll = () => {
    if (_ppRender?.wrap !== wrap) return;
    if (wrap.scrollTop + wrap.clientHeight >= wrap.scrollHeight - 300) _ppRenderChunk();
  };
}

function _ppRenderChunk() {
  const r = _ppRender;
  if (!r || r.cursor >= r.rows.length) return;
  const end = Math.min(r.cursor + _PP_CHUNK, r.rows.length);
  let html = '';
  for (let i = r.cursor; i < end; i++) {
    const p = r.rows[i];
    // Row-level "this planet has measured data somewhere" badge — separate from the per-cell
    // ⚡pct annotation below, so scanning the table doesn't require checking every column.
    const rowMeasured = r.showMeasured && p.measured;
    const rowBadge = rowMeasured
      ? `<span class="pp-row-measured" title="Measured yield data: ${
          Object.entries(p.measured).map(([col, m]) => `${_esc(P0_LABEL[col] || col)} (n=${m.n})`).join(', ')
        }">⚡</span>`
      : '';
    html += '<tr>' +
      `<td class="left">${_esc(p.system)}</td>` +
      `<td class="left">${_esc(String(p.planet_num))}${rowBadge}</td>` +
      `<td class="left planet-type ${PP_TYPE_CLASS[p.planet_type] || ''}">${_esc(p.planet_type)}</td>` +
      `<td class="left">${_esc(p.constellation)}</td>`;
    for (const col of r.cols) {
      const v = p[col] || 0;
      const m = r.showMeasured && p.measured && p.measured[col];
      if (v > 0) {
        html += m
          ? `<td class="p0-val" title="Measured avg from ${m.n} real colonies: ${m.pct}">${v} <span class="p0-measured">⚡${m.pct}</span></td>`
          : `<td class="p0-val">${v}</td>`;
      } else if (m) {
        html += `<td class="p0-val p0-measured-only" title="No submitted value — measured avg from ${m.n} real colonies">⚡${m.pct}</td>`;
      } else {
        html += '<td class="p0-zero">—</td>';
      }
    }
    html += '</tr>';
  }
  r.tbody.insertAdjacentHTML('beforeend', html);
  r.cursor = end;
  // Keep filling until the container is scrollable (so on-scroll loading can kick in).
  if (r.cursor < r.rows.length && r.wrap.scrollHeight <= r.wrap.clientHeight + 1) _ppRenderChunk();
}

// Shared submissions can contain free text. Keep each value in one spreadsheet
// cell and prevent formula evaluation when pasting.
function planetSheetCell(value) {
  const text = String(value ?? '').replace(/[\t\r\n]/g, ' ');
  return /^\s*[=+@-]/.test(text) ? "'" + text : text;
}

function copyPlanetView() {
  if (!_ppRender || document.getElementById('planetCopyView').disabled) return;
  // The DOM only contains the chunks the user has scrolled through.
  const { rows, columns, showMeasured } = _ppRender;
  const lines = [columns.map(([, label]) => label).join('\t')];
  for (const p of rows) {
    lines.push(columns.map(([col]) => {
      if (!Object.hasOwn(P0_LABEL, col)) return planetSheetCell(p[col]);
      const density = p[col] > 0 ? String(p[col]) : '';
      const measured = showMeasured && p.measured?.[col];
      return measured ? `${density} ⚡${measured.pct}`.trim() : density;
    }).join('\t'));
  }
  return copyPlanetText(lines.join('\n'), `Copied ${rows.length} planet${rows.length === 1 ? '' : 's'}`);
}

async function clearPlanets() {
  if (!await ppConfirm('Clear all planet data?')) return;
  try {
    await apiSend('DELETE', '/api/planets');
  } catch (e) { toastError(e, 'Could not clear the planet data'); return; }
  _ppPlanets = [];
  filterPlanets();
}

// ── Import modal ──────────────────────────────────────────────────────────────

function showPlanetImport() {
  document.getElementById('ppImportModal').style.display = 'flex';
  document.getElementById('ppImportText').value = '';
  document.getElementById('ppImportText').focus();
}

function copyPlanetImportHeader() {
  const header = document.getElementById('ppImportHeader').textContent.replaceAll(',', '\t');
  return copyPlanetText(header, 'Spreadsheet header copied');
}

async function copyPlanetText(text, message) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    if (!execCopy(text)) {
      toast('Could not copy. Check your browser’s clipboard permissions.', 'error');
      return;
    }
  }
  toast(message, 'success');
}

function closePlanetImport() {
  document.getElementById('ppImportModal').style.display = 'none';
}

async function submitPlanetImport() {
  const text = document.getElementById('ppImportText').value.trim();
  if (!text) return;
  const btn = document.getElementById('ppImportSubmitBtn');
  btn.disabled = true;
  btn.textContent = 'Importing…';
  try {
    const data = await apiSend('POST', '/api/planets/import', { text });
    const warn = (data.errors && data.errors.length) ? ' Warnings: ' + data.errors.join('; ') : '';
    const importBtn = document.getElementById('ppImportBtn');
    if (data.queued) {
      toast(`Added ${data.imported || 0} new planet${data.imported === 1 ? '' : 's'}. `
            + `${data.submitted} existing planet${data.submitted === 1 ? '' : 's'} with changed values sent for review. `
            + `${data.unchanged || 0} unchanged, ${data.skipped || 0} skipped.` + warn, 'success', 9000);
      importBtn.textContent = `✓ submitted`;
      closePlanetImport();
      if (data.imported) { await loadPlanets(true); loadConstellations(); }
    } else {
      toast(`Imported ${data.imported}, ${data.unchanged || 0} unchanged, skipped ${data.skipped}.${warn}`, warn ? 'info' : 'success', 9000);
      closePlanetImport();
      await loadPlanets(true);
      loadConstellations();
      importBtn.textContent = `✓ ${data.imported}`;
    }
    setTimeout(() => importBtn.textContent = 'Import', 2500);
  } catch (e) {
    toastError(e, 'Import failed');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Import';
  }
}

document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('ppImportModal').addEventListener('click', e => {
    if (e.target === document.getElementById('ppImportModal')) closePlanetImport();
  });

  // Wheel-scroll support for number inputs
  ['targetSystems', 'targetMaxJumps'].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('wheel', e => {
      e.preventDefault();
      const min = parseInt(el.min) || 1;
      const max = parseInt(el.max) || 9999;
      const cur = parseInt(el.value) || parseInt(el.defaultValue) || min;
      el.value = Math.min(max, Math.max(min, cur + (e.deltaY < 0 ? 1 : -1)));
    }, { passive: false });
  });
});

