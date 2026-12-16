/* view-endpoints.js — each Agent Profile's and the Planner's Endpoint Settings. A save is probed by the builder with its own key, then written to
 * profiles/endpoints/<profile>.yaml; running Workers use it from their next model
 * request. No key value is ever typed here: a profile names the variable that holds it.
 *
 * The *Planner's* endpoint is a profile setting too. TPH resolves it before
 * every request exactly as the builder resolves a Worker's, so there
 * is no layer read once at boot and no restart to offer: the entry says the change
 * applies to the Planner's next request, and offers no control to press.
 *
 * Reads: GET /api/endpoints.
 * Writes: PUT /api/endpoints/<profile>, POST /api/endpoints/<profile>/reset,
 *         PUT /api/providers/<name>.
 */
(function () {
  'use strict';

  const TS = window.TS;
  const { h, icon, replace, append } = TS.ui;

  const LEVELS = ['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'];
  const THINKING = [
    ['none', 'None — sends no reasoning field'],
    ['openai', 'OpenAI — reasoning_effort'],
    ['openrouter', 'OpenRouter — reasoning.effort'],
    ['deepseek', 'DeepSeek — thinking.type and reasoning_effort'],
    ['qwen-chat-template', 'Qwen chat template — enable_thinking'],
  ];
  const TEMPERATURE_RULES = [
    ['always', 'Always honoured'],
    ['when_reasoning_off', 'Only with reasoning off'],
    ['never', 'Never — ignored or refused'],
  ];
  const PASSBACK = [
    ['none', 'None'],
    ['reasoning_content', 'reasoning_content (DeepSeek)'],
    ['reasoning', 'reasoning (OpenRouter, vLLM)'],
  ];
  const PREFIX_CACHE = [
    ['none', 'None — the server reuses nothing'],
    ['automatic', 'Automatic — the server reuses an unchanged prefix'],
    ['cache_prompt', 'On request — cache_prompt (llama.cpp)'],
  ];
  const KEY_ENV_RE = /^[A-Z][A-Z0-9_]*_API_KEY$/;
  const NAME_RE = /^[a-z0-9][a-z0-9-]{0,62}$/;
  const PROVIDERS_ROUTE = '~providers';
  const NEW_PROVIDER = '~new';

  const short = (v) => (v ? String(v).slice(0, 10) : '—');
  const isUrl = (v) => /^https?:\/\/[^\s/]+/i.test(v);
  // What the probe learned, in one sentence; empty when it learned nothing.
  const capabilityLine = (c) => {
    if (!c || !c.answered) return '';
    const parts = [`Tool call: ${c.tool_call}.`];
    const ctx = c.context || {};
    const window = ctx.declared || ctx.served;
    if (window) parts.push(`Context: ${window} tokens${ctx.served ? ` (the server serves ${ctx.served})` : ''}.`);
    if (c.floor) parts.push(`The profile needs about ${c.floor} before any Task text.`);
    if (typeof c.seconds === 'number') parts.push(`Answered in ${c.seconds.toFixed(1)} s.`);
    return parts.join(' ');
  };
  // Whether a provider's endpoint declares its locality: a custom one must, a
  // self-hosted catalog one may, one with a public address never does.
  const declares = (prov) => prov.source === 'custom' || (Boolean(prov.name) && !prov.base_url);

  // Whether a profile's endpoint sends data off this host.
  // `off_host` is the server's answer; an undeclared locality is neither local
  // nor remote, and the builder refuses it rather than guessing.
  const egressChip = (eff) => {
    const e = eff || {};
    if (e.off_host === true) {
      const why = e.locality_source === 'catalog'
        ? 'Remote: a committed-catalog provider is a third party.'
        : 'Remote: a human declared this endpoint’s locality.';
      return TS.ui.chip('off host', 'chip-warn', { title: why });
    }
    if (e.off_host === false) {
      return TS.ui.chip('local', 'chip-ok', { title: 'This profile sends no data off this host.' });
    }
    return TS.ui.chip('locality undeclared', 'chip-accent', { title: 'The builder refuses this endpoint until its locality is declared.' });
  };

  const endpoints = {
    name: 'endpoints',
    title: 'Endpoints',
    subtitle: 'Which provider, model, temperature and reasoning effort each profile and the Planner use. A save is probed first, then used from the next request.',
    group: 'settings',
    icon: 'zap',
    order: 2,

    data: null,
    models: {},     // entry name -> model ids the last probe listed

    init(section) {
      this.listHost = h('div', {});
      this.detail = h('div', { class: 'stack' });
      append(section, [h('div', { class: 'split' }, this.listHost, this.detail)]);
    },

    show() {
      this.load();
    },

    route(parts) {
      this.select(parts[0], parts[1]);
    },

    routed() {
      const parts = location.hash.replace(/^#\/?/, '').split('/').filter(Boolean).map(decodeURIComponent);
      return parts[0] === 'endpoints' ? parts.slice(1) : [];
    },

    async load(opts = {}) {
      const token = this.token;
      if (!this.data) replace(this.listHost, TS.ui.skeletons('row', 6));
      try {
        this.data = await TS.api.endpoints();
        if (this.section && this.section.hidden) return;
        if (token !== this.token || opts.reselect === false) this.renderList(this.active);
        else this.select(...this.routed());
      } catch (err) {
        replace(this.listHost, TS.ui.errorState(err, 'The endpoint settings', () => this.load()));
        replace(this.detail);
      }
    },

    entries() {
      const d = this.data || {};
      const planner = d.planner ? [Object.assign({ name: 'planner', stage: 'planner' }, d.planner)] : [];
      const profs = (d.profiles || []).slice().sort((a, b) => a.name.localeCompare(b.name));
      return planner.concat(profs);
    },

    providers() {
      return (this.data && this.data.providers) || [];
    },

    provider(name) {
      return this.providers().find((p) => p.name === name) || null;
    },

    renderList(active) {
      const item = (e) => {
        const eff = e.effective || {};
        const own = eff.source === 'settings';
        return h('a', {
          class: 'list-item', href: `#/endpoints/${encodeURIComponent(e.name)}`, 'aria-current': String(e.name === active),
        },
          h('div', { class: 'list-item-top' },
            h('span', { class: 'list-item-title mono', text: e.name === 'planner' ? 'Planner' : e.name }),
            h('span', { class: 'grow' }),
            TS.ui.chip(e.stage, 'mono')),
          h('div', { class: 'list-item-meta' },
            TS.ui.chip(own ? 'own endpoint' : 'deployment', own ? 'chip-accent' : ''),
            egressChip(eff),
            h('span', { class: 'mono', text: [eff.provider, eff.model].filter(Boolean).join(' · ') || '—' })));
      };
      const all = this.entries();
      replace(this.listHost, h('div', { class: 'split-list' },
        all.filter((e) => e.name === 'planner').map(item),
        all.filter((e) => e.name !== 'planner').map(item),
        h('a', {
          class: 'list-item', href: `#/endpoints/${PROVIDERS_ROUTE}`, 'aria-current': String(active === PROVIDERS_ROUTE),
        },
          h('div', { class: 'list-item-top' },
            icon('layers'),
            h('span', { class: 'list-item-title', text: 'Providers' }),
            h('span', { class: 'grow' }),
            TS.ui.chip(String(this.providers().length), 'mono')),
          h('div', { class: 'list-item-meta', text: 'The catalog, and your custom providers' }))));
    },

    select(name, sub) {
      if (!this.data) return;
      this.token = (this.token || 0) + 1;
      const all = this.entries();
      if (!name) {
        if (!all.length) {
          this.renderList(null);
          replace(this.detail, TS.ui.empty({ icon: 'zap', title: 'No profiles', text: 'Add an Agent Profile in the Profiles tab first.' }));
          return;
        }
        name = all[0].name;
        history.replaceState(null, '', `#/endpoints/${encodeURIComponent(name)}`);
      }
      this.active = name;
      this.renderList(name);
      if (name === PROVIDERS_ROUTE) {
        this.renderProviders(sub);
        return;
      }
      const entry = all.find((e) => e.name === name);
      if (!entry) {
        replace(this.detail, TS.ui.notice('warning', 'No such profile', `There is no profile named ${name}.`));
        return;
      }
      this.renderEntry(entry);
    },

    /* ---------------------------------------------------------- one entry */

    renderEntry(entry) {
      const isPlanner = entry.name === 'planner';
      const eff = entry.effective || {};
      const settings = entry.settings || null;
      const keyNames = (this.data.key_names || []).slice().sort();
      const levelsOrder = (this.data.levels && this.data.levels.length) ? this.data.levels : LEVELS;
      const temperatureSupported = !isPlanner || entry.temperature_supported !== false;

      // A settings file that names `deployment` declares only
      // the deployment provider's locality. Its address and model are the
      // deployment's own, so this entry gets its own small form — the six
      // fields below are not its to edit.
      if (settings && settings.provider === 'deployment') {
        this.renderDeclaration(entry, settings);
        return;
      }

      const start = settings ? Object.assign({}, settings) : {
        provider: (this.providers()[0] || {}).name || '',
        model: '', base_url: '', api_key_env: '', temperature: null, reasoning: null, context_window: null, locality: '',
        max_output: null, request_timeout: null, briefing: 'full',
      };
      if (!settings && start.provider) start.api_key_env = (this.provider(start.provider) || {}).api_key_env || '';

      const state = { mode: settings ? 'own' : 'deployment' };
      const mode = TS.ui.segmented([
        { value: 'deployment', label: 'Deployment default' },
        { value: 'own', label: 'Own endpoint' },
      ], state.mode, (v) => { state.mode = v; refresh(); }, { label: 'Endpoint source' });

      const providerSel = h('select', { class: 'select', id: 'ep-provider' },
        group('Catalog', this.providers().filter((p) => p.source !== 'custom')),
        group('Custom', this.providers().filter((p) => p.source === 'custom')));
      providerSel.value = start.provider || '';

      const baseUrl = h('input', { class: 'input mono', id: 'ep-base', value: start.base_url || '', placeholder: '' });
      const listId = `ep-models-${entry.name}`;
      const datalist = h('datalist', { id: listId });
      const model = h('input', { class: 'input mono', id: 'ep-model', value: start.model || '', list: listId, placeholder: 'the model id the endpoint serves' });
      const keySel = h('select', { class: 'select mono', id: 'ep-key' });
      const sendTemp = h('input', { type: 'checkbox', id: 'ep-temp-on', checked: start.temperature !== null && start.temperature !== undefined });
      const temp = h('input', { class: 'input', id: 'ep-temp', type: 'number', min: '0', max: '2', step: '0.05', value: start.temperature === null || start.temperature === undefined ? '0.2' : String(start.temperature) });
      const tempHint = h('span', { class: 'field-hint' });
      const reasoning = h('select', { class: 'select', id: 'ep-reasoning' });
      const locality = h('select', { class: 'select', id: 'ep-locality' },
        h('option', { text: 'Not declared', value: '' }),
        h('option', { value: 'local', text: 'Local — nothing leaves this host' }),
        h('option', { value: 'remote', text: 'Remote — a project’s source leaves this host' }));
      locality.value = start.locality || '';
      const localityHint = h('span', { class: 'field-hint' });
      const localityField = h('div', { class: 'field' },
        h('label', { class: 'field-label', for: 'ep-locality', text: 'Locality' }),
        locality, localityHint);
      const context = h('input', { class: 'input', id: 'ep-context', type: 'number', min: '1024', step: '1024', value: start.context_window ? String(start.context_window) : '', placeholder: 'unknown — not checked' });
      const maxOutput = h('input', { class: 'input', id: 'ep-max-output', type: 'number', min: '16', step: '256', value: start.max_output ? String(start.max_output) : '', placeholder: 'not sent — the server’s own' });
      const requestTimeout = h('input', { class: 'input', id: 'ep-timeout', type: 'number', min: '10', max: '43200', step: '60', value: start.request_timeout ? String(start.request_timeout) : '', placeholder: '300' });
      const briefing = h('select', { class: 'select', id: 'ep-briefing' },
        h('option', { value: 'full', text: 'Full' }),
        h('option', { value: 'compact', text: 'Compact — for a context window of 8k to 32k tokens' }));
      briefing.value = start.briefing || 'full';
      const baseHint = h('span', { class: 'field-hint' });
      const keyHint = h('span', { class: 'field-hint' });
      const ownFields = h('div', { class: 'stack-l' });
      const result = h('div', {});
      const problemsHost = h('div', {});
      const save = TS.ui.button('Probe and save', { kind: 'primary', icon: 'check', disabled: true });
      const reset = settings ? TS.ui.button('Use the deployment default', { kind: 'ghost', icon: 'requeue', onClick: () => this.reset(entry, reset) }) : null;

      // With no settings file the deployment provider's
      // locality is undeclared, and the builder refuses it. This is the one
      // place the human can declare it; the declaration is written to
      // profiles/endpoints/<profile>.yaml as `provider: deployment`.
      const declareLocality = h('select', { class: 'select', id: 'ep-decl-locality' },
        h('option', { text: 'Not declared', value: '' }),
        h('option', { value: 'local', text: 'Local — nothing leaves this host' }),
        h('option', { value: 'remote', text: 'Remote — a project’s source leaves this host' }));
      declareLocality.value = eff.locality || '';
      const declareSave = TS.ui.button('Declare locality', { kind: 'primary', icon: 'check' });
      declareSave.addEventListener('click', () => this.save(
        entry, { provider: 'deployment', locality: declareLocality.value },
        declareSave, result, refresh, fillModels));
      const deploymentControl = h('div', { class: 'field-row' },
        h('div', { class: 'field' },
          h('label', { class: 'field-label', for: 'ep-decl-locality', text: 'Declare this deployment’s locality' }),
          declareLocality,
          h('span', { class: 'field-hint', text: 'The address, key and model stay in the deployment’s .env; only the declaration is written here.' })),
        declareSave);

      const fillModels = () => {
        replace(datalist, (this.models[entry.name] || []).map((m) => h('option', { value: m })));
      };

      const fillKeys = (preferred) => {
        const prov = this.provider(providerSel.value) || {};
        const names = new Set(keyNames);
        if (prov.api_key_env) names.add(prov.api_key_env);
        if (preferred) names.add(preferred);
        const opts = [h('option', { value: '', text: inheritLabel(prov.api_key_env) })];
        for (const n of [...names].sort()) {
          const held = keyNames.includes(n);
          opts.push(h('option', { value: n, text: held ? n : `${n} — not set in the builder` }));
        }
        replace(keySel, opts);
        keySel.value = preferred !== undefined ? preferred : (prov.api_key_env || '');
      };

      const fillReasoning = (preferred) => {
        const prov = this.provider(providerSel.value) || {};
        const levels = prov.levels || {};
        const usable = levelsOrder.filter((l) => levels[l] !== null && levels[l] !== undefined);
        const opts = [h('option', { value: '', text: 'Not set — the provider’s default' })];
        for (const l of usable) {
          const wire = levels[l];
          opts.push(h('option', { value: l, text: wire && wire !== l ? `${l} (sent as ${wire})` : l }));
        }
        replace(reasoning, opts);
        reasoning.value = preferred && usable.includes(preferred) ? preferred : '';
      };

      const read = () => {
        if (state.mode !== 'own') return null;
        const out = { provider: providerSel.value, model: model.value.trim() };
        const b = baseUrl.value.trim();
        if (b) out.base_url = b;
        if (keySel.value) out.api_key_env = keySel.value;
        if (sendTemp.checked && !temp.disabled) out.temperature = Number(temp.value);
        if (reasoning.value) out.reasoning = reasoning.value;
        const c = context.value.trim();
        if (c) out.context_window = Number(c);
        const m = maxOutput.value.trim();
        if (m) out.max_output = Number(m);
        const t = requestTimeout.value.trim();
        if (t) out.request_timeout = Number(t);
        if (briefing.value !== 'full') out.briefing = briefing.value;
        // A provider outside the committed catalog declares its locality
        // here, and so may a self-hosted catalog provider; one with a public
        // address is remote by construction.
        const prov = this.provider(providerSel.value) || {};
        if (declares(prov) && locality.value) out.locality = locality.value;
        return out;
      };

      const problems = (s) => {
        if (!s) return [];
        const out = [];
        const prov = this.provider(s.provider);
        if (!prov) out.push('Choose a provider.');
        if (!s.model) out.push('Name the model the endpoint serves.');
        if (prov && !prov.base_url && !s.base_url) out.push(`${prov.name} has no public address: give its base URL.`);
        if (s.base_url && !isUrl(s.base_url)) out.push('The base URL starts with http:// or https://.');
        if (s.api_key_env && !KEY_ENV_RE.test(s.api_key_env)) out.push('A key variable ends in _API_KEY, in capitals.');
        if (s.temperature !== undefined && !(s.temperature >= 0 && s.temperature <= 2)) out.push('The temperature is between 0 and 2.');
        if (s.context_window !== undefined && !(Number.isInteger(s.context_window) && s.context_window >= 1024)) out.push('The context window is a whole number of at least 1024 tokens.');
        if (s.max_output !== undefined && !(Number.isInteger(s.max_output) && s.max_output >= 16)) out.push('The maximum output is a whole number of at least 16 tokens.');
        if (s.max_output !== undefined && s.context_window !== undefined && s.max_output >= s.context_window) out.push('The maximum output must leave room for the prompt in the context window.');
        if (s.request_timeout !== undefined && !(Number.isInteger(s.request_timeout) && s.request_timeout >= 10 && s.request_timeout <= 43200)) out.push('The request timeout is a whole number of seconds from 10 to 43200.');
        if (prov && prov.source === 'custom' && !s.locality) out.push('Declare whether this endpoint is local or remote.');
        return out;
      };

      const refresh = () => {
        const prov = this.provider(providerSel.value) || {};
        ownFields.hidden = state.mode !== 'own';
        deploymentControl.hidden = state.mode !== 'deployment' || Boolean(settings);
        localityField.hidden = !declares(prov);
        localityHint.textContent = prov.source === 'custom'
          ? 'Required: this provider is not in the committed catalog, so its endpoint declares where it sends.'
          : prov.base_url
            ? 'A committed-catalog provider is remote by construction.'
            : 'A self-hosted server: declare Local when it runs on this host. Not declared counts as remote.';

        baseUrl.placeholder = prov.base_url || 'required — this provider has no public address';
        baseHint.textContent = prov.base_url
          ? `Leave empty for ${prov.base_url}.`
          : 'A self-hosted server: the address the builder reaches it at.';

        const held = keySel.value === '' || (this.data.key_names || []).includes(keySel.value);
        keyHint.textContent = keySel.value === ''
          ? inheritLabel(prov.api_key_env)
          : held
            ? 'The builder holds this variable. Its value never reaches the panel.'
            : 'The builder does not hold this variable: add it to providers.env and restart the stack, or the probe fails.';
        keyHint.classList.toggle('tone-warning', !held);

        let why = '';
        if (!temperatureSupported) why = 'This runtime does not take a temperature from configuration.';
        else if (prov.temperature === 'never') why = `${prov.name || 'This provider'} ignores or refuses a temperature.`;
        else if (prov.temperature === 'when_reasoning_off' && reasoning.value && reasoning.value !== 'off') why = 'Set reasoning to “off” to send a temperature.';
        sendTemp.disabled = Boolean(why);
        temp.disabled = Boolean(why) || !sendTemp.checked;
        tempHint.textContent = why || (sendTemp.checked ? '0 to 2. Sent with every request.' : 'Not sent: the model’s own default applies.');

        const s = read();
        const now = JSON.stringify(s);
        const dirty = now !== original;
        const bad = problems(s);
        save.disabled = state.mode !== 'own' || !dirty || bad.length > 0;
        save.hidden = state.mode !== 'own';
        replace(problemsHost, dirty && bad.length ? TS.ui.notice('warning', 'Before saving', h('ul', { style: { margin: '0', 'padding-left': '18px' } }, bad.map((b) => h('li', { text: b })))) : null);
      };

      providerSel.addEventListener('change', () => {
        const prov = this.provider(providerSel.value) || {};
        fillKeys(prov.api_key_env || '');
        fillReasoning(reasoning.value);
        refresh();
      });
      for (const el of [baseUrl, model, temp, context, maxOutput, requestTimeout]) el.addEventListener('input', refresh);
      for (const el of [keySel, reasoning, sendTemp, locality, briefing]) el.addEventListener('change', refresh);

      save.addEventListener('click', () => this.save(entry, read(), save, result, refresh, fillModels));

      fillKeys(settings ? (settings.api_key_env || '') : start.api_key_env);
      fillReasoning(start.reasoning);
      fillModels();
      const original = JSON.stringify(read());

      append(ownFields, [
        h('div', { class: 'field-row' },
          field('Provider', 'ep-provider', providerSel, h('a', { href: `#/endpoints/${PROVIDERS_ROUTE}`, text: 'Manage providers' })),
          field('Model', 'ep-model', h('div', {}, model, datalist), 'Offered from the models the last probe listed.')),
        h('div', { class: 'field' }, h('label', { class: 'field-label', for: 'ep-base', text: 'Base URL' }), baseUrl, baseHint),
        h('div', { class: 'field' }, h('label', { class: 'field-label', for: 'ep-key', text: 'API key variable' }), keySel, keyHint),
        h('div', { class: 'field-row' },
          h('div', { class: 'field' },
            h('label', { class: 'field-label', for: 'ep-temp', text: 'Temperature' }),
            h('div', { class: 'row' }, h('label', { class: 'row', for: 'ep-temp-on' }, sendTemp, h('span', { text: 'Send' })), temp),
            tempHint),
          field('Reasoning effort', 'ep-reasoning', reasoning, 'Mapped to this provider’s own field.'),
          field('Context window (tokens)', 'ep-context', context, 'Old tool results are shortened only when a request nears this size, and a history larger than this is refused before it is sent. Left unknown, neither happens.')),
        h('div', { class: 'field-row' },
          field('Maximum output (tokens)', 'ep-max-output', maxOutput, 'Sent as max_tokens. Leave room for the prompt.'),
          field('Request timeout (seconds)', 'ep-timeout', requestTimeout, 'How long one request may take. A model on a CPU needs minutes.'),
          field('Briefing', 'ep-briefing', briefing, 'Compact tells the Worker only what it must know.')),
        h('div', { class: 'field-row' }, localityField),
      ]);

      const panel = h('div', { class: 'panel', id: 'ep-panel', tabindex: '-1' },
        h('div', { class: 'panel-head' },
          icon(isPlanner ? 'planning' : 'zap'),
          h('span', { class: 'panel-title mono', text: isPlanner ? 'Planner' : entry.name }),
          h('span', { class: 'panel-sub', text: settings ? `profiles/endpoints/${entry.name}.yaml` : 'no settings file — the deployment default serves' })),
        h('div', { class: 'panel-body stack-l' },
          TS.ui.kv([
            ['Serves now', h('span', { class: 'mono', text: [eff.provider, eff.model].filter(Boolean).join(' · ') || '—' })],
            ['Base URL', eff.base_url ? h('span', { class: 'mono', text: eff.base_url }) : null],
            ['Version', eff.version ? h('span', { class: 'mono', title: eff.version, text: short(eff.version) }) : null],
            ['Sends data', egressChip(eff)],
            ['Source', eff.source === 'settings' ? 'its own Endpoint Settings' : (isPlanner ? 'the deployment’s PLANNER settings in .env' : 'the deployment’s WORKER settings in .env')],
          ]),
          mode,
          ownFields,
          deploymentControl,
          state.mode === 'deployment' && settings
            ? TS.ui.notice('neutral', null, 'This profile has its own settings. “Use the deployment default” removes them; the next request uses .env again.', 'info')
            : null,
          TS.ui.notice('neutral', null, isPlanner
            ? 'A saved change applies to the Planner’s next request; the conversation survives it and notes the model change.'
            : 'Workers already running use a saved change from their next model request. A provider or model switch adds one notice to their conversation.', 'info'),
          problemsHost,
          result),
        h('div', { class: 'panel-foot' }, reset, h('span', { class: 'grow' }), save));
      replace(this.detail, panel);
      refresh();
      // The block a save belongs to holds focus after that save.
      if (this.focusNext === entry.name) {
        this.focusNext = null;
        panel.focus();
      }
    },

    renderDeclaration(entry, settings) {
      const isPlanner = entry.name === 'planner';
      const eff = entry.effective || {};
      const result = h('div', {});
      const locality = h('select', { class: 'select', id: 'ep-decl-locality' },
        h('option', { value: 'local', text: 'Local — nothing leaves this host' }),
        h('option', { value: 'remote', text: 'Remote — a project’s source leaves this host' }));
      locality.value = settings.locality || 'local';
      const save = TS.ui.button('Save locality', { kind: 'primary', icon: 'check' });
      save.addEventListener('click', () => this.save(
        entry, { provider: 'deployment', locality: locality.value },
        save, result, () => {}, () => {}));
      const reset = TS.ui.button('Remove the declaration', { kind: 'ghost', icon: 'requeue', onClick: () => this.reset(entry, reset) });

      const panel = h('div', { class: 'panel', id: 'ep-panel', tabindex: '-1' },
        h('div', { class: 'panel-head' },
          icon(isPlanner ? 'planning' : 'zap'),
          h('span', { class: 'panel-title mono', text: isPlanner ? 'Planner' : entry.name }),
          h('span', { class: 'panel-sub', text: `profiles/endpoints/${entry.name}.yaml declares the deployment provider` })),
        h('div', { class: 'panel-body stack-l' },
          TS.ui.kv([
            ['Serves now', h('span', { class: 'mono', text: 'the deployment’s .env pair' })],
            ['Sends data', egressChip(eff)],
            ['Source', 'its own Endpoint Settings, merged with the deployment’s address, key and model'],
          ]),
          TS.ui.notice('neutral', null, 'The deployment provider’s address and model come from .env and never reach this panel. This file declares only whether those requests leave this host.', 'info'),
          h('div', { class: 'field' },
            h('label', { class: 'field-label', for: 'ep-decl-locality', text: 'Locality' }),
            locality,
            h('span', { class: 'field-hint', text: 'Declared, never inferred: only the person who configured the address knows whose machine answers it.' })),
          result),
        h('div', { class: 'panel-foot' }, reset, h('span', { class: 'grow' }), save));
      replace(this.detail, panel);
      // The block a save belongs to holds focus after that save.
      if (this.focusNext === entry.name) {
        this.focusNext = null;
        panel.focus();
      }
    },

    async save(entry, settings, btn, result, refresh, fillModels) {
      // The version this block's form was read at travels beside the
      // settings — the same `effective.version` the read route served, never a
      // value this view invents, and never a key of the file written.
      const body = Object.assign({}, settings);
      const base = entry.effective && entry.effective.version;
      if (base) body.base_version = base;
      replace(result, TS.ui.notice('neutral', 'Probing', 'The builder is sending one request with one tool through these settings, with its own key.', 'clock'));
      await TS.ui.busy(btn, async () => {
        try {
          const res = await TS.api.saveEndpoint(entry.name, body);
          if (res && res.probe && res.probe.models) this.models[entry.name] = res.probe.models;
          replace(result, null);
          const found = capabilityLine(res && res.probe && res.probe.capabilities);
          TS.ui.toast('success', `${entry.name === 'planner' ? 'Planner' : entry.name}: saved as version ${short(res && res.version)}. It is used from the next request.${found ? ` ${found}` : ''}`);
          // Focus returns to the block this save bar belongs to.
          this.focusNext = entry.name;
          await this.load({ reselect: this.routed()[0] === entry.name });
        } catch (err) {
          const probe = err.data && err.data.probe;
          if (probe && probe.models) { this.models[entry.name] = probe.models; fillModels(); }
          if (err.noRoute) {
            replace(result, TS.ui.notice('neutral', `Saving is not available in this build`, 'The form is ready; the route that probes and writes the settings is not built yet.'));
          } else if (err.status === 422) {
            const detail = (probe && probe.detail) || err.message;
            const warned = detail.startsWith('warning:');
            replace(result, TS.ui.notice(warned ? 'warning' : 'danger',
              warned ? 'This model cannot serve this profile — nothing was saved' : 'The probe failed — nothing was saved',
              [warned ? detail.slice('warning:'.length).trim() : detail, capabilityLine(probe && probe.capabilities)].filter(Boolean).join(' ')));
          } else if (err.status === 503) {
            replace(result, TS.ui.notice('warning', 'The builder did not answer — nothing was saved', (probe && probe.detail) || 'Is the builder running? The probe needs it, because only the builder holds the keys.'));
          } else if (err.status === 409 && err.data && err.data.conflict) {
            await this.rebase(entry, result, err);
          } else {
            replace(result, TS.ui.notice('danger', 'Not saved', err.message));
          }
        }
      });
      refresh();
    },

    /**
     * The block arrived while this form was open. Fetch it again and
     * keep the human's edits exactly where they are; the next press names the
     * version now in force, so it writes them over that version. Nothing here
     * re-renders the form, because that would drop the edits the refusal was
     * careful to keep — and nothing here writes.
     */
    async rebase(entry, result, err) {
      let now = err.data && err.data.version;
      try {
        const fresh = await TS.api.endpoints();
        this.data = fresh;
        const found = this.entries().find((candidate) => candidate.name === entry.name);
        if (found) {
          entry.effective = found.effective;
          entry.settings = found.settings;
          now = found.effective && found.effective.version;
        }
      } catch (_) {
        // The refusal's own answer already names the version; a fetch that
        // failed only leaves the list as it was.
      }
      replace(result, TS.ui.notice('warning',
        'Changed elsewhere — your edits are kept',
        `The Endpoint Settings for ${entry.name} changed while this form was open. `
        + (now ? `The file is now version ${short(now)}. ` : '')
        + 'Your edits were not written; press “Probe and save” again to write them over that version.'));
    },

    async reset(entry, btn) {
      const yes = await TS.ui.confirm({
        title: `Use the deployment default for ${entry.name === 'planner' ? 'the Planner' : entry.name}?`,
        icon: 'requeue', tone: 'warning',
        body: `This removes profiles/endpoints/${entry.name}.yaml. The next request uses the deployment’s settings from .env.`,
        confirm: { label: 'Use the default', tone: 'primary' },
      });
      if (!yes) return;
      await TS.ui.busy(btn, async () => {
        try {
          await TS.api.resetEndpoint(entry.name);
          TS.ui.toast('success', `${entry.name === 'planner' ? 'Planner' : entry.name}: back on the deployment default.`);
          await this.load({ reselect: this.routed()[0] === entry.name });
        } catch (err) {
          TS.ui.toast('error', err.noRoute ? `Resetting is not available in this build.` : err.message);
        }
      });
    },

    /* ---------------------------------------------------------- providers */

    renderProviders(sub) {
      const list = this.providers();
      const tbl = TS.ui.table({
        columns: [
          { key: 'name', label: 'Provider', sort: true, render: (p) => h('span', { class: 'mono', text: p.name }) },
          { key: 'source', label: 'Source', sort: true, render: (p) => TS.ui.chip(p.source, p.source === 'custom' ? 'chip-accent' : '') },
          { key: 'base_url', label: 'Base URL', render: (p) => h('span', { class: 'mono', text: p.base_url || 'set per profile' }) },
          { key: 'thinking_format', label: 'Reasoning field', render: (p) => h('span', { class: 'mono', text: p.thinking_format }) },
          { key: 'api_key_env', label: 'Key variable', render: (p) => h('span', { class: 'mono', text: p.api_key_env || '—' }) },
        ],
        rows: list,
        rowKey: (p) => p.name,
        selected: sub,
        onRow: (p) => TS.app.go(`#/endpoints/${PROVIDERS_ROUTE}/${encodeURIComponent(p.name)}`),
        compact: true,
      });
      const chosen = sub === NEW_PROVIDER ? null : list.find((p) => p.name === sub);
      const formHost = h('div', {});
      if (sub === NEW_PROVIDER) this.renderProviderForm(formHost, null);
      else if (chosen && chosen.source === 'custom') this.renderProviderForm(formHost, chosen);
      else if (chosen) {
        replace(formHost, h('div', { class: 'panel' },
          h('div', { class: 'panel-head' }, icon('lock'), h('span', { class: 'panel-title mono', text: chosen.name }), h('span', { class: 'panel-sub', text: 'config/providers.yaml — the committed catalog, read-only' })),
          h('div', { class: 'panel-body' }, providerKv(chosen))));
      }
      replace(this.detail, h('div', { class: 'stack-l' },
        h('div', { class: 'panel' },
          h('div', { class: 'panel-head' },
            icon('layers'), h('span', { class: 'panel-title', text: 'Providers' }),
            h('span', { class: 'grow' }),
            TS.ui.button('New custom provider', { small: true, icon: 'plus', onClick: () => TS.app.go(`#/endpoints/${PROVIDERS_ROUTE}/${NEW_PROVIDER}`) })),
          h('div', { class: 'panel-body stack' },
            tbl.el,
            TS.ui.notice('neutral', null, 'Every provider speaks OpenAI Chat Completions, except anthropic-native, which is sent with Anthropic’s own SDK: prompt caching, effort and refusals. The catalog is committed and names no model; custom providers live in profiles/endpoints/providers.yaml, which is never committed.', 'info'))),
        formHost));
    },

    renderProviderForm(host, p) {
      const isNew = !p;
      const cur = p || { name: '', api: 'openai-chat', base_url: null, api_key_env: '', thinking_format: 'openai', levels: { off: null, low: 'low', medium: 'medium', high: 'high' }, temperature: 'always', tool_choice: true, passback: 'none', prefix_cache: 'none' };
      const name = h('input', { class: 'input mono', id: 'pv-name', value: cur.name, readOnly: !isNew, placeholder: 'e.g. lab-vllm' });
      const base = h('input', { class: 'input mono', id: 'pv-base', value: cur.base_url || '', placeholder: 'empty — each profile sets its own' });
      const key = h('input', { class: 'input mono', id: 'pv-key', value: cur.api_key_env || '', placeholder: 'e.g. LAB_VLLM_API_KEY' });
      const thinking = sel('pv-thinking', THINKING, cur.thinking_format);
      const temperature = sel('pv-temp', TEMPERATURE_RULES, cur.temperature);
      const passback = sel('pv-passback', PASSBACK, cur.passback);
      const prefixCache = sel('pv-prefix-cache', PREFIX_CACHE, cur.prefix_cache || 'none');
      const toolChoice = h('input', { type: 'checkbox', id: 'pv-tool-choice', checked: cur.tool_choice !== false });
      const levels = LEVELS.map((l) => {
        const wire = cur.levels ? cur.levels[l] : null;
        const on = h('input', { type: 'checkbox', checked: wire !== null && wire !== undefined });
        const val = h('input', { class: 'input mono', value: wire === null || wire === undefined ? l : String(wire), 'aria-label': `Wire value for ${l}` });
        return { l, on, val, el: h('label', { class: 'tool-option' }, on, h('span', { class: 'stack-s grow', style: { gap: '4px' } }, h('span', { class: 'tool-name', text: l }), val)) };
      });
      const error = h('div', {});
      const save = TS.ui.button(isNew ? 'Add provider' : 'Save provider', { kind: 'primary', icon: 'check' });

      const read = () => {
        const lv = {};
        for (const x of levels) lv[x.l] = x.on.checked ? (x.val.value.trim() || x.l) : null;
        return {
          api: 'openai-chat',
          base_url: base.value.trim() || null,
          api_key_env: key.value.trim(),
          thinking_format: thinking.value,
          levels: lv,
          temperature: temperature.value,
          tool_choice: toolChoice.checked,
          passback: passback.value,
          prefix_cache: prefixCache.value,
        };
      };
      const problems = (n, v) => {
        const out = [];
        if (!NAME_RE.test(n)) out.push('The name is lower-case letters, digits and hyphens, at most 63 characters.');
        if (isNew && this.provider(n)) out.push(`${n} already exists.`);
        if (v.base_url && !isUrl(v.base_url)) out.push('The base URL starts with http:// or https://.');
        if (!KEY_ENV_RE.test(v.api_key_env)) out.push('The key variable ends in _API_KEY, in capitals — even a keyless server gets a placeholder variable.');
        return out;
      };
      const refresh = () => {
        const bad = problems(name.value.trim(), read());
        save.disabled = bad.length > 0;
        replace(error, bad.length ? TS.ui.notice('warning', 'Before saving', h('ul', { style: { margin: '0', 'padding-left': '18px' } }, bad.map((b) => h('li', { text: b })))) : null);
      };
      for (const el of [name, base, key]) el.addEventListener('input', refresh);
      for (const el of [thinking, temperature, passback, prefixCache, toolChoice]) el.addEventListener('change', refresh);
      for (const x of levels) { x.on.addEventListener('change', refresh); x.val.addEventListener('input', refresh); }

      save.addEventListener('click', () => TS.ui.busy(save, async () => {
        const n = name.value.trim();
        try {
          await TS.api.saveProvider(n, read());
          TS.ui.toast('success', `Provider ${n} saved to profiles/endpoints/providers.yaml.`);
          history.replaceState(null, '', `#/endpoints/${PROVIDERS_ROUTE}/${encodeURIComponent(n)}`);
          await this.load();
        } catch (err) {
          replace(error, err.noRoute
            ? TS.ui.notice('neutral', `Saving is not available in this build`, 'The form is ready; the route that writes providers is not built yet.')
            : TS.ui.notice('danger', 'The provider was not saved', err.message));
        }
      }));

      replace(host, h('div', { class: 'panel' },
        h('div', { class: 'panel-head' }, icon(isNew ? 'plus' : 'edit'), h('span', { class: 'panel-title mono', text: isNew ? 'New custom provider' : cur.name }), h('span', { class: 'panel-sub', text: 'profiles/endpoints/providers.yaml' })),
        h('div', { class: 'panel-body stack-l' },
          h('div', { class: 'field-row' },
            field('Name', 'pv-name', name, isNew ? 'It cannot change later, and may not shadow a catalog provider.' : 'It cannot change.'),
            field('Key variable', 'pv-key', key, 'The variable in providers.env that holds the key. Never the key itself.')),
          field('Base URL', 'pv-base', base, 'Optional: a profile may give its own.'),
          h('div', { class: 'field-row' },
            field('Reasoning field', 'pv-thinking', thinking),
            field('Temperature', 'pv-temp', temperature),
            field('Reasoning passed back', 'pv-passback', passback, 'What the provider needs back from earlier turns in a tool loop.'),
            field('Prefix cache', 'pv-prefix-cache', prefixCache, 'Whether the server reuses a prompt it has read. It does not change which tool results a Worker keeps.')),
          h('label', { class: 'row', for: 'pv-tool-choice' }, toolChoice, h('span', { text: 'Accepts tool_choice' })),
          h('div', { class: 'field' },
            h('span', { class: 'field-label', text: 'Reasoning levels it accepts, and how each is spelled on the wire' }),
            h('div', { class: 'tool-grid' }, levels.map((x) => x.el))),
          error),
        h('div', { class: 'panel-foot' }, h('span', { class: 'grow' }), save)));
      refresh();
    },
  };

  /* The text a person reads for the one key selection that names no
   * variable of its own. It is not "no key": the validator
   * (endpoints.validate_endpoint) fills that selection in with the provider's
   * own key variable, and the header builder (model._endpoint_headers) then
   * sends `Authorization` with the builder's value for it — including to a base
   * URL this profile overrides. So the text names the inherited variable and
   * says a header is sent, because that is what the payload really does. A truly
   * keyless override would need the schema to accept an empty variable; it does
   * not, and inventing one needs a decision first. */
  function inheritLabel(name) {
    return `Inherit ${name || 'the provider’s key variable'} — Authorization is sent with the builder’s value`;
  }

  function group(label, providers) {
    if (!providers.length) return null;
    return h('optgroup', { label }, providers.map((p) => h('option', { value: p.name, text: p.name })));
  }

  function sel(id, options, value) {
    const s = h('select', { class: 'select', id }, options.map(([v, label]) => h('option', { value: v, text: label })));
    s.value = value;
    return s;
  }

  function providerKv(p) {
    const levels = Object.entries(p.levels || {}).filter(([, v]) => v !== null).map(([k, v]) => (v === k ? k : `${k}→${v}`)).join(', ');
    return TS.ui.kv([
      ['Protocol', h('span', { class: 'mono', text: p.api })],
      ['Base URL', p.base_url ? h('span', { class: 'mono', text: p.base_url }) : 'set per profile'],
      ['Key variable', p.api_key_env ? h('span', { class: 'mono', text: p.api_key_env }) : null],
      ['Reasoning field', h('span', { class: 'mono', text: p.thinking_format })],
      ['Levels', levels || 'none'],
      ['Temperature', (TEMPERATURE_RULES.find(([v]) => v === p.temperature) || [null, p.temperature])[1]],
      ['tool_choice', p.tool_choice ? 'accepted' : 'omitted'],
      ['Reasoning passed back', h('span', { class: 'mono', text: p.passback })],
      ['Prefix cache', h('span', { class: 'mono', text: p.prefix_cache || 'none' })],
    ]);
  }

  function field(label, id, input, hint) {
    return h('div', { class: 'field' },
      h('label', { class: 'field-label', for: id, text: label }),
      input,
      hint ? (typeof hint === 'string' ? h('span', { class: 'field-hint', text: hint }) : h('span', { class: 'field-hint' }, hint)) : null);
  }

  TS.app.registerView(endpoints);
})();
