/*
 * v1.85.0: one font size for the whole app: [A−] [13] [A+] in the top bar.
 * Editors, suggestions, inputs for code, every output and answer, the project and YANG trees, Docs and AI Chat.
 * Kept in this browser. "auto" = the sizes of the app's own CSS. The rules are in hitech-layout.css (html[data-codefs]).
 */
(function () {
  'use strict';
  const KEY = 'hitech_code_font', SIZES = [10, 11, 12, 13, 14, 15, 16, 18, 20, 22, 24, 28], AUTO = 13, root = document.documentElement;
  let size = 0;                                       // 0 = auto
  try { const v = +localStorage.getItem(KEY); if (SIZES.includes(v)) size = v; } catch (e) { /* no storage: auto */ }
  let box = null;

  function apply() {
    if (size) { root.dataset.codefs = size; root.style.setProperty('--code-fs', size + 'px'); root.style.setProperty('--code-zoom', String(size / AUTO)); }
    else { delete root.dataset.codefs; root.style.removeProperty('--code-fs'); root.style.removeProperty('--code-zoom'); }
    if (box) {
      const now = size || AUTO;
      box.querySelector('select').value = String(size);
      box.querySelector('[data-fs="-1"]').disabled = now === SIZES[0];
      box.querySelector('[data-fs="1"]').disabled = now === SIZES[SIZES.length - 1];
    }
    document.querySelectorAll('.CodeMirror').forEach((el) => { if (el.CodeMirror) el.CodeMirror.refresh(); });   // cursor, line heights, guides
  }
  function set(v) { size = v; try { localStorage.setItem(KEY, String(v)); } catch (e) { /* this visit only */ } apply(); }

  function start() {
    const theme = document.getElementById('theme-toggle-btn'); if (!theme || box) return;
    const b = box = document.createElement('span'); b.className = 'fs-box'; b.title = 'Font size, on every page';
    b.innerHTML = '<button type="button" data-fs="-1" title="Smaller text, on every page" aria-label="Smaller text">A−</button>' +
      '<select title="Font size, on every page" aria-label="Font size"><option value="0">auto</option>' +
      SIZES.map((n) => '<option value="' + n + '">' + n + '</option>').join('') + '</select>' +
      '<button type="button" data-fs="1" title="Bigger text, on every page" aria-label="Bigger text">A+</button>';
    b.addEventListener('click', (e) => {
      const x = e.target.closest('[data-fs]'); if (!x) return;
      e.stopPropagation();
      set(SIZES[Math.max(0, Math.min(SIZES.length - 1, SIZES.indexOf(size || AUTO) + +x.dataset.fs))]);
    });
    b.querySelector('select').addEventListener('change', (e) => set(+e.target.value));
    theme.parentNode.insertBefore(b, theme);
    apply();
  }
  apply();
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
