/* api.js — the panel's only way to reach the server.
 *
 * One function per route of the "Panel views" contract. Every call sends the
 * session cookie (credentials: same-origin); every state-changing call also sends
 * X-Requested-With: tomsquad. No credential ever travels in a URL.
 *
 * Errors are ApiError:
 *   status 401   → TS.bus fires "unauthorized"; the app shows the login.
 *   noRoute      → the router does not know the path: this build of the panel does
 *                  not serve it, and the view says so instead of failing.
 *   otherwise    → `message` is the server's {"error": ...} text.
 *
 * `transport` and `openStream` are the only two functions that reach the server,
 * so a preview with mock data replaces those two and nothing else.
 */
(function () {
  'use strict';

  const TS = (window.TS = window.TS || {});
  TS.bus = TS.bus || new EventTarget();

  /** Every route pattern under /api/ this frontend may call. Nothing in the browser
   *  reads it: scripts/check_frontend_routes.py compares it with the router, so a
   *  path a view calls and a route the panel serves cannot drift apart. */
  const ROUTE_PATTERNS = [
    /^\/api\/(login|logout|whoami)$/,
    /^\/api\/tasks\/\d+\/(release|requeue|cancel|prove|revise|approve|stop|replan)$/,
    /^\/api\/tasks\/\d+\/edit$/,
    /^\/api\/tasks\/\d+\/unlink$/,
    /^\/api\/planning\/sessions\/[^/]+\/(tasks|approve|release|go|cancel)$/,
    /^\/api\/builder(\/|$)/,
    /^\/api\/projects$/,
    /^\/api\/board$/,
    /^\/api\/tasks\/\d+$/,
    /^\/api\/metrics\/planner$/,
    /^\/api\/metrics$/,
    /^\/api\/measures$/,
    /^\/api\/cost$/,
    /^\/api\/events\/stream$/,
    /^\/api\/profiles(\/|$)/,
    /^\/api\/health$/,
    /^\/api\/debug\//,
    /^\/api\/evidence\/\d+(\/|$)/,
    /^\/api\/skills\/stocktake$/,
    /^\/api\/skills\/\d+\/verdict$/,
    /^\/api\/skills\/proposals\/human$/,
    /^\/api\/replay(\/|$)/,
    /^\/api\/skills(\/|$)/,
    /^\/api\/docs\/(page|search)$/,
    /^\/api\/docs\//,
    /^\/api\/release(\/|$)/,
    /^\/api\/deploy(\/|$)/,
    /^\/api\/home$/,
    /^\/api\/projects\/[^/]+\/architecture$/,
    /^\/api\/projects\/[^/]+\/codegraph$/,
    /^\/api\/projects\/[^/]+\/decisions$/,
    /^\/api\/projects\/[^/]+\/settings$/,
    /^\/api\/settings\/proposals(\/|$)/,
    /^\/api\/tasks\/\d+\/(messages|note)$/,
    /^\/api\/projects\/[^/]+$/,
    /^\/api\/lessons$/,
    /^\/api\/mcp$/,
    /^\/api\/board-messages$/,
    /^\/api\/worker-proposals\/\d+\/(deprecate|undeprecate)$/,
    /^\/api\/worker-proposals(\/|$)/,
    /^\/api\/endpoints(\/|$)/,
    /^\/api\/providers\//,
  ];

  class ApiError extends Error {
    constructor(status, message, data, path) {
      super(message);
      this.name = 'ApiError';
      this.status = status;
      this.data = data;
      this.path = path;
      // The router's own answers carry no "ok" key — 404 {"error": "not found"} when no
      // route knows the path — so that 404 means the route is not built. A route's
      // own errors are {"ok": false, "error": ...}: a real refusal, never "not built".
      this.noRoute = status === 404 && !(data && typeof data === 'object' && 'ok' in data);
    }
  }

  function qs(query) {
    if (!query) return '';
    const parts = [];
    for (const [k, v] of Object.entries(query)) {
      if (v === undefined || v === null || v === '') continue;
      parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(v)}`);
    }
    return parts.length ? '?' + parts.join('&') : '';
  }

  const enc = encodeURIComponent;

  /**
   * transport(method, url, body, {as}) → {status, data}
   * The real one uses fetch; a preview can swap in a mock with the same shape.
   * `as: 'text'` returns the body as a string (the debug blob route).
   */
  async function transport(method, url, body, opts = {}) {
    const headers = { Accept: opts.as === 'text' ? 'text/plain' : 'application/json' };
    if (method !== 'GET') {
      headers['X-Requested-With'] = 'tomsquad';
      if (body !== undefined) headers['Content-Type'] = 'application/json';
    }
    const res = await fetch(url, {
      method,
      credentials: 'same-origin',
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await res.text();
    if (opts.as === 'text' && res.ok) return { status: res.status, data: text };
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (_) {
        data = null;
      }
    }
    return { status: res.status, data };
  }

  async function call(method, path, query, body, opts) {
    const url = path + qs(query);
    let result;
    try {
      result = await api.transport(method, url, body, opts);
    } catch (err) {
      throw new ApiError(0, 'The panel did not answer. Is it running?', null, path);
    }
    const { status, data } = result;
    if (status >= 200 && status < 300) return data;
    if (status === 401 && path !== '/api/login') {
      TS.bus.dispatchEvent(new CustomEvent('unauthorized'));
    }
    const message = (data && typeof data === 'object' && data.error) || `The server answered ${status}.`;
    throw new ApiError(status, message, data, path);
  }

  /**
   * Is the stream route there? EventSource cannot see a status code, so after a failed
   * connection we ask once with fetch and stop reading as soon as the headers arrive.
   */
  async function probe(url) {
    const ctl = new AbortController();
    try {
      const res = await fetch(url, { credentials: 'same-origin', signal: ctl.signal });
      const status = res.status;
      let data = null;
      if (status !== 200) {
        try { data = await res.json(); } catch (_) { data = null; }
      }
      ctl.abort();
      return { status, data };
    } catch (_) {
      return { status: 0, data: null };
    }
  }

  /**
   * openStream(params, {onEvent, onState}) → {close()}
   * params: {project, task, epoch}. onState receives 'connecting', 'live', 'down',
   * 'unauthorized' or 'missing' (the route is not built).
   * The server replays the newest 200 matching events, then streams live ones.
   */
  function openStream(params, handlers) {
    const url = '/api/events/stream' + qs(params);
    let closed = false;
    const es = new EventSource(url);
    handlers.onState && handlers.onState('connecting');
    es.onopen = () => handlers.onState && handlers.onState('live');
    es.onmessage = (msg) => {
      let ev;
      try {
        ev = JSON.parse(msg.data);
      } catch (_) {
        return;
      }
      if (msg.lastEventId && ev.id === undefined) ev.id = Number(msg.lastEventId);
      handlers.onEvent(ev);
    };
    es.onerror = async () => {
      if (closed) return;
      if (es.readyState === EventSource.CLOSED) {
        const { status, data } = await probe(url);
        if (closed) return;
        if (status === 401) {
          TS.bus.dispatchEvent(new CustomEvent('unauthorized'));
          handlers.onState && handlers.onState('unauthorized');
        } else if (status === 404 && !(data && typeof data === 'object' && 'ok' in data)) {
          handlers.onState && handlers.onState('missing');
        } else {
          handlers.onState && handlers.onState('down');
        }
      } else {
        handlers.onState && handlers.onState('connecting');
      }
    };
    return {
      close() {
        closed = true;
        es.close();
      },
    };
  }

  /**
   * tphCall(method, path, body) — one request to TPH, through the panel's own
   * `/tph/` proxy and session. `path` is TPH's own route
   * ("/sessions", "/sessions/<id>/events", ...); the leading `/tph` is added
   * here.
   *
   * Deliberately its own function and not `call()`: `call()`'s `noRoute`
   * is the panel router's own 404 for an `/api/` route (the *Panel views*
   * contract), so a TPH 404 — "no such session" —
   * would read as "a route not built yet" instead of the refusal it is. A TPH
   * answer is always `{"error": "..."}` on failure, so `err.message` alone is
   * what a caller reads.
   */
  async function tphCall(method, path, body) {
    const url = '/tph' + path;
    let result;
    try {
      result = await transport(method, url, body);
    } catch (err) {
      throw new ApiError(0, "The Planner's harness did not answer. Is it running?", null, url);
    }
    const { status, data } = result;
    if (status >= 200 && status < 300) return data;
    if (status === 401) {
      TS.bus.dispatchEvent(new CustomEvent('unauthorized'));
    }
    const message = (data && typeof data === 'object' && data.error) || `TPH answered ${status}.`;
    const err = new Error(message);
    err.name = 'ApiError';
    err.status = status;
    err.data = data;
    err.path = url;
    err.noRoute = false;
    throw err;
  }

  /**
   * openTphStream(sessionId, after, handlers) — the Planner's own session
   * stream (`GET /tph/sessions/<id>/stream`), server-sent events exactly as
   * `openStream` reads them. `after` replays from one seq past it; omit it to
   * read everything the session already holds. handlers.onEvent receives the
   * parsed `{seq, kind, payload, tokens_in, tokens_out, model_id, created_at}`.
   */
  function openTphStream(sessionId, after, handlers) {
    const url = `/tph/sessions/${enc(sessionId)}/stream` + (after ? `?after=${encodeURIComponent(after)}` : '');
    let closed = false;
    const es = new EventSource(url);
    handlers.onState && handlers.onState('connecting');
    es.onopen = () => handlers.onState && handlers.onState('live');
    es.onmessage = (msg) => {
      let ev;
      try {
        ev = JSON.parse(msg.data);
      } catch (_) {
        return;
      }
      handlers.onEvent(ev);
    };
    es.onerror = () => {
      if (closed) return;
      handlers.onState && handlers.onState(es.readyState === EventSource.CLOSED ? 'down' : 'connecting');
    };
    return {
      close() {
        closed = true;
        es.close();
      },
    };
  }

  const api = {
    ApiError,
    transport,
    openStream: (params, handlers) => openStream(params, handlers),
    stream: (params, handlers) => api.openStream(params, handlers),

    // The Planner's harness, through the panel's own `/tph/` proxy
    tphSessions: () => tphCall('GET', '/sessions'),
    tphCreateSession: (project, title) => tphCall('POST', '/sessions', { project, title }),
    tphEvents: (id, after) => tphCall('GET', `/sessions/${enc(id)}/events` + (after ? `?after=${encodeURIComponent(after)}` : '')),
    tphSendMessage: (id, content) => tphCall('POST', `/sessions/${enc(id)}/messages`, { content }),
    tphAnswer: (id, callId, content) => tphCall('POST', `/sessions/${enc(id)}/answers`, { id: callId, content }),
    tphArchive: (id) => tphCall('POST', `/sessions/${enc(id)}/archive`, {}),
    tphStop: (id) => tphCall('POST', `/sessions/${enc(id)}/stop`, {}),
    // The session's Tool Groups: what the owner may switch and what is on; the
    // POST takes the whole list the owner wants on ([] switches every one off).
    tphGroups: (id) => tphCall('GET', `/sessions/${enc(id)}/groups`),
    tphSetGroups: (id, groups) => tphCall('POST', `/sessions/${enc(id)}/groups`, { groups }),
    tphStream: (id, after, handlers) => openTphStream(id, after, handlers),

    // Session
    login: (password) => call('POST', '/api/login', null, { password }),
    // No body: the *Panel views* contract declares none for a route that takes
    // no payload. The same rule for the three Task actions and the Endpoint
    // Settings reset below.
    logout: () => call('POST', '/api/logout'),
    whoami: () => call('GET', '/api/whoami'),

    // Projects and the board; the Task view; the human's actions
    projects: () => call('GET', '/api/projects'),
    // The Worker proposals view: the bundles waiting for a decision,
    // one bundle as every part with its outcome and the diff against the nearest
    // profile, and the human's approve (with an edited prompt, if any) and
    // reject with a reason. Nothing here writes a file: the approval's one
    // writer is agentctl.worker_proposals.approve, which the route calls.
    workerProposals: () => call('GET', '/api/worker-proposals'),
    workerProposal: (id) => call('GET', `/api/worker-proposals/${enc(id)}`),
    approveWorkerBundle: (id, promptText) => call('POST', `/api/worker-proposals/${enc(id)}/approve`, null,
      promptText === undefined || promptText === null ? {} : { prompt_text: promptText }),
    rejectWorkerBundle: (id, reason) => call('POST', `/api/worker-proposals/${enc(id)}/reject`, null, { reason }),
    // Deprecation is the softer human act on the review surface: keep
    // the plans that exist, refuse the new ones. Each act records its own row
    // with the reason; un-deprecating writes its own row rather than editing the
    // first, and neither is a profile's retirement.
    deprecateWorker: (id, reason) => call('POST', `/api/worker-proposals/${enc(id)}/deprecate`, null, { reason }),
    undeprecateWorker: (id, reason) => call('POST', `/api/worker-proposals/${enc(id)}/undeprecate`, null, { reason }),

    // The Release view: the release in force, the one before it and the
    // smoke state, and one control that ASKS for a rollback. The panel never
    // deploys: the rollback itself is `agentctl release rollback`, the human's
    // command.
    release: () => call('GET', '/api/release'),
    rollback: (to) => call('POST', '/api/release/rollback', null, { to }),
    // The Deploy view: a request is a file the runner on the host takes; the
    // panel never deploys, and reads the runner's record back.
    // The home page: every project's waiting work, load, cost and health.
    home: () => call('GET', '/api/home'),
    deploy: () => call('GET', '/api/deploy'),
    deployStart: (body) => call('POST', '/api/deploy', null, body),
    deployRefresh: () => call('POST', '/api/deploy/refresh', null, {}),
    deployJob: (id) => call('GET', `/api/deploy/jobs/${enc(id)}`),
    deployCancel: (id) => call('POST', `/api/deploy/jobs/${enc(id)}/cancel`, null, {}),
    // A project is a file: New writes config/projects/<slug>.yaml and
    // Delete removes it. Neither touches the queue; the answer says which
    // order (bootstrap, and stopping the loop) comes next.
    createProject: (body) => call('POST', '/api/projects', null, body),
    deleteProject: (slug) => call('DELETE', `/api/projects/${enc(slug)}`),
    board: (project) => call('GET', '/api/board', { project }),
    task: (id) => call('GET', `/api/tasks/${enc(id)}`),
    taskAction: (id, action) => call('POST', `/api/tasks/${enc(id)}/${action}`),
    // The person's unlink of one Blocking Relation: Task `id` no longer waits on
    // `blocker`. The queue's own function refuses what it may not do.
    unlinkBlocking: (id, blocker) => call('POST', `/api/tasks/${enc(id)}/unlink`, null, { blocker }),
    // The owner's approval of a parked Task's specification: the hash that was
    // read, and — for a `protected` Task — the protected paths it may change.
    approveSpec: (id, body) => call('POST', `/api/tasks/${enc(id)}/approve`, null, body),
    // The human's stop of a claimed or building Task, bound to the execution
    // (its claim epoch) the Task view showed: it ends at its next Worker boundary.
    stopTask: (id, epoch) => call('POST', `/api/tasks/${enc(id)}/stop`, null, { epoch }),

    // The Filed rail beside the Planning view's conversation, and the
    // human's edit of a parked Task. The list is the panel's own read of what a
    // Planner session filed (`tasks.planner_session`); the edit is validated by
    // `plan_from_intent` exactly as `create_task` is, and changes nothing when
    // it is refused.
    planningTasks: (session) => call('GET', `/api/planning/sessions/${enc(session)}/tasks`),
    // The plan's two actions: one approval that names every draft of the
    // session with the hash that was read, and one release of every approved
    // Task. Each Task still passes the human's own function, once.
    planApprove: (session, specs) => call('POST', `/api/planning/sessions/${enc(session)}/approve`, null, { specs }),
    planRelease: (session) => call('POST', `/api/planning/sessions/${enc(session)}/release`, null, {}),
    // The owner's go: every draft approved by the hash that was read and every
    // parked Task of the plan released, as one action, all or nothing. It
    // merges nothing.
    planGo: (session, specs) => call('POST', `/api/planning/sessions/${enc(session)}/go`, null, { specs }),
    // The owner's end of a plan: every Task of it that runs or waits is
    // cancelled or stopped, at once; the ones with a pull request are left.
    planCancel: (session) => call('POST', `/api/planning/sessions/${enc(session)}/cancel`, null, {}),
    editTask: (id, fields) => call('POST', `/api/tasks/${enc(id)}/edit`, null, fields),

    // Builder control
    builder: () => call('GET', '/api/builder'),
    control: (slug, desired) => call('POST', `/api/builder/${enc(slug)}/control`, null, { desired }),

    // Metrics and cost
    metrics: (project, limit) => call('GET', '/api/metrics', { project, limit }),
    cost: (days) => call('GET', '/api/cost', { days }),

    // The Planner's own figures: sessions, filed Tasks, refusals,
    // withdrawals, the human's cancels and edits before release, first-attempt
    // green, reads, probes and tokens, each from the rows and events that hold it.
    plannerMetrics: (project) => call('GET', '/api/metrics/planner', { project }),


    // Profiles
    profiles: () => call('GET', '/api/profiles'),
    profile: (name) => call('GET', `/api/profiles/${enc(name)}`),
    saveProfile: (name, profile) => call('PUT', `/api/profiles/${enc(name)}`, null, profile),
    // Retirement is a recorded human act, never a deleted file: each
    // call carries the human's reason, and the answer carries the bit the view
    // draws its one control from.
    retireProfile: (name, reason) => call('POST', `/api/profiles/${enc(name)}/retire`, null, { reason }),
    unretireProfile: (name, reason) => call('POST', `/api/profiles/${enc(name)}/unretire`, null, { reason }),

    // Debug
    debugExecutions: () => call('GET', '/api/debug/executions'),
    debugEvents: (task, epoch, after) => call('GET', `/api/debug/executions/${enc(task)}/${enc(epoch)}`, { after }),
    debugWhy: (task, attempt) => call('GET', `/api/debug/why/${enc(task)}`, { attempt }),
    blob: (path) => call('GET', '/api/debug/blob', { path }, undefined, { as: 'text' }),

    // A Task's Evidence Packages: the list, and one manifest. The archive is a
    // plain link — the browser downloads it with the session's own cookie.
    evidence: (task) => call('GET', `/api/evidence/${enc(task)}`),
    evidenceManifest: (task, epoch) => call('GET', `/api/evidence/${enc(task)}/${enc(epoch)}/manifest`),
    evidenceArchive: (task, epoch, proof) => `/api/evidence/${enc(task)}/${enc(epoch)}/package.tar.gz` + (proof ? `?proof=${enc(proof)}` : ''),

    // The narrow first-party health board: each service's claim with
    // its instance and served state, and the names reported not covered.
    health: () => call('GET', '/api/health'),

    // Skills
    suggestions: (project) => call('GET', '/api/skills/suggestions', { project }),
    proposals: (project) => call('GET', '/api/skills/proposals', { project }),
    proposal: (id) => call('GET', `/api/skills/proposals/${enc(id)}`),
    approve: (id, body) => call('POST', `/api/skills/proposals/${enc(id)}/approve`, null, body === undefined ? {} : { body }),
    reject: (id, reason) => call('POST', `/api/skills/proposals/${enc(id)}/reject`, null, { reason }),
    skills: () => call('GET', '/api/skills'),
    retire: (id, reason) => call('POST', `/api/skills/${enc(id)}/retire`, null, { reason }),
    dismiss: (id, reason) => call('POST', `/api/skills/suggestions/${enc(id)}/dismiss`, null, { reason }),
    reopen: (key) => call('POST', '/api/skills/reopen', null, { key }),
    /** target is {attempt: id} or {task: id}; note is the human's own words. */
    suggest: (target, note) => call('POST', '/api/skills/suggest', null, Object.assign({}, target, { note: note || '' })),

    // The stocktake, the human's own proposal and the replay gate.
    stocktake: () => call('GET', '/api/skills/stocktake'),
    verdict: (id, verdict, into, note) => call('POST', `/api/skills/${enc(id)}/verdict`, null,
      { verdict, into: into === undefined ? null : into, note }),
    proposeHuman: (proposal) => call('POST', '/api/skills/proposals/human', null, proposal),
    replay: () => call('GET', '/api/replay'),
    promote: (sha256) => call('POST', '/api/replay/promote', null, { sha256 }),

    // Documentation units
    docUnits: (project) => call('GET', '/api/docs/units', { project }),
    refreshDocs: (project, units) => call('POST', '/api/docs/refresh', null, { project, units }),

    // The reader: one unit with its links and backlinks, and a search
    docPage: (project, path) => call('GET', '/api/docs/page', { project, path }),
    docSearch: (project, q, limit) => call('GET', '/api/docs/search', { project, q, limit }),

    // The Architecture section: the latest snapshot, and its Mermaid text
    architecture: (slug) => call('GET', `/api/projects/${enc(slug)}/architecture`),

    // The Code graph section: the latest Code-Graph Snapshot's own facts
    codegraph: (slug) => call('GET', `/api/projects/${enc(slug)}/codegraph`),

    // The Decision Record section: the record read at the default branch's
    // head, its link check, and the Planner's proposals — read-only
    decisions: (slug) => call('GET', `/api/projects/${enc(slug)}/decisions`),

    // The public-source pass's lessons, and the counts behind them
    lessons: (pass, project) => call('GET', '/api/lessons', { pass, project }),

    // A project's settings: every setting with its value and its layer,
    // and a save that names the revision it read (a stale one is a 409).
    projectSettings: (slug) => call('GET', `/api/projects/${enc(slug)}/settings`),
    saveProjectSettings: (slug, revision, changes) =>
      call('PUT', `/api/projects/${enc(slug)}/settings`, null, { revision, changes }),

    // What an agent proposed, and the human's decision on it
    settingProposals: (project, state) => call('GET', '/api/settings/proposals', { project, state }),
    approveSetting: (id) => call('POST', `/api/settings/proposals/${enc(id)}/approve`, null, {}),
    rejectSetting: (id, reason) => call('POST', `/api/settings/proposals/${enc(id)}/reject`, null, { reason }),

    // A Task's messages through the message gate, and the human's note
    taskMessages: (id) => call('GET', `/api/tasks/${enc(id)}/messages`),
    taskNote: (id, note) => call('POST', `/api/tasks/${enc(id)}/note`, null, { note }),

    // The MCP servers the Planner has, described without probing them
    mcp: () => call('GET', '/api/mcp'),

    // The exchange with an External Client, and the reach it is on:
    // the messages in order, with their author, their time and their flags, and
    // the deployment facts as states. The credential's value is never in it.
    boardMessages: (after, limit) => call('GET', '/api/board-messages', { after, limit }),

    // Endpoint Settings; a save is probed by the builder before it is written
    endpoints: () => call('GET', '/api/endpoints'),
    saveEndpoint: (name, settings) => call('PUT', `/api/endpoints/${enc(name)}`, null, settings),
    resetEndpoint: (name) => call('POST', `/api/endpoints/${enc(name)}/reset`),
    saveProvider: (name, provider) => call('PUT', `/api/providers/${enc(name)}`, null, provider),
  };

  TS.api = api;
})();
