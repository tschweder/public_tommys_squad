/* view-deploy.js — deploy a commit to a target, and watch it happen.
 *
 * A deploy moves `dev`, `test` or `live` to another commit: it asks the CI,
 * runs the tiers in a throwaway, drains the builder, backs the queue up, checks
 * the commit out, brings the stack up, and rolls back when a step fails
 * (scripts/deploy.py). It restarts the panel too — so **the panel asks and
 * shows; it never deploys.** The button files a request; the runner on the host
 * takes it and writes the record this view reads. While the panel restarts the
 * poll fails for a moment and then reads the same record again.
 *
 * The protected target takes no option and wants its name typed. A cancel is
 * offered until the checkout step begins; after that a deploy finishes or rolls
 * back.
 *
 * Reads: GET /api/deploy, GET /api/deploy/jobs/<id>.
 * Writes: POST /api/deploy, POST /api/deploy/refresh, POST /api/deploy/jobs/<id>/cancel.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt } = TS.ui;

  const POLL_MS = 2500;

  const JOB_TONES = {
    queued: 'info', running: 'info', succeeded: 'success', failed: 'danger',
    cancelled: 'warning', rolled_back: 'warning', rollback_failed: 'danger',
  };
  const JOB_LABELS = {
    queued: 'Queued', running: 'Running', succeeded: 'Succeeded', failed: 'Failed',
    cancelled: 'Cancelled', rolled_back: 'Rolled back', rollback_failed: 'Rollback failed',
  };
  const STEP_TONES = {
    pending: 'neutral', running: 'info', done: 'success', skipped: 'neutral',
    failed: 'danger', cancelled: 'warning',
  };
  const OPTION_LABELS = {
    ci: ['skip_ci', 'Skip the CI check'],
    e2e: ['skip_e2e', 'Skip the stack and e2e tiers'],
  };

  const short = (commit) => (commit ? String(commit).slice(0, 12) : '');

  const deploy = {
    name: 'deploy',
    title: 'Deploy',
    subtitle: 'Move a target to a branch or commit. The runner on the host does it; this view asks and watches.',
    group: 'settings',
    icon: 'zap',
    order: 4,

    init(section) {
      this.formBox = h('div', {});
      this.jobBox = h('div', {});
      this.historyBox = h('div', {});
      append(section, [h('div', { class: 'stack-l' }, this.formBox, this.jobBox, this.historyBox)]);
      // What the person chose, kept across polls: the form is only rebuilt
      // when the targets or the refs change.
      this.choice = { target: null, ref: '', custom: '', options: {}, confirm: '' };
      this.watching = null;
      this.pinned = false;
      this.formKey = null;
      this.unreachable = false;
    },

    show() {
      this.refresh();
      this.stop = TS.app.every(POLL_MS, () => this.refresh());
    },

    hide() {
      if (this.stop) this.stop();
      this.stop = null;
    },

    async refresh() {
      let state;
      try {
        state = await TS.api.deploy();
        this.unreachable = false;
      } catch (err) {
        if (!this.state) {
          replace(this.formBox, TS.ui.errorState(err, 'the deploy state', () => this.refresh()));
          return;
        }
        // The panel itself restarts in a deploy's `up` step: keep what is
        // shown and say so, rather than replacing it with an error.
        this.unreachable = true;
        renderJob(this);
        return;
      }
      this.state = state;
      const busy = state.running || (state.waiting || []).find((w) => w.kind === 'deploy');
      if (busy) {
        this.watching = busy.id;
        this.pinned = false;
      } else if (!this.pinned && state.history.length) {
        this.watching = state.history[0].id;
      }
      renderForm(this);
      renderHistory(this);
      if (this.watching) {
        try {
          this.detail = await TS.api.deployJob(this.watching);
        } catch (err) {
          if (!err.noRoute && err.status !== 404) this.unreachable = true;
        }
      } else {
        this.detail = null;
      }
      renderJob(this);
    },
  };

  TS.app.registerView(deploy);

  /* ------------------------------------------------------------------ the form */

  function renderForm(view) {
    const state = view.state;
    const busy = !!(state.running || (state.waiting || []).some((w) => w.kind === 'deploy'));
    const refreshing = (state.waiting || []).some((w) => w.kind === 'refresh');
    const key = JSON.stringify([state.configured, state.targets, state.refs && state.refs.refreshed_at, busy, refreshing]);
    if (key === view.formKey) return;
    view.formKey = key;

    if (!state.configured) {
      replace(view.formBox, TS.ui.empty({
        icon: 'zap',
        title: refreshing ? 'Waiting for the deploy runner' : 'No deploy runner has answered yet',
        text: 'The runner is set up once on the host — a targets file and a systemd unit, see docs/DEPLOY.md. ' +
              'Then ask it for the targets and refs.',
        action: TS.ui.button(refreshing ? 'Asked — waiting' : 'Ask the runner', {
          kind: 'primary', icon: 'refresh', disabled: refreshing,
          onClick: () => askRefresh(view),
        }),
      }));
      return;
    }

    const choice = view.choice;
    const names = state.targets.map((t) => t.name);
    if (!names.includes(choice.target)) choice.target = names[0] || null;
    const target = state.targets.find((t) => t.name === choice.target);
    const refs = state.refs || { branches: [], commits: [], default: '' };
    if (!choice.ref) choice.ref = refs.default || (refs.branches[0] && refs.branches[0].name) || '';

    const targetSeg = TS.ui.segmented(
      state.targets.map((t) => ({
        value: t.name, label: t.name, icon: t.protected ? 'lock' : null,
        title: t.project + (t.protected ? ' — protected' : ''),
      })),
      choice.target,
      (value) => { choice.target = value; choice.options = {}; choice.confirm = ''; view.formKey = null; renderForm(view); },
      { label: 'Target' });

    const select = h('select', { class: 'select mono', 'aria-label': 'Branch or commit',
      on: { change: (ev) => { choice.ref = ev.target.value; } } });
    const option = (value, label) => h('option', { value, selected: value === choice.ref, text: label });
    if (refs.branches.length) {
      select.appendChild(h('optgroup', { label: 'Branches' },
        ...refs.branches.map((b) => option(b.name, `${b.name} — ${short(b.commit)} ${b.subject || ''}`))));
    }
    if (refs.commits.length) {
      select.appendChild(h('optgroup', { label: `Recent commits on ${refs.default}` },
        ...refs.commits.map((c) => option(c.commit, `${short(c.commit)} ${c.subject || ''}`))));
    }
    const custom = h('input', { class: 'input mono', type: 'text', value: choice.custom,
      placeholder: 'or type a branch, tag or commit', 'aria-label': 'Another ref',
      on: { input: (ev) => { choice.custom = ev.target.value.trim(); } } });

    const options = (target && target.may_skip || []).filter((step) => OPTION_LABELS[step]).map((step) => {
      const [name, label] = OPTION_LABELS[step];
      const box = h('input', { type: 'checkbox', checked: !!choice.options[name],
        on: { change: (ev) => { choice.options[name] = ev.target.checked; } } });
      return h('label', { class: 'row' }, box, label);
    });

    const button = TS.ui.button(busy ? 'A deploy is running' : `Deploy to ${choice.target}`, {
      kind: target && target.protected ? 'danger' : 'primary', icon: 'zap',
      disabled: busy || !target,
      onClick: () => start(view, button),
    });

    const confirm = target && target.protected
      ? h('div', { class: 'field' },
          h('label', { class: 'field-label', text: `Type ${target.name} to confirm` }),
          h('input', { class: 'input mono', type: 'text', value: choice.confirm, autocomplete: 'off',
            'aria-label': `Type ${target.name} to confirm`,
            on: { input: (ev) => { choice.confirm = ev.target.value.trim(); } } }),
          h('div', { class: 'field-hint', text: 'A protected target skips no step and is named twice.' }))
      : null;

    replace(view.formBox, h('div', { class: 'panel' },
      h('div', { class: 'panel-head' },
        h('div', { class: 'grow' },
          h('div', { class: 'panel-title', text: 'Deploy a commit' }),
          h('div', { class: 'panel-sub', text: refs.refreshed_at
            ? `Refs read ${fmt.ago(refs.refreshed_at)}`
            : 'No refs read yet' })),
        TS.ui.button(refreshing ? 'Asked' : 'Refresh refs', { small: true, icon: 'refresh',
          disabled: refreshing, onClick: () => askRefresh(view) })),
      h('div', { class: 'panel-body stack-l' },
        h('div', { class: 'field' },
          h('div', { class: 'field-label', text: 'Target' }),
          targetSeg,
          target && h('div', { class: 'field-hint' },
            `Compose project ${target.project}`,
            target.deployed ? ` · runs ${short(target.deployed)} now` : ' · nothing recorded as deployed',
            target.domains && target.domains.panel ? ` · ${target.domains.panel}` : '')),
        h('div', { class: 'field-row' },
          h('div', { class: 'field' },
            h('div', { class: 'field-label', text: 'Branch or commit' }), select),
          h('div', { class: 'field' },
            h('div', { class: 'field-label', text: 'Another ref' }), custom)),
        options.length ? h('div', { class: 'field' },
          h('div', { class: 'field-label', text: 'Options' }), ...options) : null,
        confirm),
      h('div', { class: 'panel-foot' }, button)));
  }

  async function askRefresh(view) {
    try {
      await TS.api.deployRefresh();
      TS.ui.toast('success', 'Asked the runner for the targets and refs');
    } catch (err) {
      TS.ui.toast('error', String(err.message || err));
    }
    view.formKey = null;
    view.refresh();
  }

  async function start(view, button) {
    const choice = view.choice;
    const body = Object.assign({ target: choice.target, ref: choice.custom || choice.ref,
                                 confirm: choice.confirm }, choice.options);
    await TS.ui.busy(button, async () => {
      try {
        const answer = await TS.api.deployStart(body);
        view.watching = answer.id;
        view.pinned = false;
        choice.confirm = '';
        TS.ui.toast('success', `Deploy to ${choice.target} requested — the runner takes it`);
      } catch (err) {
        TS.ui.toast('error', String(err.message || err));
      }
    });
    view.formKey = null;
    view.refresh();
  }

  /* ------------------------------------------------------------------ one deploy */

  function stepRow(step) {
    return h('div', { class: 'list-item' },
      h('div', { class: 'list-item-top' },
        TS.ui.badge(step.state, STEP_TONES[step.state] || 'neutral',
          step.state === 'running' ? 'pulse' : null),
        h('span', { class: 'list-item-title', text: step.title })),
      step.detail ? h('div', { class: 'list-item-meta', text: step.detail }) : null);
  }

  function renderJob(view) {
    const detail = view.detail;
    if (!detail) {
      replace(view.jobBox);
      return;
    }
    const notice = view.unreachable
      ? TS.ui.notice('warning', 'The panel does not answer',
          'A deploy restarts the panel. The deploy runs on the host regardless; this view reads its record again as soon as the panel is back.')
      : null;
    if (detail.waiting) {
      const asked = detail.request || {};
      replace(view.jobBox, h('div', { class: 'panel' },
        h('div', { class: 'panel-head' },
          h('div', { class: 'grow' },
            h('div', { class: 'panel-title', text: `Deploy to ${asked.target}` }),
            h('div', { class: 'panel-sub mono', text: asked.id })),
          TS.ui.badge('Waiting for the runner', 'info', 'pulse')),
        h('div', { class: 'panel-body stack' }, notice,
          h('div', { class: 'muted', text: `Requested ${asked.requested_at || ''} for ${asked.ref}. ` +
            'If this does not change, the runner is not installed or not running on the host (docs/DEPLOY.md).' })),
        h('div', { class: 'panel-foot' }, cancelButton(view, asked.id, 'Withdraw'))));
      return;
    }
    const job = detail.job;
    const rollback = job.rollback;
    replace(view.jobBox, h('div', { class: 'panel' },
      h('div', { class: 'panel-head' },
        h('div', { class: 'grow' },
          h('div', { class: 'panel-title', text: `Deploy to ${job.target}` }),
          h('div', { class: 'panel-sub mono', text: job.id })),
        TS.ui.badge(JOB_LABELS[job.state] || job.state, JOB_TONES[job.state] || 'neutral',
          job.state === 'running' ? 'pulse' : null)),
      h('div', { class: 'panel-body stack' }, notice,
        TS.ui.kv([
          ['Ref', h('span', { class: 'mono', text: job.ref })],
          ['Commit', job.commit ? h('span', { class: 'mono', text: job.commit }) : null],
          ['From', job.previous ? h('span', { class: 'mono', text: short(job.previous.commit) }) : null],
          ['Asked by', job.requested_by],
          ['Requested', job.requested_at],
          ['Finished', job.finished_at],
          ['Rollback', rollback ? `${rollback.state}${rollback.restored_database ? ' — the database was put back from the backup' : ''}` : undefined],
        ]),
        job.error ? TS.ui.notice(job.state === 'rollback_failed' ? 'danger' : 'warning',
          job.state === 'rollback_failed' ? 'The rollback failed — the target needs you' : 'Why it ended',
          job.error) : null,
        h('div', { class: 'stack-s' }, ...job.steps.map(stepRow)),
        (detail.log || []).length ? TS.ui.codeBlock(detail.log.join('\n'), true) : null),
      detail.can_cancel
        ? h('div', { class: 'panel-foot' }, cancelButton(view, job.id, 'Cancel'),
            h('span', { class: 'muted', text: 'Read until the checkout step begins.' }))
        : null));
  }

  function cancelButton(view, id, label) {
    const button = TS.ui.button(label, { icon: 'ban', onClick: () => TS.ui.busy(button, async () => {
      try {
        await TS.api.deployCancel(id);
        TS.ui.toast('success', 'Cancel asked');
      } catch (err) {
        TS.ui.toast('error', String(err.message || err));
      }
      view.refresh();
    }) });
    return button;
  }

  /* ------------------------------------------------------------------ the history */

  function renderHistory(view) {
    const history = view.state.history || [];
    const key = JSON.stringify([view.state.configured, history, view.watching]);
    if (key === view.historyKey) return;
    view.historyKey = key;
    if (!view.state.configured && !history.length) {
      replace(view.historyBox);
      return;
    }
    const table = TS.ui.table({
      compact: true,
      rowKey: (row) => row.id,
      selected: view.watching,
      rows: history,
      empty: 'No deploy has run yet.',
      onRow: (row) => { view.watching = row.id; view.pinned = true; view.refresh(); },
      columns: [
        { key: 'requested_at', label: 'When', render: (row) => row.requested_at || '—' },
        { key: 'requested_by', label: 'Who', render: (row) => row.requested_by || '—' },
        { key: 'target', label: 'Target' },
        { key: 'commit', label: 'What', render: (row) => h('span', { class: 'mono', text: short(row.commit) || row.ref }) },
        { key: 'state', label: 'Result', render: (row) => TS.ui.badge(JOB_LABELS[row.state] || row.state, JOB_TONES[row.state] || 'neutral') },
        { key: 'rollback', label: 'Rollback', render: (row) => row.rollback || '—' },
      ],
    });
    replace(view.historyBox, h('div', { class: 'panel' },
      h('div', { class: 'panel-head' },
        h('div', { class: 'grow' },
          h('div', { class: 'panel-title', text: 'History' }),
          h('div', { class: 'panel-sub', text: 'Who deployed what, when, and how it ended. Select a row to read it.' }))),
      h('div', { class: 'panel-body' }, table.el)));
  }

})();
