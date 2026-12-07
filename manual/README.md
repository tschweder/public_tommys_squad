# manual/ — the operator's manual

An illustrated guide for the person running tommy's squad: what each part is for, what you do
with it, and what the system does on its own. Every screen in it was captured from a running
stack; none is a mock-up.

**Where the pictures come from.** The panel screenshots (Figures 1–22) were taken in December 2026
from the code in this repository, running over a throwaway database of demo data: invented projects
(`demo-shop`, `notes-api`, `todo-cli`), invented Tasks, a placeholder endpoint and placeholder model
names, and a scripted stand-in for the Planner's model. The two forge screenshots (Figures 23–24)
and the worked example are a real run from September 2026, on an earlier version. Where the manual
and the repository's [`README`](../README.md) disagree, the README and the code are right. The
vocabulary is defined in [`CONTEXT.md`](../CONTEXT.md).

## Read it

| File | What it is |
|---|---|
| [`index.html`](index.html) | The manual. References the screenshots as `shots/*.png` and the logo beside it, so keep the folder together. |

Open it in a browser. It follows your system's light or dark setting and prints cleanly
(each `h2` starts a new page).

## What it covers

1. About this manual, and where its pictures come from
2. What tommy's squad is — the four promises, the services, the vocabulary, a Task's states
3. Bringing it up — requirements, `.env`, `docker compose up`, first sign-in, adding a project, profiles and endpoints, the test command
4. The panel, view by view, with screenshots
5. A worked example, end to end — one Task of the shipped `proof` project, from a sentence to a merged commit, with its numbers; then the same story when it fails
6. Day-two operations — what needs you, the three human actions, pausing the builder, reading a failed Task, the skill lifecycle, backups
7. Command reference
8. Troubleshooting
9. Index of figures

## Regenerating it

The screenshots are plain PNGs in [`shots/`](shots/) and are neither annotated nor retouched, so a
replacement drops straight in. To redo one: open the panel, reach the same state, and capture the
viewport at 1440 × 1040, in the light theme.
