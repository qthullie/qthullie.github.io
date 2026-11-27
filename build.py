"""Rebuild the site from the owner's public GitHub repositories.

Every public repository that is not a fork, not archived and not hidden in
site.json gets a line on the home page and a short page of links, in English
and in French. What the API cannot provide (French text, entries with no
repository, extra links) lives in site.json.

Runs weekly in .github/workflows/sync.yml. Locally: ``python build.py``.
Without GITHUB_TOKEN the API allows 60 requests an hour, enough for one build.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from html import escape
from http.client import HTTPMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import IO, Final
from urllib.parse import urlsplit

ROOT: Final = Path(__file__).resolve().parent
API: Final = "https://api.github.com"
JSON: Final = "application/vnd.github+json"
# Everything under these is rewritten on each build, so a deleted or hidden
# repository loses its page instead of leaving it behind.
GENERATED_DIRS: Final = ("projects", "fr")
# GitHub's own rule for repository names; checked because names become paths.
REPO_NAME: Final = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*")
HEADINGS: Final = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
CSP: Final = "default-src 'none'; base-uri 'none'; form-action 'none'"


@dataclass(frozen=True, slots=True)
class Words:
    lang: str
    prefix: str  # where this language lives, relative to the site root
    name: str  # the language, written in itself, for the switch link
    colon: str  # French sets a space before ":"
    title: str
    features: str
    links: str
    source: str
    demo: str
    tech: str
    language: str
    license: str
    changed: str
    updated: str
    contact: str
    months: tuple[str, ...]
    date_format: str

    def day(self, d: date) -> str:
        return self.date_format.format(day=d.day, month=self.months[d.month - 1], year=d.year)


EN: Final = Words(
    lang="en",
    prefix="",
    name="English",
    colon=":",
    title="{name}'s Home Page",
    features="Features",
    links="Links",
    source="Source code",
    demo="Demo",
    tech="Technical information",
    language="Language",
    license="License",
    changed="Last change",
    updated="last update",
    contact="Contact",
    months=("January", "February", "March", "April", "May", "June", "July",
            "August", "September", "October", "November", "December"),
    date_format="{month} {day}, {year}",
)
FR: Final = Words(
    lang="fr",
    prefix="fr/",
    name="Français",
    colon=" :",
    title="Page personnelle de {name}",
    features="Fonctionnalités",
    links="Liens",
    source="Code source",
    demo="Démo",
    tech="Informations techniques",
    language="Langage",
    license="Licence",
    changed="Dernière modification",
    updated="dernière mise à jour",
    contact="Contact",
    months=("janvier", "février", "mars", "avril", "mai", "juin", "juillet",
            "août", "septembre", "octobre", "novembre", "décembre"),
    date_format="{day} {month} {year}",
)
LANGUAGES: Final = (EN, FR)


@dataclass(frozen=True, slots=True)
class Link:
    label: str
    url: str


@dataclass(frozen=True, slots=True)
class Extra:
    """A home page entry with no repository behind it, linking straight out."""

    name: str
    url: str
    created: date
    blurb: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class Settings:
    """What site.json adds to a repository. Text is keyed by language, any of which may be absent."""

    blurb: Mapping[str, str]
    about: Mapping[str, str]
    features: Mapping[str, tuple[str, ...]]
    links: tuple[Link, ...]


NO_SETTINGS: Final = Settings(blurb={}, about={}, features={}, links=())


@dataclass(frozen=True, slots=True)
class Config:
    user: str
    name: str
    linkedin: str
    intro: Mapping[str, str]
    hide: frozenset[str]
    projects: Mapping[str, Settings]
    extras: tuple[Extra, ...]

    @property
    def site(self) -> str:
        return f"https://{self.user}.github.io/"


@dataclass(frozen=True, slots=True)
class Repo:
    name: str
    description: str
    url: str
    homepage: str | None
    language: str | None
    license: str | None
    created: date
    pushed: date


@dataclass(frozen=True, slots=True)
class Project:
    repo: Repo
    blurb: Mapping[str, str]
    about: Mapping[str, str]  # "" where site.json has no paragraph: the page shows the blurb
    features: Mapping[str, tuple[str, ...]]
    links: tuple[Link, ...]
    sections: tuple[Link, ...] | None  # README <h2>s; None when there is no README
    docs: tuple[Link, ...]


# --- parsing JSON from site.json and the API ---------------------------------

def _obj(value: object, what: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{what}: expected an object, got {value!r}")
    return value


def _list(value: object, what: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"{what}: expected a list, got {value!r}")
    return value


def _str(obj: Mapping[str, object], key: str) -> str:
    value = obj[key]
    if not isinstance(value, str):
        raise ValueError(f"{key}: expected a string, got {value!r}")
    return value


def _optional_str(obj: Mapping[str, object], key: str) -> str | None:
    value = obj.get(key)
    if value is None or value == "":  # GitHub sends "" for a cleared field
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key}: expected a string, got {value!r}")
    return value


def _is_web(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _web(url: str, what: str) -> str:
    if not _is_web(url):
        raise ValueError(f"{what}: not an http(s) URL: {url!r}")
    return url


def _sentence(text: str) -> str:
    text = text.strip()
    return text if not text or text[-1] in ".!?" else text + "."


def _texts(obj: Mapping[str, object]) -> dict[str, str]:
    """The per-language strings an entry of site.json gives, keyed "en", "fr"."""
    return {w.lang: text for w in LANGUAGES if (text := _optional_str(obj, w.lang)) is not None}


def _all_languages(obj: Mapping[str, object], what: str) -> dict[str, str]:
    texts = _texts(obj)
    missing = [w.lang for w in LANGUAGES if w.lang not in texts]
    if missing:
        raise ValueError(f"{what}: no text for {', '.join(missing)}")
    return {lang: _sentence(text) for lang, text in texts.items()}


def _strings(value: object, what: str) -> tuple[str, ...]:
    items = _list(value, what)
    if not all(isinstance(item, str) for item in items):
        raise ValueError(f"{what}: expected a list of strings, got {items!r}")
    return tuple(str(item) for item in items)


def _settings(entry: Mapping[str, object], name: str) -> Settings:
    about = _obj(entry.get("about", {}), f"{name} about")
    features = _obj(entry.get("features", {}), f"{name} features")
    return Settings(
        blurb=_texts(entry),
        about=_texts(about),
        features={
            w.lang: tuple(_sentence(item) for item in _strings(features[w.lang], f"{name} features"))
            for w in LANGUAGES
            if w.lang in features
        },
        links=tuple(
            Link(_str(link, "label"), _web(_str(link, "url"), f"{name} link"))
            for link in (_obj(item, f"{name} link") for item in _list(entry.get("links", []), f"{name} links"))
        ),
    )


def load_config(path: Path) -> Config:
    raw = _obj(json.loads(path.read_text(encoding="utf-8")), path.name)
    projects = {
        name: _settings(_obj(value, name), name)
        for name, value in _obj(raw.get("projects", {}), "projects").items()
    }
    extras = tuple(
        Extra(
            name=_str(extra, "name"),
            url=_web(_str(extra, "url"), "extra url"),
            created=date.fromisoformat(_str(extra, "created")),
            blurb=_all_languages(extra, _str(extra, "name")),
        )
        for extra in (_obj(item, "extra") for item in _list(raw.get("extra", []), "extra"))
    )
    return Config(
        user=_str(raw, "user"),
        name=_str(raw, "name"),
        linkedin=_web(_str(raw, "linkedin"), "linkedin"),
        intro=_all_languages(_obj(raw["intro"], "intro"), "intro"),
        hide=frozenset(_strings(raw.get("hide", []), "hide")),
        projects=projects,
        extras=extras,
    )


# --- GitHub API ---------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib replays the Authorization header to whatever host a redirect names.
    # None of these API calls should redirect, so refuse rather than leak the token.
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


_OPENER: Final = urllib.request.build_opener(_NoRedirect)


def fetch_optional(path: str, accept: str = JSON) -> bytes | None:
    """GET an API path; None on 404, which is how GitHub says "no README"."""
    headers = {"Accept": accept, "User-Agent": "site-build", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with _OPENER.open(urllib.request.Request(API + path, headers=headers), timeout=30) as response:
            body: bytes = response.read()
            return body
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def fetch(path: str) -> object:
    body = fetch_optional(path)
    if body is None:
        raise LookupError(f"GitHub has nothing at {path}")
    return json.loads(body)


def parse_repo(raw: Mapping[str, object]) -> Repo:
    name = _str(raw, "name")
    if not REPO_NAME.fullmatch(name):
        raise ValueError(f"unexpected repository name {name!r}")
    homepage = _optional_str(raw, "homepage")
    if homepage is not None and not _is_web(homepage):
        print(f"warning: {name}: homepage {homepage!r} is not an http(s) URL, skipped", file=sys.stderr)
        homepage = None
    license_info = raw.get("license")
    spdx = None if license_info is None else _optional_str(_obj(license_info, "license"), "spdx_id")
    return Repo(
        name=name,
        description=_optional_str(raw, "description") or "",
        url=_web(_str(raw, "html_url"), "html_url"),
        homepage=homepage,
        language=_optional_str(raw, "language"),
        # NOASSERTION: a license file GitHub could not identify.
        license=None if spdx == "NOASSERTION" else spdx,
        created=date.fromisoformat(_str(raw, "created_at")[:10]),
        pushed=date.fromisoformat(_str(raw, "pushed_at")[:10]),
    )


def list_repos(cfg: Config) -> list[Repo]:
    own_site = f"{cfg.user}.github.io".lower()
    repos = []
    page = 1
    while True:
        batch = _list(fetch(f"/users/{cfg.user}/repos?type=owner&per_page=100&page={page}"), "repos")
        for item in batch:
            raw = _obj(item, "repo")
            if raw["fork"] is True or raw["archived"] is True:
                continue
            repo = parse_repo(raw)
            if repo.name.lower() != own_site and repo.name not in cfg.hide:
                repos.append(repo)
        if len(batch) < 100:
            return repos
        page += 1


class _Headings(HTMLParser):
    """The <h2> titles of a README as GitHub renders it, with their anchors.

    GitHub puts the permalink <a class="anchor" href="#slug"> right after the
    heading (older renders put it inside); either way it is the first such
    link before the next heading.
    """

    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, str]] = []
        self._text: list[str] | None = None  # set while inside an <h2>
        self._title: str | None = None  # last <h2>, waiting for its anchor
        self._slug: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in HEADINGS:
            self._flush()
            if tag == "h2":
                self._text = []
            return
        if tag != "a" or self._slug is not None or (self._text is None and self._title is None):
            return
        attributes = dict(attrs)
        href = attributes.get("href") or ""
        if href.startswith("#") and "anchor" in (attributes.get("class") or "").split():
            self._slug = href[1:]

    def handle_endtag(self, tag: str) -> None:
        if tag == "h2" and self._text is not None:
            self._title = " ".join("".join(self._text).split())
            self._text = None

    def handle_data(self, data: str) -> None:
        if self._text is not None:
            self._text.append(data)

    def close(self) -> None:
        super().close()
        self._flush()

    def _flush(self) -> None:
        if self._title:  # an empty heading has nothing to show
            # No permalink happens for raw <h2> tags in a README: apply GitHub's slug rule.
            slug = self._slug or re.sub(r"[^\w\- ]", "", self._title.lower()).replace(" ", "-")
            self.found.append((self._title, slug))
        self._title = self._slug = None


def readme_sections(cfg: Config, repo: Repo) -> tuple[Link, ...] | None:
    html = fetch_optional(f"/repos/{cfg.user}/{repo.name}/readme", "application/vnd.github.html")
    if html is None:
        return None
    parser = _Headings()
    parser.feed(html.decode("utf-8"))
    parser.close()
    # The page already lists the sections; a README's own table of contents would repeat it.
    return tuple(
        Link(title, f"{repo.url}#{slug}")
        for title, slug in parser.found
        if title.lower() not in ("contents", "table of contents")
    )


def doc_files(cfg: Config, repo: Repo) -> tuple[Link, ...]:
    body = fetch_optional(f"/repos/{cfg.user}/{repo.name}/contents/docs")
    if body is None:
        return ()
    listing = json.loads(body)
    if not isinstance(listing, list):  # "docs" is a file, not a directory
        return ()
    docs = []
    for item in listing:
        entry = _obj(item, "docs entry")
        name = _str(entry, "name")
        if entry.get("type") == "file" and name.lower().endswith(".md"):
            docs.append(Link(name, _web(_str(entry, "html_url"), "docs html_url")))
    return tuple(sorted(docs, key=lambda link: link.label.lower()))


def build_project(cfg: Config, repo: Repo) -> Project:
    settings = cfg.projects.get(repo.name, NO_SETTINGS)
    return Project(
        repo=repo,
        # A language site.json does not cover shows the GitHub description,
        # and the English paragraph and features when there are some.
        blurb={w.lang: _sentence(settings.blurb.get(w.lang, repo.description)) for w in LANGUAGES},
        about={w.lang: _sentence(settings.about.get(w.lang, settings.about.get("en", ""))) for w in LANGUAGES},
        features={w.lang: settings.features.get(w.lang, settings.features.get("en", ())) for w in LANGUAGES},
        links=settings.links,
        sections=readme_sections(cfg, repo),
        docs=doc_files(cfg, repo),
    )


# --- HTML --------------------------------------------------------------------

def _other(words: Words) -> Words:
    return FR if words is EN else EN


def _href(page: str, target: str) -> str:
    """Relative link between two site paths; a target that is "" or ends in "/" is a directory."""
    link = posixpath.relpath(target or ".", posixpath.dirname(page) or ".")
    return link + "/" if target.endswith("/") or not target else link


def _text(text: str) -> str:
    return escape(text, quote=False)


def _attr(text: str) -> str:
    # Attributes are always double-quoted here, so a ' can stay as it is.
    return _text(text).replace('"', "&quot;")


def _a(url: str, label: str) -> str:
    return f'<a href="{_attr(url)}">{_text(label)}</a>'


def _capitalized(text: str) -> str:
    return text[:1].upper() + text[1:]


def _document(lang: str, title: str, description: str, body: list[str]) -> str:
    return "\n".join([
        "<!doctype html>",
        f'<html lang="{lang}">',
        "<head>",
        '   <meta charset="utf-8">',
        '   <meta name="viewport" content="width=device-width, initial-scale=1.0">',
        f'   <meta http-equiv="Content-Security-Policy" content="{CSP}">',
        f'   <meta name="description" content="{_attr(description)}">',
        f"   <title>{_text(title)}</title>",
        "</head>",
        "<body>",
        *body,
        "</body>",
        "</html>",
        "",
    ])


def _switch(page: str, target: str, words: Words) -> list[str]:
    return ['<div align="right">', _a(_href(page, target), words.name), "</div>", ""]


def _footer(cfg: Config, words: Words, page: str) -> list[str]:
    return ["<hr>", f"{_text(cfg.name)} - {_a(_href(page, words.prefix), cfg.site + words.prefix)}"]


def home_page(cfg: Config, words: Words, projects: list[Project]) -> str:
    page = f"{words.prefix}index.html"
    entries: list[tuple[date, str, str]] = []
    for project in projects:
        name = project.repo.name
        link = _a(_href(page, f"{words.prefix}projects/{name}.html"), name)
        entries.append((project.repo.created, link, project.blurb[words.lang]))
    for extra in cfg.extras:
        entries.append((extra.created, _a(extra.url, extra.name), extra.blurb[words.lang]))
    entries.sort(key=lambda entry: entry[0], reverse=True)

    body = _switch(page, _other(words).prefix, _other(words))
    body += ["<p>", _text(cfg.intro[words.lang]), "</p>", ""]
    for _, link, blurb in entries:
        body += ["<p>", f"{link}{words.colon} {_text(blurb)}" if blurb else link, "</p>", ""]

    last = max(
        [project.repo.pushed for project in projects] + [extra.created for extra in cfg.extras],
        default=date.today(),
    )
    contact = f"{_a(cfg.linkedin, 'LinkedIn')} - {_a(f'https://github.com/{cfg.user}', 'GitHub')}"
    body += [
        f"<hr>{words.contact}{words.colon} {contact}",
        "<hr>",
        f"<small>{words.updated}{words.colon} {words.day(last)}</small>",
    ]
    return _document(words.lang, words.title.format(name=cfg.name), cfg.intro[words.lang], body)


def project_page(cfg: Config, words: Words, project: Project) -> str:
    repo = project.repo
    page = f"{words.prefix}projects/{repo.name}.html"
    other = _other(words)
    blurb = project.blurb[words.lang]
    intro = project.about[words.lang] or _capitalized(blurb)
    features = project.features[words.lang]

    body = _switch(page, f"{other.prefix}projects/{repo.name}.html", other)
    body += [f"<h1>{_text(repo.name)}</h1>", ""]
    if intro:
        body += ["<p>", _text(intro), "</p>", ""]
    if features:
        body += [f"<h2>{words.features}</h2>", "<ul>", *(f"<li>{_text(item)}" for item in features), "</ul>", ""]

    links = [Link(words.source, repo.url)]
    if repo.homepage is not None:
        links.append(Link(words.demo, repo.homepage))
    body += [f"<h2>{words.links}</h2>", "<ul>"]
    body += [f"<li>{_a(link.url, link.label)}" for link in links + list(project.links)]
    body += ["</ul>", ""]

    if project.sections is not None or project.docs:
        body += ["<h2>Documentation</h2>", "<ul>"]
        if project.sections is not None:
            body.append(f"<li>{_a(repo.url + '#readme', 'README')}")
            if project.sections:
                body += ["<ul>", *(f"<li>{_a(s.url, s.label)}" for s in project.sections), "</ul>"]
        body += [f"<li>{_a(doc.url, doc.label)}" for doc in project.docs]
        body += ["</ul>", ""]

    facts = [(words.language, repo.language), (words.license, repo.license), (words.changed, words.day(repo.pushed))]
    body += [f"<h2>{words.tech}</h2>", "<ul>"]
    body += [f"<li>{label}{words.colon} {_text(value)}" for label, value in facts if value is not None]
    body += ["</ul>", ""]

    body += _footer(cfg, words, page)
    return _document(words.lang, repo.name, _capitalized(blurb) or repo.name, body)


def not_found_page(cfg: Config) -> str:
    # Served for any missing path, so links are absolute from the site root.
    body = [
        "<h1>Not Found</h1>",
        "",
        "<p>",
        f"This page does not exist. {_a('/', 'Home page')}.",
        "</p>",
        "",
        '<p lang="fr">',
        f"Cette page n'existe pas. {_a('/fr/', 'Accueil')}.",
        "</p>",
        "",
        "<hr>",
        f"{_text(cfg.name)} - {_a('/', cfg.site)}",
    ]
    return _document("en", "Not Found", "Not found.", body)


def render(cfg: Config, projects: list[Project]) -> dict[str, str]:
    files = {"404.html": not_found_page(cfg)}
    for words in LANGUAGES:
        files[f"{words.prefix}index.html"] = home_page(cfg, words, projects)
        for project in projects:
            files[f"{words.prefix}projects/{project.repo.name}.html"] = project_page(cfg, words, project)
    return files


def write_site(files: Mapping[str, str]) -> None:
    for directory in GENERATED_DIRS:
        if (ROOT / directory).exists():
            shutil.rmtree(ROOT / directory)
    for relative, text in files.items():
        path = ROOT / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def main() -> None:
    cfg = load_config(ROOT / "site.json")
    # Every request happens before anything is written: a failed build leaves the site as it was.
    projects = [build_project(cfg, repo) for repo in list_repos(cfg)]
    files = render(cfg, projects)
    write_site(files)
    print(f"{len(projects)} projects, {len(files)} pages")


if __name__ == "__main__":
    main()
