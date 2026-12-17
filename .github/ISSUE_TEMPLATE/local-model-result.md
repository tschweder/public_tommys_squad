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

The preset you ran (`gpu` or `cpu`), and anything you set by hand beyond it:
Endpoint Settings other than the example in docs/LOCAL.md, project settings,
the model server's own options (its context size, threads, slots).

## Anything that broke

A refusal, a crash or a step of docs/LOCAL.md that did not work as written,
with the command's own words.
