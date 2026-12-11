// Language and code-copy controls adapted from the shared Notion-style Pages.
const languageMeta = {
  zh: {
    htmlLang: 'zh-CN', description: '把 Clawd 和欢迎栏留在全屏 Claude Code 顶部。',
    copy: '复制', copied: '已复制', select: '请手动复制', play: '播放演示', stop: '停止播放',
  },
  en: {
    htmlLang: 'en', description: 'Keep Clawd and the welcome header visible in fullscreen Claude Code.',
    copy: 'Copy', copied: 'Copied', select: 'Copy selection', play: 'Play demo', stop: 'Stop',
  },
};

const demoButton = document.querySelector('#demo-toggle');
const demoSource = document.querySelector('.scroll-demo source');
const demoImage = document.querySelector('#scroll-demo');
const copyButton = document.querySelector('.copy');
const copyStatus = document.querySelector('.copy-status');
const runCommand = document.querySelector('#run-command');
let language = 'zh';
let playing = false;
let copyTimer;
let copyVersion = 0;

function resetCopyLabel() {
  copyVersion++;
  clearTimeout(copyTimer);
  copyButton.textContent = languageMeta[language].copy;
  copyStatus.textContent = '';
}

function applyLanguage(lang) {
  if (!Object.hasOwn(languageMeta, lang)) lang = 'zh';
  language = lang;
  const meta = languageMeta[lang];
  document.documentElement.dataset.uiLang = lang;
  document.documentElement.lang = meta.htmlLang;
  document.querySelector('meta[name="description"]').setAttribute('content', meta.description);
  document.querySelectorAll('[data-label-zh][data-label-en]').forEach(element => {
    element.setAttribute('aria-label', element.dataset[lang === 'zh' ? 'labelZh' : 'labelEn']);
  });
  document.querySelectorAll('[data-lang-set]').forEach(btn => {
    const active = btn.dataset.langSet === lang;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-pressed', String(active));
  });
  demoImage.alt = demoImage.dataset[lang === 'zh' ? 'altZh' : 'altEn'];
  demoButton.textContent = playing ? meta.stop : meta.play;
  resetCopyLabel();
  try { localStorage.setItem('clawd-doc-lang', lang); } catch {}
}

document.querySelectorAll('[data-lang-set]').forEach(btn => {
  btn.addEventListener('click', () => applyLanguage(btn.dataset.langSet));
});
let initialLanguage = 'zh';
try { initialLanguage = localStorage.getItem('clawd-doc-lang') || 'zh'; } catch {}
const forced = new URLSearchParams(location.search).get('lang');
applyLanguage(forced || initialLanguage);

copyButton.hidden = false;
copyButton.addEventListener('click', async () => {
  resetCopyLabel();
  const version = copyVersion;
  const text = copyButton.parentElement.querySelector('pre').innerText;
  try {
    await navigator.clipboard.writeText(text);
    if (version !== copyVersion) return;
    copyButton.textContent = copyStatus.textContent = languageMeta[language].copied;
    copyTimer = setTimeout(resetCopyLabel, 1100);
  } catch {
    if (version !== copyVersion) return;
    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(runCommand);
    selection.removeAllRanges();
    selection.addRange(range);
    copyButton.textContent = copyStatus.textContent = languageMeta[language].select;
  }
});

const palette = document.querySelector('.palette');
const previewClawd = document.querySelector('#preview-clawd');
function applyColor(radio) {
  const hex = radio.value;
  previewClawd.style.color = hex || radio.dataset.color;
  runCommand.textContent = hex
    ? `python3 clawd_top.py --mascot-color '${hex}' -- claude`
    : 'python3 clawd_top.py -- claude';
  resetCopyLabel();
}
palette.disabled = false;
palette.addEventListener('change', event => applyColor(event.target));
applyColor(palette.querySelector(':checked'));

demoButton.hidden = false;
function setPlaying(value) {
  playing = value;
  const asset = playing ? 'motion' : 'still';
  demoSource.srcset = demoSource.dataset[asset];
  demoImage.src = demoImage.dataset[asset];
  demoButton.textContent = playing ? languageMeta[language].stop : languageMeta[language].play;
}
demoButton.addEventListener('click', () => setPlaying(!playing));
matchMedia('(prefers-reduced-motion: reduce)').addEventListener('change', event => {
  if (event.matches && playing) setPlaying(false);
});
