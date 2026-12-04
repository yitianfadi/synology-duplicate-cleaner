/* ==========================================================================
   重复文件清理 · DuplicateCleaner —— 下载页（v0051，ES module）
   直链 / m3u8 提交、队列与任务行、暂停继续取消重试。
   只做 DOM 构造（不使用 innerHTML）；进度条宽度用 node.style 设置。
   ========================================================================== */

import { api, errorMessage } from './api.js';
import { els, state } from './state.js';
import { byId, clear, el, hide, setHidden, setBusy, setText, show } from './dom.js';
import { fmtBytes, fmtDateTime, fmtElapsed } from './format.js';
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
  var info = el('div', { className: 'download-row-info' }, [
    el('div', { className: 'download-row-title' }, [
      jobBadge(job),
      el('span', { className: 'download-row-name', text: job.title || job.url || '未命名' }),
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

/* v0069：从列表页导入——解析分类列表页里的条目，勾选后成组提交下载。 */
var CATALOG_PAGE_SIZE = 20;
var CATALOG_URL_PLACEHOLDER = 'https://cd6h1dpi.1pondo36.xyz/list/7.html';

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
    attrs: { type: 'text', placeholder: CATALOG_URL_PLACEHOLDER,
             autocomplete: 'off', spellcheck: 'false' }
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
  // v0069：导入列表页（弹窗在 openCatalogImportModal 里现建，控件不进 els 表）
  var catalogBtn = byId('downloadCatalogBtn');
  if (catalogBtn) {
    catalogBtn.addEventListener('click', openCatalogImportModal);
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
