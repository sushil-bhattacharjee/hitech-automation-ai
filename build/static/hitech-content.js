/* 1.94.0: ⎇ Git — the hiTech007 content repos (they arrive by themselves) and the user's own repo.
   Server side: tools/content_repos.py. Look: the .hr- styles of hitech-repo.js. */
window.HiContent = (function () {
  'use strict';
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const NAME = { restconf: 'RESTCONF', 'cml-api': 'CML API', 'netbox-api': 'NetBox API', netconf: 'NETCONF', cli: 'CLI (Netmiko)', yang: 'YANG', xpath: 'XPath', python: 'Python', ansible: 'Ansible', terraform: 'Terraform' };
  const SCOPE = { restconf: 'restconf', 'cml-api': 'restconf', 'netbox-api': 'restconf', netconf: 'netconf', cli: 'cli', xpath: 'xpath', python: 'python' };
  const SAME = ['restconf', 'cml-api', 'netbox-api'];          // they share the RESTCONF page
  const EVERY = 5 * 60 * 1000;
  const apps = {};                                             // ansible / terraform: how to refresh the page
  const css = document.createElement('style');
  css.textContent = `
.hr-card input[type=radio] { width:auto; margin:2px 0 0; padding:0; }
.hr-card label.hc-c { display:flex; gap:9px; align-items:flex-start; padding:5px 0; margin:0; cursor:pointer; color:inherit; font-size:13px; }
.hc-c i { display:block; font-style:normal; color:#94a3b8; font-size:11.5px; line-height:1.45; }
.hc-k { display:flex; gap:4px; margin-left:14px; } .hr-card h4 .hc-k button { margin:0; font-size:12px; padding:1px 9px; border:1px solid #475569; border-radius:4px; color:#94a3b8; }
.hr-card h4 .hc-k button.on { background:#2563eb; border-color:#2563eb; color:#fff; }
.hc-t { max-height:190px; overflow:auto; margin-top:6px; } .hr-card .hc-t label { display:flex; gap:8px; margin:0; padding:3px 0; color:inherit; font-size:12.5px; cursor:pointer; } .hc-t span { color:#94a3b8; }
.hc-toast { position:fixed; right:18px; bottom:18px; z-index:9999; max-width:360px; background:#0f172a; color:#e2e8f0; border:1px solid #334155; border-left:4px solid #22c55e; border-radius:6px; padding:9px 13px; font-size:12.5px; line-height:1.5; box-shadow:0 8px 28px rgba(0,0,0,.35); }`;
  document.head.appendChild(css);

  async function call(path, body) {
    try {
      const r = await fetch('/api/content-repos' + path, body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : undefined);
      const d = await r.json(); if (!r.ok && !d.error) d.error = 'HTTP ' + r.status; return d;
    } catch (e) { return { ok: false, error: 'the server did not answer' }; }
  }

  async function refresh(kind) {
    if (SCOPE[kind]) {
      const c = (typeof RC_CTRLS !== 'undefined') && RC_CTRLS[SCOPE[kind]]; if (c) await c.reload();
      if (SCOPE[kind] === 'restconf' && typeof rcLoadEnvs === 'function') rcLoadEnvs();
    } else if (kind === 'yang') { if (window.yangReload) await window.yangReload(); await RC_CTRLS.yang.reload(); }
    else if (apps[kind]) await apps[kind].refresh();
  }

  // ------------------------------------------------ by itself: when the page opens, then every 5 minutes
  let last = 0, running = false;
  async function auto() {
    if (running || document.hidden || Date.now() - last < EVERY - 5000) return;
    running = true; last = Date.now();
    const d = await call('/check', {}); running = false;
    const kinds = Object.keys(d.changed || {}), lines = [];
    for (const k of kinds) {
      const r = d.changed[k];
      await refresh(k);
      const w = [r.added && r.added + ' new', r.updated && r.updated + ' updated', r.removed && r.removed + ' removed'].filter(Boolean);
      if (r.conflicts) w.push(r.conflicts + ' you changed too (kept yours, see ⎇ Git)');
      if (w.length) lines.push('<b>' + esc(NAME[k]) + '</b>: ' + w.join(', ') + (apps[k] && r.updated && r.tops.includes(apps[k].project()) ? '. A file that is open shows the old version until you open it again' : ''));
    }
    if (lines.length) toast(lines.join('<br>'));
  }
  function toast(html) {
    document.querySelectorAll('.hc-toast').forEach((x) => x.remove());
    const t = document.createElement('div'); t.className = 'hc-toast'; t.setAttribute('role', 'status'); t.innerHTML = '⎇ New from the repo<br>' + html;
    t.onclick = () => t.remove(); document.body.appendChild(t); setTimeout(() => t.remove(), 9000);
  }
  window.addEventListener('load', () => setTimeout(auto, 3000));
  setInterval(auto, 60 * 1000);
  document.addEventListener('visibilitychange', auto);

  // ------------------------------------------------ the window
  async function open(kind) {
    const ov = document.createElement('div'); ov.className = 'hr-ov';
    ov.innerHTML = '<div class="hr-card" role="dialog" aria-label="Git"><h4><span class="hc-h"></span><button type="button" class="x" aria-label="Close">✕</button></h4><div class="hr-main"></div><div class="hr-out" role="status"></div></div>';
    document.body.appendChild(ov);
    const $ = (s) => ov.querySelector(s), main = $('.hr-main'), out = $('.hr-out');
    const key = (e) => { if (e.key === 'Escape') close(); };
    const close = () => { ov.remove(); document.removeEventListener('keydown', key); };
    document.addEventListener('keydown', key); $('.x').onclick = close;
    const say = (t, bad, html) => { out.className = 'hr-out' + (bad ? ' bad' : ''); if (html) out.innerHTML = t; else out.textContent = t || ''; };
    const busy = async (t, fn) => { say(t); const b = [...ov.querySelectorAll('.hr-main button')]; b.forEach((x) => { x.dataset.w = x.disabled ? '1' : ''; x.disabled = true; });
      try { return await fn(); } finally { b.forEach((x) => { if (x.isConnected) x.disabled = !!x.dataset.w; }); } };
    const post = (path, body) => call(path, { kind, ...body });
    const sum = (r) => [r.added && r.added + ' added', r.updated && r.updated + ' updated', r.removed && r.removed + ' removed', r.conflicts && r.conflicts + ' changed on both sides (kept yours)'].filter(Boolean).join(', ') || 'nothing new';

    function head() {
      const h = $('.hc-h'); h.style.display = 'flex'; h.innerHTML = '⎇ Git: ' + esc(SAME.includes(kind) ? 'RESTCONF page' : NAME[kind]);
      if (!SAME.includes(kind)) return;
      const k = document.createElement('span'); k.className = 'hc-k';
      SAME.forEach((x) => { const b = document.createElement('button'); b.type = 'button'; b.textContent = NAME[x]; b.className = x === kind ? 'on' : ''; b.onclick = () => { kind = x; say(''); show(); }; k.appendChild(b); });
      h.appendChild(k);
    }

    async function show(pick) {
      head();
      const s = await call('?kind=' + kind); main.innerHTML = '';
      if (!s.ok) return say(s.error, true);
      const mode = pick || s.mode, own = s.own, link = (u) => '<a href="' + esc(u) + '" target="_blank" rel="noopener" style="color:#60a5fa">' + esc(u.replace('https://', '')) + '</a>';
      const a = document.createElement('div'); a.className = 'hr-s';
      const opt = (v, t, n) => '<label class="hc-c"><input type="radio" name="hc-m" value="' + v + '"' + (mode === v ? ' checked' : '') + '><span>' + t + '<i>' + n + '</i></span></label>';
      a.innerHTML = opt('default', 'hiTech007 repo', link(s.hub.url) + (s.hub.commit ? ' @ ' + esc(s.hub.commit) : ' (nothing in it yet)') + '. New content comes in by itself. What you change stays yours.') +
        opt('both', 'hiTech007 repo + my own repo', 'You keep getting ours, and you push your work to your own repo or to your fork of ours.') +
        opt('own', 'Only my own repo', 'Your own work always stays. Only what came from the hiTech007 repo, and you never changed, is taken away. You can switch back at any time.');
      a.querySelectorAll('input').forEach((r) => { r.onchange = () => { if (r.value !== 'default' && !own) return show(r.value);
        busy('Changing…', async () => { const d = await post('/set', { mode: r.value }); await refresh(kind); await show(); say(d.ok ? 'Done: ' + sum(d.result) + '.' : d.error, !d.ok); }); }; });
      main.appendChild(a);

      const note = (html, btns) => { const w = document.createElement('div'); w.className = 'hr-s'; w.innerHTML = '<div class="hr-w" style="margin:0">' + html + '<div class="hr-b" style="margin-top:6px"></div></div>';
        btns.forEach(([t, fn]) => { const b = document.createElement('button'); b.type = 'button'; b.textContent = t; b.onclick = fn; w.querySelector('.hr-b').appendChild(b); }); main.appendChild(w); };
      const pull = (body, t) => busy(t || 'Pulling…', async () => { const r = await post('/pull', body); await refresh(kind); await show(); say(r.ok ? 'Pulled: ' + sum(r) + '.' : r.error, !r.ok); });
      if (s.conflicts.length) note('A new version is available of ' + s.conflicts.length + ' that you changed too. Yours are kept: <b>' + s.conflicts.slice(0, 8).map(esc).join('</b>, <b>') + '</b>' + (s.conflicts.length > 8 ? ' …' : ''),
        [['Take the new versions', () => { if (confirm('Replace your versions with the ones of the repo?')) pull({ take: s.conflict_paths }, 'Taking them…'); }],
          ['Keep mine', () => busy('…', async () => { const r = await post('/keep', {}); await show(); say(r.ok ? 'Yours are kept.' : r.error, !r.ok); })]]);
      if (s.skipped.length) note('You already have a project with the same name, so the one of the repo was not copied: <b>' + s.skipped.map(esc).join('</b>, <b>') + '</b>. Rename yours to get both.', []);

      if (mode !== 'default') {
        const o = document.createElement(own ? 'details' : 'div'); o.className = 'hr-s';
        o.innerHTML = (own ? '<summary style="cursor:pointer">My repo: ' + link(own.url) + ' <span class="hr-n">(' + esc(own.branch) + (own.commit ? ' @ ' + esc(own.commit) : ', empty') + (own.has_token ? '' : ', no token: read only') + ')</span></summary>' : '<b>My own repo</b>') +
          '<label>Repo address<input class="u" placeholder="https://gitlab.com/you/my-repo  or  https://github.com/you/my-repo" spellcheck="false" value="' + esc(own ? own.url : '') + '"></label>' +
          '<div class="hr-row"><label>Branch<input class="b" placeholder="main" spellcheck="false" value="' + esc(own ? own.branch : '') + '"></label><label>Token<input class="t" type="password" autocomplete="new-password" placeholder="' + (own && own.has_token ? 'saved, type to replace' : 'needed for a private repo, a push and a fork') + '"></label></div>' +
          '<div class="hr-n"><b>GitLab:</b> your picture → Edit profile → Personal access tokens → scope <b>api</b> (free plan too). <b>GitHub:</b> fine-grained token for this repo only, <b>Contents: Read and write</b>. It is kept in your account only and never shown again.</div>' +
          '<div class="hr-b"><button type="button" class="p sv">' + (own ? 'Save' : 'Connect') + '</button><button type="button" class="fk" title="Makes a private copy in your GitLab account and connects it">⑂ Fork the hiTech007 repo for me</button><span style="flex:1"></span>' + (own ? '<button type="button" class="un">Remove my repo</button>' : '') + '</div>';
        const q = (c) => o.querySelector(c);
        const done = async (d, t) => { if (!d.ok) return say(d.error, true); await refresh(kind); await show(); say(t + ' ' + sum(d.result) + '.'); };
        q('.sv').onclick = () => busy('Connecting…', async () => done(await post('/set', { mode, url: q('.u').value, branch: q('.b').value, token: q('.t').value }), 'Connected:'));
        q('.fk').onclick = () => { if (!q('.t').value) return say('Type your GitLab token (scope api) first.', true); busy('Making your fork…', async () => done(await post('/fork', { token: q('.t').value }), 'Your fork is ready:')); };
        if (own) q('.un').onclick = () => { if (confirm('Remove your repo and its token from here? Your work stays.')) busy('…', async () => { const r = await post('/unlink', {}); await show(); say(r.ok ? 'Removed.' : r.error, !r.ok); }); };
        main.appendChild(o);
        if (own) main.appendChild(pushBox(s));
      }
      const f = document.createElement('div'); f.className = 'hr-s'; f.innerHTML = '<div class="hr-b" style="margin:0">' + (mode !== 'default' && own ? '' : '<button type="button" class="ck" title="Get what is new in the repo now">⤓ Pull</button>') +
        (s.deleted_here ? '<button type="button" class="rs" title="You deleted them here, so they do not come back by themselves">Bring back ' + s.deleted_here + ' deleted</button>' : '') + '<span style="flex:1"></span>' +
        (apps[kind] ? '<button type="button" class="pr" title="Clone a single repo as a project, or connect only the open project">One repo per project…</button>' : '') + '</div>';
      ov.querySelectorAll('.ck').forEach((b) => { b.onclick = () => pull({}, 'Pulling…'); });
      if (f.querySelector('.ck')) f.querySelector('.ck').onclick = () => pull({}, 'Pulling…');
      if (s.deleted_here) f.querySelector('.rs').onclick = () => pull({ restore: true }, 'Bringing them back…');
      if (apps[kind]) f.querySelector('.pr').onclick = () => { close(); HiRepo.open(kind, apps[kind]); };
      main.appendChild(f);
      if (s.last.error) say(s.last.error, true);
    }

    function pushBox(s) {
      const d = document.createElement('div'); d.className = 'hr-s';
      const first = !s.tops.some((t) => t.in_repo);
      const what = (t) => { const w = [t.new && t.new + ' new', t.changed && t.changed + ' changed', t.deleted && t.deleted + ' deleted'].filter(Boolean).join(', '); return !t.count ? 'deleted here: tick to delete it in the repo too' : t.in_repo ? (w || 'no changes') : 'not in the repo yet'; };
      d.innerHTML = '<b>Pull and push: my repo</b>' + (s.own.is_hub ? '<div class="hr-w">This is the hiTech007 repo: everybody gets what you push, within about 5 minutes.</div>' : '') +
        (s.tops.length ? '<div class="hc-t">' + s.tops.map((t, i) => '<label><input type="checkbox" data-i="' + i + '"' + (t.count && (t.in_repo || (first && !s.own.is_hub)) ? ' checked' : '') + '><b>' + esc(t.name) + '</b><span>' + what(t) + '</span></label>').join('') + '</div>' : '<div class="hr-n">Nothing here yet.</div>') +
        (s.loose ? '<div class="hr-w">' + s.loose + ' saved ' + (s.loose > 1 ? 'items are' : 'item is') + ' not in a folder, so ' + (s.loose > 1 ? 'they are' : 'it is') + ' not pushed. Drag ' + (s.loose > 1 ? 'them' : 'it') + ' into a folder on the left first.</div>' : '') +
        (SCOPE[kind] === 'restconf' ? '<div class="hc-t"><label><input type="checkbox" class="env"><span>also my environments (addresses are pushed, passwords and tokens are not)</span></label></div>' : '') +
        '<label>What did you change? (commit message)<input class="msg" placeholder="optional"></label><div class="hr-b"><button type="button" class="ck" title="Get what is new in the repo, for example what you pushed from another computer">⤓ Pull</button><button type="button" class="p go">⤒ Push</button><span class="hr-n" style="margin:0">' +
        (s.own.has_token ? (s.tree ? 'Passwords and tokens in requests become {{password}} and {{token}}.' : '') : 'Open “My repo” above and add your token to push.') + '</span></div><div class="sec"></div>';
      const go = d.querySelector('.go'); go.disabled = !s.own.has_token || !s.tops.length;
      const run = (allow, first, again) => busy(first && !again ? 'Pulling, then pushing…' : 'Pushing…', async () => {
        const on = [...d.querySelectorAll('[data-i]:checked')].map((x) => s.tops[+x.dataset.i]), env = d.querySelector('.env'), sec = d.querySelector('.sec');
        const r = await post('/push', { tops: on.filter((t) => t.count).map((t) => t.name), remove: on.filter((t) => !t.count).map((t) => t.name), message: d.querySelector('.msg').value,
          collections: SCOPE[kind] === 'restconf' ? gitCollectionsForPush().files : {}, envs: !!(env && env.checked), allow_secrets: !!allow, pull_first: !!first });
        sec.innerHTML = '';
        if (r.behind) {                                          // pushed from another place since the last pull: ask
          say('');
          const t = r.when ? new Date(r.when) : null;
          sec.innerHTML = '<div class="hr-w">The repo has something newer than you have here' + (r.title ? ': <b>' + esc(r.title) + '</b>' : '') + (r.who || t ? ' <span>(' + esc([r.who, t && !isNaN(t) ? t.toLocaleString() : ''].filter(Boolean).join(', ')) + ')</span>' : '') +
            '.<br>Pull it first? What you changed here stays.<div class="hr-b" style="margin-top:6px"><button type="button" class="p pp">⤓ Pull, then ⤒ push</button><button type="button" class="po">⤓ Only pull</button><button type="button" class="no">Cancel</button></div></div>';
          sec.querySelector('.pp').onclick = () => run(allow, true); sec.querySelector('.po').onclick = () => d.querySelector('.ck').click();
          sec.querySelector('.no').onclick = () => { sec.innerHTML = ''; say('Nothing was pushed.'); };
          sec.scrollIntoView({ block: 'nearest' }); return;
        }
        if (r.again && !again) { await refresh(kind); return run(allow, true, r.pulled || {}); }
        if (r.secrets) {
          say('');
          const w = d.querySelector('.sec'); w.innerHTML = '<div class="hr-w">🔑 Nothing was pushed. These lines look like they hold a password or token: ' + r.secrets.slice(0, 8).map((x) => '<b>' + esc(x.file) + '</b> line ' + x.line).join(', ') + (r.secrets.length > 8 ? ' …' : '') +
            '.<br>In a public repo everybody can read them, and git keeps them in its history.<div class="hr-b" style="margin-top:6px"><button type="button">Push them anyway</button></div></div>';
          w.querySelector('button').onclick = () => run(true, first); return;
        }
        if (!r.ok) { if (r.conflicts) await refresh(kind); await show(); main.parentNode.scrollTop = 0; return say(r.error, true); }
        await show();
        if (!r.changed) return say('Nothing to push: the repo already has it.');
        say((again ? 'Pulled: ' + sum(again) + '. ' : '') + 'Pushed ' + r.files + ' file(s)' + (r.deleted ? ', deleted ' + r.deleted : '') + ': <a target="_blank" rel="noopener" href="' + esc(r.url) + '">commit ' + esc(r.commit) + '</a>', false, true);
      });
      go.onclick = () => { if (apps[kind] && apps[kind].dirty() && !confirm('The editor has unsaved changes. Push without them?')) return; run(false); };
      return d;
    }
    await show();
  }
  return { open, auto, register: (kind, app) => { apps[kind] = app; } };
})();
