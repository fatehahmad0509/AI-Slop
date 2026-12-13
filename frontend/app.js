'use strict';

(function () {
  var HINTS = {
    content: 'Is it AI? Drag and drop a content below, or click to upload to check.',
    text: 'Is it AI? Paste or type your text below to check.'
  };
  var MAX_BYTES = 10 * 1024 * 1024;
  var MAX_CHARS = 5000;
  var ALLOWED_TYPES = ['image/png', 'image/jpeg'];
  var DETAILS_PLACEHOLDER = 'Detailed AI reasoning and analysis insights will appear here after scanning...';
  var GENERIC_ERROR = 'Something went wrong while analyzing. Check your connection and try again.';
  var REDUCED_MOTION = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var COUNT_MS = 900;
  // Backend worst case: body read (120 s) + decode + 2 Groq calls (2 x 30 s); keep the client above it.
  var TIMEOUT_MS = 200000;

  // Backend origin from /config.js (generated at build time on a separate static host); '' = same origin.
  var API_BASE = (window.AISLOP_CONFIG && typeof window.AISLOP_CONFIG.apiBase === 'string')
    ? window.AISLOP_CONFIG.apiBase.replace(/\/+$/, '') : '';

  function $(id) { return document.getElementById(id); }

  var tabs = Array.prototype.slice.call(document.querySelectorAll('[role="tab"]'));
  var hint = $('hint');
  var dropzone = $('dropzone');
  var dropPrompt = $('drop-prompt');
  var preview = $('preview');
  var previewImg = $('preview-img');
  var uploadBtn = $('upload-btn');
  var fileInput = $('file-input');
  var imageActions = $('image-actions');
  var fileName = $('file-name');
  var removeBtn = $('remove-btn');
  var changeBtn = $('change-btn');
  var dropTarget = $('drop-target');
  var results = $('results');
  var statusEl = $('status');
  var analyzeImageBtn = $('analyze-image-btn');
  var textInput = $('text-input');
  var charCount = $('char-count');
  var charCountValue = $('char-count-value');
  var analyzeTextBtn = $('analyze-text-btn');
  var details = $('details');
  var errorBox = $('error');
  var realPct = $('real-pct');
  var fakePct = $('fake-pct');
  var barReal = $('bar-real');
  var barFake = $('bar-fake');

  var state = {
    tab: 'content',
    file: null,
    previewUrl: null,
    busy: false,
    controller: null,
    timer: 0,
    runId: 0,
    countFrame: 0
  };

  /* ---------- Results display ---------- */

  function setGauge(id, pctId, label, value) {
    var gauge = $(id);
    gauge.querySelector('.gauge__value').setAttribute('stroke-dasharray', value + ' 100');
    gauge.setAttribute('aria-label', label + ' score: ' + value + '%');
    $(pctId).textContent = value + '%';
  }

  function setBar(bar, textEl, value) {
    bar.querySelector('.seg-bar__fill').style.width = value + '%';
    bar.setAttribute('aria-valuenow', String(value));
    textEl.textContent = value + '%';
  }

  function clamp(n) {
    n = Math.round(Number(n));
    if (!isFinite(n)) return 0;
    return Math.max(0, Math.min(100, n));
  }

  function showValues(real, fake) {
    setGauge('gauge-ai', 'gauge-ai-pct', 'AI', fake);
    setGauge('gauge-fake', 'gauge-fake-pct', 'Fake', fake);
    setBar(barReal, realPct, real);
    setBar(barFake, fakePct, fake);
  }

  // Jump to zero without animating, so the next result always animates up from 0.
  function snapToZero() {
    cancelAnimationFrame(state.countFrame);
    results.classList.add('no-anim');
    showValues(0, 0);
    void results.offsetWidth;
    results.classList.remove('no-anim');
  }

  // Gauges/bars move via CSS transitions; the numbers count up alongside.
  function renderResult(result) {
    var real = clamp(result.real_percent);
    var fake = clamp(result.fake_percent);
    cancelAnimationFrame(state.countFrame);
    details.textContent = String(result.description || '');
    details.scrollTop = 0;

    if (REDUCED_MOTION) {
      showValues(real, fake);
      return;
    }
    // Start from zero (no transition), then on the next frame set the targets so transitions run.
    snapToZero();
    state.countFrame = requestAnimationFrame(function () {
      setGauge('gauge-ai', 'gauge-ai-pct', 'AI', fake);
      setGauge('gauge-fake', 'gauge-fake-pct', 'Fake', fake);
      setBar(barReal, realPct, real);
      setBar(barFake, fakePct, fake);
      var start = null;
      (function tick(now) {
        if (start === null) start = now;
        var t = Math.min(1, (now - start) / COUNT_MS);
        var eased = 1 - Math.pow(1 - t, 3);
        $('gauge-ai-pct').textContent = Math.round(fake * eased) + '%';
        $('gauge-fake-pct').textContent = Math.round(fake * eased) + '%';
        realPct.textContent = Math.round(real * eased) + '%';
        fakePct.textContent = Math.round(fake * eased) + '%';
        if (t < 1) state.countFrame = requestAnimationFrame(tick);
      })(performance.now());
    });
  }

  function resetResults() {
    snapToZero();
    details.textContent = DETAILS_PLACEHOLDER;
    clearError();
  }

  function showError(message) {
    errorBox.textContent = message;
  }

  function clearError() {
    errorBox.textContent = '';
  }

  /* ---------- Busy state ---------- */

  function updateButtons() {
    var text = textInput.value;
    var len = Array.from(text).length;
    analyzeTextBtn.disabled = state.busy || text.trim().length === 0 || len > MAX_CHARS;
    analyzeImageBtn.disabled = state.busy || !state.file;
    removeBtn.disabled = state.busy;
    changeBtn.disabled = state.busy;
    uploadBtn.disabled = state.busy;
    textInput.readOnly = state.busy;
  }

  function setBusy(busy, btn, busyLabel, idleLabel) {
    state.busy = busy;
    if (btn) {
      btn.textContent = busy ? busyLabel : idleLabel;
      btn.classList.toggle('is-loading', busy);
    }
    details.setAttribute('aria-busy', busy ? 'true' : 'false');
    updateButtons();
  }

  /* ---------- Tabs ---------- */

  function cancelRequest() {
    state.runId += 1;
    clearTimeout(state.timer);
    if (state.controller) { state.controller.abort(); state.controller = null; }
    if (state.busy) {
      setBusy(false, analyzeImageBtn, '', 'Analyze Image');
      analyzeTextBtn.textContent = 'Analyze Text';
      analyzeTextBtn.classList.remove('is-loading');
    }
  }

  function selectTab(name, focus) {
    var changed = name !== state.tab;
    tabs.forEach(function (tab) {
      var active = tab.dataset.tab === name;
      tab.classList.toggle('is-active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
      tab.tabIndex = active ? 0 : -1;
      $(tab.getAttribute('aria-controls')).hidden = !active;
      if (active && focus) tab.focus();
    });
    hint.textContent = HINTS[name];
    state.tab = name;
    if (changed) {
      cancelRequest();
      resetResults();
    }
  }

  tabs.forEach(function (tab, i) {
    tab.addEventListener('click', function () { selectTab(tab.dataset.tab, false); });
    tab.addEventListener('keydown', function (e) {
      var next = null;
      if (e.key === 'ArrowRight') next = tabs[(i + 1) % tabs.length];
      else if (e.key === 'ArrowLeft') next = tabs[(i - 1 + tabs.length) % tabs.length];
      else if (e.key === 'Home') next = tabs[0];
      else if (e.key === 'End') next = tabs[tabs.length - 1];
      if (next) { e.preventDefault(); selectTab(next.dataset.tab, true); }
    });
  });

  /* ---------- Content tab ---------- */

  function formatSize(bytes) {
    if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
    return Math.max(1, Math.round(bytes / 1024)) + ' KB';
  }

  function clearFile() {
    if (state.previewUrl) { URL.revokeObjectURL(state.previewUrl); state.previewUrl = null; }
    state.file = null;
    previewImg.removeAttribute('src');
    preview.hidden = true;
    dropPrompt.hidden = false;
    imageActions.hidden = true;
    fileName.textContent = '';
    fileInput.value = '';
    updateButtons();
  }

  function validateFile(file) {
    if (ALLOWED_TYPES.indexOf(file.type) === -1) {
      return 'Unsupported file type. Please choose a PNG or JPG image.';
    }
    if (file.size === 0) return 'This file is empty. Please choose a different image.';
    if (file.size > MAX_BYTES) {
      return 'This image is larger than 10 MB (' + formatSize(file.size) + '). Please choose a smaller file.';
    }
    return null;
  }

  function setFile(file) {
    if (state.busy) {
      showError('Please wait for the current analysis to finish before choosing another file.');
      return;
    }
    var problem = validateFile(file);
    if (problem) {
      fileInput.value = '';
      showError(problem);
      return;
    }
    clearFile();
    resetResults();
    state.file = file;
    state.previewUrl = URL.createObjectURL(file);
    previewImg.src = state.previewUrl;
    preview.hidden = false;
    dropPrompt.hidden = true;
    fileName.textContent = file.name + ' (' + formatSize(file.size) + ')';
    imageActions.hidden = false;
    updateButtons();
    analyzeImageBtn.focus();
  }

  previewImg.addEventListener('error', function () {
    if (!state.file) return;
    clearFile();
    resetResults();
    showError('This image could not be displayed. Please choose a valid PNG or JPG file.');
  });

  uploadBtn.addEventListener('click', function () { fileInput.click(); });
  changeBtn.addEventListener('click', function () { if (!state.busy) fileInput.click(); });
  dropTarget.addEventListener('click', function (e) {
    if (!state.busy && !e.target.closest('button')) fileInput.click();
  });
  fileInput.addEventListener('change', function () {
    if (fileInput.files && fileInput.files[0]) setFile(fileInput.files[0]);
  });
  removeBtn.addEventListener('click', function () {
    clearFile();
    resetResults();
    uploadBtn.focus();
  });

  var dragDepth = 0;
  dropzone.addEventListener('dragenter', function (e) {
    e.preventDefault();
    dragDepth += 1;
    dropzone.classList.add('is-dragover');
  });
  dropzone.addEventListener('dragover', function (e) {
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
  });
  dropzone.addEventListener('dragleave', function () {
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) dropzone.classList.remove('is-dragover');
  });
  dropzone.addEventListener('drop', function (e) {
    e.preventDefault();
    dragDepth = 0;
    dropzone.classList.remove('is-dragover');
    var files = e.dataTransfer && e.dataTransfer.files;
    if (!files || files.length === 0) return;
    if (files.length > 1) {
      showError('Please drop one image at a time.');
      return;
    }
    setFile(files[0]);
  });
  // Dropping outside the zone should not navigate away to the file.
  // Only file drags are blocked, so text can still be dragged into the textarea.
  function hasFiles(e) {
    return !!(e.dataTransfer && e.dataTransfer.types &&
      Array.prototype.indexOf.call(e.dataTransfer.types, 'Files') !== -1);
  }
  window.addEventListener('dragover', function (e) { if (hasFiles(e)) e.preventDefault(); });
  window.addEventListener('drop', function (e) { if (hasFiles(e)) e.preventDefault(); });

  /* ---------- Text tab ---------- */

  function updateCounter() {
    var len = Array.from(textInput.value).length;
    charCountValue.textContent = String(len);
    var over = len > MAX_CHARS;
    charCount.classList.toggle('is-over', over);
    var msg = over ? 'Text exceeds ' + MAX_CHARS + ' characters' : '';
    if (statusEl.textContent !== msg) statusEl.textContent = msg;
    updateButtons();
  }
  textInput.addEventListener('input', updateCounter);

  /* ---------- API ---------- */

  function retryAfterSeconds(response) {
    var n = parseInt(response.headers.get('Retry-After'), 10);
    return isFinite(n) && n > 0 ? n : null;
  }

  function describeFailure(response, body) {
    var code = body && typeof body.error === 'string' ? body.error : '';
    var serverMessage = body && typeof body.message === 'string' ? body.message : '';
    var wait = retryAfterSeconds(response);
    var waitText = '';
    if (wait) {
      if (wait > 90) {
        var minutes = Math.ceil(wait / 60);
        waitText = ' Please wait about ' + minutes + ' minutes.';
      } else {
        waitText = ' Please wait ' + wait + ' second' + (wait === 1 ? '' : 's') + '.';
      }
    }
    if (response.status === 429) {
      if (code === 'upload_in_progress' || code === 'request_in_progress') {
        return 'A previous analysis is still finishing on the server, try again in a few seconds.';
      }
      return (serverMessage || 'Too many requests. Please try again later.') + waitText;
    }
    if (response.status === 408 || code === 'request_timeout') {
      return 'The connection was too slow and the request timed out. Please try again.';
    }
    if (response.status === 503) {
      return (code === 'busy' && serverMessage ? serverMessage : 'The service is busy right now. Please try again in a moment.') + waitText;
    }
    if (serverMessage) return serverMessage;
    return GENERIC_ERROR;
  }

  function isResult(body) {
    return body && typeof body === 'object' &&
      typeof body.real_percent === 'number' && typeof body.fake_percent === 'number' &&
      typeof body.description === 'string';
  }

  function analyze(url, init, btn, busyLabel, idleLabel) {
    if (state.busy) return;
    clearError();
    snapToZero();
    state.runId += 1;
    var runId = state.runId;
    var controller = new AbortController();
    state.controller = controller;
    init.signal = controller.signal;
    var timedOut = false;
    state.timer = setTimeout(function () { timedOut = true; controller.abort(); }, TIMEOUT_MS);
    setBusy(true, btn, busyLabel, idleLabel);
    details.textContent = 'Analyzing...';

    function stale() { return runId !== state.runId; }

    fetch(url, init).then(function (response) {
      return response.text().then(function (raw) {
        var body = null;
        try { body = JSON.parse(raw); } catch (e) { body = null; }
        return { response: response, body: body };
      });
    }).then(function (out) {
      if (stale()) return;
      if (out.response.ok && isResult(out.body)) {
        renderResult(out.body);
      } else {
        details.textContent = DETAILS_PLACEHOLDER;
        showError(out.response.ok ? GENERIC_ERROR : describeFailure(out.response, out.body));
      }
    }).catch(function (err) {
      if (stale()) return;
      details.textContent = DETAILS_PLACEHOLDER;
      if (timedOut) showError('The analysis timed out after ' + (TIMEOUT_MS / 1000) + ' seconds. Please try again.');
      else if (err && err.name === 'AbortError') return;
      else showError(GENERIC_ERROR);
    }).then(function () {
      if (stale()) return;
      clearTimeout(state.timer);
      state.controller = null;
      setBusy(false, btn, busyLabel, idleLabel);
      var active = document.activeElement;
      if (!active || active === document.body || active === btn) btn.focus();
    });
  }

  analyzeTextBtn.addEventListener('click', function () {
    var text = textInput.value;
    if (text.trim().length === 0 || Array.from(text).length > MAX_CHARS) return;
    analyze(API_BASE + '/text', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: text })
    }, analyzeTextBtn, 'Analyzing...', 'Analyze Text');
  });

  analyzeImageBtn.addEventListener('click', function () {
    if (!state.file) return;
    var form = new FormData();
    form.append('file', state.file);
    analyze(API_BASE + '/image', { method: 'POST', body: form },
      analyzeImageBtn, 'Analyzing...', 'Analyze Image');
  });

  updateCounter();
  updateButtons();
})();
