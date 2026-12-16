/* view-profiles.js — the Agent Profile editor. It writes profiles/<name>.yaml
 * through the panel; a profile names no model. There is no delete.
 *
 * Reads: GET /api/profiles, GET /api/profiles/<name>.
 * Writes: PUT /api/profiles/<name> with the profile's fields.
 *
 * A retirement is a record, not a deleted file. The form draws Retire while
 * the profile is active and Un-retire while it is retired — the one control the
 * state allows, and neither is drawn otherwise.
 * Writes: POST /api/profiles/<name>/retire and …/unretire, each with a reason.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append, fmt } = TS.ui;

  const NAME_RE = /^[a-z0-9][a-z0-9-]{0,62}$/;
  const STAGES = [
    ['test', 'Test — writes the tests first'],
    ['implementation', 'Implementation — makes them pass'],
    ['report', 'Report — writes the Task report'],
    ['docs', 'Docs — rewrites documentation units'],
  ];
  const TOOLS = [
    ['read_file', 'Read files in the Worker’s workspace.'],
    ['write_file', 'Create and change files. The path gate still decides what counts.'],
    ['edit_file', 'Change one exact passage of an existing file. The path gate still decides what counts.'],
    ['list_dir', 'List directories.'],
    ['run', 'Run commands in the Sandbox: no network, no credentials.'],
  ];

  const profiles = {
    name: 'profiles',
    title: 'Profiles',
    subtitle: 'What each kind of Worker may do: its Stage, prompt, tools, turns and time. Never its model.',
    group: 'settings',
    icon: 'profiles',
    order: 1,

    list: null,
    current: null,

    init(section) {
      this.listHost = h('div', {});
      this.detail = h('div', { class: 'stack' });
      append(section, [h('div', { class: 'split' }, this.listHost, this.detail)]);
    },

    show() {
      this.loadList();
    },

    route(parts) {
      this.select(parts[0]);
    },

    /** The profile the address names now — never the one a slow answer was asked for. */
    routed() {
      const parts = location.hash.replace(/^#\/?/, '').split('/').filter(Boolean).map(decodeURIComponent);
      return parts[0] === 'profiles' ? parts[1] : undefined;
    },

    /**
     * Load the list. It reopens the routed profile only when nothing was opened while it
     * loaded and the caller asks for it; otherwise it redraws the list and leaves the form
     * — and whatever the human is typing in it — alone.
     */
    async loadList(opts = {}) {
      const token = this.token;
      if (!this.list) replace(this.listHost, TS.ui.skeletons('row', 5));
      try {
        const data = await TS.api.profiles();
        this.list = (data.profiles || []).slice().sort((a, b) => a.name.localeCompare(b.name));
        if (this.section.hidden) return;
        if (token !== this.token || opts.reselect === false) this.renderList(this.active);
        else this.select(this.routed());
      } catch (err) {
        replace(this.listHost, TS.ui.errorState(err, 'The profile editor', () => this.loadList()));
        replace(this.detail);
      }
    },

    renderList(active) {
      const items = this.list.map((p) => h('a', {
        class: 'list-item', href: `#/profiles/${encodeURIComponent(p.name)}`, 'aria-current': String(p.name === active),
      },
        h('div', { class: 'list-item-top' },
          h('span', { class: 'list-item-title mono', text: p.name }),
          h('span', { class: 'grow' }),
          TS.ui.chip(p.stage, 'mono'))));
      replace(this.listHost, h('div', { class: 'split-list' },
        items,
        h('div', { class: 'list-item', style: { cursor: 'default' } },
          TS.ui.button('New profile', { small: true, icon: 'plus', onClick: () => TS.app.go('#/profiles/~new') }))));
    },

    async select(name) {
      if (!this.list) return;
      const token = (this.token = (this.token || 0) + 1);
      this.active = name === '~new' ? null : name;
      if (!name) {
        if (!this.list.length) {
          this.renderList(null);
          this.renderForm({ name: '', stage: 'implementation', system_prompt: 'prompts/', allowed_tools: ['read_file', 'write_file', 'list_dir'], max_turns: 40, timeout: 1800 }, null, true);
          return;
        }
        history.replaceState(null, '', `#/profiles/${encodeURIComponent(this.list[0].name)}`);
        name = this.list[0].name;
        this.active = name;
      }
      if (name === '~new') {
        this.renderList(null);
        this.renderForm({ name: '', stage: 'implementation', system_prompt: 'prompts/', allowed_tools: ['read_file', 'list_dir'], max_turns: 40, timeout: 1800 }, null, true);
        return;
      }
      this.renderList(name);
      replace(this.detail, TS.ui.skeletons('row', 7));
      try {
        const data = await TS.api.profile(name);
        if (token !== this.token) return;
        this.renderForm(data.profile, data.prompt_text, false, data);
      } catch (err) {
        if (token !== this.token) return;
        replace(this.detail, TS.ui.errorState(err, 'The profile', () => this.select(name)));
      }
    },

    /**
     * Retire or un-retire the open profile — the human's own act, with a reason.
     * The route records a row and answers the bit this form draws from;
     * no file is written or deleted, and no Task is moved.
     */
    async changeRetirement(name, action) {
      const retiring = action === 'retire';
      const v = await TS.ui.dialog({
        title: `${retiring ? 'Retire' : 'Un-retire'} ${name}?`,
        icon: retiring ? 'ban' : 'check',
        tone: retiring ? 'danger' : 'accent',
        body: retiring
          ? 'New plans may not name it, and the Planner is refused with your reason by name. Its file and prompt stay on disk, and a Task already released runs to its end.'
          : 'It becomes nameable by new plans again. The retirement stays in the history with its reason, and this act is recorded with yours.',
        fields: [{ name: 'reason', label: 'Reason', type: 'textarea', required: true, rows: 3,
          placeholder: retiring ? 'Why this profile no longer earns its place' : 'Why it is being brought back' }],
        confirm: { label: retiring ? 'Retire' : 'Un-retire', tone: retiring ? 'danger-solid' : 'primary' },
      });
      if (!v) return;
      try {
        await (retiring ? TS.api.retireProfile(name, v.reason) : TS.api.unretireProfile(name, v.reason));
        TS.ui.toast('success', retiring ? `Profile ${name} retired.` : `Profile ${name} un-retired.`);
        await this.loadList({ reselect: true });
      } catch (err) {
        TS.ui.toast('error', err.noRoute ? `Retirement is not available in this build.` : err.message);
      }
    },

    renderForm(profile, promptText, isNew, state) {
      const retired = Boolean(state && state.retired);
      const retirement = (state && state.retirement) || null;
      // The version this form was read at, named back by every save.
      // The block is the profile file; the version is read, never invented.
      let base = (state && state.version) || null;
      const original = JSON.stringify(profile);
      const nameInput = h('input', { class: 'input mono', id: 'pf-name', value: profile.name, readOnly: !isNew, placeholder: 'e.g. implementer-strict' });
      const stage = h('select', { class: 'select', id: 'pf-stage' }, STAGES.map(([v, label]) => h('option', { value: v, text: label })));
      stage.value = profile.stage;
      const prompt = h('input', { class: 'input mono', id: 'pf-prompt', value: profile.system_prompt });
      const turns = h('input', { class: 'input', id: 'pf-turns', type: 'number', min: '1', max: '200', value: String(profile.max_turns) });
      const timeout = h('input', { class: 'input', id: 'pf-timeout', type: 'number', min: '10', max: '7200', step: '10', value: String(profile.timeout) });
      const timeoutHint = h('span', { class: 'field-hint' });
      const tools = TOOLS.map(([tool, desc]) => {
        const box = h('input', { type: 'checkbox', value: tool, checked: (profile.allowed_tools || []).includes(tool) });
        return { tool, box, el: h('label', { class: 'tool-option' }, box, h('span', { class: 'stack-s', style: { gap: '2px' } }, h('span', { class: 'tool-name', text: tool }), h('span', { class: 'tool-desc', text: desc }))) };
      });
      const error = h('div', {});
      // A conflict is not the form's problem list; it is the block
      // arriving while the form was open, and it stays visible until the next
      // save rather than vanishing on the next keystroke.
      const conflict = h('div', {});
      const save = TS.ui.button(isNew ? 'Create profile' : 'Save', { kind: 'primary', icon: 'check', disabled: true });
      const revert = TS.ui.button('Revert', { kind: 'ghost', disabled: true, onClick: () => this.renderForm(profile, promptText, isNew, Object.assign({}, state, { version: base })) });

      const read = () => ({
        name: nameInput.value.trim(),
        stage: stage.value,
        system_prompt: prompt.value.trim(),
        allowed_tools: tools.filter((t) => t.box.checked).map((t) => t.tool),
        max_turns: Number(turns.value),
        timeout: Number(timeout.value),
      });

      const problems = (p) => {
        const out = [];
        if (!NAME_RE.test(p.name)) out.push('The name is lower-case letters, digits and hyphens, starting with a letter or digit, at most 63 characters.');
        if (!/^prompts\/.+/.test(p.system_prompt) || p.system_prompt.includes('..')) out.push('The system prompt is a file under prompts/.');
        if (!p.allowed_tools.length) out.push('Allow at least one tool.');
        if (!(p.max_turns >= 1 && p.max_turns <= 200)) out.push('Max turns is between 1 and 200.');
        if (!(p.timeout >= 10 && p.timeout <= 7200)) out.push('The timeout is between 10 and 7200 seconds.');
        return out;
      };

      const refresh = () => {
        const p = read();
        const dirty = JSON.stringify(p) !== original || isNew;
        const bad = problems(p);
        timeoutHint.textContent = p.timeout ? `= ${fmt.duration(p.timeout)} · 10 to 7200 seconds` : '10 to 7200 seconds';
        save.disabled = !dirty || bad.length > 0;
        revert.disabled = !dirty || isNew;
        replace(error, dirty && bad.length ? TS.ui.notice('warning', 'Before saving', h('ul', { style: { margin: '0', 'padding-left': '18px' } }, bad.map((b) => h('li', { text: b })))) : null);
      };

      for (const el of [nameInput, stage, prompt, turns, timeout]) el.addEventListener('input', refresh);
      for (const t of tools) t.box.addEventListener('change', refresh);

      save.addEventListener('click', () => TS.ui.busy(save, async () => {
        const p = read();
        // The version this form was read at travels beside the six fields —
        // not in the profile, and never written to the file.
        p.base_version = base;
        try {
          await TS.api.saveProfile(p.name, p);
          TS.ui.toast('success', `Profile ${p.name} saved to profiles/${p.name}.yaml.`);
          const stillHere = this.routed() === (isNew ? '~new' : p.name);
          if (stillHere) history.replaceState(null, '', `#/profiles/${encodeURIComponent(p.name)}`);
          // Focus returns to the block this save bar belongs to.
          this.focusNext = p.name;
          await this.loadList({ reselect: stillHere });
        } catch (err) {
          if (err.status === 409 && err.data && err.data.conflict) {
            // The block arrived while this form was open. Fetch it
            // again, keep the human's edits exactly as typed, and name the
            // version the next press will write over — neither side is
            // dropped and the newer file is never overwritten by this one.
            try {
              const fresh = await TS.api.profile(isNew ? profile.name : p.name);
              base = fresh.version;
              replace(conflict, TS.ui.notice('warning',
                'Changed on disk — your edits are kept',
                `This profile changed while the form was open. The file is now version ${String(fresh.version || '').slice(0, 10)}. Your edits were not written; press Save again to write them over that version.`));
            } catch (_) {
              replace(conflict, TS.ui.notice('warning',
                'Changed on disk — your edits are kept', err.message));
            }
            return;
          }
          replace(error, err.noRoute
            ? TS.ui.notice('neutral', `Saving is not available in this build`, 'The editor is ready; the route that writes the file is not built yet.')
            : TS.ui.notice('danger', 'The profile was not saved', err.message));
        }
      }));

      const panel = h('div', { class: 'panel', id: 'pf-panel', tabindex: '-1' },
        h('div', { class: 'panel-head' },
          icon('profiles'),
          h('span', { class: 'panel-title mono', text: isNew ? 'New profile' : profile.name }),
          isNew ? null : h('span', { class: 'panel-sub', text: `profiles/${profile.name}.yaml` })),
        h('div', { class: 'panel-body stack-l' },
          h('div', { class: 'field-row' },
            field('Name', 'pf-name', nameInput, isNew ? 'Also the file name. It cannot change later.' : 'The file name; it cannot change.'),
            field('Stage', 'pf-stage', stage)),
          field('System prompt', 'pf-prompt', prompt, 'A file under prompts/ that exists.'),
          promptText !== null && promptText !== undefined
            ? h('div', { class: 'field' }, h('span', { class: 'field-label', text: 'Prompt file (read-only)' }), TS.ui.codeBlock(promptText))
            : null,
          h('div', { class: 'field' },
            h('span', { class: 'field-label', text: 'Allowed tools' }),
            h('div', { class: 'tool-grid' }, tools.map((t) => t.el))),
          h('div', { class: 'field-row' },
            field('Max turns', 'pf-turns', turns, '1 to 200 model turns per attempt.'),
            h('div', { class: 'field' }, h('label', { class: 'field-label', for: 'pf-timeout', text: 'Timeout (seconds)' }), timeout, timeoutHint)),
          retired
            ? TS.ui.notice('warning', 'Retired',
              `${retirement && retirement.reason ? retirement.reason : 'This profile is retired.'} New plans may not name it; a Task already released runs to its end. Retiring deletes no file.`)
            : TS.ui.notice('neutral', null, 'A profile names no model and no harness: the Worker model is the deployment’s, from .env. There is no delete; a retirement is a record, not a deletion.', 'info'),
          conflict,
          error),
        h('div', { class: 'panel-foot' }, h('span', { class: 'grow' }),
          isNew ? null : TS.ui.button(retired ? 'Un-retire' : 'Retire', {
            kind: retired ? 'ghost' : 'danger', icon: retired ? 'check' : 'ban',
            onClick: () => this.changeRetirement(profile.name, retired ? 'unretire' : 'retire'),
          }),
          revert, save));
      replace(this.detail, panel);
      refresh();
      // The block a save belongs to holds focus after that save.
      if (this.focusNext === profile.name) {
        this.focusNext = null;
        panel.focus();
      }
    },
  };

  function field(label, id, input, hint) {
    return h('div', { class: 'field' },
      h('label', { class: 'field-label', for: id, text: label }),
      input,
      hint ? h('span', { class: 'field-hint', text: hint }) : null);
  }

  TS.app.registerView(profiles);
})();
