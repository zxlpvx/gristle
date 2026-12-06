#!/usr/bin/env python3
"""gristle — surface the risky parts of a dependency tree before they ship."""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

VERSION = "0.1.0"
UA = f"gristle/{VERSION} (+https://github.com/zxlpvx/gristle)"
CACHE = Path(os.environ.get("GRISTLE_CACHE") or Path.home() / ".cache" / "gristle")
TIMEOUT = 12
DAY = 86400

LOCKFILES = {
    "package-lock.json": "npm",
    "npm-shrinkwrap.json": "npm",
    "yarn.lock": "npm",
    "pnpm-lock.yaml": "npm",
    "requirements.txt": "pypi",
    "poetry.lock": "pypi",
    "Cargo.lock": "crates",
    "go.sum": "golang",
}

# names people actually install, used for the typosquat check. keep it short,
# a long list just makes the edit-distance pass slower for no real gain.
POPULAR = {
    "npm": """react react-dom vue svelte next nuxt express koa fastify axios node-fetch
    lodash underscore moment dayjs chalk debug dotenv uuid yargs commander inquirer
    webpack vite rollup esbuild typescript eslint prettier jest vitest mocha
    puppeteer playwright electron socket.io ws mongoose sequelize prisma zod
    tailwindcss postcss autoprefixer styled-components framer-motion redux
    react-router rxjs graphql apollo-server cors helmet bcrypt jsonwebtoken
    passport nodemailer sharp jimp glob minimatch semver cross-env rimraf
    npm-run-all husky lint-staged""".split(),
    "pypi": """requests urllib3 numpy pandas scipy matplotlib flask django fastapi
    starlette uvicorn gunicorn sqlalchemy alembic pydantic pytest tox black flake8
    mypy ruff isort click typer rich colorama pyyaml toml jinja2 markupsafe
    pillow opencv-python boto3 botocore cryptography pyjwt passlib bcrypt
    beautifulsoup4 lxml scrapy selenium playwright aiohttp httpx redis celery
    psycopg2-binary pymongo scikit-learn torch tensorflow transformers
    huggingface-hub python-dotenv setuptools wheel twine""".split(),
}

BANDS = ("ok", "low", "medium", "high", "critical")
COLOR = {"ok": "2", "low": "36", "medium": "33", "high": "31", "critical": "91"}


@dataclass
class Hit:
    eco: str
    name: str
    version: str
    score: int = 0
    flags: list[str] = field(default_factory=list)

    @property
    def band(self) -> str:
        if self.score >= 70:
            return "critical"
        if self.score >= 45:
            return "high"
        if self.score >= 25:
            return "medium"
        if self.score > 0:
            return "low"
        return "ok"

    def bump(self, weight: int, flag: str) -> None:
        self.score = min(100, self.score + weight)
        if flag not in self.flags:
            self.flags.append(flag)


def _within_one(a: str, b: str) -> bool:
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        off = [i for i in range(len(a)) if a[i] != b[i]]
        if len(off) == 1:
            return True
        if len(off) == 2:
            i, j = off
            return j == i + 1 and a[i] == b[j] and a[j] == b[i]
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def _parse_npm_json(path: Path) -> dict[str, str]:
    out = {}
    data = json.loads(path.read_text())
    for key, meta in (data.get("packages") or {}).items():
        if not key or meta.get("link"):
            continue
        out[key.split("node_modules/")[-1]] = meta.get("version", "?")
    for name, meta in (data.get("dependencies") or {}).items():
        if isinstance(meta, dict) and meta.get("version"):
            out.setdefault(name, meta["version"])
    return out


def _parse_yarn(path: Path) -> dict[str, str]:
    out, cur = {}, None
    for line in path.read_text(errors="replace").splitlines():
        if line and not line[0].isspace():
            if not line.endswith(":"):
                continue
            spec = line[:-1].strip().strip('"')
            if spec.startswith("@"):
                cur = "@" + spec[1:].rsplit("@", 1)[0]
            else:
                cur = spec.rsplit("@", 1)[0]
            continue
        m = re.match(r'\s+version[:\s]+"?([^"\s]+)"?', line)
        if m and cur:
            out[cur] = m.group(1)
            cur = None
    return out


_PNPM = re.compile(r"^\s{2,}/?(@[^/\s]+/[^@\s(]+|[^@\s/:][^@\s(:]*)@(\d[^:(\s]*)")


def _parse_pnpm(path: Path) -> dict[str, str]:
    out = {}
    for m in _PNPM.finditer(path.read_text(errors="replace")):
        out.setdefault(m.group(1), m.group(2))
    return out


_REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*==\s*([^\s;#]+)")


def _parse_requirements(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(errors="replace").splitlines():
        if line.lstrip().startswith(("-", "#")):
            continue
        m = _REQ.match(line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _parse_toml_blocks(path: Path) -> dict[str, str]:
    out, cur = {}, None
    for line in path.read_text(errors="replace").splitlines():
        s = line.strip()
        if s == "[[package]]":
            cur = {}
            continue
        if cur is None:
            continue
        m = re.match(r'^(name|version)\s*=\s*"([^"]+)"', s)
        if m:
            cur[m.group(1)] = m.group(2)
            if "name" in cur and "version" in cur:
                out[cur["name"]] = cur["version"]
    return out


_GO = re.compile(r"^(\S+)\s+(v[^\s/]+)(?:/go\.mod)?\s+h1:")


def _parse_gosum(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(errors="replace").splitlines():
        m = _GO.match(line)
        if m:
            out.setdefault(m.group(1), m.group(2))
    return out


PARSERS = {
    "package-lock.json": _parse_npm_json,
    "npm-shrinkwrap.json": _parse_npm_json,
    "yarn.lock": _parse_yarn,
    "pnpm-lock.yaml": _parse_pnpm,
    "requirements.txt": _parse_requirements,
    "poetry.lock": _parse_toml_blocks,
    "Cargo.lock": _parse_toml_blocks,
    "go.sum": _parse_gosum,
}


def load(path: Path) -> tuple[str, dict[str, str]]:
    eco = LOCKFILES.get(path.name)
    if not eco:
        sys.exit(f"gristle: don't know how to read {path.name}")
    return eco, PARSERS[path.name](path)


def _cache_path(eco: str, name: str) -> Path:
    return CACHE / eco / (urllib.parse.quote(name, safe="") + ".json")


def _cached(eco: str, name: str, ttl: int, offline: bool):
    p = _cache_path(eco, name)
    try:
        if time.time() - p.stat().st_mtime < ttl:
            return json.loads(p.read_text())
    except (OSError, ValueError):
        pass
    if offline:
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return None
    return None


def _store(eco: str, name: str, data) -> None:
    p = _cache_path(eco, name)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data))
    except OSError:
        pass


def _get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError, TimeoutError):
        return None


def _meta(eco: str, name: str, ttl: int, offline: bool):
    data = _cached(eco, name, ttl, offline)
    if data is not None:
        return data
    if offline:
        return None
    if eco == "npm":
        raw = _get(f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='')}")
        if not raw:
            _store(eco, name, {})
            return {}
        latest = (raw.get("dist-tags") or {}).get("latest")
        v = (raw.get("versions") or {}).get(latest) or {}
        dl = _get(f"https://api.npmjs.org/downloads/point/last-week/{urllib.parse.quote(name, safe='')}")
        data = {
            "maintainers": len(raw.get("maintainers") or []),
            "created": (raw.get("time") or {}).get("created"),
            "install_script": bool(v.get("hasInstallScript") or (v.get("scripts") or {}).get("install")),
            "deprecated": bool(v.get("deprecated") or raw.get("deprecated")),
            "repo": v.get("repository") or raw.get("repository"),
            "downloads": (dl or {}).get("downloads"),
        }
    elif eco == "pypi":
        raw = _get(f"https://pypi.org/pypi/{urllib.parse.quote(name, safe='')}/json")
        if not raw:
            _store(eco, name, {})
            return {}
        info = raw.get("info") or {}
        stamps = [f.get("upload_time") for rel in (raw.get("releases") or {}).values() for f in rel]
        stamps = [s for s in stamps if s]
        data = {
            "maintainers": 1 if (info.get("maintainer") or info.get("author")) else 0,
            "created": min(stamps) if stamps else None,
            "install_script": False,
            "deprecated": bool(info.get("yanked")),
            "repo": (info.get("project_urls") or {}).get("Source"),
            "downloads": None,
        }
    elif eco == "crates":
        raw = _get(f"https://crates.io/api/v1/crates/{urllib.parse.quote(name, safe='')}")
        if not raw:
            _store(eco, name, {})
            return {}
        c = raw.get("crate") or {}
        data = {
            "maintainers": 1,
            "created": c.get("created_at"),
            "install_script": True,  # build.rs is always possible
            "deprecated": bool(c.get("yanked")),
            "repo": c.get("repository"),
            "downloads": c.get("downloads"),
        }
    else:
        data = {}
    _store(eco, name, data)
    return data


def _age_days(stamp) -> float | None:
    if not stamp:
        return None
    try:
        return (time.time() - time.mktime(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))) / DAY
    except (ValueError, OverflowError):
        return None


