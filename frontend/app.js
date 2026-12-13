'use strict';

/* ---------- Settings ---------- */

const MAX_BYTES = 10 * 1024 * 1024; // same limit as the backend (image_utils.py)
const MAX_CHARS = 5000;
const ALLOWED_TYPES = ['image/png', 'image/jpeg'];
// The backend may need up to 2 Groq calls of 30 s each, plus the upload.
const TIMEOUT_MS = 90000;
const COUNT_UP_MS = 900;
const REDUCED_MOTION = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

const HINTS = {
  content: 'Is it AI? Drag and drop a content below, or click to upload to check.',
  text: 'Is it AI? Paste or type your text below to check.',
};
const DETAILS_PLACEHOLDER = 'Detailed AI reasoning and analysis insights will appear here after scanning...';
const SERVER_ERROR = 'Something went wrong while analyzing. Please try again.';
const NETWORK_ERROR = 'Could not reach the server. Check your connection and try again.';

/* ---------- DOM references ---------- */

const $ = (id) => document.getElementById(id);

const tabs = [...document.querySelectorAll('[role="tab"]')];
const hint = $('hint');

// Content tab
const dropzone = $('dropzone');
const dropTarget = $('drop-target');
const dropPrompt = $('drop-prompt');
const preview = $('preview');
const previewImg = $('preview-img');
const uploadBtn = $('upload-btn');
const fileInput = $('file-input');
const imageActions = $('image-actions');
const fileName = $('file-name');
const changeBtn = $('change-btn');
const removeBtn = $('remove-btn');
const analyzeImageBtn = $('analyze-image-btn');

// Text tab
const textInput = $('text-input');
const charCount = $('char-count');
const charCountValue = $('char-count-value');
const statusEl = $('status');
const analyzeTextBtn = $('analyze-text-btn');

// Results: the "Real" and "AI" scores each have a gauge and a bar
const results = $('results');
const details = $('details');
const errorBox = $('error');
const realScore = { gauge: $('gauge-real'), gaugeText: $('gauge-real-pct'), bar: $('bar-real'), barText: $('real-pct'), name: 'Real' };
const aiScore = { gauge: $('gauge-ai'), gaugeText: $('gauge-ai-pct'), bar: $('bar-fake'), barText: $('fake-pct'), name: 'AI' };

/* ---------- State ---------- */

let currentTab = 'content';
let selectedFile = null;
let previewUrl = null;
let busy = false;
let busyButton = null; // the Analyze button of the running request
let controller = null; // AbortController of the running request
let timeoutId = 0;
let countUpFrame = 0;

const BUTTON_LABELS = { 'analyze-text-btn': 'Analyze Text', 'analyze-image-btn': 'Analyze Image' };

/* ---------- Errors ---------- */

function showError(message) {
  errorBox.textContent = message;
}

function clearError() {
  errorBox.textContent = '';
}

// Uses the server's message; for 429 it adds how long to wait (Retry-After header, in seconds).
function describeFailure(response, body) {
  let message = body && typeof body.message === 'string' && body.message ? body.message : SERVER_ERROR;
  const wait = parseInt(response.headers.get('Retry-After'), 10);
  if (response.status === 429 && wait > 0) {
    if (wait > 90) message += ` Try again in about ${Math.ceil(wait / 60)} minutes.`;
    else message += ` Try again in ${wait} second${wait === 1 ? '' : 's'}.`;
  }
  return message;
}

/* ---------- Showing results ---------- */

function setScore(score, value) {
  score.gauge.querySelector('.gauge__value').setAttribute('stroke-dasharray', `${value} 100`);
  score.gauge.setAttribute('aria-label', `${score.name} score: ${value}%`);
  score.bar.querySelector('.seg-bar__fill').style.width = `${value}%`;
  score.bar.setAttribute('aria-valuenow', String(value));
  setScoreText(score, value);
}

// The number next to the gauge and bar (animated separately while counting up).
function setScoreText(score, value) {
  score.gaugeText.textContent = `${value}%`;
  score.barText.textContent = `${value}%`;
}

function toPercent(n) {
  const value = Math.round(Number(n));
  return Number.isFinite(value) ? Math.max(0, Math.min(100, value)) : 0;
}

// Jump back to 0 without animation, so the next result always grows from 0.
function resetScores() {
  cancelAnimationFrame(countUpFrame);
  results.classList.add('no-anim'); // turns off the CSS transitions
  setScore(realScore, 0);
  setScore(aiScore, 0);
  void results.offsetWidth; // apply the zeros before transitions come back
  results.classList.remove('no-anim');
}

