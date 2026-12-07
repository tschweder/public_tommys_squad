"""agentctl/skill_health.py — is a skill earning its place?

Skills are measured: the attempt record answers the question.
Every attempt already records the skill versions it carried
(``attempts.skills`` as ``[{"skill": name, "version": n}]``); this
module turns those rows into the comparison the panel shows:

- ``with_rate`` — the gate pass rate of the attempts in the window whose
  ``skills`` column names this version;
- ``without_rate`` — the pass rate of the attempts in the window on the **same
  project and Stage type** that name **no version of this skill**;
- the sample sizes (``with_n``, ``without_n``);
- ``declining`` — true when ``with_rate`` is below ``without_rate`` by more
  than :data:`DECLINE_MARGIN`, with at least :data:`MIN_SAMPLES` samples on
  each side.

Four decisions left to the code, stated so a reader does not have to
guess them:

1. **A running attempt has no verdict, so it is not scored.** The pass rate is
   over attempts that concluded (``outcome`` other than ``running``). Counting
   an in-flight attempt as a failure would invent a gate result, and would make
   the measurement flicker while a build is running (the verdict is a
   column written when the work happens). An ``infra_error`` is a concluded
   attempt and is in the denominator, and it is not a pass — "pass" is
   ``outcome = 'pass'``.
2. **The baseline is empirical.** "The same project and Stage type" means the
   ``(project, Stage type)`` pairs in which this version was actually carried.
   A different project or a different Stage type is not the comparison, so it
   is not in the denominator.
3. **Every approved version is measured**, including a retired skill's: the
   history is still history. The caller decides what to show; a version nothing
   has carried reads zero samples rather than a number invented from the
   baseline alone.
4. **The window is ``attempts.started_at``**, trailing from now.

It reads the queue and nothing else: no write, no table of its own, no model
call, no tokens. The numbers are evidence for the human deciding whether to
keep, revise or retire a skill — **nothing acts on them**,
and no function here retires or changes a skill.

One consequence of that record, named rather than hidden: ``attempts.skills``
carries a skill's *name* and version, not its scope, so two different skills
that share a name and a version — a global one and a project's — are counted
for both. The record is what it is; this module does not invent an identity the
row does not carry.
"""

from __future__ import annotations

from agentctl import debuglog

COMPONENT = "skills"

# The trailing window the comparison covers, in days: the panel serves one
# month of history by default ("over a trailing window").
WINDOW_DAYS = 30

# "Declining" needs a sample on each side, and a margin worth reading. Below
# the sample size a rate is a coin toss, not evidence, and the route answers
# null for it.
MIN_SAMPLES = 5
DECLINE_MARGIN = 0.1

# The separator inside a "name<sep>version" key. A skill name is kebab-case, so
# a unit separator can never appear in one; pairing name and version in one
# element is what keeps an attempt that carried skill A version 1 from
# satisfying "skill B version 1" (the mistake two independent arrays invite).
_SEP = chr(31)

# Every approved version of every skill: its identity, its name and the moment
# it became a version. Retired skills' versions are here too (decision 3).
_APPROVED = (
    "SELECT s.id, s.name, v.version FROM skills s"
    " JOIN skill_versions v ON v.skill_id = s.id ORDER BY s.id, v.version"
)

# The comparison for one version. ``win`` is the window's attempts that reached
# a Stage, with the skills each carried; ``pairs`` is the (project, Stage type)
# pairs this version was carried in. ``keys`` and ``names`` are the element
# arrays; ``COALESCE`` because an attempt that carried no skill has ``NULL``
# here, not false, and it is exactly a baseline attempt.
_HEALTH = """
WITH win AS (
    SELECT a.outcome, t.project_id, st.type, j.names, j.keys
    FROM attempts a
    JOIN tasks t ON t.id = a.task_id
    JOIN task_stages st ON st.id = a.stage_id
    LEFT JOIN LATERAL (
        SELECT array_agg(e->>'skill') AS names,
               array_agg((e->>'skill') || chr(31) || (e->>'version')) AS keys
        FROM jsonb_array_elements(
            CASE WHEN jsonb_typeof(a.skills) = 'array'
                 THEN a.skills ELSE '[]'::jsonb END) e
    ) j ON true
    WHERE a.outcome <> 'running'
      AND a.started_at >= now() - make_interval(days => %(days)s)
),
pairs AS (
    SELECT DISTINCT project_id, type FROM win
    WHERE COALESCE(%(key)s = ANY(keys), false)
)
SELECT
    (SELECT count(*) FROM win
        WHERE COALESCE(%(key)s = ANY(keys), false))::int AS with_n,
    (SELECT count(*) FROM win
        WHERE COALESCE(%(key)s = ANY(keys), false)
          AND outcome = 'pass')::int AS with_pass,
    (SELECT count(*) FROM win
        WHERE NOT COALESCE(%(name)s = ANY(names), false)
          AND (project_id, type) IN (SELECT project_id, type FROM pairs))::int
        AS without_n,
    (SELECT count(*) FROM win
        WHERE NOT COALESCE(%(name)s = ANY(names), false)
          AND outcome = 'pass'
          AND (project_id, type) IN (SELECT project_id, type FROM pairs))::int
        AS without_pass
"""


def _rate(passes: int, samples: int) -> float | None:
    """A pass rate, or ``None`` when there is nothing to divide by."""
    return None if samples == 0 else passes / samples


def health(conn, window_days: int = WINDOW_DAYS) -> list[dict]:
    """One measured entry per approved skill version.

    Each entry is ``{"skill_id", "version", "with_n", "without_n", "with_rate",
    "without_rate", "declining"}``. The rates are ``None`` when that side has no
    sample, and ``declining`` is false unless both sides reach
    :data:`MIN_SAMPLES` and the gap is wider than :data:`DECLINE_MARGIN`. The
    caller applies its own presentation rule — the panel serves ``null`` for a
    sample too small to read.

    Read-only: no write, no model, no tokens.
    """
    days = max(0, int(window_days))
    measured: list[dict] = []
    for skill_id, name, version in conn.execute(_APPROVED).fetchall():
        with_n, with_pass, without_n, without_pass = conn.execute(
            _HEALTH,
            {"days": days, "key": f"{name}{_SEP}{version}", "name": name},
        ).fetchone()
        with_rate = _rate(with_pass, with_n)
        without_rate = _rate(without_pass, without_n)
        measured.append({
            "skill_id": skill_id,
            "version": version,
            "with_n": with_n,
            "without_n": without_n,
            "with_rate": with_rate,
            "without_rate": without_rate,
            "declining": (
                with_n >= MIN_SAMPLES
                and without_n >= MIN_SAMPLES
                and with_rate is not None
                and without_rate is not None
                and without_rate - with_rate > DECLINE_MARGIN
            ),
        })
    debuglog.emit(COMPONENT, "skills.health", window_days=days,
                  versions=len(measured),
                  compared=sum(1 for entry in measured
                               if entry["with_n"] >= MIN_SAMPLES
                               and entry["without_n"] >= MIN_SAMPLES),
                  declining=sum(1 for entry in measured if entry["declining"]))
    return measured
