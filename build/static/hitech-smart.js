/*
 * 1.84.0: help while you type, like VS Code, in the editors of hitech-editor.js.
 *
 *   Ansible (.yml)    play and task keywords, all modules of the installed collections with their options, choices, hosts,
 *                     variables and files of the project. Checks: unknown keyword / module / option, missing option, wrong
 *                     choice, unknown host or variable, a register: that is used wrongly indented ...
 *   Jinja2 (.j2)      variables of the project, filters, tests, tags; the same checks (also inside {{ }} in YAML)
 *   Terraform (.tf)   var. local. resource and data names of the folder, functions; unknown names and ACI attributes
 *   Python (.py)      Jedi on the server (tools/smart_help.py): suggestions, parameters, help, go to definition
 *
 * Keys: Ctrl+Space suggestions · Ctrl+. fix · F8 next problem · F12 or Ctrl+click definition · hover = help
 * Data: static/ansible/schema.json (tools/make_ansible_schema.py), /api/smart/*
 */
(function () {
  'use strict';
  if (!window.CodeMirror) return;
  const CM = window.CodeMirror, Pos = CM.Pos;
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
  const has = (o, k) => Object.prototype.hasOwnProperty.call(o || {}, k);

  // ------------------------------------------------------------------ data
  let AS = null, AP = null;
  function schema() {
    if (!AP) AP = fetch('/static/ansible/schema.json').then((r) => (r.ok ? r.json() : null)).then((j) => {
      if (j) { AS = j; AS.short = {}; Object.keys(j.m).forEach((n) => { const s = n.split('.').pop(); if (!AS.short[s] || n.startsWith('ansible.builtin.')) AS.short[s] = n; });
        AS.fs = {}; Object.keys(j.f).forEach((n) => { AS.fs[n.split('.').pop()] = j.f[n]; AS.fs[n] = j.f[n]; });
        AS.ts = {}; Object.keys(j.t).forEach((n) => { AS.ts[n.split('.').pop()] = j.t[n]; AS.ts[n] = j.t[n]; });
        relintAll(); }
      return j; }).catch(() => null);
    return AS;
  }
  const CTX = {};                                            // names in a project: {'ansible/name': {at, d}}
  function ctx(ed) {
    const c = ed.ctx; if (c && c.get) return c.get(); if (!c || !c.project) return null;
    const key = c.kind + '/' + c.project + (c.kind === 'terraform' ? '/' + (c.path || '').split('/').slice(0, -1).join('/') : '');
    const e = CTX[key] || (CTX[key] = { at: 0, d: null });
    if (Date.now() - e.at > 60000 && !e.busy) {
      e.busy = true; e.at = Date.now();
      const f = c.kind === 'terraform' ? (c.path || '').split('/').slice(0, -1).join('/') : '';
      fetch('/api/smart/' + c.kind + '?project=' + encodeURIComponent(c.project) + (f ? '&folder=' + encodeURIComponent(f) : ''))
        .then((r) => r.json()).then((d) => { if (d && d.ok) { e.d = d; relintAll(); } }).catch(() => {}).finally(() => { e.busy = false; });
    }
    return e.d;
  }
  function changed(kind, project) { Object.keys(CTX).forEach((k) => { if (k === kind + '/' + project || k.startsWith(kind + '/' + project + '/')) CTX[k].at = 0; }); relintAll(); }
  const EDITORS = new Set();
  let relT = 0;
  function relintAll() { clearTimeout(relT); relT = setTimeout(() => EDITORS.forEach((cm) => { if (!cm.getWrapperElement().isConnected) EDITORS.delete(cm); else if (cm.getWrapperElement().offsetParent && cm.performLint) cm.performLint(); }), 60); }

  function near(w, list) {                                   // the name you probably meant
    const srt = (x) => x.toLowerCase().split('').sort().join(''), ws = srt(w), swap = w.length > 2 && list.find((x) => x.length === w.length && x !== w && x[0].toLowerCase() === w[0].toLowerCase() && srt(x) === ws);
    if (swap) return swap;                                    // two letters changed places
    const d = (a, b) => { const p = Array.from({ length: b.length + 1 }, (_, i) => i);
      for (let i = 1; i <= a.length; i++) { let q = p[0]; p[0] = i; for (let j = 1; j <= b.length; j++) { const t = p[j]; p[j] = Math.min(p[j] + 1, p[j - 1] + 1, q + (a[i - 1] === b[j - 1] ? 0 : 1)); q = t; } } return p[b.length]; };
    let best = null, bs = 99; const lw = w.toLowerCase();
    for (const x of list) { if (Math.abs(x.length - w.length) > 3) continue; const s = d(lw, x.toLowerCase()) + (x[0].toLowerCase() === lw[0] ? 0 : .5); if (s < bs) { bs = s; best = x; } }
    return best && best !== w && bs <= Math.max(1, Math.min(3, w.length * .34)) ? best : null;
  }
  const issue = (line, a, b, message, severity, fix) => ({ from: Pos(line, a), to: Pos(line, Math.max(b, a + 1)), message, severity: severity || 'error', fix });
  const mean = (x) => (x ? ". Did you mean '" + x + "'?" : '');

  // ------------------------------------------------------------------ YAML with positions
  // -> [{line, col, type: 'key'|'item'|'text', key, end (column after the key), value, vcol, up (parent), kids, block, flow}]
  const KEY = /^("(?:[^"\\]|\\.)*"|'[^']*'|[^\s#\-:{[&*!|>'"%@`,][^#]*?|-[^\s#][^#]*?)\s*:(?=\s|$)/;
  function yaml(text) {
    const out = [], st = [], L = text.split('\n');
    const root = { line: -1, col: -1, type: 'root', kids: [], up: null };
    let skip = -1, close = null;                             // inside a  key: |  block; inside an open { [ or "
    const depth = (s, d0) => { let d = d0, q = null; for (let i = 0; i < s.length; i++) { const c = s[i]; if (q) { if (c === '\\' && q === '"') i++; else if (c === q) q = null; continue; } if (c === '"' || c === "'") q = c; else if (c === '#' && /\s/.test(s[i - 1] || ' ')) break; else if ('{['.includes(c)) d++; else if ('}]'.includes(c)) d--; } return d; };
    for (let n = 0; n < L.length; n++) {
      const s = L[n], ind = s.length - s.trimStart().length;
      if (close) { if (close.q) { const k = s.replace(/\\./g, '  ').indexOf(close.q); if (k >= 0) close = null; } else { close.d = depth(s, close.d); if (close.d <= 0) close = null; } continue; }
      if (!s.trim()) continue;
      if (skip >= 0) { if (ind > skip) continue; skip = -1; }
      if (/^\s*#/.test(s) || /^(---|\.\.\.)(\s|$)/.test(s) || /^%/.test(s)) continue;
      let c = ind, last = null;
      const push = (node) => { while (st.length) { const t = st[st.length - 1]; if (t.col > node.col || (t.col === node.col && !(node.type === 'item' && t.type === 'key'))) st.pop(); else break; }
        node.up = st.length ? st[st.length - 1] : root; node.kids = []; node.up.kids.push(node); st.push(node); out.push(node); last = node; };
      while (/^-(\s|$)/.test(s.slice(c))) { push({ line: n, col: c, type: 'item' }); c++; while (s[c] === ' ') c++; }
      const rest = s.slice(c); if (!rest.trim() || rest[0] === '#') continue;
      const m = rest.match(KEY); let v, vc;
      if (m) { push({ line: n, col: c, type: 'key', key: m[1].replace(/^["']|["']$/g, ''), end: c + m[1].length });
        v = rest.slice(m[0].length); vc = c + m[0].length + (v.length - v.trimStart().length); v = v.trim(); }
      else { v = rest.trim(); vc = c; if (last) last.scalar = true; else { push({ line: n, col: c, type: 'text' }); } }
      const val = /^["']/.test(v) ? v : v.replace(/\s+#.*$/, '').replace(/^#.*$/, '');
      last.value = val; last.vcol = vc;
      if (/^(![\w!.]+\s+)?[|>][-+0-9]*$/.test(val)) { skip = m ? last.col : ind; last.block = true; continue; }
      if (/^["']/.test(val)) { const q = val[0], b = val.slice(1).replace(q === '"' ? /\\./g : /''/g, '  '); if (b.indexOf(q) < 0) { close = { q }; last.flow = true; } }
      else if (/^[{[]/.test(val) && !/^\{[{%]/.test(val)) { last.flow = true; const d = depth(val, 0); if (d > 0) close = { d }; }
    }
    out.root = root; return out;
  }
  const kid = (n, k) => n && n.kids.find((x) => x.type === 'key' && x.key === k);
  const TASKS = ['tasks', 'pre_tasks', 'post_tasks', 'handlers', 'block', 'rescue', 'always'];
  const WITH = /^with_\w+$/;
  const MORE = { task: { local_action: 'Run the module here, not on the device', block: 'A group of tasks', rescue: 'Tasks to run when the block fails', always: 'Tasks that always run after the block', args: 'Options of the module', listen: 'Handlers: a topic to listen to' },
    play: { import_playbook: 'Run another playbook here', hosts: 'The devices or groups to run on' } };
  const isKw = (k) => (AS && has(AS.k.task, k)) || has(MORE.task, k) || WITH.test(k) || k === '<<';
  const known = (name) => (AS.m[name] ? name : !name.includes('.') && AS.short[name] ? AS.short[name] : name.startsWith('ansible.legacy.') && AS.short[name.slice(15)] || null);

  function fileKind(doc, path) {
    const top = doc.root.kids, p = path || '';
    if (top.length && top.every((x) => x.type === 'item')) {
      if (top.some((x) => kid(x, 'hosts') || kid(x, 'import_playbook') || kid(x, 'tasks') || kid(x, 'roles') || kid(x, 'host'))) return 'playbook';
      if (/(^|\/)(tasks|handlers)\//.test(p) || (AS && top.some((x) => x.kids.some((k) => k.type === 'key' && (/^\w+\.\w+\.\w+$/.test(k.key) || (known(k.key) && (k.kids.length || k.flow || k.block || FREE.test(known(k.key)))) || (has(AS.k.task, k.key) && !has(AS.k.play, k.key) && k.key !== 'action')))))) return 'tasks';
      if (!p || /\.ya?ml$/.test(p) && !/(vars|defaults|meta|molecule|inventor|collections|requirements)/.test(p)) return top.some((x) => { const ks = x.kids.filter((k) => k.type === 'key' && k.key !== 'name'); return kid(x, 'name') && (!ks.length || !AS || ks.some((k) => has(AS.k.play, k.key) || near(k.key, ['hosts', 'tasks', 'gather_facts', 'connection']))); }) ? 'playbook' : 'data';
      return 'data';
    }
    if (/(host_vars|group_vars|(^|\/)(vars|defaults))\//.test(p)) return 'vars';
    if (/(^|\/)(inventor[^/]*|hosts[^/]*)(\/|\.ya?ml$)/.test(p) || kid(doc.root, 'all') || top.some((x) => kid(x, 'hosts') || kid(x, 'children'))) return 'inventory';
    return top.length ? 'vars' : 'empty';
  }
  // what a node is: {is: 'play'|'task'|'role'|'options'|'plays'|'tasks'|'vars'|..., mod, opts}
  function role(n, kind) {
    if (!n) return { is: '' };
    if (n.type === 'root') return { is: kind === 'playbook' || kind === 'empty' ? 'plays' : kind === 'tasks' ? 'tasks' : kind };
    const u = role(n.up, kind);
    if (n.type === 'item') return u.is === 'plays' ? { is: 'play' } : u.is === 'tasks' ? { is: 'task' } : u.is === 'roles' ? { is: 'role' } : u.is === 'optlist' ? { is: 'options', mod: u.mod, opts: u.opts } : { is: '' };
    if (n.type !== 'key') return { is: '' };
    if (u.is === 'play') return TASKS.includes(n.key) ? { is: 'tasks' } : n.key === 'roles' ? { is: 'roles' } : { is: n.key === 'vars' ? 'vars' : n.key };
    if (u.is === 'task') {
      if (['block', 'rescue', 'always'].includes(n.key)) return { is: 'tasks' };
      if (n.key === 'vars') return { is: 'vars' };
      if (n.key === 'args' && AS) { const m = n.up.kids.find((k) => k.type === 'key' && !isKw(k.key)); const f = m && known(m.key); return f ? { is: 'options', mod: f, opts: AS.m[f].o, args: true } : { is: '' }; }
      if (n.key === 'loop_control') return { is: 'options', mod: 'loop_control', opts: LOOP };
      if (isKw(n.key) || !AS) return { is: n.key };
      const f = known(n.key); return f ? (/\.set_fact$/.test(f) ? { is: 'vars', mod: f } : { is: 'options', mod: f, opts: AS.m[f].o }) : { is: 'unknown' };
    }
    if (u.is === 'role') return { is: n.key };
    if (u.is === 'options') { const o = option(u.opts, n.key); if (!o || !o.o) return { is: 'value', opt: o, mod: u.mod }; return { is: o.t === 'list' ? 'optlist' : 'options', mod: u.mod, opts: o.o, sub: n.key }; }
    if (u.is === 'optlist') { return { is: '' }; }
    if (u.is === 'inventory' || u.is === 'group') return { is: 'group' };
    return { is: '' };
  }
  const LOOP = { loop_var: { t: 'str', s: 'Name of the loop variable (default: item)' }, index_var: { t: 'str', s: 'Name of a counter, from 0' }, label: { t: 'str', s: 'What to print for each round' }, pause: { t: 'float', s: 'Seconds to wait between rounds' }, extended: { t: 'bool', s: 'More loop information in ansible_loop' }, extended_allitems: { t: 'bool', s: 'Keep all items in ansible_loop' }, break_when: { t: 'list', s: 'Stop the loop when this is true' } };
  function option(opts, k) { if (has(opts, k)) return opts[k]; for (const n in opts || {}) if ((opts[n].a || []).includes(k)) return opts[n]; return null; }
  const FREE = /\.(command|shell|raw|script|meta|include_tasks|import_tasks|include_role|import_role|include_vars|import_playbook|win_command|win_shell|add_host|group_by|include)$/;
  const plain = (v) => (v || '').replace(/^(["'])(.*)\1$/, '$2');
  const isTpl = (v) => /\{\{|\{%/.test(v || '');

  // ------------------------------------------------------------------ Ansible: checks
  function lintOptions(n, r, out) {
    const names = Object.keys(r.opts), short = r.sub || r.mod.split('.').pop(), got = new Set();
    n.kids.filter((k) => k.type === 'key').forEach((k) => {
      if (k.key === '<<' || isTpl(k.key)) { got.all = true; return; }
      const o = option(r.opts, k.key);
      if (!o && /\.add_host$/.test(r.mod)) return;            // takes any variable
      if (!o) {
        const m = near(k.key, names);
        out.push(issue(k.line, k.col, k.end, short + " has no option '" + k.key + "'" + (m ? mean(m) : '. It has: ' + names.slice(0, 14).join(', ') + (names.length > 14 ? ' …' : '')), 'error', m && { text: m, title: "Change to '" + m + "'" }));
        return;
      }
      for (const x in r.opts) if (r.opts[x] === o) got.add(x);
      const v = plain(k.value);
      if (v && !k.block && !k.flow && !k.kids.length && !isTpl(v)) {
        if (o.c && o.t !== 'list' && !o.c.some((c) => String(c) === v || (o.t === 'bool')) && !(o.c.every((c) => ['yes', 'no'].includes(c)) && /^(true|false)$/i.test(v))) {
          const m = near(v, o.c.map(String)); out.push(issue(k.line, k.vcol, k.vcol + k.value.length, "'" + v + "' is not possible here. Choose: " + o.c.join(', '), 'error', m && { text: m, title: "Change to '" + m + "'" })); }
        else if (o.t === 'bool' && !/^(true|false|yes|no|on|off|y|n|t|f|0|1)$/i.test(v)) out.push(issue(k.line, k.vcol, k.vcol + k.value.length, k.key + ' must be true or false', 'error'));
        else if (o.t === 'int' && !/^[-+]?[\d_]+$|^0x/i.test(v)) out.push(issue(k.line, k.vcol, k.vcol + k.value.length, k.key + ' must be a whole number', 'error'));
      }
      if (o.o) { const q = { mod: r.mod, opts: o.o, sub: k.key }; if (o.t === 'list') k.kids.filter((i) => i.type === 'item').forEach((i) => { if (i.kids.length) lintOptions(i, q, out); }); else if (k.kids.length) lintOptions(k, q, out); }
    });
    return got;
  }
  function lintTask(n, out) {
    const keys = n.kids.filter((k) => k.type === 'key'); if (!keys.length) return;
    const mods = [];
    keys.forEach((k) => {
      if (isKw(k.key) || isTpl(k.key)) return;
      const f = known(k.key);
      if (f) { mods.push([k, f]); return; }
      const ns = k.key.split('.').slice(0, 2).join('.'), mine = Object.keys(AS.m).some((m) => m.startsWith(ns + '.'));
      if (k.key.includes('.') && !mine) { mods.push([k, null]); return; }          // a collection this app does not have
      const kw = Object.keys(AS.k.task).concat(Object.keys(MORE.task));
      const owner = keys.map((x) => known(x.key)).find((m) => m && option(AS.m[m].o, k.key));
      const m = near(k.key, kw) || near(k.key, k.key.includes('.') ? Object.keys(AS.m) : Object.keys(AS.short));
      if (owner) out.push(issue(k.line, k.col, k.end, "'" + k.key + "' is an option of " + owner.split('.').pop() + ': move it 2 spaces to the right, under the module', 'error', { indent: 2, title: 'Move it under ' + owner.split('.').pop() }));
      else out.push(issue(k.line, k.col, k.end, "'" + k.key + "' is not a task keyword or a module of the installed collections" + mean(m), m || k.key.includes('.') ? 'error' : 'warning', m && { text: AS.short[m] && !kw.includes(m) ? AS.short[m] : m, title: "Change to '" + (AS.short[m] && !kw.includes(m) ? AS.short[m] : m) + "'" }));
      mods.push([k, null]);
    });
    const blk = ['block', 'rescue', 'always'].some((b) => kid(n, b)), act = kid(n, 'action') || kid(n, 'local_action');
    if (!mods.length && !blk && !act) out.push(issue(keys[0].line, keys[0].col, keys[0].end, 'This task has no module: it does nothing. Add one, e.g. ansible.builtin.debug:', 'error'));
    mods.filter((m) => m[1]).slice(1).forEach(([k]) => out.push(issue(k.line, k.col, k.end, 'A task can have only one module. Start a new task: - name: …', 'error')));
    mods.forEach(([k, f]) => {
      if (!f || /\.set_fact$/.test(f)) return;
      const M = AS.m[f], got = lintOptions(k, { mod: f, opts: M.o }, out), args = kid(n, 'args');
      if (M.x) out.push(issue(k.line, k.col, k.end, f + ' is deprecated: it will be removed from Ansible', 'warning'));
      if (k.flow || k.block || got.all || args || (k.value && !k.kids.length)) return;
      const miss = Object.keys(M.o).filter((o) => M.o[o].q && !got.has(o) && !kid(n, o));
      if (miss.length && !FREE.test(f)) out.push(issue(k.line, k.col, k.end, f.split('.').pop() + ' needs: ' + miss.join(', '), 'error', { options: miss, title: 'Add ' + miss.join(', ') }));
    });
    const w = kid(n, 'when'); if (w && /\{\{/.test(w.value || '')) out.push(issue(w.line, w.vcol, w.vcol + w.value.length, 'when: needs no {{ }}. Write the name only', 'warning'));
    n.kids.forEach((k) => { if (['block', 'rescue', 'always'].includes(k.key)) k.kids.forEach((i) => i.type === 'item' && lintTask(i, out)); });
  }
  function lintPlay(n, out, c) {
    const kw = Object.assign({}, AS.k.play, MORE.play);
    n.kids.filter((k) => k.type === 'key').forEach((k) => {
      if (!has(kw, k.key) && k.key !== 'ansible.builtin.import_playbook') {
        const m = near(k.key, Object.keys(kw)), mod = known(k.key);
        out.push(issue(k.line, k.col, k.end, mod ? "'" + k.key + "' is a module: it belongs to a task, under tasks:" : "'" + k.key + "' is not a keyword of a play" + mean(m), 'error', !mod && m && { text: m, title: "Change to '" + m + "'" }));
      }
      if (TASKS.includes(k.key)) k.kids.forEach((i) => { if (i.type === 'item') lintTask(i, out); else if (i.type === 'key') out.push(issue(i.line, i.col, i.end, 'A task starts with a dash: - ' + i.key + ':', 'error', { insert: '- ', title: 'Add the dash' })); });
    });
    const h = kid(n, 'hosts');
    if (!h && !kid(n, 'import_playbook') && !kid(n, 'ansible.builtin.import_playbook') && n.kids.length) { if (!kid(n, 'host')) out.push(issue(n.line, n.col, n.col + 1, 'This play has no hosts:', 'error')); }
    if (h && h.value && c && c.hosts.length + c.groups.length > 2 && !isTpl(h.value) && !h.flow) {
      const all = c.hosts.concat(c.groups, ['localhost', '127.0.0.1']); let at = h.vcol + (/^["']/.test(h.value) ? 1 : 0);
      plain(h.value).split(/([,:&!]+|\s+)/).forEach((p) => { if (p && !/^[,:&!\s]+$/.test(p) && !/[*?~[\]]/.test(p) && !all.includes(p)) { const m = near(p, all); out.push(issue(h.line, at, at + p.length, "No host or group '" + p + "' in the inventory of this project" + mean(m), 'warning', m && { text: m, title: "Change to '" + m + "'" })); } at += p.length; });
    }
  }
  function lintAnsible(text, ed) {
    if (!schema() || !text.trim()) return [];
    const doc = yaml(text), path = ed.ctx && ed.ctx.path, kind = fileKind(doc, path), c = ctx(ed), out = [];
    if (kind === 'playbook') doc.root.kids.forEach((i) => lintPlay(i, out, c));
    else if (kind === 'tasks') doc.root.kids.forEach((i) => lintTask(i, out));
    if (c && c.hv && path) { const h = c.hv.find((x) => x[0] === path); if (h && c.hosts.length && !c.hosts.includes(h[1]) && !h[1].startsWith('.')) { const m = near(h[1], c.hosts); out.push(issue(0, 0, 1, "The inventory has no host '" + h[1] + "', so this file is not used" + (m ? ". The host is called '" + m + "': rename the file" : ''), 'warning')); } }
    if (kind === 'playbook' || kind === 'tasks') lintNames(text, ed, out, true);
    return out;
  }

  // ------------------------------------------------------------------ Jinja: names, filters, tests
  const MAGIC = new Set('item omit hostvars groups group_names inventory_hostname inventory_hostname_short inventory_dir inventory_file play_hosts playbook_dir role_path role_name environment vars true false none True False None and or not in is if else elif for loop self super varargs kwargs caller lookup query q range dict lipsum cycler joiner namespace now undef url_for recursive ignore missing with without context import from as scoped required'.split(' '));
  const JTESTS = 'defined undefined none string number integer float boolean mapping iterable sequence sameas even odd divisibleby eq equalto ne lt le gt ge lower upper in escaped callable filter test true false'.split(' ');
  const JFILT = 'abs attr batch capitalize center count d default dictsort e escape filesizeformat first float forceescape format groupby indent int items join last length list lower map max min pprint random reject rejectattr replace reverse round safe select selectattr slice sort string striptags sum title tojson trim truncate unique upper urlencode urlize wordcount wordwrap xmlattr'.split(' ');
  // every {{ }} and {% %} with its place; bare: also the values of when: until: ... which are expressions without braces
  function expressions(text, yml) {
    const out = [], re = /\{\{([\s\S]*?)\}\}|\{%-?([\s\S]*?)%\}|\{#[\s\S]*?#\}/g; let m;
    const clean = yml ? text.replace(/^(\s*)#.*$/gm, (x) => ' '.repeat(x.length)) : text;
    while ((m = re.exec(clean))) { const s = m[1] !== undefined ? m[1] : m[2]; if (s !== undefined) out.push({ s, i: m.index + m[0].indexOf(s), tag: m[2] !== undefined }); }
    if (yml) { const r2 = /^([ \t]*(?:- )?(?:when|until|failed_when|changed_when|that):[ \t]+)(?!["'{[|>]|true\b|false\b)(\S.*)$/gm; while ((m = r2.exec(clean))) if (!/\{\{/.test(m[2])) out.push({ s: m[2].replace(/\s#.*$/, ''), i: m.index + m[1].length }); }
    return out;
  }
  function locals(text, yml) {                                // names this file makes itself
    const s = new Set(); let m;
    const add = (re, n) => { while ((m = re.exec(text))) m[n || 1].split(',').forEach((x) => s.add(x.trim().replace(/[=].*/, '').trim())); };
    add(/\{%-?\s*for\s+([\w,\s]+?)\s+in\b/g); add(/\{%-?\s*set\s+([\w,\s]+?)\s*(?:=|%|-%)/g); add(/\{%-?\s*macro\s+\w+\s*\(([^)]*)\)/g); add(/\{%-?\s*macro\s+(\w+)/g); add(/\{%-?\s*(?:import|from)\s[^%]*?(?:import|as)\s+([\w,\s]+?)\s*-?%/g); add(/\{%-?\s*with\s+(\w+)/g); add(/\{%-?\s*call\s*\(([^)]*)\)/g);
    add(/\bfor\s+([\w,\s]+?)\s+in\b/g);
    if (yml) { add(/^\s*(?:- )?(?:register|loop_var|index_var):\s*["']?([\w]+)/gm);
      const doc = yaml(text); doc.forEach((n) => { if (n.type === 'key' && n.up.type === 'key' && (n.up.key === 'vars' || /(^|\.)set_fact$/.test(n.up.key))) s.add(n.key); if (n.type === 'key' && n.key === 'name' && n.up.type === 'item' && n.up.up.key === 'vars_prompt') s.add(plain(n.value)); }); }
    return s;
  }
  const TOK = /"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[A-Za-z_]\w*(?:\.[a-z_]\w*(?:\.[a-z_]\w*)?(?=\s*(?:\(|\||$|\}|%)))?|\d[\w.]*|[|.()[\]{},:=]|\S/g;
  function lintNames(text, ed, out, yml) {
    if (!schema()) return;
    const c = ctx(ed), mine = locals(text, yml), open = !c || c.open || /\binclude_vars\b|gather_facts:\s*(true|yes)/.test(text);
    const filters = Object.assign({}, AS.fs), all = c ? Object.keys(c.vars).concat([...mine]) : [];
    const LS = [0]; for (let i = 0; i < text.length; i++) if (text[i] === '\n') LS.push(i + 1);
    const at = (i) => { let a = 0, b = LS.length - 1; while (a < b) { const k = (a + b + 1) >> 1; if (LS[k] <= i) a = k; else b = k - 1; } return [a, i - LS[a]]; };
    expressions(text, yml).forEach((x) => {
      let m, prev = '', prev2 = ''; TOK.lastIndex = 0;
      const toks = []; while ((m = TOK.exec(x.s))) toks.push([m[0], m.index]);
      if (x.tag && toks.length) { if (/^(end\w+|else|macro|import|from|include|extends|block|raw|filter|call|trans|do|break|continue)$/.test(toks[0][0])) return; }
      toks.forEach(([t, k], j) => {
        const nx = (toks[j + 1] || [''])[0];
        if (/^[A-Za-z_]/.test(t)) {
          const w = t.split('.')[0], p = at(x.i + k), say = (len, msg, sev, fix) => out.push(issue(p[0], p[1], p[1] + len, msg, sev, fix));
          if (prev === '|') { if (!has(filters, t) && !has(filters, w) && !JFILT.includes(w) && !(t.includes('.') && !Object.keys(AS.f).some((f) => f.startsWith(t.split('.').slice(0, 2).join('.') + '.')))) { const n = near(t, Object.keys(filters).concat(JFILT)); say(t.length, "No filter '" + t + "'" + mean(n), 'error', n && { text: n, title: "Change to '" + n + "'" }); } }
          else if (prev === 'is' || (prev === 'not' && prev2 === 'is')) { if (t !== 'not' && !has(AS.ts, t) && !JTESTS.includes(w)) { const n = near(t, Object.keys(AS.ts).concat(JTESTS)); say(t.length, "No test '" + t + "'" + mean(n), 'error', n && { text: n, title: "Change to '" + n + "'" }); } }
          else if (prev === '.' || (nx === '=' && (toks[j + 2] || [''])[0] !== '=') || nx === '(' || MAGIC.has(w) || w.startsWith('ansible_') || mine.has(w)) { /* fine */ }
          else if (x.tag && j === 0) { /* the tag itself */ }
          else if (!open && !has(c.vars, w)) {
            // {{ x | default(..) }} and "x is defined" are safe
            const rest = x.s.slice(k + t.length); if (/^[\w.[\]'"]*\s*\|\s*(default|d)\b/.test(rest) || /^\s*is\s+(not\s+)?(defined|undefined)/.test(rest) || new RegExp('\\b' + w + '\\s+is\\s+defined').test(x.s)) { prev2 = prev; prev = t; return; }
            const n = near(w, all); say(w.length, "'" + w + "' is not defined in this project (vars, host_vars, group_vars, register)" + mean(n), 'warning', n && { text: n, title: "Change to '" + n + "'" }); }
        }
        prev2 = prev; prev = t;
      });
    });
  }

  // ------------------------------------------------------------------ Terraform
  const TF_FN = 'abs abspath alltrue anytrue base64decode base64encode basename can ceil chunklist cidrhost cidrnetmask cidrsubnet cidrsubnets coalesce coalescelist compact concat contains csvdecode dirname distinct element endswith file fileexists fileset flatten floor format formatdate formatlist indent index join jsondecode jsonencode keys length log lookup lower map matchkeys max md5 merge min nonsensitive one parseint pathexpand pow range regex regexall replace reverse sensitive setintersection setproduct setsubtract setunion sha256 signum slice sort split startswith strcontains strrev substr sum templatefile timeadd timestamp title tobool tolist tomap tonumber toset tostring transpose trim trimprefix trimspace trimsuffix try upper urlencode uuid values yamldecode yamlencode zipmap'.split(' ');
  const TF_META = ['count', 'for_each', 'provider', 'depends_on', 'lifecycle', 'provisioner', 'connection', 'dynamic', 'timeouts'];
  // text without comments and strings (${ } stays), same length
  function tfCode(text) {
    let o = '', i = 0; const n = text.length, sp = (s) => s.replace(/[^\n]/g, ' ');
    const str = () => { o += ' '; i++; while (i < n) { const d = text[i]; if (d === '\\') { o += '  '; i += 2; continue; } if ((d === '$' || d === '%') && text[i + 1] === '{') { let k = 1; o += '  '; i += 2; while (i < n && k) { const e = text[i]; if (e === '"') { str(); continue; } if (e === '{') k++; if (e === '}') k--; o += k ? e : ' '; i++; } continue; } if (d === '"' || d === '\n') { o += d === '"' ? ' ' : '\n'; i++; return; } o += ' '; i++; } };
    while (i < n) {
      const c = text[i], c2 = text.slice(i, i + 2);
      if (c === '#' || c2 === '//') { let e = text.indexOf('\n', i); if (e < 0) e = n; o += sp(text.slice(i, e)); i = e; }
      else if (c2 === '/*') { let e = text.indexOf('*/', i + 2); e = e < 0 ? n : e + 2; o += sp(text.slice(i, e)); i = e; }
      else if (c2 === '<<') { const m = text.slice(i).match(/^<<-?([A-Za-z_]\w*)[ \t]*\n[\s\S]*?\n[ \t]*\1(?=\s|$)/); if (m) { o += sp(m[0]); i += m[0].length; } else { o += c2; i += 2; } }
      else if (c === '"') str(); else { o += c; i++; }
    }
    return o;
  }
  function tfNames(text) {                                    // what this file declares (not saved yet)
    const d = { var: {}, local: {}, res: {}, data: {}, module: {} }; let m;
    const re = /^\s*(variable|resource|data|module)\s+"([^"]+)"(?:\s+"([^"]+)")?/gm;
    while ((m = re.exec(text))) { if (m[1] === 'variable') d.var[m[2]] = 1; else if (m[1] === 'module') d.module[m[2]] = 1; else if (m[3]) d[m[1] === 'data' ? 'data' : 'res'][m[2] + '.' + m[3]] = 1; }
    const l = /^\s*locals\s*\{([\s\S]*?)^\}/gm; while ((m = l.exec(text))) { const k = /^ {0,4}([A-Za-z_][\w-]*)\s*=/gm; let x; while ((x = k.exec(m[1]))) d.local[x[1]] = 1; }
    return d;
  }
  function tfBlocks(text, code, TFS) {                         // resource / data blocks with their attribute lines
    const out = [], re = /^[ \t]*(resource|data)[ \t]+"([\w-]+)"[ \t]+"([^"]*)"[ \t]*\{/gm; let m;
    while ((m = re.exec(text))) {
      if (!/\S/.test(code.slice(m.index, m.index + m[0].length))) continue;     // in a comment
      let d = 1, i = m.index + m[0].length; const s = i; while (i < code.length && d) { if (code[i] === '{') d++; else if (code[i] === '}') d--; i++; }
      out.push({ kind: m[1], type: m[2], at: m.index + m[0].indexOf('"' + m[2] + '"') + 1, start: s, end: i - 1, node: TFS && (m[1] === 'resource' ? TFS.r : TFS.d)[m[2]] });
    }
    return out;
  }
  function lintTF(text, ed) {
    const c = ctx(ed), TFS = window.HiEd && HiEd._tf && HiEd._tf(), out = [], code = tfCode(text), my = tfNames(text);
    const LS = [0]; for (let i = 0; i < text.length; i++) if (text[i] === '\n') LS.push(i + 1);
    const at = (i) => { let a = 0, b = LS.length - 1; while (a < b) { const k = (a + b + 1) >> 1; if (LS[k] <= i) a = k; else b = k - 1; } return [a, i - LS[a]]; };
    const say = (i, len, msg, sev, fix) => { const p = at(i); out.push(issue(p[0], p[1], p[1] + len, msg, sev, fix)); };
    const all = (k) => Object.keys(Object.assign({}, c ? c[k] : {}, my[k]));
    if (!/\.tfvars$/.test((ed.ctx && ed.ctx.path) || '')) {
      if (c) {
        let m; const re = /(^|[^\w.-])(var|local|module|data\.[\w-]+|aci_[\w-]+)\.([A-Za-z_][\w-]*)/g;
        while ((m = re.exec(code))) {
          const k = m[2], i = m.index + m[1].length, set = k === 'var' ? 'var' : k === 'local' ? 'local' : k === 'module' ? 'module' : k.startsWith('data.') ? 'data' : 'res';
          const full = set === 'data' ? k.slice(5) + '.' + m[3] : set === 'res' ? k + '.' + m[3] : m[3], names = all(set);
          if (names.includes(full)) continue;
          const n = near(full, names), what = { var: 'variable', local: 'local value', module: 'module', data: 'data source', res: 'resource' }[set];
          say(i, m[0].length - m[1].length, 'No ' + what + " '" + full + "' in this folder" + mean(n), 'error', n && { text: set === 'data' ? 'data.' + n : set === 'res' ? n : k + '.' + n, title: "Change to '" + n + "'" });
        }
        const v = /^\s*variable\s+"([^"]+)"/gm, used = new Set(c.used); let u; const ur = /\bvar\.([\w-]+)/g; while ((u = ur.exec(code))) used.add(u[1]);
        while ((m = v.exec(text))) if (!used.has(m[1])) say(m.index + m[0].length - m[1].length - 1, m[1].length, "variable '" + m[1] + "' is never used", 'warning');
      }
      const fn = /(^|[^\w."-])([a-z][a-z0-9_]*)\(/g; let f; while ((f = fn.exec(code))) if (!TF_FN.includes(f[2]) && !['for', 'if', 'in', 'object', 'list', 'map', 'set', 'tuple', 'optional', 'any'].includes(f[2])) { const n = near(f[2], TF_FN); say(f.index + f[1].length, f[2].length, "No function '" + f[2] + "'" + mean(n), 'error', n && { text: n, title: "Change to '" + n + "'" }); }
      if (TFS) tfBlocks(text, code, TFS).forEach((b) => {
        const pool = b.kind === 'resource' ? TFS.r : TFS.d;
        if (!b.node) { if (b.type.startsWith('aci_')) { const n = near(b.type, Object.keys(pool)); say(b.at, b.type.length, 'The ACI provider has no ' + b.kind + " '" + b.type + "'" + mean(n), 'error', n && { text: n, title: "Change to '" + n + "'" }); } return; }
        if (!b.node.a) return;
        const got = new Set(); let d = 0, i = b.start, ls = true;
        while (i < b.end) {
          const ch = code[i];
          if (ls && d === 0) { const m = code.slice(i, Math.min(b.end, i + 200)).match(/^([ \t]*)([A-Za-z_][\w-]*)([ \t]*)(=(?!=)|\{|(?=[ \t]*\{))/); if (m) { const k = m[2]; got.add(k); if (!has(b.node.a, k) && !has(b.node.b, k) && !(b.node.x || []).includes(k) && !TF_META.includes(k)) { const n = near(k, Object.keys(b.node.a).concat(Object.keys(b.node.b || {}))); say(i + m[1].length, k.length, b.type + " has no '" + k + "'" + mean(n), 'error', n && { text: n, title: "Change to '" + n + "'" }); } } }
          ls = ch === '\n'; if ('{[('.includes(ch)) d++; else if ('}])'.includes(ch)) d--; i++;
        }
        const miss = Object.keys(b.node.a).filter((k) => b.node.a[k][0] === 'r' && !got.has(k));
        if (miss.length) say(b.at, b.type.length, b.type + ' needs: ' + miss.join(', '), 'error');
      });
    }
    return out;
  }

  // ------------------------------------------------------------------ the suggestion list
  const ICON = { module: ['⬢', '#7c3aed'], option: ['◆', '#0891b2'], req: ['◆', '#dc2626'], key: ['▪', '#2563eb'], var: ['x', '#2563eb'], host: ['▣', '#16a34a'], filter: ['ƒ', '#c2410c'], test: ['?', '#c2410c'], value: ['•', '#64748b'], file: ['▤', '#64748b'],
    function: ['ƒ', '#7c3aed'], class: ['C', '#c2410c'], instance: ['x', '#2563eb'], statement: ['x', '#2563eb'], param: ['x', '#0891b2'], keyword: ['▪', '#64748b'], property: ['◆', '#0891b2'], path: ['▤', '#64748b'], tag: ['%', '#c2410c'] };
  // small drawings in the style of VS Code: a box for a variable, a cube for a function, ...
  const svg = (c, d) => '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="' + c + '" stroke-width="1.3" stroke-linejoin="round">' + d + '</svg>';
  const V = svg('currentColor', '<path d="M5 2.5H2v11h3M11 2.5h3v11h-3M8 5l2.6 1.5v3L8 11 5.4 9.500v-3zM5.500 6.500 8 8l2.500-1.500M8 8v3"/>'), F = svg('currentColor', '<path d="M8 1.800 13.500 5v6L8 14.200 2.500 11V5zM2.500 5 8 8.200 13.500 5M8 8.200v6"/>'),
    CL = svg('currentColor', '<path d="M2 6.500 5.500 3 8 5.500 4.500 9zM7 6.500h3M8.500 6.500v5H11M11 5h3v3h-3zM11 10h3v3h-3z"/>'), KW = svg('currentColor', '<path d="M2 3.500h8M2 6.500h3M7 6.500h7M2 9.500h9M2 12.500h5M9 12.500h5"/>'), MO = svg('currentColor', '<path d="M6 2.500c-3 0-1 4.500-3.500 5.500C5 9 3 13.500 6 13.500M10 2.500c3 0 1 4.500 3.500 5.500C11 9 13 13.500 10 13.500"/>');
  Object.assign(ICON, { statement: [V, '#0b62c4'], instance: [V, '#0b62c4'], param: [V, '#0b62c4'], var: [V, '#0b62c4'], property: [V, '#0b62c4'], function: [F, '#7c3aed'], class: [CL, '#c2410c'], keyword: [KW, '#475569'], module: [MO, '#475569'] });
  // {w: shown and matched, k: kind, d: short text on the right, s: long text, ins: text to insert, cur: [line, col] inside it, sel}
  function item(x, indent, word) {
    return Object.assign({ text: x.ins || x.w, x, className: 'sm-hint',
      render: (el) => { const i = ICON[x.k] || ICON.value; el.innerHTML = '<span class="sm-i" style="color:' + i[1] + '">' + i[0] + '</span><span class="sm-w">' + bold(x.w, word) + '</span>' + (x.d ? '<span class="sm-d' + (x.only ? ' sm-only' : '') + '">' + esc(x.d) + '</span>' : ''); } },
    x.ins ? { hint: (cm, data, it) => { const from = it.from || data.from; const t = x.ins.replace(/\n(?!\n)/g, '\n' + ' '.repeat(indent)); const to = it.to || data.to;
      cm.replaceRange(t.replace('\u0001', ''), from, to, 'complete'); const k = t.indexOf('\u0001'); if (k >= 0) { const b = t.slice(0, k).split('\n'); cm.setCursor(Pos(from.line + b.length - 1, b.length > 1 ? b[b.length - 1].length : from.ch + b[0].length)); }
      if (x.again) setTimeout(() => show(cm), 30); } } : { hint: (cm, data, it) => { cm.replaceRange(x.w, it.from || data.from, it.to || data.to, 'complete'); if (x.again) setTimeout(() => show(cm), 30); } });
  }
  function letters(n, w) { const at = []; let i = -1; for (const ch of w) { i = n.indexOf(ch, i + 1); if (i < 0) return null; at.push(i); } return at; }     // e..n in EX_NOHOST
  function bold(name, word) {                                  // the typed letters in blue, like VS Code
    const n = name.toLowerCase(), w = (word || '').toLowerCase(); if (!w) return esc(name);
    const k = n.startsWith(w) ? 0 : n.lastIndexOf('.' + w) >= 0 ? n.lastIndexOf('.' + w) + 1 : n.indexOf(w), at = k >= 0 ? [...w].map((_, i) => k + i) : letters(n, w) || [];
    return [...name].map((ch, i) => (at.includes(i) ? '<b>' + esc(ch) + '</b>' : esc(ch))).join('').replace(/<\/b><b>/g, '');
  }
  function rank(list, word) {
    const w = word.toLowerCase(), out = [];
    list.forEach((x, i) => { const n = x.w.toLowerCase(), last = n.split('.').pop(); const s = !w ? 0 : n.startsWith(w) ? 0 : last.startsWith(w) ? 1 : n.includes(w) ? 2 : w.length > 1 && n[0] === w[0] && letters(n, w) ? 3 : -1; if (s >= 0) out.push([s, x.p === undefined ? 5 : x.p, i, x]); });
    return out.sort((a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]).slice(0, 120).map((x) => x[3]);
  }

  function varItems(ed, text, yml) {
    const c = ctx(ed), out = [];
    if (c) Object.keys(c.vars).sort().forEach((n) => { const v = c.vars[n]; out.push({ w: n, k: 'var', p: 1, d: v.v !== undefined ? v.v : v.list ? 'list' : v.keys.length ? 'dictionary' : '', s: 'From: ' + v.src.join(', ') + (v.keys.length ? '\nKeys: ' + v.keys.join(', ') : '') }); });
    locals(text, yml).forEach((n) => { if (n && !(c && c.vars[n])) out.push({ w: n, k: 'var', p: 0, d: 'in this file' }); });
    ['item', 'inventory_hostname', 'ansible_host', 'ansible_user', 'ansible_password', 'hostvars', 'groups', 'group_names', 'playbook_dir', 'ansible_facts'].forEach((n) => { if (!out.some((x) => x.w === n)) out.push({ w: n, k: 'var', p: 6, d: 'from Ansible' }); });
    out.push({ w: 'lookup', k: 'function', p: 7, ins: "lookup('\u0001')", d: 'read a file, a variable …' });
    return out;
  }
  function members(ed, text, name) {                          // after  name.
    const c = ctx(ed), out = [];
    if (name === 'loop') return [['index', 'round, from 1'], ['index0', 'round, from 0'], ['first', 'true in the first round'], ['last', 'true in the last round'], ['length', 'number of rounds'], ['previtem', ''], ['nextitem', '']].map(([w, d]) => ({ w, d, k: 'property' }));
    const v = c && c.vars[name];
    if (v) v.keys.forEach((k) => out.push({ w: k, k: 'property', d: v.src[0] }));
    // register: name  -> what its module gives back
    const doc = yaml(text), r = doc.find((n) => n.key === 'register' && plain(n.value) === name);
    let mod = v && v.mod; if (r) { const m = r.up.kids.find((k) => k.type === 'key' && !isKw(k.key)); if (m) mod = m.key; }
    mod = mod && AS && known(mod);
    if (r || mod) { if (mod) Object.entries(AS.m[mod].r || {}).forEach(([w, s]) => out.push({ w, k: 'property', p: 0, d: mod.split('.').pop(), s })); [['changed', 'true when something was changed'], ['failed', 'true when the task failed'], ['skipped', ''], ['msg', 'the message']].forEach(([w, s]) => { if (!out.some((x) => x.w === w)) out.push({ w, k: 'property', p: 8, s }); }); }
    const f = text.match(new RegExp('\\bfor\\s+' + name + '\\s+in\\s+([A-Za-z_]\\w*)')); if (f && c && c.vars[f[1]]) c.vars[f[1]].keys.forEach((k) => out.push({ w: k, k: 'property', d: f[1] }));
    return out;
  }
  // inside {{ }} or {% %}: null when the cursor is not there
  function jinjaHint(cm, ed, yml) {
    const cur = cm.getCursor(), L = cm.getLine(cur.line).slice(0, cur.ch), text = cm.getValue();
    const a = Math.max(L.lastIndexOf('{{'), L.lastIndexOf('{%')), z = Math.max(L.lastIndexOf('}}'), L.lastIndexOf('%}'));
    const bare = yml && L.match(/^\s*(?:- )?(?:when|until|failed_when|changed_when|that):\s+(.*)$/);
    if (!(a >= 0 && a > z) && !bare) return null;
    const s = bare && !(a > z && a >= 0) ? bare[1] : L.slice(a + 2), tag = !bare && L[a + 1] === '%';
    if (((s.match(/'/g) || []).length % 2) || ((s.match(/"/g) || []).length % 2 && !yml)) { const q = s.match(/lookup\(\s*'([\w.]*)$/); if (!q) return null; return { word: q[1], list: Object.keys(AS ? AS.l : {}).map((w) => ({ w: w.replace(/^ansible\.builtin\./, ''), k: 'function', d: AS.l[w] })) }; }
    let m;
    if ((m = s.match(/\|\s*([\w.]*)$/))) { const f = AS ? AS.f : {}; return { word: m[1], list: JFILT.concat(Object.keys(f)).filter((x, i, l) => l.indexOf(x) === i && !JFILT.includes(x.replace(/^ansible\.builtin\./, '')) || JFILT.includes(x)).map((w) => { const n = w.replace(/^ansible\.builtin\./, ''), d = f['ansible.builtin.' + n] || f[w] || ''; return { w: n, k: 'filter', p: n.includes('.') ? 7 : ['default', 'join', 'length', 'to_json', 'to_nice_json', 'to_yaml', 'upper', 'lower', 'first', 'last', 'int', 'replace'].includes(n) ? 1 : 4, d, s: d }; }) }; }
    if ((m = s.match(/\bis\s+(?:not\s+)?([\w.]*)$/))) return { word: m[1], list: JTESTS.concat(Object.keys(AS ? AS.ts : {}).filter((x) => !x.includes('.') || !x.startsWith('ansible.builtin'))).filter((x, i, l) => l.indexOf(x) === i).map((w) => ({ w, k: 'test', p: ['defined', 'not defined', 'none'].includes(w) ? 0 : w.includes('.') ? 7 : 4, s: AS && AS.ts[w] })) };
    if ((m = s.match(/([A-Za-z_]\w*)\.(\w*)$/))) { const l = members(ed, text, m[1]); return l.length ? { word: m[2], list: l } : null; }
    if (tag && (m = s.match(/^-?\s*(\w*)$/))) return { word: m[1], list: [['for', 'for \u0001 in  %}\n{% endfor %}', 'repeat'], ['if', 'if \u0001 %}\n{% endif %}', 'only when'], ['elif', 'elif \u0001 %}', ''], ['else', 'else %}', ''], ['endfor', 'endfor %}', ''], ['endif', 'endif %}', ''], ['set', 'set \u0001 =  %}', 'make a variable'], ['include', "include '\u0001' %}", 'another template'], ['macro', 'macro \u0001() %}\n{% endmacro %}', '']].map(([w, ins, d]) => ({ w, k: 'tag', ins: /^\s*-?%\}/.test(cm.getLine(cur.line).slice(cur.ch)) ? ins.split(' %}')[0] : ins, d })), eat: 1 };
    if ((m = s.match(/([A-Za-z_]\w*|)$/)) && !/\d$/.test(s)) return { word: m[1], list: varItems(ed, text, yml) };
    return null;
  }

  function ansibleHint(cm, ed) {
    if (!schema()) return null;
    const j = jinjaHint(cm, ed, true); if (j) return j;
    const cur = cm.getCursor(), line = cm.getLine(cur.line), L = line.slice(0, cur.ch), text = cm.getValue(), c = ctx(ed);
    if (/^\s*#/.test(L) || /\s#/.test(L)) return null;
    const before = yaml(text.split('\n').slice(0, cur.line).join('\n')), full = yaml(text), path = ed.ctx && ed.ctx.path;
    const lastBlock = before.length && before[before.length - 1]; if (lastBlock && lastBlock.block && L.length - L.trimStart().length > lastBlock.col && !/^\s*$/.test(L)) return null;
    let kind = fileKind(full, path); if (kind === 'data' || kind === 'empty') kind = /(^|\/)(tasks|handlers)\//.test(path || '') ? 'tasks' : /vars\//.test(path || '') ? 'vars' : /(inventor|hosts)[^/]*\.ya?ml$/.test(path || '') ? 'inventory' : 'playbook';
    const m = L.match(/^(\s*)((?:- +)*)(.*)$/), col = m[1].length + m[2].length, dash = m[2] ? m[1].length : -1; let body = m[3];
    // the node above that owns this column
    const st = []; before.forEach((n) => { while (st.length && (st[st.length - 1].col > n.col || (st[st.length - 1].col === n.col && !(n.type === 'item' && st[st.length - 1].type === 'key')))) st.pop(); st.push(n); });
    let up; const pop = (k, it) => { while (st.length && (st[st.length - 1].col > k || (st[st.length - 1].col === k && !(it && st[st.length - 1].type === 'key')))) st.pop(); return st.length ? st[st.length - 1] : before.root; };
    if (dash >= 0) { up = { type: 'item', up: pop(dash, true), kids: [], col: dash }; } else up = pop(col, false);
    const me = full.find((n) => n.line === cur.line && n.type === 'key'), sib = new Set((me ? me.up.kids : full.filter((n) => n.type === 'key' && n.col === col && n.up && n.up.line === up.line && n.up.type === up.type).concat()).filter((n) => n.type === 'key' && n.line !== cur.line).map((n) => n.key));
    const r = role(up, kind), vm = body.match(/^([^\s:][^:]*):\s+(.*)$/);
    const pad = 2;
    if (vm) {                                                  // the value of a key
      const k = vm[1], w = vm[2].replace(/^["']/, ''), word = w.split(/[,:&!\s]+/).pop(), files = (re) => (c ? c.files.filter((f) => re.test(f)).map((f) => ({ w: f.split('/').slice(-1)[0], k: 'file', d: f, s: f })) : []);
      const bools = [{ w: 'true', k: 'value', p: 0 }, { w: 'false', k: 'value', p: 1 }];
      if (r.is === 'play' && k === 'hosts') return { word, list: (c ? c.groups.map((x) => ({ w: x, k: 'host', p: 0, d: 'group' })).concat(c.hosts.map((x) => ({ w: x, k: 'host', p: 1, d: 'host' }))) : []).concat([{ w: 'localhost', k: 'host', p: 3, d: 'this machine' }]) };
      if (k === 'delegate_to') return { word, list: [{ w: 'localhost', k: 'host', p: 0 }].concat((c ? c.hosts : []).map((x) => ({ w: x, k: 'host' }))) };
      if (k === 'ansible_connection' || (k === 'connection' && r.is !== 'options')) return { word: w, list: [['ansible.netcommon.network_cli', 'SSH: command line'], ['ansible.netcommon.netconf', 'NETCONF, port 830'], ['ansible.netcommon.httpapi', 'HTTPS: RESTCONF, NX-API'], ['local', 'on this machine'], ['ssh', 'servers']].map(([x, d], i) => ({ w: x, d, k: 'value', p: i })) };
      if (k === 'ansible_network_os') return { word: w, list: [['cisco.ios.ios', 'IOS and IOS XE'], ['cisco.nxos.nxos', 'Nexus'], ['ansible.netcommon.restconf', 'RESTCONF with httpapi']].map(([x, d]) => ({ w: x, d, k: 'value' })) };
      const o = r.is === 'options' && option(r.opts, k);
      if (o) { if (o.c) return { word: w, list: o.c.map((x) => ({ w: String(x), k: 'value', d: x === o.d ? 'default' : '', s: o.s })) }; if (o.t === 'bool') return { word: w, list: bools }; if (/^(src|template)$/.test(k)) return { word: w, list: files(/\.j2$|templates\/|files\//) }; if (k === 'file' || k === 'name' && /_role$/.test(r.mod)) return { word: w, list: k === 'name' ? (c ? c.roles : []).map((x) => ({ w: x, k: 'file', d: 'role' })) : files(/\.ya?ml$/) }; return null; }
      if (r.is === 'task' && /(include|import)_tasks$/.test(k)) return { word: w, list: files(/\.ya?ml$/) };
      if (r.is === 'task' && /(include|import)_role$/.test(k)) return null;
      if (/^(become|gather_facts|ignore_errors|run_once|no_log|check_mode|diff|any_errors_fatal|delegate_facts|ignore_unreachable|force_handlers)$/.test(k)) return { word: w, list: bools };
      return null;
    }
    if (/:/.test(body) && !/^[\w.]+$/.test(body)) return null;
    const word = body, after = line.slice(cur.ch), tail = /^\s*:/.test(after) ? '' : null;     // "key" is already followed by ":"
    const mk = (w, k, s, p, ins, d) => ({ w, k, s, p, d, ins: tail === '' ? undefined : ins || w + ': \u0001' });
    const optItems = (opts) => Object.keys(opts).filter((o) => !sib.has(o)).map((o) => { const x = opts[o], sub = x.o ? (x.t === 'list' ? ':\n' + ' '.repeat(pad) + '- \u0001' : ':\n' + ' '.repeat(pad) + '\u0001') : ': \u0001'; return Object.assign(mk(o, x.q ? 'req' : 'option', x.s + (x.c ? '\nChoices: ' + x.c.join(', ') : '') + (x.d !== undefined ? '\nDefault: ' + x.d : ''), x.q ? 0 : 3, o + sub, (x.q ? 'required · ' : '') + x.t), { again: !!(x.o || x.c || x.t === 'bool') }); });
    if (r.is === 'options') return { word, list: optItems(r.opts) };
    if (r.is === 'play') { const kw = Object.assign({}, AS.k.play, MORE.play), fresh = dash >= 0 && !sib.size && tail !== '', top = ['name', 'hosts', 'gather_facts', 'vars', 'tasks', 'roles', 'vars_files', 'handlers', 'connection', 'become']; return { word, list: (fresh ? [{ w: 'name: a new play', k: 'key', p: -1, d: 'name, hosts, tasks', ins: 'name: \u0001\nhosts: \ngather_facts: false\n\ntasks:\n  - name: ' }] : []).concat(Object.keys(kw).filter((k) => !sib.has(k)).map((k) => Object.assign(mk(k, 'key', kw[k], top.includes(k) ? top.indexOf(k) / 10 : 4, TASKS.includes(k) ? k + ':\n' + ' '.repeat(pad) + '- name: \u0001' : /^(vars|environment|module_defaults)$/.test(k) ? k + ':\n' + ' '.repeat(pad) + '\u0001' : /^(roles|vars_files|collections|vars_prompt)$/.test(k) ? k + ':\n' + ' '.repeat(pad) + '- \u0001' : k === 'gather_facts' ? 'gather_facts: false' : undefined), { again: k === 'hosts' }))) }; }
    if (r.is === 'plays' || r.is === 'tasks') { const task = r.is === 'tasks'; if (word && !/^-?\s*n?a?m?e?$/.test(word)) return null; return { word: body, list: [task ? { w: '- name: a new task', k: 'key', p: 0, ins: '- name: \u0001' } : { w: '- name: a new play', k: 'key', p: 0, ins: '- name: \u0001\n  hosts: \n  gather_facts: false\n\n  tasks:\n    - name: ' }], any: true }; }
    if (r.is === 'task') {
      const kw = Object.assign({}, AS.k.task, MORE.task), done = [...sib].some((k) => known(k) || /\w+\.\w+\.\w+/.test(k)), first = ['name', 'register', 'when', 'loop', 'vars', 'delegate_to', 'tags', 'notify', 'ignore_errors', 'changed_when', 'failed_when'];
      const list = Object.keys(kw).filter((k) => !sib.has(k)).map((k) => mk(k, 'key', kw[k], first.includes(k) ? (k === 'name' ? 0 : 2 + first.indexOf(k) / 20) : 4, k === 'vars' || k === 'loop_control' || k === 'args' ? k + ':\n' + ' '.repeat(pad) + '\u0001' : /^(block|rescue|always)$/.test(k) ? k + ':\n' + ' '.repeat(pad) + '- name: \u0001' : undefined));
      if (!done) Object.keys(AS.m).forEach((n) => { const M = AS.m[n], q = Object.keys(M.o).filter((o) => M.o[o].q), sf = n.split('.').pop(); if (/^ansible\.builtin\.(command|shell|raw|meta|include_tasks|import_tasks)$/.test(n)) { list.push(mk(n, 'module', M.s, 1.5, undefined, M.s)); return; }
        const lead = sf === 'debug' ? ['msg'] : /^(ios|nxos)_command$/.test(sf) ? ['commands'] : /^(ios|nxos)_config$/.test(sf) ? ['lines'] : q.length ? q : []; list.push(Object.assign(mk(n, 'module', M.s + (q.length ? '\nNeeds: ' + q.join(', ') : ''), M.x ? 8 : n.startsWith('ansible.builtin') ? 1.6 : 1.7, n + ':\n' + ' '.repeat(pad) + (lead.length ? lead.map((o, i) => o + ': ' + (i ? '' : '\u0001')).join('\n' + ' '.repeat(pad)) : '\u0001'), M.s), { again: !lead.length })); });
      return { word, list };
    }
    if (r.is === 'roles' || r.is === 'role') return { word, list: (c ? c.roles : []).map((x) => ({ w: x, k: 'file', d: 'role' })) };
    if (r.is === 'vars' && /^\w*$/.test(word) || r.is === 'group' || r.is === 'inventory') {
      const conn = [['ansible_connection', 'how to reach the device'], ['ansible_network_os', 'the device type'], ['ansible_host', 'address of the device'], ['ansible_user', 'login name'], ['ansible_password', 'login password'], ['ansible_port', 'port'], ['ansible_become', ''], ['ansible_become_method', ''], ['ansible_httpapi_use_ssl', 'HTTPS for RESTCONF'], ['ansible_httpapi_validate_certs', 'false: accept the lab certificate'], ['ansible_python_interpreter', '']].filter(([w]) => !sib.has(w)).map(([w, d], i) => Object.assign(mk(w, 'option', d, 2 + i / 20, undefined, d), { again: i < 2 }));
      return { word, list: (r.is === 'vars' ? [] : ['all', 'hosts', 'children', 'vars'].filter((k) => !sib.has(k)).map((k, i) => mk(k, 'key', '', i / 10, k + ':\n' + ' '.repeat(pad) + '\u0001'))).concat(conn) };
    }
    return null;
  }

  function tfHint(cm, ed) {
    const cur = cm.getCursor(), L = cm.getLine(cur.line).slice(0, cur.ch), text = cm.getValue(), c = ctx(ed), my = tfNames(text); let m;
    if (/^\s*(#|\/\/)/.test(L)) return null;
    const inStr = (L.match(/"/g) || []).length % 2 && L.lastIndexOf('${') < Math.max(L.lastIndexOf('}'), L.lastIndexOf('"')); if (inStr) return null;
    const names = (k) => Object.assign({}, my[k], c ? c[k] : {}), TFS = window.HiEd && HiEd._tf && HiEd._tf();
    if ((m = L.match(/\bvar\.([\w-]*)$/))) { const v = names('var'); return { word: m[1], list: Object.keys(v).map((w) => ({ w, k: 'var', d: v[w].t || '', s: (v[w].s || '') + (v[w].file ? '\n' + v[w].file + ' line ' + v[w].line : '') })) }; }
    if ((m = L.match(/\blocal\.([\w-]*)$/))) { const v = names('local'); return { word: m[1], list: Object.keys(v).map((w) => ({ w, k: 'var', s: v[w].file ? v[w].file + ' line ' + v[w].line : '' })) }; }
    if ((m = L.match(/\bmodule\.([\w-]*)$/))) return { word: m[1], list: Object.keys(names('module')).map((w) => ({ w, k: 'module' })) };
    if ((m = L.match(/(?:^|[^\w.])(data\.)?([a-z][\w-]*_[\w-]*)\.([\w-]+)\.([\w-]*)$/)) && TFS) { const n = (m[1] ? TFS.d : TFS.r)[m[2]]; if (n && n.a) return { word: m[4], list: [{ w: 'id', k: 'property', p: 0, d: 'the DN of the object' }].concat(Object.keys(n.a).filter((k) => k !== 'id').map((w) => ({ w, k: 'property', d: n.a[w][1] }))) }; }
    if ((m = L.match(/(?:^|[^\w.])(data\.)?([a-z][\w-]*_[\w-]*)\.([\w-]*)$/))) { const v = names(m[1] ? 'data' : 'res'); return { word: m[3], list: Object.keys(v).filter((k) => k.startsWith(m[2] + '.')).map((k) => ({ w: k.split('.')[1], k: 'instance', d: m[2], ins: k.split('.')[1] + '.id' })) }; }
    if ((m = L.match(/\bdata\.([\w-]*)$/))) return { word: m[1], list: [...new Set(Object.keys(names('data')).map((k) => k.split('.')[0]))].map((w) => ({ w, k: 'class' })) };
    if (/[=([{,?:]\s*[\w-]*$|\$\{\s*[\w-]*$/.test(L) && /=|\(/.test(L)) {
      m = L.match(/([\w-]*)$/); const v = names('var'), l = names('local'), rs = names('res'), list = [];
      Object.keys(rs).forEach((w) => list.push({ w: w + '.id', k: 'instance', p: 1, d: 'resource' })); Object.keys(v).forEach((w) => list.push({ w: 'var.' + w, k: 'var', p: 2, d: v[w].t || '', s: v[w].s })); Object.keys(l).forEach((w) => list.push({ w: 'local.' + w, k: 'var', p: 2 })); Object.keys(names('data')).forEach((w) => list.push({ w: 'data.' + w + '.id', k: 'instance', p: 3, d: 'data source' }));
      ['true', 'false', 'null', 'each.key', 'each.value', 'count.index', 'self'].forEach((w) => list.push({ w, k: 'value', p: 4 })); TF_FN.forEach((w) => list.push({ w, k: 'function', p: 5, ins: w + '(\u0001)' }));
      return { word: m[1], list };
    }
    return null;                                              // the ACI attribute list of hitech-editor.js
  }

  // ------------------------------------------------------------------ Python (Jedi on the server)
  async function ask(cm, ed, what, pos, item) {
    const files = (ed.opts.files && ed.opts.files()) || [{ name: 'main.py', content: cm.getValue() }], name = ed.pyName ? ed.pyName() : (ed.opts.fileName && ed.opts.fileName()) || 'main.py';
    const list = files.map((f) => ({ name: f.name, content: f.name === name ? cm.getValue() : f.content })); if (!list.some((f) => f.name === name)) list.push({ name, content: cm.getValue() });
    try { const r = await fetch('/api/smart/python', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ files: list, name, line: pos.line + 1, col: pos.ch, what, item: item || '' }) }); return r.ok ? await r.json() : {}; } catch (e) { return {}; }
  }
  async function pyHint(cm, ed) {
    const cur = cm.getCursor(), L = cm.getLine(cur.line).slice(0, cur.ch), tok = cm.getTokenTypeAt(cur) || '';
    if (/comment/.test(tok) || (/string/.test(tok) && !/\{[^}]*$/.test(L))) return null;
    const m = L.match(/([A-Za-z_]\w*|)$/), d = await ask(cm, ed, 'complete', cur); if (!d.items) return null;
    const own = new Set((cm.getValue().match(/^\s*(?:def|class)\s+(\w+)|^\s*(\w+)\s*=/gm) || []).map((x) => x.trim().replace(/^(def|class)\s+/, '').replace(/\s*=$/, '')));
    return { word: m[1], py: true, list: d.items.map((x) => ({ w: x.n, k: x.t, p: x.n.endsWith('=') ? 0 : own.has(x.n) ? 1 : x.t === 'function' ? 2.5 : x.t === 'keyword' || x.t === 'module' ? 4 : /Error|Warning|Exception/.test(x.n) ? 6 : 3, d: x.d || '', only: true })) };
  }

  // ------------------------------------------------------------------ show it
  let TIP = null;
  function tip(html, x, y, cls) { hideTip(); TIP = document.createElement('div'); TIP.className = 'sm-tip ' + (cls || ''); TIP.innerHTML = html; document.body.appendChild(TIP);
    const r = TIP.getBoundingClientRect(); TIP.style.left = Math.max(6, Math.min(x, innerWidth - r.width - 8)) + 'px'; TIP.style.top = (y - r.height - 4 > 4 && cls !== 'below' ? y - r.height - 4 : Math.min(y + 22, innerHeight - r.height - 6)) + 'px'; return TIP; }
  function hideTip() { if (TIP) { TIP.remove(); TIP = null; } }
  const docHtml = (t) => esc(t).replace(/^(.+)$/m, '<b>$1</b>').replace(/\n/g, '<br>');

  async function hints(cm) {
    const ed = cm._hied, lang = ed && HiEd._lang(ed, cm.getValue()); if (!ed) return null;
    let h = null;
    if (lang === 'ansible' || (lang === 'yaml' && ed.ctx)) h = ansibleHint(cm, ed); else if (lang === 'jinja' || lang === 'jinja-xml') { schema(); h = jinjaHint(cm, ed, false); if (!h && lang === 'jinja') return null; } else if (lang === 'hcl') h = tfHint(cm, ed); else if (lang === 'python') h = await pyHint(cm, ed);
    if (!h) return lang === 'ansible' || lang === 'python' ? null : HiEd._words(cm);
    const cur = cm.getCursor(), start = cm.getLine(cur.line).slice(0, cur.ch), ind = start.length - start.trimStart().length + ((start.trimStart().match(/^(?:- +)+/) || [''])[0].length);
    const list = (h.any ? h.list : rank(h.list, h.word)).filter((x) => x.w !== h.word || h.list.length > 1);
    if (!list.length || (list.length === 1 && list[0].w === h.word && !list[0].ins)) return null;
    let to = cur; if (h.eat) { const r = cm.getLine(cur.line).slice(cur.ch).match(/^\s*-?%\}/); void r; }
    const data = { list: list.map((x) => item(x, lang === 'ansible' ? (h.any ? start.length : ind) : start.length - start.trimStart().length, h.word)), from: Pos(cur.line, cur.ch - h.word.length), to };
    side(cm, ed, data, h);
    return data;
  }
  function side(cm, ed, data, h) {                             // the box beside the list, and the grey rest of the word
    let box = null, ghost = null, seq = 0;
    const clear = () => { if (box) box.remove(); box = null; if (ghost) ghost.clear(); ghost = null; };
    CM.on(data, 'select', async (it, el) => {
      clear(); const my = ++seq, x = it.x; if (!x || !el) return;
      const cur = cm.getCursor(), typed = cm.getRange(data.from, cur);
      if (typed && x.w.toLowerCase().startsWith(typed.toLowerCase()) && x.w.length > typed.length) { const g = document.createElement('span'); g.className = 'sm-ghost'; g.textContent = x.w.slice(typed.length); ghost = cm.setBookmark(cur, { widget: g, insertLeft: true }); }
      let text = x.s || ''; if (h.py && x.k !== 'keyword') { await new Promise((r) => setTimeout(r, 160)); if (my !== seq) return; const d = await ask(cm, ed, 'doc', cur, x.w); if (my !== seq || !el.isConnected) return; text = d.doc || ''; }
      if (!text.trim() || !el.isConnected) return;
      const ul = el.parentElement.getBoundingClientRect(); box = document.createElement('div'); box.className = 'sm-tip sm-side'; box.innerHTML = '<b>' + esc(x.w) + '</b><br>' + esc(text).replace(/\n/g, '<br>'); document.body.appendChild(box);
      const w = box.getBoundingClientRect().width; box.style.left = (ul.right + 4 + w < innerWidth ? ul.right + 4 : Math.max(4, ul.left - w - 4)) + 'px'; box.style.top = Math.min(ul.top, innerHeight - box.offsetHeight - 6) + 'px';
    });
    CM.on(data, 'close', () => { seq++; clear(); }); CM.on(data, 'update', () => { seq++; clear(); });
  }
  let HT = 0;
  function show(cm) { hideTip(); cm.showHint({ hint: Object.assign((c, cb) => { const my = ++HT, at = c.getCursor(), v = c.getDoc().changeGeneration(); hints(c).then((d) => { const now = c.getCursor(); if (my === HT && now.line === at.line && now.ch === at.ch && c.getDoc().isClean(v)) cb(d); }).catch(() => cb(null)); }, { async: true }), completeSingle: false, closeCharacters: /[\s()[\]{};:>,|]/ }); }

  async function signature(cm, ed) {
    const cur = cm.getCursor(), d = await ask(cm, ed, 'signature', cur), now = cm.getCursor(); if (!d.signatures || !d.signatures.length || now.line !== cur.line) { if (TIP && TIP.classList.contains('sm-sig')) hideTip(); return; }
    const g = d.signatures[0], p = cm.charCoords(cur, 'window');
    tip('<code>' + esc(g.label) + g.params.map((x, i) => (i === g.index ? '<b>' + esc(x) + '</b>' : esc(x))).join(', ') + ')</code>' + (g.doc ? '<br>' + esc(g.doc.split('\n')[0]) : ''), p.left, p.top, 'sm-sig');
  }
  function hoverText(cm, ed, pos) {                            // help for the word under the mouse
    const lang = HiEd._lang(ed, cm.getValue()), L = cm.getLine(pos.line); let a = pos.ch, b = pos.ch; while (a > 0 && /[\w.]/.test(L[a - 1])) a--; while (b < L.length && /[\w.]/.test(L[b])) b++;
    const w = L.slice(a, b).replace(/^\.+|\.+$/g, ''); if (!w) return '';
    if (lang === 'ansible' && AS) {
      const doc = yaml(cm.getValue()), kind = fileKind(doc, ed.ctx && ed.ctx.path), n = doc.find((x) => x.type === 'key' && x.line === pos.line && pos.ch >= x.col && pos.ch <= x.end);
      if (n) { const u = role(n.up, kind);
        if (u.is === 'task') { if (isKw(n.key)) return n.key + '\n' + (AS.k.task[n.key] || MORE.task[n.key] || ''); const f = known(n.key); if (f) { const M = AS.m[f], o = Object.keys(M.o); return f + '\n' + M.s + '\nOptions: ' + o.map((k) => (M.o[k].q ? k + ' (required)' : k)).slice(0, 30).join(', ') + (o.length > 30 ? ' …' : ''); } }
        if (u.is === 'play') return n.key + '\n' + (AS.k.play[n.key] || MORE.play[n.key] || '');
        if (u.is === 'options') { const o = option(u.opts, n.key); if (o) return n.key + '  (' + o.t + (o.q ? ', required' : '') + ')\n' + o.s + (o.c ? '\nChoices: ' + o.c.join(', ') : '') + (o.d !== undefined ? '\nDefault: ' + o.d : ''); } }
    }
    if (['ansible', 'jinja', 'jinja-xml', 'yaml'].includes(lang)) { const c = ctx(ed), v = c && c.vars[w.split('.')[0]]; if (AS && /\|\s*$/.test(L.slice(0, a)) && AS.fs[w]) return w + '  (filter)\n' + AS.fs[w]; if (v) return w.split('.')[0] + (v.v !== undefined ? ' = ' + v.v : '') + '\nFrom: ' + v.src.join(', ') + (v.keys.length ? '\nKeys: ' + v.keys.join(', ') : ''); }
    if (lang === 'hcl') { const c = ctx(ed), T = HiEd._tf(), m = w.split('.');
      if (c && (m[0] === 'var' || m[0] === 'local') && c[m[0]][m[1]]) { const v = c[m[0]][m[1]]; return w + (v.t ? '  (' + v.t + ')' : '') + '\n' + (v.s || '') + '\n' + v.file + ', line ' + v.line; }
      if (T && T.r[w]) return w + '\n' + (T.r[w].d || '') + '\nNeeds: ' + (Object.keys(T.r[w].a || {}).filter((k) => T.r[w].a[k][0] === 'r').join(', ') || 'nothing');
      if (T) { const blk = tfBlocks(cm.getValue(), tfCode(cm.getValue()), T).find((x) => { const i = cm.indexFromPos(pos); return i >= x.start && i <= x.end; }); if (blk && blk.node && blk.node.a && blk.node.a[w] && /^\s*[\w-]+\s*=?/.test(L)) return w + (blk.node.a[w][0] === 'r' ? '  (required)' : '') + '\n' + (blk.node.a[w][1] || ''); } }
    return null;
  }
  async function define(cm, ed, pos) {                         // F12, Ctrl+click
    const lang = HiEd._lang(ed, cm.getValue()), L = cm.getLine(pos.line), go = (file, line, col) => { const here = ed.ctx ? ed.ctx.path : ed.opts.fileName && ed.opts.fileName(); if (!file || file === here || (ed.ctx && ed.ctx.path && ed.ctx.path.split('/').pop() === file && ed.ctx.kind === 'terraform')) { cm.setCursor(Pos(line - 1, col || 0)); cm.scrollIntoView(null, 120); cm.focus(); } else if (ed.opts.open) ed.opts.open(file, line); };
    if (lang === 'python') { const d = await ask(cm, ed, 'goto', pos); if (d.file) go(d.file, d.line, d.col); return; }
    let a = pos.ch, b = pos.ch; while (a > 0 && /[\w./-]/.test(L[a - 1])) a--; while (b < L.length && /[\w./-]/.test(L[b])) b++; const w = L.slice(a, b), c = ctx(ed); if (!c || !w) return;
    if (lang === 'hcl') { const m = w.split('.'), v = m[0] === 'var' || m[0] === 'local' || m[0] === 'module' ? c[m[0]][m[1]] : m[0] === 'data' ? c.data[m[1] + '.' + m[2]] : c.res[m[0] + '.' + m[1]]; if (v) { const f = (ed.ctx.path || '').split('/').slice(0, -1).concat(v.file).join('/'); go(f === ed.ctx.path ? '' : f, v.line); } return; }
    const file = c.files.find((f) => f === w || f.endsWith('/' + w)); if (file && w.includes('.') && ed.opts.open) { ed.opts.open(file, 1); return; }
    const n = w.split('.')[0], T = cm.getValue().split('\n'), k = T.findIndex((l, i) => i !== pos.line && new RegExp('^\\s*(?:- )?(?:' + n + ':|register:\\s*["\']?' + n + '\\b)').test(l)); if (k >= 0) return go('', k + 1);
    const v = c.vars[n]; if (v && ed.opts.open) ed.opts.open(v.src[0], 1, n);
  }

  // ------------------------------------------------------------------ fixes and problems
  const marks = (cm) => (cm._hied && cm._hied.issues) || [];
  function fixes(cm) {
    const cur = cm.getCursor(), l = marks(cm).filter((m) => m.fix && cur.line >= m.from.line && cur.line <= m.to.line); if (!l.length) { const p = cm.charCoords(cur, 'window'); tip('No quick fix on this line', p.left, p.top); setTimeout(hideTip, 1300); return; }
    cm.showHint({ completeSingle: false, hint: () => ({ from: cur, to: cur, list: l.map((m) => ({ text: '', render: (e) => { e.innerHTML = '<span class="sm-i" style="color:#ca8a04">💡</span><span class="sm-w">' + esc(m.fix.title) + '</span>'; }, className: 'sm-hint sm-fix', hint: () => apply(cm, m) })) }) });
  }
  function apply(cm, m) {
    const f = m.fix; cm.operation(() => {
      if (f.edits) f.edits.slice().sort((x, y) => y.from.line - x.from.line || y.from.ch - x.from.ch).forEach((e) => cm.replaceRange(e.text, e.from, e.to, '+fix'));
      else if (f.options) { const ind = m.from.ch + 2, L = cm.getLine(m.from.line); cm.replaceRange('\n' + f.options.map((o) => ' '.repeat(ind) + o + ': ').join('\n'), Pos(m.from.line, L.length), undefined, '+fix'); cm.setCursor(Pos(m.from.line + 1, 999)); }
      else if (f.indent) { const doc = yaml(cm.getValue()), n = doc.find((x) => x.type === 'key' && x.line === m.from.line && x.col === m.from.ch); let z = m.from.line; const nx = doc.find((x) => x.line > z && x.col <= n.col); const end = nx ? nx.line : cm.lineCount(); for (let i = z; i < end; i++) if (cm.getLine(i).trim()) cm.replaceRange(' '.repeat(f.indent), Pos(i, 0), undefined, '+fix'); }
      else if (f.insert) cm.replaceRange(f.insert, m.from, m.from, '+fix'); else cm.replaceRange(f.text, m.from, m.to, '+fix');
    }); cm.focus();
  }
  function next(cm) { const c = cm.getCursor(), l = marks(cm).slice().sort((a, b) => a.from.line - b.from.line || a.from.ch - b.from.ch); if (!l.length) return; const m = l.find((x) => x.from.line > c.line || (x.from.line === c.line && x.from.ch > c.ch)) || l[0]; cm.setCursor(m.from); cm.scrollIntoView(m.from, 90); cm.focus(); const p = cm.charCoords(m.from, 'window'); tip(esc(m.message.replace(/ +\(Ctrl\+\. fixes it\)$/, '')) + (m.fix ? '<br><span class="sm-k">Ctrl+.</span> ' + esc(m.fix.title) : ''), p.left, p.top, m.severity === 'error' ? 'sm-err' : 'sm-warn'); }

  // ------------------------------------------------------------------ wire an editor
  function wire(cm, ed) {
    EDITORS.add(cm); if (['ansible', 'jinja', 'yaml'].includes(ed.lang)) schema();
    const keys = { 'Ctrl-Space': show, 'Ctrl-.': fixes, 'Cmd-.': fixes, F8: next, F12: (c) => define(c, ed, c.getCursor()), 'Shift-Alt-F': () => HiEd.format(cm) };
    keys.Enter = (c) => {                                       // after "- name: x" the next line starts under name, not under the dash
      const cur = c.getCursor(), L = c.getLine(cur.line), m = L.match(/^(\s*)((?:- +)+)[\w.]+:\s*(\S.*)?$/);
      if (!m || c.somethingSelected() || cur.ch < L.trimEnd().length || !['ansible', 'yaml'].includes(HiEd._lang(ed, c.getValue())) || /^[|>][-+]?$/.test(m[3] || '')) return CM.Pass;
      c.replaceSelection('\n' + ' '.repeat(m[1].length + m[2].length + (m[3] ? 0 : 2)), 'end', '+input');
    };
    cm.addKeyMap(keys);
    cm.on('inputRead', (c, ch) => {
      if (ch.origin !== '+input') return; const lang = HiEd._lang(ed, c.getValue()), t = ch.text.join('\n'), cur = c.getCursor(), L = c.getLine(cur.line).slice(0, cur.ch);
      if (lang === 'python') { if (t === '(' || t === ',') signature(c, ed); else if (t === ')') hideTip(); if (t === '.') c.closeHint(); if (c.state.completionActive) return; if (t === '.' || /^[A-Za-z_]$/.test(t) && !/[\w]\w{2,}$/.test(L.slice(0, -1)) || /^\s*(from|import)\s+$/.test(L)) show(c); return; }
      if (!/^[\w.]$/.test(t)) c.closeHint();
      if (t === '.' && (lang === 'hcl' || lang === 'jinja' || /\{[{%][^}]*$/.test(L))) c.closeHint();
      if (c.state.completionActive) return;
      if (['ansible', 'yaml', 'jinja', 'jinja-xml', 'hcl', 'vars'].includes(lang)) { if (/^[\w.]$/.test(t) || (t === ' ' && (/:\s$/.test(L) || /(\{\{|\{%|\||\bis)\s$/.test(L) || (lang === 'hcl' && /=\s$/.test(L)))) || t === '|' || (t === '-' && /^\s*-$/.test(L) && false)) show(c); }
    });
    cm.on('change', (c, ch) => { if (ch.text[0] === '()' && ch.origin !== 'setValue' && ch.origin !== 'complete' && HiEd._lang(ed, c.getValue()) === 'python') setTimeout(() => signature(c, ed), 0); });   // ( with its ) added
    cm.on('cursorActivity', () => { if (TIP && TIP.classList.contains('sm-sig')) { clearTimeout(cm._sg); cm._sg = setTimeout(() => { const L = cm.getLine(cm.getCursor().line).slice(0, cm.getCursor().ch); if ((L.match(/\(/g) || []).length > (L.match(/\)/g) || []).length) signature(cm, ed); else hideTip(); }, 120); } });
    cm.on('blur', () => setTimeout(hideTip, 150)); cm.on('scroll', hideTip); cm.on('beforeChange', () => { if (TIP && !TIP.classList.contains('sm-sig')) hideTip(); });
    const el = cm.getWrapperElement(); let ht = 0, seq = 0;
    el.addEventListener('mousemove', (e) => { clearTimeout(ht); if (cm.state.completionActive || e.buttons) return; ht = setTimeout(async () => {
      if (!el.contains(e.target) || !e.target.closest('.CodeMirror-line') || e.target.closest('.CodeMirror-lint-mark, .CodeMirror-lint-mark-error, .CodeMirror-lint-mark-warning')) return;
      const pos = cm.coordsChar({ left: e.clientX, top: e.clientY }, 'window'), L = cm.getLine(pos.line); if (!/[\w]/.test(L[pos.ch] || '') || e.target.classList.contains('cm-comment')) return;
      const my = ++seq; let t = hoverText(cm, ed, pos);
      if (t === null && HiEd._lang(ed, '') === 'python') { const d = await ask(cm, ed, 'hover', pos); if (my !== seq) return; t = d.doc || (d.kind && d.kind !== 'keyword' ? d.d + '\n' + d.kind : ''); }
      if (t && t.trim()) { const p = cm.charCoords(pos, 'window'); tip(docHtml(t), e.clientX - 10, p.top); }
    }, 450); });
    el.addEventListener('mouseleave', () => { clearTimeout(ht); seq++; if (TIP && !TIP.classList.contains('sm-sig')) hideTip(); });
    el.addEventListener('mousedown', (e) => { if (!TIP || !TIP.contains(e.target)) hideTip(); if ((e.ctrlKey || e.metaKey) && e.button === 0) { const pos = cm.coordsChar({ left: e.clientX, top: e.clientY }, 'window'); setTimeout(() => define(cm, ed, pos), 0); } });
    if (ed.status) { ed.status.style.cursor = 'pointer'; ed.status.addEventListener('click', () => next(cm)); }
  }
  // more checks, after those of hitech-editor.js
  function lint(lang, text, ed) {
    try {
      if (lang === 'ansible') return lintAnsible(text, ed);
      if (lang === 'jinja' || lang === 'jinja-xml') { const o = []; if (ed.ctx) lintNames(text, ed, o, false); return o; }
      if (lang === 'hcl') return lintTF(text, ed);
    } catch (e) { console.error('smart', e); }
    return [];
  }
  const FV = {};
  function fromVars(text) {                                    // the Variables box of NETCONF and CLI
    if (FV.t === text) return FV.d; let v = null; try { v = window.jsyaml ? jsyaml.load(text) : JSON.parse(text); } catch (e) { return null; }
    const d = { vars: {}, hosts: [], groups: [], files: [], roles: [], open: !v || typeof v !== 'object' };
    Object.entries(v && typeof v === 'object' ? v : {}).forEach(([k, x]) => { const one = Array.isArray(x) ? x[0] : x, o = one && typeof one === 'object'; d.vars[k] = { src: ['Variables'], keys: o ? Object.keys(one) : [], list: Array.isArray(x) }; if (!o) d.vars[k].v = String(x).slice(0, 60); });
    FV.t = text; FV.d = d; return d;
  }
  window.HiSmart = { wire, fromVars, lint, changed, near, show, _yaml: yaml, _schema: schema, _hints: hints, _apply: apply };
})();
