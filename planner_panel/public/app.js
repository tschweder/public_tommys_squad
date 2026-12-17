/* app.js — the shell: session, navigation, the project selector, the builder pill,
 * polling, and the human's Task actions (postAction).
 *
 * Views live in view-<name>.js and register themselves with TS.app.registerView().
 * A view is an object {name, title, subtitle, group, icon, order, init, show, hide,
 * project}; the shell calls init once, show on every visit, hide on leaving and
 * project when the selected project changes while the view is showing.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, clear, replace, append, fmt } = TS.ui;

  const GROUPS = [
    ['work', 'Work'],
    ['review', 'Review'],
    ['insight', 'Insight'],
    ['settings', 'Settings'],
  ];

  const store = {
    get(key) {
      try { return localStorage.getItem('tomsquad.' + key); } catch (_) { return null; }
    },
    set(key, value) {
      try {
        if (value === null || value === undefined) localStorage.removeItem('tomsquad.' + key);
        else localStorage.setItem('tomsquad.' + key, String(value));
      } catch (_) { /* private mode: the panel still works, it just forgets */ }
    },
  };

  const state = {
    signedIn: store.get('signedIn') === '1',
    sessionEpoch: 0,
    project: store.get('project'),
    projects: [],
    projectsError: null,
    builder: null,
    theme: store.get('theme') || 'system',
  };

  const views = new Map();
  let current = null;
  let els = null;
  let stopBuilderPoll = null;
  let stopHomePoll = null;
  // Where a visit starts, and where an unknown address leads.
  const START = '#/home';

  /* ------------------------------------------------------------------ polling */

  /** Call fn every ms while the page is visible; returns stop(). */
  function every(ms, fn, { immediate = false } = {}) {
    let timer = null;
    let stopped = false;
    const tick = async () => {
      if (stopped) return;
      if (!document.hidden) {
        try { await fn(); } catch (_) { /* the view shows its own error */ }
      }
      if (!stopped) timer = setTimeout(tick, ms);
    };
    timer = setTimeout(tick, immediate ? 0 : ms);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }

  /* ------------------------------------------------------------------ theme */

  function applyTheme(theme) {
    state.theme = theme;
    store.set('theme', theme === 'system' ? null : theme);
    if (theme === 'system') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', theme);
    if (els && els.themeSeg) els.themeSeg.setValue(theme);
  }

  /* ------------------------------------------------------------------ shell */

  function buildShell() {
    const root = document.getElementById('app');
    const content = document.getElementById('content');

    const nav = h('nav', { class: 'nav', 'aria-label': 'Views' });
    const sidebar = h('aside', { class: 'sidebar', id: 'sidebar' },
      h('a', { class: 'brand', href: '#/home', title: "tommy's squad" },
        TS.ui.brandLockup()),
      nav);

    const themeSeg = TS.ui.segmented([
      { value: 'system', icon: 'monitor', title: 'Follow the system setting' },
      { value: 'light', icon: 'sun', title: 'Light' },
      { value: 'dark', icon: 'moon', title: 'Dark' },
    ], state.theme, applyTheme, { small: true, label: 'Theme' });

    const logoutBtn = TS.ui.button('Sign out', { kind: 'ghost', icon: 'logout', onClick: logout, title: 'End this session' });
    append(sidebar, [h('div', { class: 'sidebar-foot' },
      h('div', { class: 'theme-switch' }, h('span', { class: 'theme-switch-label', text: 'Theme' }), themeSeg),
      logoutBtn)]);

    const title = h('h1', { class: 'page-title' });
    const sub = h('p', { class: 'page-sub' });
    const projectSelect = h('select', { class: 'select', id: 'project', 'aria-label': 'Project' });
    projectSelect.addEventListener('change', () => selectProject(projectSelect.value));
    const pill = h('a', { class: 'builder-pill', href: '#/builder', title: 'The builder for the selected project' },
      h('span', { class: 'dot' }), h('span', { class: 'pill-text', text: 'Builder' }));
    const menuBtn = h('button', {
      class: 'icon-btn menu-btn', type: 'button', 'aria-label': 'Open the navigation',
      on: { click: () => root.classList.toggle('nav-open') },
    }, icon('menu', 'icon-l'));

    // A project is a file (config/projects/<slug>.yaml), so the two
    // controls beside the selector write that file and nothing else. Each one
    // exists only while it can act: New is absent when the project list could
    // not be read (a create would then race a slug the list did not show), and
    // Delete is absent when there is no project selected.
    const newProjectBtn = TS.ui.button('New project', {
      kind: 'ghost', small: true, icon: 'plus', cls: 'project-action',
      title: 'Create a project — writes config/projects/<slug>.yaml',
      onClick: () => createProject(newProjectBtn),
    });
    const deleteProjectBtn = TS.ui.button('Delete project', {
      kind: 'ghost', small: true, icon: 'ban', cls: 'project-action project-action-danger',
      title: 'Archive the selected project — removes its file, keeps its history',
      onClick: () => deleteProject(deleteProjectBtn),
    });

    const topbar = h('header', { class: 'topbar' },
      menuBtn,
      h('div', { class: 'page-head' }, title, sub),
      h('div', { class: 'topbar-tools' },
        h('label', { class: 'project-select' }, icon('folder'), projectSelect),
        newProjectBtn,
        deleteProjectBtn,
        pill));

    const main = h('div', { class: 'main' }, topbar);
    content.parentNode.removeChild(content);
    main.appendChild(content);
    append(root, [sidebar, main]);

    // Close the mobile navigation when the backdrop is clicked.
    root.addEventListener('click', (e) => {
      if (root.classList.contains('nav-open') && !e.target.closest('.sidebar') && !e.target.closest('.menu-btn')) {
        root.classList.remove('nav-open');
      }
    });

    els = { root, content, nav, title, sub, projectSelect, pill, themeSeg,
      newProjectBtn, deleteProjectBtn };
    renderProjectActions();
    renderNav();
  }

  /* Review and Insight are folded by default: most visits go to Home and the
   * Work views, and a folded group still says how much waits inside it — the
   * sum of its views' counts. A person's own choice is remembered. */
  const FOLDED_BY_DEFAULT = new Set('review insight'.split(' '));
  const groupEls = new Map();

  function isFolded(group) {
    const kept = store.get('nav.' + group);
    return kept === null ? FOLDED_BY_DEFAULT.has(group) : kept === 'folded';
  }

  function setFolded(group, folded) {
    store.set('nav.' + group, folded ? 'folded' : 'open');
    const g = groupEls.get(group);
    if (!g) return;
    g.el.classList.toggle('is-folded', folded);
    g.label.setAttribute('aria-expanded', String(!folded));
  }

  function renderGroupCount(group) {
    const g = groupEls.get(group);
    if (!g) return;
    let total = 0;
    let attn = false;
    for (const v of views.values()) {
      if (v.group !== group || !v.navCount) continue;
      total += Number(v.navCount.textContent) || 0;
      attn = attn || v.navCount.classList.contains('attn');
    }
    g.count.textContent = total ? String(total) : '';
    g.count.classList.toggle('attn', attn);
  }

  function renderNav() {
    clear(els.nav);
    groupEls.clear();
    for (const [group, label] of GROUPS) {
      const items = [...views.values()].filter((v) => v.group === group).sort((a, b) => a.order - b.order);
      if (!items.length) continue;
      const count = h('span', { class: 'nav-count' });
      const head = h('button', {
        class: 'nav-group-label', type: 'button',
        on: { click: () => setFolded(group, !isFolded(group)) },
      }, icon('chevron-down', 'icon-s'), h('span', { text: label }), count);
      const g = h('div', { class: 'nav-group' }, head);
      for (const v of items) {
        const kept = v.navCount ? [v.navCount.textContent, v.navCount.classList.contains('attn')] : ['', false];
        v.navItem = h('a', {
          class: 'nav-item', href: `#/${v.name}`, dataset: { view: v.name },
          on: { click: () => els.root.classList.remove('nav-open') },
        }, icon(v.icon), h('span', { text: v.title }), v.navCount = h('span', { class: 'nav-count' }));
        v.navCount.textContent = kept[0];
        v.navCount.classList.toggle('attn', kept[1]);
        g.appendChild(v.navItem);
      }
      groupEls.set(group, { el: g, label: head, count });
      els.nav.appendChild(g);
      setFolded(group, isFolded(group));
      renderGroupCount(group);
    }
  }

  function setHeader(title, subtitle) {
    els.title.textContent = title || '';
    els.sub.textContent = subtitle || '';
    document.title = title ? `${title} · tommy's squad` : "tommy's squad";
  }

  function setCount(name, n, attn) {
    const v = views.get(name);
    if (!v || !v.navCount) return;
    v.navCount.textContent = n ? String(n) : '';
    v.navCount.classList.toggle('attn', !!attn);
    renderGroupCount(v.group);
  }

  /* ------------------------------------------------------------------ projects */

  async function loadProjects() {
    try {
      const data = await TS.api.projects();
      state.projects = (data && data.projects) || [];
      state.projectsError = null;
    } catch (err) {
      state.projects = [];
      state.projectsError = err;
    }
    const sel = els.projectSelect;
    clear(sel);
    if (state.projectsError) {
      sel.appendChild(h('option', { value: '', text: state.projectsError.noRoute ? `Projects are not available in this build` : 'Projects unavailable' }));
      sel.disabled = true;
      state.project = null;
      renderProjectActions();
      return;
    }
    if (!state.projects.length) {
      sel.appendChild(h('option', { value: '', text: 'No projects yet' }));
      sel.disabled = true;
      state.project = null;
      renderProjectActions();
      return;
    }
    sel.disabled = false;
    for (const p of state.projects) {
      sel.appendChild(h('option', { value: p.slug, text: p.slug }));
    }
    if (!state.projects.some((p) => p.slug === state.project)) state.project = state.projects[0].slug;
    sel.value = state.project;
    store.set('project', state.project);
    renderProjectActions();
    // A view can be on screen before this resolves: the shell shows the
    // navigation above, so a person who clicks one the instant it appears opens
    // a view with no project yet, and that view drew the honest "No project"
    // and would keep drawing it. selectProject tells the current view when the
    // human picks a project from the dropdown; this is the same event arriving
    // on its own. Without it, an empty state drawn in the meantime is permanent.
    if (current && current.project) current.project(state.project);
  }

  function selectProject(slug) {
    if (!slug || slug === state.project) return;
    state.project = slug;
    store.set('project', slug);
    els.projectSelect.value = slug;
    renderProjectActions();
    renderPill();
    if (current && current.project) current.project(slug);
  }

  /** New and Delete are present exactly when they can act. */
  function renderProjectActions() {
    if (!els || !els.newProjectBtn) return;
    els.newProjectBtn.hidden = !!state.projectsError;
    els.deleteProjectBtn.hidden = !state.project;
  }

  /**
   * The New project form: the four keys a person knows, and the sentence that
   * says what still has to happen. The file is written by the panel; the queue
   * learns of it from `bootstrap`, which the panel cannot run.
   */
  async function createProject(btn) {
    const values = await TS.ui.dialog({
      title: 'New project',
      icon: 'plus',
      tone: 'accent',
      body: h('p', { class: 'muted', text: 'It is written as config/projects/<slug>.yaml beside the other projects; everything else in the file (concurrency, protected paths, docs, architecture, acceptance) comes from the template.' }),
      fields: [
        { name: 'slug', label: 'Slug', required: true, placeholder: 'my-app', mono: true,
          hint: 'Lower-case letters, digits and hyphens. It names the file, so it cannot be changed later from here.' },
        { name: 'owner', label: 'Forgejo owner', required: true, placeholder: 'tomsquad-public', mono: true,
          hint: 'The organisation or user that will hold the repository.' },
        { name: 'repo', label: 'Repository', required: true, placeholder: 'my-app', mono: true },
        { name: 'default_branch', label: 'Default branch', value: 'main', mono: true },
      ],
      confirm: { label: 'Create' },
      cancel: 'Cancel',
    });
    if (!values) return;
    let data;
    try {
      data = await TS.ui.busy(btn, () => TS.api.createProject(values));
    } catch (err) {
      TS.ui.toast('error', `No project written: ${err.message}`);
      return;
    }
    TS.ui.toast('success', `Project “${data.project.slug}” created.`, { detail: data.next_step });
    await loadProjects();
    selectProject(data.project.slug);
  }

  /**
   * Delete archives: the project's file goes, its Tasks, history and Forgejo
   * repository stay, and the confirmation says so before anything is removed.
   */
  async function deleteProject(btn) {
    const slug = state.project;
    if (!slug) return;
    const ok = await TS.ui.confirm({
      title: `Delete project “${slug}”?`,
      icon: 'ban',
      tone: 'danger',
      body: 'This removes config/projects/' + slug + '.yaml. The project’s Tasks, their history and its Forgejo repository are kept, and its builder loop must be stopped first (the Builder view).',
      confirm: { label: 'Delete project', tone: 'danger' },
      cancel: 'Keep it',
    });
    if (!ok) return;
    let data;
    try {
      data = await TS.ui.busy(btn, () => TS.api.deleteProject(slug));
    } catch (err) {
      TS.ui.toast('error', `Nothing deleted: ${err.message}`);
      return;
    }
    TS.ui.toast('success', `Project “${data.slug}” deleted.`, { detail: data.next_step });
    state.project = null;
    store.set('project', null);
    await loadProjects();
    if (current && current.project) current.project(state.project);
  }

  /** For views that need a project: the slug, or null with an explanation rendered. */
  function requireProject(host) {
    if (state.project) return state.project;
    const err = state.projectsError;
    replace(host, err && err.noRoute
      ? TS.ui.missing('The project list')
      : TS.ui.empty({
        icon: 'folder',
        title: 'No project',
        text: 'Projects come from config/projects/*.yaml and are synchronised by bootstrap.',
      }));
    return null;
  }

  /* ------------------------------------------------------------------ home */

  /* The home page's answer, read by the shell: the view draws it, and the
   * sidebar's counts come from it, so a folded group says what waits inside. */
  async function refreshHome() {
    try {
      state.home = await TS.api.home();
      state.homeError = null;
    } catch (err) {
      state.homeError = err;
      TS.bus.dispatchEvent(new CustomEvent('home', { detail: null }));
      return null;
    }
    const needs = state.home.needs_you;
    const waiting = needs.to_merge.count + needs.failed.count + needs.blocked.count
      + needs.conflicts.count + needs.approvals.total;
    setCount('home', waiting, waiting > 0);
    // A skill proposal is decided on the Skills view's own Proposals tab.
    setCount('skills', needs.approvals.skills, needs.approvals.skills > 0);
    setCount('workers', needs.approvals.workers, needs.approvals.workers > 0);
    setCount('settings', needs.approvals.settings, needs.approvals.settings > 0);
    TS.bus.dispatchEvent(new CustomEvent('home', { detail: state.home }));
    return state.home;
  }

  /* ------------------------------------------------------------------ builder pill */

  async function refreshBuilder() {
    try {
      state.builder = await TS.api.builder();
      state.builderError = null;
    } catch (err) {
      state.builder = null;
      state.builderError = err;
    }
    renderPill();
    TS.bus.dispatchEvent(new CustomEvent('builder', { detail: state.builder }));
  }

  function builderFor(slug) {
    const list = (state.builder && state.builder.projects) || [];
    return list.find((p) => p.slug === slug) || null;
  }

  function renderPill() {
    const pill = els.pill;
    const text = pill.querySelector('.pill-text');
    pill.className = 'builder-pill';
    const err = state.builderError;
    pill.setAttribute('aria-label', 'Builder');
    if (err) {
      text.textContent = 'Builder';
      pill.title = err.noRoute ? `Builder control is not available in this build` : `Builder status unavailable: ${err.message}`;
      return;
    }
    const b = builderFor(state.project);
    if (!b) {
      text.textContent = 'Builder';
      pill.title = 'No builder status for this project yet';
      return;
    }
    const shown = b.down ? 'down' : (b.state || b.desired || 'unknown');
    pill.setAttribute('aria-label', `Builder for ${state.project}: ${shown}`);
    pill.classList.add(`is-${shown}`);
    const label = { running: 'Running', paused: 'Paused', stopped: 'Stopped', draining: 'Draining', down: 'Builder down' }[shown] || shown;
    text.textContent = shown === 'down' ? label : `Builder ${label.toLowerCase()}`;
    pill.title = b.down
      ? `No heartbeat for ${fmt.duration(b.heartbeat_age_s)} — open Builder`
      : `Heartbeat ${fmt.duration(b.heartbeat_age_s)} ago · ${fmt.plural(b.queue_depth || 0, 'Task')} queued`;
    const downCount = ((state.builder && state.builder.projects) || []).filter((p) => p.down).length;
    setCount('builder', downCount, downCount > 0);
  }

  /* ------------------------------------------------------------------ routing */

  function parseHash() {
    return location.hash.replace(/^#\/?/, '').split('/').filter(Boolean).map(decodeURIComponent);
  }

  function route() {
    if (!state.signedIn) return;
    const parts = parseHash();
    const name = parts[0];
    if (!views.has(name)) {
      location.replace(START);
      return;
    }
    activate(name, parts.slice(1));
  }

  function activate(name, rest) {
    const def = views.get(name);
    if (current !== def) {
      if (current) {
        try { current.hide && current.hide(); } catch (e) { console.error(e); }
        current.section.hidden = true;
        current.navItem && current.navItem.removeAttribute('aria-current');
      }
      current = def;
      if (!def.section) {
        def.section = els.content.querySelector(`section[data-view="${name}"]`)
          || els.content.appendChild(h('section', { class: `view view-${name}`, dataset: { view: name } }));
      }
      if (!def.ready) {
        def.ready = true;
        def.init && def.init(def.section);
      }
      def.section.hidden = false;
      def.navItem && def.navItem.setAttribute('aria-current', 'page');
      // The view a person is on is never inside a folded group.
      if (isFolded(def.group)) setFolded(def.group, false);
      setHeader(def.title, def.subtitle);
      window.scrollTo(0, 0);
      def.show && def.show(rest);
    } else if (def.route) {
      def.route(rest);
    }
  }

  function registerView(def) {
    def.order = def.order || 0;
    views.set(def.name, def);
    if (els) renderNav();
  }

  /* ------------------------------------------------------------------ session */

  function renderLogin(message) {
    const host = document.getElementById('login');
    const input = h('input', {
      class: 'input', type: 'password', name: 'password', id: 'login-password',
      autocomplete: 'current-password', required: true,
    });
    const error = h('p', { class: 'form-error', role: 'alert', hidden: !message }, icon('alert', 'icon-s'), message || '');
    const submit = h('button', { class: 'btn btn-primary btn-block', type: 'submit' }, 'Sign in', icon('arrow-right'));
    const form = h('form', { class: 'login-form' },
      h('div', { class: 'field' },
        h('label', { class: 'field-label', for: 'login-password', text: 'Panel password' }),
        input),
      error,
      submit);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!input.value) {
        replace(error, icon('alert', 'icon-s'), 'Enter the panel password.');
        error.hidden = false;
        input.focus();
        return;
      }
      await TS.ui.busy(submit, async () => {
        try {
          await TS.api.login(input.value);
          input.value = '';
          signedIn();
        } catch (err) {
          const text = err.noRoute
            ? `Signing in is not available in this build.`
            : err.status === 401 ? 'That password is not right.' : err.message;
          replace(error, icon('alert', 'icon-s'), text);
          error.hidden = false;
          input.select();
        }
      });
    });
    replace(host, h('div', { class: 'login-card' },
      h('div', { class: 'login-brand' }, TS.ui.brandLockup()),
      h('div', {},
        h('h1', { class: 'login-title', text: 'Sign in' }),
        h('p', { class: 'login-sub', text: 'The control plane for your squad of local models.' })),
      form,
      h('p', { class: 'login-foot' }, icon('lock', 'icon-s'),
        h('span', { text: 'One password from .env. You get a session cookie for 12 hours; no token ever travels in a URL.' }))));
    setTimeout(() => input.focus(), 30);
  }

  function showLogin(message) {
    state.signedIn = false;
    store.set('signedIn', null);
    if (current) {
      try { current.hide && current.hide(); } catch (_) { /* ignore */ }
    }
    current = null;
    if (stopBuilderPoll) stopBuilderPoll();
    stopBuilderPoll = null;
    if (stopHomePoll) stopHomePoll();
    stopHomePoll = null;
    if (TS.taskView) TS.taskView.close();
    document.getElementById('app').hidden = true;
    document.getElementById('login').hidden = false;
    document.title = "Sign in · tommy's squad";
    renderLogin(message);
  }

  async function signedIn() {
    state.signedIn = true;
    state.sessionEpoch += 1;
    store.set('signedIn', '1');
    document.getElementById('login').hidden = true;
    clear(document.getElementById('login'));
    document.getElementById('app').hidden = false;
    for (const v of views.values()) {
      if (v.section) v.section.hidden = true;
      v.navItem && v.navItem.removeAttribute('aria-current');
    }
    await loadProjects();
    refreshBuilder();
    stopBuilderPoll = every(5000, refreshBuilder);
    refreshHome();
    stopHomePoll = every(30000, refreshHome);
    if (!location.hash || location.hash === '#' || location.hash === '#/') location.replace(START);
    route();
  }

  async function logout() {
    try { await TS.api.logout(); } catch (_) { /* signing out locally is enough */ }
    showLogin();
  }

  /* ------------------------------------------------------------------ Task actions */

  /**
   * postAction(id, action) — the contract: POST /api/tasks/<id>/<action> with the
   * session and X-Requested-With, returning the JSON ({"ok": true} or
   * {"ok": false, "error": "Task <id> is <state>"}).
   */
  async function postAction(id, action) {
    try {
      return await TS.api.taskAction(id, action);
    } catch (err) {
      if (err.data && typeof err.data === 'object' && 'ok' in err.data) return err.data;
      if (err.noRoute) return { ok: false, error: `The ${action} action is not available in this build.` };
      return { ok: false, error: err.message };
    }
  }

  const ACTION_TEXT = {
    release: { verb: 'Release', done: 'released — it is queued now' },
    requeue: { verb: 'Requeue', done: 'requeued from the default branch' },
    cancel: { verb: 'Cancel', done: 'cancelled' },
    stop: { verb: 'Stop', done: 'stops at its next Worker boundary' },
    prove: { verb: 'Prove', done: 'in the merge queue — the builder proves it on the default branch as it is now' },
    revise: { verb: 'Revise', done: 'parked again as a draft — change it, then approve and release it' },
    approve: { verb: 'Approve', done: 'approved — it can be released now' },
    replan: { verb: 'Re-plan', done: 'handed to the Planner — a turn runs in its Planner session' },
  };

  /**
   * The owner's re-plan of a failed Task, after saying what it does. The
   * system writes the turn's first message; the owner types nothing.
   */
  async function replanTask(task) {
    const ok = await TS.ui.confirm({
      title: `Hand Task #${task.id}'s failure to the Planner?`,
      icon: 'bulb',
      body: h('div', { class: 'stack-s' },
        h('p', {}, h('b', { text: task.title })),
        h('p', { text: 'One turn starts in the Planner session that filed this Task, or in a new session when that one is archived. The system writes its first message — the Task, how each failed attempt ended, the Failure Report\u2019s facts, the hint where there is one, and the Tasks that wait on it. You do not type it.' }),
        h('p', { text: 'The Planner may file the re-cut as drafts that replace this Task. Nothing runs and nothing is cancelled before your go; this Task stays failed until then.' })),
      confirm: { label: 'Re-plan' },
      cancel: 'Not now',
    });
    if (!ok) return null;
    return postAction(task.id, 'replan');
  }

  /**
   * The owner's approval of a specification. The Task is read again, so what
   * the dialog shows is what the queue holds now, and the hash of exactly that
   * text is what the approval carries: a specification that moved in between
   * is refused by the route. An open question of the Planner is shown instead
   * of the button — the queue would refuse the approval anyway.
   */
  async function approveSpec(task) {
    let data;
    try {
      data = await TS.api.task(task.id);
    } catch (err) {
      return { ok: false, error: err.message };
    }
    const spec = data.spec || {};
    const open = spec.open_questions || [];
    const named = spec.protected_named || [];
    const isProtected = (data.task && data.task.type) === 'protected';
    const workers = ((data.plan && data.plan.stages) || []).map((stage) =>
      h('div', { class: 'row-wrap' },
        h('b', { text: stage.type }),
        h('span', { class: 'mono', text: stage.workers.map((w) => (w.paths || []).join(', ')).filter(Boolean).join(' · ') || '—' })));
    // The Task a Replacement replaces is part of its Specification and its
    // hash: the owner reads what the release will end before approving it.
    const replaces = data.task.replaces;
    const body = h('div', { class: 'stack-s' },
      h('p', {}, h('b', { text: data.task.title }), ' ', TS.ui.chip(data.task.type || 'feature')),
      replaces ? h('div', { class: 'row-wrap' },
        h('span', { class: 'muted', text: 'Replaces' }), TS.ui.taskLink(replaces.id),
        h('span', { text: replaces.title }), TS.ui.stateBadge(replaces.state, true)) : null,
      replaces ? h('p', { class: 'muted', text: `Its release ends #${replaces.id} \u2014 cancelled, or stopped while it runs \u2014 and the Tasks waiting on #${replaces.id} wait on #${task.id} instead.` }) : null,
      data.task.body ? h('pre', { class: 'code', text: data.task.body }) : null,
      h('div', { class: 'stack-s' }, workers),
      h('p', {}, 'Acceptance: ', h('span', { class: 'mono', text: (data.plan && data.plan.acceptance) || '' })),
      h('p', { class: 'muted' }, `sha256 ${spec.sha256 || ''}`,
        spec.versions && spec.versions.length ? ` — this would be version ${spec.versions.length + (spec.approved ? 0 : 1)}` : ' — this would be version 1'),
      open.length ? TS.ui.notice('warning', 'The Planner has open questions',
        h('ul', {}, open.map((q) => h('li', { text: q })))) : null,
      TS.ui.changeNotice(data.task && data.task.type),
      isProtected && named.length ? TS.ui.notice('danger', 'This Task changes protected paths',
        h('div', {}, 'Approving it allows exactly these paths for this Task: ',
          h('span', { class: 'mono', text: named.join(', ') }))) : null,
      isProtected && !named.length ? TS.ui.notice('warning', 'A protected Task that names no protected path',
        'Its implementation paths name none of this project\u2019s protected paths. Edit the Task: name the path, or make it a feature.') : null);
    if (open.length || (isProtected && !named.length)) {
      await TS.ui.confirm({
        title: `Task #${task.id} cannot be approved yet`, icon: 'bulb', body,
        confirm: { label: 'Close' }, cancel: 'Back',
      });
      return null;
    }
    const ok = await TS.ui.confirm({
      title: `Approve the specification of Task #${task.id}?`,
      icon: 'shield',
      tone: isProtected ? 'danger' : undefined,
      body,
      confirm: isProtected
        ? { label: 'Approve and allow the protected paths', tone: 'danger-solid' }
        : { label: 'Approve this specification' },
      cancel: 'Not yet',
    });
    if (!ok) return null;
    try {
      return await TS.api.approveSpec(task.id, {
        sha256: spec.sha256, protected_paths: isProtected ? named : [],
      });
    } catch (err) {
      if (err.data && typeof err.data === 'object' && 'ok' in err.data) return err.data;
      return { ok: false, error: err.message };
    }
  }

  /**
   * The human's stop of a running Task. The Task is read again, so the request
   * names the execution (claim epoch) the queue holds now; a stop for an
   * execution that has since ended is refused by the queue, never applied to
   * the next one.
   */
  async function stopTask(task) {
    let data;
    try {
      data = await TS.api.task(task.id);
    } catch (err) {
      return { ok: false, error: err.message };
    }
    const epoch = data.stop && data.stop.epoch;
    if (!epoch) return { ok: false, error: `Task ${task.id} is ${data.task.state}` };
    const ok = await TS.ui.confirm({
      title: `Stop Task #${task.id}?`,
      icon: 'stop',
      tone: 'danger',
      body: h('div', { class: 'stack-s' },
        h('p', {}, h('b', { text: data.task.title })),
        h('p', { text: `Execution e${epoch} ends at its next Worker boundary: the Worker that is running finishes its turn, no further Worker starts, and the Task is cancelled with no pull request. What the execution did stays in its Evidence Package.` })),
      confirm: { label: 'Stop Task', tone: 'danger-solid' },
      cancel: 'Keep it running',
    });
    if (!ok) return null;
    try {
      return await TS.api.stopTask(task.id, epoch);
    } catch (err) {
      if (err.data && typeof err.data === 'object' && 'ok' in err.data) return err.data;
      if (err.noRoute) return { ok: false, error: 'The stop action is not available in this build.' };
      return { ok: false, error: err.message };
    }
  }

  function go(hash) { location.hash = hash; }

  /** The UI around postAction: confirm a cancel, call, toast, tell the views. */
  async function taskAction(task, action) {
    if (action === 'cancel') {
      const ok = await TS.ui.confirm({
        title: `Cancel Task #${task.id}?`,
        icon: 'ban',
        tone: 'danger',
        body: h('div', { class: 'stack-s' },
          h('p', {}, h('b', { text: task.title })),
          h('p', { text: 'The Task stops here and stays on the board as cancelled. A Task that is building cannot be cancelled; stop it instead.' })),
        confirm: { label: 'Cancel Task', tone: 'danger-solid' },
        cancel: 'Keep it',
      });
      if (!ok) return null;
    }
    let result = action === 'approve'
      ? await approveSpec(task)
      : action === 'stop'
        ? await stopTask(task)
        : action === 'replan'
          ? await replanTask(task)
          : await postAction(task.id, action);
    if (result === null) return null;
    if (action === 'cancel' && result && !result.ok && result.stop && result.stop.epoch) {
      // A running Task is stopped, not cancelled: the queue says so and names
      // the execution, and the stop's own dialog asks to confirm it.
      TS.ui.toast('warning', result.error);
      const stopped = await stopTask(task);
      if (stopped === null) return null;
      result = stopped;
      action = 'stop';
    }
    if (result && result.ok) {
      TS.ui.toast('success', `Task #${task.id} ${ACTION_TEXT[action].done}.`);
      // A release of a Replacement ended the Task it replaces.
      if (result.replaced) {
        const r = result.replaced;
        TS.ui.toast('info', r.stopping
          ? `It replaces Task #${r.task}, which is ${r.state}: a Stop Request for execution e${r.epoch} ends it at its next Worker boundary; the Tasks that waited on it wait on #${task.id}.`
          : `It replaces Task #${r.task}, which is ${r.state} now; the Tasks that waited on it wait on #${task.id}.`);
      }
      // A re-plan's turn runs in a Planner session: the owner follows it there.
      if (action === 'replan' && result.session) {
        if (TS.taskView) TS.taskView.close();
        go(`#/planning/${encodeURIComponent(result.session)}`);
      }
      // A cancelled Task never becomes done: the Tasks waiting on it are never
      // workable until a person unlinks them, so the answer names them.
      const waiting = (result.waiting || []);
      if (waiting.length) {
        TS.ui.toast('warning', `Now waiting on cancelled Task #${task.id}: ${waiting.map((w) => `#${w.id} (${w.state})`).join(', ')}. Open each to unlink the relation or cancel it.`);
      }
    } else {
      TS.ui.toast('error', (result && result.error) || `${ACTION_TEXT[action].verb} failed.`);
    }
    TS.bus.dispatchEvent(new CustomEvent('task-changed', { detail: { id: task.id, action, result } }));
    return result;
  }

  /* ------------------------------------------------------------------ boot */

  function boot() {
    TS.ui.installIcons();
    applyTheme(state.theme);
    buildShell();
    TS.bus.addEventListener('unauthorized', () => {
      if (state.signedIn) showLogin('Your session ended. Sign in again.');
    });
    // Task links anywhere open the Task view over the current view.
    document.addEventListener('click', (e) => {
      const a = e.target.closest && e.target.closest('a.task-link');
      if (!a || !TS.taskView || e.metaKey || e.ctrlKey || e.shiftKey) return;
      e.preventDefault();
      TS.taskView.open(Number(a.dataset.task));
    });
    window.addEventListener('hashchange', route);
    // Ask the server whether this browser still holds a session (/api/whoami).
    TS.api.whoami().then(() => signedIn(), (err) => {
      if (err.status === 401) {
        if (document.getElementById('login').hidden) showLogin();
      } else if (state.signedIn) {
        signedIn(); // no answer to trust: keep the last sign-in; a 401 later shows the login
      } else {
        showLogin();
      }
    });
  }

  TS.app = {
    state, store, every, registerView, setHeader, setCount,
    requireProject, builderFor, refreshBuilder, refreshHome, taskAction, postAction,
    current: () => (current ? current.name : null),
    project: () => state.project,
    projects: () => state.projects,
    // A view whose address names its own project asks the shell's own
    // selector to follow it, so a pasted link, a reload and the dropdown cannot
    // disagree about which project is on screen.
    selectProject: (slug) => selectProject(slug),
    go,
  };
  window.postAction = postAction;

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else setTimeout(boot, 0);
})();
