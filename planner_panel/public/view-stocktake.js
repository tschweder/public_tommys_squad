/* view-stocktake.js — the skill stocktake and the human's verdict.
 *
 * Reads: GET /api/skills/stocktake — every active skill with the health it has
 *        measured, whether any attempt has carried its current version, and what
 *        it shares with the other skills and with the binding rules.
 * Writes: POST /api/skills/<id>/verdict — keep, revise, retire or merge, with the
 *         human's own note.
 *
 * A recorded verdict is evidence and nothing else: it writes one row
 * and changes no skill's active flag, no version and no proposal, and retiring a
 * skill stays the deliberate human function on the Skills tab. The health is
 * the skill-health measurement, shown exactly as the Skills tab shows it — null when a
 * sample is too small to read a rate off.
 *
 * The view says what it knows: the measure's limit — an association
 * over a window, not a cause — is drawn above the numbers, in
 * the route's own sentence; a rate below its comparison is labelled as a
 * comparison and never as a conclusion; a version
 * nothing has carried says so instead of reading like a thin sample; and a
 * skill that restates one of the binding rules is shown beside its overlaps
 * with other skills.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt } = TS.ui;

  const VERDICTS = [
    { value: 'keep', label: 'Keep', title: 'It earns its place as it is' },
    { value: 'revise', label: 'Revise', title: 'It needs another version — draft one on the Skills tab' },
    { value: 'retire', label: 'Retire', title: 'It did not help — retiring it stays the Skills tab’s own act' },
    { value: 'merge', label: 'Merge', title: 'Fold it into another skill, named below' },
  ];

  // A version nothing has carried has no comparison at
  // all, and calling it "too few attempts" would hide that — neglect is its own
  // state, from the record's own `never_carried` and `last_carried_at`. And a
  // rate below its comparison is an association the human reads, never a
  // conclusion: the chip says what the mark is, not what it means.
  function healthLine(skill) {
    if (skill.never_carried) {
      return h('span', { class: 'muted', text: 'never carried — no attempt has carried this version, so there is nothing to compare' });
    }
    const health = skill.health;
    if (!health) {
      return h('span', {},
        h('span', { class: 'muted', text: 'not measured yet — carried, but too few attempts on one side to compare' }),
        skill.last_carried_at ? ` · last carried ${fmt.ago(skill.last_carried_at)}` : '');
    }
    const rate = (value) => `${Math.round(value * 100)}%`;
    return h('span', {},
      h('b', { text: rate(health.with_rate) }),
      ` with it (${fmt.plural(health.with_n, 'attempt')}) · `,
      h('b', { text: rate(health.without_rate) }),
      ` without (${fmt.plural(health.without_n, 'attempt')})`,
      health.declining ? TS.ui.chip('below its comparison', 'chip-warn',
        { title: 'Its measured rate is below the comparison’s — an association over a window, not a cause' }) : null);
  }

  // The overlap with the binding rules is drawn beside the overlap with other skills — a rule is
  // not a skill, so its chip names the rule rather than another skill.
  function overlapLine(overlaps) {
    if (!overlaps || !overlaps.length) {
      return h('span', { class: 'muted', text: 'shares nothing with another active skill and restates no binding rule' });
    }
    return h('span', { class: 'row-wrap' },
      overlaps.map((entry) => (entry.kind === 'binding'
        ? TS.ui.chip(`restates a binding rule · ${entry.shared}`, 'chip-warn',
          { title: 'The binding rules are already in every Worker’s briefing; this skill says one of them again' })
        : TS.ui.chip(`${entry.name} · ${entry.shared}`, 'mono',
          { title: 'A raised signature or a name word the two share' }))));
  }

  const stocktake = {
    name: 'stocktake',
    title: 'Stocktake',
    subtitle: 'Every active skill, the health it has measured and what it overlaps. Your verdict is recorded; it changes no skill on its own.',
    group: 'review',
    icon: 'shield',
    order: 3,

    data: null,
    error: null,
    chosen: null,

    init(section) {
      this.host = h('div', { class: 'stack' });
      append(section, [this.host]);
    },

    show() {
      this.load();
    },

    async load() {
      if (!this.data) replace(this.host, TS.ui.skeletons('row', 4));
      try {
        const answer = await TS.api.stocktake();
        this.data = answer.skills || [];
        // The measure's limit is the route's sentence, drawn as served.
        this.caveat = answer.caveat || null;
        this.error = null;
      } catch (err) {
        this.data = null;
        this.caveat = null;
        this.error = err;
      }
      this.render();
    },

    render() {
      if (this.error) {
        replace(this.host, TS.ui.errorState(this.error, 'The stocktake', () => this.load()));
        return;
      }
      // Above the numbers, never below them: the person who is about to believe
      // a falling rate reads what the rate is first.
      const caveat = this.caveat
        ? TS.ui.notice('warning', 'What this measures', this.caveat, 'alert')
        : null;
      const list = this.data || [];
      if (!list.length) {
        replace(this.host, [caveat, TS.ui.empty({
          icon: 'shield',
          title: 'No active skills',
          text: 'The stocktake reviews the skills that are active; approved ones appear here.',
        })]);
        return;
      }
      const intro = TS.ui.notice('neutral', null,
        'A verdict is a review of an existing skill, recorded as evidence. Acting on it — approving a new version, retiring a skill — stays the ordinary human flow on the Skills tab.',
        'info');
      if (!list.some((s) => s.id === this.chosen)) this.chosen = list[0].id;
      this.detail = h('div', {});
      const tbl = TS.ui.table({
        columns: [
          { key: 'name', label: 'Skill', render: (s) => h('span', { class: 'cell-title mono', text: s.name }) },
          { key: 'audience', label: 'For', render: (s) => TS.ui.chip(s.audience === 'planner' ? 'Planner' : 'Workers') },
          { key: 'project', label: 'Scope', render: (s) => TS.ui.chip(s.project || 'global', s.project ? '' : 'chip-accent') },
          { key: 'stages', label: 'Stages', render: (s) => (s.stages || []).length ? h('span', { class: 'row-wrap' }, s.stages.map((x) => TS.ui.chip(x, 'mono'))) : '—' },
          { key: 'current_version', label: 'Version', num: true, render: (s) => `v${s.current_version}` },
          { key: 'health', label: 'Measured health', render: (s) => healthLine(s) },
          { key: 'overlaps', label: 'Overlaps', render: (s) => overlapLine(s.overlaps) },
        ],
        rows: list,
        rowKey: (s) => s.id,
        selected: this.chosen,
        onRow: (s) => {
          this.chosen = s.id;
          this.load();
        },
      });
      replace(this.host, [caveat, intro, tbl.el, this.detail]);
      const open = list.find((s) => s.id === this.chosen);
      if (open) this.renderVerdict(open);
    },

    renderVerdict(skill) {
      const note = h('input', {
        class: 'input', type: 'text', id: 'stocktake-note',
        placeholder: 'Why — the Panel keeps this beside the verdict',
      });
      let verdict = 'keep';
      let into = null;
      const segment = TS.ui.segmented(VERDICTS, verdict, (value) => { verdict = value; mergeField.hidden = value !== 'merge'; },
        { small: true, label: 'Verdict' });
      const merge = h('input', { class: 'input', type: 'number', id: 'stocktake-into', min: '1' });
      const mergeField = h('div', { class: 'field', hidden: true },
        h('label', { class: 'field-label', for: 'stocktake-into', text: 'Merge into skill id' }),
        merge);
      const record = TS.ui.button('Record the verdict', {
        kind: 'primary', icon: 'check',
        onClick: () => TS.ui.busy(record, async () => {
          const text = note.value.trim();
          if (!text) {
            TS.ui.toast('error', 'A verdict needs a note.');
            note.focus();
            return;
          }
          const target = verdict === 'merge' ? Number(merge.value) : null;
          if (verdict === 'merge' && !target) {
            TS.ui.toast('error', 'A merge names the skill it merges into.');
            merge.focus();
            return;
          }
          try {
            await TS.api.verdict(skill.id, verdict, target, text);
            TS.ui.toast('success', `Verdict recorded for ${skill.name}: ${verdict}.`);
            this.load();
          } catch (err) {
            TS.ui.toast('error', err.noRoute ? `Recording a verdict is not available in this build.` : err.message);
          }
        }),
      });
      replace(this.detail, h('div', { class: 'panel' },
        h('div', { class: 'panel-head' },
          icon('shield'),
          h('div', { class: 'stack-s grow' },
            h('div', { class: 'row-wrap' },
              h('span', { class: 'panel-title mono', text: skill.name }),
              TS.ui.chip(skill.audience === 'planner' ? 'Planner skill' : 'Worker skill'),
              TS.ui.chip(skill.project || 'global', skill.project ? '' : 'chip-accent'))),
          TS.ui.badge(`v${skill.current_version}`, 'neutral')),
        h('div', { class: 'panel-body stack' },
          TS.ui.kv([
            ['Measured health', healthLine(skill)],
            ['Overlaps', overlapLine(skill.overlaps)],
          ]),
          h('div', { class: 'row' }, h('span', { class: 'section-title grow', text: 'Your verdict' }), segment),
          mergeField,
          h('div', { class: 'field' },
            h('label', { class: 'field-label', for: 'stocktake-note', text: 'Note' }),
            note),
          h('div', { class: 'row' }, h('span', { class: 'grow' }), record))));
    },
  };

  TS.app.registerView(stocktake);
})();
