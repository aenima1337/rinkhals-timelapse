'use strict';
const $ = id => document.getElementById(id);
const set = (id, value) => { if ($(id).textContent !== String(value)) $(id).textContent = value; };
const number = new Intl.NumberFormat();
const date = new Intl.DateTimeFormat(undefined, {dateStyle:'medium', timeStyle:'short'});
const title = value => String(value).replaceAll('_', ' ').replace(/^./, c => c.toUpperCase());
const seconds = value => value >= 60 ? `${Math.floor(value / 60)}m ${Math.round(value % 60)}s` : `${Number(value.toFixed(1))}s`;
const bytes = value => {
  if (value == null) return '—';
  const power = value >= 1024 ** 3 ? 3 : value >= 1024 ** 2 ? 2 : value >= 1024 ? 1 : 0;
  return `${Number((value / 1024 ** power).toFixed(power ? 1 : 0))} ${['B','KiB','MiB','GiB'][power]}`;
};
let view = '', page = 1, galleryVersion = 0, searchTimer, noticeTimer;
let galleryRevision;
let statusTimer, statusBusy = false, cameraTimer, cameraBusy = false, cameraObject, storageTimer;
let action, actionBusy = false;

function el(tag, text, className) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (className) element.className = className;
  return element;
}
function button(text, callback, className = '') {
  const item = el('button', text, `button ${className}`);
  item.type = 'button';
  item.addEventListener('click', callback);
  return item;
}
function notice(message, error = false) {
  const item = $('notice');
  item.textContent = message;
  item.dataset.error = error;
  item.hidden = false;
  clearTimeout(noticeTimer);
  if (!error) noticeTimer = setTimeout(() => { item.hidden = true; }, 5500);
}
async function api(url, data) {
  const response = await fetch(url, data === undefined ? {cache:'no-store'} : {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(result.error || `The service returned HTTP ${response.status}. Try refreshing this view.`);
  return result;
}
function tone(id, description, color = '') {
  const element = $(id);
  (element.querySelector('span') || element).textContent = description;
  element.dataset.tone = color;
}
function meter(id, value, max = 100) {
  const item = $(id);
  item.max = max > 0 ? max : 100;
  item.value = value || 0;
}
function updateStatus(data) {
  tone('connection', data.connected ? 'Moonraker connected' : 'Moonraker offline', data.connected ? 'good' : 'warning');
  $('connection').title = data.error || '';
  const revision = JSON.stringify(data.gallery);
  if (galleryRevision !== undefined && galleryRevision !== revision && view === 'gallery') loadGallery();
  galleryRevision = revision;
  if (view !== 'dashboard') return;
  const running = (data.totals.processing || 0) + (data.totals.cancelling || 0);
  const pending = data.totals.pending || 0;
  const active = data.jobs.find(job => ['processing','cancelling'].includes(job.state));
  tone('render-state', active ? title(active.state) : 'Idle', active ? 'active' : '');
  set('render-label', active ? `${active.label} · ${active.progress}%` : 'No video is encoding.');
  $('render-progress').hidden = !active;
  meter('render-progress', active?.progress);
  set('frames', number.format(data.frames));
  set('estimate', `${seconds(data.estimated_duration)} estimated clip`);
  set('duration', seconds(data.estimated_duration));
  set('queue-count', running + pending);
  set('queue-summary', running || pending ? `${running} processing · ${pending} pending` : 'No jobs running');
  set('filename', data.filename || 'No print detected');
  tone('print-state', data.connected ? title(data.state) : 'Offline', data.is_printing ? 'active' : '');
  set('print-percent', `${data.progress}%`);
  meter('print-progress', data.progress);
  set('mode', data.mode === 'time' ? 'Time-based' : 'Layer change');
  set('interval', data.interval ? `${data.interval}s` : '—');
  $('capture-error').hidden = !data.capture_error;
  set('capture-error', data.capture_error || '');
  const metrics = data.container;
  set('memory', bytes(metrics.memory));
  set('memory-limit', metrics.memory_limit ? `of ${bytes(metrics.memory_limit)} limit` : 'Container limit unavailable');
  set('cpu', metrics.cpu_percent == null ? '—' : `${metrics.cpu_percent}%`);
  set('pids', metrics.pids ?? '—');
  meter('cpu-progress', metrics.cpu_percent, (Number(metrics.limits.TIMELAPSE_CPUS) || 1) * 100);
  const ram = metrics.memory_limit && metrics.memory != null ? Math.round(metrics.memory / metrics.memory_limit * 100) : null;
  set('ram-pct', ram != null ? `${ram}%` : '—');
  meter('ram-progress', ram);
  updateJobs(data.jobs);
  const names = {capture_started:'Capture started', capture_finished:'Capture finished', render_queued:'Render queued',
    render_started:'FFmpeg started', render_completed:'Render completed', render_error:'Render failed',
    moonraker_disconnected:'Moonraker offline', moonraker_connected:'Moonraker connected', capture_error:'Capture failed'};
  if (data.logs[0]?.time !== $('activity').lastEntry) {
    $('activity').lastEntry = data.logs[0]?.time;
    $('activity').replaceChildren(...data.logs.map(log => el('li',
      [date.format(log.time * 1000), names[log.event] || title(log.event), log.filename || log.output, log.pid ? `PID ${log.pid}` : '', log.error].filter(Boolean).join(' · '))));
  }
}
function updateJobs(jobs) {
  const container = $('jobs');
  const existing = new Map(Array.from(container.children, row => [row.dataset.id, row]));
  if (!jobs.length) {
    if (!container.querySelector('.empty')) container.replaceChildren(el('p', 'No renders yet. Completed prints appear here automatically.', 'empty'));
    return;
  }
  container.querySelector('.empty')?.remove();
  jobs.forEach((job, index) => {
    let row = existing.get(job.id);
    if (!row) {
      row = el('div', null, 'job');
      row.dataset.id = job.id;
      const line = el('div', null, 'job-line');
      line.append(el('strong', job.label), el('span', null, 'pill'));
      const progress = el('progress');
      progress.max = 100;
      progress.setAttribute('aria-label', `Render progress for ${job.label}`);
      row.append(line, progress, el('small'), el('div', null, 'job-actions'));
    }
    const badge = row.querySelector('.pill');
    badge.textContent = title(job.state);
    badge.dataset.tone = {processing:'active', completed:'good', failed:'bad', cancelling:'warning'}[job.state] || '';
    const progress = row.querySelector('progress');
    progress.value = job.progress;
    progress.hidden = !['processing','cancelling'].includes(job.state);
    const retry = job.state === 'pending' && job.error;
    const detail = row.querySelector('small');
    detail.textContent = [job.state === 'processing' ? `${job.progress}% · PID ${job.pid ?? 'starting'}` : '',
      retry ? `Retry after ${date.format(job.ready * 1000)}` : '', job.error].filter(Boolean).join(' · ');
    detail.hidden = !detail.textContent;
    if (row.dataset.state !== job.state) {
      row.dataset.state = job.state;
      const actions = row.querySelector('.job-actions');
      actions.replaceChildren();
      if (['processing','pending'].includes(job.state)) actions.append(button('Cancel', () => confirmAction({
        title:'Cancel render?', text:'The captured frames will be kept.', label:'Cancel render',
        run:() => api(`/api/jobs/${job.id}/cancel`, {}), done:'Cancellation requested.',
      })));
      if (['failed','cancelled'].includes(job.state)) actions.append(button('Retry', async event => {
        event.currentTarget.disabled = true;
        try { await api(`/api/jobs/${job.id}/retry`, {}); notice('Render queued.'); refreshStatus(); }
        catch (error) { notice(error.message, true); }
        finally { const retryButton = row.querySelector('button'); if (retryButton) retryButton.disabled = false; }
      }));
      actions.hidden = !actions.children.length;
    }
    if (container.children[index] !== row) container.insertBefore(row, container.children[index] || null);
    existing.delete(job.id);
  });
  existing.forEach(row => row.remove());
}
async function refreshStatus() {
  clearTimeout(statusTimer);
  if (document.hidden || statusBusy) return;
  statusBusy = true;
  let delay = view === 'dashboard' ? 5000 : 15000;
  try {
    const data = await api('/status');
    updateStatus(data);
    if (view === 'dashboard' && (data.totals.processing || data.totals.cancelling || data.is_printing)) delay = 2000;
  } catch {
    tone('connection', 'Service unavailable', 'bad');
  } finally {
    statusBusy = false;
    statusTimer = setTimeout(refreshStatus, delay);
  }
}
async function refreshStorage() {
  clearTimeout(storageTimer);
  if (view !== 'dashboard' || document.hidden) return;
  try {
    const data = await api('/api/storage');
    set('disk-free', `${bytes(data.videos.free)} free`);
    set('disk-used', `${bytes(data.videos.used)} of ${bytes(data.videos.total)} used`);
    set('snapshot-free', bytes(data.snapshots.free));
  } catch {
    set('disk-used', 'Check video volume access');
  }
  storageTimer = setTimeout(refreshStorage, 30000);
}
async function refreshCamera() {
  clearTimeout(cameraTimer);
  if (view !== 'dashboard' || document.hidden || cameraBusy) return;
  cameraBusy = true;
  let delay = 5000;
  try {
    const response = await fetch('/api/camera', {cache:'no-store'});
    if (!response.ok) throw new Error('Camera offline');
    const blob = await response.blob();
    if (cameraObject) URL.revokeObjectURL(cameraObject);
    cameraObject = URL.createObjectURL(blob);
    $('camera').src = cameraObject;
    $('camera').hidden = false;
    $('camera-empty').hidden = true;
    tone('camera-label', 'Live snapshots', 'good');
  } catch {
    delay = 15000;
    if (!cameraObject) {
      try {
        const last = await fetch('/last_snap', {cache:'no-store'});
        if (last.ok) {
          cameraObject = URL.createObjectURL(await last.blob());
          $('camera').src = cameraObject;
          $('camera').hidden = false;
          $('camera-empty').hidden = true;
        }
      } catch { /* The camera placeholder remains visible. */ }
    }
    tone('camera-label', cameraObject ? 'Last available snapshot' : 'Camera offline', 'warning');
    set('camera-message', 'Camera unavailable');
  } finally {
    cameraBusy = false;
    cameraTimer = setTimeout(refreshCamera, delay);
  }
}

function confirmAction(options) {
  action = options;
  set('action-title', options.title);
  set('action-text', options.text || '');
  set('confirm', options.label || 'Confirm');
  $('action-input-label').hidden = options.name == null;
  $('action-input').value = options.name || '';
  $('source-label').hidden = !options.sources;
  if (options.sources) $('sources').replaceChildren(...options.sources.map(source => {
    const option = el('option', `${source.filename} · ${source.frames} frames`);
    option.value = source.id;
    return option;
  }));
  $('action-error').hidden = true;
  $('action-dialog').showModal();
  if (options.name != null) $('action-input').select();
}
$('action-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (actionBusy) return;
  actionBusy = true;
  $('confirm').disabled = true;
  $('action-error').hidden = true;
  try {
    const result = await action.run();
    $('action-dialog').close();
    notice(result.queued === false ? 'This capture already has a render job. Check the queue.' : action.done);
    if (view === 'gallery') loadGallery();
    refreshStatus();
  } catch (error) {
    set('action-error', error.message);
    $('action-error').hidden = false;
  } finally {
    actionBusy = false;
    $('confirm').disabled = false;
  }
});
$('action-dialog').addEventListener('cancel', event => { if (actionBusy) event.preventDefault(); });
document.querySelectorAll('[data-close]').forEach(item => item.addEventListener('click', () => {
  if (item.closest('dialog').id !== 'action-dialog' || !actionBusy) item.closest('dialog').close();
}));
$('manual').addEventListener('click', async () => {
  $('manual').disabled = true;
  try {
    const sources = await api('/api/sources');
    if (!sources.length) return notice('No saved captures with at least two frames are available.');
    confirmAction({title:'Render saved frames', sources, label:'Queue render', done:'Render queued.',
      run:() => api('/manual_render', {source:$('sources').value})});
  } catch (error) { notice(error.message, true); }
  finally { $('manual').disabled = false; }
});

const videoURL = name => `/video_file/${encodeURIComponent(name)}`;
function play(name) {
  set('player-title', name);
  $('player').src = videoURL(name);
  $('download').href = `${videoURL(name)}?download=1`;
  $('player-dialog').showModal();
}
$('player-dialog').addEventListener('close', () => {
  $('player').pause();
  $('player').removeAttribute('src');
  $('player').load();
});
function clipCard(clip) {
  const card = el('article', null, 'panel clip');
  const preview = el('button', null, 'clip-preview');
  preview.type = 'button';
  preview.setAttribute('aria-label', `Play ${clip.name}`);
  preview.addEventListener('click', () => play(clip.name));
  if (clip.thumb) {
    const image = el('img');
    image.alt = '';
    image.loading = 'lazy';
    image.src = `/thumb/${encodeURIComponent(clip.name)}.jpg?v=${clip.created}`;
    image.addEventListener('error', () => image.remove());
    preview.append(image);
  }
  const playIcon = el('span');
  playIcon.innerHTML = '<svg aria-hidden="true"><use href="#i-play"/></svg>';
  preview.append(playIcon);
  const info = el('div', null, 'clip-info');
  const base = `${bytes(clip.size)} · ${date.format(clip.created * 1000)}`;
  const meta = el('p', base);
  const actions = el('div', null, 'clip-actions');
  const download = el('a', 'Download', 'button');
  download.href = `${videoURL(clip.name)}?download=1`;
  const endpoint = `/api/videos/${encodeURIComponent(clip.name)}`;
  actions.append(download, button('Rename', () => confirmAction({title:'Rename timelapse', name:clip.name.replace(/\.mp4$/i, ''),
    label:'Save name', run:() => api(`${endpoint}/rename`, {name:$('action-input').value}), done:'Timelapse renamed.'})));
  if (clip.rerender) actions.append(button('Re-render', () => {
    const key = Array.from(crypto.getRandomValues(new Uint8Array(16)), x => x.toString(16).padStart(2, '0')).join('');
    confirmAction({title:'Re-render timelapse?', text:'A new video will use the retained frames and the current video settings.',
      label:'Queue render', run:() => api(`${endpoint}/rerender`, {key}), done:'Render queued.'});
  }));
  actions.append(button('Delete', () => confirmAction({title:'Delete timelapse?', text:`Permanently delete ${clip.name}?`,
    label:'Delete video', run:() => api(`${endpoint}/delete`, {}), done:'Timelapse deleted.'}), 'danger'));
  info.append(el('h2', clip.name), meta, actions);
  card.append(preview, info);
  return {card, meta, base, name:clip.name};
}
async function loadGallery() {
  const version = ++galleryVersion;
  try {
    const params = new URLSearchParams({page, q:$('search').value, filter:$('filter').value, sort:$('sort').value});
    const data = await api(`/api/videos?${params}`);
    if (version !== galleryVersion || view !== 'gallery') return;
    const pages = Math.ceil(data.total / 12) || 1;
    if (page > pages) { page = pages; return loadGallery(); }
    const cards = data.videos.map(clipCard);
    $('clips').replaceChildren(...cards.map(item => item.card));
    if (!cards.length) $('clips').append(el('p', 'No timelapses match this view.', 'empty'));
    $('pages').hidden = pages <= 1;
    set('page', `Page ${page} of ${pages}`);
    $('prev').disabled = page <= 1;
    $('next').disabled = page >= pages;
    for (const item of cards) {
      if (version !== galleryVersion || view !== 'gallery') break;
      try {
        const meta = await api(`/api/video_info/${encodeURIComponent(item.name)}`);
        item.meta.textContent = [meta.duration != null ? seconds(meta.duration) : '',
          meta.width && meta.height ? `${meta.width} × ${meta.height}` : '', item.base].filter(Boolean).join(' · ');
      } catch { item.meta.textContent = `${item.base} · Metadata unavailable`; }
    }
  } catch (error) { notice(error.message, true); }
}
$('search').addEventListener('input', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { page = 1; loadGallery(); }, 250);
});
for (const id of ['filter','sort']) $(id).addEventListener('change', () => { page = 1; loadGallery(); });
$('prev').addEventListener('click', () => { page--; loadGallery(); });
$('next').addEventListener('click', () => { page++; loadGallery(); });

