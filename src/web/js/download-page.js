/* ==========================================================================
   重复文件清理 · DuplicateCleaner —— 下载页（v0051，ES module）
   直链 / m3u8 提交、队列与任务行、暂停继续取消重试。
   只做 DOM 构造（不使用 innerHTML）；进度条宽度用 node.style 设置。
   ========================================================================== */

import { api, errorMessage } from './api.js';
import { els, state } from './state.js';
import { byId, clear, el, hide, setHidden, setBusy, setText, show,
  scrollToNode } from './dom.js';
import { fmtBytes, fmtDateTime, fmtElapsed, fmtInt } from './format.js';
import { closeModal, confirmDialog, openModal } from './modal.js';
import { toast } from './toast.js';

var POLL_MS = 2000;

var STATUS_TEXT = {
  queued: '排队中',
  running: '下载中',
  paused: '已暂停',
  done: '已完成',
  failed: '失败',
  cancelled: '已取消'
};

var STATUS_BADGE = {
  queued: 'badge-gray',
  running: 'badge-blue',
  paused: 'badge-amber',
  done: 'badge-green',
  failed: 'badge-red',
  cancelled: 'badge-gray'
};

function downloadState() {
  return state.download;
}

function progressBar(percent) {
  var fill = el('div', { className: 'progress-fill' });
  var track = el('div', {
    className: 'progress-bar',
    attrs: { role: 'progressbar', 'aria-valuemin': '0',
             'aria-valuemax': '100', 'aria-valuenow': String(percent || 0) }
  }, [fill]);
  fill.style.width = Math.max(0, Math.min(100, Number(percent) || 0)) + '%';
  return track;
}

function jobBadge(job) {
  var status = job.status || 'queued';
  return el('span', {
    className: 'badge ' + (STATUS_BADGE[status] || 'badge-gray'),
    text: STATUS_TEXT[status] || status
  });
}

function retryDelayText(seconds) {
  var sec = Math.max(0, Math.round(Number(seconds) || 0));
  if (sec < 60) { return sec + ' 秒'; }
  var minutes = Math.round(sec / 60);
  if (minutes < 60) { return minutes + ' 分钟'; }
  return (Math.round(sec / 360) / 10) + ' 小时';
}

/* v0067：自动重试等待中的任务——队列里不再只是"排队中"，而是"第 N/M 次，约 X 后"。 */
function retryStageText(job) {
  if (!job || job.status !== 'queued') { return ''; }
  var wait = Number(job.retry_in_sec) || 0;
  if (wait <= 0) { return ''; }
  var attempts = Number(job.attempts) || 0;
  var max = Number(job.retry_max) || 0;
  var who = max > 0 ? ('第 ' + attempts + '/' + max + ' 次') : ('第 ' + attempts + ' 次');
  return '等待重试（' + who + '，约 ' + retryDelayText(wait) + '后）';
}

function stageText(job) {
  var label = job.stage_label || '';
  var parts = [];
  var retry = retryStageText(job);
  if (retry) { parts.push(retry); }
  else if (label) { parts.push(label); }
  if (job.segments_total) {
    parts.push('分片 ' + (job.segments_done || 0) + '/' + job.segments_total);
  }
  if (job.status === 'running') {
    if (job.speed_bps) { parts.push(fmtBytes(job.speed_bps) + '/s'); }
    if (job.eta_seconds) { parts.push('剩余 ' + fmtElapsed(job.eta_seconds)); }
  }
  return parts.join(' · ');
}

function jobMeta(job) {
  var items = [];
  items.push('创建 ' + fmtDateTime(job.created_at));
  if (job.duration_sec) { items.push('耗时 ' + fmtElapsed(job.duration_sec)); }
  if (job.variant) { items.push('清晰度 ' + job.variant); }
  if (job.encryption && job.encryption !== '未加密') {
    items.push(job.encryption);
  }
  if (job.bytes_total) {
    items.push(fmtBytes(job.bytes_done) + ' / ' + fmtBytes(job.bytes_total));
  } else if (job.bytes_done) {
    items.push(fmtBytes(job.bytes_done));
  }
  // v0067：失败任务标出自动重试消耗（attempts 含首次执行）
  var attempts = Number(job.attempts) || 0;
  if (job.status === 'failed' && attempts > 1) {
    items.push('已自动重试 ' + (attempts - 1) + ' 次');
  }
  return items.join(' · ');
}

function actionButton(label, className, handler) {
  return el('button', {
    className: 'btn btn-sm ' + (className || 'btn-ghost'),
    attrs: { type: 'button' },
    text: label,
    on: { click: handler }
  });
}

/* v0069：组级串行开关——队列里给串行组的任务加「串行」徽标。
   组的视图可能挂在任务上（job.group），也可能在快照的 groups 里，两种都认。 */
function collectGroupViews(snapshot) {
  var groups = {};
  var raw = snapshot && snapshot.groups;
  if (Array.isArray(raw)) {
    raw.forEach(function (group) {
      if (group && group.group_id) { groups[group.group_id] = group; }
    });
  } else if (raw && typeof raw === 'object') {
    Object.keys(raw).forEach(function (key) { groups[key] = raw[key]; });
  }
  return groups;
}

function renderJobRow(job, group) {
  var serialBadge = group && group.serial
    ? el('span', { className: 'badge badge-purple', text: '串行',
                   attrs: { title: '本组一次只下载一个视频' } })
    : null;
  // v0075：来源标记——这个组是哪次采集的哪个分类导进来的
  var groupSource = group && group.source && typeof group.source === 'object'
    ? group.source : null;
  var sourceBadge = null;
  if (groupSource && (groupSource.category_name || groupSource.category_key)) {
    sourceBadge = el('span', {
      className: 'badge badge-blue download-row-source',
      text: '采集分类：' + (groupSource.category_name
                            || groupSource.category_key),
      attrs: { title: '来自采集任务 ' + (groupSource.crawl_job_id || '未知')
                      + '，可整组取消并删除已下载内容' }
    });
  }
  var info = el('div', { className: 'download-row-info' }, [
    el('div', { className: 'download-row-title' }, [
      jobBadge(job),
      el('span', { className: 'download-row-name', text: job.title || job.url || '未命名' }),
      sourceBadge,
      serialBadge
    ]),
    el('div', { className: 'muted download-row-stage', text: stageText(job) }),
    el('div', { className: 'muted download-row-meta', text: jobMeta(job) })
  ]);
  if (job.status === 'failed' && job.error_message) {
    info.appendChild(el('div', {
      className: 'field-error download-row-error',
      text: job.error_message
    }));
  }
  // v0067：等待自动重试时把上次失败原因留在行内，便于判断是不是同一个错
  if (job.status === 'queued' && Number(job.retry_in_sec) > 0 && job.error_message) {
    info.appendChild(el('div', {
      className: 'muted download-row-error',
      text: '上次失败：' + job.error_message
    }));
  }
  if (job.status === 'done' && job.output_path) {
    info.appendChild(el('div', {
      className: 'muted download-row-path',
      text: job.output_path
    }));
  }
  if (job.status === 'running' || job.status === 'queued') {
    info.appendChild(progressBar(job.progress || 0));
  }

  var actions = el('div', { className: 'download-row-actions' });
  if (job.status === 'queued') {
    actions.appendChild(actionButton('置顶', 'btn-link btn-sm', function () {
      return jobPriority(job.job_id);
    }));
  }
  if (job.status === 'running' || job.status === 'queued') {
    actions.appendChild(actionButton('暂停', 'btn-ghost', function () {
      return downloadAction(job.job_id, 'pause');
    }));
    actions.appendChild(actionButton('取消', 'btn-danger-ghost', function () {
      return downloadAction(job.job_id, 'cancel');
    }));
  } else if (job.status === 'paused') {
    actions.appendChild(actionButton('继续', 'btn-primary', function () {
      return downloadAction(job.job_id, 'resume');
    }));
    actions.appendChild(actionButton('取消', 'btn-danger-ghost', function () {
      return downloadAction(job.job_id, 'cancel');
    }));
  } else if (job.status === 'failed' || job.status === 'cancelled') {
    actions.appendChild(actionButton('重试', 'btn-primary', function () {
      return downloadAction(job.job_id, 'retry');
    }));
  }
  if (job.status === 'done' && job.output_name) {
    actions.appendChild(el('a', {
      className: 'btn btn-ghost btn-sm',
      attrs: { href: '/api/downloads/' + encodeURIComponent(job.job_id) + '/file',
               download: job.output_name },
      text: '下载文件'
    }));
  }
  if (job.status === 'done' || job.status === 'failed' || job.status === 'cancelled') {
    actions.appendChild(actionButton('删除', 'btn-link btn-sm', function () {
      return deleteJob(job.job_id);
    }));
  }
  if (job.group_id && job.status !== 'done' && job.status !== 'cancelled') {
    actions.appendChild(actionButton('整组取消', 'btn-link btn-sm', function () {
      return groupAction(job.group_id, 'cancel');
    }));
  }
  // v0075：这个下载组是「采集 → 按分类导入」来的，就标出分类并给一键清理
  var source = group && group.source && typeof group.source === 'object'
    ? group.source : null;
  if (source && (source.category_name || source.category_key)) {
    actions.appendChild(actionButton('删除本组内容', 'btn-link btn-sm',
      function () { confirmPurgeGroup(group); }));
  }
  return el('div', { className: 'download-row', dataset: { jobId: job.job_id } },
           [info, actions]);
}

function renderJobs(snapshot) {
  var list = els.downloadJobsList;
  if (!list) { return; }
  if (els.downloadExportLink) {
    // v0053：导出 CSV（与当前筛选一致；无筛选时导全部）
    els.downloadExportLink.setAttribute('href', '/api/downloads/export');
  }
  clear(list);
  var active = (snapshot && snapshot.active) || [];
  var queued = (snapshot && snapshot.queued) || [];
  var paused = (snapshot && snapshot.paused) || [];
  var recent = (snapshot && snapshot.recent) || [];
  var rows = active.concat(queued, paused, recent);
  var groupViews = collectGroupViews(snapshot);
  rows.forEach(function (job) {
    var group = (job.group && typeof job.group === 'object')
      ? job.group
      : (job.group_id ? groupViews[job.group_id] : null);
    list.appendChild(renderJobRow(job, group || null));
  });
  setHidden(els.downloadEmpty, rows.length > 0);
  setHidden(els.downloadRecentEmpty, true);

  var counts = (snapshot && snapshot.counts) || {};
  setText(els.downloadQueueHint,
    '进行中 ' + (counts.running || 0) +
    ' · 排队 ' + (counts.queued || 0) +
    ' · 暂停 ' + (counts.paused || 0) +
    ' · 已完成 ' + (counts.done || 0) +
    ' · 失败 ' + (counts.failed || 0));
  setText(els.downloadConcurrencyHint,
    '同时下载 ' + (snapshot && snapshot.concurrency ? snapshot.concurrency : '—') + ' 个');
  // v0068：有对应的已结束任务时才能「清空已完成 / 清空失败/取消」
  var doneCount = Number(counts.done) || 0;
  var failedCount = (Number(counts.failed) || 0) + (Number(counts.cancelled) || 0);
  setClearButton('downloadClearDoneBtn', doneCount,
    '删除 ' + doneCount + ' 个已完成任务的记录（不会删除已下载的文件）');
  setClearButton('downloadClearFailedBtn', failedCount,
    '删除 ' + failedCount + ' 个失败/已取消任务的记录（不会删除已下载的文件）');
  renderStorage(snapshot);
}

/* v0068：清空按钮的可用态 + 悬停说明（数量为 0 时禁用）。 */
function setClearButton(id, count, title) {
  var button = els[id];
  if (!button) { return; }
  button.disabled = count === 0;
  button.title = count > 0 ? title : '暂无可清空的任务';
}

function renderError(message) {
  if (!els.downloadListError) { return; }
  setText(els.downloadListError, message || '');
  setHidden(els.downloadListError, !message);
}

async function refreshDownloadQueue() {
  var ds = downloadState();
  if (!els.downloadJobsList || ds.loading) { return; }
  ds.loading = true;
  try {
    var snapshot = await api('/api/downloads/queue', { timeout: 15000 });
    ds.snapshot = snapshot;
    ds.loaded = true;
    renderError('');
    renderJobs(snapshot);
  } catch (err) {
    ds.lastError = errorMessage(err, '加载下载任务失败。');
    renderError(ds.lastError);
  } finally {
    ds.loading = false;
  }
}

function stopDownloadPolling() {
  var ds = downloadState();
  if (ds.timer) {
    clearInterval(ds.timer);
    ds.timer = null;
  }
}

function startDownloadPolling() {
  stopDownloadPolling();
  var ds = downloadState();
  ds.timer = setInterval(function () {
    if (state.view !== 'download') { stopDownloadPolling(); return; }
    refreshDownloadQueue();
  }, POLL_MS);
}

async function downloadAction(jobId, action) {
  try {
    await api('/api/downloads/' + encodeURIComponent(jobId) + '/' + action,
              { method: 'POST', timeout: 20000 });
    toast(action === 'cancel' ? '已提交取消' : '操作已提交', 'success');
  } catch (err) {
    toast(errorMessage(err, '操作失败。'), 'error');
  }
  refreshDownloadQueue();
}

/* v0075：清空一个下载组——取消未完成的 + 删记录 + **直接删已下载文件**。
   文件不进回收站（用户拍板），确认框必须把「不可恢复」写清楚。 */
function confirmPurgeGroup(group) {
  if (!group || !group.group_id) { return; }
  var total = Number(group.total) || 0;
  var finished = Number(group.finished) || 0;
  var pending = Math.max(0, total - finished);
  var lines = ['会取消这个组里未完成的 ' + pending + ' 个下载，并删除已完成的 '
    + finished + ' 个任务记录。'];
  lines.push('已下载的文件会直接删除、不进回收站，删了就找不回来。');
  confirmDialog({
    title: '删除本组下载内容',
    message: lines.join(''),
    confirmText: '删除文件',
    danger: false
  }).then(function (ok) {
    if (!ok) { return; }
    return purgeGroup(group);
  });
}

async function purgeGroup(group) {
  if (!group || !group.group_id) { return; }
  try {
    var res = await api('/api/downloads/groups/' +
      encodeURIComponent(group.group_id) + '/purge', {
        method: 'POST', timeout: 120000
      });
    var files = Number(res && res.files_removed) || 0;
    var freed = Number(res && res.freed_bytes) || 0;
    var cancelled = Number(res && res.cancelled) || 0;
    var skipped = (res && Array.isArray(res.skipped)) ? res.skipped : [];
    var parts = [];
    if (cancelled) { parts.push('取消 ' + cancelled + ' 个'); }
    parts.push('删除 ' + files + ' 个文件');
    if (freed) { parts.push('释放 ' + fmtBytes(freed)); }
    toast(parts.join(' · ') + (skipped.length ? '，' + skipped.length + ' 个没删掉' : ''),
      skipped.length ? 'error' : 'success');
  } catch (err) {
    toast(errorMessage(err, '删除下载内容失败。'), 'error');
  }
  refreshDownloadQueue();
}

async function groupAction(groupId, action) {
  try {
    await api('/api/downloads/groups/' + encodeURIComponent(groupId) + '/' + action,
              { method: 'POST', timeout: 20000 });
    toast('已提交整组操作', 'success');
  } catch (err) {
    toast(errorMessage(err, '整组操作失败。'), 'error');
  }
  refreshDownloadQueue();
}

