/*
 * 1.83.1: drag to resize every box of the Config Mgmt pages (after static/hitech-layout.js made the ribbons).
 *
 *   blue bar below a box: height     blue bar at the right: width     corner: both     double-click: automatic again
 *   gaps between split editors: drag to share the space
 *
 * Boxes above the dragged one keep their height, the ones below share what is left; dragging past the window's
 * bottom scrolls. Heights are remembered per set of open boxes, so folding a box gives its room to the others.
 */
window.HiSize = (function () {
  'use strict';
  const KEY = 'hitech.boxsize.v1';
  const read = () => { try { return JSON.parse(localStorage.getItem(KEY) || '{}'); } catch (e) { return {}; } };
  const write = (f) => { try { const s = read(); f(s); localStorage.setItem(KEY, JSON.stringify(s)); } catch (e) {} };
  const refresh = (root) => root.querySelectorAll('.CodeMirror').forEach((c) => c.CodeMirror && c.CodeMirror.refresh());

  function drag(e, grip, cursor, move, done) {
    if (e.button) return;
    e.preventDefault(); e.stopPropagation();
    grip.classList.add('on'); grip.setPointerCapture(e.pointerId);
    document.body.classList.add('hz-drag'); document.body.style.cursor = cursor;
    let last = e, raf = 0;
    const run = () => { raf = 0; move(last); };
    const mv = (ev) => { last = ev; if (!raf) raf = requestAnimationFrame(run); };
    const tick = setInterval(() => move(last, true), 40);       // for scrolling while the pointer rests at the edge
    const up = () => {
      clearInterval(tick); if (raf) { cancelAnimationFrame(raf); raf = 0; } move(last);
      grip.removeEventListener('pointermove', mv); grip.removeEventListener('pointerup', up); grip.removeEventListener('pointercancel', up);
      grip.classList.remove('on'); document.body.classList.remove('hz-drag'); document.body.style.cursor = ''; done();
    };
    grip.addEventListener('pointermove', mv); grip.addEventListener('pointerup', up); grip.addEventListener('pointercancel', up);
  }
  const grip = (box, cls) => { const g = document.createElement('div'); g.className = 'hz ' + cls; g.title = 'Drag to resize. Double-click: automatic size'; box.appendChild(g); return g; };

  /* list(): the resizable boxes of one column, top to bottom; shown(box): it is on the page now (its tab is in front); col scrolls */
  function column(col, list, shown) {
    const boxes = () => list().filter((b) => b.offsetParent || b.getClientRects().length);
    const open = () => list().filter((b) => b.classList.contains('open') && (!shown || shown(b)));
    const setKey = () => open().map((b) => b.dataset.key).join('+');
    const setH = (b, h) => { b.classList.toggle('hz-h', !!h); b.style.height = h ? h + 'px' : ''; };
    const setW = (b, w) => { b.style.width = w ? w + 'px' : ''; };
    function apply() {
      const s = read(), hs = (s.h || {})[setKey()] || {}, ws = s.w || {}, on = open();
      list().forEach((b) => { const o = on.includes(b); setH(b, o && hs[b.dataset.key]); setW(b, o && ws[b.dataset.key]); });
    }
    function store() {
      const hs = {};
      open().forEach((b) => { if (b.classList.contains('hz-h')) hs[b.dataset.key] = parseInt(b.style.height, 10); });
      write((s) => { s.h = s.h || {}; s.h[setKey()] = hs; s.w = s.w || {};
        open().forEach((b) => { if (b.style.width) s.w[b.dataset.key] = parseInt(b.style.width, 10); else delete s.w[b.dataset.key]; }); });
    }
    function auto(b) { open().forEach((x) => setH(x, 0)); setW(b, 0); store(); refresh(col); }
    list().forEach((b) => {
      b.classList.add('hz-box');
      [['hz-b', 0, 1, 'ns-resize'], ['hz-r', 1, 0, 'ew-resize'], ['hz-c', 1, 1, 'nwse-resize']].forEach(([cls, x, y, cur]) => {
        const g = grip(b, cls);
        g.addEventListener('dblclick', () => auto(b));
        g.addEventListener('pointerdown', (e) => {
          const r = b.getBoundingClientRect(), x0 = e.clientX, y0 = e.clientY, st = col.scrollTop;
          let extra = 0, moved = false;
          drag(e, g, cur, (ev, tick) => {
            if (!moved && Math.abs(ev.clientX - x0) + Math.abs(ev.clientY - y0) < 3) return;
            if (!moved) {                                        // the boxes above stay as they are
              moved = true;
              if (y) { const on = boxes().filter((k) => open().includes(k)); on.slice(0, on.indexOf(b)).filter((k) => k.classList.contains('fill') || k.classList.contains('hz-h')).map((k) => [k, k.offsetHeight]).forEach(([k, h]) => setH(k, h)); }
            }
            if (y) {
              const edge = col.getBoundingClientRect().bottom;
              if (tick && ev.clientY > edge - 14) extra += 14;
              setH(b, Math.max(70, Math.round(r.height + ev.clientY - y0 + (extra ? 0 : col.scrollTop - st) + extra)));
              if (extra) col.scrollTop = b.offsetTop - col.offsetTop + b.offsetHeight - col.clientHeight;
            }
            if (x) { const max = col.clientWidth; const w = Math.round(r.width + ev.clientX - x0); setW(b, w >= max - 6 ? 0 : Math.max(260, w)); }
          }, () => { if (moved) store(); refresh(b); });
        });
      });
    });
    apply();
    return apply;
  }

  /* split editors: drag bars in the gaps */
  function panes(grid) {
    const key = grid.closest('[data-key]') ? grid.closest('[data-key]').dataset.key : 'x';
    let bars = [];
    const cards = () => [...grid.children].filter((c) => !c.classList.contains('hz-g') && c.offsetWidth);
    const cols = () => { const n = cards().length; return n === 4 ? 2 : Math.max(1, n); };
    const rows = () => (cards().length === 4 ? 2 : 1);
    const cur = () => read().g && read().g[key + cards().length] || {};
    const tpl = (a) => a.map((v) => 'minmax(0,' + v + 'fr)').join(' ');
    function lay(c, r) { grid.style.gridTemplateColumns = tpl(c); grid.style.gridTemplateRows = tpl(r); place(); }
    function place() {
      const g = grid.getBoundingClientRect(), k = cards();
      bars.forEach((b) => {
        const i = +b.dataset.i, v = b.dataset.d === 'c';
        const a = k[v ? i : i * cols()]; if (!a) return;
        const q = a.getBoundingClientRect();
        b.style.cssText = v ? 'left:' + (q.right - g.left) + 'px;top:0;width:8px;height:100%' : 'top:' + (q.bottom - g.top) + 'px;left:0;height:8px;width:100%';
      });
    }
    function build() {
      bars.forEach((b) => b.remove()); bars = [];
      const nc = cols(), nr = rows(), s = cur();
      const def = (grid.dataset.def || '').split(',').map(Number), d0 = nc > 1 && def.length === nc ? def : Array(nc).fill(1);
      let c = s.c && s.c.length === nc ? s.c : d0, r = s.r && s.r.length === nr ? s.r : Array(nr).fill(1);
      const add = (d, i) => {
        const b = grip(grid, 'hz-g ' + (d === 'c' ? 'hz-gc' : 'hz-gr')); b.dataset.i = i; b.dataset.d = d; bars.push(b);
        const keep = () => write((x) => { x.g = x.g || {}; x.g[key + cards().length] = { c, r }; });
        b.addEventListener('dblclick', () => { if (d === 'c') c = d0; else r = r.map(() => 1); lay(c, r); keep(); refresh(grid); });
        b.addEventListener('pointerdown', (e) => {
          const v = d === 'c', k = cards(), px = (v ? k.slice(0, nc).map((x) => x.offsetWidth) : [0, 1].map((x) => k[x * nc].offsetHeight)), p0 = v ? e.clientX : e.clientY, min = v ? 120 : 70;
          drag(e, b, v ? 'col-resize' : 'row-resize', (ev) => {
            const t = Math.max(min - px[i], Math.min(px[i + 1] - min, (v ? ev.clientX : ev.clientY) - p0));
            const n = px.map((z, j) => (j === i ? z + t : j === i + 1 ? z - t : z));
            if (v) c = n; else r = n; lay(c, r);
          }, () => { keep(); refresh(grid); });
        });
      };
      for (let i = 0; i < nc - 1; i++) add('c', i);
      for (let i = 0; i < nr - 1; i++) add('r', i);
      lay(c, r);
    }
    build();
    let n = cards().length;
    new MutationObserver(() => { const m = cards().length; if (m !== n) { n = m; build(); } }).observe(grid, { childList: true });
    const ro = new ResizeObserver(() => { const m = cards().length; if (m !== n) { n = m; build(); } else place(); });
    ro.observe(grid); if (grid.dataset.def) [...grid.children].forEach((x) => { if (!x.classList.contains('hz-g')) ro.observe(x); });   // a box that is hidden or shown again
  }
  return { column, panes };
})();
