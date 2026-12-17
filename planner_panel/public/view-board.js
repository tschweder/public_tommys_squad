/* view-board.js — the Board, the human's actions on it, and the Task view
 * that opens over any view, with "Suggest a skill" on a Task and on each of its
 * attempts.
 *
 * Reads: GET /api/board?project=, GET /api/tasks/<id>.
 * Writes: postAction (release, requeue, cancel), POST /api/skills/suggest.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, clear, replace, append, fmt, noValue, STATES, STATE_LABEL, OUTCOME_LABEL } = TS.ui;

  const REFRESH_MS = 5000;
  const NEEDS_HUMAN = ['parked', 'failed', 'reviewing'];

  /* Which controls a Task's state offers, and why. The derivation, from
   * the lifecycle table: each row names the state it starts in and who
   * performs it, and the human's rows are the three actions the panel's role may
   * execute — release, requeue and cancel (routes/tasks.py's HUMAN_ACTIONS). Read
   * off the table, by the state each human row starts in:
   *
   *   parked    → queued      release
   *   parked    → cancelled   cancel
   *   parked    → parked      edit      (the fields change, the state does not)
   *   queued    → cancelled   cancel
   *   failed    → queued      requeue
   *   failed    → cancelled   cancel
   *   reviewing → cancelled   cancel
   *   claimed   → (stop)      stop      (a request the Scheduler honours at
   *   building  → (stop)      stop       the next Worker boundary: cancelled)
   *
   * Edit is the one entry that is not a transition of the lifecycle table: it
   * writes a parked Task's own fields through ``tomsquad_edit_parked``, which
   * refuses any Task that is not parked, so it is offered exactly where the
   * table admits the human and with the same rule — a state with no human row
   * offers no control at all.
   *
   * Every other row belongs to the builder, the reaper or the reconciler, and
   * ``done`` and ``cancelled`` are terminal — so a state with no human row offers
   * no control at all, and a control the table does not allow must be **absent**,
   * never disabled: a person must not be offered a button that cannot work. Those
   * states carry an empty entry rather than being left out, so the map answers
   * for every state the board draws and a state added to the table cannot be
   * silently missing from it.
   *
   * This map is the ONE source of truth for that question — the card and the Task
   * drawer both draw from it (``actionButtons``). The panel offers every human transition in the table, and
   * tests/browser/test_panel_actions.py pins this map against the derivation, so
   * the next state added to the table without its control fails there. */
  const ACTIONS = {
    // A parked Task is a draft until its specification is approved, and only
    // then released: of `approve` and `release` the card draws the one that
    // can work (`actionButtons`).
    parked: ['approve', 'release', 'edit', 'cancel'],
    queued: ['revise', 'cancel'],
    // A running Task is stopped, never cancelled: the request is read at the
    // next Worker boundary, and the Worker that runs finishes its turn first.
    claimed: ['stop'],
    building: ['stop'],
    reviewing: ['prove', 'cancel'],
    // Its branch is not proven on today's default branch: build it again from
    // there, ask once more (the default branch may have moved again), or cancel.
    needs_rebase: ['requeue', 'prove', 'revise', 'cancel'],
    failed: ['requeue', 'revise', 'cancel'],
    done: [],
    cancelled: [],
  };
  /* What each Task type must prove, as the card's chip says it on hover. */
  const TYPE_TITLE = {
    change: 'A change: it replaces a rule, so it may change or remove existing tests',
    refactor: 'A refactor: no test file changes, the whole suite stays green, the public interface stays the same',
    protected: 'It changes a protected path, which the owner allows for this Task alone',
  };
  const ACTION_LOOK = {
    // The owner reads the specification and approves exactly that text.
    approve: { label: 'Approve', icon: 'shield', kind: 'primary' },
    release: { label: 'Release', icon: 'send', kind: 'primary' },
    // Back to parked, as a draft: the specification may be changed, and is
    // approved and released again as its next version.
    revise: { label: 'Revise', icon: 'edit' },
    requeue: { label: 'Requeue', icon: 'requeue' },
    // Hand the failure to the Planner, in one turn of the session that filed
    // the Task. Not a transition of the table: it moves no Task, so it is not in
    // ACTIONS — the drawer offers it beside Requeue when the Task view says so.
    replan: { label: 'Re-plan', icon: 'bulb' },
    cancel: { label: 'Cancel', icon: 'ban', kind: 'danger' },
    stop: { label: 'Stop', icon: 'stop', kind: 'danger' },
    // Ask the merge queue: is this pull request proven on the default branch
    // as it is now? It files a request; it merges nothing.
    prove: { label: 'Prove on main', icon: 'shield' },
    // The human's fourth control, and the only one that opens a dialog
    // rather than calling a function directly. A Task the table admits no
    // transition from — a queued one, a building one — offers it not at all:
    // absence, not a greyed button.
    edit: { label: 'Edit', icon: 'edit' },
  };

  /* ================================================================== the Board */

  const board = {
    name: 'board',
    title: 'Board',
    subtitle: 'Every Task of the project, by state. Releasing a Task is yours alone.',
    group: 'work',
    icon: 'board',
    order: 1,

    data: null,
    error: null,
    seen: new Set(),
    filter: '',
    stop: null,

    init(section) {
      this.search = h('input', {
        class: 'input input-s', type: 'search', placeholder: 'Filter by title or #id',
        'aria-label': 'Filter Tasks',
      });
      this.search.addEventListener('input', TS.ui.debounce(() => {
        this.filter = this.search.value.trim().toLowerCase();
        this.render();
      }, 120));
      this.summary = h('div', { class: 'board-legend' });
      this.updated = h('span', { class: 'muted', text: '' });
      const refresh = TS.ui.button('Refresh', { small: true, icon: 'refresh', onClick: () => this.load(true) });
      this.toolbar = h('div', { class: 'toolbar' },
        h('div', { class: 'input-group' }, icon('search', 'icon-s'), this.search),
        this.summary,
        h('div', { class: 'toolbar-spacer' }),
        this.updated,
        refresh);
      /* The overview the route answers, above the columns. Its sections
       * arrive in the route's one order — what needs you, problems, the last
       * day, builder load — and an empty one is absent, never a heading with
       * nothing under it. The view draws whatever it is sent and names no
       * problem kind: the closed taxonomy is the route's, so a kind it did not
       * close cannot reach this element at all. */
      this.overview = h('div', { class: 'stack-s', 'aria-label': 'Overview' });
      this.host = h('div', {});
      append(section, [this.toolbar, this.overview, this.host]);
      TS.bus.addEventListener('task-changed', () => {
        if (!this.section.hidden) this.load();
      });
    },

    show(parts) {
      this.load(true);
      this.stop = TS.app.every(REFRESH_MS, () => this.load());
      this.route(parts);
    },

    route(parts) {
      if (parts && parts[0] === 'task' && parts[1]) TS.taskView.open(Number(parts[1]), { fromRoute: true });
    },

    hide() {
      if (this.stop) this.stop();
      this.stop = null;
    },

    project() {
      this.data = null;
      this.seen = new Set();
      this.load(true);
    },

    async load(showSkeleton) {
      const slug = TS.app.requireProject(this.host);
      if (!slug) return;
      if (showSkeleton && !this.data) this.renderSkeleton();
      try {
        const data = await TS.api.board(slug);
        if (TS.app.project() !== slug) return;
        const changed = JSON.stringify(data) !== JSON.stringify(this.data);
        this.data = data;
        this.error = null;
        this.updated.textContent = 'Updated ' + fmt.clock(new Date()).slice(0, 8);
        if (changed || showSkeleton) this.render();
      } catch (err) {
        this.error = err;
        this.data = null;
        replace(this.host, TS.ui.errorState(err, 'The board', () => this.load(true)));
        replace(this.summary);
      }
    },

    renderSkeleton() {
      const row = h('div', { class: 'board' });
      for (const s of STATES.slice(0, 6)) {
        row.appendChild(h('div', { class: 'column', dataset: { state: s } },
          h('div', { class: 'column-head' }, h('span', { class: 'dot' }), h('span', { class: 'column-name', text: STATE_LABEL[s] })),
          h('div', { class: 'column-body' }, TS.ui.skeletons('card', s === 'parked' ? 3 : 1))));
      }
      replace(this.host, row);
    },

    collapsed() {
      try {
        const raw = TS.app.store.get('board.collapsed');
        return new Set(raw ? JSON.parse(raw) : ['done', 'cancelled']);
      } catch (_) {
        return new Set(['done', 'cancelled']);
      }
    },

    toggleColumn(state) {
      const c = this.collapsed();
      if (c.has(state)) c.delete(state);
      else c.add(state);
      TS.app.store.set('board.collapsed', JSON.stringify([...c]));
      this.render();
    },

    matches(t) {
      if (!this.filter) return true;
      const f = this.filter.replace(/^#/, '');
      return String(t.id) === f || String(t.id).startsWith(f) || (t.title || '').toLowerCase().includes(this.filter);
    },

    render() {
      const data = this.data;
      if (!data) return;
      const groups = data.groups || {};
      const counts = data.counts || {};
      const collapsed = this.collapsed();
      const scroller = this.host.querySelector('.board');
      const scrollLeft = scroller ? scroller.scrollLeft : 0;

      const row = h('div', { class: 'board', role: 'list', 'aria-label': 'Tasks by state' });
      let needs = 0;
      const nextSeen = new Set();
      for (const state of STATES) {
        const tasks = (groups[state] || []).filter((t) => this.matches(t));
        const total = counts[state] !== undefined ? counts[state] : (groups[state] || []).length;
        if (NEEDS_HUMAN.includes(state)) needs += (groups[state] || []).length;
        const isCollapsed = collapsed.has(state);
        const toggle = h('button', {
          class: 'icon-btn', type: 'button',
          'aria-label': isCollapsed ? `Expand ${STATE_LABEL[state]}` : `Collapse ${STATE_LABEL[state]}`,
          'aria-expanded': String(!isCollapsed),
          on: { click: (e) => { e.stopPropagation(); this.toggleColumn(state); } },
        }, icon(isCollapsed ? 'chevron-right' : 'chevron-left', 'icon-s'));
        const head = h('div', { class: 'column-head' },
          h('span', { class: 'dot' }),
          h('span', { class: 'column-name', text: STATE_LABEL[state] }),
          h('span', {
            class: 'column-count',
            text: total > (groups[state] || []).length ? `${(groups[state] || []).length} of ${total}` : String(total),
          }),
          toggle);
        const body = h('div', { class: 'column-body' });
        if (!tasks.length) {
          body.appendChild(h('div', { class: 'column-empty', text: this.filter ? 'No match' : emptyText(state) }));
        }
        for (const t of tasks) {
          nextSeen.add(t.id);
          body.appendChild(taskCard(t, state, this.seen.size > 0 && !this.seen.has(t.id)));
        }
        if (total > (groups[state] || []).length) {
          body.appendChild(h('div', { class: 'column-more', text: `Showing the newest ${(groups[state] || []).length}` }));
        }
        const col = h('div', { class: 'column' + (isCollapsed ? ' is-collapsed' : ''), dataset: { state }, role: 'listitem' }, head, body);
        if (isCollapsed) col.addEventListener('click', () => this.toggleColumn(state));
        row.appendChild(col);
      }
      this.seen = nextSeen;
      replace(this.host, row);
      row.scrollLeft = scrollLeft;

      this.renderOverview(data.overview || []);

      const parts = NEEDS_HUMAN
        .map((s) => [s, (groups[s] || []).length])
        .filter(([, n]) => n > 0)
        .map(([s, n]) => h('span', { class: 'row' }, h('span', { class: 'dot', style: { '--c': `var(--st-${s})` } }), `${n} ${STATE_LABEL[s].toLowerCase()}`));
      replace(this.summary, parts.length ? [h('span', { text: 'Needs you:' }), ...parts] : [h('span', { text: 'Nothing waits on you.' })]);
      TS.app.setCount('board', needs, needs > 0);
    },

    /** The route's sections, in the route's order, and nothing else.
     * One item is a line: a Task's own link when it names one, the source's
     * sentence, and the detail that sentence carries. */
    renderOverview(sections) {
      replace(this.overview, sections.map((s) => h('section', { class: 'drawer-section', dataset: { section: s.id } },
        h('h2', { class: 'section-title' }, h('span', { text: s.title }), s.count ? h('span', { class: 'muted', text: ` ${s.count}` }) : null),
        h('div', { class: 'row-wrap' }, (s.items || []).map((item) => h('span', { class: 'row' },
          item.task !== null && item.task !== undefined ? TS.ui.taskLink(item.task) : null,
          h('span', { text: item.label }),
          item.detail ? h('span', { class: 'muted', text: item.detail }) : null))))));
    },
  };

  function emptyText(state) {
    return {
      parked: 'Nothing parked. Plan in the Planning tab.',
      queued: 'Nothing queued',
      claimed: 'Nothing claimed',
      building: 'Nothing building',
      reviewing: 'No pull request waits for review',
      failed: 'No failures',
      done: 'Nothing done yet',
      cancelled: 'Nothing cancelled',
    }[state];
  }

  /* The human's stop, as the Task view says it: one asked for and not yet
   * read, or the one that ended an execution. The request's own words. */
  function stopNotice(task, stop) {
    const requests = (stop.requests || []).filter((r) => r.granted);
    const honoured = requests.filter((r) => r.honoured_at);
    const waiting = requests.find((r) => !r.honoured_at && r.epoch === stop.epoch);
    if (waiting) {
      return TS.ui.notice('warning', 'Stop requested',
        `Asked by ${waiting.requested_by} for execution e${waiting.epoch}. The Worker that is running finishes its turn; the execution ends before the next one starts, and the Task is cancelled.`);
    }
    if (task.state === 'cancelled' && honoured.length) {
      const last = honoured[honoured.length - 1];
      return TS.ui.notice('info', 'Stopped',
        `${last.requested_by} stopped execution e${last.epoch} before ${last.honoured_before}.`);
    }
    return null;
  }

  function actionButtons(task, state, small) {
    // A draft is approved, an approved specification is released: never both.
    const offered = (ACTIONS[state] || []).filter((action) =>
      action === 'approve' ? !task.spec_approved
        : action === 'release' ? !!task.spec_approved : true);
    // Re-plan, beside Requeue, where the Task view offers it: a failed Task a
    // Planner session filed. A card carries no such answer and draws none.
    if (task.replan && task.replan.offered) {
      const at = offered.indexOf('requeue');
      offered.splice(at < 0 ? offered.length : at + 1, 0, 'replan');
    }
    return offered.map((action) => {
      const look = ACTION_LOOK[action];
      const btn = TS.ui.button(look.label, {
        kind: look.kind, small, icon: look.icon,
        onClick: async (e) => {
          e.stopPropagation();
          if (action === 'edit') {
            await TS.taskEditor.open(task.id);
            return;
          }
          await TS.ui.busy(btn, () => TS.app.taskAction(task, action));
        },
      });
      return btn;
    });
  }

  /* ================================================================== the edit dialog */

  /**
   * The human's edit of a parked Task, one dialog for both doors: the Board's
   * drawer and the Planning view's Filed rail. The fields
   * are the Task's own intent, read from `GET /api/tasks/<id>`'s plan — the
   * paths and the profiles each Stage holds, and the rendered body — and
   * saving POSTs them to `/api/tasks/<id>/edit`, where `stages.plan_from_intent`
   * and `stages.validate_plan` re-check them exactly as `create_task` would. A
   * refusal names every problem and changes nothing.
   */
  const taskEditor = {
    async open(taskId, opts = {}) {
      let data;
      try {
        data = await TS.api.task(taskId);
      } catch (err) {
        TS.ui.toast('error', `Task #${taskId} could not be read: ${err.message}`);
        return null;
      }
      const fields = editorFields(data);
      const values = await TS.ui.dialog({
        title: `Edit Task #${taskId}`,
        icon: 'edit',
        body: h('p', { class: 'muted', text: 'It stays parked. A change makes it a draft again: approve it, then release it.' }),
        fields,
        confirm: { label: 'Save' },
      });
      if (!values) return null;
      let result;
      try {
        result = await TS.api.editTask(taskId, editorPayload(values));
      } catch (err) {
        const problems = err.data && err.data.problems;
        TS.ui.toast('error', problems && problems.length
          ? `Nothing changed — ${problems.length} problem${problems.length === 1 ? '' : 's'}: ${problems.join(' ')}`
          : `Nothing changed: ${err.message}`);
        return null;
      }
      TS.ui.toast('success', `Task #${taskId} saved.`);
      TS.bus.dispatchEvent(new CustomEvent('task-changed', { detail: { id: taskId, action: 'edit', result } }));
      if (opts.onSaved) opts.onSaved(result);
      return result;
    },
  };

  /** The dialog's fields, filled from the Task's own plan and body. */
  function editorFields(data) {
    const plan = data.plan || {};
    const body = (data.task && data.task.body) || '';
    const stages = plan.stages || [];
    const stageOf = (type) => stages.find((s) => s.type === type);
    const pathsOf = (type) => workersOf(stageOf(type)).flatMap((w) => w.paths || []).join('\n');
    // A report Stage holding a `reviewer` is the reviewer before the Reporter;
    // the view names the profile, exactly as the route reads it back.
    const hasReviewer = workersOf(stageOf('report'))
      .some((w) => w.profile === 'reviewer');
    return [
      { name: 'title', label: 'Title', required: true, value: data.task.title },
      // What the Task must prove. A change is a feature that may change or
      // remove existing tests; a refactor has no test paths and changes no
      // test file; a protected Task names a protected path.
      { name: 'type', label: 'Type', value: data.task.type || 'feature',
        options: [{ value: 'feature', label: 'feature — tests first, existing tests stay' },
          { value: 'change', label: 'change — replaces a rule, may change or remove existing tests' },
          { value: 'refactor', label: 'refactor — behaviour stays, no test changes' },
          { value: 'protected', label: 'protected — changes a protected path' }] },
      { name: 'goal', label: 'Goal', type: 'textarea', value: goalOf(body) },
      { name: 'acceptance_criteria', label: 'Acceptance criteria, one per line', type: 'textarea', value: criteriaOf(body).join('\n') },
      { name: 'test_paths', label: 'Test paths, one per line', type: 'textarea', mono: true, value: pathsOf('test') },
      { name: 'impl_paths', label: 'Implementation paths, one per line', type: 'textarea', mono: true, value: pathsOf('implementation') },
      { name: 'acceptance', label: 'Acceptance command', type: 'textarea', mono: true, value: plan.acceptance || '' },
      { name: 'review', label: 'Review before the Reporter', value: hasReviewer ? 'yes' : 'no',
        options: [{ value: 'no', label: 'no' }, { value: 'yes', label: 'yes' }] },
      { name: 'priority', label: 'Priority', value: String(data.task.priority === undefined || data.task.priority === null ? 0 : data.task.priority) },
    ];
  }

  function workersOf(stage) {
    return (stage && stage.workers) || [];
  }

  function goalOf(body) {
    const lines = [];
    let section = null;
    for (const line of String(body || '').split('\n')) {
      if (line.trim() === '## Goal') { section = 'goal'; continue; }
      if (line.trim() === '## Acceptance criteria') { section = 'criteria'; continue; }
      if (line.startsWith('## ')) { section = null; continue; }
      if (section === 'goal') lines.push(line);
    }
    return lines.join('\n').trim();
  }

  function criteriaOf(body) {
    const out = [];
    let section = null;
    for (const line of String(body || '').split('\n')) {
      if (line.trim() === '## Acceptance criteria') { section = 'criteria'; continue; }
      if (line.startsWith('## ')) { section = null; continue; }
      if (section === 'criteria' && line.trim().startsWith('- ')) out.push(line.trim().slice(2));
    }
    return out;
  }

  /** The dialog's values as the route's own payload: textareas split on lines. */
  function editorPayload(values) {
    const lines = (text) => String(text || '').split('\n').map((s) => s.trim()).filter(Boolean);
    return {
      title: values.title,
      type: values.type,
      goal: values.goal,
      acceptance_criteria: lines(values.acceptance_criteria),
      test_paths: lines(values.test_paths),
      impl_paths: lines(values.impl_paths),
      acceptance: values.acceptance,
      review: values.review === 'yes',
      priority: values.priority,
    };
  }

  /** The one line that says where an attempt got to. A stage and a worker are
   * nullable foreign keys (migration 0001) and the board route returns them as
   * null, so each goes through noValue, so a card never reads "null · worker
   * null". */
  function attemptLine(a) {
    if (!a) return null;
    const cls = `outcome-${a.outcome}`;
    const iconName = { pass: 'circle-check', fail: 'circle-x', infra_error: 'alert', running: 'zap' }[a.outcome] || 'info';
    return h('div', { class: 'tc-line' },
      icon(iconName),
      h('span', { class: 'grow' },
        noValue('stage', a.stage), ' · worker ', noValue('worker', a.worker),
        ' · attempt ', noValue('attempt', a.attempt_no), ' · ',
        h('span', { class: cls, text: OUTCOME_LABEL[a.outcome] || a.outcome }),
        a.reason && a.outcome !== 'pass' ? h('span', { class: 'tc-reason', text: a.reason }) : null));
  }

  function taskCard(t, state, isNew) {
    const unfinished = (t.blockers || []).filter((b) => b.state !== 'done');
    const card = h('article', {
      class: 'task-card' + (isNew ? ' is-new' : ''),
      tabindex: '0',
      style: { '--c': `var(--st-${state})` },
      'aria-label': `Task ${t.id}: ${t.title}`,
      dataset: { task: String(t.id) },
    },
      h('div', { class: 'tc-top' },
        h('span', { class: 'id', text: `#${t.id}` }),
        TS.ui.prio(t.priority),
        t.kind === 'docs' ? TS.ui.chip('docs', 'chip-accent', { title: 'A docs Task: it rewrites documentation units only' }) : null,
        // A feature is what a Task is unless it says otherwise.
        t.type && t.type !== 'feature' ? TS.ui.chip(t.type, t.type === 'protected' ? 'chip-warn' : '', { title: TYPE_TITLE[t.type] || '' }) : null,
        state === 'parked' && !t.spec_approved ? TS.ui.chip('draft', '', { title: 'Its specification is not approved yet' }) : null,
        h('span', { class: 'tc-time', title: fmt.dateTime(t.updated_at), text: fmt.ago(t.updated_at) })),
      h('div', { class: 'tc-title', text: t.title }),
      (t.waits_on_dead || []).length ? h('div', { class: 'tc-line is-failed', title: 'A cancelled or failed Task never becomes done, so this Task is never workable. Open it to unlink the relation, or cancel it.' }, icon('alert'),
        h('span', {}, 'Waits on ', t.waits_on_dead.map((b, i) => [i ? ', ' : '', `${STATE_LABEL[b.state] || b.state} `, TS.ui.taskLink(b.id), ` ${b.title}`]), ' — never workable as it stands')) : null,
      unfinished.length ? h('div', { class: 'tc-line is-blocked' }, icon('ban'),
        h('span', {}, 'Blocked by ', unfinished.map((b, i) => [i ? ', ' : '', TS.ui.taskLink(b.id), ` ${b.title} (${STATE_LABEL[b.state] || b.state})`]))) : null,
      t.conflicts ? h('div', { class: 'tc-line is-blocked', title: 'Another open Task changes a file this one changes, and nothing orders them: the second pull request to merge will conflict. Open the Task for which.' },
        icon('alert'), h('span', { text: `Would collide with ${fmt.plural(t.conflicts, 'open Task')}` })) : null,
      state === 'queued' && t.workable ? h('div', { class: 'tc-line' }, icon('check'), h('span', { class: 'outcome-pass', text: 'Workable — next when a slot frees' })) : null,
      attemptLine(t.latest_attempt),
      state === 'failed' && t.failure_reason ? h('div', { class: 'tc-line is-failed' }, icon('alert'), h('span', { text: t.failure_reason })) : null,
      h('div', { class: 'tc-foot' },
        TS.ui.prLink(t.pr_number, t.pr_url),
        h('span', { class: 'grow' }),
        actionButtons(t, state, true)));
    const open = () => TS.taskView.open(t.id, { card: t, state });
    card.addEventListener('click', (e) => {
      if (e.target.closest('a, button')) return;
      open();
    });
    card.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && e.target === card) open();
    });
    return card;
  }

  /* ================================================================== the Task view */

  const taskView = {
    id: null,
    layer: null,
    fromRoute: false,

    open(id, opts = {}) {
      if (!id) return;
      this.id = id;
      this.fromRoute = !!opts.fromRoute;
      this.hint = opts.card ? { card: opts.card, state: opts.state } : this.hintFromBoard(id);
      if (!this.layer) this.mount();
      this.renderLoading();
      this.load();
    },

    hintFromBoard(id) {
      const groups = (board.data && board.data.groups) || {};
      for (const state of STATES) {
        const t = (groups[state] || []).find((x) => x.id === id);
        if (t) return { card: t, state };
      }
      return null;
    },

    mount() {
      this.backdrop = h('div', { class: 'drawer-backdrop', on: { click: () => this.close() } });
      this.drawer = h('aside', { class: 'drawer', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Task' });
      this.layer = h('div', {}, this.backdrop, this.drawer);
      document.body.appendChild(this.layer);
      this.onKey = (e) => {
        if (e.key === 'Escape' && !document.getElementById('dialog').open) this.close();
      };
      document.addEventListener('keydown', this.onKey);
      this.onChanged = (e) => {
        if (e.detail && e.detail.id === this.id) this.load();
      };
      TS.bus.addEventListener('task-changed', this.onChanged);
    },

    close() {
      if (!this.layer) return;
      document.removeEventListener('keydown', this.onKey);
      TS.bus.removeEventListener('task-changed', this.onChanged);
      this.layer.remove();
      this.layer = null;
      this.id = null;
      if (/^#\/board\/task\//.test(location.hash)) history.replaceState(null, '', '#/board');
    },

    renderLoading() {
      const t = this.hint && this.hint.card;
      replace(this.drawer,
        this.head(t ? Object.assign({ state: this.hint.state }, t) : { id: this.id, title: 'Loading…' }),
        h('div', { class: 'drawer-body' }, TS.ui.skeletons('row', 6)));
    },

    async load() {
      const id = this.id;
      try {
        const data = await TS.api.task(id);
        if (this.id !== id) return;
        this.render(data);
      } catch (err) {
        if (this.id !== id) return;
        this.renderFallback(err);
      }
    },

    head(task) {
      return h('div', { class: 'drawer-head' },
        h('div', { class: 'drawer-head-top' },
          h('span', { class: 'id', text: `#${task.id}` }),
          task.state ? TS.ui.stateBadge(task.state) : null,
          task.kind === 'docs' ? TS.ui.chip('docs Task', 'chip-accent') : null,
          task.priority !== undefined ? TS.ui.prio(task.priority) : null,
          h('span', { class: 'grow' }),
          h('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Close', on: { click: () => this.close() } }, icon('x'))),
        h('h2', { class: 'drawer-title', text: task.title || '' }),
        h('div', { class: 'tv-meta' },
          task.project ? h('span', { class: 'row' }, icon('folder', 'icon-s'), task.project) : null,
          task.created_by ? h('span', { text: `by ${task.created_by}` }) : null,
          task.created_at ? h('span', { title: fmt.dateTime(task.created_at), text: `created ${fmt.ago(task.created_at)}` }) : null,
          task.released_at ? h('span', { title: fmt.dateTime(task.released_at), text: `released ${fmt.ago(task.released_at)}` }) : null,
          task.branch ? TS.ui.chip(task.branch, 'mono') : null,
          TS.ui.prLink(task.pr_number, task.pr_url)));
    },

    foot(task) {
      const epochs = (this.executions || []).map((e) => e.epoch);
      const latest = epochs.length ? Math.max(...epochs) : null;
      return h('div', { class: 'drawer-foot' },
        actionButtons(task, task.state, false),
        h('span', { class: 'grow' }),
        latest !== null ? h('a', { class: 'btn btn-ghost', href: `#/debug/${task.id}/${latest}`, on: { click: () => this.close() } }, icon('debug'), 'Debug') : null,
        TS.ui.button('Suggest a skill', { kind: 'ghost', icon: 'bulb', onClick: () => suggestSkill({ task: task.id }, `Task #${task.id} — ${task.title}`) }));
    },

    render(data) {
      const task = data.task;
      this.executions = data.executions || [];
      const body = h('div', { class: 'drawer-body' });
      const spec = data.spec || {};
      task.spec_approved = !!spec.approved;
      task.replan = data.replan || null;

      if (task.state === 'failed' && task.failure_reason) {
        body.appendChild(TS.ui.notice('danger', 'Failed', task.failure_reason));
      }
      // The hint the Task's last failure carried: the Scheduler's own words,
      // a possibility and never a finding, with the execution it came from.
      const hint = task.specification_hint;
      if (hint && hint.text) {
        body.appendChild(TS.ui.notice('warning',
          `Possible Specification problem — a hint from execution ${hint.epoch}, not a finding`,
          hint.text));
      }
      const stopNote = stopNotice(task, data.stop || {});
      if (stopNote) body.appendChild(stopNote);
      // The project's starter pull request, while its files are not on the
      // default branch: this Task runs without the model and the documentation.
      const starter = data.starter;
      if (starter) {
        const note = TS.ui.notice(starter.state === 'closed' ? 'warning' : 'info', starter.title, starter.text);
        note.id = 'task-starter';
        if (starter.pr_url) {
          note.appendChild(h('div', { class: 'row-wrap' }, TS.ui.prLink(starter.pr_number, starter.pr_url)));
        }
        body.appendChild(note);
      }

      const blockers = task.blockers || [];
      const blocking = task.blocking || [];
      const dead = ['parked', 'queued'].includes(task.state)
        ? blockers.filter((b) => DEAD_BLOCKER_STATES.includes(b.state)) : [];
      if (dead.length) {
        body.appendChild(TS.ui.notice('danger', 'Waits on a Task that will not be done',
          `${dead.map((b) => `#${b.id} is ${STATE_LABEL[b.state] || b.state}`).join(', ')}: this Task is never workable as it stands. Unlink the relation below if it can run without it, or cancel it.`));
      }
      // A Replacement: what its release ends, and the Tasks that replace this
      // one. The Planner names it; the owner's release carries it out.
      const replaces = task.replaces;
      const replacedBy = task.replaced_by || [];
      if (replaces || replacedBy.length) {
        const line = (label, t) => h('div', { class: 'row-wrap' },
          h('span', { class: 'muted', text: label }), TS.ui.taskLink(t.id),
          h('span', { text: t.title }), TS.ui.stateBadge(t.state, true));
        body.appendChild(section('Replacement', h('div', { class: 'stack-s' },
          replaces ? line('Replaces', replaces) : null,
          replaces && task.state === 'parked' ? h('p', { class: 'muted', text: `Its release ends #${replaces.id} — cancelled, or stopped while it runs — and the Tasks waiting on #${replaces.id} wait on this one instead. A Task with a pull request refuses the release.` }) : null,
          ...replacedBy.map((t) => line('Replaced by', t)))));
      }
      if (blockers.length || blocking.length) {
        // Every relation can be unlinked here: "Blocked by" unlinks this Task
        // from its blocker, "Blocks" unlinks the other Task from this one.
        body.appendChild(section('Blocking relations', h('div', { class: 'stack-s' },
          blockers.length ? relationList('Blocked by', blockers, (b) => ({ blocked: task.id, blocker: b.id })) : null,
          blocking.length ? relationList('Blocks', blocking, (b) => ({ blocked: b.id, blocker: task.id })) : null)));
      }

      // Open Tasks that change a file this one changes too. Their pull requests
      // cannot both merge cleanly, so the human reads it here, before the merge.
      // A Task's title is text a Planner wrote: drawn as text, like every value.
      const conflicts = task.conflicts || [];
      if (conflicts.length) {
        body.appendChild(TS.ui.notice('warning', 'Changes the same files as another open Task',
          'Merge one, then requeue the other so it starts from the merged result — or block one on the other.'));
        body.appendChild(section('Conflicts', h('div', { class: 'stack-s' },
          conflicts.map((c) => h('div', { class: 'row-wrap' },
            TS.ui.taskLink(c.task), h('span', { text: c.title }), TS.ui.stateBadge(c.state, true),
            h('span', { class: 'muted', text: c.path === c.their_path ? c.path : `${c.path} ↔ ${c.their_path}` }))))));
      }

      if (task.body) {
        body.appendChild(section('Description', h('pre', { class: 'code', text: task.body })));
      }

      body.appendChild(section('Specification', specView(spec, task)));
      body.appendChild(section('Skills', skillsView(task)));
      body.appendChild(section('Plan', planView(data.plan || {}, task)));
      body.appendChild(section('Executions', executionsView(this.executions, task)));
      // What each execution left to be checked: its package's root is the one
      // its pull request names, and the archive is what `verify` is run on.
      body.appendChild(section('Evidence', evidenceView(data.evidence || [], task)));
      const proofs = (data.proofs || []).filter((p) => p.state !== 'done');
      if (proofs.length) {
        body.appendChild(TS.ui.notice('info', 'In the merge queue',
          'The builder is proving this branch on the default branch as it is now. Nothing is merged.'));
      }
      // What agents said about this Task through the message gate, and
      // the human's own note for the next execution's Workers.
      const messages = h('div', { class: 'stack-s', id: 'task-messages' }, TS.ui.skeletons('row', 1));
      body.appendChild(section('Messages', messages));
      this.loadMessages(task.id, messages);

      replace(this.drawer, this.head(task), body, this.foot(task));
    },

    /**
     * The Task's Agent Messages: a Worker's note to the Workers after it,
     * a Worker's request for attention, and the human's own notes. A Worker's
     * text is a model's and is drawn through TS.ui.untrusted, as text.
     */
    async loadMessages(id, host) {
      let rows = [];
      try {
        rows = (await TS.api.taskMessages(id)).messages || [];
      } catch (err) {
        replace(host, h('span', { class: 'muted', text: err.noRoute
          ? `Messages are not available in this build.` : `Messages are unavailable: ${err.message}` }));
        return;
      }
      if (String(this.id) !== String(id)) return;   // another Task was opened meanwhile
      const note = h('textarea', { class: 'textarea', id: 'task-note', rows: '2',
        'aria-label': 'A note for the next execution',
        placeholder: 'A note for the Workers of the next execution — what to do differently.' });
      const send = TS.ui.button('Leave note', { small: true, icon: 'send', onClick: async () => {
        const text = note.value.trim();
        if (!text) { TS.ui.toast('error', 'A note has text.'); return; }
        try {
          const done = await TS.ui.busy(send, () => TS.api.taskNote(id, text));
          TS.ui.toast('success', done.applies || 'Kept.');
          this.loadMessages(id, host);
        } catch (err) {
          TS.ui.toast('error', err.noRoute ? `Notes are not available in this build.` : err.message);
        }
      } });
      replace(host,
        rows.length ? rows.map((m) => h('div', { class: 'message-row stack-s', dataset: { message: String(m.id) } },
          h('div', { class: 'row-wrap' },
            TS.ui.chip(m.kind === 'attention_request' ? 'attention' : m.kind, m.kind === 'attention_request' ? 'chip-accent' : ''),
            h('span', { text: `from ${m.sender}` }),
            h('span', { class: 'grow' }),
            m.kind === 'note' ? TS.ui.badge(m.delivered ? 'passed on to the next Workers' : 'refused by the message gate',
              m.delivered ? 'success' : 'warning') : null,
            h('span', { class: 'muted', text: TS.ui.fmt.ago(m.created_at) })),
          m.untrusted ? TS.ui.untrusted(m.text, 'A Worker’s words — untrusted model text')
            : h('pre', { class: 'code', text: m.text }),
          m.gate && !m.delivered && m.kind === 'note' ? h('span', { class: 'field-hint', text: m.gate }) : null))
          : h('span', { class: 'muted', text: 'Nothing was said about this Task yet.' }),
        h('div', { class: 'stack-s' }, note, h('div', { class: 'row-wrap' },
          h('span', { class: 'field-hint', text: 'Kept with the Task; the next execution’s Workers read it first. Requeue the Task for it to run.' }),
          h('span', { class: 'grow' }), send)));
    },

    /** The Task route is not built yet: show what the Board knows, and say what is missing. */
    renderFallback(err) {
      const hint = this.hint;
      if (!hint) {
        replace(this.drawer, this.head({ id: this.id, title: `Task #${this.id}` }),
          h('div', { class: 'drawer-body' }, TS.ui.errorState(err, 'The Task view', () => this.load())));
        return;
      }
      const t = Object.assign({ state: hint.state }, hint.card);
      const body = h('div', { class: 'drawer-body' },
        err.noRoute
          ? TS.ui.notice('neutral', 'The full Task view is not available in this build', 'Its plan, every execution and every attempt come from GET /api/tasks/<id>. This shows what the Board knows.')
          : TS.ui.errorState(err, 'The Task view', () => this.load()),
        t.state === 'failed' && t.failure_reason ? TS.ui.notice('danger', 'Failed', t.failure_reason) : null,
        t.latest_attempt ? section('Latest attempt', h('div', { class: 'execution' }, attemptRow(t.latest_attempt, t))) : null);
      this.executions = [];
      replace(this.drawer, this.head(t), body, this.foot(t));
    },
  };

  function section(title, content) {
    return h('div', { class: 'drawer-section' }, h('h3', { class: 'section-title', text: title }), content);
  }

  /** The states a blocker never leaves for done by itself (agentctl/status.py). */
  const DEAD_BLOCKER_STATES = ['cancelled', 'failed'];

  /**
   * One side of a Task's Blocking Relations, each with its Unlink control.
   * `pair(b)` names the relation as the route takes it: the blocked Task and
   * the blocker it should no longer wait on.
   */
  function relationList(label, items, pair) {
    return h('div', { class: 'row-wrap' },
      h('span', { class: 'muted', text: `${label}:` }),
      items.map((b) => {
        const rel = pair(b);
        const btn = TS.ui.button('Unlink', {
          kind: 'ghost', small: true, icon: 'x',
          title: `Task #${rel.blocked} no longer waits on Task #${rel.blocker}`,
          onClick: async (e) => {
            e.stopPropagation();
            await TS.ui.busy(btn, () => unlinkRelation(rel));
          },
        });
        btn.setAttribute('aria-label', `Unlink: #${rel.blocked} waits on #${rel.blocker}`);
        return h('span', { class: 'row' }, TS.ui.taskLink(b.id), h('span', { text: b.title }), TS.ui.stateBadge(b.state, true), btn);
      }));
  }

  /** Unlink one relation, say what came of it, and tell the views. */
  async function unlinkRelation(rel) {
    let result;
    try {
      result = await TS.api.unlinkBlocking(rel.blocked, rel.blocker);
    } catch (err) {
      result = err.data && typeof err.data === 'object' && 'ok' in err.data ? err.data
        : { ok: false, error: err.noRoute ? 'Unlinking is not available in this build.' : err.message };
    }
    if (result && result.ok) {
      TS.ui.toast('success', `Task #${rel.blocked} no longer waits on Task #${rel.blocker}${result.workable ? ' — it is workable now' : ''}.`);
    } else {
      TS.ui.toast('error', (result && result.error) || 'Unlink failed.');
    }
    // Both ends changed: the drawer reloads whichever of the two it shows.
    for (const id of [rel.blocked, rel.blocker]) {
      TS.bus.dispatchEvent(new CustomEvent('task-changed', { detail: { id, action: 'unlink', result } }));
    }
    return result;
  }

  /**
   * The approved skills the Planner named for this Task, in the order it
   * gave them. An unnamed Task is not empty guidance — it takes every active
   * skill for its project and Stage types, and the view says so
   * rather than drawing nothing.
   */
  function skillsView(task) {
    const names = task.skills || [];
    if (!names.length) {
      return h('span', { class: 'muted', text: 'No skills named: this Task takes every active skill for its Stage.' });
    }
    return h('div', { class: 'row-wrap' }, names.map((name) => TS.ui.chip(name, 'mono')));
  }

  function planView(plan, task) {
    const stages = plan.stages || [];
    const wrap = h('div', { class: 'stack' });
    if (task.kind !== 'docs' && plan.acceptance !== undefined) {
      wrap.appendChild(h('div', { class: 'stack-s' },
        h('div', { class: 'field-label', text: 'Acceptance Command' }),
        plan.acceptance ? h('pre', { class: 'code', text: plan.acceptance }) : h('span', { class: 'muted', text: '—' })));
    }
    if (!stages.length) {
      wrap.appendChild(h('span', { class: 'muted', text: 'No Stages recorded.' }));
      return wrap;
    }
    const list = h('div', { class: 'stage-list' });
    for (const s of stages) {
      list.appendChild(h('div', { class: 'stage' },
        h('span', { class: 'stage-num', text: String(s.ordinal) }),
        h('div', { class: 'stage-body' },
          h('span', { class: 'stage-type', text: s.type }),
          (s.workers || []).map((w) => h('div', { class: 'worker-line' },
            h('span', { text: `Worker ${w.ordinal}` }),
            TS.ui.chip(w.profile, 'chip-accent'),
            (w.paths || []).length ? (w.paths || []).map((p) => TS.ui.chip(p, 'mono')) : h('span', { class: 'muted', text: 'no paths' }))))));
    }
    wrap.appendChild(list);
    return wrap;
  }

  /**
   * Where the Task's specification stands: a draft or the version in force,
   * its hash, every approval so far and the Planner's open questions. All of
   * it is the queue's record; a question is text the Planner wrote.
   */
  function specView(spec, task) {
    if (!spec || !spec.sha256) return h('span', { class: 'muted', text: 'No specification on record.' });
    const versions = spec.versions || [];
    const open = spec.open_questions || [];
    const stand = spec.approved
      ? TS.ui.chip(`approved — version ${spec.version}`, 'chip-accent')
      : TS.ui.chip(task.state === 'parked'
        ? (versions.length ? 'draft — changed since the last approval' : 'draft — not approved')
        : (spec.version ? `version ${spec.version}` : 'never approved'));
    return h('div', { class: 'stack-s' },
      h('div', { class: 'row-wrap' },
        TS.ui.chip(task.type || 'feature', '', { title: TYPE_TITLE[task.type] || '' }), stand,
        h('span', { class: 'mono muted', title: spec.sha256, text: `sha256 ${spec.sha256.slice(0, 12)}…` })),
      open.length ? TS.ui.notice('warning', 'Open questions of the Planner',
        h('ul', {}, open.map((q) => h('li', { text: q })))) : null,
      (spec.protected_named || []).length ? h('div', { class: 'row-wrap' },
        h('span', { class: 'muted', text: 'Protected paths it names:' }),
        h('span', { class: 'mono', text: spec.protected_named.join(', ') })) : null,
      versions.length ? h('div', { class: 'stack-s' }, versions.map((v) => h('div', { class: 'row-wrap' },
        h('span', { text: `v${v.version}` }),
        h('span', { class: 'mono muted', title: v.sha256, text: v.sha256.slice(0, 12) }),
        h('span', { class: 'muted', title: fmt.dateTime(v.approved_at), text: `approved by ${v.approved_by} ${fmt.ago(v.approved_at)}` }),
        (v.protected_paths || []).length ? TS.ui.chip(`allows ${v.protected_paths.join(', ')}`) : null))) : null);
  }

  function evidenceView(packages, task) {
    if (!packages.length) {
      return h('span', { class: 'muted', text: 'No evidence package yet.' });
    }
    const wrap = h('div', { class: 'stack-s' });
    for (const p of packages.slice().sort((a, b) => b.epoch - a.epoch)) {
      const name = p.proof ? `e${p.epoch} · proof ${p.proof}` : `e${p.epoch}`;
      if (!p.sealed) {
        wrap.appendChild(h('div', { class: 'row-wrap' },
          h('b', { text: name }),
          h('span', { class: 'muted', text: 'not sealed — the execution is still running, or the builder stopped under it' })));
        continue;
      }
      const tone = p.outcome === 'green' ? 'success' : p.outcome === 'refused' ? 'danger' : 'warning';
      wrap.appendChild(h('div', { class: 'row-wrap' },
        h('b', { text: name }),
        TS.ui.badge(p.outcome || 'unknown', tone),
        // The execution ran against one version of the specification: this one.
        p.spec_version ? TS.ui.chip(`spec v${p.spec_version}`, '', { title: 'The approved version of the specification this execution ran against' }) : null,
        // A proof is for one commit of the default branch: this one.
        p.base ? h('span', { class: 'mono muted', title: p.base, text: `on ${String(p.base).slice(0, 12)}` }) : null,
        h('span', { class: 'mono', title: p.root, text: `root ${String(p.root).slice(0, 16)}…` }),
        h('span', { class: 'muted', text: `${fmt.plural(p.entries, 'entry', 'entries')} · ${p.signed ? 'signed' : 'unsigned'}${p.lost ? ` · ${p.lost} lost` : ''}` }),
        h('span', { class: 'grow' }),
        TS.ui.button('Copy root', { small: true, icon: 'copy', onClick: () => TS.ui.copyText(p.root) }),
        h('a', { class: 'btn btn-ghost btn-sm', href: TS.api.evidenceArchive(task.id, p.epoch, p.proof), download: '' }, icon('file'), 'Package')));
    }
    wrap.appendChild(h('div', { class: 'muted', text: 'Check a package with scripts/verify.sh <package> --repo <repository> --root <root>. The panel verifies nothing itself.' }));
    return wrap;
  }

  function executionsView(executions, task) {
    if (!executions.length) {
      return h('span', { class: 'muted', text: task.state === 'parked' || task.state === 'queued' ? 'Not run yet.' : 'No executions recorded.' });
    }
    const wrap = h('div', { class: 'stack' });
    for (const ex of executions.slice().sort((a, b) => b.epoch - a.epoch)) {
      const box = h('div', { class: 'execution' },
        h('div', { class: 'execution-head' },
          h('b', { text: `Execution e${ex.epoch}` }),
          h('span', { class: 'muted', text: ex.started_at ? `started ${fmt.ago(ex.started_at)}` : '' }),
          h('span', { class: 'grow' }),
          h('span', { class: 'muted', text: fmt.plural((ex.attempts || []).length, 'attempt') }),
          h('a', { class: 'btn btn-ghost btn-sm', href: `#/debug/${task.id}/${ex.epoch}`, on: { click: () => taskView.close() } }, icon('debug'), 'Events')));
      for (const tr of ex.transitions || []) {
        box.appendChild(h('div', { class: 'transition-line' },
          icon('arrow-right', 'icon-s'),
          h('span', { class: 'mono', text: fmt.dateTime(tr.ts) }),
          TS.ui.stateBadge(tr.from, true), icon('chevron-right', 'icon-s'), TS.ui.stateBadge(tr.to, true),
          tr.actor ? h('span', { text: `by ${tr.actor}` }) : null));
      }
      for (const a of ex.attempts || []) box.appendChild(attemptRow(a, task));
      wrap.appendChild(box);
    }
    return wrap;
  }

  function attemptRow(a, task) {
    const tone = { pass: 'success', fail: 'danger', infra_error: 'warning', running: 'accent' }[a.outcome] || 'neutral';
    const stats = [];
    if (a.tests_total !== null && a.tests_total !== undefined) {
      const failing = (a.tests_failed || 0) + (a.tests_errors || 0);
      stats.push(a.stage === 'test'
        ? `red run: ${failing} of ${a.tests_total} tests failing`
        : failing ? `${failing} of ${a.tests_total} tests failing` : `all ${a.tests_total} tests passing`);
    }
    if (a.tokens_in !== undefined && a.tokens_in !== null) stats.push(`${fmt.compact(a.tokens_in)} in · ${fmt.compact(a.tokens_out)} out tokens`);
    if (a.duration_ms) stats.push(fmt.duration(a.duration_ms / 1000));
    else if (a.outcome === 'running' && a.started_at) stats.push(`running ${fmt.since(a.started_at)}`);
    if (a.model_id) stats.push(a.model_id);
    const row = h('div', { class: 'attempt' },
      h('div', { class: 'attempt-top' },
        TS.ui.badge(OUTCOME_LABEL[a.outcome] || a.outcome, tone, a.outcome === 'running' ? 'pulse' : ''),
        // The holdout Worker's attempt runs outside the Task's plan and says
        // so; any other attempt with no Stage is one that failed before it had
        // one, and reads "no stage".
        a.holdout
          ? h('b', { text: 'holdout suite — outside the plan, advisory' })
          : h('b', {}, noValue('stage', a.stage), ' · worker ', noValue('worker', a.worker),
              ' · attempt ', noValue('attempt', a.attempt_no)),
        h('span', { class: 'grow' }),
        a.id ? TS.ui.button('Suggest a skill', {
          kind: 'ghost', small: true, icon: 'bulb',
          onClick: () => suggestSkill({ attempt: a.id }, ['Attempt ', a.id, ' — ',
            noValue('stage', a.stage), ' · worker ', noValue('worker', a.worker),
            ' · attempt ', noValue('attempt', a.attempt_no), ' of Task #', task.id]),
        }) : null),
      stats.length ? h('div', { class: 'attempt-stats' }, stats.map((s) => h('span', { text: s }))) : null,
      a.reason && a.outcome !== 'pass' ? h('div', { class: 'tc-reason', text: a.reason }) : null,
      (a.skills || []).length ? h('div', { class: 'attempt-stats row-wrap' },
        h('span', { text: 'Skills carried:' }),
        a.skills.map((s) => TS.ui.chip(`${s.skill} v${s.version}`, 'chip-accent'))) : null,
      // The scan's flags for this attempt's Failure Report, in one line
      // beside that report. They are a report to the human and decide nothing:
      // the attempt's own outcome and reason are above.
      (a.flags || []).length ? h('div', { class: 'attempt-stats' },
        h('span', { text: 'Failure Report flags:' }),
        a.flags.map((name) => TS.ui.chip(name, 'chip-warn'))) : null,
      a.failure_report ? h('details', {},
        h('summary', { text: 'Failure Report' }),
        TS.ui.untrusted(a.failure_report)) : null,
      a.id && ['fail', 'infra_error'].includes(a.outcome) ? whyFailed(task, a) : null);
    return row;
  }

  /** "Why it failed" for one attempt: the gate, the endpoint's own words, the
   *  Worker's last tool calls, the end of the output and the tokens it had
   *  spent — one answer from GET /api/debug/why/<task>, read when opened. The
   *  endpoint's body and the output are text nobody here wrote, so the whole
   *  answer is drawn as untrusted text. */
  function whyFailed(task, a) {
    const body = h('div', {});
    const box = h('details', {}, h('summary', { text: 'Why it failed' }), body);
    let asked = false;
    box.addEventListener('toggle', async () => {
      if (!box.open || asked) return;
      asked = true;
      replace(body, h('div', {}, TS.ui.skeletons('row', 3)));
      try {
        replace(body, TS.ui.untrusted(whyText(await TS.api.debugWhy(task.id, a.id))));
      } catch (err) {
        asked = false;
        replace(body, TS.ui.errorState(err, 'This summary', () => { box.open = false; box.open = true; }));
      }
    });
    return box;
  }

  function whyText(why) {
    if (!why.attempt) return 'This attempt did not fail.';
    const t = why.tokens || {};
    const lines = [`gate: ${why.gate || '—'}`, `detail: ${why.detail || '—'}`,
      `spent: ${t.tokens_in} in · ${t.tokens_out} out tokens, ${t.turns} turns`
        + ` (${t.requests_answered} requests answered)`];
    if (why.endpoint) {
      const shape = why.endpoint.shape || {};
      lines.push(`endpoint status: ${why.endpoint.status}`, `endpoint body: ${why.endpoint.body || '(empty)'}`);
      if (shape.roles) lines.push(`request: ${shape.roles.length} messages (${shape.roles.join(' ')}), ${shape.chars} chars`);
    }
    for (const g of why.gates || []) lines.push(`refused gate: ${g.gate} — ${g.detail || ''}`);
    if ((why.last_actions || []).length) {
      lines.push('', 'last tool calls:');
      for (const x of why.last_actions) {
        lines.push(`  turn ${x.turn}: ${x.tool} ${x.target || ''}`
          + (x.refused ? ' (refused)' : x.result_bytes !== null ? ` → ${x.result_bytes} bytes` : ''));
      }
    }
    if (why.last_result_tail) lines.push('', 'end of the last result:', why.last_result_tail);
    if (why.output_tail) lines.push('', 'end of the recorded output:', why.output_tail);
    return lines.join('\n');
  }

  /* ================================================================== suggest a skill */

  /** ``context`` is text or nodes: an attempt's line holds placeholders, which
   * are elements, and a string built around them would read "null" again. */
  async function suggestSkill(target, context) {
    const values = await TS.ui.dialog({
      title: 'Suggest a skill',
      icon: 'bulb',
      body: h('div', { class: 'stack-s' },
        h('p', {}, 'From ', h('b', {}, context), '.'),
        h('p', { text: 'A suggestion carries evidence, never skill text. Ask the Planner to draft a skill from it in the Planning tab; you decide on the draft in Skills.' })),
      fields: [{
        name: 'note',
        label: 'What should the next Worker know?',
        type: 'textarea',
        placeholder: 'In your own words — for example: import the package, not the module path.',
        hint: 'Stored as your note with the suggestion.',
      }],
      confirm: { label: 'Raise suggestion' },
    });
    if (!values) return;
    try {
      const res = await TS.api.suggest(target, values.note);
      TS.ui.toast('success', `Suggestion${res && res.suggestion ? ' #' + res.suggestion : ''} raised.`, {
        link: { href: '#/skills/suggestions', text: 'Open Skills' },
      });
    } catch (err) {
      TS.ui.toast('error', err.noRoute ? `Suggestions are not available in this build.` : err.message);
    }
  }

  TS.taskView = taskView;
  TS.taskEditor = taskEditor;
  TS.suggestSkill = suggestSkill;
  TS.app.registerView(board);
})();