async function deleteJob(jobId) {
  try {
    await api('/api/downloads/' + encodeURIComponent(jobId), {
      method: 'DELETE', timeout: 20000
    });
    toast('任务已删除', 'success');
  } catch (err) {
    toast(errorMessage(err, '删除失败。'), 'error');
  }
  refreshDownloadQueue();
}

/* v0068：清空已结束任务记录（只删记录，不删除已下载的文件）。 */
var CLEAR_KINDS = {
  done: {
    scope: 'done',
    count: function (counts) { return Number(counts.done) || 0; },
    empty: '没有已完成的任务可清空。',
    title: '清空已完成任务？',
    confirmText: '清空已完成',
    describe: function (count) {
      return '会删除 ' + count + ' 个已完成任务的记录（不会删除已下载的文件）。' +
        '失败与已取消的任务可用「清空失败/取消」处理。此操作不可撤销。';
    },
    done: function (count) { return '已清空 ' + count + ' 个已完成任务'; }
  },
  failed_cancelled: {
    scope: 'failed_cancelled',
    count: function (counts) {
      return (Number(counts.failed) || 0) + (Number(counts.cancelled) || 0);
    },
    empty: '没有失败或已取消的任务可清空。',
    title: '清空失败/已取消任务？',
    confirmText: '清空失败/取消',
    describe: function (count) {
      return '会删除 ' + count + ' 个失败与已取消任务的记录（不会删除已下载的文件）。' +
        '清空后这些任务不能再「重试」；需要重试请先重试。此操作不可撤销。';
    },
    done: function (count) { return '已清空 ' + count + ' 个失败/已取消任务'; }
  }
};

async function clearFinishedJobs(kind) {
  var config = CLEAR_KINDS[kind];
  if (!config) { return; }
  var ds = downloadState();
  var counts = (ds.snapshot && ds.snapshot.counts) || {};
  var count = config.count(counts);
  if (!count) {
    toast(config.empty, 'info');
    return;
  }
  var ok = await confirmDialog({
    title: config.title,
    message: config.describe(count),
    confirmText: config.confirmText,
    danger: true
  });
  if (!ok) { return; }
  try {
    var res = await api('/api/downloads/bulk', {
      method: 'POST', body: { action: 'clear_finished', scope: config.scope },
      timeout: 30000
    });
    toast(config.done((res && res.affected) || 0), 'success');
  } catch (err) {
    toast(errorMessage(err, '清空失败。'), 'error');
  }
  refreshDownloadQueue();
}

function readOptions() {
  var options = {};
  var maxHeight = els.downloadMaxHeight ? String(els.downloadMaxHeight.value) : '';
  if (maxHeight !== '') { options.max_height = parseInt(maxHeight, 10) || 0; }
  var subdirMode = els.downloadSubdirMode ? String(els.downloadSubdirMode.value) : '';
  if (subdirMode) { options.subdir_mode = subdirMode; }
  if (els.downloadOverwrite && els.downloadOverwrite.checked) {
    options.overwrite = true;
  }
  if (els.downloadKeepTemp && els.downloadKeepTemp.checked) {
    options.keep_temp = true;
  }
  var dir = els.downloadDirPath ? String(els.downloadDirPath.value || '').trim() : '';
  if (dir) { options.output_dir = dir; }
  return options;
}

// ---------------------------------------------------------------------
// v0052：播放网页解析
// ---------------------------------------------------------------------
var KIND_LABEL = { hls: 'HLS', dash: 'DASH', file: '直链', embed: '嵌入页' };

var SOURCE_LABEL = {
  'video-tag': '页面标签',
  'link-preload': '预加载',
  meta: '社交卡片',
  'json-ld': '结构化数据',
  script: '脚本文本',
  direct: '播放列表',
  iframe: '内嵌页',
  curl: 'cURL'
};

// v0053：书签脚本、批量操作、空间看板
function buildBookmarklet() {
  if (!els.downloadBookmarkletCode) { return; }
  var origin = '';
  try {
    if (window.location.origin) {
      origin = window.location.origin;
    } else if (window.location.protocol && window.location.host) {
      origin = window.location.protocol + '//' + window.location.host;
    }
  } catch (e) { origin = ''; }
  var code = "javascript:(function(){window.open('" + origin +
    "/#/download?parse='+encodeURIComponent(location.href),'_blank');})();";
  els.downloadBookmarkletCode.value = code;
  setText(els.downloadBookmarkletHint,
    origin ? ('目标：' + origin + '/#/download') : '无法识别当前站点地址');
}

function renderStorage(snapshot) {
  if (!els.downloadStorageHint) { return; }
  var storage = snapshot && snapshot.storage;
  if (!storage) {
    setText(els.downloadStorageHint, '');
    return;
  }
  var warn = storage.min_free_gb > 0 &&
    storage.free_bytes < storage.min_free_gb * 1073741824;
  setText(els.downloadStorageHint,
    '剩余 ' + fmtBytes(storage.free_bytes) + '（已用 ' + storage.used_pct + '%）' +
    (warn ? ' · 低于保留阈值' : ''));
  els.downloadStorageHint.className =
    'muted download-storage' + (warn ? ' is-warn' : '');
}

async function bulkDownloadAction(action, scope) {
  try {
    var res = await api('/api/downloads/bulk', {
      method: 'POST', body: { action: action, scope: scope || 'all' },
      timeout: 30000
    });
    toast('批量' + action + '：受影响 ' + ((res && res.affected) || 0) + ' 个任务',
      'success');
  } catch (err) {
    toast(errorMessage(err, '批量操作失败。'), 'error');
  }
  refreshDownloadQueue();
}

async function jobPriority(jobId) {
  try {
    await api('/api/downloads/' + encodeURIComponent(jobId) + '/priority', {
      method: 'POST', body: { top: true }, timeout: 15000
    });
    toast('已置顶', 'success');
  } catch (err) {
    toast(errorMessage(err, '调整优先级失败。'), 'error');
  }
  refreshDownloadQueue();
}

async function copyBookmarklet() {
  var code = els.downloadBookmarkletCode
    ? String(els.downloadBookmarkletCode.value || '') : '';
  if (!code) { return; }
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(code);
    } else if (els.downloadBookmarkletCode) {
      els.downloadBookmarkletCode.select();
      document.execCommand('copy');
    }
    toast('书签代码已复制', 'success');
  } catch (err) {
    toast('复制失败，请手动选择复制', 'error');
  }
}

function parseError(message) {
  if (!els.downloadParseError) { return; }
  setText(els.downloadParseError, message || '');
  setHidden(els.downloadParseError, !message);
}

function setParseBusy(busy) {
  var ds = downloadState();
  ds.parseBusy = !!busy;
  setHidden(els.downloadParseLoading, !busy);
  if (els.downloadParseBtn) { els.downloadParseBtn.disabled = !!busy; }
  if (els.downloadParseManualBtn) { els.downloadParseManualBtn.disabled = !!busy; }
}

function candidateRow(item, index) {
  var box = el('input', {
    attrs: { type: 'checkbox', 'data-index': String(index) }
  });
  box.checked = item.valid !== false && item.kind !== 'embed';
  var badge = el('span', {
    className: 'badge ' + (item.kind === 'hls' ? 'badge-blue'
      : (item.kind === 'embed' ? 'badge-gray' : 'badge-green')),
    text: KIND_LABEL[item.kind] || item.kind || '直链'
  });
  var valid = null;
  if (item.valid === true) {
    valid = el('span', { className: 'badge badge-green', text: '已校验' });
  } else if (item.valid === false) {
    valid = el('span', { className: 'badge badge-red', text: '校验失败' });
  }
  var metaParts = [];
  if (item.label) { metaParts.push('键名 ' + item.label); }
  if (item.source) {
    metaParts.push(SOURCE_LABEL[item.source] || item.source);
  }
  if (item.note) { metaParts.push(item.note); }
  return el('label', { className: 'download-candidate' }, [
    box,
    badge,
    el('span', { className: 'download-candidate-url', text: item.url || '' }),
    valid,
    metaParts.length ? el('span', {
      className: 'muted download-candidate-meta', text: metaParts.join(' · ')
    }) : null
  ]);
}

function renderCandidates() {
  var ds = downloadState();
  var list = els.downloadCandidatesList;
  if (!list) { return; }
  clear(list);
  (ds.parseCandidates || []).forEach(function (item, index) {
    list.appendChild(candidateRow(item, index));
  });
  setHidden(els.downloadParseResult, false);
  setHidden(els.downloadParseEmpty, (ds.parseCandidates || []).length > 0);
}

function applyParseResult(res, options) {
  var ds = downloadState();
  ds.parseCandidates = (res && res.candidates) || [];
  ds.parseSession = (res && res.parse_session) || '';
  ds.parseTitle = ((res && res.title) || '').trim();
  ds.parseSeq += 1;
  parseError('');
  renderCandidates();
  var summary = (res && res.summary) || '';
  setText(els.downloadParseSummary,
    summary ? ('共 ' + ds.parseCandidates.length + ' 个候选（' + summary + '）' +
      (res && res.cached ? ' · 缓存' : ''))
      : ('共 ' + ds.parseCandidates.length + ' 个候选' +
      (res && res.cached ? ' · 缓存' : '')));
  setText(els.downloadParseResultHeading,
    (res && res.title) ? ('候选地址 — ' + res.title) : '候选地址');
  if (res && res.hint) {
    parseError(res.hint);
  } else if (!ds.parseCandidates.length) {
    parseError('没有找到媒体地址。');
  }
  var hint = [];
  if (res && res.page_url) { hint.push('页面 ' + res.page_url); }
  if (ds.parseSession) { hint.push('已暂存登录态（15 分钟）'); }
  setText(els.downloadParseManualHint, hint.join(' · '));
  if (options && options.scroll) {
    var target = els.downloadParseResult;
    if (target && target.scrollIntoView) {
      try { target.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); }
      catch (e) { target.scrollIntoView(); }
    }
  }
}

async function runParse(body, options) {
  var ds = downloadState();
  if (ds.parseBusy) { return; }
  setParseBusy(true);
  parseError('');
  try {
    var res = await api('/api/downloads/parse', {
      method: 'POST', body: body, timeout: 60000
    });
    applyParseResult(res, options);
    toast('解析完成，共 ' + (res.candidates || []).length + ' 个候选', 'success');
  } catch (err) {
    setHidden(els.downloadParseResult, true);
    parseError(errorMessage(err, '解析失败。'));
  } finally {
    setParseBusy(false);
  }
}

function parsePage() {
  var url = els.downloadParseUrl ? String(els.downloadParseUrl.value || '').trim() : '';
  if (!url) {
    parseError('请先填写网页地址。');
    return;
  }
  runParse({ url: url }, { scroll: true });
}

function parseManual() {
  var html = els.downloadParseHtml ? String(els.downloadParseHtml.value || '').trim() : '';
  var curl = els.downloadParseCurl ? String(els.downloadParseCurl.value || '').trim() : '';
  if (!html && !curl) {
    parseError('请粘贴网页源码或 cURL 命令。');
    return;
  }
  var body = {};
  if (html) { body.html = html; }
  if (curl) { body.curl = curl; }
  var url = els.downloadParseUrl ? String(els.downloadParseUrl.value || '').trim() : '';
  if (url) { body.url = url; }
  runParse(body, { scroll: true });
}

function selectedCandidateUrls() {
  var ds = downloadState();
  var list = els.downloadCandidatesList;
  if (!list) { return []; }
  var boxes = Array.prototype.slice.call(
    list.querySelectorAll('input[type="checkbox"]'));
  var urls = [];
  boxes.forEach(function (box) {
    if (!box.checked) { return; }
    var index = parseInt(box.getAttribute('data-index'), 10);
    var item = (ds.parseCandidates || [])[index];
    if (item && item.url) { urls.push(item.url); }
  });
  return urls;
}

// v0064：解析出的页面标题按地址记下来，提交时随任务带走（文件名用它）
function rememberTitle(url, title) {
  var ds = downloadState();
  var clean = (title || '').trim();
  if (!url || !clean) { return; }
  if (!ds.titleMap) { ds.titleMap = {}; }
  ds.titleMap[url] = clean;
}

function applyCandidates() {
  var urls = selectedCandidateUrls();
  if (!urls.length) {
    toast('请先勾选要下载的地址', 'error');
    return;
  }
  if (!els.downloadUrls) { return; }
  var ds = downloadState();
  var existing = String(els.downloadUrls.value || '').split(/\r?\n/)
    .map(function (line) { return line.trim(); })
    .filter(Boolean);
  var added = 0;
  urls.forEach(function (url) {
    if (existing.indexOf(url) === -1) {
      existing.push(url);
      added += 1;
    }
    rememberTitle(url, ds.parseTitle);
  });
  els.downloadUrls.value = existing.join('\n');
  var named = ds.parseTitle ? ('；文件名将使用标题「' + ds.parseTitle + '」') : '';
  setText(els.downloadApplyHint,
    '已加入 ' + added + ' 个地址（共 ' + existing.length + ' 行）' + named);
  toast('已加入 ' + added + ' 个下载地址', 'success');
  updateSubmitHint();
}

function toggleAllCandidates() {
  var ds = downloadState();
  var list = els.downloadCandidatesList;
  if (!list) { return; }
  var boxes = Array.prototype.slice.call(
    list.querySelectorAll('input[type="checkbox"]'));
  var allChecked = boxes.length > 0 && boxes.every(function (box) {
    return box.checked;
  });
  boxes.forEach(function (box) {
    var index = parseInt(box.getAttribute('data-index'), 10);
    var item = (ds.parseCandidates || [])[index];
    box.checked = !allChecked && (!item || item.kind !== 'embed');
  });
}

function clearCandidates() {
  var ds = downloadState();
  ds.parseCandidates = [];
  ds.parseSession = '';
  ds.parseTitle = '';
  clear(els.downloadCandidatesList);
  setHidden(els.downloadParseResult, true);
  setHidden(els.downloadParseEmpty, true);
  setText(els.downloadParseSummary, '');
  setText(els.downloadApplyHint, '');
  parseError('');
}

/* v0070：从列表页导入——解析分类列表页里的条目，勾选后成组提交下载。
   地址输入框不预填示例地址：这类站点的入口域名一直在变，写死一条反而会误导。 */
var CATALOG_PAGE_SIZE = 20;

var catalog = {
  busy: false,
  submitting: false,
  res: null,
  items: [],
  selected: {},   // 条目下标 -> 是否勾选（只允许勾有 media_url 的）
  page: 0,
  ui: null        // 打开弹窗时的控件引用，关闭后清掉
};

function catalogDefaultTitle() {
  var d = new Date();
  function p(n) { return n < 10 ? '0' + n : String(n); }
  return '列表页导入 ' + d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
}

function catalogItemDownloadable(item) {
  return !!(item && item.media_url);
}

// 全选状态按全部页统计，不只是当前页
function catalogSelectionCount() {
  var total = 0;
  var picked = 0;
  catalog.items.forEach(function (item, index) {
    if (!catalogItemDownloadable(item)) { return; }
    total += 1;
    if (catalog.selected[index]) { picked += 1; }
  });
  return { total: total, picked: picked };
}

function catalogSelectedItems() {
  var out = [];
  catalog.items.forEach(function (item, index) {
    if (catalogItemDownloadable(item) && catalog.selected[index]) { out.push(item); }
  });
  return out;
}