def score(hit: Hit, meta: dict, prev: str | None = None) -> Hit:
    if meta:
        age = _age_days(meta.get("created"))
        if age is not None:
            if age < 30:
                hit.bump(30, "fresh")
            elif age < 180:
                hit.bump(10, "young")
        m = meta.get("maintainers")
        if m == 0:
            hit.bump(20, "no-maintainer")
        elif m == 1:
            hit.bump(14, "solo-maintainer")
        if meta.get("install_script"):
            hit.bump(18, "install-script")
        if meta.get("deprecated"):
            hit.bump(20, "deprecated")
        if not meta.get("repo"):
            hit.bump(10, "no-repo")
        dl = meta.get("downloads")
        if isinstance(dl, int) and dl < 200:
            hit.bump(12, "low-downloads")

    base = hit.name.split("/")[-1].lower()
    for known in POPULAR.get(hit.eco, ()):
        if _within_one(base, known):
            hit.bump(25, f"~{known}")
            break

    if prev:
        try:
            a = [int(x) for x in prev.lstrip("v").split(".")[:1]]
            b = [int(x) for x in hit.version.lstrip("v").split(".")[:1]]
            if a and b and b[0] > a[0]:
                hit.bump(25, "major-bump")
        except ValueError:
            pass

    return hit


def _work(args, eco: str, name: str, version: str, prev: str | None) -> Hit:
    hit = Hit(eco, name, version)
    if args.offline and not _cache_path(eco, name).exists():
        hit.bump(0, "uncached")
        return hit
    meta = _meta(eco, name, args.cache_ttl, args.offline) or {}
    if not args.offline:
        time.sleep(0.04)
    return score(hit, meta, prev)


def paint(s: str, band: str, on: bool) -> str:
    if not on:
        return s
    return f"\x1b[{COLOR[band]}m{s}\x1b[0m"


def emit(hits: list[Hit], args) -> int:
    floor = BANDS.index(args.only)
    hits = [h for h in hits if BANDS.index(h.band) >= floor]
    hits.sort(key=lambda h: (-h.score, h.name))

    if args.json:
        print(json.dumps([{**h.__dict__, "band": h.band} for h in hits], indent=2))
    else:
        tty = sys.stdout.isatty() and not args.no_color
        for h in hits[: args.top]:
            row = f"{h.score:>3}  {h.band:<8}  {h.eco:<6}  {h.name}@{h.version}"
            print(paint(row, h.band, tty))
            if args.explain and h.flags:
                print("     " + ", ".join(h.flags))

    bad = [h for h in hits if BANDS.index(h.band) >= BANDS.index(args.fail_on)]
    if not args.json:
        print(f"\n{len(hits)} flagged, {len(bad)} at or above {args.fail_on}")
    return 1 if bad and args.fail_on != "ok" else 0


def run(pairs, args) -> int:
    hits = []
    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(_work, args, eco, n, v, prev) for eco, n, v, prev in pairs]
        for f in cf.as_completed(futs):
            hits.append(f.result())
    return emit(hits, args)


def cmd_scan(args) -> int:
    eco, deps = load(Path(args.path))
    if not deps:
        print("gristle: nothing found", file=sys.stderr)
        return 0
    return run([(eco, n, v, None) for n, v in deps.items()], args)


def cmd_diff(args) -> int:
    eco_a, old = load(Path(args.old))
    eco_b, new = load(Path(args.new))
    if eco_a != eco_b:
        sys.exit("gristle: lockfiles are from different ecosystems")
    pairs = [(eco_b, n, v, old.get(n)) for n, v in new.items() if old.get(n) != v]
    if not pairs:
        print("gristle: no changes")
        return 0
    return run(pairs, args)


def build() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gristle", description="audit dependency risk")
    p.add_argument("-v", "--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("-j", "--json", action="store_true")
        sp.add_argument("--offline", action="store_true")
        sp.add_argument("--no-color", action="store_true")
        sp.add_argument("--explain", action="store_true")
        sp.add_argument("--top", type=int, default=40)
        sp.add_argument("--workers", type=int, default=8)
        sp.add_argument("--cache-ttl", type=int, default=DAY)
        sp.add_argument("--only", choices=BANDS, default="low")
        sp.add_argument("--fail-on", choices=BANDS, default="high")

    s = sub.add_parser("scan", help="audit one lockfile")
    s.add_argument("path", nargs="?", default=".")
    common(s)
    s.set_defaults(fn=cmd_scan)

    d = sub.add_parser("diff", help="audit version changes between two lockfiles")
    d.add_argument("old")
    d.add_argument("new")
    common(d)
    d.set_defaults(fn=cmd_diff)
    return p


def main() -> int:
    args = build().parse_args()
    if args.cmd == "scan" and Path(args.path).is_dir():
        found = [p for p in Path(args.path).rglob("*") if p.name in LOCKFILES]
        if not found:
            sys.exit("gristle: no lockfile here")
        rc = 0
        for p in found:
            print(f"\n== {p}")
            args.path = str(p)
            rc |= cmd_scan(args)
        return rc
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
