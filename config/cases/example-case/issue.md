# `slugify` drops a trailing digit

`slugify("Release 2")` answers `release` and the `2` is lost, so two releases
get one slug. Expected: `release-2`.

This is the example case's issue text. A real case carries the upstream issue's
own words here, verbatim and fetched once; the Planner is handed them as data.