function renderCatalogRows() {
  var ui = catalog.ui;
  if (!ui || !ui.tbody) { return; }
  clear(ui.tbody);
  var start = catalog.page * CATALOG_PAGE_SIZE;
  var rows = catalog.items.slice(start, start + CATALOG_PAGE_SIZE);
  rows.forEach(function (item, offset) {
    var index = start + offset;
    var downloadable = catalogItemDownloadable(item);
    var box = el('input', {
      attrs: {
        type: 'checkbox',
        'data-catalog-index': String(index),
        'aria-label': '选择 ' + (item.title || item.item_id || '条目'),
        disabled: !downloadable
      }
    });
    box.checked = downloadable && !!catalog.selected[index];
    box.addEventListener('change', function () {
      catalog.selected[index] = box.checked && downloadable;
      syncCatalogSelection();
    });
    var status;
    if (downloadable) {
      status = el('span', { className: 'badge badge-green', text: '已取到地址' });
    } else {
      status = el('div', {}, [
        el('span', { className: 'badge badge-gray', text: '未解析' }),
        item.error ? el('div', {
          className: 'muted', text: item.error, attrs: { title: item.error }
        }) : null
      ]);
    }
    ui.tbody.appendChild(el('tr', {
      className: 'catalog-row' + (downloadable ? '' : ' catalog-row-unresolved')
    }, [
      el('td', {}, [box]),
      el('td', { className: 'catalog-row-title', text: item.title || '未命名',
                 attrs: { title: item.title || '' } }),
      el('td', { text: item.item_id || '—' }),
      el('td', {}, [status])
    ]));
  });
  syncCatalogSelection();
}

function syncCatalogSelection() {
  var ui = catalog.ui;
  if (!ui) { return; }
  var counts = catalogSelectionCount();
  if (ui.selectAll) {
    ui.selectAll.disabled = counts.total === 0;
    ui.selectAll.checked = counts.total > 0 && counts.picked === counts.total;
    ui.selectAll.indeterminate = counts.picked > 0 && counts.picked < counts.total;
  }
  var totalPages = Math.max(1, Math.ceil(catalog.items.length / CATALOG_PAGE_SIZE));
  if (ui.pageInfo) {
    setText(ui.pageInfo, '第 ' + (catalog.page + 1) + '/' + totalPages +
      ' 页 · 共 ' + catalog.items.length + ' 条');
  }
  if (ui.prevBtn) { ui.prevBtn.disabled = catalog.page <= 0; }
  if (ui.nextBtn) { ui.nextBtn.disabled = catalog.page >= totalPages - 1; }
  setHidden(ui.pager, catalog.items.length <= CATALOG_PAGE_SIZE);
  setText(ui.pickedHint, counts.picked ? ('已选 ' + counts.picked + ' 条') : '');
  if (ui.submitBtn && !catalog.submitting) {
    ui.submitBtn.disabled = counts.picked === 0;
  }
}

function renderCatalogResult(res) {
  var ui = catalog.ui;
  if (!ui) { return; }
  catalog.items = (res && res.items) || [];
  catalog.selected = {};
  catalog.items.forEach(function (item, index) {
    catalog.selected[index] = catalogItemDownloadable(item);
  });
  catalog.page = 0;
  var resolved = Number(res && res.resolved) || catalog.items.filter(function (item) {
    return catalogItemDownloadable(item);
  }).length;
  setText(ui.status, '已扫描 ' + (Number(res && res.pages_scanned) || 0) + ' 页 · 共 ' +
    catalog.items.length + ' 条 · 已取到地址 ' + resolved + ' 条' +
    (res && res.unresolved ? ' · 未取到 ' + res.unresolved + ' 条' : ''));
  var more = '';
  if (res && res.has_more) { more = '该分类还有更多页，可提高页数再导入。'; }
  else if (res && res.stopped_by === 'empty_page') { more = '已到最后一页。'; }
  setText(ui.moreHint, more);
  setHidden(ui.moreHint, !more);
  setHidden(ui.tableWrap, catalog.items.length === 0);
  setHidden(ui.empty, catalog.items.length > 0);
  if (ui.groupInput && !ui.groupInput.value.trim()) {
    var category = ((res && res.category) || '').trim();
    ui.groupInput.value = category || catalogDefaultTitle();
  }
  renderCatalogRows();
}

async function catalogParse() {
  var ui = catalog.ui;
  if (!ui || catalog.busy) { return; }
  var url = String(ui.urlInput.value || '').trim();
  if (!url) {
    setText(ui.error, '请先填写列表页地址。');
    show(ui.error);
    return;
  }
  var pages = parseInt(ui.pagesInput.value, 10);
  pages = Math.min(50, Math.max(1, isNaN(pages) ? 1 : pages));
  ui.pagesInput.value = String(pages);
  var maxItems = parseInt(ui.maxItemsInput.value, 10);
  maxItems = Math.min(200, Math.max(1, isNaN(maxItems) ? 20 : maxItems));
  ui.maxItemsInput.value = String(maxItems);
  catalog.busy = true;
  hide(ui.error);
  hide(ui.tableWrap);
  hide(ui.empty);
  setText(ui.moreHint, '');
  hide(ui.moreHint);
  setText(ui.status, '正在解析列表页（页数 ' + pages + '，每页最多 ' + maxItems +
    ' 条），页数多时要等一会儿…');
  show(ui.status);
  setBusy(ui.parseBtn, true, '解析中…');
  try {
    var res = await api('/api/downloads/catalog', {
      method: 'POST',
      body: { url: url, max_pages: pages, max_items: maxItems, resolve: true },
      timeout: 120000
    });
    catalog.res = res;
    renderCatalogResult(res);
    toast('解析完成，共 ' + catalog.items.length + ' 条', 'success');
  } catch (err) {
    setText(ui.status, '');
    hide(ui.status);
    setText(ui.error, errorMessage(err, '解析失败。'));
    show(ui.error);
  } finally {
    setBusy(ui.parseBtn, false);
    catalog.busy = false;
  }
}

async function submitCatalogGroup() {
  var ui = catalog.ui;
  if (!ui || catalog.submitting) { return; }
  var items = catalogSelectedItems();
  if (!items.length) {
    toast('请先勾选要下载的条目', 'error');
    return;
  }
  var urls = [];
  var titles = {};
  items.forEach(function (item) {
    var url = item.media_url;
    if (!url || urls.indexOf(url) !== -1) { return; }
    urls.push(url);
    var title = (item.title || '').trim();
    if (title) { titles[url] = title; }
  });
  var groupTitle = String(ui.groupInput.value || '').trim() || catalogDefaultTitle();
  var serial = !!ui.serialInput.checked;
  catalog.submitting = true;
  setBusy(ui.submitBtn, true, '提交中…');
  hide(ui.error);
  try {
    var res = await api('/api/downloads', {
      method: 'POST',
      body: {
        urls: urls,
        titles: titles,
        group_title: groupTitle,
        serial: serial
      },
      timeout: 30000
    });
    var created = (res && res.jobs) || [];
    toast('已提交 ' + (created.length || urls.length) + ' 条', 'success');
    closeModal(true);
    refreshDownloadQueue();
  } catch (err) {
    setText(ui.error, errorMessage(err, '提交失败。'));
    show(ui.error);
  } finally {
    catalog.submitting = false;
    setBusy(ui.submitBtn, false);
    syncCatalogSelection();
  }
}

function openCatalogImportModal() {
  // 每次打开都从干净状态开始：上次的条目与勾选不跨弹窗保留
  catalog.res = null;
  catalog.items = [];
  catalog.selected = {};
  catalog.page = 0;
  var urlInput = el('input', {
    attrs: { type: 'text', autocomplete: 'off', spellcheck: 'false' }
  });
  var pagesInput = el('input', {
    attrs: { type: 'number', min: '1', max: '50', value: '1' }
  });
  var maxItemsInput = el('input', {
    attrs: { type: 'number', min: '1', max: '200', value: '20' }
  });
  var parseBtn = el('button', {
    className: 'btn btn-primary', attrs: { type: 'button' }, text: '解析',
    on: { click: function () { catalogParse(); } }
  });
  var status = el('p', { className: 'muted', attrs: { role: 'status' }, text: '' });
  var moreHint = el('p', { className: 'hint', text: '' });
  var error = el('p', { className: 'field-error', attrs: { role: 'alert' }, text: '' });
  hide(error);
  hide(status);
  hide(moreHint);

  var selectAll = el('input', { attrs: { type: 'checkbox', 'aria-label': '全选' } });
  selectAll.addEventListener('change', function () {
    var pick = selectAll.checked;
    catalog.items.forEach(function (item, index) {
      if (catalogItemDownloadable(item)) { catalog.selected[index] = pick; }
    });
    renderCatalogRows();
  });
  var tbody = el('tbody');
  var table = el('table', { className: 'data-table' }, [
    el('thead', {}, [el('tr', {}, [
      el('th', { attrs: { scope: 'col' } }, [selectAll]),
      el('th', { text: '标题', attrs: { scope: 'col' } }),
      el('th', { text: 'ID', attrs: { scope: 'col' } }),
      el('th', { text: '状态', attrs: { scope: 'col' } })
    ])]),
    tbody
  ]);
  var tableWrap = el('div', { className: 'table-wrap catalog-table-wrap' }, [table]);
  hide(tableWrap);
  var empty = el('div', { className: 'state-box state-empty', text: '没有解析到条目。' });
  hide(empty);

  var prevBtn = el('button', {
    className: 'btn btn-link btn-sm', attrs: { type: 'button' }, text: '上一页',
    on: {
      click: function () {
        if (catalog.page > 0) { catalog.page -= 1; renderCatalogRows(); }
      }
    }
  });
  var nextBtn = el('button', {
    className: 'btn btn-link btn-sm', attrs: { type: 'button' }, text: '下一页',
    on: {
      click: function () {
        var totalPages = Math.max(1,
          Math.ceil(catalog.items.length / CATALOG_PAGE_SIZE));
        if (catalog.page < totalPages - 1) { catalog.page += 1; renderCatalogRows(); }
      }
    }
  });
  var pageInfo = el('span', { className: 'muted', text: '' });
  var pager = el('div', { className: 'catalog-pager' }, [prevBtn, pageInfo, nextBtn]);
  hide(pager);

  var groupInput = el('input', {
    attrs: { type: 'text', placeholder: '组名', autocomplete: 'off', spellcheck: 'false' }
  });
  var serialInput = el('input', { attrs: { type: 'checkbox' } });
  serialInput.checked = true;
  var submitBtn = el('button', {
    className: 'btn btn-primary', attrs: { type: 'button', disabled: true },
    text: '加入下载',
    on: { click: function () { submitCatalogGroup(); } }
  });
  var pickedHint = el('span', { className: 'muted', text: '' });

  var closeBtn = el('button', {
    className: 'btn btn-ghost', attrs: { type: 'button' }, text: '关闭',
    on: { click: function () { closeModal(true); } }
  });

  var body = el('div', {}, [
    el('div', { className: 'field' }, [
      el('label', { text: '列表页地址' }), urlInput
    ]),
    el('p', { className: 'hint',
      text: '粘贴视频站的列表页 / 分类页地址，解析出这一页里的视频条目并逐条取真实地址。' }),
    el('div', { className: 'form-grid' }, [
      el('div', { className: 'field' }, [
        el('label', { text: '页数' }), pagesInput
      ]),
      el('div', { className: 'field' }, [
        el('label', { text: '条数上限' }), maxItemsInput
      ]),
      el('div', { className: 'field field-wide' }, [
        parseBtn,
        el('p', { className: 'hint',
          text: '默认只取第 1 页 20 条；页与页之间会间隔几秒，页数越多越慢。' +
            '一条视频约 1.1 GiB、约 2 分钟下完；一个分类实测 11 页以上、每页 20 条。' })
      ])
    ]),
    status, moreHint, error,
    el('div', { className: 'modal-section' }, [
      tableWrap, empty, pager
    ]),
    el('div', { className: 'modal-section' }, [
      el('div', { className: 'modal-section-title', text: '加入下载' }),
      el('div', { className: 'field' }, [
        el('label', { text: '组名' }), groupInput
      ]),
      el('div', { className: 'subtitle-submit-row' }, [
        el('label', { className: 'check' }, [
          serialInput,
          el('span', { text: '本组串行（一次只下载一个）' })
        ]),
        submitBtn, pickedHint
      ]),
      el('p', { className: 'hint',
        text: '串行指本组同时只下载一个视频，第三方 CDN 下更稳；不勾选则与其他任务并行。' })
    ])
  ]);

  var modal = openModal({
    title: '导入列表页',
    subtitle: '把分类列表页里的视频成组导入下载',
    size: 'xl',
    body: body,
    footer: [closeBtn],
    initialFocus: urlInput,
    onClose: function () { catalog.ui = null; }
  });
  urlInput.addEventListener('keydown', function (event) {
    if (event.key === 'Enter') { event.preventDefault(); catalogParse(); }
  });
  catalog.ui = {
    urlInput: urlInput, pagesInput: pagesInput, maxItemsInput: maxItemsInput,
    parseBtn: parseBtn, status: status, moreHint: moreHint, error: error,
    selectAll: selectAll, tbody: tbody, tableWrap: tableWrap, empty: empty,
    pager: pager, prevBtn: prevBtn, nextBtn: nextBtn, pageInfo: pageInfo,
    groupInput: groupInput, serialInput: serialInput, submitBtn: submitBtn,
    pickedHint: pickedHint, modal: modal
  };
}

/* v0071：批量采集——后台采集任务（站点根地址 → 全部分类 → 每类全部分页 → 逐条取播放地址）。
   提交后只读快照：页面可以关掉、进度可查、可取消；采集不会自动开始下载，
   采完后由用户在界面上按分类「导入为下载组」。v0075 起任务可以暂停 / 继续 /
   删除：暂停保留进度（重启后仍是暂停，要点「继续」才跑），删除连已采条目一起删。
   弹窗控件都在弹窗里现建，不进 els 表。 */
var CRAWL_ACTIVE_STATUS = ['queued', 'running'];
/* 暂停中的任务不参与轮询（它不会自己动），但要能点「继续」。 */
var CRAWL_PAUSED_STATUS = 'paused';

var CRAWL_STATUS_TEXT = {
  queued: '排队中',
  running: '采集中',
  done: '已完成',
  failed: '失败',
  cancelled: '已取消',
  paused: '已暂停'
};

var CRAWL_STATUS_BADGE = {
  queued: 'badge-gray',
  running: 'badge-blue',
  done: 'badge-green',
  failed: 'badge-red',
  cancelled: 'badge-gray',
  paused: 'badge-amber'
};

/* stopped_by 翻成人话；没列出来的值原样显示，不瞎猜。 */
var CRAWL_STOPPED_TEXT = {
  no_next_page: '已到最后一页',
  empty_page: '已到最后一页',
  no_new_items: '没有新条目',
  safety_cap: '已达安全上限',
  finished: '已完成'
};

// 「查看条目」每页条数沿用列表页导入的 CATALOG_PAGE_SIZE
var CRAWL_PAGE_SIZE = CATALOG_PAGE_SIZE;

var crawl = {
  jobs: [],          // 采集任务快照列表
  loading: false,
  timer: null,       // 只在存在排队 / 进行中的任务时运行
  lastError: '',
  submitting: false,
  serial: true,      // 「组内串行」的记忆值，提交与按分类导入共用
  ui: null,          // 批量采集弹窗的控件引用，关闭后清掉
  defaults: null,    // 列表信封里的 defaults，后端说了算，前端不写死
  tuned: {}          // 本次弹窗里用户手动改过的节流字段，这些不被 defaults 覆盖
};

