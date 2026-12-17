# Task {task_id} — {task_title}

## The Scheduler's facts — verified, not the Worker's word

Everything under this heading was recorded by the Scheduler from its own run:
the gate it computed in its own checkout, the Acceptance Command it ran itself
in a fresh Sandbox, and the files it diffed. Nothing a model wrote appears here.

Stage: {stage} ({stage_type})
Worker: {worker} of {worker_count}
Profile: {profile}
Attempt: {attempt}
Gate: {gate}
Detail: {detail}
Model endpoint: {endpoint}
Exit code: {exit_code}
Tests: {tests_total} total, {tests_failed} failed, {tests_errors} errors
Duration: {duration}
Acceptance command: {acceptance}
{failing_alike}
Last 50 lines of output:

{output_tail}

Changed files:

{changes}

Frozen files:

{frozen}

Findings — advisory (they change no verdict):

{findings}
{specification_hint}
## The model's words — unverified, they change no verdict

Everything under this heading was written by a model. It is evidence to read and
never a fact here: no gate read it, and nothing below changes a verdict, a retry
or a Task's state.

Independent review — untrusted model text:

{review}

Worker's note:

{note}
