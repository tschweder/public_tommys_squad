"""tests/public/conftest.py — the public-source pass's foundation.

**This suite spends money.** The pass hands a real issue from a foreign
repository to the Planner, watches an ordinary Task through the ordinary gates and
grades it with the fix's own held-back test — so it calls a real model and imports a
repository into this deployment's own Forgejo. It runs only under
``TOMSQUAD_PUBLIC=1``; ``tests/conftest.py`` collects this directory under nothing
else, the ``public`` marker keeps it out of every other tier, and ``--full`` never
implies it. ``tests/public/test_public_source_guard.py`` proves all three.

THE GUARD, and why it is not behind the switch
==============================================

``check_env`` resolves every key the pass needs through ``agentctl.config``'s own
functions — never by parsing ``.env`` here — and refuses by **name** when one is
missing or a placeholder. It creates nothing, needs no stack, and deliberately needs
no switch: it exists to tell a person what to set **before** they ask for a run that
costs money, and a guard that could not answer until after they opted in would tell
them too late. It never re-implements ``config.require``'s rule, invents no default to
make a run start, and never puts a value — real or placeholder — into its message.

The Workers' and the Planner's model keys (``WORKER_*``, ``PLANNER_*``) are not in this
list on purpose, and their absence is a fact about the deployment rather than a
loophole: they are read in the ``builder`` and the ``tph`` container, never in the
``check`` service that runs this pass. Requiring them here would
refuse a deployment that is correctly configured.
"""

from __future__ import annotations

import os

import pytest

from _support import requires_public

#: The switch sits on the directory in ``tests/conftest.py``; this re-exports the
#: marker so a test in this directory wears it by asking its own conftest.
PUBLIC = requires_public

#: The keys a run needs, by name and in the order a human would set them. They are
#: read through ``agentctl.config``'s own resolution — never by parsing ``.env``
#: here — and a missing one is a refusal naming the key, never a default invented
#: to make the run start.
REQUIRED_KEYS = (
    "POSTGRES_HOST", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB",
    "BUILDER_DB_PASSWORD", "PANEL_DB_PASSWORD", "PLANNER_DB_PASSWORD",
    "FORGEJO_ROOT_URL", "FORGEJO_ADMIN_USER", "FORGEJO_ADMIN_PASSWORD",
    "FORGEJO_BOT_USER",
)


class PublicSourceRefused(RuntimeError):
    """The pass cannot start, and nothing was created to find that out.

    Raised rather than skipped, so the refusal is a value a test can assert on: a
    skip's message is read by nobody, and this is the one message a person gets
    when their deployment is half-configured.
    """


def refusal_for(name, value) -> str:
    """One sentence: the key's name, whether it is unset or a placeholder, and
    how to set it.

    The value is never in it — not the placeholder, not a fragment of a real one.
    ``config.require`` is what decided this was unusable; this only says so in
    words a person can act on before they have started the stack.
    """
    why = ("is not set" if value is None
           else "is set to a placeholder rather than a value")
    return (f"The public-source pass needs {name} in .env: {name} {why}. "
            f"Set it in .env, start the stack again, and run the pass with "
            f"TOMSQUAD_PUBLIC=1. Nothing has been created.")


def check_env():
    """Every key this pass needs, resolved through ``agentctl.config``, or refuse.

    The guard is the session fixture every other one in this directory depends on,
    which is what makes the refusal *before* anything is created: a deployment
    missing a key cannot have imported a repository on its way to failing. It
    reads no ``.env`` of its own and invents no default.
    """
    from agentctl import config

    resolved = {}
    for name in REQUIRED_KEYS:
        try:
            resolved[name] = config.require(name)
        except config.ConfigError:
            raise PublicSourceRefused(refusal_for(name, os.environ.get(name))) from None
    return resolved


@pytest.fixture(scope="session")
def public_env():
    """The keys, or a skip that says exactly which one and why.

    A skip rather than a failure, because the switch ``TOMSQUAD_PUBLIC=1`` is the
    human's statement that the keys are there; if they are not, the run is absent
    rather than broken. The sentence names the key and never a value.
    """
    try:
        return check_env()
    except PublicSourceRefused as error:
        pytest.skip(str(error))