var crawlItems = {
  jobId: '', job: null, items: [], total: 0, page: 1, pageSize: CRAWL_PAGE_SIZE,
  loading: false, selected: {}, ui: null, pendingPage: 0,
  // v0074：分类条——后端的分类清单（数量是库里的真实数），空串 = 看全部
  cats: [], categoryKey: '', totals: null, catsLoading: false
};

/* 任务行的统计（后端 list() 带的 stats：库里的真实条数，不是进度估算）。 */
function crawlStatsOf(job) {
  var stats = job && job.stats;
  return stats && typeof stats === 'object' ? stats : null;
}

function crawlStatsText(job) {
  var stats = crawlStatsOf(job);
  if (!stats) { return ''; }
  var items = Number(stats.items) || 0;
  var ready = Number(stats.with_media) || 0;
  var cats = Number(stats.categories) || 0;
  if (!items) { return ''; }
  var parts = ['已采 ' + fmtInt(items) + ' 条'];
  if (cats) { parts.push(cats + ' 个分类'); }
  if (ready) { parts.push('可下载 ' + fmtInt(ready) + ' 条'); }
  return parts.join(' · ');
}

function crawlProgressOf(job) {
  var progress = job && job.progress;
  return progress && typeof progress === 'object' ? progress : {};
}

function crawlBadge(job) {
  var status = (job && job.status) || 'queued';
  return el('span', {
    className: 'badge ' + (CRAWL_STATUS_BADGE[status] || 'badge-gray'),
    text: CRAWL_STATUS_TEXT[status] || status
  });
}

/* 后端时间字段是 epoch 秒，一律走现成的 fmtDateTime / fmtElapsed。 */
function crawlTimeText(epoch) {
  var sec = Number(epoch) || 0;
  if (!sec) { return ''; }
  return fmtDateTime(new Date(sec * 1000).toISOString());
}

function crawlProgressText(job) {
  var p = crawlProgressOf(job);
  var total = Number(p.categories_total) || 0;
  var done = Number(p.categories_done) || 0;
  var parts = [];
  parts.push(total ? '已采 ' + done + '/' + total + ' 个分类'
                   : '已采 ' + done + ' 个分类');
  parts.push(fmtInt(Number(p.pages_done) || 0) + ' 页');
  parts.push(fmtInt(Number(p.items_found) || 0) + ' 条');
  parts.push('已取地址 ' + fmtInt(Number(p.items_resolved) || 0) + ' 条');
  var failed = Number(p.items_failed) || 0;
  if (failed) { parts.push('取址失败 ' + fmtInt(failed) + ' 条'); }
  var external = Number(p.skipped_external) || 0;
  if (external) { parts.push('跳过外链 ' + fmtInt(external) + ' 条'); }
  return parts.join(' · ');
}

function crawlStageText(job) {
  var p = crawlProgressOf(job);
  var parts = [];
  if (job.status === 'running' && p.current_category) {
    var line = '正在采：' + String(p.current_category);
    var page = Number(p.current_page) || 0;
    if (page) { line += ' 第 ' + page + ' 页'; }
    parts.push(line);
  }
  var key = String(p.stopped_by || '');
  // 后端已经给了中文标签就优先用它（后端新增原因码时界面不用跟着改），
  // 没有再退回本地映射；两边都不认的原因码只说「已停止采集」，不露内部 key。
  var stopped = String(p.stopped_label || '');
  if (!stopped && key) {
    stopped = Object.prototype.hasOwnProperty.call(CRAWL_STOPPED_TEXT, key)
      ? CRAWL_STOPPED_TEXT[key] : '';
  }
  if (!stopped && key) { stopped = '已停止采集'; }
  if (stopped) { parts.push(stopped); }
  if (job.status === 'running' && !parts.length) { parts.push('正在准备分类清单…'); }
  return parts.join(' · ');
}

function crawlMetaText(job) {
  var p = crawlProgressOf(job);
  var items = [];
  var started = Number(p.started_epoch) || 0;
  if (started) { items.push('开始 ' + crawlTimeText(started)); }
  var finished = Number(p.finished_epoch) || 0;
  if (started && (finished || CRAWL_ACTIVE_STATUS.indexOf(job.status) !== -1)) {
    var end = finished || Math.floor(Date.now() / 1000);
    items.push('用时 ' + fmtElapsed(Math.max(0, end - started)));
  }
  if (job.scope === 'category') { items.push('只采一个分类'); }
  else if (job.scope === 'site') { items.push('整站全部分类'); }
  if (job.resolve === false) { items.push('未取播放地址'); }
  return items.join(' · ');
}

/* 进度条按已完成的分类算；当前分类里的页码给一点推进量，免得长时间不动。 */
function crawlPercent(job) {
  if (job.status === 'done') { return 100; }
  if (job.status === 'queued') { return 0; }
  var p = crawlProgressOf(job);
  var total = Number(p.categories_total) || 0;
  var done = Number(p.categories_done) || 0;
  if (!total) { return 5; }
  var within = Math.min(0.9, (Number(p.current_page) || 0) / 20);
  return Math.max(2, Math.min(99, Math.round(((done + within) / total) * 100)));
}

function crawlRow(job) {
  var info = el('div', { className: 'download-row-info' }, [
    el('div', { className: 'download-row-title' }, [
      crawlBadge(job),
      el('span', {
        className: 'download-row-name',
        text: job.url || '未命名采集',
        attrs: { title: job.url || '' }
      })
    ]),
    el('div', { className: 'muted download-row-stage', text: crawlStageText(job) }),
    el('div', { className: 'muted download-row-meta', text: crawlProgressText(job) }),
    el('div', { className: 'muted download-row-meta', text: crawlMetaText(job) })
  ]);
  // v0074：库里真实采到的条数 / 分类数 / 可下载数（没采到就不占行）
  var stats = crawlStatsText(job);
  if (stats) {
    info.appendChild(el('div', {
      className: 'muted download-row-meta crawl-row-stats', text: stats
    }));
  }
  if (CRAWL_ACTIVE_STATUS.indexOf(job.status) !== -1) {
    info.appendChild(progressBar(crawlPercent(job)));
  }
  var actions = el('div', { className: 'download-row-actions' });
  if (CRAWL_ACTIVE_STATUS.indexOf(job.status) !== -1) {
    actions.appendChild(actionButton('暂停', 'btn-ghost', function () {
      crawlAction(job, 'pause');
    }));
    actions.appendChild(actionButton('取消', 'btn-danger-ghost', function () {
      cancelCrawl(job.job_id);
    }));
  }
  if (job.status === CRAWL_PAUSED_STATUS) {
    actions.appendChild(actionButton('继续', 'btn-primary', function () {
      crawlAction(job, 'resume');
    }));
  }
  actions.appendChild(actionButton('查看条目', 'btn-ghost', function () {
    openCrawlItemsModal(job);
  }));
  if (job.status === 'done') {
    actions.appendChild(actionButton('按分类导入', 'btn-primary', function () {
      openCrawlImportModal(job, null);
    }));
  }
  // v0075：删除任务（连已采条目一起删）；在跑的也能删，会先取消
  actions.appendChild(actionButton('删除', 'btn-danger-ghost', function () {
    confirmDeleteCrawl(job);
  }));
  return el('div', {
    className: 'download-row crawl-row',
    dataset: { crawlJobId: String(job.job_id || '') }
  }, [info, actions]);
}

function crawlSummaryText() {
  var active = 0;
  var ready = 0;
  crawl.jobs.forEach(function (job) {
    if (!job) { return; }
    if (CRAWL_ACTIVE_STATUS.indexOf(job.status) !== -1) { active += 1; }
    else if (job.status === 'done') { ready += 1; }
  });
  var parts = ['共 ' + crawl.jobs.length + ' 个采集任务'];
  if (active) { parts.push('进行中 ' + active); }
  if (ready) { parts.push('可导入 ' + ready); }
  return parts.join(' · ');
}

function renderCrawls() {
  var list = byId('downloadCrawlList');
  if (!list) { return; }
  clear(list);
  crawl.jobs.forEach(function (job) {
    if (job) { list.appendChild(crawlRow(job)); }
  });
  setHidden(byId('downloadCrawlEmpty'), crawl.jobs.length > 0);
  setText(byId('downloadCrawlHint'), crawl.jobs.length ? crawlSummaryText() : '');
  syncCrawlPolling();
}

function crawlError(message) {
  var node = byId('downloadCrawlError');
  if (!node) { return; }
  setText(node, message || '');
  setHidden(node, !message);
}

async function refreshCrawls() {
  if (crawl.loading) { return; }
  crawl.loading = true;
  try {
    var res = await api('/api/downloads/crawls', { timeout: 15000 });
    crawl.jobs = (res && Array.isArray(res.jobs)) ? res.jobs : [];
    var defaults = crawlDefaultsOf(res);
    if (defaults) { crawl.defaults = defaults; }
    applyCrawlDefaults();   // 弹窗开着时把新拿到的 defaults 补进没改过的框
    crawlError('');
    renderCrawls();
  } catch (err) {
    crawl.lastError = errorMessage(err, '加载采集任务失败。');
    crawlError(crawl.lastError);
  } finally {
    crawl.loading = false;
  }
}

function mergeCrawlJob(job) {
  if (!job || !job.job_id) { return; }
  for (var i = 0; i < crawl.jobs.length; i += 1) {
    if (crawl.jobs[i] && crawl.jobs[i].job_id === job.job_id) {
      crawl.jobs[i] = job;
      renderCrawls();
      return;
    }
  }
  crawl.jobs.unshift(job);
  renderCrawls();
}

/* 有排队 / 进行中的采集任务才轮询，其余时候停表；节奏与下载队列一致。 */
function hasActiveCrawl() {
  return crawl.jobs.some(function (job) {
    return !!job && CRAWL_ACTIVE_STATUS.indexOf(job.status) !== -1;
  });
}

function stopCrawlPolling() {
  if (crawl.timer) {
    clearInterval(crawl.timer);
    crawl.timer = null;
  }
}

function startCrawlPolling() {
  stopCrawlPolling();
  crawl.timer = setInterval(function () {
    if (state.view !== 'download') { stopCrawlPolling(); return; }
    refreshCrawls();
  }, POLL_MS);
}

function syncCrawlPolling() {
  if (hasActiveCrawl()) {
    if (!crawl.timer) { startCrawlPolling(); }
  } else {
    stopCrawlPolling();
  }
}

async function cancelCrawl(jobId) {
  try {
    var res = await api('/api/downloads/crawls/' +
      encodeURIComponent(jobId) + '/cancel', { method: 'POST', timeout: 20000 });
    if (res && res.job) { mergeCrawlJob(res.job); }
    toast('已提交取消', 'success');
  } catch (err) {
    toast(errorMessage(err, '取消采集任务失败。'), 'error');
  }
  refreshCrawls();
}

/* v0075：暂停 / 继续。两个都是「保留进度」的动作，区别只在要不要接着跑。 */
async function crawlAction(job, action) {
  if (!job || !job.job_id) { return; }
  try {
    var res = await api('/api/downloads/crawls/' +
      encodeURIComponent(job.job_id) + '/' + action, {
        method: 'POST', timeout: 20000
      });
    if (res && res.job) { mergeCrawlJob(res.job); }
    toast(action === 'pause' ? '已暂停采集，进度已保留' : '已继续采集', 'success');
  } catch (err) {
    toast(errorMessage(err, action === 'pause' ? '暂停失败。' : '继续失败。'),
      'error');
    refreshCrawls();       // 状态可能已经变了，回读一次
    return;
  }
  refreshCrawls();
}

/* v0075：删除采集任务。确认框要把「连条目一起删」「在跑的会先取消」说清楚。 */
function confirmDeleteCrawl(job) {
  if (!job || !job.job_id) { return; }
  var stats = crawlStatsOf(job);
  var items = stats ? (Number(stats.items) || 0) : 0;
  var running = CRAWL_ACTIVE_STATUS.indexOf(job.status) !== -1;
  var lines = ['会连同已采的 ' + fmtInt(items) + ' 条条目一起删除，不可恢复。'];
  if (running) { lines.push('这个任务还在跑，会先取消再删。'); }
  if (job.status === CRAWL_PAUSED_STATUS) { lines.push('暂停中的任务删除后不会恢复。'); }
  confirmDialog({
    title: '删除采集任务',
    message: lines.join(''),
    confirmText: '删除',
    danger: false
  }).then(function (ok) {
    if (!ok) { return; }
    return deleteCrawl(job);
  });
}

async function deleteCrawl(job) {
  try {
    await api('/api/downloads/crawls/' + encodeURIComponent(job.job_id), {
      method: 'DELETE', timeout: 30000
    });
    toast('采集任务已删除', 'success');
  } catch (err) {
    toast(errorMessage(err, '删除采集任务失败。'), 'error');
  }
  refreshCrawls();
}

function focusCrawlPanel() {
  var panel = byId('downloadCrawlPanel');
  if (panel) { scrollToNode(panel); }
}

/* 上限留空 = 不限（字段不传给后端）；填了才转成正整数。 */
function parseCrawlLimit(raw) {
  var text = String(raw === null || raw === undefined ? '' : raw).trim();
  if (!text) { return null; }
  var value = parseInt(text, 10);
  if (!isFinite(value) || value <= 0) { return null; }
  return value;
}

/* ---------- v0072：节流与重试（默认值只认后端 defaults，前端不写死数值） ---------- */
var CRAWL_TUNE_KEYS = ['page_delay_min', 'page_delay_max', 'item_delay_min',
  'item_delay_max', 'retry', 'play_retry'];
var CRAWL_TUNE_IDS = {
  page_delay_min: 'crawlTunePageDelayMin', page_delay_max: 'crawlTunePageDelayMax',
  item_delay_min: 'crawlTuneItemDelayMin', item_delay_max: 'crawlTuneItemDelayMax',
  retry: 'crawlTuneRetry', play_retry: 'crawlTunePlayRetry'
};
// 后端没给上下限时才用的兜底范围（不是字段预填值）
var CRAWL_LIMIT_FALLBACK = { delayMin: 0, delayMax: 60, retryMin: 1, retryMax: 5 };

function crawlNumberOrNull(raw) {
  var text = String(raw === null || raw === undefined ? '' : raw).trim();
  if (!text) { return null; }
  var value = Number(text);
  if (!isFinite(value)) { return null; }   // 填了字母就当没填
  return value;
}

function crawlNumberText(value) {
  if (value === null || value === undefined) { return null; }
  return String(Math.round(Number(value) * 100) / 100);
}

function crawlDefaultsOf(res) {
  var raw = res && res.defaults ? res.defaults : null;
  if (!raw || typeof raw !== 'object') { return null; }
  var out = {};
  CRAWL_TUNE_KEYS.concat(['delay_min_limit', 'delay_max_limit', 'retry_min', 'retry_max'])
    .forEach(function (key) { out[key] = crawlNumberOrNull(raw[key]); });
  return out;
}

