---
name: Local model result
about: Report a Local Trial of tommy's squad with your own model on your own hardware
title: "Local model result: <model> on <hardware>"
---

<!--
Thank you for running a Local Trial. docs/LOCAL.md ("A Local Trial") says how:

    python3 scripts/bench/host.py --here trial --preset cpu    # or --preset gpu

The command writes two files under bench-results/trial-<run>/ in your checkout:
result.json and result.md. They hold no source code, no prompt text, no address
and no key; the command checks every line before it writes them. Read both
before you share them all the same.
-->

## The result file

Attach `result.json` here (drag the file into this box).

## The result, as it reads

Paste the whole of `result.md` here.

## What you changed

The preset you ran (`gpu` or `cpu`), and anything you set by hand beyond it,
as named values only:

- of your Endpoint Settings: `provider`, `context_window`, `max_output`,
  `request_timeout`, `briefing`, `temperature` and `reasoning`, where you set
  them;
- project settings you changed, by their key (`gates.matrix.mode: advisory`);
- the model server's own options: its context size, threads and slots.

Leave out `base_url`, the server's address, any host name and any key:
this issue is public. Do not paste a settings file whole.

If `result.md` says no GPU was found, write the GPU the model ran on here.

## Anything that broke

A refusal, a crash or a step of docs/LOCAL.md that did not work as written,
with the command's own words.
