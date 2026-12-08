#!/usr/bin/env python3
"""Aggregate project documentation from the catalog into this portal.

Nothing is copied into git. The catalog lives in the organization site
repository as `assets/catalog.json`; each project's `README.md` and `docs/`
tree is read from a shallow checkout under `.sources/` and rendered into
`docs/projects/`. Re-running the script is idempotent.

Usage:
    python3 scripts/sync_sources.py --checkout-dir .sources --catalog <path>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit

README = 'README.md'
MARKER = '.portal-owned.json'

GROUP_TITLES = {
    'dbus': 'D-Bus services',
    'control': 'Control',
    'dashboards': 'Dashboards',
    'sensing': 'Sensing',
    'gateways': 'Gateways',
    'voice': 'Voice',
    'observability': 'Observability',
    'ai': 'Forecasting and analysis',
    'tooling': 'Tooling',
    'archived': 'Archived',
}

LINK = re.compile(r'(?P<image>!?)\[(?P<label>[^\[\]\n]*)\]\((?P<target><[^>\n]+>|[^)\s]+)(?P<rest>\s+[\"\'][^\n]*?[\"\'])?\)')
LINK_TAIL = re.compile(r'\]\((?P<target><[^>\n]+>|[^)\s]+)(?P<rest>\s+[\"\'][^\n]*?[\"\'])?\)')
REFERENCE = re.compile(r'^(?P<prefix> {0,3}\[(?P<id>[^\]]+)\]:\s*)(?P<target><[^>]+>|\S+)')
ATTRIBUTES = re.compile(r'(?P<prefix>\b(?P<kind>src|href)=[\"\'])(?P<target>[^\"\']+)', re.I)
IMAGE_REFERENCE = re.compile(r'!\[[^\]]*\]\[([^\]]+)\]')
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')
REPO = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')


def repository(repo: str) -> str:
    """Return a validated `owner/name` repository identifier."""
    if not REPO.fullmatch(repo) or any(part in {'.', '..'} for part in repo.split('/')):
        raise ValueError(f'invalid repository name: {repo!r}')
    return repo


def slug(repo: str) -> str:
    name = repository(repo).split('/', 1)[-1]
    return 'org-' + name.lstrip('.') if name.startswith('.') else name


def confined_path(value: str, root: Path) -> Path:
    """Resolve an operator-supplied path, keeping it inside `root`.

    The portal's inputs are files copied into this repository, so a resolved
    path that leaves the checkout (through `..` or a symlink) is rejected
    instead of being read.
    """
    candidate = Path(value)
    if '..' in candidate.parts:
        raise ValueError(f'path must not contain "..": {value}')
    base = root.resolve()
    resolved = (base / candidate).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f'path escapes {root}: {value}')
    return resolved


def _resolve_target(source_repo: str, source_path: str, revision: str,
                    target: str, image: bool = False) -> str:
    """Resolve one link target relative to its source page."""
    target = target.removeprefix('<').removesuffix('>')
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or target.startswith('#'):
        return target
    if parsed.path:
        base_dir = '' if target.startswith('/') else posixpath.dirname(source_path)
        path = posixpath.normpath(posixpath.join(base_dir, parsed.path.lstrip('/')))
        if path == '..' or path.startswith('../'):
            raise ValueError(f'link escapes repository: {source_path}: {target}')
    else:
        path = source_path
    base = (f'https://raw.githubusercontent.com/{source_repo}/{revision}/' if image
            else f'https://github.com/{source_repo}/blob/{revision}/')
    query = '?' + parsed.query if parsed.query else ''
    fragment = '#' + parsed.fragment if parsed.fragment else ''
    return base + quote(path, safe='/%:@') + query + fragment


def _inline_replacement(source_repo: str, source_path: str, revision: str,
                        match: re.Match[str]) -> str:
    target = _resolve_target(source_repo, source_path, revision,
                             match.group('target'), bool(match.group('image')))
    return (f'{match.group("image")}[{match.group("label")}]('
            f'{target}{match.group("rest") or ""})')


def _link_tail_replacement(source_repo: str, source_path: str, revision: str,
                           match: re.Match[str]) -> str:
    target = _resolve_target(source_repo, source_path, revision, match['target'])
    return '](' + target + (match['rest'] or '') + ')'


def _reference_replacement(source_repo: str, source_path: str, revision: str,
                           image_refs: set[str], match: re.Match[str]) -> str:
    image = match['id'].casefold() in image_refs
    target = _resolve_target(source_repo, source_path, revision, match['target'], image)
    return match['prefix'] + target


def _attribute_replacement(source_repo: str, source_path: str, revision: str,
                           match: re.Match[str]) -> str:
    image = match['kind'].lower() == 'src'
    target = _resolve_target(source_repo, source_path, revision, match['target'], image)
    return match['prefix'] + target


def _rewrite_line(line: str, source_repo: str, source_path: str, revision: str,
                  image_refs: set[str]) -> str:
    line = LINK.sub(
        lambda match: _inline_replacement(source_repo, source_path, revision, match),
        line)
    # Linked images have an outer ](target) after the inner image rewrite.
    line = LINK_TAIL.sub(
        lambda match: _link_tail_replacement(source_repo, source_path, revision, match),
        line)
    line = REFERENCE.sub(
        lambda match: _reference_replacement(source_repo, source_path, revision,
                                             image_refs, match),
        line)
    return ATTRIBUTES.sub(
        lambda match: _attribute_replacement(source_repo, source_path, revision, match),
        line)


def _closes_fence(fence: str, line: str, marker: re.Match[str]) -> bool:
    token = marker[1]
    return (token[0] == fence[0] and len(token) >= len(fence)
            and not line[marker.end():].strip())


def rewrite_links(text: str, source_repo: str, source_path: str,
                  revision: str = 'main') -> str:
    """Resolve inline links from their actual source page; images use raw bytes.

    Absolute URLs, custom schemes and same-page anchors retain their meaning.
    Reference-style links and HTML href/src attributes are handled too; fenced
    examples retain their literal content.
    """
    image_refs = {match.casefold() for match in IMAGE_REFERENCE.findall(text)}
    lines = []
    fence = ''
    for line in text.splitlines(keepends=True):
        marker = FENCE.match(line)
        if marker and not fence:
            fence = marker[1]
        elif marker and _closes_fence(fence, line, marker):
            fence = ''
        elif not fence:
            line = _rewrite_line(line, source_repo, source_path, revision, image_refs)
        lines.append(line)
    return ''.join(lines)


def git_environment() -> dict[str, str]:
    # Git-specific routing, config injection and askpass must not escape a caller.
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith('GIT_') and key not in
                   {'SSH_ASKPASS', 'GH_TOKEN', 'GITHUB_TOKEN'}}
    environment.update(GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1',
                       GIT_CONFIG_GLOBAL=os.devnull)
    return environment


def git(checkout: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(['git', '-C', str(checkout), *args], input=data,
                          check=True, capture_output=True, timeout=120, env=git_environment()).stdout


def committed_pages(checkout: Path, repo: str) -> tuple[str, dict[str, str]]:
    # Never read sibling working files, ignored documents or symlink targets.
    origin = git(checkout, 'config', '--local', '--get', 'remote.origin.url').decode().strip()
    if origin not in {f'https://github.com/{repo}', f'https://github.com/{repo}.git'}:
        raise ValueError(f'checkout origin does not match public catalog: {repo}')
    revision = git(checkout, 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
    entries = []
    for row in git(checkout, 'ls-tree', '-rz', revision, '--', README, 'docs').split(b'\0'):
        if not row:
            continue
        meta, name = row.split(b'\t', 1)
        mode, kind, oid = meta.split()
        path = name.decode('utf-8')
        if mode in {b'100644', b'100755'} and kind == b'blob' and path.endswith('.md'):
            entries.append((path, oid))
    payload = git(checkout, 'cat-file', '--batch',
                  data=b''.join(oid + b'\n' for _, oid in entries)) if entries else b''
    pages = {}
    offset = 0
    for path, oid in entries:
        end = payload.index(b'\n', offset)
        actual_oid, kind, size = payload[offset:end].split()
        if actual_oid != oid or kind != b'blob':
            raise ValueError('unexpected Git batch response')
        size = int(size)
        offset = end + 1
        pages[path] = payload[offset:offset + size].decode('utf-8')
        offset += size + 1
    if offset != len(payload):
        raise ValueError('unexpected trailing Git batch response')
    return revision, pages


def page_target(path: str, sources: dict[str, str]) -> str:
    """Return the output path for a source page, avoiding MkDocs' index clash.

    MkDocs renders both `index.md` and `README.md` as `index.html` and silently
    drops the README when a directory holds both. The portal publishes the
    project's own `index.md` as the directory entry point, so a sibling
    `README.md` moves to `overview.md` instead of losing its content.
    """
    directory, filename = posixpath.split(path)
    if filename != README or not directory:
        return path
    if f'{directory}/index.md' not in sources:
        return path
    for candidate in ('overview.md', 'readme.md'):
        if f'{directory}/{candidate}' not in sources:
            return f'{directory}/{candidate}'
    raise ValueError(f'no free page name for {path}')


def build_entry(entry: dict, checkout: Path, out: Path) -> dict:
    repo = str(entry['repo'])
    name = slug(repo)
    revision, sources = committed_pages(checkout, repo)
    project_dir = out / name
    project_dir.mkdir(parents=True, exist_ok=True)  # NOSONAR - --output-dir is operator-supplied
    body = rewrite_links(sources.get(README, ''), repo, README, revision)
    (project_dir / 'index.md').write_text(
        f'# {entry["name"]}\n\n{entry["summary"]}\n\n'
        f'[Source repository](https://github.com/{repo}){{ .md-button }}\n\n---\n\n{body}',
        encoding='utf-8')
    pages = 1
    for path, text in sources.items():
        if path == README:
            continue
        target = project_dir / page_target(path, sources)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rewrite_links(text, repo, path, revision), encoding='utf-8')
        pages += 1
    return {'name': entry['name'], 'dir': name, 'pages': pages}


def _inventory(folder: Path) -> dict[str, str]:
    marker = folder / MARKER
    result = {}
    for path in folder.rglob('*'):
        if path.is_symlink():
            raise ValueError('symlink in generated output')
        if path.is_file() and path != marker:
            relative = path.relative_to(folder).as_posix()
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _check_ownership(out: Path) -> None:
    if out.is_symlink():
        raise ValueError('generated output is a symlink')
    if not out.exists() or not any(out.iterdir()):
        return
    prior = out / MARKER
    if (not prior.is_file() or prior.is_symlink()
            or json.loads(prior.read_text(encoding='utf-8')) != _inventory(out)):
        raise ValueError('generated output contains unowned or modified files; preserve it before rebuilding')


def publish_generated(staging: Path, out: Path) -> None:
    """Replace only output positively owned by an earlier successful generation."""
    _check_ownership(out)
    (staging / MARKER).write_text(json.dumps(_inventory(staging), sort_keys=True),
                                  encoding='utf-8')
    if out.exists():
        shutil.rmtree(out)
    staging.rename(out)


def clone_checkout(repo: str, checkout: Path) -> None:
    # Only anonymous public clones; never offer the runner's credentials.
    subprocess.run(
        ['git', '-c', 'credential.helper=', '-c', 'core.hooksPath=/dev/null',
         '-c', 'core.askPass=', 'clone', '--depth', '1', '--filter=blob:none',
         '--', f'https://github.com/{repo}.git', str(checkout)],
        env=git_environment(), timeout=120, check=True, capture_output=True,
    )


def _build_projects(projects: list[dict], checkouts: Path, staging: Path,
                    clone_missing: bool) -> tuple[list[dict], list[str]]:
    results = []
    missing = []
    for entry in projects:
        repo = repository(str(entry['repo']))
        checkout = checkouts / repo.split('/', 1)[1]
        if not checkout.is_dir():
            if not clone_missing:
                missing.append(slug(repo))
                continue
            clone_checkout(repo, checkout)
        if not checkout.is_dir():
            missing.append(slug(repo))
            continue
        if checkout.is_symlink():
            raise ValueError('checkout must not be a symlink')
        results.append(build_entry(entry, checkout, staging))
    return results, missing


def _write_index(staging: Path, projects: list[dict], results: list[dict],
                 groups: list[str]) -> None:
    by_group: dict[str, list[dict]] = {}
    for entry, built in zip(projects, results):
        by_group.setdefault(str(entry['group']), []).append({
            **built,
            'group': entry['group'],
            'summary': entry['summary'],
            'url': entry['url'],
        })
    lines = ['# Projects', '',
             'Every maintained project, grouped the same way as the public catalog. '
             'Pages are generated from each repository; the repository remains the '
             'source of truth.', '']
    for group in groups:
        items = by_group.get(group, [])
        if not items:
            continue
        lines += [f'## {GROUP_TITLES.get(group, group.title())}', '',
                  '| Project | What it does |', '| --- | --- |']
        for item in sorted(items, key=lambda entry: str(entry['name'])):
            lines.append(f"| [{item['name']}]({item['dir']}/index.md) | {item['summary']} |")
        lines.append('')
    (staging / 'index.md').write_text('\n'.join(lines), encoding='utf-8')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', required=True, help='path to assets/catalog.json')
    parser.add_argument('--checkout-dir', default='.sources', help='shallow checkouts root')
    parser.add_argument('--clone', action='store_true',
                        help='shallow-clone missing repositories before aggregating')
    parser.add_argument('--output-dir', help='generated output directory (default: docs/projects)')
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    try:
        catalog_path = confined_path(args.catalog, root)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    if not catalog_path.is_file():
        print(f'catalog not found: {args.catalog}', file=sys.stderr)
        return 2
    catalog = json.loads(catalog_path.read_text(encoding='utf-8'))

    out = Path(args.output_dir).absolute() if args.output_dir else root / 'docs' / 'projects'
    out.parent.mkdir(parents=True, exist_ok=True)
    checkouts = root / args.checkout_dir
    checkouts.mkdir(parents=True, exist_ok=True)
    if checkouts.is_symlink():
        raise ValueError('checkout directory must not be a symlink')
    projects = catalog['projects']
    # Validate before network or filesystem writes based on catalog names.
    names = [slug(str(entry['repo'])) for entry in projects]
    if len(names) != len(set(names)):
        raise ValueError('duplicate repository slug in catalog')

    staging_context = tempfile.TemporaryDirectory(prefix='.portal-', dir=out.parent)
    staging = Path(staging_context.name)
    results, missing = _build_projects(projects, checkouts, staging, args.clone)
    if missing:
        staging_context.cleanup()
        print('missing source checkouts: ' + ', '.join(missing), file=sys.stderr)
        return 1
    _write_index(staging, projects, results, catalog['groups'])
    publish_generated(staging, out)
    staging_context.cleanup()
    total = sum(result['pages'] for result in results)
    print(f'aggregated {len(results)} projects, {total} pages')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