function crawlTuneLimits() {
  var d = crawl.defaults || {};
  var limits = {
    delayMin: crawlNumberOrNull(d.delay_min_limit),
    delayMax: crawlNumberOrNull(d.delay_max_limit),
    retryMin: crawlNumberOrNull(d.retry_min),
    retryMax: crawlNumberOrNull(d.retry_max)
  };
  if (limits.delayMin === null) { limits.delayMin = CRAWL_LIMIT_FALLBACK.delayMin; }
  if (limits.delayMax === null) { limits.delayMax = CRAWL_LIMIT_FALLBACK.delayMax; }
  if (limits.retryMin === null) { limits.retryMin = CRAWL_LIMIT_FALLBACK.retryMin; }
  if (limits.retryMax === null) { limits.retryMax = CRAWL_LIMIT_FALLBACK.retryMax; }
  if (limits.delayMin > limits.delayMax) {
    var td = limits.delayMin; limits.delayMin = limits.delayMax; limits.delayMax = td;
  }
  if (limits.retryMin > limits.retryMax) {
    var tr = limits.retryMin; limits.retryMin = limits.retryMax; limits.retryMax = tr;
  }
  return limits;
}

function clampCrawlNumber(value, low, high) {
  if (value === null || value === undefined) { return null; }
  if (value < low) { return low; }
  if (value > high) { return high; }
  return value;
}

/* 收起折叠块时也要让人看见当前值：页 1.5–3 秒 · 条 0.4–1 秒 · 尝试 4/2 */
function crawlDelayText(min, max) {
  var a = crawlNumberText(min);
  var b = crawlNumberText(max);
  if (a === null && b === null) { return '默认'; }
  if (a !== null && b !== null) { return a + '–' + b + ' 秒'; }
  if (a !== null) { return '至少 ' + a + ' 秒'; }
  return '最多 ' + b + ' 秒';
}

function crawlRetryText(retry, playRetry) {
  var a = crawlNumberText(retry);
  var b = crawlNumberText(playRetry);
  if (a === null && b === null) { return '默认'; }
  return (a === null ? '默认' : a) + '/' + (b === null ? '默认' : b);
}

function crawlTuneBrief() {
  var v = crawlTuneValues();
  if (!v) { return ''; }
  return '页 ' + crawlDelayText(v.page_delay_min, v.page_delay_max) +
    ' · 条 ' + crawlDelayText(v.item_delay_min, v.item_delay_max) +
    ' · 尝试 ' + crawlRetryText(v.retry, v.play_retry);
}

function syncCrawlTuneBrief() {
  var ui = crawl.ui;
  if (!ui || !ui.tuneBrief) { return; }
  setText(ui.tuneBrief, crawlTuneBrief());
}

/* 六个框的最终取值：空 → 不发；字母 → 当没填；尝试次数取整；先按 limits 夹，
   再在 min>max 时静默对调（不报错，用户不必重填）。 */
function crawlTuneValues() {
  var ui = crawl.ui;
  if (!ui || !ui.tune) { return null; }
  var limits = crawlTuneLimits();
  var out = {};
  CRAWL_TUNE_KEYS.forEach(function (key) {
    var input = ui.tune[key];
    if (!input) { out[key] = null; return; }
    var value = crawlNumberOrNull(input.value);
    if (key === 'retry' || key === 'play_retry') {
      value = clampCrawlNumber(value, limits.retryMin, limits.retryMax);
      if (value !== null) { value = Math.floor(value); }
    } else {
      value = clampCrawlNumber(value, limits.delayMin, limits.delayMax);
    }
    out[key] = value;
  });
  var pairs = [['page_delay_min', 'page_delay_max'], ['item_delay_min', 'item_delay_max']];
  pairs.forEach(function (pair) {
    var low = out[pair[0]];
    var high = out[pair[1]];
    if (low !== null && high !== null && low > high) {
      out[pair[0]] = high;
      out[pair[1]] = low;
    }
  });
  return out;
}

/* 边界来自后端 limits，缺了就用兜底；顺带把范围写进提示文案 */
function syncCrawlTuneLimits() {
  var ui = crawl.ui;
  if (!ui || !ui.tune) { return; }
  var limits = crawlTuneLimits();
  CRAWL_TUNE_KEYS.forEach(function (key) {
    var input = ui.tune[key];
    if (!input) { return; }
    var isRetry = (key === 'retry' || key === 'play_retry');
    input.setAttribute('min', String(isRetry ? limits.retryMin : limits.delayMin));
    input.setAttribute('max', String(isRetry ? limits.retryMax : limits.delayMax));
    input.setAttribute('step', isRetry ? '1' : '0.1');
  });
  if (ui.tuneLimits) {
    setText(ui.tuneLimits, '可填范围：延迟 ' + crawlNumberText(limits.delayMin) + '–' +
      crawlNumberText(limits.delayMax) + ' 秒，尝试 ' + crawlNumberText(limits.retryMin) +
      '–' + crawlNumberText(limits.retryMax) + ' 次。改动只影响之后新提交的采集，' +
      '对已提交的任务不生效。');
  }
}

/* 只覆盖用户没手动改过的框；没拿到 defaults 就一律留空（提交时也不发这些字段） */
function applyCrawlDefaults() {
  var ui = crawl.ui;
  var defaults = crawl.defaults;
  if (!ui || !ui.tune || !defaults) { return; }
  CRAWL_TUNE_KEYS.forEach(function (key) {
    if (crawl.tuned[key]) { return; }
    var input = ui.tune[key];
    if (!input) { return; }
    var value = crawlNumberOrNull(defaults[key]);
    input.value = value === null ? '' : String(value);
  });
  syncCrawlTuneBrief();
}

function crawlTuneField(labelText, key) {
  var input = el('input', {
    className: 'crawl-tune-input',
    attrs: {
      type: 'number', autocomplete: 'off', placeholder: '用后端默认',
      'aria-label': labelText, id: CRAWL_TUNE_IDS[key]
    }
  });
  input.addEventListener('input', function () {
    crawl.tuned[key] = true;
    syncCrawlTuneBrief();
  });
  input.addEventListener('change', function () {
    crawl.tuned[key] = true;
    var limits = crawlTuneLimits();
    var isRetry = (key === 'retry' || key === 'play_retry');
    var value = crawlNumberOrNull(input.value);
    value = clampCrawlNumber(value, isRetry ? limits.retryMin : limits.delayMin,
      isRetry ? limits.retryMax : limits.delayMax);
    if (value !== null) {
      input.value = String(isRetry ? Math.floor(value) : value);
    }
    syncCrawlTuneBrief();
  });
  return input;
}

function buildCrawlTune() {
  var inputs = {};
  var brief = el('span', { className: 'crawl-tune-brief', text: '' });
  var limitsLine = el('p', { className: 'hint crawl-tune-limits', text: '' });
  function field(labelText, key) {
    inputs[key] = crawlTuneField(labelText, key);
    return inputs[key];
  }
  var delayRows = [
    ['页与页之间（秒）', 'page_delay_min', 'page_delay_max', '页与页之间最少秒数', '页与页之间最多秒数'],
    ['逐条取址间隔（秒）', 'item_delay_min', 'item_delay_max', '逐条取址最少秒数', '逐条取址最多秒数']
  ];
  var rows = delayRows.map(function (row) {
    return el('div', { className: 'crawl-tune-row' }, [
      el('span', { className: 'crawl-tune-label', text: row[0] }),
      el('span', { className: 'crawl-tune-pair' }, [
        field(row[3], row[1]),
        el('span', { className: 'crawl-tune-sep', attrs: { 'aria-hidden': 'true' }, text: '~' }),
        field(row[4], row[2])
      ])
    ]);
  });
  var retryRow = el('div', { className: 'crawl-tune-row crawl-tune-pairrow' }, [
    el('label', { className: 'crawl-tune-field' }, [
      el('span', { className: 'crawl-tune-label', text: '页面尝试次数' }),
      field('页面尝试次数', 'retry')
    ]),
    el('label', { className: 'crawl-tune-field' }, [
      el('span', { className: 'crawl-tune-label', text: '播放页尝试次数' }),
      field('播放页尝试次数', 'play_retry')
    ])
  ]);
  var node = el('details', {
    className: 'advanced crawl-tune', attrs: { id: 'crawlTuneDetails' }
  }, [
    el('summary', { className: 'crawl-tune-summary' }, [
      el('span', { className: 'crawl-tune-title', text: '节流与重试' }),
      brief
    ]),
    el('div', { className: 'crawl-tune-body' }, rows.concat([retryRow,
      el('p', { className: 'hint', text: '数值越大越不容易被站点限流；关掉「逐条获取真实播放地址」时，逐条取址间隔不生效；尝试次数指单个页面最多试抓几次（含第一次），填 1 就是失败即止。' }),
      limitsLine]))
  ]);
  return { node: node, inputs: inputs, brief: brief, limits: limitsLine };
}

/* 「批量采集」弹窗：地址不预填示例，范围默认整站全部分类。
   quickBtn 保留旧的单页即时解析入口（/api/downloads/catalog）。 */
function openCrawlModal() {
  crawl.tuned = {};   // 每次开弹窗重算「用户改过哪些框」
  var urlInput = el('input', {
    attrs: {
      type: 'text', autocomplete: 'off', spellcheck: 'false',
      placeholder: '粘贴站点根地址，或某个分类页地址'
    }
  });
  var siteRadio = el('input', {
    attrs: { type: 'radio', name: 'crawlScope', value: 'site' }
  });
  siteRadio.checked = true;
  var categoryRadio = el('input', {
    attrs: { type: 'radio', name: 'crawlScope', value: 'category' }
  });
  var resolveInput = el('input', { attrs: { type: 'checkbox' } });
  resolveInput.checked = true;
  var serialInput = el('input', { attrs: { type: 'checkbox' } });
  serialInput.checked = crawl.serial !== false;
  var pagesInput = el('input', {
    attrs: { type: 'number', min: '1', step: '1', placeholder: '不限',
             autocomplete: 'off' }
  });
  var itemsInput = el('input', {
    attrs: { type: 'number', min: '1', step: '1', placeholder: '不限',
             autocomplete: 'off' }
  });
  var startBtn = el('button', {
    className: 'btn btn-primary', attrs: { type: 'button' }, text: '后台采集',
    on: { click: function () { startCrawl(); } }
  });
  var quickBtn = el('button', {
    className: 'btn btn-link btn-sm', attrs: { type: 'button' },
    text: '只导这一页（即时解析）',
    on: { click: function () { closeModal(true); openCatalogImportModal(); } }
  });
  var status = el('p', { className: 'muted', attrs: { role: 'status' }, text: '' });
  hide(status);
  var error = el('p', { className: 'field-error', attrs: { role: 'alert' }, text: '' });
  hide(error);
  var scopeField = el('div', { className: 'field' }, [
    el('span', { className: 'field-label', text: '采集范围' }),
    el('div', { className: 'crawl-scope',
                attrs: { role: 'radiogroup', 'aria-label': '采集范围' } }, [
      el('label', { className: 'check' }, [siteRadio, el('span', { text: '整站全部分类' })]),
      el('label', { className: 'check' }, [categoryRadio, el('span', { text: '只采这一个分类' })])
    ]),
    el('p', { className: 'hint', text: '填站点根地址就选「整站全部分类」；填的是某个分类页就选「只采这一个分类」。' })
  ]);
  var limitsField = el('div', { className: 'field' }, [
    el('label', { text: '页数上限（每个分类）' }), pagesInput
  ]);
  var itemsField = el('div', { className: 'field' }, [
    el('label', { text: '条数上限' }), itemsInput
  ]);
  var capsHint = el('p', { className: 'hint', text: '两个上限都留空表示不限；填了就按这个数量截断。' +
    '「逐条获取真实播放地址」关掉之后条目里不会带可下载地址；「组内串行」是导入为下载组之后的下载方式。' });
  var flagsField = el('div', { className: 'field field-wide crawl-flags' }, [
    el('label', { className: 'check' }, [resolveInput,
      el('span', { text: '逐条获取真实播放地址' })]),
    el('label', { className: 'check' }, [serialInput,
      el('span', { text: '组内串行下载（一次只下一个）' })])
  ]);
  var tune = buildCrawlTune();   // v0072：折叠的「节流与重试」区块
  var body = el('div', {}, [
    el('div', { className: 'field' }, [el('label', { text: '站点地址' }), urlInput]),
    scopeField,
    el('div', { className: 'form-grid' }, [limitsField, itemsField]),
    capsHint,
    flagsField,
    tune.node,
    status, error,
    el('p', { className: 'hint', text: '先取站点的所有分类，再逐个分类翻页取全部条目，每条再取一次真实播放地址。' +
      '任务在后台进行，这个窗口和浏览器页面都能关掉；采集不会自动开始下载，' +
      '采完后按分类导入才会进下载队列。' })
  ]);
  var closeBtn = el('button', {
    className: 'btn btn-ghost', attrs: { type: 'button' }, text: '关闭',
    on: { click: function () { closeModal(true); } }
  });
  var modal = openModal({
    title: '批量采集',
    subtitle: '整站或单个分类在后台采完，再按分类导入下载',
    size: 'lg',
    body: body,
    footer: { left: [quickBtn], right: [closeBtn, startBtn] },
    initialFocus: urlInput,
    onClose: function () { crawl.ui = null; }
  });
  urlInput.addEventListener('keydown', function (event) {
    if (event.key === 'Enter') { event.preventDefault(); startCrawl(); }
  });
  crawl.ui = {
    urlInput: urlInput, siteRadio: siteRadio, categoryRadio: categoryRadio,
    resolveInput: resolveInput, serialInput: serialInput,
    pagesInput: pagesInput, itemsInput: itemsInput,
    startBtn: startBtn, status: status, error: error, modal: modal,
    tune: tune.inputs, tuneBrief: tune.brief, tuneLimits: tune.limits,
    tuneDetails: tune.node
  };
  syncCrawlTuneLimits();
  applyCrawlDefaults();
  syncCrawlTuneBrief();   // 后端没给 defaults 时，标题摘要也要写「默认」
}

async function startCrawl() {
  var ui = crawl.ui;
  if (!ui || crawl.submitting) { return; }
  var url = String(ui.urlInput.value || '').trim();
  if (!url) {
    setText(ui.error, '请先填写站点地址。');
    show(ui.error);
    return;
  }
  hide(ui.error);
  var body = {
    url: url,
    scope: ui.categoryRadio.checked ? 'category' : 'site',
    categories: null,
    resolve: !!ui.resolveInput.checked
  };
  var pages = parseCrawlLimit(ui.pagesInput.value);
  if (pages !== null) { body.max_pages = pages; }
  var maxItems = parseCrawlLimit(ui.itemsInput.value);
  if (maxItems !== null) { body.max_items = maxItems; }
  var tune = crawlTuneValues();   // 空的框不进 body，让后端用默认值
  if (tune) {
    CRAWL_TUNE_KEYS.forEach(function (key) {
      if (tune[key] !== null && tune[key] !== undefined) { body[key] = tune[key]; }
    });
  }
  crawl.serial = !!ui.serialInput.checked;
  crawl.submitting = true;
  setBusy(ui.startBtn, true, '提交中…');
  setText(ui.status, '正在把采集任务交给后台…');
  show(ui.status);
  try {
    var res = await api('/api/downloads/crawls',
      { method: 'POST', body: body, timeout: 30000 });
    if (res && res.job) { mergeCrawlJob(res.job); }
    toast('已开始后台采集，可关闭此窗口', 'success');
    closeModal(true);
    refreshCrawls();
    focusCrawlPanel();   // 提交完直接跳到采集任务区，不在这里等它跑完
  } catch (err) {
    setText(ui.status, '');
    hide(ui.status);
    setText(ui.error, errorMessage(err, '提交采集任务失败。'));
    show(ui.error);
  } finally {
    crawl.submitting = false;
    setBusy(ui.startBtn, false);
  }
}

