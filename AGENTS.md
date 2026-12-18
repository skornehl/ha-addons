# AGENTS.md

Add-on repository for Home Assistant. Most add-ons are the backend of one of
Sebastian's own HACS integrations, which live in their own repositories.
`bambulab_bmcu_watcher` is standalone and licensed AGPL-3.0-or-later (own
`LICENSE` in its folder, Python tests in `bambulab_bmcu_watcher/tests`); the
rest of the repository is MIT.
`gdpr_broker_requests` is standalone as well (MIT, Python tests in
`gdpr_broker_requests/tests`); tests and fixtures there use placeholder
personal data only.

## Shared rules

The same in all of Sebastian's repositories.

- **Branches and commits:** Conventional Commits, branch `<type>/<slug>`,
  never push to the default branch. Every change is a pull request.
- **Author:** commits are authored and committed as Sebastian Kornehl with
  his private address. The address is not written in any file of the
  repository: set `user.name` and `user.email` repo-locally from your own
  configuration before the first commit, and ask if you do not have it.
- **No agent lines:** no `Co-Authored-By`, "Generated with" or session link
  in commits, pull request descriptions or comments. The "AI assisted" badge
  in the README says it once for the whole project.
- **Language:** English in code, comments, docs, commits and pull requests;
  other languages only in the translation files. Short, plain sentences: a
  pull request description says what changes and why, not the diff again.
- **Data:** tests, fixtures, examples, screenshots and docs use invented
  values only. Never real names, addresses, meter readings, prices, bills,
  serial numbers, MAC addresses or entity IDs of his home, not even rounded.
- **Automated code reviewers:** judge each finding. Fix real bugs and risks,
  decline the rest with one line, one round. Before a merge, read every
  review, comment and thread, also the ones that came in late.
- **Merge, release, install:** merge only when Sebastian allows it, after
  the checks are green and every review is read. A release, an install into
  his Home Assistant and anything posted in his name (comments, issues, pull
  requests in other repositories) need his explicit word every time.
- **Before pushing:** run the checks CI runs (see below).
- **Any machine:** the work moves between Linux and Windows. Line endings are
  LF (`.gitattributes`), paths in docs and scripts use forward slashes, and
  scripts are Python rather than shell-only tools. No absolute paths of one
  machine.

## Rules for add-ons in this repository

- **Every change to an add-on bumps its `version` in `config.yaml`** and adds
  an entry to its `CHANGELOG.md`. The Supervisor only offers an update when
  the version changes.
- **The hostname prefix is `6dc2c37d`** (`sha1(repository URL)[:8]`), so an
  add-on with slug `foo_bar` is reachable at `http://6dc2c37d-foo-bar:<port>`.
  Integrations use that as their default bridge URL. Renaming or moving this
  repository changes the prefix and breaks every installation.
- Do not publish host ports unless something outside Home Assistant needs
  them: integrations use the internal add-on network.
- A new add-on: new folder with `config.yaml`, `Dockerfile`, `README.md` or
  `DOCS.md`, `CHANGELOG.md`; add it to the README table and the CI matrix.
