/* view-project-settings.js — one project's settings, and what agents proposed.
 *
 * Reads:  GET /api/projects/<slug>/settings — every setting of the catalog and the
 *         project file's own settable keys, each with its value, its default and
 *         the layer the value came from; the file's revision; the proposals waiting.
 * Writes: PUT /api/projects/<slug>/settings — one save for every changed setting,
 *         naming the revision it read. A stale save is a conflict the view shows
 *         and reloads from; it never overwrites a newer file.
 *         POST /api/settings/proposals/<id>/approve | reject — the human's decision
 *         on what an agent proposed. Approving is the write.
 *
 * The file is the source of truth and the server validates everything: this view
 * holds no rule of its own beyond turning a field into the value its kind names.
 * A proposal's reason is a model's text and is rendered through TS.ui.untrusted —
 * as text, never as markup. The engine's own gates are listed and have no control:
 * absence, not a disabled switch.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, replace, append } = TS.ui;

  const GROUP_LABELS = {
    project: ['Project', 'What this project may do and how much of it at once.'],
    retries: ['Retries', 'How many attempts a Worker position gets before the Task ends in a draft pull request.'],
    limits: ['Limits', 'Time and token bounds of one Task Execution.'],
    sandbox: ['Sandbox', 'The size of every Sandbox this project runs. The seal is not a setting.'],
    stages: ['Stages', 'Who works a Stage when a Task names nobody.'],
    roles: ['Workers', 'This project’s own bounds, model and guidance for each Worker it can run.'],
    gates: ['Gates', 'Which optional gates run, and the gates this project adds.'],
    messages: ['Messages', 'What Workers may say to each other through the Scheduler.'],
  };
  const SOURCE_TONE = { project: 'accent', deployment: 'info', default: 'neutral', profile: 'neutral' };
  const SOURCE_TEXT = {
    project: 'set by this project', deployment: 'deployment value',
    default: 'default', profile: 'the profile’s own',
  };

  function same(a, b) { return JSON.stringify(a) === JSON.stringify(b); }

  function shown(value) {
    if (value === null || value === undefined) return 'not set';
    if (typeof value === 'boolean') return value ? 'on' : 'off';
    if (Array.isArray(value)) return value.length ? JSON.stringify(value) : 'none';
    return String(value);
  }

  const view = {
    name: 'settings',
    title: 'Project settings',
    subtitle: 'Everything this project can tune, with the value in force and where it comes from. A save applies to the next Task the project claims.',
    group: 'settings',
    icon: 'layers',
    order: 0,

    data: null,
    pending: {},   // key -> the value the human chose (null removes the project's own)

    init(section) {
      this.host = h('div', { class: 'stack' });
      append(section, [this.host]);
    },

    show() { this.load(true); },
    project() { this.pending = {}; this.load(true); },

    async load(skeleton) {
      const slug = TS.app.project();
      if (!slug) {
        replace(this.host, TS.ui.empty({ icon: 'layers', title: 'No project selected',
          text: 'Choose a project in the selector above to see its settings.' }));
        return;
      }
      if (skeleton) replace(this.host, TS.ui.skeletons('card', 3));
      try {
        this.data = await TS.api.projectSettings(slug);
        this.pending = {};
        this.render();
      } catch (err) {
        replace(this.host, TS.ui.errorState(err, 'The project’s settings', () => this.load(true)));
      }
    },

    /** Record one field's value; a value equal to what is in force is no change. */
    change(row, value) {
      if (same(value, row.value)) delete this.pending[row.key];
      else this.pending[row.key] = value;
      this.renderSaveBar();
    },

    renderSaveBar() {
      if (this.data.file_missing) {
        // No file, so no save: absence, not a disabled button.
        replace(this.saveBar, TS.ui.notice('warning', 'This project has no project file',
          'It runs under the defaults shown below. Its settings can be changed once config/projects holds a file for it.'));
        return;
      }
      const keys = Object.keys(this.pending);
      const count = keys.length;
      const save = TS.ui.button(count ? `Save ${count} change${count === 1 ? '' : 's'}` : 'Nothing to save',
        { kind: 'primary', icon: 'check', disabled: !count, onClick: () => this.save(save) });
      save.id = 'ps-save';
      const discard = TS.ui.button('Discard', { disabled: !count, onClick: () => { this.pending = {}; this.render(); } });
      replace(this.saveBar,
        h('span', { class: count ? 'summary-line' : 'muted', text: count
          ? `Changed: ${keys.join(', ')}`
          : 'No unsaved changes.' }),
        h('span', { class: 'grow' }), discard, save);
    },

    async save(btn) {
      const slug = this.data.slug;
      try {
        const data = await TS.ui.busy(btn, () =>
          TS.api.saveProjectSettings(slug, this.data.revision, this.pending));
        this.data = data;
        this.pending = {};
        this.render();
        TS.ui.toast('success', data.applies || 'Saved.');
        // A model id nobody could check is saved and said, never silent.
        for (const warning of data.warnings || []) TS.ui.toast('warning', warning);
      } catch (err) {
        if (err.status === 409) {
          TS.ui.toast('error', 'The project file changed since this page read it. It was read again; repeat the change.');
          await this.load(false);
          return;
        }
        TS.ui.toast('error', err.noRoute ? `Project settings are not available in this build.` : err.message);
      }
    },

    /* ------------------------------------------------------------ one field */

    control(row) {
      const id = `ps-${row.key.replace(/[^a-z0-9]+/gi, '-')}`;
      const reset = Object.prototype.hasOwnProperty.call(this.pending, row.key)
        && this.pending[row.key] === null;
      // A value being reset shows what will answer afterwards: the default.
      const current = reset ? row.default
        : (Object.prototype.hasOwnProperty.call(this.pending, row.key)
          ? this.pending[row.key] : row.value);
      const set = (value) => this.change(row, value);
      const common = { id, 'aria-label': row.key };

      if (row.kind === 'bool') {
        const select = h('select', Object.assign({ class: 'select' }, common),
          h('option', { value: 'true', text: 'on' }), h('option', { value: 'false', text: 'off' }));
        select.value = String(Boolean(current));
        select.addEventListener('change', () => set(select.value === 'true'));
        return select;
      }
      if (row.kind === 'int') {
        const input = h('input', Object.assign({
          class: 'input', type: 'number', value: current === null || current === undefined ? '' : String(current),
          min: row.low === null ? null : String(row.low), max: row.high === null ? null : String(row.high),
          placeholder: row.nullable ? (row.source === 'profile' ? SOURCE_TEXT.profile : 'not set') : '',
        }, common));
        input.addEventListener('input', () => {
          const text = input.value.trim();
          set(text === '' ? null : Number(text));
        });
        return input;
      }
      if (row.kind === 'choice') {
        const select = h('select', Object.assign({ class: 'select' }, common),
          (row.choices || []).map((name) => h('option', { value: name, text: name })));
        select.value = current || row.default;
        select.addEventListener('change', () => set(select.value));
        return select;
      }
      if (row.kind === 'profile') {
        const select = h('select', Object.assign({ class: 'select' }, common),
          h('option', { value: '', text: 'the size’s own choice' }),
          (this.data.roles || []).map((name) => h('option', { value: name, text: name })));
        select.value = current || '';
        select.addEventListener('change', () => set(select.value || null));
        return select;
      }
      if (row.kind === 'text') {
        const area = h('textarea', Object.assign({ class: 'textarea', rows: '3',
          placeholder: 'Guidance this Worker reads below its binding rules. Empty means none.' }, common));
        area.value = current || '';
        area.addEventListener('input', () => set(area.value.trim() === '' ? null : area.value));
        return area;
      }
      if (row.kind === 'paths') {
        const area = h('textarea', Object.assign({ class: 'textarea mono', rows: '3',
          placeholder: 'One glob per line, such as package.json or migrations/' }, common));
        area.value = (current || []).join('\n');
        area.addEventListener('input', () =>
          set(area.value.split('\n').map((line) => line.trim()).filter(Boolean)));
        return area;
      }
      if (row.kind === 'checks') return this.checksEditor(row, current || []);
      // cpus, size, model: one line of text the server checks.
      const input = h('input', Object.assign({
        class: 'input mono', value: current === null || current === undefined ? '' : String(current),
        placeholder: row.nullable ? (row.source === 'profile' ? SOURCE_TEXT.profile : 'not set') : String(row.default === null ? '' : row.default),
      }, common));
      input.addEventListener('input', () => {
        const text = input.value.trim();
        set(text === '' ? (row.nullable ? null : '') : text);
      });
      return input;
    },

    /** The project's own gates: commands the Scheduler runs after a Stage. */
    checksEditor(row, checks) {
      const list = checks.map((item) => Object.assign({}, item));
      const host = h('div', { class: 'stack-s', id: 'ps-gates-checks' });
      const commit = () => this.change(row, list.map((item) => ({
        name: item.name, stage: item.stage, command: item.command, timeout: Number(item.timeout) || 300,
      })));
      const draw = () => {
        replace(host,
          list.length ? list.map((item, index) => {
            const field = (key, props) => {
              const input = h('input', Object.assign({ class: 'input mono', value: String(item[key] === undefined ? '' : item[key]),
                'aria-label': `gate ${index + 1} ${key}` }, props));
              input.addEventListener('input', () => { item[key] = input.value; commit(); });
              return input;
            };
            const stage = h('select', { class: 'select', 'aria-label': `gate ${index + 1} stage` },
              (this.data.check_stages || ['test', 'implementation']).map((name) => h('option', { value: name, text: `after ${name}` })));
            stage.value = item.stage;
            stage.addEventListener('change', () => { item.stage = stage.value; commit(); });
            return h('div', { class: 'check-row' },
              field('name', { placeholder: 'lint' }), stage,
              field('command', { placeholder: 'ruff check .', class: 'input mono check-command' }),
              field('timeout', { type: 'number', min: '10', max: '3600', title: 'seconds' }),
              TS.ui.button('Remove', { small: true, icon: 'x', onClick: () => { list.splice(index, 1); commit(); draw(); } }));
          }) : h('span', { class: 'muted', text: 'This project adds no gate of its own.' }),
          TS.ui.button('Add a gate', { small: true, icon: 'plus', onClick: () => {
            list.push({ name: '', stage: 'implementation', command: '', timeout: 300 });
            draw();
          } }));
      };
      draw();
      return host;
    },

    settingRow(row) {
      const changed = Object.prototype.hasOwnProperty.call(this.pending, row.key);
      const reset = row.source === 'project' && row.group !== 'project'
        ? TS.ui.button('Reset', { small: true, title: 'Remove this project’s own value', onClick: () => {
          this.pending[row.key] = null;
          this.render();
        } })
        : null;
      return h('div', { class: 'setting-row', dataset: { key: row.key } },
        h('div', { class: 'setting-what stack-s' },
          h('label', { class: 'mono setting-key', for: `ps-${row.key.replace(/[^a-z0-9]+/gi, '-')}`, text: row.key }),
          h('span', { class: 'field-hint', text: row.help })),
        h('div', { class: 'setting-control' }, this.control(row)),
        h('div', { class: 'setting-source row-wrap' },
          changed ? TS.ui.badge('changed, not saved', 'warning')
            : TS.ui.badge(SOURCE_TEXT[row.source] || row.source, SOURCE_TONE[row.source] || 'neutral'),
          reset));
    },

    /* ------------------------------------------------------------ proposals */

    proposalsPanel() {
      const proposals = this.data.proposals || [];
      TS.app.setCount('settings', proposals.length, proposals.length > 0);
      if (!proposals.length) return null;
      return h('div', { class: 'panel', id: 'ps-proposals' },
        h('div', { class: 'panel-body stack' },
          h('div', { class: 'row-wrap' },
            h('span', { class: 'summary-line', text: `${proposals.length} proposal${proposals.length === 1 ? '' : 's'} waiting for your decision` }),
            h('span', { class: 'grow' }), TS.ui.badge('agents propose, you decide', 'info')),
          proposals.map((p) => {
            const approve = TS.ui.button('Approve', { kind: 'primary', small: true, icon: 'check', onClick: () => this.decide(p, true, approve) });
            const reject = TS.ui.button('Reject', { small: true, icon: 'ban', onClick: () => this.decide(p, false, reject) });
            return h('div', { class: 'proposal-row stack-s', dataset: { proposal: String(p.id) } },
              h('div', { class: 'row-wrap' },
                TS.ui.chip(p.key, 'chip-accent mono'),
                h('span', { class: 'mono', text: `${shown(p.current)} → ${p.value === null ? 'remove this project’s own value' : shown(p.value)}` }),
                h('span', { class: 'grow' }),
                h('span', { class: 'muted', text: `by ${p.created_by} · ${TS.ui.fmt.ago(p.created_at)}` })),
              TS.ui.untrusted(p.reason, 'The agent’s reason — untrusted model text'),
              h('div', { class: 'row-wrap' }, h('span', { class: 'grow' }), reject, approve));
          })));
    },

    async decide(proposal, approve, btn) {
      let reason = null;
      if (!approve) {
        const answer = await TS.ui.dialog({
          title: `Reject the proposal for ${proposal.key}?`, icon: 'ban', tone: 'danger',
          body: 'The setting keeps its value. Your reason is kept with the proposal.',
          fields: [{ name: 'reason', label: 'Reason', type: 'textarea', required: true, rows: 3,
            placeholder: 'Why this change is not wanted' }],
          confirm: { label: 'Reject', tone: 'danger-solid' },
        });
        if (!answer) return;
        reason = answer.reason;
      }
      try {
        const done = await TS.ui.busy(btn, () => (approve
          ? TS.api.approveSetting(proposal.id) : TS.api.rejectSetting(proposal.id, reason)));
        TS.ui.toast('success', approve ? (done.applies || 'Approved and written.') : 'Rejected.');
        await this.load(false);
      } catch (err) {
        TS.ui.toast('error', err.noRoute ? `Settings proposals are not available in this build.` : err.message);
        if (err.status === 409) await this.load(false);
      }
    },

    /* ------------------------------------------------------------ the page */

    groupPanel(group, rows) {
      const [label, hint] = GROUP_LABELS[group] || [group, ''];
      const body = h('div', { class: 'panel-body stack' },
        h('div', { class: 'stack-s' },
          h('h3', { class: 'section-title', text: label }),
          hint ? h('span', { class: 'field-hint', text: hint }) : null));
      if (group === 'gates') {
        body.appendChild(h('div', { class: 'row-wrap', id: 'ps-sacred-gates' },
          h('span', { class: 'field-hint', text: 'Always on:' }),
          (this.data.sacred_gates || []).map((name) => TS.ui.chip(name, 'mono')),
          h('span', { class: 'field-hint', text: 'The engine’s own gates are not settings: a project adds to them and switches none of them off.' })));
      }
      if (group === 'roles') {
        const byRole = {};
        for (const row of rows) {
          const role = row.key.split('.')[1];
          (byRole[role] = byRole[role] || []).push(row);
        }
        const roles = Object.keys(byRole);
        if (!roles.length) {
          body.appendChild(h('span', { class: 'muted', text: 'This project can run no Worker profile yet.' }));
        }
        for (const role of roles) {
          body.appendChild(h('div', { class: 'role-block stack-s', dataset: { role } },
            h('div', { class: 'row-wrap' }, TS.ui.chip(role, 'chip-accent mono')),
            byRole[role].map((row) => this.settingRow(row))));
        }
      } else {
        for (const row of rows) body.appendChild(this.settingRow(row));
      }
      return h('div', { class: 'panel', dataset: { group } }, body);
    },

    render() {
      const data = this.data;
      this.saveBar = h('div', { class: 'row-wrap', id: 'ps-save-bar' });
      const head = h('div', { class: 'panel' }, h('div', { class: 'panel-body stack-s' },
        h('div', { class: 'row-wrap' },
          h('span', { class: 'summary-line', text: data.slug }),
          data.file ? TS.ui.chip(data.file, 'mono') : null),
        h('span', { class: 'field-hint', text: 'Settings are read from the project file when a Task is claimed, so a save never changes a Task that is already running. Agents cannot change a setting: they propose one, and it appears here for your decision.' })));
      // One save bar for the whole page, kept in reach at the
      // bottom of the view however long the list above it is.
      const foot = h('div', { class: 'panel save-bar' }, h('div', { class: 'panel-body' }, this.saveBar));
      const groups = (data.groups || []).map((group) => {
        const rows = (data.settings || []).filter((row) => row.group === group);
        return rows.length || group === 'roles' ? this.groupPanel(group, rows) : null;
      });
      replace(this.host, head, this.proposalsPanel(), groups, foot);
      this.renderSaveBar();
    },
  };

  TS.app.registerView(view);
})();