/* 「查看条目」：走后端分页，每页沿用 CATALOG_PAGE_SIZE 条，
   42 个分类、上万条的量级也不会一次拉满。 */
function crawlItemKey(item, index) {
  if (item && item.seq !== undefined && item.seq !== null) {
    return 's' + String(item.seq);
  }
  if (item && item.item_id) { return 'i' + String(item.item_id); }
  return 'p' + crawlItems.page + '-' + index;
}

/* v0074：分类清单接口——数量是库里 GROUP BY 出来的真实数。
   以前只能一页页读条目自己聚合，翻到上限就截断，几十个分类根本数不全。 */
async function fetchCrawlCategories(jobId) {
  var res = await api('/api/downloads/crawls/' + encodeURIComponent(jobId) +
    '/categories', { timeout: 30000 });
  return {
    cats: (res && Array.isArray(res.categories)) ? res.categories : [],
    totals: (res && res.totals && typeof res.totals === 'object')
      ? res.totals : null
  };
}

/* 分类行 → 界面用的几个数（后端字段一次给全，这里只做兜底与换算）。 */
function crawlCatTotal(cat) { return Number(cat && cat.total) || 0; }
function crawlCatReady(cat) { return Number(cat && cat.with_media) || 0; }
function crawlCatFailed(cat) { return Number(cat && cat.failed) || 0; }
function crawlCatLabel(cat) {
  return String((cat && (cat.label || cat.category_name || cat.category_key))
    || '未命名分类');
}
/* 一条分类的说明：可下载多少、共多少、有几条没取到地址。 */
function crawlCatCountText(cat) {
  var total = crawlCatTotal(cat);
  var ready = crawlCatReady(cat);
  if (!total) { return '还没采到条目'; }
  var parts = [];
  parts.push(ready ? ('可下载 ' + fmtInt(ready) + ' 条') : '没有可下载地址');
  parts.push('共 ' + fmtInt(total) + ' 条');
  var failed = crawlCatFailed(cat);
  if (failed) { parts.push('失败 ' + fmtInt(failed) + ' 条'); }
  return parts.join(' · ');
}

function openCrawlItemsModal(job) {
  if (!job || !job.job_id) { return; }
  crawlItems.jobId = String(job.job_id);
  crawlItems.job = job;            // 列表会刷新，这里留个引用给「下载这个分类」用
  crawlItems.items = [];
  crawlItems.total = 0;
  crawlItems.page = 1;
  crawlItems.selected = {};
  crawlItems.loading = false;
  crawlItems.cats = [];
  crawlItems.categoryKey = '';
  crawlItems.totals = null;
  var selectAll = el('input', {
    attrs: { type: 'checkbox', 'aria-label': '全选本页可下载条目' }
  });
  selectAll.addEventListener('change', function () {
    var pick = !!selectAll.checked;
    crawlItems.items.forEach(function (item, index) {
      if (item && item.media_url) {
        crawlItems.selected[crawlItemKey(item, index)] = pick ? item : null;
      }
    });
    renderCrawlItemRows();
  });
  var tbody = el('tbody');
  var table = el('table', { className: 'data-table' }, [
    el('thead', {}, [el('tr', {}, [
      el('th', { attrs: { scope: 'col' } }, [selectAll]),
      el('th', { text: '标题', attrs: { scope: 'col' } }),
      el('th', { text: '所属分类', attrs: { scope: 'col' } }),
      el('th', { text: '状态', attrs: { scope: 'col' } })
    ])]),
    tbody
  ]);
  var tableWrap = el('div', { className: 'table-wrap catalog-table-wrap' }, [table]);
  hide(tableWrap);
  var empty = el('div', { className: 'state-box state-empty',
                          text: '这个任务还没有采集到条目。' });
  hide(empty);
  var loading = el('div', { className: 'state-box', text: '正在读取条目…' });
  hide(loading);
  var error = el('p', { className: 'field-error', attrs: { role: 'alert' }, text: '' });
  hide(error);
  // v0074：分类条（点一下只看这个分类；数量直接来自后端清单）
  var catBar = el('div', { className: 'crawl-cats-bar' });
  hide(catBar);
  var catNote = el('p', { className: 'hint crawl-cats-note', text: '' });
  hide(catNote);
  var catFocus = el('div', { className: 'crawl-cat-focus' });
  hide(catFocus);
  var prevBtn = el('button', { className: 'btn btn-link btn-sm',
    attrs: { type: 'button' }, text: '上一页',
    on: { click: function () {
      if (crawlItems.page > 1) { loadCrawlItems(crawlItems.page - 1); }
    } } });
  var nextBtn = el('button', { className: 'btn btn-link btn-sm',
    attrs: { type: 'button' }, text: '下一页',
    on: { click: function () {
      if (crawlItems.page < crawlItemsTotalPages()) { loadCrawlItems(crawlItems.page + 1); }
    } } });
  var pageInfo = el('span', { className: 'muted', text: '' });
  var pager = el('div', { className: 'catalog-pager' }, [prevBtn, pageInfo, nextBtn]);
  hide(pager);
  var pickedHint = el('span', { className: 'muted crawl-picked', text: '' });
  var importBtn = el('button', { className: 'btn btn-primary',
    attrs: { type: 'button', disabled: true }, text: '按已选分类导入…',
    on: { click: function () { openCrawlImportModal(job, crawlSelectedCategoryKeys()); } } });
  var closeBtn = el('button', { className: 'btn btn-ghost',
    attrs: { type: 'button' }, text: '关闭',
    on: { click: function () { closeModal(true); } } });
  var head = el('div', { className: 'crawl-items-head' }, [pickedHint, importBtn]);
  var body = el('div', {}, [loading, catBar, catNote, catFocus, tableWrap,
                            empty, pager, error, head]);
  var modal = openModal({
    title: '采集条目',
    subtitle: String(job.url || ''),
    size: 'xl',
    body: body,
    footer: { right: [closeBtn] },
    onClose: function () { crawlItems.ui = null; }
  });
  crawlItems.ui = {
    selectAll: selectAll, tbody: tbody, tableWrap: tableWrap, empty: empty,
    loading: loading, error: error, pager: pager, prevBtn: prevBtn,
    nextBtn: nextBtn, pageInfo: pageInfo, importBtn: importBtn,
    pickedHint: pickedHint, modal: modal,
    catBar: catBar, catNote: catNote, catFocus: catFocus
  };
  loadCrawlCategories(job);
  loadCrawlItems(1);
}

/* 分类条：一个「全部」+ 每个分类一个 chip（0 条的置灰但仍列出，看得见进度）。 */
function renderCrawlCatBar() {
  var ui = crawlItems.ui;
  if (!ui || !ui.catBar) { return; }
  clear(ui.catBar);
  var cats = crawlItems.cats || [];
  setHidden(ui.catBar, cats.length === 0);
  if (cats.length) {
    ui.catBar.appendChild(crawlCatChip({ category_key: '', label: '全部' },
                                       crawlItems.categoryKey === '', true));
    cats.forEach(function (cat) {
      ui.catBar.appendChild(crawlCatChip(cat,
                                         crawlItems.categoryKey === cat.category_key,
                                         crawlCatTotal(cat) > 0));
    });
  }
  renderCrawlCatFocus();
}

function crawlCatChip(cat, active, clickable) {
  var key = String((cat && cat.category_key) || '');
  var label = key ? crawlCatLabel(cat) : '全部';
  var count = key ? crawlCatTotal(cat) : crawlCatsItems();
  var disabled = !active && !clickable;
  var title = key ? crawlCatCountText(cat) : '看这个任务的全部条目';
  return el('button', {
    className: 'crawl-cat-chip' + (active ? ' is-active' : '') +
      (disabled ? ' is-empty' : ''),
    attrs: { type: 'button', disabled: disabled, title: title,
             'aria-pressed': active ? 'true' : 'false' },
    dataset: { crawlCatKey: key },
    on: { click: function () { selectCrawlCategory(key); } }
  }, [
    el('span', { className: 'crawl-cat-chip-name', text: label }),
    el('span', { className: 'crawl-cat-chip-count', text: fmtInt(count) })
  ]);
}

function crawlCatsItems() {
  var totals = crawlItems.totals;
  if (totals && totals.items !== undefined && totals.items !== null) {
    return Number(totals.items) || 0;
  }
  var sum = 0;
  (crawlItems.cats || []).forEach(function (cat) { sum += crawlCatTotal(cat); });
  return sum;
}

/* 选中某个分类 = 只看它的条目；「全部」传空串。跨页勾选不清空（键是 seq）。 */
function selectCrawlCategory(key) {
  var next = String(key || '');
  if (crawlItems.categoryKey === next) { return; }
  crawlItems.categoryKey = next;
  crawlItems.items = [];
  crawlItems.total = 0;
  renderCrawlCatBar();
  if (crawlItems.loading) { crawlItems.pendingPage = 1; return; }
  loadCrawlItems(1);
}

/* 分类条下面那一行：看某个分类时给「下载这个分类」，看全部时只报总数。 */
function renderCrawlCatFocus() {
  var ui = crawlItems.ui;
  if (!ui || !ui.catFocus) { return; }
  clear(ui.catFocus);
  var key = crawlItems.categoryKey;
  var totals = crawlItems.totals;
  if (!key) {
    var cats = crawlItems.cats || [];
    if (!cats.length && !totals) { setHidden(ui.catFocus, true); return; }
    var parts = [];
    if (totals) {
      parts.push(fmtInt(Number(totals.categories) || 0) + ' 个分类');
      if (Number(totals.harvested) < Number(totals.categories)) {
        parts.push('已采到 ' + fmtInt(Number(totals.harvested) || 0) + ' 个');
      }
      parts.push('共 ' + fmtInt(Number(totals.items) || 0) + ' 条');
      parts.push('可下载 ' + fmtInt(Number(totals.with_media) || 0) + ' 条');
    } else {
      parts.push(cats.length + ' 个分类 · 共 ' + fmtInt(crawlCatsItems()) + ' 条');
    }
    ui.catFocus.appendChild(el('span', { className: 'muted', text: parts.join(' · ') }));
    setHidden(ui.catFocus, false);
    return;
  }
  var cat = null;
  (crawlItems.cats || []).forEach(function (row) {
    if (String(row.category_key) === key) { cat = row; }
  });
  if (!cat) { setHidden(ui.catFocus, true); return; }
  var ready = crawlCatReady(cat);
  ui.catFocus.appendChild(el('span', {
    className: 'crawl-cat-focus-name', text: crawlCatLabel(cat)
  }));
  ui.catFocus.appendChild(el('span', {
    className: 'muted', text: crawlCatCountText(cat)
  }));
  ui.catFocus.appendChild(el('button', {
    className: 'btn btn-primary btn-sm',
    attrs: { type: 'button', disabled: ready <= 0,
             title: ready > 0 ? '把这个分类的条目导入下载队列' : '这个分类还没有可下载地址' },
    text: '下载这个分类',
    on: { click: function () {
      openCrawlImportModalFromItems([{ category_key: cat.category_key }]);
    } }
  }));
  // v0075：这个分类已经导入过没有？导过的话在这里取消 / 删掉已下载的内容
  ui.catFocus.appendChild(el('button', {
    className: 'btn btn-ghost btn-sm',
    attrs: { type: 'button', title: '看这个分类导入过的下载组，可整组取消或删除已下载内容' },
    text: '管理这个分类的下载',
    on: { click: function () { openCrawlDownloadsModal(cat); } }
  }));
  setHidden(ui.catFocus, false);
}

async function loadCrawlCategories(job) {
  if (!crawlItems.ui) { return; }
  try {
    var data = await fetchCrawlCategories(crawlItems.jobId);
    if (!crawlItems.ui) { return; }        // 等清单的时候窗口被关了
    crawlItems.cats = data.cats || [];
    crawlItems.totals = data.totals;
    renderCrawlCatBar();
  } catch (err) {
    if (!crawlItems.ui) { return; }
    setText(crawlItems.ui.catNote,
      '分类清单没读到：' + errorMessage(err, '未知错误') + '（条目照常可以看）');
    setHidden(crawlItems.ui.catNote, false);
  }
}

function crawlItemsTotalPages() {
  var size = crawlItems.pageSize || CRAWL_PAGE_SIZE;
  return Math.max(1, Math.ceil((Number(crawlItems.total) || 0) / size));
}

/* 状态只有两种：已取到地址 / 未取到；未取到时把后端给的 error 放进 title。 */
function crawlItemStatusCell(item) {
  if (item && item.media_url) {
    var kind = item.media_kind ? (KIND_LABEL[item.media_kind] || String(item.media_kind)) : '';
    var kids = [el('span', { className: 'badge badge-green', text: '已取到地址' })];
    if (kind) { kids.push(el('span', { className: 'crawl-item-kind', text: kind })); }
    return el('div', { className: 'crawl-item-status' }, kids);
  }
  var error = item && item.error ? String(item.error) : '';
  return el('div', { className: 'crawl-item-status', attrs: { title: error } }, [
    el('span', { className: 'badge badge-gray', text: '未取到' })
  ]);
}

function renderCrawlItemRows() {
  var ui = crawlItems.ui;
  if (!ui || !ui.tbody) { return; }
  clear(ui.tbody);
  crawlItems.items.forEach(function (item, index) {
    var key = crawlItemKey(item, index);
    var downloadable = !!(item && item.media_url);
    var box = el('input', {
      attrs: {
        type: 'checkbox',
        'aria-label': '选择 ' + ((item && item.title) || '这条条目'),
        disabled: !downloadable
      }
    });
    box.checked = downloadable && !!crawlItems.selected[key];
    box.addEventListener('change', function () {
      crawlItems.selected[key] = (box.checked && downloadable) ? item : null;
      syncCrawlItemsSelection();
    });
    var cat = (item && item.category_name) || (item && item.category_key) || '—';
    ui.tbody.appendChild(el('tr', {
      className: 'crawl-item-row' + (downloadable ? '' : ' catalog-row-unresolved')
    }, [
      el('td', {}, [box]),
      el('td', {
        className: 'catalog-row-title',
        text: (item && item.title) || '未命名',
        attrs: { title: (item && item.detail_url) || '' }
      }),
      el('td', { className: 'crawl-item-cat', text: cat }),
      el('td', {}, [crawlItemStatusCell(item)])
    ]));
  });
  syncCrawlItemsSelection();
}

function crawlPickedItems() {
  var out = [];
  Object.keys(crawlItems.selected).forEach(function (key) {
    if (crawlItems.selected[key]) { out.push(crawlItems.selected[key]); }
  });
  return out;
}

/* 勾选的条目 → 它们所属分类的 key（去重，按出现顺序）。 */
function crawlSelectedCategoryKeys() {
  var keys = [];
  crawlPickedItems().forEach(function (item) {
    var key = item && item.category_key ? String(item.category_key) : '';
    if (key && keys.indexOf(key) === -1) { keys.push(key); }
  });
  return keys;
}