function details(id, rows) {
  $(id).replaceChildren(...rows.map(([label, value]) => {
    const row = el('div');
    row.append(el('dt', label), el('dd', value));
    return row;
  }));
}
async function loadSettings() {
  try {
    const data = await api('/api/settings');
    for (const [key, value] of Object.entries(data.config)) {
      if ($('settings-form').elements.namedItem(key)) $('settings-form').elements.namedItem(key).value = value;
    }
    details('locations', Object.entries(data.locations).map(([key, value]) => [title(key), value]));
    const limit = (key, fallback) => data.limits[key] || fallback;
    details('limits', [
      ['TIMELAPSE_MEMORY · maximum RAM', limit('TIMELAPSE_MEMORY', '1g default')],
      ['TIMELAPSE_MEMORY_SWAP · combined RAM and swap', limit('TIMELAPSE_MEMORY_SWAP', '1536m default')],
      ['TIMELAPSE_CPUS · available CPU cores', limit('TIMELAPSE_CPUS', '1.5 default')],
      ['TIMELAPSE_PIDS · maximum processes and threads', limit('TIMELAPSE_PIDS', '128 default')],
    ]);
  } catch (error) { notice(error.message, true); }
}
const formData = () => Object.fromEntries(new FormData($('settings-form')));
$('settings-form').addEventListener('submit', async event => {
  event.preventDefault();
  event.submitter.disabled = true;
  try { await api('/save_config', formData()); notice('Settings saved.'); refreshStatus(); }
  catch (error) { notice(error.message, true); }
  finally { event.submitter.disabled = false; }
});
$('test').addEventListener('click', async () => {
  if (!$('settings-form').reportValidity()) return;
  $('test').disabled = true;
  $('test-result').hidden = false;
  set('test-result', 'Testing printer and camera…');
  try {
    const result = await api('/api/test_connection', formData());
    set('test-result', `${result.moonraker}\n${result.camera}`);
  } catch (error) { set('test-result', error.message); }
  finally { $('test').disabled = false; }
});
$('theme').addEventListener('click', () => {
  const theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  document.documentElement.dataset.theme = theme;
  try { localStorage.setItem('rinkhals-theme', theme); } catch { /* Theme still applies to this page. */ }
});
function navigate() {
  const route = location.hash.slice(1);
  view = ['gallery','settings'].includes(route) ? route : 'dashboard';
  set('title', title(view));
  document.querySelectorAll('.view').forEach(section => { section.hidden = section.id !== view; });
  document.querySelectorAll('[data-nav]').forEach(link => {
    if (link.dataset.nav === view) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
  if (view === 'gallery') loadGallery();
  if (view === 'settings') loadSettings();
  refreshStatus();
  refreshCamera();
  refreshStorage();
}
window.addEventListener('hashchange', navigate);
document.addEventListener('visibilitychange', () => {
  refreshStatus();
  refreshCamera();
  refreshStorage();
});
navigate();
