/*
 * 1.83.0: the Config Mgmt pages fill the window, for screens with little height.
 *
 *   ribbon   a section with a thin title bar. Click the bar: open / fold. Open ribbons share the free height.
 *   auto-hide   opening one large ribbon folds the other large ones, except those with the pin 📌 on.
 *               A result ribbon opens by itself when a result arrives.
 *   Pins and open ribbons are remembered in this browser. On a tall window (900 px and more) all are pinned at first.
 *
 * The page's own elements are only moved (same ids, same listeners), so nothing else in the app changes.
 */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const KEY = 'hitech.ribbons.v1';
  const read = () => { try { return JSON.parse(localStorage.getItem(KEY) || '{}'); } catch (e) { return {}; } };
  const save = (k, v) => { try { const s = read(); s[k] = Object.assign(s[k] || {}, v); localStorage.setItem(KEY, JSON.stringify(s)); } catch (e) {} };
  const TALL = window.innerHeight >= 900;
  const el = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };
  const refresh = (root) => setTimeout(() => root.querySelectorAll('.CodeMirror').forEach((c) => c.CodeMirror && c.CodeMirror.refresh()), 0);

  /* o = {key, title, nodes, fill, open, pin, extra: [elements for the title bar], result: pre,
          into: the part of the column it sits in (a tab), opt: there only while its content is shown} */
  const tabbed = (b) => !b.closest('.rc-subtab-pane:not(.active)');      // not in a tab that is behind another tab
  function ribbon(col, o, before) {
    const st = read()[o.key] || {};
    const r = el('div', 'hrib' + (o.fill ? ' fill' : '') + (o.opt ? ' opt' : ''));
    r.dataset.key = o.key;
    const hd = el('div', 'hrib-hd', '<span class="hrib-c">▶</span><span>' + o.title + '</span>');
    const x = el('span', 'hrib-x'), sum = el('span', 'hrib-sum');
    (o.extra || []).forEach((n) => n && x.appendChild(n));
    hd.appendChild(x); hd.appendChild(sum);
    const bd = el('div', 'hrib-bd');
    (o.into || col).insertBefore(r, before || null);
    r.appendChild(hd); r.appendChild(bd);
    o.nodes.forEach((n) => n && bd.appendChild(n));
    const rt = bd.querySelectorAll('.result-toolbar');            // 1.86.0: one box, one row of buttons: they sit in the title bar
    if (rt.length === 1 && o.nodes.some((n) => n && (n.contains(rt[0]) && n.classList.contains('result-pane-wrap') || n.classList.contains('hsolo')))) {
      hd.appendChild(rt[0]); r.classList.add('one'); }
    if (o.fill) {
      bd.querySelectorAll(':scope > .input-copy-wrap, :scope > .result-pane-wrap').forEach((n) => n.classList.add('hstretch'));
      const bar = bd.querySelector(':scope > .input-copy-wrap > .hied-bar');
      if (bar) hd.appendChild(bar);                         // ✨ Format sits in the title bar
      const pin = el('button', 'hrib-pin', '📌'); pin.type = 'button';
      const set = (on) => { r.classList.toggle('pinned', on); pin.classList.toggle('on', on);
        pin.title = on ? 'Pinned: stays open. Click for auto-hide' : 'Auto-hide: folds when you open another part. Click to keep it open'; };
      set('pin' in st ? st.pin : (o.pin || TALL));
      pin.onclick = (e) => { e.stopPropagation(); const on = !r.classList.contains('pinned'); set(on); save(o.key, { pin: on }); };
      hd.appendChild(pin);
    }
    r.hsum = () => {                                          // a folded ribbon still shows how it starts
      const cm = bd.querySelector('.CodeMirror'), pre = bd.querySelector('pre');
      const t = cm && cm.CodeMirror ? cm.CodeMirror.getValue() : pre ? pre.textContent : '';
      sum.textContent = o.fill || r.classList.contains('one') ? t.trim().replace(/\s+/g, ' ').slice(0, 160) : '';
    };
    r.hopen = (on, quiet) => {
      if (on && o.fill) col.querySelectorAll('.hrib.fill.open:not(.pinned)').forEach((k) => { if (k !== r && k.closest('.hcol') === r.closest('.hcol') && tabbed(k)) k.hopen(false); });
      if (!on) r.hsum();
      r.classList.toggle('open', on); hd.firstChild.textContent = on ? '▼' : '▶';
      if (!quiet) save(o.key, { open: on });
      if (col.hzApply) col.hzApply();                         // the sizes that belong to the boxes open now
      refresh(col);
    };
    hd.addEventListener('click', (e) => { if (e.target.closest('.hrib-x, .hied-bar, .hrib-pin, .result-toolbar')) return; r.hopen(!r.classList.contains('open')); });
    r.classList.toggle('open', 'open' in st ? st.open : (o.open !== undefined ? o.open : TALL));
    hd.firstChild.textContent = r.classList.contains('open') ? '▼' : '▶';
    r.hsum();
    const pre = o.result;
    if (pre) {
      const first = pre.textContent.trim();
      new MutationObserver(() => { const t = pre.textContent.trim();
        if (r.classList.contains('open')) return;
        r.hsum(); if (t && t !== first && t !== '(none)' && t !== '(empty)') r.hopen(true, true); })
        .observe(pre, { childList: true, characterData: true, subtree: true });
    }
    return r;
  }

  const info = (...nodes) => { const d = el('details', 'hinfo', '<summary title="About this page">ⓘ</summary>'); const b = el('div');
    nodes.forEach((n) => { if (n) { n.style.margin = ''; b.appendChild(n); } }); d.appendChild(b); return d; };
  document.addEventListener('click', (e) => document.querySelectorAll('.hinfo[open]').forEach((d) => { if (!d.contains(e.target)) d.open = false; }));
  const wrapOf = (id) => {
    const n = $(id), w = n && (n.closest('.result-pane-wrap') || n.closest('.input-copy-wrap'));
    if (!n || w || !n._hiedCm) return w || n;
    const box = el('span', 'input-copy-wrap'), bar = n.parentElement.querySelector(':scope > .hied-bar');      // an editor without a wrapper
    n.parentElement.insertBefore(box, n); box.append(n, n._hiedCm.getWrapperElement()); if (bar) box.appendChild(bar);
    return box;
  };
  const lab = (text, node) => { const l = el('label', '', text + ' '); l.appendChild(node); return l; };
  const drop = (root, sel) => root.querySelectorAll(sel).forEach((n) => n.remove());

  /* a transport page with modes: the mode switch, the device and the buttons share one line */
  function modes(paneId, radio, list) {
    const pane = $(paneId); if (!pane) return;
    const sw = pane.querySelector('.cfgmgmt-submode');
    sw.querySelectorAll('label').forEach((l) => { const t = l.lastChild, m = t && t.nodeType === 3 && t.textContent.match(/^(.*\S)\s*\((.+)\)\s*$/);
      if (m) { t.textContent = m[1]; l.title = m[2]; } });      // "https-restconf (build a request)": the note becomes the tooltip
    list.forEach((m) => { m.el = $(m.id); m.bar = el('div', 'hbar'); m.build(m.el, m.bar); m.el.insertBefore(m.bar, m.el.firstChild); m.el.classList.add('hcol'); });
    const place = () => { const v = pane.querySelector('input[name="' + radio + '"]:checked').value;
      const m = list.find((k) => k.value === v) || list[0]; m.bar.insertBefore(sw, m.bar.firstChild); refresh(m.el); };
    pane.querySelectorAll('input[name="' + radio + '"]').forEach((r) => r.addEventListener('change', place));
    list.forEach((m) => { const big = [...m.el.querySelectorAll('.hrib.fill')];      // never a page with nothing open
      if (big.length && !big.some((x) => x.classList.contains('open'))) big[0].hopen(true, true); });
    place();
  }
  const acts = (bar, btnId) => { const row = $(btnId).parentElement; while (row.firstChild) bar.appendChild(row.firstChild); row.remove(); };
  const res = (root, key, title, id, o) => ribbon(root, Object.assign({ key, title, nodes: [wrapOf(id)], fill: true, result: $(id) }, o));

  function netconf() {
    const hint = document.querySelector('#cfgmgmt-pane-netconf > p'); if (hint) hint.remove();
    modes('cfgmgmt-pane-netconf', 'nc-submode', [
      { id: 'nc-jinja-mode', value: 'jinja', build(root, bar) {
        const fmt = root.querySelector('input[name="nc-jinja-fmt"]').closest('div'), labs = [...fmt.querySelectorAll('label')];
        bar.appendChild(lab('Device', $('nc-jinja-device'))); acts(bar, 'nc-jinja-render');
        ribbon(root, { key: 'nc.vars', title: 'Variables', nodes: [wrapOf('nc-jinja-vars')], extra: labs, fill: true, open: true }); fmt.remove();
        ribbon(root, { key: 'nc.tpl', title: 'Jinja2 template', nodes: [wrapOf('nc-jinja-tpl')], fill: true });
        res(root, 'nc.xml', 'Rendered XML', 'nc-jinja-rendered'); res(root, 'nc.resp', 'Device response', 'nc-jinja-resp'); drop(root, ':scope > h3'); } },
      { id: 'nc-xml-mode', value: 'xml', build(root, bar) {
        bar.appendChild(lab('Device', $('nc-xml-device'))); acts(bar, 'nc-xml-send');
        ribbon(root, { key: 'nx.xml', title: 'XML payload', nodes: [wrapOf('nc-xml-payload')], fill: true, open: true });
        res(root, 'nx.resp', 'Device response', 'nc-xml-resp'); drop(root, ':scope > h3'); } }]);
  }

  function cli() {
    modes('cfgmgmt-pane-cli', 'cli-submode', [
      { id: 'cli-jinja-mode', value: 'jinja', build(root, bar) {
        bar.appendChild(lab('Device', $('cli-jinja-device'))); acts(bar, 'cli-jinja-render');
        ribbon(root, { key: 'cj.vars', title: 'Variables (YAML)', nodes: [wrapOf('cli-jinja-vars')], fill: true, open: true });
        ribbon(root, { key: 'cj.tpl', title: 'Jinja2 template', nodes: [wrapOf('cli-jinja-tpl')], fill: true });
        res(root, 'cj.cmd', 'Rendered commands', 'cli-jinja-rendered'); res(root, 'cj.resp', 'Device output', 'cli-jinja-resp'); drop(root, ':scope > h3'); } },
      { id: 'cli-raw-mode', value: 'raw', build(root, bar) {
        bar.appendChild(lab('Device', $('cli-raw-device'))); acts(bar, 'cli-raw-send');
        ribbon(root, { key: 'cr.cmd', title: 'Commands, one per line', nodes: [wrapOf('cli-raw-cmds')], fill: true, open: true });
        res(root, 'cr.resp', 'Device output', 'cli-raw-resp'); drop(root, ':scope > h3'); } },
      { id: 'cli-interactive-mode', value: 'interactive', build(root, bar) {
        const dev = $('cli-int-device'); dev.title = 'The device must have read_only: false';
        bar.appendChild(lab('Device', dev)); acts(bar, 'cli-int-open');
        const line = $('cli-int-input').parentElement, tip = line.nextElementSibling;
        bar.appendChild(info(tip));
        const r = res(root, 'ci.term', 'Terminal', 'cli-int-term', { open: true, pin: true });
        line.style.margin = '4px'; r.querySelector('.hrib-bd').appendChild(line);
        const py = $('cli-int-export-box'), dl = $('cli-int-export-dl'), note = $('cli-int-export-note'); note.remove(); dl.remove();
        py.firstElementChild.style.display = 'none'; py.style.margin = '0'; py.classList.add('hsolo');
        ribbon(root, { key: 'ci.py', title: '🐍 Python (Netmiko)', nodes: [py], extra: [note, dl], open: true, opt: true, result: $('cli-int-export-code') }); drop(root, ':scope > h3'); } }]);
  }

  function restconf() {
    const run = (root, bar, p, sel, code, title, k) => {
      const env = $(sel).parentElement; while (env.firstElementChild) bar.appendChild(env.firstElementChild);
      env.remove(); bar.appendChild($(p + '-send'));
      bar.appendChild(info(root.querySelector(':scope > p')));
      ribbon(root, { key: k + '.code', title, nodes: [wrapOf(code)], fill: true, open: true, pin: true });
    };
    modes('cfgmgmt-pane-restconf', 'rc-submode', [
      { id: 'rc-https-mode', value: 'https', build(root, bar) {
        const store = $('rc-store'), body = store.querySelector(':scope > div'), row = body.firstElementChild;
        while (row.firstChild) bar.appendChild(row.firstChild);
        row.remove(); store.querySelector('summary').style.display = 'none'; store.open = true; store.style.margin = '0'; body.style.margin = '0';
        // 1.86.0: the open tab and the export are one column: every box has a title bar, and the next box starts right below it
        const col = el('div', 'hcol'), ex = $('rc-export'); root.appendChild(col);
        root.querySelectorAll('.rc-subtab-pane').forEach((p) => col.appendChild(p));
        const vars = $('rc-pane-vars'), pay = $('rc-pane-payload'), resp = $('rc-pane-response');
        const vhelp = vars.querySelector('p'), prow = pay.firstElementChild, plabs = [...pay.querySelectorAll(':scope > label')], hdr = resp.querySelector('details');
        ribbon(col, { into: vars, key: 'rh.vars', title: 'Variables', nodes: [wrapOf('rc-vars')], extra: [info(vhelp)], fill: true, open: true, pin: true });
        ribbon(col, { into: pay, key: 'rh.body', title: 'Body', nodes: [wrapOf('rc-payload')], extra: [...prow.children, ...plabs], fill: true, open: true, pin: true }); prow.remove();
        ribbon(col, { into: resp, key: 'rh.resp', title: 'Response', nodes: [$('rc-auth-clash'), wrapOf('rc-resp-body')], extra: [$('rc-resp-status')], fill: true, open: true, pin: true, result: $('rc-resp-body') });
        $('rc-jq-bar').firstElementChild.firstElementChild.remove();
        ribbon(col, { into: resp, key: 'rh.jq', title: 'jq filter', nodes: [$('rc-jq-bar')], opt: true, open: true });
        ribbon(col, { into: resp, key: 'rh.hdr', title: 'Response headers', nodes: [wrapOf('rc-resp-headers')], open: false }); hdr.remove();
        const x = [...ex.querySelectorAll('.rc-export-tab'), $('rc-export-jq').parentElement, ex.querySelector('[onclick^=pmExport]')];
        ribbon(col, { key: 'rh.exp', title: '🧬 Export request → code', nodes: [$('rc-export-jq-note'), wrapOf('rc-export-code')], extra: x, fill: true, open: false }); ex.remove();
      } },
      { id: 'rc-curl-mode', value: 'curl', build(root, bar) {
        run(root, bar, 'curl', 'curl-env-sel', 'curl-command', 'curl command', 'rc');
        res(root, 'rc.out', 'stdout', 'curl-stdout'); res(root, 'rc.err', 'stderr', 'curl-stderr', { open: false });
        const old = $('curl-headers-wrap'), hw = el('div', 'hsolo'); hw.style.display = 'none'; hw.appendChild(wrapOf('curl-resp-headers')); old.remove(); hw.id = old.id;
        ribbon(root, { key: 'rc.hdr', title: 'Response headers', nodes: [hw], opt: true, open: true }); bar.appendChild($('curl-meta')); drop(root, ':scope > h3'); } },
      { id: 'rc-python-mode', value: 'python', build(root, bar) {
        run(root, bar, 'py', 'py-env-sel', 'py-code', 'Python code', 'rp');
        const env = wrapOf('py-env').closest('details'); env.querySelector('summary').style.display = 'none'; env.open = true; env.style.margin = '0';
        ribbon(root, { key: 'rp.env', title: '🔑 Environment variables', nodes: [env], open: false });
        res(root, 'rp.out', 'stdout', 'py-stdout'); res(root, 'rp.err', 'stderr', 'py-stderr', { open: false });
        bar.appendChild($('py-meta')); drop(root, ':scope > h3'); } }]);
  }

  function fold(id) { const d = $(id), s = d.querySelector('summary'), t = s.textContent.trim(); s.style.display = 'none'; d.open = true; d.style.margin = '0'; return { t, d }; }

  function xpath() {
    const pane = $('cfgmgmt-pane-xpath'); if (!pane) return;
    const col = el('div', 'hcol'), bar = el('div', 'hbar'), intro = pane.querySelector(':scope > p');
    const dev = $('xpath-device').parentElement, run = $('xpath-send').parentElement, head = $('xpath-paste-toggle').parentElement;
    const expr = wrapOf('xpath-expr'), note = $('xpath-decoded-note'), hint = note.nextElementSibling, box = $('xpath-paste-box');
    while (dev.firstChild) bar.appendChild(dev.firstChild);
    while (run.firstChild) bar.appendChild(run.firstChild);
    bar.appendChild(info(intro, hint)); dev.remove(); run.remove();
    pane.insertBefore(col, pane.firstChild); col.appendChild(bar);
    const sq = fold('xq-store'); ribbon(col, { key: 'xp.saved', title: sq.t, nodes: [sq.d], open: false });
    $('xpath-expr').rows = 2; ribbon(col, { key: 'xp.expr', title: 'XPath', nodes: [expr, note], open: true }).classList.add('one');
    const r = res(col, 'xp.res', 'Result (XML)', 'xpath-result', { open: true, pin: true, extra: [$('xpath-paste-toggle'), $('xpath-paste-meta')] });
    r.querySelector('.hrib-bd').insertBefore(box, r.querySelector('.hrib-bd').firstChild); head.remove();
    ['xpath-extract', 'xpath-filter-tool'].forEach((id) => { const f = fold(id); ribbon(col, { key: 'xp.' + id, title: f.t, nodes: [f.d], open: false }); });
  }

  function python() {
    const pane = $('cfgmgmt-pane-python'); if (!pane) return;
    const col = el('div', 'hcol'), bar = el('div', 'hbar'), intro = pane.querySelector(':scope > p');
    const tabs = $('py2-tabbar'), tip = tabs.nextElementSibling, act = $('py2-run').parentElement, view = pane.querySelector(':scope > .split-bar');
    const code = $('py2-split') || $('py2-editor-wrap'), env = $('py2-env').closest('details');
    while (act.firstChild) bar.appendChild(act.firstChild);
    bar.appendChild(info(intro, tip)); act.remove();
    pane.insertBefore(col, pane.firstChild); col.appendChild(bar); bar.appendChild($('py2-meta'));
    tabs.style.margin = '3px 6px'; if (view) view.style.margin = '0';
    ribbon(col, { key: 'py.code', title: 'Code', nodes: [tabs, code], extra: [view], fill: true, open: true, pin: true });
    env.querySelector('summary').style.display = 'none'; env.open = true; env.style.margin = '0';
    ribbon(col, { key: 'py.env', title: '🔑 Environment variables', nodes: [env], open: false });
    col.appendChild($('py2-lintout'));
    res(col, 'py.out', 'stdout', 'py2-stdout'); res(col, 'py.err', 'stderr', 'py2-stderr', { open: false });
    drop(pane, ':scope > h3');
  }

  /* Ansible and Terraform: project + editor, run, output */
  function runner(p, name) {
    const panel = document.querySelector('#v18-' + name + '-section > main > .panel'); if (!panel) return;
    panel.classList.add('hfill');
    const h = panel.querySelector('h2'), intro = panel.querySelector('.ans-intro'), bar = el('div', 'hbar'), col = el('div', 'hcol');
    bar.appendChild(el('b', '', h.textContent)); bar.appendChild(info(intro)); bar.appendChild($(p + '-status')); h.remove();
    const work = panel.querySelector('.ans-work'), out = $(p + '-out'), card = out.closest('.ans-card'), obar = card.querySelector('.ans-outbar');
    panel.appendChild(bar); panel.appendChild(col);
    ribbon(col, { key: p + '.work', title: 'Project and editor', nodes: [work], fill: true, open: true });
    const forms = [card.querySelector('.ans-rtabs'), $(p + '-rt-cli'), $(p + '-rt-form')];
    ribbon(col, { key: p + '.run', title: '▶ Run', nodes: forms });
    const x = [...obar.children].filter((n) => n.id);
    ribbon(col, { key: p + '.out', title: 'Output', nodes: [out, $('ans-recap') && p === 'ans' ? $('ans-recap') : null], extra: x, fill: true, result: out });
    card.remove();
  }

  function api(name) {
    const panel = document.querySelector('#v18-' + name + '-section > main > .panel'); if (!panel) return;
    panel.classList.add('hfill');
    const h = panel.querySelector('h2'), top = panel.querySelector('.apix-top');
    top.insertBefore(info(panel.querySelector('.apix-intro')), top.firstChild);
    top.insertBefore(el('b', '', h.textContent), top.firstChild); h.remove();
  }

  /* YANG (1.96.0): the same boxes as RESTCONF. A split-grid holds boxes side by side with a drag bar between them. */
  function yang() {
    const panel = document.querySelector('#v18-yang-section > main > .panel'); if (!panel) return;
    panel.classList.add('hfill');
    const h = panel.querySelector('h2'), intro = panel.querySelector(':scope > p'), tabs = panel.querySelector('.yang-main-tab').parentElement;
    intro.style.margin = ''; const i = info(intro);
    tabs.insertBefore(i, tabs.firstChild); tabs.insertBefore(el('b', '', h.textContent), tabs.firstChild);
    tabs.style.marginBottom = '6px'; tabs.style.alignItems = 'center'; tabs.style.flex = 'none'; h.remove();
    const field = (bar) => bar.querySelectorAll(':scope > div').forEach((d) => { if (d.querySelector(':scope > label')) d.classList.add('hf'); });
    const big = (root, key, title, node, o) => ribbon(root, Object.assign({ key, title, nodes: [node], fill: true, open: true, pin: true }, o));

    const x = $('yang-tab-explore'), bar = el('div', 'hbar'); x.classList.add('hcol');
    [...x.querySelectorAll(':scope > div')].filter((d) => d.id !== 'yang-x-treehost').forEach((d) => { while (d.firstChild) bar.appendChild(d.firstChild); d.remove(); });
    field(bar); x.insertBefore(bar, x.firstChild);
    big(x, 'ye.tree', '🌲 YANG tree', $('yang-x-treehost'));

    const n = $('yang-tab-nc'); n.classList.add('hcol'); field($('yang-nc2-bar')); field($('yang-nc2-mods'));
    big(n, 'yn.tree', '🌲 YANG tree', $('yang-nc2-treehost'));
    big(n, 'yn.io', 'RPC and device reply', $('yang-nc2-io'));
    const f = fold('yang-nc2-postproc'); ribbon(n, { key: 'yn.xf', title: f.t, nodes: [f.d], open: false });
    ribbon(n, { key: 'yn.saved', title: 'Saved NETCONF operations', nodes: [$('yang-nc2-saved')], open: false });

    const c = $('yang-tab-rc'); c.classList.add('hcol');
    const cb = c.querySelector(':scope > div'); cb.className = 'hbar'; cb.style.cssText = ''; field(cb);
    big(c, 'yr.list', 'Your endpoints', $('yang-rc-ep'));

    // beside the tree: three boxes to fold and to drag
    const side = $('yang-detail-pane'); side.classList.add('hcol');
    big(side, 'yd.node', 'Node detail', $('yang-detail-box'), { extra: [$('yang-detail-copy')], fill: false });      // as high as their text; the column scrolls
    big(side, 'yd.gen', 'Generated paths', $('yang-gen-box'), { fill: false });
    big(side, 'yd.ops', 'API operations', $('yang-ops-box'), { fill: false });

    const KD = 'hitech.yang.details', dt = $('yang-detail-toggle');
    const details = (on) => { side.style.display = on ? '' : 'none'; dt.classList.toggle('on', on); try { localStorage.setItem(KD, on ? '1' : '0'); } catch (e) {} };
    let was = '1'; try { was = localStorage.getItem(KD) || '1'; } catch (e) {}
    details(was === '1'); dt.onclick = () => details(side.style.display === 'none');
    panel.querySelectorAll('.yc-max').forEach((b) => { b.onclick = () => {
      const card = b.closest('.yc'), on = !card.classList.contains('yc-one');
      [...card.parentElement.children].forEach((k) => { if (k !== card && k.classList.contains('yc')) k.style.display = on ? 'none' : ''; });
      card.classList.toggle('yc-one', on); b.classList.toggle('on', on); refresh(card.parentElement);
    }; });
    const btns = [$('yang-sec-collapse'), $('yang-sec-expand')], onRepo = () => btns.forEach((b) => { b.style.display = $('yang-tab-repo').style.display === 'none' ? '' : 'none'; });
    onRepo(); panel.querySelectorAll('.yang-main-tab[data-ytab]').forEach((t) => t.addEventListener('click', () => setTimeout(onRepo, 0)));
    const all = (on) => [x, n, c].filter((t) => t.offsetParent).forEach((t) => t.querySelectorAll('.hrib').forEach((k) => k.hopen(on)));
    $('yang-sec-collapse').onclick = () => all(false); $('yang-sec-expand').onclick = () => all(true);
  }

  function init() {
    const hdr = document.querySelector('body > header');
    const size = () => document.documentElement.style.setProperty('--hdr-h', hdr.offsetHeight + 'px');
    size(); new ResizeObserver(size).observe(hdr);
    document.querySelector('#v18-cfgmgmt-section > main > .panel').classList.add('hfill');
    [netconf, cli, restconf, xpath, python, () => runner('ans', 'ansible'), () => runner('tf', 'terraform'), () => api('cmlapi'), () => api('nbapi'), yang]
      .forEach((f) => { try { f(); } catch (e) { console.error('layout', f.name, e); } });
    document.querySelectorAll('.v18-nav-item').forEach((n) => n.addEventListener('click', () => refresh(document)));
    document.querySelectorAll('.hcol').forEach((c) => { const own = () => [...c.querySelectorAll('.hrib')].filter((x) => x.closest('.hcol') === c);
      if (own().length) c.hzApply = HiSize.column(c, own, (b) => tabbed(b) && getComputedStyle(b).display !== 'none'); });
    const rc = $('rc-pane-response') && $('rc-pane-response').parentElement;       // another tab, or the jq box comes or goes: other boxes are open
    if (rc && rc.hzApply) { const again = () => setTimeout(() => { rc.hzApply(); refresh(rc); }, 0);
      document.querySelectorAll('#rc-subtab-bar .rc-subtab').forEach((t) => t.addEventListener('click', again));
      new MutationObserver(again).observe($('rc-jq-bar'), { attributes: true, attributeFilter: ['style'] }); }
    document.querySelectorAll('.hfill .split-grid').forEach((g) => HiSize.panes(g));
    let t; window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(() => refresh(document), 150); });
  }
  // after the page has made its editors and result toolbars (they are made on DOMContentLoaded)
  if (document.readyState === 'complete') setTimeout(init, 0); else window.addEventListener('load', () => setTimeout(init, 0));
})();