function syncCrawlItemsSelection() {
  var ui = crawlItems.ui;
  if (!ui) { return; }
  var pageReady = 0;
  var pagePicked = 0;
  crawlItems.items.forEach(function (item, index) {
    if (!item || !item.media_url) { return; }
    pageReady += 1;
    if (crawlItems.selected[crawlItemKey(item, index)]) { pagePicked += 1; }
  });
  if (ui.selectAll) {
    ui.selectAll.checked = pageReady > 0 && pagePicked === pageReady;
    ui.selectAll.indeterminate = pagePicked > 0 && pagePicked < pageReady;
  }
  var picked = crawlPickedItems().length;
  var keys = crawlSelectedCategoryKeys();
  setText(ui.pickedHint, picked
    ? ('已选 ' + picked + ' 条 · 涉及 ' + keys.length + ' 个分类') : '');
  if (ui.importBtn) { ui.importBtn.disabled = keys.length === 0; }
}

function syncCrawlItemsPager() {
  var ui = crawlItems.ui;
  if (!ui) { return; }
  var totalPages = crawlItemsTotalPages();
  setText(ui.pageInfo, '第 ' + crawlItems.page + '/' + totalPages + ' 页 · 共 ' +
    fmtInt(crawlItems.total) + ' 条');
  if (ui.prevBtn) { ui.prevBtn.disabled = crawlItems.page <= 1; }
  if (ui.nextBtn) { ui.nextBtn.disabled = crawlItems.page >= totalPages; }
  setHidden(ui.pager, Number(crawlItems.total) <= crawlItems.pageSize);
  setHidden(ui.tableWrap, crawlItems.items.length === 0);
  setHidden(ui.empty, crawlItems.items.length > 0);
  if (ui.empty && crawlItems.categoryKey) {
    setText(ui.empty, '这个分类还没有条目。');
  } else if (ui.empty) {
    setText(ui.empty, '这个任务还没有采集到条目。');
  }
}

async function loadCrawlItems(page) {
  var ui = crawlItems.ui;
  if (!ui || crawlItems.loading) { return; }
  var target = Math.max(1, Number(page) || 1);
  crawlItems.loading = true;
  setHidden(ui.loading, false);
  setHidden(ui.error, true);
  var query = '?page=' + target + '&page_size=' +
    (crawlItems.pageSize || CRAWL_PAGE_SIZE);
  if (crawlItems.categoryKey) {
    query += '&category_key=' + encodeURIComponent(crawlItems.categoryKey);
  }
  try {
    var res = await api('/api/downloads/crawls/' +
      encodeURIComponent(crawlItems.jobId) + '/items' + query,
      { timeout: 30000 });
    crawlItems.items = (res && Array.isArray(res.items)) ? res.items : [];
    crawlItems.total = Number(res && res.total) || crawlItems.items.length;
    crawlItems.page = Number(res && res.page) || target;
    crawlItems.pageSize = Number(res && res.page_size) || CRAWL_PAGE_SIZE;
    renderCrawlItemRows();
    syncCrawlItemsPager();
  } catch (err) {
    setText(ui.error, errorMessage(err, '读取采集条目失败。'));
    setHidden(ui.error, false);
  } finally {
    crawlItems.loading = false;
    setHidden(ui.loading, true);
    // 请求在跑的时候点了别的分类：这一趟的结果已经过期，补拉一次新分类的
    if (crawlItems.pendingPage && crawlItems.ui) {
      var pending = crawlItems.pendingPage;
      crawlItems.pendingPage = 0;
      loadCrawlItems(pending);
    }
  }
}

/* 从条目弹窗跳进导入弹窗：弹窗系统不叠窗，这里先把勾选状态收好再换窗。 */
function openCrawlImportModalFromItems(presetCats) {
  var job = crawlItems.job || crawlJobById(crawlItems.jobId);
  if (!job) { return; }
  var keys = [];
  (presetCats || []).forEach(function (cat) {
    var key = cat && cat.category_key ? String(cat.category_key) : '';
    if (key && keys.indexOf(key) === -1) { keys.push(key); }
  });
  openCrawlImportModal(job, keys);
}

/* v0075：某个采集分类导入过的下载组（按来源过滤）。
   一个分类可能分了几批（超过一批上限就拆组），所以这里是列表不是单个。 */
var crawlDownloads = { jobId: '', categoryKey: '', ui: null };

async function openCrawlDownloadsModal(cat) {
  if (!cat || !cat.category_key || !crawlItems.jobId) { return; }
  crawlDownloads.jobId = crawlItems.jobId;
  crawlDownloads.categoryKey = String(cat.category_key);
  var loading = el('div', { className: 'state-box', text: '正在读取下载组…' });
  var empty = el('div', { className: 'state-box state-empty',
                          text: '这个分类还没有导入过下载。' });
  hide(empty);
  var error = el('p', { className: 'field-error', attrs: { role: 'alert' },
                        text: '' });
  hide(error);
  var rowsHost = el('div', { className: 'crawl-dl-groups' });
  var closeBtn = el('button', { className: 'btn btn-ghost',
    attrs: { type: 'button' }, text: '关闭',
    on: { click: function () { closeModal(true); } } });
  var body = el('div', {}, [
    el('p', { className: 'hint', text: '下面是「' + crawlCatLabel(cat)
      + '」导入过的下载组。整组可以取消未完成的下载，也可以把已下载的文件删掉。' }),
    loading, error, empty, rowsHost
  ]);
  var modal = openModal({
    title: '这个分类的下载',
    subtitle: crawlCatCountText(cat),
    size: 'lg',
    body: body,
    footer: { right: [closeBtn] },
    onClose: function () { crawlDownloads.ui = null; }
  });
  crawlDownloads.ui = { loading: loading, error: error, empty: empty,
                        rowsHost: rowsHost, modal: modal };
  try {
    var res = await api('/api/downloads/groups?crawl_job_id=' +
      encodeURIComponent(crawlDownloads.jobId) + '&category_key=' +
      encodeURIComponent(crawlDownloads.categoryKey), { timeout: 30000 });
    if (!crawlDownloads.ui) { return; }
    var groups = (res && Array.isArray(res.groups)) ? res.groups : [];
    setHidden(loading, true);
    setHidden(empty, groups.length > 0);
    groups.forEach(function (group) {
      crawlDownloads.ui.rowsHost.appendChild(renderCrawlGroupRow(group));
    });
  } catch (err) {
    if (!crawlDownloads.ui) { return; }
    setHidden(loading, true);
    setText(error, errorMessage(err, '读取下载组失败。'));
    setHidden(error, false);
  }
}

function renderCrawlGroupRow(group) {
  var total = Number(group.total) || 0;
  var finished = Number(group.finished) || 0;
  var counts = group.counts && typeof group.counts === 'object'
    ? group.counts : {};
  var pending = Math.max(0, total - finished);
  var failed = (Number(counts.failed) || 0) + (Number(counts.cancelled) || 0);
  var meta = ['共 ' + fmtInt(total) + ' 个下载',
    '已结束 ' + fmtInt(finished)];
  if (pending) { meta.push('未结束 ' + fmtInt(pending)); }
  if (failed) { meta.push('失败/取消 ' + fmtInt(failed)); }
  var actions = el('div', { className: 'crawl-dl-group-actions' });
  if (pending) {
    actions.appendChild(actionButton('取消未完成的', 'btn-ghost', function () {
      return groupAction(group.group_id, 'cancel');
    }));
  }
  actions.appendChild(actionButton('删除本组内容', 'btn-danger-ghost', function () {
    confirmPurgeGroup(group);
  }));
  return el('div', { className: 'crawl-dl-group' }, [
    el('div', { className: 'crawl-dl-group-info' }, [
      el('div', { className: 'crawl-dl-group-title',
                  text: group.title || group.group_id }),
      el('div', { className: 'muted crawl-dl-group-meta', text: meta.join(' · ') })
    ]),
    actions
  ]);
}

function crawlJobById(jobId) {
  var found = null;
  crawl.jobs.forEach(function (job) {
    if (job && String(job.job_id) === String(jobId)) { found = job; }
  });
  return found;
}

var crawlImport = {
  jobId: '', cats: [], totals: null, onlyReady: false,
  checked: {}, submitting: false, ui: null
};

/* 全选 / 清空 / 只看有货：三个小按钮，分类多的时候省得一个个点。 */
function crawlPickableCats() {
  var out = [];
  ((crawlImport.cats) || []).forEach(function (cat) {
    if (crawlCatReady(cat) > 0) { out.push(cat); }
  });
  return out;
}

function crawlVisibleCats() {
  var cats = crawlImport.cats || [];
  if (!crawlImport.onlyReady) { return cats; }
  return crawlPickableCats();
}

function crawlImportCheckedKeys() {
  var keys = [];
  (crawlImport.cats || []).forEach(function (cat) {
    if (crawlImport.checked[cat.category_key] && crawlCatReady(cat) > 0) {
      keys.push(cat.category_key);
    }
  });
  return keys;
}

function syncCrawlImportSummary() {
  var ui = crawlImport.ui;
  if (!ui) { return; }
  var keys = crawlImportCheckedKeys();
  var ready = 0;
  (crawlImport.cats || []).forEach(function (cat) {
    if (crawlImport.checked[cat.category_key]) { ready += crawlCatReady(cat); }
  });
  setText(ui.summary, keys.length
    ? ('将建 ' + keys.length + ' 个下载组 · 约 ' + fmtInt(ready) + ' 条') : '');
  if (ui.importBtn && !crawlImport.submitting) {
    ui.importBtn.disabled = keys.length === 0;
  }
}

function renderCrawlCatRows() {
  var ui = crawlImport.ui;
  if (!ui) { return; }
  var rows = crawlVisibleCats();
  clear(ui.rowsHost);
  setHidden(ui.loading, true);
  setHidden(ui.empty, rows.length > 0);
  setHidden(ui.rowsHost, rows.length === 0);
  rows.forEach(function (cat) {
    var key = String(cat.category_key);
    var ready = crawlCatReady(cat);
    var box = el('input', {
      attrs: { type: 'checkbox', 'aria-label': '导入分类 ' + crawlCatLabel(cat) }
    });
    box.checked = !!crawlImport.checked[key];
    box.disabled = ready <= 0;
    box.addEventListener('change', function () {
      crawlImport.checked[key] = !!(box.checked && ready > 0);
      syncCrawlImportSummary();
    });
    var kids = [
      box,
      el('span', { className: 'crawl-cat-name', text: crawlCatLabel(cat) }),
      el('span', { className: 'muted crawl-cat-count',
                   text: crawlCatCountText(cat) })
    ];
    if (ready > 0) {
      // 弹窗里也能一眼挑单个分类：勾上它就只剩它，省得先「清空」再勾
      kids.push(el('button', {
        className: 'btn btn-link btn-sm crawl-cat-only',
        attrs: { type: 'button', title: '只导入这个分类' },
        text: '只下这个',
        on: { click: function () {
          crawlImport.checked = {};
          crawlImport.checked[key] = true;
          renderCrawlCatRows();
        } }
      }));
    }
    ui.rowsHost.appendChild(el('label', {
      className: 'crawl-cat' + (ready > 0 ? '' : ' crawl-cat-empty')
    }, kids));
  });
  setText(ui.note, crawlCatNote());
  setHidden(ui.note, !crawlCatNote());
  syncCrawlImportSummary();
}

/* 顶部那行总账：分类数 / 已采到几个 / 条数 / 可下载条数。 */
function crawlCatNote() {
  var totals = crawlImport.totals;
  var cats = crawlImport.cats || [];
  if (!cats.length) { return ''; }
  if (!totals) {
    return '共 ' + cats.length + ' 个分类。';
  }
  var parts = [fmtInt(Number(totals.categories) || cats.length) + ' 个分类'];
  var harvested = Number(totals.harvested) || 0;
  if (harvested < Number(totals.categories)) {
    parts.push('已采到条目 ' + fmtInt(harvested) + ' 个');
  }
  parts.push('共 ' + fmtInt(Number(totals.items) || 0) + ' 条');
  parts.push('可下载 ' + fmtInt(Number(totals.with_media) || 0) + ' 条');
  var failed = Number(totals.failed) || 0;
  if (failed) { parts.push('未取到地址 ' + fmtInt(failed) + ' 条'); }
  parts.push('数量按库里已入库的条目统计');
  return parts.join(' · ');
}

/* 「按分类导入」：默认勾所有有可下载地址的分类；
   从「查看条目」里带 presetKeys 进来时只勾那些分类。 */
async function openCrawlImportModal(job, presetKeys) {
  if (!job || !job.job_id) { return; }
  var prefixInput = el('input', {
    attrs: { type: 'text', autocomplete: 'off', spellcheck: 'false',
             placeholder: '留空即不加前缀' }
  });
  var serialInput = el('input', { attrs: { type: 'checkbox' } });
  serialInput.checked = crawl.serial !== false;
  var importBtn = el('button', {
    className: 'btn btn-primary', attrs: { type: 'button', disabled: true },
    text: '导入为下载组',
    on: { click: function () { submitCrawlImport(job); } }
  });
  var closeBtn = el('button', { className: 'btn btn-ghost',
    attrs: { type: 'button' }, text: '关闭',
    on: { click: function () { closeModal(true); } } });
  var summary = el('span', { className: 'muted crawl-import-summary', text: '' });
  var loading = el('div', { className: 'state-box', text: '正在读取分类…' });
  var empty = el('div', { className: 'state-box state-empty',
                          text: '这个任务还没有采集到条目。' });
  hide(empty);
  var error = el('p', { className: 'field-error', attrs: { role: 'alert' }, text: '' });
  hide(error);
  var note = el('p', { className: 'hint crawl-agg-note', text: '' });
  hide(note);
  // 分类多的时候（真站 42 类）先只看有货的，勾起来省事
  var onlyReadyInput = el('input', { attrs: { type: 'checkbox' } });
  onlyReadyInput.checked = false;
  onlyReadyInput.addEventListener('change', function () {
    crawlImport.onlyReady = !!onlyReadyInput.checked;
    renderCrawlCatRows();
  });
  var pickAllBtn = el('button', { className: 'btn btn-link btn-sm',
    attrs: { type: 'button' }, text: '全选有货',
    on: { click: function () {
      crawlPickableCats().forEach(function (cat) {
        crawlImport.checked[String(cat.category_key)] = true;
      });
      renderCrawlCatRows();
    } } });
  var clearBtn = el('button', { className: 'btn btn-link btn-sm',
    attrs: { type: 'button' }, text: '清空',
    on: { click: function () {
      crawlImport.checked = {};
      renderCrawlCatRows();
    } } });
  var toolbar = el('div', { className: 'crawl-cat-toolbar' }, [
    el('label', { className: 'check' }, [onlyReadyInput,
      el('span', { text: '只看有可下载地址的分类' })]),
    pickAllBtn, clearBtn
  ]);
  hide(toolbar);
  var rowsHost = el('div', { className: 'crawl-cats' });
  var body = el('div', {}, [
    loading, error, empty, note, toolbar, rowsHost,
    el('div', { className: 'modal-section' }, [
      el('div', { className: 'modal-section-title', text: '导入为下载组' }),
      el('div', { className: 'field' }, [el('label', { text: '组名前缀' }), prefixInput]),
      el('div', { className: 'subtitle-submit-row' }, [
        el('label', { className: 'check' }, [serialInput,
          el('span', { text: '组内串行下载（一次只下一个）' })]),
        summary, importBtn
      ])
    ])
  ]);
  var modal = openModal({
    title: '按分类导入',
    subtitle: String(job.url || ''),
    size: 'lg',
    body: body,
    footer: { right: [closeBtn] },
    onClose: function () { crawlImport.ui = null; }
  });
  crawlImport.ui = {
    rowsHost: rowsHost, loading: loading, empty: empty, error: error,
    note: note, prefixInput: prefixInput, serialInput: serialInput,
    importBtn: importBtn, summary: summary, modal: modal
  };
  crawlImport.onlyReady = false;
  try {
    // 数量来自后端的分类清单接口（库里 GROUP BY 的真实数），不再翻条目自己数
    var data = await fetchCrawlCategories(String(job.job_id));
    if (!crawlImport.ui) { return; }   // 等分类的时候窗口被关了就别再画
    crawlImport.jobId = String(job.job_id);
    crawlImport.cats = data.cats || [];
    crawlImport.totals = data.totals;
    crawlImport.checked = {};
    var preset = (Array.isArray(presetKeys) && presetKeys.length) ? presetKeys : null;
    crawlImport.cats.forEach(function (cat) {
      var hit = !preset || preset.indexOf(String(cat.category_key)) !== -1;
      crawlImport.checked[String(cat.category_key)] = crawlCatReady(cat) > 0 && hit;
    });
    setHidden(toolbar, crawlImport.cats.length === 0);
    renderCrawlCatRows();
  } catch (err) {
    if (!crawlImport.ui) { return; }
    setHidden(crawlImport.ui.loading, true);
    setText(crawlImport.ui.error, errorMessage(err, '读取分类清单失败。'));
    setHidden(crawlImport.ui.error, false);
  }
}

