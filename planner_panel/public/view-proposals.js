/* view-proposals.js — the human's own skill proposal.
 *
 * Reads: nothing. The form is built from what the human types.
 * Writes: POST /api/skills/proposals/human — the whole skill document, filed
 *         pending through the panel's own function.
 *
 * Filing is not approving: the proposal waits in the
 * queue and is inert until the human approves it by the ordinary function on
 * the Skills tab. Nothing here drafts text for the human — a model must never
 * write a skill that reaches this form — so the document, front matter
 * included, is the human's own.
 *
 * The view is ``proposals``, not ``proposal``: the browser steps
 * (``proposal-open``, ``proposal-decided``) are about the Skills tab's
 * Proposals sub-view, and a view named ``proposal`` would make
 * ``resolve_view`` file those two clicks under this surface in the browser
 * proof. The title is the plain ``Proposals``, which is also the control the
 * browser proof names — a control checked as an exact frontend literal.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append } = TS.ui;

  const STAGES = ['test', 'implementation', 'report', 'docs'];
  const AUDIENCES = [
    { value: 'worker', label: 'For Workers', title: 'Injected into matching briefings below the binding rules' },
    { value: 'planner', label: 'For the Planner', title: 'Written to the volume TPH mounts read-only; global' },
  ];

  const proposals = {
    name: 'proposals',
    title: 'Proposals',
    subtitle: 'Write a skill yourself. It waits in the queue, inert, until you approve it on the Skills tab.',
    group: 'review',
    icon: 'edit',
    order: 4,

    init(section) {
      this.host = h('div', { class: 'stack' });
      append(section, [this.host]);
      this.render();
    },

    show() {
      this.render();
    },

    // The shell may open this view before its project list has arrived, so the
    // honest "No project" it drew must be repaired the moment one does.
    project() {
      this.render();
    },

    render() {
      const slug = TS.app.requireProject(this.host);
      if (!slug) return;

      let audience = 'worker';
      const name = h('input', { class: 'input mono', type: 'text', id: 'proposal-name', placeholder: 'kebab-case-name' });
      const text = h('textarea', { class: 'textarea mono', rows: 14, id: 'proposal-text' });
      const checked = new Set(['implementation']);
      const stageBoxes = h('div', { class: 'row-wrap' },
        STAGES.map((stage) => {
          const box = h('input', { type: 'checkbox', id: `proposal-stage-${stage}`, checked: checked.has(stage) });
          box.addEventListener('change', () => {
            if (box.checked) checked.add(stage); else checked.delete(stage);
          });
          return h('label', { class: 'check', for: `proposal-stage-${stage}` }, box, stage);
        }));
      const stageField = h('div', { class: 'field' },
        h('label', { class: 'field-label', text: 'Stages it applies to' }),
        stageBoxes,
        h('div', { class: 'field-hint', text: 'The text’s own front matter must declare exactly these Stage types.' }));
      const audienceSeg = TS.ui.segmented(AUDIENCES, audience, (value) => {
        audience = value;
        stageField.hidden = value !== 'worker';
      }, { small: true, label: 'Audience' });
      const result = h('div', {});

      const file = TS.ui.button('File the proposal', {
        kind: 'primary', icon: 'send',
        onClick: () => TS.ui.busy(file, async () => {
          const skill = name.value.trim();
          if (!skill) {
            TS.ui.toast('error', 'A proposal names its skill.');
            name.focus();
            return;
          }
          if (!text.value.trim()) {
            TS.ui.toast('error', 'A proposal carries the whole skill document.');
            text.focus();
            return;
          }
          const payload = {
            project: audience === 'planner' ? 'global' : slug,
            audience,
            name: skill,
            stages: audience === 'worker' ? [...checked] : [],
            body: text.value,
          };
          try {
            const answer = await TS.api.proposeHuman(payload);
            replace(result, TS.ui.notice('success', 'Filed, and waiting',
              `Proposal #${answer.proposal} is pending. It is inert until you approve it on the Skills tab.`));
            TS.ui.toast('success', `Proposal #${answer.proposal} filed.`);
          } catch (err) {
            replace(result, TS.ui.errorState(
              err.noRoute ? new TS.api.ApiError(0, `Filing a proposal is not available in this build.`) : err,
              'The proposal'));
          }
        }),
      });

      replace(this.host, [
        TS.ui.notice('neutral', null,
          'A plugin, a script or a skill that could load itself is refused by design: a proposal lives in the queue and nowhere TPH reads. What you write here reaches a Worker only as text in its briefing, below the binding rules.',
          'shield'),
        h('div', { class: 'panel' },
          h('div', { class: 'panel-body stack' },
            h('div', { class: 'row' }, h('span', { class: 'section-title grow', text: 'Who it is for' }), audienceSeg),
            h('div', { class: 'field' },
              h('label', { class: 'field-label', for: 'proposal-name', text: 'Skill name' }),
              name),
            stageField,
            h('div', { class: 'field' },
              h('label', { class: 'field-label', for: 'proposal-text', text: 'The skill document' }),
              text,
              h('div', { class: 'field-hint', text: 'Front matter with the same name, then the guidance itself. A credential-shaped value is refused.' }))),
          h('div', { class: 'panel-foot' }, file)),
        result,
      ]);
    },
  };

  TS.app.registerView(proposals);
})();
