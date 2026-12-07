/* view-lessons.js — the public-source pass's lessons.
 *
 * Reads: GET /api/lessons, the pass's own records with their evidence and the
 * counts the store returned. A Lesson is a record of how the software failed,
 * computed from the Queue's own facts at no token cost; it decides nothing, and
 * the only way one becomes work is a Task the human asks for or a skill proposal
 * the human approves.
 *
 * The view is a reader: it writes nothing, and every value the route returns is
 * rendered as text through TS.ui — never as HTML. A value the database has no
 * row for reads as a placeholder, never the word "null".
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, replace, append, fmt } = TS.ui;

  /** One label and its counts, as chips. An empty map is a sentence, not a gap. */
  function countLine(label, counts) {
    const entries = Object.entries(counts || {});
    return h('div', { class: 'row-wrap' },
      h('span', { class: 'field-hint', text: `${label}:` }),
      entries.length
        ? entries.map(([key, n]) => TS.ui.chip(`${key} · ${n}`, 'mono'))
        : h('span', { class: 'muted', text: 'none yet' }));
  }

  /** The passes the listed rows belong to, with how many each holds. */
  function perPass(lessons) {
    const counts = {};
    for (const lesson of lessons) {
      const pass = lesson.pass || '—';
      counts[pass] = (counts[pass] || 0) + 1;
    }
    return counts;
  }

  const lessons = {
    name: 'lessons',
    title: 'Lessons',
    subtitle: 'How Tasks on open-source test cases failed: each lesson with its case, gate, reason and evidence, counted per pass. A lesson decides nothing; the human turns it into work.',
    group: 'insight',
    icon: 'bulb',
    order: 5,

    data: null,

    init(section) {
      this.host = h('div', { class: 'stack' });
      append(section, [this.host]);
    },

    show() {
      this.load(true);
    },

    async load(skeleton) {
      if (skeleton) replace(this.host, TS.ui.skeletons('card', 1));
      try {
        this.data = await TS.api.lessons();
        this.render();
      } catch (err) {
        replace(this.host, TS.ui.errorState(err, 'The Lessons view', () => this.load(true)));
      }
    },

    render() {
      const rows = (this.data && this.data.lessons) || [];
      const counts = (this.data && this.data.counts) || {};
      TS.app.setCount('lessons', rows.length, false);

      const passes = Object.keys(perPass(rows)).length;
      const summary = h('div', { class: 'panel' },
        h('div', { class: 'panel-body stack-s' },
          h('div', { class: 'row-wrap' },
            h('span', { class: 'summary-line', text: rows.length
              ? `${rows.length} lessons across ${passes} pass${passes === 1 ? '' : 'es'}`
              : 'No lessons recorded yet' }),
            h('span', { class: 'grow' }),
            TS.ui.badge(`${rows.length} recorded`, rows.length ? 'neutral' : 'warning')),
          countLine('per pass', perPass(rows)),
          countLine('per case', counts.per_case),
          countLine('per signature', counts.per_signature),
          h('span', { class: 'field-hint', text: 'A lesson is computed from the Queue’s own facts by fixed rules, at no token cost. The panel counts them; nothing here changes a Task, a verdict or a retry.' })));

      const body = rows.length
        ? TS.ui.table({
          columns: [
            { key: 'case', label: 'Case', render: (r) => TS.ui.chip(r.case, 'chip-accent mono') },
            { key: 'pass', label: 'Pass', render: (r) => h('span', { class: 'mono', text: r.pass }) },
            { key: 'task', label: 'Task', render: (r) => (r.task === null || r.task === undefined
              ? TS.ui.noValue('task', r.task)
              : TS.ui.taskLink(r.task)) },
            { key: 'stage', label: 'Stage', render: (r) => TS.ui.noValue('stage', r.stage) },
            { key: 'gate', label: 'Gate', render: (r) => TS.ui.chip(r.gate, 'mono') },
            { key: 'reason', label: 'Reason', render: (r) => h('span', { text: r.reason }) },
            { key: 'signature', label: 'Signature', render: (r) => h('span', { class: 'mono muted', text: r.signature }) },
            { key: 'evidence', label: 'Evidence', render: (r) => h('span', { class: 'evidence-text', text: r.evidence || '—' }) },
            { key: 'created_at', label: 'Recorded', render: (r) => h('span', { class: 'muted', text: fmt.ago(r.created_at) }) },
          ],
          rows,
          empty: TS.ui.empty({ icon: 'bulb', title: 'No lessons yet', small: true }),
        }).el
        : h('div', { class: 'panel' }, h('div', { class: 'panel-body' },
          TS.ui.empty({
            icon: 'bulb',
            title: 'No lessons recorded yet',
            text: 'The public-source pass records one lesson per failure it finds, from the Queue’s own facts. Run a pass (TOMSQUAD_PUBLIC=1), then read what it taught the system here.',
          })));

      replace(this.host, summary, body);
    },
  };

  TS.app.registerView(lessons);
})();