async function submitCrawlImport(job) {
  var ui = crawlImport.ui;
  if (!ui || crawlImport.submitting) { return; }
  var keys = crawlImportCheckedKeys();
  if (!keys.length) { toast('请先勾选要导入的分类。', 'error'); return; }
  var prefix = String(ui.prefixInput.value || '').trim();
  var serial = !!ui.serialInput.checked;
  crawlImport.submitting = true;
  crawl.serial = serial;
  setBusy(ui.importBtn, true, '导入中…');
  setHidden(ui.error, true);
  try {
    var res = await api('/api/downloads/crawls/' +
      encodeURIComponent(job.job_id) + '/import', {
        method: 'POST',
        body: { category_keys: keys, group_prefix: prefix, serial: serial },
        timeout: 120000
      });
    var groups = (res && Array.isArray(res.groups)) ? res.groups : [];
    var skipped = (res && Array.isArray(res.skipped)) ? res.skipped : [];
    var urls = 0;
    groups.forEach(function (group) { urls += Number(group && group.url_count) || 0; });
    toast('已导入 ' + groups.length + ' 个下载组（共 ' + fmtInt(urls) + ' 条可下载）' +
      (skipped.length ? '，跳过 ' + skipped.length + ' 个分类' : ''), 'success');
    closeModal(true);
    refreshDownloadQueue();
    updateSubmitHint();
  } catch (err) {
    crawlImport.submitting = false;
    setBusy(ui.importBtn, false);
    setText(ui.error, errorMessage(err, '按分类导入失败。'));
    setHidden(ui.error, false);
  }
}
async function submitDownloads() {
  var ds = downloadState();
  if (ds.submitting || !els.downloadUrls) { return; }
  var raw = String(els.downloadUrls.value || '');
  var urls = raw.split(/\r?\n/).map(function (line) {
    return line.trim();
  }).filter(function (line) {
    return line && line.charAt(0) !== '#';
  });
  if (!urls.length) {
    setText(els.downloadSubmitError, '请至少填写一个下载地址（每行一个）。');
    show(els.downloadSubmitError);
    return;
  }
  hide(els.downloadSubmitError);
  ds.submitting = true;
  if (els.downloadSubmitBtn) { els.downloadSubmitBtn.disabled = true; }
  try {
    var submitOptions = readOptions();
    if (ds.parseSession) { submitOptions.parse_session = ds.parseSession; }
    var payload = { urls: urls, options: submitOptions };
    // v0064：带上解析得到的标题（只带本批地址，按地址精确匹配）
    var titles = {};
    var hasTitle = false;
    urls.forEach(function (url) {
      var title = (ds.titleMap || {})[url];
      if (title) {
        titles[url] = title;
        hasTitle = true;
      }
    });
    if (hasTitle) { payload.titles = titles; }
    var res = await api('/api/downloads', {
      method: 'POST', body: payload, timeout: 30000
    });
    var created = (res && res.jobs) || [];
    toast('已提交 ' + created.length + ' 个下载任务', 'success');
    els.downloadUrls.value = '';
    ds.titleMap = {};
    ds.parseTitle = '';
    refreshDownloadQueue();
  } catch (err) {
    setText(els.downloadSubmitError, errorMessage(err, '提交失败。'));
    show(els.downloadSubmitError);
  } finally {
    ds.submitting = false;
    if (els.downloadSubmitBtn) { els.downloadSubmitBtn.disabled = false; }
    updateSubmitHint();
  }
}

function updateSubmitHint() {
  if (!els.downloadSubmitHint) { return; }
  var ds = downloadState();
  var snapshot = ds.snapshot || {};
  var counts = snapshot.counts || {};
  var parts = [];
  if (counts.running) { parts.push('进行中 ' + counts.running); }
  if (counts.queued) { parts.push('排队 ' + counts.queued); }
  setText(els.downloadSubmitHint,
    parts.length ? parts.join(' · ') : '提交后自动开始，超出并发会排队。');
}

function updatePageBadge() {
  // v0058：下载是独立功能，恒可用，不再有“启用/未启用”状态。
  var defaultDir = (state.settings && state.settings.download_output_dir) || '';
  if (els.downloadDirPath && !els.downloadDirPath.value && defaultDir) {
    els.downloadDirPath.placeholder = defaultDir;
  }
}

// ---------------------------------------------------------------------
// v0054：订阅下载
// ---------------------------------------------------------------------
function subError(message) {
  if (!els.downloadSubscribeError) { return; }
  setText(els.downloadSubscribeError, message || '');
  setHidden(els.downloadSubscribeError, !message);
}

function intervalLabel(seconds) {
  var value = Number(seconds) || 0;
  if (value >= 86400) { return Math.round(value / 86400) + ' 天'; }
  if (value >= 3600) { return Math.round(value / 3600) + ' 小时'; }
  return Math.max(1, Math.round(value / 60)) + ' 分钟';
}

function subResultText(item) {
  var result = item.last_result || {};
  if (!item.last_check) { return '尚未检查'; }
  var when = fmtDateTime(new Date(item.last_check * 1000).toISOString());
  if (result.error) { return when + ' · 失败：' + result.error; }
  return when + ' · 检查 ' + (result.checked || 0) + ' 条，新增 ' +
    (result.new || 0) + '，入队 ' + (result.enqueued || 0);
}

function renderSubscriptions(res) {
  res = res || {};
  var items = res.items || [];
  state.download.subs = items;
  if (!els.downloadSubscribeList) { return; }
  clear(els.downloadSubscribeList);
  items.forEach(function (item) {
    var actions = el('div', { className: 'download-row-actions' }, [
      actionButton('立即检查', 'btn-ghost btn-sm', function () {
        return checkSubscription(item.sub_id);
      }),
      actionButton(item.enabled === false ? '启用' : '暂停',
        item.enabled === false ? 'btn-primary btn-sm' : 'btn-link btn-sm',
        function () {
          return toggleSubscription(item, item.enabled === false);
        }),
      actionButton('删除', 'btn-link btn-sm', function () {
        return deleteSubscription(item.sub_id);
      })
    ]);
    els.downloadSubscribeList.appendChild(el('div',
      { className: 'download-row' }, [
        el('div', { className: 'download-row-info' }, [
          el('div', { className: 'download-row-title' }, [
            el('span', {
              className: 'badge ' + (item.enabled === false
                ? 'badge-gray' : 'badge-green'),
              text: item.enabled === false ? '已暂停' : '订阅中'
            }),
            el('span', {
              className: 'download-row-name',
              text: item.url || ''
            })
          ]),
          el('div', {
            className: 'muted download-row-meta',
            text: (item.kind === 'rss' ? 'RSS/Atom' : '播放网页') + ' · 每 ' +
              intervalLabel(item.interval_sec) + ' 检查 · ' +
              (item.mode === 'all' ? '全部新条目' : '只下最高分候选')
          }),
          el('div', {
            className: 'muted download-row-stage',
            text: subResultText(item)
          })
        ]),
        actions
      ]));
  });
  setHidden(els.downloadSubscribeEmpty, items.length > 0);
  setText(els.downloadSubscribeStatus,
    '共 ' + items.length + ' 个订阅' +
    (res.enabled ? ' · 自动轮询已开启' : ' · 自动轮询已关闭'));
  setText(els.downloadSubscribeHint,
    items.length >= (res.max_items || 50) ? '订阅数量已达上限' : '');
}

async function loadSubscriptions() {
  try {
    var res = await api('/api/downloads/subscriptions', { timeout: 15000 });
    subError('');
    renderSubscriptions(res);
  } catch (err) {
    subError(errorMessage(err, '加载订阅失败。'));
  }
}

async function addSubscription() {
  var url = els.downloadSubscribeUrl
    ? String(els.downloadSubscribeUrl.value || '').trim() : '';
  if (!url) {
    subError('请填写订阅地址。');
    return;
  }
  try {
    await api('/api/downloads/subscriptions', {
      method: 'POST',
      body: {
        url: url,
        interval_sec: parseInt(els.downloadSubscribeInterval
          ? els.downloadSubscribeInterval.value : '3600', 10) || 3600,
        mode: els.downloadSubscribeMode
          ? els.downloadSubscribeMode.value : 'best'
      },
      timeout: 20000
    });
    if (els.downloadSubscribeUrl) { els.downloadSubscribeUrl.value = ''; }
    subError('');
    toast('订阅已添加', 'success');
    loadSubscriptions();
  } catch (err) {
    subError(errorMessage(err, '添加订阅失败。'));
  }
}

async function checkSubscription(subId) {
  try {
    var res = await api('/api/downloads/subscriptions/' +
      encodeURIComponent(subId) + '/check', {
      method: 'POST', timeout: 120000
    });
    var result = (res && res.result && res.result.result) || {};
    toast('检查完成：新增 ' + (result.new || 0) + '，入队 ' +
      (result.enqueued || 0), 'success');
  } catch (err) {
    toast(errorMessage(err, '检查失败。'), 'error');
  }
  loadSubscriptions();
  refreshDownloadQueue();
}

async function toggleSubscription(item, enabled) {
  try {
    await api('/api/downloads/subscriptions/' +
      encodeURIComponent(item.sub_id), {
      method: 'PATCH', body: { enabled: enabled }, timeout: 15000
    });
    toast(enabled ? '订阅已启用' : '订阅已暂停', 'success');
  } catch (err) {
    toast(errorMessage(err, '操作失败。'), 'error');
  }
  loadSubscriptions();
}

async function deleteSubscription(subId) {
  try {
    await api('/api/downloads/subscriptions/' +
      encodeURIComponent(subId), { method: 'DELETE', timeout: 15000 });
    toast('订阅已删除', 'success');
  } catch (err) {
    toast(errorMessage(err, '删除失败。'), 'error');
  }
  loadSubscriptions();
}

export function showDownloadPage() {
  updatePageBadge();
  buildBookmarklet();
  refreshDownloadQueue();
  loadSubscriptions();
  startDownloadPolling();
  refreshCrawls();   // v0071：进页面先拉一次采集任务，有进行中的才继续轮询
  maybeAutoParse();
}

function maybeAutoParse() {
  var ds = downloadState();
  var query = state.hashQuery || {};
  var target = query.parse || '';
  if (!target || ds.autoParsed === target) { return; }
  ds.autoParsed = target;
  if (els.downloadParseUrl) { els.downloadParseUrl.value = target; }
  runParse({ url: target }, { scroll: true });
}

export function hideDownloadPage() {
  stopDownloadPolling();
  stopCrawlPolling();
}

export function initDownloadPage() {
  if (els.downloadSubmitBtn) {
    els.downloadSubmitBtn.addEventListener('click', submitDownloads);
  }
  if (els.downloadRefreshBtn) {
    els.downloadRefreshBtn.addEventListener('click', function () {
      refreshDownloadQueue();
    });
  }
  if (els.downloadDirPickBtn) {
    els.downloadDirPickBtn.addEventListener('click', function () {
      if (typeof state.openDownloadDirPicker !== 'function') { return; }
      state.openDownloadDirPicker({
        initial: els.downloadDirPath ? els.downloadDirPath.value : '',
        onConfirm: function (path) {
          if (els.downloadDirPath) { els.downloadDirPath.value = path || ''; }
        }
      });
    });
  }
  // v0052：播放网页解析
  if (els.downloadParseBtn) {
    els.downloadParseBtn.addEventListener('click', parsePage);
  }
  if (els.downloadParseUrl) {
    els.downloadParseUrl.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') { event.preventDefault(); parsePage(); }
    });
  }
  if (els.downloadParseManualBtn) {
    els.downloadParseManualBtn.addEventListener('click', parseManual);
  }
  if (els.downloadApplyCandidatesBtn) {
    els.downloadApplyCandidatesBtn.addEventListener('click', applyCandidates);
  }
  if (els.downloadSelectAllCandidatesBtn) {
    els.downloadSelectAllCandidatesBtn.addEventListener('click',
      toggleAllCandidates);
  }
  if (els.downloadClearCandidatesBtn) {
    els.downloadClearCandidatesBtn.addEventListener('click', clearCandidates);
  }
  // v0071：入口改成「批量采集」，旧的单页即时解析还在弹窗左下角保留着
  var catalogBtn = byId('downloadCatalogBtn');
  if (catalogBtn) {
    catalogBtn.addEventListener('click', openCrawlModal);
  }
  var crawlNewBtn = byId('downloadCrawlNewBtn');
  if (crawlNewBtn) {
    crawlNewBtn.addEventListener('click', openCrawlModal);
  }
  var crawlRefreshBtn = byId('downloadCrawlRefreshBtn');
  if (crawlRefreshBtn) {
    crawlRefreshBtn.addEventListener('click', refreshCrawls);
  }
  // v0053：批量操作 / 书签脚本
  if (els.downloadPauseAllBtn) {
    els.downloadPauseAllBtn.addEventListener('click', function () {
      bulkDownloadAction('pause', 'all');
    });
  }
  if (els.downloadResumeAllBtn) {
    els.downloadResumeAllBtn.addEventListener('click', function () {
      bulkDownloadAction('resume', 'all');
    });
  }
  if (els.downloadRetryFailedBtn) {
    els.downloadRetryFailedBtn.addEventListener('click', function () {
      bulkDownloadAction('retry', 'failed');
    });
  }
  if (els.downloadClearDoneBtn) {
    els.downloadClearDoneBtn.addEventListener('click', function () {
      clearFinishedJobs('done');
    });
  }
  if (els.downloadClearFailedBtn) {
    els.downloadClearFailedBtn.addEventListener('click', function () {
      clearFinishedJobs('failed_cancelled');
    });
  }
  if (els.downloadBookmarkletCopyBtn) {
    els.downloadBookmarkletCopyBtn.addEventListener('click', copyBookmarklet);
  }
  // v0054：订阅下载
  if (els.downloadSubscribeAddBtn) {
    els.downloadSubscribeAddBtn.addEventListener('click', addSubscription);
  }
  buildBookmarklet();
  updateSubmitHint();
}
