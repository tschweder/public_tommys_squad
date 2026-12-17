/* view-metrics.js — per-Task metrics, cost, the Planner's own
 * figures and the measures the records declare. A summary line
 * above a table; no chart, by decision. An unpriced model reads
 * "no price configured", never 0.
 *
 * Reads: GET /api/metrics?project=&limit=, GET /api/cost?days=,
 * GET /api/metrics/planner?project= — the Planner's section shows each figure
 * beside the source the answer names for it — and GET /api/measures,
 * whose "Measures" heading draws every rate with its denominator `n` and the
 * number of events the sink dropped.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt } = TS.ui;

  const metrics = {
    name: 'metrics',
    title: 'Metrics',
    subtitle: 'How the last Tasks went, from the queue’s own rows. A table and one line — no charts.',
    group: 'insight',
    icon: 'metrics',
    order: 1,

    scope: 'project',
    limit: 50,
    days: 7,

    init(section) {
      const scopeSeg = TS.ui.segmented([
        { value: 'project', label: 'This project' },
        { value: 'all', label: 'All projects' },
      ], this.scope, (v) => { this.scope = v; this.load(); }, { small: true, label: 'Scope' });
      const limit = h('select', { class: 'select select-s', 'aria-label': 'Number of Tasks' },
        [50, 100, 200, 500].map((n) => h('option', { value: String(n), text: `Last ${n} Tasks` })));
      limit.addEventListener('change', () => { this.limit = Number(limit.value); this.load(); });
      const days = h('select', { class: 'select select-s', 'aria-label': 'Cost period' },
        [7, 30, 90].map((n) => h('option', { value: String(n), text: `Cost: last ${n} days` })));
      days.addEventListener('change', () => { this.days = Number(days.value); this.loadCost(); });
      this.measures = h('div', { class: 'panel' });
      this.summary = h('div', { class: 'panel' });
      this.cost = h('div', { class: 'panel' });
      this.planner = h('div', { class: 'panel' });
      this.host = h('div', {});
      append(section, [
        h('div', { class: 'toolbar' }, scopeSeg, limit, h('span', { class: 'toolbar-spacer' }), days),
        this.measures,
        h('div', { class: 'builder-grid' }, this.summary, this.cost),
        this.planner,
        this.host,
      ]);
    },

    show() {
      this.loadMeasures();
      this.load();
      this.loadCost();
      this.loadPlanner();
    },

    /**
     * The measures the records declare:
     * Findings per rule, pending proposals, injected versions, hash
     * mismatches and cap warnings — each with its denominator. The API answers the numbers; this section only draws them.
     */
    async loadMeasures() {
      const token = (this.measuresToken = (this.measuresToken || 0) + 1);
      replace(this.measures, h('div', { class: 'panel-body' }, TS.ui.skeletons('row', 3)));
      try {
        const { status, data } = await TS.api.transport('GET', '/api/measures');
        if (token !== this.measuresToken) return;
        if (status !== 200) {
          replace(this.measures,
            h('div', { class: 'panel-head' }, icon('metrics'), h('span', { class: 'panel-title', text: 'Measures' })),
            h('div', { class: 'panel-body' }, TS.ui.notice('danger', 'Could not load the measures', `The route answered ${status}.`)));
          return;
        }
        this.renderMeasures(data);
      } catch (err) {
        if (token !== this.measuresToken) return;
        replace(this.measures,
          h('div', { class: 'panel-head' }, icon('metrics'), h('span', { class: 'panel-title', text: 'Measures' })),
          h('div', { class: 'panel-body' }, TS.ui.notice('danger', 'Could not load the measures', err.message)));
      }
    },

    renderMeasures(data) {
      const findings = data.findings || {};
      const skills = data.skills || {};
      const scanned = Number(findings.n || 0);
      const rules = Object.entries(findings.rules || {})
        .map(([rule, count]) => rateRow(rule, { count, n: scanned }));
      const skillRates = [
        ['proposals pending approval', skills.pending_proposals],
        ['skill versions injected per attempt', skills.versions_injected],
        ['hash mismatches at injection', skills.hash_mismatches],
        ['cap warnings', skills.cap_warnings],
      ].map(([label, rate]) => rateRow(label, rate || { count: 0, n: 0 }));
      replace(this.measures,
        h('div', { class: 'panel-head' }, icon('metrics'), h('span', { class: 'panel-title', text: 'Measures' })),
        h('div', { class: 'panel-body stack-s' },
          h('span', { class: 'field-hint', text: 'Each rate carries its denominator n. A measure shows what a rule is doing; it is not a proof and it decides nothing.' }),
          rules.length ? h('div', { class: 'stat-row' }, rules) : null,
          h('div', { class: 'stat-row' }, skillRates),
          h('span', { class: 'muted', text: `${skills.sink_dropped || 0} events were dropped by the sink, so event-derived numbers are the events it kept.` })));
    },

    project() {
      if (this.scope === 'project') { this.load(); this.loadPlanner(); }
    },

    async load() {
      const slug = this.scope === 'project' ? TS.app.project() : null;
      if (this.scope === 'project' && !slug) {
        TS.app.requireProject(this.host);
        return;
      }
      const token = (this.token = (this.token || 0) + 1);
      replace(this.summary, h('div', { class: 'panel-body' }, TS.ui.skeletons('row', 2)));
      replace(this.host, TS.ui.skeletons('row', 8));
      this.loadPlanner();
      try {
        const data = await TS.api.metrics(slug, this.limit);
        if (token !== this.token) return;
        this.render(data);
      } catch (err) {
        if (token !== this.token) return;
        replace(this.summary, h('div', { class: 'panel-body' }, h('span', { class: 'muted', text: err.noRoute ? `The summary is not available in this build.` : 'No summary' })));
        replace(this.host, TS.ui.errorState(err, 'The metrics view', () => this.load()));
      }
    },

    /**
     * The Planner's own figures: what the answer computed, which is what
     * `agentctl/metrics.py`'s `planner_metrics` returned — sessions, filed
     * Tasks, refusals, withdrawals, cancels and edits before release,
     * first-attempt green, reads and probes, and the tokens each session spent.
     * Each figure is drawn with the source the answer names for it.
     */
    async loadPlanner() {
      const slug = this.scope === 'project' ? TS.app.project() : null;
      if (this.scope === 'project' && !slug) {
        replace(this.planner, h('div', { class: 'panel-head' }, icon('zap'), h('span', { class: 'panel-title', text: 'The Planner' })),
          h('div', { class: 'panel-body' }, h('span', { class: 'muted', text: 'Choose a project to see the Planner’s figures for it.' })));
        return;
      }
      const token = (this.plannerToken = (this.plannerToken || 0) + 1);
      replace(this.planner, h('div', { class: 'panel-body' }, TS.ui.skeletons('row', 3)));
      try {
        const data = await TS.api.plannerMetrics(slug);
        if (token !== this.plannerToken) return;
        this.renderPlanner(data);
      } catch (err) {
        if (token !== this.plannerToken) return;
        replace(this.planner,
          h('div', { class: 'panel-head' }, icon('zap'), h('span', { class: 'panel-title', text: 'The Planner' })),
          h('div', { class: 'panel-body' }, err.noRoute
            ? h('span', { class: 'muted', text: `The Planner’s figures are not available in this build.` })
            : TS.ui.notice('danger', 'Could not load the Planner’s figures', err.message)));
      }
    },

    renderPlanner(data) {
      const figures = data.project_metrics || {};
      const sources = data.sources || {};
      const tokens = (data.tokens || {}).total || { in: 0, out: 0 };
      const sessions = (data.tokens || {}).per_session || [];
      // Each figure the interface names, in the order a person asks the
      // questions: how much it planned, how often it was refused, what it threw
      // away, what it read, what it bought.
      const rows = [
        { key: 'sessions', label: 'Sessions', value: figures.sessions },
        { key: 'tasks_filed', label: 'Tasks filed', value: figures.tasks_filed },
        { key: 'refusals', label: 'Tool refusals', value: figures.refusals,
          note: `${(figures.refusals_per_task || 0).toFixed(2)} per filed Task` },
        { key: 'withdrawn', label: 'Withdrawn by the Planner', value: figures.withdrawn },
        { key: 'cancelled_before_release', label: 'Cancelled before release', value: figures.cancelled_before_release },
        { key: 'edited_before_release', label: 'Edited before release', value: figures.edited_before_release },
        { key: 'first_attempt_green', label: 'Green on the first attempt', value: figures.first_attempt_green },
        { key: 'read_count', label: 'Reads', value: figures.read_count },
        { key: 'probe_count', label: 'Probes', value: figures.probe_count },
        { key: 'tokens', label: 'Tokens in / out', value: `${tokens.in} / ${tokens.out}` },
      ];
      // One row per figure: what it is, its value, and where the answer says it
      // was read from. A figure the answer has no value for is the shared
      // placeholder — a node, so it is appended and never set as text.
      const figureTable = TS.ui.table({
        compact: true,
        columns: [
          { key: 'label', label: 'Figure' },
          { key: 'value', label: 'Value', render: (row) => h('span', {},
            TS.ui.noValue(row.label.toLowerCase(), row.value),
            row.note ? h('span', { class: 'muted', text: ` (${row.note})` }) : null) },
          { key: 'source', label: 'Read from', render: (row) => h('span', { class: 'muted', text: sources[row.key] || '—' }) },
        ],
        rows,
        rowKey: (row) => row.key,
      });
      replace(this.planner,
        h('div', { class: 'panel-head' }, icon('zap'), h('span', { class: 'panel-title', text: 'The Planner' })),
        data.no_sessions
          ? h('div', { class: 'panel-body' }, h('span', { class: 'muted', text: 'no sessions — nothing has been planned here yet.' }))
          : null,
        figureTable.el,
        h('div', { class: 'panel-body stack-s' },
          sessions.length
            ? h('div', { class: 'stack-s' }, sessions.map((row) =>
                h('span', { class: 'muted', text: `Session ${row.session}: ${fmt.compact(row.tokens.in)} in / ${fmt.compact(row.tokens.out)} out` })))
            : null,
          h('span', { class: 'field-hint', text: 'Every figure comes from the queue’s own rows and events — never from a model’s words.' })));
    },

    async loadCost() {
      const token = (this.costToken = (this.costToken || 0) + 1);
      replace(this.cost, h('div', { class: 'panel-body' }, TS.ui.skeletons('row', 2)));
      try {
        const data = await TS.api.cost(this.days);
        if (token !== this.costToken) return;
        const amounts = Object.entries(data.cost || {});
        replace(this.cost,
          h('div', { class: 'panel-head' }, icon('zap'), h('span', { class: 'panel-title', text: `Cost, last ${data.days || this.days} days` })),
          h('div', { class: 'panel-body stack-s' },
            h('div', { class: 'cost-grid' },
              amounts.length
                ? amounts.map(([cur, amt]) => h('span', { class: 'cost-amount', text: fmt.money(cur, amt) }))
                : h('span', { class: 'no-price', text: 'no price configured' })),
            data.unpriced_tokens
              ? h('span', { class: 'muted' }, `${fmt.compact(data.unpriced_tokens)} tokens ran on models with `, h('span', { class: 'no-price', text: 'no price configured' }), ' in config/prices.yaml.')
              : h('span', { class: 'muted', text: 'Every token in the period has a price.' }),
            plannerLine(data.planner),
            h('span', { class: 'field-hint', text: 'Estimated from tokens × config/prices.yaml. The figure above is what the Tasks’ attempts cost; the Planner’s sessions are counted apart.' })));
      } catch (err) {
        replace(this.cost,
          h('div', { class: 'panel-head' }, icon('zap'), h('span', { class: 'panel-title', text: 'Cost' })),
          h('div', { class: 'panel-body' }, err.noRoute
            ? h('span', { class: 'muted', text: `Cost estimation is not available in this build.` })
            : TS.ui.notice('danger', 'Could not load the cost', err.message)));
      }
    },

    render(data) {
      replace(this.summary,
        h('div', { class: 'panel-head' }, icon('metrics'), h('span', { class: 'panel-title', text: 'Summary' })),
        h('div', { class: 'panel-body stack-s' },
          h('p', { class: 'summary-line', text: data.summary || '—' }),
          failuresLine(data.failures),
          h('span', { class: 'field-hint', text: 'Every number comes from the tasks and attempts rows — never from logs.' })));

      const rows = data.tasks || [];
      const showCost = rows.some((r) => r.cost !== undefined || r.unpriced !== undefined);
      const columns = [
        { key: 'id', label: 'Task', sort: true, render: (r) => TS.ui.taskLink(r.id) },
        { key: 'title', label: 'Title', sort: true, render: (r) => h('span', { class: 'cell-title', text: r.title }) },
        { key: 'state', label: 'State', sort: true, render: (r) => TS.ui.stateBadge(r.state, true) },
        { key: 'executions', label: 'Runs', num: true, sort: true },
        { key: 'model_attempts', label: 'Attempts', num: true, sort: true, render: (r) => h('span', { title: `${r.model_attempts} model · ${r.infra_attempts} infrastructure` }, `${r.model_attempts}`, r.infra_attempts ? h('span', { class: 'muted', text: ` +${r.infra_attempts} infra` }) : null) },
        { key: 'wall_time_s', label: 'Wall time', num: true, sort: true, render: (r) => fmt.duration(r.wall_time_s) },
        { key: 'tokens', label: 'Tokens in / out', num: true, sort: (r) => (r.tokens_in || 0) + (r.tokens_out || 0), render: (r) => `${fmt.compact(r.tokens_in)} / ${fmt.compact(r.tokens_out)}` },
        { key: 'tests', label: 'Red → green', render: testsCell },
        { key: 'models', label: 'Models', render: (r) => (r.models || []).length ? h('span', { class: 'row-wrap' }, r.models.map((m) => TS.ui.chip(m, 'mono'))) : '—' },
        { key: 'last_failure_gate', label: 'Last failure', sort: true, render: (r) => r.last_failure_gate
          ? h('span', { class: 'row-wrap' }, TS.ui.chip(r.last_failure_gate, 'chip-danger mono'),
              r.specification_hint ? h('span', { class: 'chip chip-warn', title: 'A hint, not a finding: every failed attempt of the Worker whose budget ran out repeated the same pattern.', text: 'possible Specification problem' }) : null)
          : '—' },
      ];
      if (showCost) columns.push({ key: 'cost', label: 'Cost', num: true, render: costCell });
      replace(this.host, TS.ui.table({
        columns,
        rows,
        sort: null,
        empty: TS.ui.empty({ icon: 'metrics', title: 'No finished Tasks yet', text: 'A Task is listed once it reaches reviewing, done, failed or cancelled.', small: true }),
      }).el);
    },
  };

  /* The failed Tasks by group: the classes and the Tasks whose ending
   * execution has no failed attempt, which together are every failed Task,
   * and beside them the ones that carry the hint "possible Specification
   * problem" — counted in their own group too. */
  function failuresLine(failures) {
    if (!failures || !failures.failed) return null;
    const names = failures.names || {};
    const bare = failures.no_attempt
      ? `, ${failures.no_attempt} with ${names.no_attempt || 'no failed attempt'}` : '';
    return h('p', { class: 'muted', text:
      `Failed Tasks: ${failures.failed} — ${failures.model} ${names.model || 'model'},`
      + ` ${failures.infrastructure} ${names.infrastructure || 'infrastructure'}${bare}.`
      + ` ${failures.possible_specification_problem} of them carry the hint`
      + ` “${names.possible_specification_problem || 'possible Specification problem'}”,`
      + ' a possibility counted beside these groups and taken out of none.' });
  }

  function testsCell(r) {
    const red = r.tests_red;
    const green = r.tests_green;
    if (!red && !green) return '—';
    return h('span', { class: 'tests-pair', title: 'Failing tests in the red run, then in the green run' },
      red ? h('span', { class: 'red', text: `${red.failed + (red.errors || 0)}/${red.total}` }) : h('span', { class: 'muted', text: '—' }),
      h('span', { class: 'muted', text: '→' }),
      green ? h('span', { class: green.failed + (green.errors || 0) ? 'red' : 'green', text: `${green.failed + (green.errors || 0)}/${green.total}` }) : h('span', { class: 'muted', text: '—' }));
  }

  /**
   * One rate, drawn the one way the Measures section draws them: with its
   * denominator. A rate without its `n` is not shown, which is the view's own
   * rule.
   */
  function rateRow(label, rate) {
    const n = Number(rate.n || 0);
    const count = Number(rate.count || 0);
    const share = n ? `${Math.round((100 * count) / n)}%` : '—';
    return h('div', { class: 'stat' },
      h('span', { class: 'stat-label', text: label }),
      h('span', { class: 'stat-value', text: `${count}` }),
      h('span', { class: 'field-hint', text: `n=${n} · ${share}` }));
  }

  /* The Planner's own cost in the period, beside the Tasks' and never added
   * to it. A step recorded without its cache share is priced as uncached, so
   * the figure is then an upper bound and says so. */
  function plannerLine(planner) {
    if (!planner || !planner.steps) return null;
    const amounts = Object.entries(planner.cost || {});
    const money = amounts.length
      ? amounts.map(([cur, amt]) => fmt.money(cur, amt)).join(' + ')
      : 'no price configured';
    const sessions = `${planner.sessions} session${planner.sessions === 1 ? '' : 's'}`;
    return h('span', { class: 'muted' },
      `Planner: ${planner.upper_bound ? 'at most ' : ''}${money} in ${sessions}`
      + (planner.upper_bound ? ' — some steps recorded no cache share and are priced as uncached.' : '.'));
  }

  function costCell(r) {
    const amounts = Object.entries(r.cost || {});
    const parts = amounts.map(([cur, amt]) => fmt.money(cur, amt));
    if (r.unpriced) {
      return h('span', { class: 'stack-s' },
        parts.length ? h('span', { text: parts.join(' + ') }) : null,
        h('span', { class: 'no-price', text: 'no price configured' }));
    }
    return parts.length ? parts.join(' + ') : '—';
  }

  TS.app.registerView(metrics);
})();