function countUp(real, ai) {
  const start = performance.now();
  function step(now) {
    const t = Math.min(1, (now - start) / COUNT_UP_MS);
    const eased = 1 - Math.pow(1 - t, 3);
    setScoreText(realScore, Math.round(real * eased));
    setScoreText(aiScore, Math.round(ai * eased));
    if (t < 1) countUpFrame = requestAnimationFrame(step);
  }
  step(start);
}

function showResult(result) {
  const real = toPercent(result.real_percent);
  const ai = toPercent(result.fake_percent);
  details.textContent = result.description;
  details.scrollTop = 0;
  if (REDUCED_MOTION) {
    setScore(realScore, real);
    setScore(aiScore, ai);
    return;
  }
  resetScores();
  // Set the real values one frame later so the CSS transitions run from 0.
  countUpFrame = requestAnimationFrame(() => {
    setScore(realScore, real);
    setScore(aiScore, ai);
    countUp(real, ai);
  });
}

function resetResults() {
  resetScores();
  details.textContent = DETAILS_PLACEHOLDER;
  clearError();
}

/* ---------- Buttons and busy state ---------- */

function charLength(text) {
  return [...text].length; // counts characters, not UTF-16 units
}

function updateButtons() {
  const text = textInput.value;
  analyzeTextBtn.disabled = busy || text.trim() === '' || charLength(text) > MAX_CHARS;
  analyzeImageBtn.disabled = busy || !selectedFile;
  uploadBtn.disabled = busy;
  changeBtn.disabled = busy;
  removeBtn.disabled = busy;
  textInput.readOnly = busy;
}

function setBusy(isBusy, button) {
  busy = isBusy;
  button.textContent = isBusy ? 'Analyzing...' : BUTTON_LABELS[button.id];
  button.classList.toggle('is-loading', isBusy);
  details.setAttribute('aria-busy', String(isBusy));
  updateButtons();
}

/* ---------- Tabs ---------- */

function cancelRequest() {
  clearTimeout(timeoutId);
  if (controller) controller.abort();
  controller = null;
  if (busy) setBusy(false, busyButton);
}

function selectTab(name, moveFocus) {
  for (const tab of tabs) {
    const active = tab.dataset.tab === name;
    tab.classList.toggle('is-active', active);
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    $(tab.getAttribute('aria-controls')).hidden = !active;
    if (active && moveFocus) tab.focus();
  }
  hint.textContent = HINTS[name];
  if (name !== currentTab) {
    currentTab = name;
    cancelRequest();
    resetResults();
  }
}

tabs.forEach((tab, i) => {
  tab.addEventListener('click', () => selectTab(tab.dataset.tab, false));
  // Arrow keys, Home and End move between tabs.
  tab.addEventListener('keydown', (e) => {
    const last = tabs.length - 1;
    const target = { ArrowRight: (i + 1) % tabs.length, ArrowLeft: (i + last) % tabs.length, Home: 0, End: last }[e.key];
    if (target === undefined) return;
    e.preventDefault();
    selectTab(tabs[target].dataset.tab, true);
  });
});

/* ---------- Content tab: choosing a file ---------- */

