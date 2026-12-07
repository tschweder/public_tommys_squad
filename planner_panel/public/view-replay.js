/* view-replay.js — the replay runs and the promotion gate.
 *
 * Reads: GET /api/replay — the sets, the candidates, the active baseline, the
 *        recent runs and each case's verdicts, with the thresholds in force.
 * Writes: POST /api/replay/promote — the human's promotion, through the panel's
 *         own function and only when the deployment's thresholds are met.
 *
 * A replay measures a configuration change before it is kept, so
 * promotion is the human's act and never the system's: the button asks the
 * route, and the route applies the thresholds and calls the human's function or
 * refuses with the numbers. Nothing here runs a replay — a replay spends compute
 * and a Sandbox, and the panel has neither.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt } = TS.ui;

  const VERDICT_TONE = { pass: 'success', fail: 'danger', infra_error: 'warning' };

  function verdictBadge(verdict) {
    if (!verdict) return '—';
    const tone = VERDICT_TONE[verdict] || 'neutral';
    return TS.ui.badge(verdict, tone);
  }

  function short(sha) {
    return sha ? `${sha.slice(0, 12)}…` : '—';
  }

  const replay = {
    name: 'replay',
    title: 'Replay',
    group: 'review',
    subtitle: 'A configuration change, measured on cases already judged. Promotion is yours alone.',
    icon: 'requeue',
    order: 5,

    data: null,
    error: null,

    init(section) {
      this.host = h('div', { class: 'stack' });
      append(section, [this.host]);
    },

    show() {
      this.load();
    },

    async load() {
      if (!this.data) replace(this.host, TS.ui.skeletons('row', 5));
      try {
        this.data = await TS.api.replay();
        this.error = null;
      } catch (err) {
        this.data = null;
        this.error = err;
      }
      this.render();
    },

    render() {
      if (this.error) {
        replace(this.host, TS.ui.errorState(this.error, 'The replay record', () => this.load()));
        return;
      }
      const d = this.data || {};
      const baseline = d.baseline;
      const limits = d.thresholds || {};
      const blocks = [
        TS.ui.notice('neutral', null,
          'A replay runs when you ask it to on the cases you curated; it writes no branch and opens no pull request. A candidate replaces the baseline only here, on your word, and only when it meets the thresholds below.',
          'info'),
        TS.ui.kv([
          ['Active baseline', baseline
            ? h('span', { class: 'mono', text: short(baseline.sha256) })
            : h('span', { class: 'muted', text: 'none yet — every candidate is measured against nothing' })],
          ['Promoted', baseline ? `${fmt.ago(baseline.updated_at)} by ${baseline.actor}` : '—'],
          ['Thresholds', h('span', {}, `at least ${limits.min_samples} paired case(s), a mean delta of ${limits.min_mean_delta}, a win rate of ${limits.min_win_rate}`)],
        ]),
        h('div', { class: 'row' }, h('h3', { class: 'section-title grow', text: 'Candidates' }),
          TS.ui.chip(fmt.plural((d.candidates || []).length, 'candidate'))),
        this.candidatesView(d),
        h('div', { class: 'row' }, h('h3', { class: 'section-title grow', text: 'Cases' }),
          TS.ui.chip(fmt.plural((d.cases || []).length, 'case'))),
        this.casesView(d),
        h('div', { class: 'row' }, h('h3', { class: 'section-title grow', text: 'Recent runs' }),
          TS.ui.chip(fmt.plural((d.runs || []).length, 'run'))),
        this.runsView(d),
      ];
      replace(this.host, blocks);
    },

    candidatesView(d) {
      return TS.ui.table({
        columns: [
          { key: 'sha256', label: 'Candidate', render: (row) => h('span', { class: 'mono', title: row.sha256, text: short(row.sha256) }) },
          { key: 'created_at', label: 'Recorded', render: (row) => fmt.ago(row.created_at) },
          { key: 'baseline', label: 'State', render: (row) => row.baseline ? TS.ui.badge('In force', 'success') : TS.ui.badge('Measured', 'neutral') },
          { key: 'actions', label: '', render: (row) => row.baseline ? null
            : TS.ui.button('Promote', { small: true, icon: 'check', onClick: () => this.promote(row) }) },
        ],
        rows: d.candidates || [],
        rowKey: (row) => row.sha256,
        empty: TS.ui.empty({ icon: 'requeue', title: 'No candidate yet', small: true }),
      }).el;
    },

    casesView(d) {
      return TS.ui.table({
        columns: [
          { key: 'case', label: 'Case', render: (row) => `#${row.case}` },
          { key: 'task', label: 'Task', render: (row) => TS.ui.taskLink(row.task) },
          { key: 'title', label: 'Title' },
          { key: 'base_sha', label: 'Base', render: (row) => h('span', { class: 'mono', text: short(row.base_sha) }) },
          { key: 'recorded_at', label: 'Added', render: (row) => fmt.ago(row.recorded_at) },
          { key: 'verdicts', label: 'Verdicts', render: (row) => (row.verdicts || []).length
            ? h('div', { class: 'stack-s' }, row.verdicts.map((v) => h('span', { class: 'row-wrap' },
              verdictBadge(v.verdict), h('span', { class: 'muted mono', text: short(v.candidate) }))))
            : '—' },
        ],
        rows: d.cases || [],
        rowKey: (row) => row.case,
        empty: TS.ui.empty({ icon: 'file', title: 'No case yet', small: true }),
      }).el;
    },

    runsView(d) {
      return TS.ui.table({
        columns: [
          { key: 'id', label: 'Run', num: true, render: (row) => `#${row.id}` },
          { key: 'candidate', label: 'Candidate', render: (row) => h('span', { class: 'mono', title: row.candidate, text: short(row.candidate) }) },
          { key: 'case', label: 'Case', render: (row) => `#${row.case}` },
          { key: 'task', label: 'Task', render: (row) => TS.ui.taskLink(row.task) },
          { key: 'verdict', label: 'Verdict', render: (row) => verdictBadge(row.verdict) },
          { key: 'attempts', label: 'Attempts', num: true },
          { key: 'tokens_in', label: 'Tokens in', num: true, render: (row) => fmt.compact(row.tokens_in) },
          { key: 'tokens_out', label: 'Tokens out', num: true, render: (row) => fmt.compact(row.tokens_out) },
          { key: 'recorded_at', label: 'When', render: (row) => fmt.ago(row.recorded_at) },
        ],
        rows: d.runs || [],
        rowKey: (row) => row.id,
        empty: TS.ui.empty({ icon: 'events', title: 'No run yet', small: true }),
      }).el;
    },

    async promote(row) {
      const ok = await TS.ui.confirm({
        title: `Promote ${short(row.sha256)}?`,
        icon: 'check',
        tone: 'success',
        body: h('div', { class: 'stack-s' },
          h('p', { text: 'The panel applies the deployment’s thresholds and, only when they are met, moves the active baseline through the human’s own function.' }),
          h('p', { text: 'The change is recorded with your actor. A later candidate is measured against this one.' })),
        confirm: { label: 'Promote' },
      });
      if (!ok) return;
      try {
        await TS.api.promote(row.sha256);
        TS.ui.toast('success', `${short(row.sha256)} is the active baseline.`);
      } catch (err) {
        TS.ui.toast('error', err.noRoute ? `Promotion is not available in this build.` : err.message);
      }
      this.data = null;
      this.load();
    },
  };

  TS.app.registerView(replay);
})();
