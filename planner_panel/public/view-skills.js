/* view-skills.js — skill review: suggestions with their evidence, proposals with
 * their validation and a diff, approve / edit then approve / reject with a reason,
 * approved skills with their versions and retire, suppressed signatures and reopen.
 *
 * Reads: GET /api/skills/suggestions?project=, /api/skills/proposals?project=,
 *        /api/skills/proposals/<id>, /api/skills.
 * Writes: approve, reject, retire, dismiss, reopen (all human functions).
 *
 * Every text a model wrote — proposal bodies, Failure Report excerpts, the Planner's
 * observations — is shown as plain text and labelled; nothing is rendered as Markdown.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, clear, replace, append, fmt } = TS.ui;

  // The injected-size cap per project and Stage (agentctl/skills.py,
  // 0034_skill_caps.sql). An approval past it is reported, never refused.
  const CAP_BYTES = 32768;
  const TABS = [
    { key: 'suggestions', label: 'Suggestions' },
    { key: 'proposals', label: 'Proposals' },
    { key: 'approved', label: 'Approved' },
    { key: 'suppressed', label: 'Suppressed' },
  ];
  const KIND = {
    gate_repeat: { label: 'Repeated gate failure', icon: 'requeue' },
    retry_lesson: { label: 'Retry lesson', icon: 'bulb' },
    planner: { label: 'Planner observation', icon: 'planning' },
    human: { label: 'Your suggestion', icon: 'user' },
    missing_program: { label: 'Missing program', icon: 'alert' },
  };
  const PSTATE = {
    pending: ['Pending', 'warning'],
    approved: ['Approved', 'success'],
    rejected: ['Rejected', 'danger'],
    superseded: ['Superseded', 'neutral'],
    open: ['Open', 'warning'],
    proposed: ['Drafted', 'accent'],
    dismissed: ['Dismissed', 'neutral'],
  };

  function stateBadge(s) {
    const [label, tone] = PSTATE[s] || [s, 'neutral'];
    return TS.ui.badge(label, tone);
  }

  function scopeChip(project) {
    return project ? TS.ui.chip(project, '', { title: 'Scoped to this project' }) : TS.ui.chip('global', 'chip-accent', { title: 'Every project' });
  }

  function frontMatter(text, key) {
    const m = /^---\r?\n([\s\S]*?)\r?\n---/.exec(text || '');
    if (!m) return null;
    const line = m[1].split(/\r?\n/).find((l) => l.startsWith(key + ':'));
    return line ? line.slice(key.length + 1).trim().replace(/^["']|["']$/g, '') : null;
  }

  const skills = {
    name: 'skills',
    title: 'Skills',
    subtitle: 'Guidance the system proposes and you approve. A skill is text; it grants nothing.',
    group: 'review',
    icon: 'skills',
    order: 1,

    tab: 'suggestions',
    proposalId: null,
    data: { suggestions: null, suppressions: null, proposals: null, skills: null },
    errors: {},

    init(section) {
      this.subnav = h('nav', { class: 'subnav', 'aria-label': 'Skills' });
      this.tabEls = {};
      for (const t of TABS) {
        const count = h('span', { class: 'count' });
        const a = h('a', { class: 'subnav-item', href: `#/skills/${t.key}` }, t.label, count);
        this.tabEls[t.key] = { a, count };
        this.subnav.appendChild(a);
      }
      this.host = h('div', { class: 'stack' });
      append(section, [this.subnav, this.host]);
    },

    show(parts) {
      this.select(parts);
      this.load();
    },

    route(parts) {
      this.select(parts);
      if (this.hasData()) this.render();
      else this.load();
    },

    select(parts) {
      const tab = TABS.some((t) => t.key === parts[0]) ? parts[0] : 'suggestions';
      this.tab = tab;
      this.proposalId = tab === 'proposals' && parts[1] ? Number(parts[1]) : null;
      for (const t of TABS) {
        if (t.key === tab) this.tabEls[t.key].a.setAttribute('aria-current', 'page');
        else this.tabEls[t.key].a.removeAttribute('aria-current');
      }
    },

    project() {
      this.data = { suggestions: null, suppressions: null, proposals: null, skills: null };
      this.load();
    },

    async load() {
      const slug = TS.app.requireProject(this.host);
      if (!slug) return;
      if (!this.hasData()) replace(this.host, TS.ui.skeletons('row', 5));
      const results = await Promise.allSettled([
        TS.api.suggestions(slug),
        TS.api.proposals(slug),
        TS.api.skills(),
      ]);
      if (TS.app.project() !== slug) return;
      const [sug, prop, sk] = results;
      this.errors = {};
      if (sug.status === 'fulfilled') {
        this.data.suggestions = sug.value.suggestions || [];
        this.data.suppressions = sug.value.suppressions || [];
      } else this.errors.suggestions = sug.reason;
      if (prop.status === 'fulfilled') this.data.proposals = prop.value.proposals || [];
      else this.errors.proposals = prop.reason;
      if (sk.status === 'fulfilled') this.data.skills = sk.value.skills || [];
      else this.errors.skills = sk.reason;
      this.renderCounts();
      this.render();
    },

    hasData() {
      return this.data.suggestions || this.data.proposals || this.data.skills;
    },

    renderCounts() {
      const d = this.data;
      const open = (d.suggestions || []).filter((s) => s.state === 'open').length;
      const pending = (d.proposals || []).filter((p) => p.state === 'pending').length;
      const active = (d.skills || []).filter((s) => s.active).length;
      const suppressed = (d.suppressions || []).length;
      const set = (key, n, attn) => {
        this.tabEls[key].count.textContent = n ? String(n) : '0';
        this.tabEls[key].count.classList.toggle('attn', !!attn && n > 0);
      };
      set('suggestions', open, false);
      set('proposals', pending, true);
      set('approved', active, false);
      set('suppressed', suppressed, false);
      TS.app.setCount('skills', pending, pending > 0);
    },

    render() {
      const err = this.errors[this.tab === 'approved' ? 'skills' : this.tab === 'suppressed' ? 'suggestions' : this.tab];
      if (err) {
        replace(this.host, TS.ui.errorState(err, 'Skill review', () => this.load()));
        return;
      }
      if (this.tab === 'suggestions') this.renderSuggestions();
      else if (this.tab === 'proposals') this.renderProposals();
      else if (this.tab === 'approved') this.renderApproved();
      else this.renderSuppressed();
    },

    /* -------------------------------------------------------- suggestions */

    renderSuggestions() {
      const list = this.data.suggestions || [];
      const open = list.filter((s) => s.state === 'open');
      const earlier = list.filter((s) => s.state !== 'open');
      const intro = TS.ui.notice('neutral', null, h('span', {},
        'The builder raises a suggestion when a failure repeats (three attempts across two Tasks in thirty days), and when Workers keep calling a program the Sandbox does not have (at the same counts); you raise one from any Task or attempt; the Planner records its own with a proposal. To turn one into a skill, ',
        h('a', { href: '#/planning', text: 'ask the Planner' }), ' to draft it — nothing drafts on its own.'), 'info');
      const blocks = [intro];
      if (!open.length) {
        blocks.push(TS.ui.empty({ icon: 'bulb', title: 'No open suggestions', text: 'When a pattern repeats, it shows up here with its evidence.' }));
      } else {
        blocks.push(h('div', { class: 'stack' }, open.map((s) => this.suggestionCard(s))));
      }
      if (earlier.length) {
        blocks.push(h('details', {},
          h('summary', { class: 'section-title', text: `Earlier (${earlier.length})` }),
          h('div', { class: 'stack', style: { 'margin-top': '12px' } }, earlier.map((s) => this.suggestionCard(s)))));
      }
      replace(this.host, blocks);
    },

    suggestionCard(s) {
      const kind = KIND[s.kind] || { label: s.kind, icon: 'info' };
      // A missing program asks for no Skill: the suggestion installs nothing,
      // and the owner adds the program to the project's overlay image himself.
      const missing = s.kind === 'missing_program';
      const program = missing && s.evidence && s.evidence.program ? s.evidence.program : 'the program';
      const request = `Please draft a ${s.audience} skill for suggestion #${s.id}${s.project ? ` in ${s.project}` : ''} — ${s.signature}. Read its evidence and every rejection with skill_suggestions first.`;
      return h('div', { class: 'suggestion' },
        h('div', { class: 'suggestion-head' },
          h('div', { class: 'stack-s grow' },
            h('div', { class: 'row-wrap' },
              icon(kind.icon),
              h('b', { text: kind.label }),
              h('span', { class: 'id', text: `#${s.id}` }),
              stateBadge(s.state),
              TS.ui.chip(missing ? 'Overlay image' : s.audience === 'planner' ? 'Planner skill' : 'Worker skill'),
              scopeChip(s.scope === 'global' ? null : s.project),
              s.occurrences > 1 ? TS.ui.chip(`×${s.occurrences}`, 'chip-warn', { title: 'Occurrences of this signature' }) : null),
            h('div', { class: 'muted', text: `Raised ${fmt.ago(s.created_at)} by ${s.raised_by || 'the builder'}${s.updated_at && s.updated_at !== s.created_at ? ` · last seen ${fmt.ago(s.updated_at)}` : ''}` }))),
        h('code', { class: 'signature', text: s.signature }),
        evidenceView(s.evidence, s.kind),
        s.state === 'dismissed' && s.reason ? TS.ui.notice('neutral', 'Dismissed', s.reason) : null,
        missing && s.state === 'open' ? TS.ui.notice('neutral', 'What you do',
          `This suggestion installs nothing. If Workers should have ${program}, add it to this project's overlay image yourself (the Dockerfile its project file names as worker_image), then dismiss this suggestion. A project whose worker_image is null runs on the base image and has no overlay yet: write a Dockerfile that starts FROM tomsquad-worker-base:1 and installs the program, as docker/worker/overlays/example.Dockerfile does, and name it as worker_image in the project file.`, 'info') : null,
        missing && s.state === 'open' ? h('div', { class: 'row-wrap' },
          h('span', { class: 'grow' }),
          TS.ui.button('Dismiss', { small: true, kind: 'ghost', icon: 'x', onClick: () => this.dismiss(s) })) : null,
        !missing && s.state === 'open' ? h('div', { class: 'row-wrap' },
          TS.ui.button('Copy request for the Planner', { small: true, icon: 'copy', onClick: () => TS.ui.copyText(request) }),
          h('a', { class: 'btn btn-sm btn-ghost', href: '#/planning' }, icon('planning'), 'Open Planning'),
          h('span', { class: 'grow' }),
          TS.ui.button('Dismiss', { small: true, kind: 'ghost', icon: 'x', onClick: () => this.dismiss(s) })) : null);
    },

    async dismiss(s) {
      const missing = s.kind === 'missing_program';
      const v = await TS.ui.dialog({
        title: `Dismiss suggestion #${s.id}?`,
        icon: 'x',
        tone: 'warning',
        body: missing
          ? 'It stays in the history with your reason, and this program is not suggested again for this project until you reopen its signature under Suppressed.'
          : 'It stays in the history with your reason. The same pattern can be raised again later.',
        fields: [{ name: 'reason', label: 'Reason', type: 'textarea', required: true, rows: 3, placeholder: missing ? 'Added to the overlay image, or why Workers do not need it' : 'Why this is not worth a skill' }],
        confirm: { label: 'Dismiss' },
      });
      if (!v) return;
      await this.act(() => TS.api.dismiss(s.id, v.reason), `Suggestion #${s.id} dismissed.`);
    },

    /* -------------------------------------------------------- proposals */

    renderProposals() {
      const list = (this.data.proposals || []).slice().sort((a, b) =>
        (a.state === 'pending' ? 0 : 1) - (b.state === 'pending' ? 0 : 1) || String(b.created_at).localeCompare(String(a.created_at)));
      if (!list.length) {
        replace(this.host, TS.ui.empty({
          icon: 'skills', title: 'No proposals',
          text: 'The Planner files a proposal when you ask it to draft a skill. It waits here for your decision and loads nowhere until you approve it.',
        }));
        return;
      }
      if (!this.proposalId || !list.some((p) => p.id === this.proposalId)) {
        const first = list[0];
        history.replaceState(null, '', `#/skills/proposals/${first.id}`);
        this.proposalId = first.id;
      }
      const listEl = h('div', { class: 'split-list', role: 'list' }, list.map((p) => h('a', {
        class: 'list-item', role: 'listitem', href: `#/skills/proposals/${p.id}`,
        'aria-current': String(p.id === this.proposalId),
      },
        h('div', { class: 'list-item-top' },
          h('span', { class: 'list-item-title mono truncate', text: p.name }),
          h('span', { class: 'grow' }),
          stateBadge(p.state)),
        h('div', { class: 'list-item-meta' },
          p.state === 'pending' ? TS.ui.chip(p.skill_id ? 'update' : 'new', p.skill_id ? '' : 'chip-ok') : null,
          TS.ui.chip(p.audience),
          scopeChip(p.project),
          h('span', { text: fmt.ago(p.created_at) })))));
      this.detail = h('div', { class: 'stack' }, TS.ui.skeletons('row', 6));
      replace(this.host, h('div', { class: 'split' }, listEl, this.detail));
      this.loadProposal(this.proposalId);
    },

    async loadProposal(id) {
      try {
        const data = await TS.api.proposal(id);
        if (this.proposalId !== id) return;
        this.renderProposal(data);
      } catch (err) {
        if (this.proposalId !== id) return;
        replace(this.detail, TS.ui.errorState(err, 'The proposal', () => this.loadProposal(id)));
      }
    },

    renderProposal(data) {
      const p = data.proposal;
      const bytes = fmt.utf8Bytes(p.body);
      const description = frontMatter(p.body, 'description');
      const isUpdate = !!data.diff;
      const panelHead = h('div', { class: 'panel-head' },
        icon('skills'),
        h('div', { class: 'stack-s grow' },
          h('div', { class: 'row-wrap' },
            h('span', { class: 'panel-title mono', text: p.name }),
            stateBadge(p.state),
            TS.ui.chip(p.audience === 'planner' ? 'Planner skill' : 'Worker skill'),
            scopeChip(p.project),
            (p.stages || []).map((s) => TS.ui.chip(s, 'mono'))),
          description ? h('span', { class: 'panel-sub', text: description }) : null));

      const facts = TS.ui.kv([
        ['Change', isUpdate ? `Update to version ${(data.current_version || 0) + 1}` : 'New skill'],
        ['Proposed', `${fmt.ago(p.created_at)} by ${p.proposed_by || 'planner'}`],
        ['Suggestion', p.suggestion_id ? h('a', { href: '#/skills/suggestions', text: `#${p.suggestion_id}` }) : '—'],
        p.state !== 'pending' ? ['Decided', `${p.decided_at ? fmt.ago(p.decided_at) : '—'}${p.decided_by ? ` by ${p.decided_by}` : ''}`] : [null, undefined],
      ].filter(([k]) => k));

      const validation = validationView(data.validation);
      const meter = p.audience === 'worker' ? capMeter(bytes, p, data.cap_warning) : null;

      // Changes / full text
      const contentHost = h('div', {});
      const views = [];
      if (isUpdate) views.push({ value: 'diff', label: 'Changes' });
      views.push({ value: 'text', label: 'Full text' });
      let mode = views[0].value;
      const showContent = () => replace(contentHost, mode === 'diff'
        ? TS.ui.diffView(data.diff)
        : TS.ui.untrusted(p.body, 'Proposed text — written by the Planner, shown as plain text'));
      const contentSeg = TS.ui.segmented(views, mode, (v) => { mode = v; showContent(); }, { small: true, label: 'Show' });
      showContent();

      const decided = p.state === 'rejected' && p.reason ? TS.ui.notice('danger', 'Rejected', p.reason)
        : p.state === 'approved' ? TS.ui.notice('success', 'Approved', 'The approved text is an immutable version; its sha256 is checked before every injection.')
          : p.state === 'superseded' ? TS.ui.notice('neutral', 'Superseded', 'A later approval for this skill replaced this proposal.') : null;

      const actions = p.state === 'pending' ? this.proposalActions(p, data, contentHost) : null;

      const evidence = data.evidence ? h('div', { class: 'stack-s' },
        h('h3', { class: 'section-title', text: 'Evidence' }),
        evidenceView(data.evidence)) : null;

      replace(this.detail,
        h('div', { class: 'panel' },
          panelHead,
          h('div', { class: 'panel-body stack' },
            decided,
            h('div', { class: 'two-col' }, facts, h('div', { class: 'stack' }, validation, meter)),
            h('div', { class: 'row' }, h('h3', { class: 'section-title grow', text: isUpdate ? 'What changes' : 'Text' }), contentSeg),
            contentHost,
            evidence),
          actions ? h('div', { class: 'panel-foot' }, actions) : null));
    },

    proposalActions(p, data, contentHost) {
      const valid = !data.validation || data.validation.ok;
      const approve = TS.ui.button('Approve', {
        kind: 'primary', icon: 'check', disabled: !valid,
        title: valid ? null : 'The text fails validation: edit it, or reject it',
        onClick: () => this.approve(p, undefined, approve),
      });
      const edit = TS.ui.button('Edit, then approve', {
        icon: 'edit',
        onClick: () => this.editThenApprove(p, contentHost),
      });
      const reject = TS.ui.button('Reject', { kind: 'danger', icon: 'x', onClick: () => this.reject(p) });
      return h('div', { class: 'proposal-actions grow' },
        approve, edit, h('span', { class: 'grow' }), reject);
    },

    async approve(p, body, btn) {
      const where = p.audience === 'planner'
        ? 'the Planner, through the read-only skill volume, from its next step'
        : `every ${(p.stages || []).join(', ') || ''} Worker of ${p.project || 'every project'} from its next attempt, below the binding rules`;
      const ok = await TS.ui.confirm({
        title: `Approve ${p.name}${body !== undefined ? ' as edited' : ''}?`,
        icon: 'check',
        tone: 'success',
        body: h('div', { class: 'stack-s' },
          h('p', { text: `It reaches ${where}.` }),
          h('p', { text: 'Approval creates an immutable version. A change later is a new proposal.' })),
        confirm: { label: 'Approve' },
      });
      if (!ok) return;
      const run = () => this.act(() => TS.api.approve(p.id, body),
        (res) => this.approved(p, res));
      if (btn) await TS.ui.busy(btn, run);
      else await run();
    },

    editThenApprove(p, contentHost) {
      const area = h('textarea', { class: 'textarea mono', rows: 18, 'aria-label': 'Edited skill text' });
      area.value = p.body;
      const counter = h('span', { class: 'muted' });
      const update = () => { counter.textContent = `${fmt.bytes(fmt.utf8Bytes(area.value))}${p.audience === 'worker' ? ` of the ${fmt.bytes(CAP_BYTES)} per-Stage cap` : ''}`; };
      area.addEventListener('input', update);
      update();
      const save = TS.ui.button('Approve the edited text', {
        kind: 'primary', icon: 'check',
        onClick: () => this.approve(p, area.value, save),
      });
      replace(contentHost, h('div', { class: 'stack-s' },
        h('p', { class: 'editor-note', text: 'Your edit is validated again and recorded as the text you approved.' }),
        area,
        h('div', { class: 'row' }, counter, h('span', { class: 'grow' }),
          TS.ui.button('Cancel editing', { kind: 'ghost', onClick: () => this.loadProposal(p.id) }), save)));
      area.focus();
    },

    async reject(p) {
      const v = await TS.ui.dialog({
        title: `Reject ${p.name}?`,
        icon: 'x',
        tone: 'danger',
        body: 'The reason is stored and shown to the Planner, and the suggestion’s signature and this name stay suppressed until you reopen them.',
        fields: [{ name: 'reason', label: 'Reason', type: 'textarea', required: true, rows: 3, placeholder: 'What is wrong with it — the Planner reads this' }],
        confirm: { label: 'Reject', tone: 'danger-solid' },
      });
      if (!v) return;
      await this.act(() => TS.api.reject(p.id, v.reason), `${p.name} rejected.`);
    },

    /* -------------------------------------------------------- approved */

    renderApproved() {
      const list = (this.data.skills || []).slice().sort((a, b) => (b.active - a.active) || a.name.localeCompare(b.name));
      const intro = TS.ui.notice('neutral', null,
        `Worker skills are injected into matching briefings below the binding rules, in name order up to ${fmt.bytes(CAP_BYTES)} per project and Stage; past that the approval says so and the briefing leaves the rest out. Planner skills are written to the volume TPH mounts read-only, rebuilt from these versions at every approval and every start.`,
        'info');
      if (!list.length) {
        replace(this.host, [intro, TS.ui.empty({ icon: 'skills', title: 'No approved skills yet' })]);
        return;
      }
      this.skillDetail = h('div', {});
      const tbl = TS.ui.table({
        columns: [
          { key: 'name', label: 'Skill', sort: true, render: (s) => h('div', {}, h('div', { class: 'cell-title mono', text: s.name }), description(s) ? h('div', { class: 'cell-sub', text: description(s) }) : null) },
          { key: 'audience', label: 'For', sort: true, render: (s) => TS.ui.chip(s.audience === 'planner' ? 'Planner' : 'Workers') },
          { key: 'project', label: 'Scope', render: (s) => scopeChip(s.project) },
          { key: 'stages', label: 'Stages', render: (s) => (s.stages || []).length ? h('span', { class: 'row-wrap' }, s.stages.map((x) => TS.ui.chip(x, 'mono'))) : '—' },
          { key: 'current_version', label: 'Version', num: true, sort: true, render: (s) => `v${s.current_version}` },
          { key: 'active', label: 'State', sort: true, render: (s) => s.active ? TS.ui.badge('Active', 'success') : TS.ui.badge('Retired', 'neutral') },
          { key: 'approved', label: 'Approved', num: true, render: (s) => { const v = current(s); return v ? fmt.ago(v.approved_at) : '—'; } },
        ],
        rows: list,
        rowKey: (s) => s.id,
        selected: this.skillId,
        onRow: (s) => {
          this.skillId = s.id;
          tbl.select(s.id);
          this.renderSkill(s, true);
        },
      });
      replace(this.host, [intro, tbl.el, this.skillDetail]);
      // A refresh keeps the skill that was open.
      const open = list.find((s) => s.id === this.skillId);
      if (open) this.renderSkill(open, false);
    },

    renderSkill(s, scroll) {
      const versions = (s.versions || []).slice().sort((a, b) => b.version - a.version);
      let shown = versions[0];
      const bodyHost = h('div', {});
      const showVersion = (v) => {
        shown = v;
        replace(bodyHost, TS.ui.codeBlock(v ? v.body : '', true));
      };
      const verSeg = TS.ui.segmented(versions.map((v) => ({ value: String(v.version), label: `v${v.version}` })), String(shown && shown.version),
        (val) => showVersion(versions.find((v) => String(v.version) === val)), { small: true, label: 'Version' });
      showVersion(shown);
      replace(this.skillDetail, h('div', { class: 'panel' },
        h('div', { class: 'panel-head' },
          h('span', { class: 'panel-title mono', text: s.name }),
          s.active ? TS.ui.badge('Active', 'success') : TS.ui.badge('Retired', 'neutral'),
          h('div', { class: 'panel-actions' },
            verSeg,
            s.active ? TS.ui.button('Retire', { small: true, kind: 'danger', icon: 'ban', onClick: () => this.retire(s) }) : null)),
        h('div', { class: 'panel-body stack' },
          !s.active && s.retired_reason ? TS.ui.notice('neutral', 'Retired', s.retired_reason) : null,
          TS.ui.table({
            compact: true,
            columns: [
              { key: 'version', label: 'Version', render: (v) => `v${v.version}` },
              { key: 'sha256', label: 'sha256', render: (v) => h('span', { class: 'mono', title: v.sha256, text: (v.sha256 || '').slice(0, 16) + '…' }) },
              { key: 'approved_by', label: 'Approved by' },
              { key: 'approved_at', label: 'When', render: (v) => fmt.dateTime(v.approved_at) },
            ],
            rows: versions,
          }).el,
          bodyHost)));
      if (scroll) this.skillDetail.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    },

    async retire(s) {
      const v = await TS.ui.dialog({
        title: `Retire ${s.name}?`,
        icon: 'ban',
        tone: 'danger',
        body: 'From the next attempt no Worker receives it, and the Planner volume is rebuilt without it. Its versions stay in the history.',
        fields: [{ name: 'reason', label: 'Reason', type: 'textarea', required: true, rows: 3 }],
        confirm: { label: 'Retire', tone: 'danger-solid' },
      });
      if (!v) return;
      await this.act(() => TS.api.retire(s.id, v.reason), `${s.name} retired.`);
    },

    /* -------------------------------------------------------- suppressed */

    renderSuppressed() {
      const list = this.data.suppressions || [];
      const intro = TS.ui.notice('neutral', null,
        'A rejection suppresses the suggestion’s signature and the rejected name, so neither the detector nor the Planner raises them again. Dismissing a missing-program suggestion keeps its signature here as well, so that program is not suggested again. Reopen one to allow it.',
        'info');
      replace(this.host, [intro, TS.ui.table({
        columns: [
          { key: 'key', label: 'Signature or name', render: (r) => h('code', { class: 'mono', text: r.key }) },
          { key: 'reason', label: 'Reason', render: (r) => h('span', { class: 'req-text', text: r.reason }) },
          { key: 'by', label: 'By' },
          { key: 'at', label: 'When', num: true, sort: true, render: (r) => fmt.ago(r.at) },
          { key: 'actions', label: '', render: (r) => TS.ui.button('Reopen', { small: true, icon: 'requeue', onClick: () => this.reopen(r) }) },
        ],
        rows: list,
        empty: TS.ui.empty({ icon: 'shield', title: 'Nothing suppressed', small: true }),
      }).el]);
    },

    async reopen(r) {
      const ok = await TS.ui.confirm({
        title: 'Reopen this signature?',
        icon: 'requeue',
        body: h('div', { class: 'stack-s' },
          h('code', { class: 'signature', text: r.key }),
          h('p', { text: 'The detector and the Planner may raise it again.' })),
        confirm: { label: 'Reopen' },
      });
      if (!ok) return;
      await this.act(() => TS.api.reopen(r.key), 'Reopened.');
    },

    /* -------------------------------------------------------- shared */

    /** The approval's toast — and the cap report, which is a warning, not a failure. */
    approved(p, res) {
      const text = `${p.name} approved${res && res.version ? ` as version ${res.version}` : ''}.`;
      if (res && res.warning) {
        // The approval happened; what it costs the next briefing is a second,
        // longer toast the human reads.
        setTimeout(() => TS.ui.toast('warning', 'Over the cap',
          { detail: res.warning.detail }), 0);
      }
      return text;
    },

    async act(fn, success) {
      try {
        const res = await fn();
        TS.ui.toast('success', typeof success === 'function' ? success(res) : success);
      } catch (err) {
        TS.ui.toast('error', err.noRoute ? `Skill decisions are not available in this build.` : err.message);
      }
      await this.load();
    },
  };

  function current(s) {
    return (s.versions || []).find((v) => v.version === s.current_version) || null;
  }

  function description(s) {
    const v = current(s);
    return v ? frontMatter(v.body, 'description') : null;
  }

  function validationView(v) {
    if (!v) return null;
    if (v.ok) {
      return h('div', { class: 'validation' },
        h('div', { class: 'validation-item ok' }, icon('circle-check'),
          h('span', { text: 'Passes validation: no credential-shaped text, no configured secret, a free name, only allowed keys.' })));
    }
    return h('div', { class: 'validation' },
      (v.errors || []).map((e) => h('div', { class: 'validation-item bad' }, icon('circle-x'), h('span', { text: e }))));
  }

  /** This text against the cap, and — when approving would cross it — what that costs. */
  function capMeter(bytes, p, forecast) {
    const pct = Math.min(100, Math.round((bytes / CAP_BYTES) * 100));
    const tone = pct > 90 ? 'var(--danger)' : pct > 66 ? 'var(--warning)' : 'var(--accent)';
    const warn = forecast
      ? h('div', { class: 'validation-item warning' }, icon('alert'),
          h('span', { text: `Approving this would cross the cap: ${forecast.detail}.` }))
      : null;
    return h('div', { class: 'cap-meter', title: 'An approval past the cap is reported and still approved; the briefing then injects in name order up to the cap and leaves the rest out.' },
      h('div', { class: 'cap-meter-top' }, h('span', { text: 'This text' }), h('span', { text: `${fmt.bytes(bytes)} of ${fmt.bytes(CAP_BYTES)}` })),
      h('div', { class: 'meter' }, h('div', { class: 'meter-fill', style: { width: pct + '%', '--c': tone } })),
      h('span', { class: 'field-hint', text: 'The cap covers every skill injected into one Stage of a project; the approval checks the total and reports it.' }),
      warn);
  }

  /** Evidence: facts first, then any model-written text, labelled. */
  function evidenceView(ev) {
    if (!ev) return null;
    const out = h('div', { class: 'stack-s' });
    const refs = [];
    // `tasks` and `attempts` are ids when they are lists (a person's own
    // suggestion names which attempts) and counts when they are numbers (the
    // detector records how many). A count is never drawn as an id.
    const ids = (many, one) => [].concat(Array.isArray(many) ? many : [], one ? [one] : []);
    if (ev.gate) refs.push(TS.ui.chip(`gate: ${ev.gate}`, 'mono'));
    // A missing program: the name the Sandbox's shell gave, and the Tasks it
    // was missing in (ids, listed apart from their count).
    if (ev.program) refs.push(TS.ui.chip(`program: ${ev.program}`, 'mono'));
    for (const t of ids(ev.tasks, ev.task)) refs.push(TS.ui.taskLink(t));
    for (const t of Array.isArray(ev.task_ids) ? ev.task_ids : []) refs.push(TS.ui.taskLink(t));
    const attempts = ids(ev.attempts, ev.attempt);
    if (attempts.length) refs.push(h('span', { text: `attempt${attempts.length > 1 ? 's' : ''} ${attempts.map((a) => '#' + a).join(', ')}` }));
    const counted = [];
    if (typeof ev.attempts === 'number') counted.push(fmt.plural(ev.attempts, 'attempt'));
    if (typeof ev.tasks === 'number') counted.push(fmt.plural(ev.tasks, 'Task'));
    if (counted.length) refs.push(h('span', { text: counted.join(' across ') }));
    if (refs.length) out.appendChild(h('div', { class: 'evidence-refs' }, h('span', { text: 'Evidence:' }), refs));
    if (ev.detail) out.appendChild(h('div', { class: 'tc-reason', text: ev.detail }));
    if (Array.isArray(ev.flags) && ev.flags.length) {
      out.appendChild(h('div', { class: 'evidence-refs' }, h('span', { text: 'The scan found:' }),
        ev.flags.map((f) => TS.ui.chip(String(f), 'chip-warn'))));
    }
    if (ev.note) {
      out.appendChild(h('div', { class: 'notice tone-neutral' }, icon('user'),
        h('div', { class: 'stack-s' }, h('div', { class: 'notice-title', text: 'Your note' }), h('div', { text: ev.note }))));
    }
    if (ev.observation) out.appendChild(TS.ui.untrusted(ev.observation, `${ev.label || 'Untrusted model text'} — the Planner's observation`));
    for (const x of ev.excerpts || []) {
      const item = typeof x === 'string' ? { text: x } : x || {};
      out.appendChild(h('details', {},
        h('summary', { class: 'muted', text: `Failure Report excerpt${item.attempt ? ` from attempt #${item.attempt}` : ''}` }),
        TS.ui.untrusted(item.text, item.label ? `${item.label} — shown as plain text` : null)));
    }
    // Anything this view does not know is shown, as plain text, rather than dropped.
    const KNOWN = ['gate', 'detail', 'tasks', 'task', 'attempts', 'attempt', 'note', 'observation', 'label', 'excerpts', 'program', 'task_ids', 'flags'];
    const rest = Object.keys(ev).filter((k) => !KNOWN.includes(k));
    if (rest.length) {
      const extra = {};
      for (const k of rest) extra[k] = ev[k];
      out.appendChild(h('details', {},
        h('summary', { class: 'muted', text: 'More evidence' }),
        TS.ui.codeBlock(JSON.stringify(extra, null, 2))));
    }
    return out;
  }

  TS.app.registerView(skills);
})();
