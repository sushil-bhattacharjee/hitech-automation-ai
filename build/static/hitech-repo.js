/* 1.83.0: ⎇ Repo dialog for Ansible and Terraform projects (GitHub, GitLab). Server side: tools/project_repo.py */
window.HiRepo = (function () {
  'use strict';
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const css = document.createElement('style');
  css.textContent = `
.hr-ov { position:fixed; inset:0; background:rgba(0,0,0,.45); z-index:10000; display:flex; align-items:center; justify-content:center; }
.hr-card { background:#0f172a; color:#e2e8f0; border:1px solid #334155; border-radius:10px; width:min(660px,95vw); max-height:92vh; overflow:auto; font-size:13px; box-shadow:0 12px 48px rgba(0,0,0,.5); }
.hr-card h4 { margin:0; padding:10px 16px; font-size:14px; display:flex; border-bottom:1px solid #1e293b; }
.hr-card h4 button { margin:0 0 0 auto; background:none; border:0; color:#94a3b8; cursor:pointer; font-size:14px; }
.hr-s { padding:10px 16px; border-bottom:1px solid #1e293b; }
.hr-s > b { font-size:13px; }
.hr-card label { display:block; margin-top:6px; color:#94a3b8; font-size:12px; }
.hr-card input:not([type=checkbox]) { width:100%; box-sizing:border-box; font-size:13px; padding:5px 7px; margin-top:2px; background:#1e293b; color:#e2e8f0; border:1px solid #334155; border-radius:5px; }
.hr-row { display:flex; gap:8px; } .hr-row label { flex:1; }
.hr-b { display:flex; gap:6px; margin-top:9px; flex-wrap:wrap; align-items:center; }
.hr-b button { margin:0; padding:5px 12px; font-size:12.5px; border-radius:5px; border:1px solid #475569; background:#1e293b; color:#e2e8f0; cursor:pointer; }
.hr-b button.p { background:#2563eb; border-color:#2563eb; color:#fff; } .hr-b button:disabled { opacity:.45; cursor:default; }
.hr-n { color:#94a3b8; font-size:11.5px; margin-top:6px; line-height:1.45; }
.hr-l { margin:6px 0 0; padding:6px 8px; background:#0b1220; border-radius:5px; font:12px/1.55 ui-monospace,Consolas,monospace; max-height:150px; overflow:auto; }
.hr-l .n { color:#4ade80; } .hr-l .m { color:#fbbf24; } .hr-l .d { color:#f87171; }
.hr-w { margin-top:7px; padding:6px 9px; border-radius:5px; background:#451a03; color:#fdba74; font-size:12px; line-height:1.5; }
.hr-out { padding:9px 16px 12px; font-size:12.5px; color:#94a3b8; white-space:pre-wrap; min-height:18px; } .hr-out.bad { color:#f87171; } .hr-out a { color:#60a5fa; }`;
  document.head.appendChild(css);

  async function call(path, body) {
    try {
      const r = await fetch('/api/project-repo' + path, body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : undefined);
      const d = await r.json(); if (!r.ok && !d.error) d.error = 'HTTP ' + r.status; return d;
    } catch (e) { return { ok: false, error: 'the server did not answer' }; }
  }

  const TOKEN = 'Only for a private repo, or to push. <b>GitLab:</b> your picture → Edit profile → Personal access tokens → scope <b>api</b> (free plan too). ' +
    '<b>GitHub:</b> fine-grained token for this repo only, <b>Contents: Read and write</b>. It is kept in your account only and never shown again.';
  const form = (name) =>
    '<label>Repo address<input class="r-url" placeholder="https://gitlab.com/you/my-project  or  https://github.com/you/my-project" spellcheck="false"></label>' +
    '<div class="hr-row"><label>Branch<input class="r-br" placeholder="main" spellcheck="false"></label>' +
    (name ? '<label>Name of the new project<input class="r-name" placeholder="same as the repo" spellcheck="false"></label>' : '') +
    '<label>Token (optional)<input class="r-tok" type="password" autocomplete="new-password"></label></div><div class="hr-n">' + TOKEN + '</div>';

  async function open(kind, app) {
    const ov = document.createElement('div'); ov.className = 'hr-ov';
    ov.innerHTML = '<div class="hr-card" role="dialog" aria-label="Repo"><h4>⎇ Repo: ' + (kind === 'ansible' ? 'Ansible' : 'Terraform') +
      '<button type="button" class="x" aria-label="Close">✕</button></h4><div class="hr-main"></div><div class="hr-out" role="status"></div></div>';
    document.body.appendChild(ov);
    const $ = (s) => ov.querySelector(s), main = $('.hr-main'), out = $('.hr-out');
    const key = (e) => { if (e.key === 'Escape') close(); };
    const close = () => { ov.remove(); document.removeEventListener('keydown', key); };
    document.addEventListener('keydown', key); $('.x').onclick = close;
    const say = (t, bad, html) => { out.className = 'hr-out' + (bad ? ' bad' : ''); if (html) out.innerHTML = t; else out.textContent = t; };
    const busy = async (t, fn) => { say(t); const b = [...ov.querySelectorAll('.hr-b button')], was = b.map((x) => x.disabled); b.forEach((x) => { x.disabled = true; });
      try { return await fn(); } finally { b.forEach((x, i) => { if (x.isConnected) x.disabled = was[i]; }); } };
    const unsaved = () => app.dirty() && !confirm('You have unsaved changes in the editor. Continue without them?');
    const vals = (box) => ({ kind, url: box.querySelector('.r-url').value, branch: box.querySelector('.r-br').value, token: box.querySelector('.r-tok').value });

    function cloneBox(folded) {
      const d = document.createElement(folded ? 'details' : 'div'); d.className = 'hr-s';
      d.innerHTML = (folded ? '<summary style="cursor:pointer">Clone another repo as a new project</summary>' : '<b>Clone a repo as a new project</b>') + form(true) +
        '<div class="hr-b"><button type="button" class="p go">⤓ Clone</button></div>';
      d.querySelector('.go').onclick = () => { if (unsaved()) return; busy('Cloning…', async () => {
        const r = await call('/clone', { ...vals(d), project: d.querySelector('.r-name').value });
        if (!r.ok) return say(r.error, true);
        await app.reload(r.project); await show();
        say('Project ' + r.project + ' created from branch ' + r.branch + ': ' + r.files + ' files.' + (r.left_out.length ? '\nNot copied: ' + r.left_out.join(', ') : ''));
      }); };
      return d;
    }

    async function show() {
      const p = app.project(), s = await call('?kind=' + kind + '&project=' + encodeURIComponent(p));
      main.innerHTML = '';
      if (!s.ok) return say(s.error, true);
      if (!s.linked) {
        main.appendChild(cloneBox(false));
        if (p) {
          const c = document.createElement('details'); c.className = 'hr-s';
          c.innerHTML = '<summary style="cursor:pointer">Connect the open project <b>' + esc(p) + '</b> to a repo you already have</summary>' + form(false) +
            '<div class="hr-b"><button type="button" class="p go">Connect</button></div>';
          c.querySelector('.go').onclick = () => busy('Connecting…', async () => {
            const r = await call('/connect', { ...vals(c), project: p });
            if (!r.ok) return say(r.error, true);
            await show(); say('Connected. If the repo already has files, click ⤓ Pull first. If it is empty, click ⤒ Push.');
          });
          main.appendChild(c);
        }
        return;
      }
      const n = s.new.length + s.changed.length + s.deleted.length, conf = new Set(s.conflicts);
      const row = (c, m, f) => '<div><span class="' + c + '">' + m + '</span> ' + esc(f) + (conf.has(f) ? ' <span class="d">⚠ also changed in the repo</span>' : '') + '</div>';
      const b = document.createElement('div'); b.className = 'hr-s';
      b.innerHTML = '<b>' + esc(s.project) + '</b> ↔ <a href="' + esc(s.url) + '" target="_blank" rel="noopener" style="color:#60a5fa">' + esc(s.url.replace('https://', '')) + '</a>' +
        '<span class="hr-n"> (' + esc(s.branch) + (s.commit ? ' @ ' + esc(s.commit) : ', not pulled yet') + ')</span>' +
        '<div class="hr-n" style="font-size:12.5px;color:#cbd5e1">' + (n ? 'Your changes (' + n + '):' : 'No changes: your files are the same as at the last pull or push.') + '</div>' +
        (n ? '<div class="hr-l">' + s.new.map((f) => row('n', '＋ new    ', f)).join('') + s.changed.map((f) => row('m', '● changed', f)).join('') + s.deleted.map((f) => row('d', '－ deleted', f)).join('') + '</div>' : '') +
        (conf.size ? '<div class="hr-w">⚠ ' + conf.size + ' file(s) were changed by you and in the repo. Yours are open here; a push replaces the repo\'s version.<div class="hr-b" style="margin-top:5px"><button type="button" class="take">Use the repo\'s version of these</button></div></div>' : '') +
        (s.secrets.length ? '<div class="hr-w">🔑 These lines look like they hold a password or token: ' + s.secrets.slice(0, 8).map((x) => '<b>' + esc(x.file) + '</b> line ' + x.line).join(', ') +
          (s.secrets.length > 8 ? ' …' : '') + '.<br>In a public repo everybody can read them, and git keeps them in its history.<label style="color:inherit"><input type="checkbox" class="sec"> I know, push them</label></div>' : '') +
        (s.left_out.length ? '<div class="hr-n">Never pushed (state, keys, dot-files, .gitignore): ' + esc(s.left_out.slice(0, 6).join(', ')) + (s.left_out.length > 6 ? ' …' : '') + '</div>' : '') +
        '<label>What did you change? (commit message)<input class="msg" placeholder="Update ' + esc(s.project) + ' from Software-Automation-AI"></label>' +
        '<div class="hr-b"><button type="button" class="pull">⤓ Pull</button><button type="button" class="p push">⤒ Push</button>' +
        '<span class="hr-n" style="margin:0">' + (s.has_token ? '' : 'To push, add your token below.') + '</span><span style="flex:1"></span><button type="button" class="un">Unlink</button></div>';
      main.appendChild(b);
      const push = b.querySelector('.push'), sec = b.querySelector('.sec');
      const can = () => { push.disabled = !(n && s.has_token && (!sec || sec.checked)); }; can(); if (sec) sec.onchange = can;
      const pull = (take) => { if (unsaved()) return; busy('Pulling…', async () => {
        const r = await call('/pull', { kind, project: p, take });
        if (!r.ok) return say(r.error, true);
        await app.reload(p); await show();
        const part = (t, l) => l.length ? t + ' ' + l.length + ' (' + l.slice(0, 5).join(', ') + (l.length > 5 ? ' …' : '') + ')' : '';
        const parts = [part('added', r.added), part('updated', r.updated), part('removed', r.removed), part('kept yours', r.kept), part('changed on both sides, kept yours', r.conflicts)].filter(Boolean);
        say('Pulled ' + r.commit + ': ' + (parts.join(', ') || 'nothing new') + '.');
      }); };
      b.querySelector('.pull').onclick = () => pull([]);
      const take = b.querySelector('.take');
      if (take) take.onclick = () => { if (confirm('Replace your version of ' + s.conflicts.join(', ') + ' with the repo\'s version?')) pull(s.conflicts); };
      push.onclick = () => { if (app.dirty() && !confirm('The editor has unsaved changes. Push without them?')) return; busy('Pushing…', async () => {
        const r = await call('/push', { kind, project: p, message: b.querySelector('.msg').value, allow_secrets: !!(sec && sec.checked) });
        if (!r.ok) return say(r.error, true);
        await show();
        if (!r.changed) return say('Nothing to push.');
        say('Pushed ' + r.files + ' file(s)' + (r.deleted ? ', deleted ' + r.deleted : '') + ': <a target="_blank" rel="noopener" href="' + esc(r.url) + '">commit ' + esc(r.commit) + '</a>', false, true);
      }); };
      b.querySelector('.un').onclick = async () => { if (!confirm('Unlink this project from its repo? Your files stay; the saved token is removed.')) return;
        await call('/unlink', { kind, project: p }); await show(); say('Unlinked.'); };
      const t = document.createElement('details'); t.className = 'hr-s'; t.open = !s.has_token;
      t.innerHTML = '<summary style="cursor:pointer">' + esc(s.site) + ' token ' + (s.has_token ? '(saved)' : '') + '</summary><label>Token<input class="tk" type="password" autocomplete="new-password" placeholder="' +
        (s.has_token ? 'saved, type to replace' : '') + '"></label><div class="hr-n">' + TOKEN + '</div><div class="hr-b"><button type="button" class="sv">Save token</button></div>';
      t.querySelector('.sv').onclick = () => busy('Saving…', async () => {
        const r = await call('/connect', { kind, project: p, url: s.url, branch: s.branch, token: t.querySelector('.tk').value });
        if (!r.ok) return say(r.error, true);
        await show(); say('Token saved.');
      });
      main.appendChild(t); main.appendChild(cloneBox(true));
    }
    await show();
    const f = ov.querySelector('.hr-main input'); if (f) f.focus();
  }
  return { open };
})();
