/* view-workers.js — the review surface for worker bundles.
 *
 * A bundle is a multi-part decision: a Worker profile, its prompt, the skills it
 * would carry, and an endpoint it would prefer. A person reads it as one thing
 * here, with each part marked with what approval will do to it —
 *
 *   writes now              the profile and its prompt (through the one writer)
 *   waits for your approval each skill: filed as an ordinary pending skill
 *                           proposal, and inert until you approve that
 *   shown only              the endpoint preference: a deployment value that is
 *                           recorded as shown and written nowhere
 *
 * — and a unified diff against the nearest profile that already exists, so the
 * question "how is this different from what we have?" is answered before the
 * click.
 *
 * Reads:  GET /api/worker-proposals, GET /api/worker-proposals/<id>.
 * Writes: POST …/approve (with your edited prompt, if you edited it) and
 *         POST …/reject {"reason"} — both the human's own functions. Nothing here writes a file.
 *
 * The name's history and the softer human act: the detail's
 * `history` carries the deprecation and retirement rows — each act with its
 * reason, its actor and its time — and the one `control` the state allows:
 * `Deprecate` while an approved profile is active, `Un-deprecate` while it is
 * deprecated, and nothing at all while the bundle has decided nothing or the
 * name is retired. Writes: POST …/deprecate and …/undeprecate, each recording
 * its own row with its own reason; nothing writes a file.
 *
 * Every text a model wrote — the prompt, a skill's body — is shown with
 * TS.ui.untrusted and never rendered as Markdown. A control the
 * state does not allow is ABSENT, not disabled — a decided
 * bundle offers nothing left to decide.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt } = TS.ui;

  /* The three outcomes are the route's own words; this file
   * renders them and never computes them. */
  const OUTCOME_TONE = {
    'writes now': 'success',
    'waits for your approval': 'warning',
    'shown only': 'neutral',
  };
  const PART_LABEL = {
    profile: 'Profile',
    prompt: 'Prompt',
    skill: 'Skill',
    endpoint: 'Endpoint preference',
  };
  const STATE_TONE = {
    pending: ['Pending', 'warning'],
    approved: ['Approved', 'success'],
    rejected: ['Rejected', 'danger'],
    withdrawn: ['Withdrawn', 'neutral'],
  };

  function stateBadge(state) {
    const [label, tone] = STATE_TONE[state] || [state, 'neutral'];
    return TS.ui.badge(label, tone);
  }

  function outcomeBadge(outcome) {
    return TS.ui.badge(outcome, OUTCOME_TONE[outcome] || 'neutral');
  }

  function fieldsView(fields) {
    const rows = [
      ['Name', fields.name],
      ['Project', fields.scope],
      ['Stage type', fields.stage],
      ['Serves', (fields.stages || []).join(', ')],
      ['Tools', (fields.allowed_tools || []).join(', ')],
      ['Turns', String(fields.max_turns)],
      ['Timeout', `${fields.timeout} s`],
    ];
    return TS.ui.kv(rows);
  }

  const workers = {
    name: 'workers',
    title: 'Worker proposals',
    subtitle: 'A proposed Worker profile, its prompt and its skills — what approval writes, what waits, and what is only shown.',
    group: 'review',
    icon: 'user',
    order: 6,

    data: { bundles: null },
    error: null,
    bundleId: null,

    init(section) {
      this.host = h('div', { class: 'stack' });
      append(section, [this.host]);
    },

    show(parts) {
      this.select(parts);
      this.load();
    },

    route(parts) {
      this.select(parts);
      if (this.data.bundles) this.render();
      else this.load();
    },

    select(parts) {
      this.bundleId = parts && parts[0] ? Number(parts[0]) : null;
    },

    async load() {
      if (!this.data.bundles) replace(this.host, TS.ui.skeletons('row', 5));
      try {
        const answer = await TS.api.workerProposals();
        this.data.bundles = answer.bundles || [];
        this.error = null;
      } catch (err) {
        this.error = err;
      }
      this.render();
    },

    render() {
      if (this.error) {
        replace(this.host, TS.ui.errorState(this.error, 'The worker bundles', () => this.load()));
        return;
      }
      const list = this.data.bundles || [];
      const pending = list.filter((b) => b.state === 'pending').length;
      TS.app.setCount('workers', pending, pending > 0);

      if (!list.length) {
        replace(this.host, TS.ui.empty({
          icon: 'user',
          title: 'No worker bundles',
          text: 'The Planner files one when you ask it for a specialist. It waits here, inert, until you approve or reject it.',
        }));
        return;
      }

      if (!this.bundleId || !list.some((b) => b.id === this.bundleId)) {
        this.bundleId = list[0].id;
        history.replaceState(null, '', `#/workers/${this.bundleId}`);
      }

      const listEl = h('div', { class: 'split-list', role: 'list' },
        list.map((b) => h('a', {
          class: 'list-item', role: 'listitem', href: `#/workers/${b.id}`,
          'aria-current': String(b.id === this.bundleId),
        },
          h('div', { class: 'list-item-top' },
            h('span', { class: 'list-item-title mono truncate', text: b.name }),
            h('span', { class: 'grow' }),
            stateBadge(b.state)),
          h('div', { class: 'list-item-meta' },
            TS.ui.chip(b.scope),
            (b.stages || []).map((stage) => TS.ui.chip(stage, 'mono')),
            TS.ui.chip(`${b.skills} skill${b.skills === 1 ? '' : 's'}`),
            h('span', { text: fmt.ago(b.provenance.filed_at) })))));

      this.detail = h('div', { class: 'stack' }, TS.ui.skeletons('row', 6));
      replace(this.host, h('div', { class: 'split' }, listEl, this.detail));
      this.loadBundle(this.bundleId);
    },

    async loadBundle(id) {
      try {
        const answer = await TS.api.workerProposal(id);
        if (this.bundleId !== id) return;
        this.renderBundle(answer);
      } catch (err) {
        if (this.bundleId !== id) return;
        replace(this.detail, TS.ui.errorState(err, 'The worker bundle', () => this.loadBundle(id)));
      }
    },

    renderBundle(answer) {
      const b = answer.bundle;
      const provenance = b.provenance || {};
      const session = provenance.session
        ? ` in the Planner session “${provenance.session_title || provenance.session}”`
        : ' through the board’s MCP door, which records no Planner session';
      const head = h('div', { class: 'panel-head' },
        icon('user'),
        h('div', { class: 'stack-s grow' },
          h('div', { class: 'row-wrap' },
            h('span', { class: 'panel-title mono', text: b.name }),
            stateBadge(b.state),
            TS.ui.chip(b.scope),
            (b.stages || []).map((stage) => TS.ui.chip(stage, 'mono'))),
          h('span', { class: 'panel-sub',
                      text: `Filed ${fmt.ago(provenance.filed_at)} by ${provenance.filed_by || 'the Planner'}${session}.` })));

      const history = answer.history || {
        deprecated: false, retired: false, deprecations: [], retirements: [],
        control: null,
      };
      const refusals = answer.refusals || [];

      /* The named refusals. A bundle the filing rules refuse cannot be
       * approved — the route answers 409 in the same words — so the decision
       * controls are absent and the refusal is what the person reads. */
      const refused = refusals.length
        ? TS.ui.notice('danger', 'This bundle cannot be approved',
            h('div', { class: 'stack-s' },
              h('div', { text: 'The filing rules refuse it by name; the sentence is the validator’s own:' }),
              h('ul', {}, refusals.map((said) => h('li', { text: said })))))
        : null;

      const decided = b.state === 'rejected'
        ? TS.ui.notice('danger', 'Rejected', b.decision && b.decision.reason
          ? b.decision.reason
          : 'It was rejected, and its reason is not on the row.')
        : b.state === 'approved'
          ? TS.ui.notice('success', 'Approved',
            'Its profile and prompt were written, and each skill it carried is waiting on the Skills tab for its own approval.')
          : b.state === 'withdrawn'
            ? TS.ui.notice('neutral', 'Withdrawn', 'The Planner withdrew it before you decided.')
            : null;

      const parts = h('div', { class: 'stack' },
        (answer.parts || []).map((part) => this.part(part)));

      const diff = answer.nearest
        ? h('div', { class: 'stack-s' },
            h('h3', { class: 'section-title',
                      text: `Against ${answer.nearest.name}, the nearest ${answer.nearest.stage} profile` }),
            answer.diff ? TS.ui.diffView(answer.diff)
              : TS.ui.notice('neutral', null, 'The two are identical on every field a bundle decides.'))
        : TS.ui.notice('neutral', null,
            'No profile of this Stage type exists yet, so there is nothing to compare it with.');

      /* The one control the state allows is the route's own answer
       * (`history.control`), and it is ABSENT when the state allows none —
       * never a greyed button. The decisions a pending bundle
       * owes are the usual three, unchanged, except that a refused bundle offers
       * only its refusal: approval cannot succeed. */
      const decisionControls = b.state === 'pending' && !refusals.length
        ? h('div', { class: 'proposal-actions grow' },
            TS.ui.button('Approve', {
              kind: 'primary', icon: 'check', onClick: () => this.approve(b),
            }),
            TS.ui.button('Edit, then approve', {
              icon: 'edit', onClick: () => this.editThenApprove(b),
            }),
            h('span', { class: 'grow' }),
            TS.ui.button('Reject', { kind: 'danger', icon: 'x',
                                     onClick: () => this.reject(b) }))
        : null;
      const rejection = b.state === 'pending' && refusals.length
        ? h('div', { class: 'proposal-actions grow' },
            h('span', { class: 'grow' }),
            TS.ui.button('Reject', { kind: 'danger', icon: 'x',
                                     onClick: () => this.reject(b) }))
        : null;
      const deprecation = history.control === 'deprecate'
        ? h('div', { class: 'proposal-actions grow' },
            h('span', { class: 'grow' }),
            TS.ui.button('Deprecate', {
              kind: 'danger', icon: 'ban', onClick: () => this.deprecate(b),
            }))
        : history.control === 'undeprecate'
          ? h('div', { class: 'proposal-actions grow' },
              h('span', { class: 'grow' }),
              TS.ui.button('Un-deprecate', {
                icon: 'check', onClick: () => this.undeprecate(b),
              }))
          : null;
      const actions = decisionControls || rejection || deprecation;

      replace(this.detail,
        h('div', { class: 'panel' },
          head,
          h('div', { class: 'panel-body stack' },
            refused,
            decided,
            TS.ui.notice('neutral', null,
              'A bundle is a proposal and not an authority: it grants no tool, no path and no limit. Approving writes the profile and the prompt; each skill still waits for its own approval, and the endpoint preference is never written.',
              'shield'),
            h('h3', { class: 'section-title', text: 'What approval does, part by part' }),
            parts,
            h('h3', { class: 'section-title', text: 'What already holds this name' }),
            this.historyView(history),
            h('h3', { class: 'section-title', text: 'How it differs' }),
            diff),
          actions ? h('div', { class: 'panel-foot' }, actions) : null));
    },

    /**
     * The name's deprecation and retirement history, and what it means.
     *
     * Deprecation is the softer act — the plans that exist keep running and a
     * new plan may not name the profile — and it is reversible; a retirement is
     * the permanent act and is reported beside it, never folded into it.
     * Each row is one recorded human act with its reason and its actor, and the
     * newest row of each is the state. A name with no history says so rather
     * than showing an empty space a person has to interpret.
     */
    historyView(history) {
      const rows = [];
      for (const row of history.retirements || []) {
        rows.push(['Retirement', row.retired ? 'recorded' : 'withdrawn',
                   row.reason, row.actor, row.at]);
      }
      for (const row of history.deprecations || []) {
        rows.push(['Deprecation', row.deprecated ? 'recorded' : 'withdrawn',
                   row.reason, row.actor, row.at]);
      }
      if (!rows.length) {
        return TS.ui.notice('neutral', null,
          'No deprecation and no retirement: this name is held by a profile that is in use, and a new plan may name it.');
      }
      const list = h('div', { class: 'stack-s' },
        rows.map(([act, state, reason, actor, at]) => h('div', { class: 'section' },
          h('div', { class: 'row-wrap' },
            h('b', { text: act }),
            TS.ui.badge(state, act === 'Retirement' ? 'danger' : 'warning'),
            h('span', { class: 'grow' }),
            h('span', { class: 'muted', text: `${actor || 'panel'} · ${fmt.ago(at)}` })),
          h('div', { text: reason || 'No reason is on the row.' }))));
      const meaning = history.retired
        ? 'This name is retired. A new plan may not name it; the plans already filed keep running, and a retirement is not reversed from here.'
        : history.deprecated
          ? 'This name is deprecated: the plans that exist keep running and a new plan may not name it. Un-deprecating records its own row and makes the name nameable again.'
          : 'This name is active again: the newest act restored it, and the history keeps both rows.';
      return h('div', { class: 'stack-s' }, TS.ui.notice('neutral', null, meaning), list);
    },

    part(part) {
      const head = h('div', { class: 'row-wrap' },
        icon(part.part === 'skill' ? 'skills' : part.part === 'endpoint' ? 'link' : part.part === 'prompt' ? 'edit' : 'user'),
        h('b', { text: part.part === 'skill' ? `Skill ${part.name}` : PART_LABEL[part.part] || part.part }),
        outcomeBadge(part.outcome),
        part.part === 'skill'
          ? (part.stages || []).map((stage) => TS.ui.chip(stage, 'mono'))
          : null);

      let body = null;
      if (part.part === 'profile') {
        body = fieldsView(part.fields || {});
      } else if (part.part === 'prompt') {
        body = TS.ui.untrusted(part.text, 'The prompt — written by the Planner, shown as plain text');
      } else if (part.part === 'skill') {
        body = TS.ui.untrusted(part.text, `Skill ${part.name} — written by the Planner, shown as plain text`);
      } else if (part.part === 'endpoint') {
        body = h('div', { class: 'row-wrap' },
          part.preference
            ? TS.ui.chip(part.preference, 'chip-accent')
            : h('span', { class: 'muted',
                          text: 'none was asked for — and no endpoint is written either way' }),
          h('span', { class: 'muted', text: 'Shown because it is what the Planner would prefer; an endpoint is a deployment value.' }));
      }
      return h('div', { class: 'section' }, head, body);
    },

    async act(run, success, button) {
      const call = async () => {
        try {
          const answer = await run();
          TS.ui.toast('success', typeof success === 'function' ? success(answer) : success);
          await this.load();
        } catch (err) {
          TS.ui.toast('error', err.noRoute
            ? `Approving a bundle is not available in this build.`
            : err.message || String(err));
        }
      };
      if (button) await TS.ui.busy(button, call);
      else await call();
    },

    async approve(b, promptText) {
      const where = promptText === undefined
        ? 'It writes the profile and the prompt, and files each skill as a pending skill proposal.'
        : 'It writes the profile and the prompt you edited, and files each skill as a pending skill proposal.';
      const ok = await TS.ui.confirm({
        title: `Approve ${b.name}?`,
        icon: 'check',
        tone: 'success',
        body: h('div', { class: 'stack-s' },
          h('p', { text: where }),
          h('p', { text: 'The endpoint preference is shown and not written, and no skill loads until you approve it on the Skills tab.' })),
        confirm: { label: 'Approve' },
      });
      if (!ok) return;
      await this.act(() => TS.api.approveWorkerBundle(b.id, promptText),
        (answer) => `${b.name} approved — ${answer.profile} and ${answer.prompt} written.`);
    },

    async editThenApprove(b) {
      const answer = await TS.ui.dialog({
        title: `Edit the prompt, then approve ${b.name}?`,
        icon: 'edit',
        tone: 'success',
        body: 'The text you approve is the text that is written. It is validated again, so a prompt over the cap is refused.',
        fields: [{
          name: 'prompt_text', label: 'The prompt', type: 'textarea',
          mono: true, rows: 16, required: true, value: b.prompt_text,
        }],
        confirm: { label: 'Approve the edited prompt' },
      });
      if (!answer) return;
      await this.approve(b, answer.prompt_text);
    },

    async reject(b) {
      const answer = await TS.ui.dialog({
        title: `Reject ${b.name}?`,
        icon: 'x',
        tone: 'danger',
        body: 'The reason is stored on the row and shown here to whoever reads it next. A refusal writes no file.',
        fields: [{
          name: 'reason', label: 'Reason', type: 'textarea', required: true, rows: 3,
          placeholder: 'What is wrong with it — this is what the next reader sees',
        }],
        confirm: { label: 'Reject', tone: 'danger-solid' },
      });
      if (!answer) return;
      await this.act(() => TS.api.rejectWorkerBundle(b.id, answer.reason),
        `${b.name} rejected.`);
    },

    /**
     * Deprecate the profile this approved bundle wrote.
     *
     * The softer act: the plans that exist keep running and a new plan may not
     * name it. It records its own row with the reason and the actor; it writes
     * no file and moves no Task. Absent unless the route said the state
     * allows it.
     */
    async deprecate(b) {
      const answer = await TS.ui.dialog({
        title: `Deprecate ${b.name}?`,
        icon: 'ban',
        tone: 'danger',
        body: 'The plans that already exist keep running; a new plan may not name this profile. The reason is recorded with the act and shown in the name’s history. This is not a retirement: un-deprecating is its own recorded act, and nothing is deleted.',
        fields: [{
          name: 'reason', label: 'Reason', type: 'textarea', required: true, rows: 3,
          placeholder: 'Why is it being replaced — this is what the next reader sees',
        }],
        confirm: { label: 'Deprecate', tone: 'danger-solid' },
      });
      if (!answer) return;
      await this.act(() => TS.api.deprecateWorker(b.id, answer.reason),
        `${b.name} deprecated — the plans already filed keep running.`);
    },

    /**
     * Un-deprecate, as its own recorded row with its own reason.
     *
     * It makes the name nameable by a new plan again; the deprecation row is
     * not edited, so the history keeps both acts.
     */
    async undeprecate(b) {
      const answer = await TS.ui.dialog({
        title: `Un-deprecate ${b.name}?`,
        icon: 'check',
        tone: 'success',
        body: 'A new plan may name it again. This act is recorded with its own reason and its own row; the deprecation that preceded it stays in the history.',
        fields: [{
          name: 'reason', label: 'Reason', type: 'textarea', required: true, rows: 3,
          placeholder: 'Why is it nameable again',
        }],
        confirm: { label: 'Un-deprecate' },
      });
      if (!answer) return;
      await this.act(() => TS.api.undeprecateWorker(b.id, answer.reason),
        `${b.name} un-deprecated — a new plan may name it again.`);
    },
  };

  TS.app.registerView(workers);
})();
