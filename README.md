# gristle

Finds the tough bits in a dependency tree. Local, no account, no upload.

Most supply-chain compromises don't arrive as a zero-day. They arrive as a
typosquat published last Tuesday, or a package that changed hands and grew a
`postinstall` script. `npm audit` covers known CVEs and nothing else.

gristle scores every package in a lockfile on the things that actually precede
a compromise, so the review can happen before install.

```
$ gristle scan
84 critical npm colorz@1.4.1
61 high npm event-streaam@2.0.3
47 high pypi reqeusts@2.31.0
29 medium npm left-pad@1.3.0
```
## install
```
pipx install git+https://github.com/zxlpvx/gristle
No runtime dependencies. Python 3.9+.
```
## use
```
gristle scan # walks the current tree for lockfiles
gristle scan path/to/app # one directory
gristle scan --explain # show why each package scored
gristle diff old.lock new.lock
```
`diff` is the one worth wiring into CI. Point it at the lockfile from `main`
and the one in the PR, and it only scores packages whose version moved or that
appeared for the first time — which is the actual review surface of a dependency
bump.

gristle diff <(git show main:package-lock.json) package-lock.json --fail-on high

## scoring
```
| signal | weight |
|---|---|
| published under 30 days ago | 30 |
| within one edit of a popular name | 25 |
| major version bump | 25 |
| deprecated or yanked | 20 |
| no maintainer on record | 20 |
| runs an install script | 18 |
| single maintainer | 14 |
| under 200 weekly downloads | 12 |
| published under 180 days ago | 10 |
| no repository URL | 10 |

Capped at 100. Bands: `ok` `low` `medium` `high` `critical`.
```
## exit codes
```
`0` clean or below threshold, `1` something at or above `--fail-on`, `2` usage.
```
## supported
```

`package-lock.json` `npm-shrinkwrap.json` `yarn.lock` `pnpm-lock.yaml`
`requirements.txt` `poetry.lock` `Cargo.lock` `go.sum`
```

Registry metadata comes from npm, PyPI and crates.io. Go modules only get the
typosquat check. Everything is cached for a day under `~/.cache/gristle` and
`--offline` runs entirely from that cache.

## caveats
This is a triage tool, not a verdict. A solo-maintainer package with an install
script is most of npm. Use the score to decide where to read the diff, not to
auto-reject.