function formatSize(bytes) {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

// Returns an error message, or '' when the file is fine.
function checkFile(file) {
  if (!ALLOWED_TYPES.includes(file.type)) return 'Unsupported file type. Please choose a PNG or JPG image.';
  if (file.size === 0) return 'This file is empty. Please choose a different image.';
  if (file.size > MAX_BYTES) return `This image is larger than 10 MB (${formatSize(file.size)}). Please choose a smaller file.`;
  return '';
}

function clearFile() {
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  selectedFile = null;
  previewImg.removeAttribute('src');
  preview.hidden = true;
  dropPrompt.hidden = false;
  imageActions.hidden = true;
  fileName.textContent = '';
  fileInput.value = '';
  updateButtons();
}

function chooseFile(file) {
  if (busy) {
    showError('Please wait for the current analysis to finish before choosing another file.');
    return;
  }
  const problem = checkFile(file);
  if (problem) {
    fileInput.value = '';
    showError(problem);
    return;
  }
  clearFile();
  resetResults();
  selectedFile = file;
  previewUrl = URL.createObjectURL(file);
  previewImg.src = previewUrl;
  preview.hidden = false;
  dropPrompt.hidden = true;
  fileName.textContent = `${file.name} (${formatSize(file.size)})`;
  imageActions.hidden = false;
  updateButtons();
  analyzeImageBtn.focus();
}

previewImg.addEventListener('error', () => {
  if (!selectedFile) return;
  clearFile();
  resetResults();
  showError('This image could not be displayed. Please choose a valid PNG or JPG file.');
});

uploadBtn.addEventListener('click', () => fileInput.click());
changeBtn.addEventListener('click', () => fileInput.click());
dropTarget.addEventListener('click', (e) => {
  if (!busy && !e.target.closest('button')) fileInput.click();
});
fileInput.addEventListener('change', () => {
  if (fileInput.files[0]) chooseFile(fileInput.files[0]);
});
removeBtn.addEventListener('click', () => {
  clearFile();
  resetResults();
  uploadBtn.focus();
});

/* ---------- Content tab: drag and drop ---------- */

let dragDepth = 0; // dragenter/dragleave also fire for child elements, so count them

dropzone.addEventListener('dragenter', (e) => {
  e.preventDefault();
  dragDepth += 1;
  dropzone.classList.add('is-dragover');
});
dropzone.addEventListener('dragover', (e) => {
  e.preventDefault();
  e.dataTransfer.dropEffect = 'copy';
});
dropzone.addEventListener('dragleave', () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) dropzone.classList.remove('is-dragover');
});
dropzone.addEventListener('drop', (e) => {
  e.preventDefault();
  dragDepth = 0;
  dropzone.classList.remove('is-dragover');
  const files = e.dataTransfer.files;
  if (files.length > 1) showError('Please drop one image at a time.');
  else if (files.length === 1) chooseFile(files[0]);
});

// A file dropped outside the zone must not make the browser open it.
// Only file drags are blocked, so text can still be dragged into the textarea.
function blockFileDrop(e) {
  if (e.dataTransfer && [...e.dataTransfer.types].includes('Files')) e.preventDefault();
}
window.addEventListener('dragover', blockFileDrop);
window.addEventListener('drop', blockFileDrop);

/* ---------- Text tab: character counter ---------- */

function updateCounter() {
  const length = charLength(textInput.value);
  const tooLong = length > MAX_CHARS;
  charCountValue.textContent = String(length);
  charCount.classList.toggle('is-over', tooLong);
  statusEl.textContent = tooLong ? `Text exceeds ${MAX_CHARS} characters` : ''; // read out by screen readers
  updateButtons();
}

textInput.addEventListener('input', updateCounter);

/* ---------- Calling the API ---------- */

function isResult(body) {
  return Boolean(body) && typeof body.real_percent === 'number' &&
    typeof body.fake_percent === 'number' && typeof body.description === 'string';
}

async function analyze(url, options, button) {
  clearError();
  resetScores();
  details.textContent = 'Analyzing...';
  setBusy(true, button);
  busyButton = button;

  const myController = new AbortController();
  controller = myController;
  let timedOut = false;
  timeoutId = setTimeout(() => {
    timedOut = true;
    myController.abort();
  }, TIMEOUT_MS);

  try {
    const response = await fetch(url, { ...options, signal: myController.signal });
    const body = await response.json().catch(() => null); // null when the reply is not JSON
    if (controller !== myController) return; // cancelled meanwhile (tab switch)
    if (response.ok && isResult(body)) {
      clearError(); // drop a "please wait" message shown while this request ran
      showResult(body);
    } else {
      details.textContent = DETAILS_PLACEHOLDER;
      showError(response.ok ? SERVER_ERROR : describeFailure(response, body));
    }
  } catch (err) {
    if (controller !== myController) return;
    details.textContent = DETAILS_PLACEHOLDER;
    showError(timedOut ? `The analysis timed out after ${TIMEOUT_MS / 1000} seconds. Please try again.` : NETWORK_ERROR);
  }

  clearTimeout(timeoutId);
  controller = null;
  setBusy(false, button);
  // Give focus back to the button if the disabled state made the page lose it.
  if (document.activeElement === document.body || document.activeElement === button) button.focus();
}

analyzeTextBtn.addEventListener('click', () => {
  const text = textInput.value;
  if (text.trim() === '' || charLength(text) > MAX_CHARS) return;
  analyze('/text', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text }),
  }, analyzeTextBtn);
});

analyzeImageBtn.addEventListener('click', () => {
  if (!selectedFile) return;
  const form = new FormData();
  form.append('file', selectedFile);
  analyze('/image', { method: 'POST', body: form }, analyzeImageBtn);
});

/* ---------- Start ---------- */

updateCounter();
