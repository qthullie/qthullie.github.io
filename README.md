# qthullie.github.io

Plain HTML, no CSS, no JavaScript. English at `/`, French at `/fr/`.

The pages are written by `build.py` from my public GitHub repositories and
`site.json`. The `sync` workflow runs it every Monday, on any change to those
two files, or by hand from the Actions tab, and commits the result.

- New public repository: appears on the next sync, with its GitHub description.
- French text, a shorter line, extra links: add it under `projects` in `site.json`.
- Hide a repository: add its name to `hide`.
- Something that is not a repository: add it to `extra`.

Local build: `python build.py` (Python 3.10+, standard library only).
