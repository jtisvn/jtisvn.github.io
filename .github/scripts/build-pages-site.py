import argparse
import bz2
import collections
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import quote, unquote


SOURCE_URL = 'https://jtisvn.github.io/'
RAW_URL = 'https://raw.githubusercontent.com/jtisvn/jtisvn.github.io/'
DESCRIPTION_EXTENSIONS = ('.html', '. html', '.htm', '.json', '.css', '.js')
TEXT_EXTENSIONS = DESCRIPTION_EXTENSIONS + ('.md',)
LEGACY_DESCRIPTION = 'https://jtisvn/jtisvn.github.io/infodeb/DLEasy/index.html'
CORRECT_DESCRIPTION = SOURCE_URL + 'infodeb/DLEasy/index.html'
OLD_DEPICTION_PREFIX = RAW_URL + 'master/sileodepictions/'
MAX_PAGES_BYTES = 1_000_000_000
# Keep room for the index, archive overhead and future growth. Set the
# per-file limit to zero to restore the original all-Raw download policy.
PAGES_RESERVE_BYTES = 60_000_000
PAGES_MAX_DEB_BYTES = 5_000_000
# The reported RootHide and Rootless builds of 26Home are larger than 5 MB.
PAGES_PRIORITY_IDS = {'com.ngkhoi.26home'}

# Full public URLs and relative links in JSON, HTML, and CSS. External hosts are left alone.
ASSET_LINK = re.compile(
    r'(?:(?:https?://jtisvn\.github\.io/)|(?<![\w./-])(?:(?:\.\./)+|\./|/)?)'
    r'(?P<path>(?:debs|infodeb)/[^"\x27`<>\\\r\n)?#]+)'
)


def git(source, *args):
    return subprocess.check_output(['git', '-c', f'safe.directory={source}', '-C', str(source), *args])


def publish_small_debs(source, output, metadata, priority=()):
    """Serve small packages next to Packages. Return relative APT paths."""
    used = sum(p.stat().st_size for p in output.rglob('*') if p.is_file())
    remaining = MAX_PAGES_BYTES - PAGES_RESERVE_BYTES - used
    local = {}
    for name in sorted(metadata, key=lambda path: (path not in priority, metadata[path][0], path)):
        size, sha256 = metadata[name]
        if not PAGES_MAX_DEB_BYTES or size > remaining:
            continue
        if size > PAGES_MAX_DEB_BYTES and name not in priority:
            continue
        original = source / name
        if original.is_symlink() or not original.is_file():
            raise ValueError(f'Expected a regular package file: {name}')
        if size <= 0 or original.stat().st_size != size:
            raise ValueError(f'Package size mismatch: {name}')
        content = original.read_bytes()
        if hashlib.sha256(content).hexdigest() != sha256:
            raise ValueError(f'Package SHA256 mismatch: {name}')
        # URL.appendingPathComponent escapes an already encoded filename
        # again. Give unusual filenames a URL-safe alias in the artifact.
        relative = name if re.fullmatch(r'debs/[A-Za-z0-9_~-][A-Za-z0-9._~-]*\.deb', name) else f'debs/by-hash/{sha256}.deb'
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(content)
            remaining -= size
        local[name] = relative
    return local


def prepare_site(source, output, revision):
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('Pass an immutable 40-character commit SHA.')
    if git(source, 'rev-parse', 'HEAD').decode().strip() != revision:
        raise ValueError('The source checkout is not at the requested commit.')
    if output.exists() or output.is_relative_to(source):
        raise ValueError('The output must be a new directory outside the source checkout.')
    output.mkdir(parents=True)

    tracked = set(git(source, 'ls-tree', '-r', '-z', '--name-only', revision).decode().split('\0')) - {''}
    exact_names = collections.defaultdict(list)
    for name in tracked:
        exact_names[name.casefold()].append(name)

    def tracked_name(path):
        for name in (path, unquote(path)):
            if name in tracked:
                return name
        candidates = exact_names[unquote(path).casefold()]
        return candidates[0] if len(candidates) == 1 else None

    offsite = RAW_URL + revision + '/'
    missing = collections.defaultdict(set)
    rewritten = collections.Counter()
    corrections = collections.Counter()
    package_paths = {}
    priority = set()
    package_path_fixes = {}

    packages = git(source, 'show', f'{revision}:Packages').decode('utf-8', 'surrogateescape')
    preserved = set()
    for link in re.findall(r'(?m)^(?:SileoDepiction|Depiction|Icon): (https?://[^\r\n]+)', packages):
        url = link.replace(LEGACY_DESCRIPTION, CORRECT_DESCRIPTION)
        if not url.startswith(SOURCE_URL + 'infodeb/'):
            continue
        requested = url.removeprefix(SOURCE_URL).partition('?')[0].partition('#')[0]
        path = tracked_name(requested)
        if path:
            preserved.add(path)
        else:
            missing[requested].add('Packages metadata')

    def keep(path):
        if path.startswith('debs/'):
            return False
        if path.startswith('infodeb/'):
            return path in preserved or path.lower().endswith(DESCRIPTION_EXTENSIONS)
        return not path.startswith('.')

    def relocate(path):
        return offsite + quote(path, safe='/')

    def package_name(requested):
        requested = requested.removeprefix('./')
        name = tracked_name(requested)
        if not name or not name.startswith('debs/'):
            raise ValueError(f'Package index references a file absent from the commit: {requested}')
        if name != unquote(requested):
            package_path_fixes[requested] = name
        return name

    corrections['DLEasy depiction URLs repaired'] = packages.count(LEGACY_DESCRIPTION)
    packages = packages.replace(LEGACY_DESCRIPTION, CORRECT_DESCRIPTION)
    for stanza in re.split(r'\r?\n\r?\n', packages.strip()):
        fields = re.findall(r'(?m)^(Package|Filename|Size|SHA256): ([^\r\n]+)', stanza)
        if len(fields) != 4 or len(dict(fields)) != 4:
            raise ValueError(f'Expected one Package, Filename, Size and SHA256 for {stanza.splitlines()[0]}')
        info = dict(fields)
        name = package_name(info['Filename'])
        if name in package_paths:
            raise ValueError(f'Duplicate DEB path: {name}')
        package_paths[name] = (int(info['Size']), info['SHA256'])
        if info['Package'] in PAGES_PRIORITY_IDS:
            priority.add(name)
    disk_debs = {path for path in tracked if path.startswith('debs/') and path.endswith('.deb')}
    if not package_paths or set(package_paths) != disk_debs:
        raise ValueError('The package index does not cover every tracked .deb.')

    new_asset_links = set()
    for path in sorted(tracked):
        if not keep(path) or path in {'Packages', 'Packages.bz2', 'Release'}:
            continue
        original = source / path
        target = output / path
        if original.is_symlink():
            raise ValueError(f'GitHub Pages does not allow symlinks in the artifact: {path}')
        target.parent.mkdir(parents=True, exist_ok=True)
        if not path.lower().endswith(TEXT_EXTENSIONS):
            shutil.copyfile(original, target)
            continue

        original_text = original.read_bytes().decode('utf-8', 'surrogateescape')
        def move_asset(match):
            requested = match['path'].rstrip()
            local_path = tracked_name(requested)
            if not local_path:
                missing[requested].add(path)
                return match[0]
            if keep(local_path):
                return match[0]
            rewritten[path] += 1
            new_asset_links.add(local_path)
            return relocate(local_path) + match['path'][len(match['path'].rstrip()):]

        text = original_text.replace(LEGACY_DESCRIPTION, CORRECT_DESCRIPTION)
        corrections['HTML description links using published JSON'] += text.count(OLD_DEPICTION_PREFIX)
        text = text.replace(OLD_DEPICTION_PREFIX, SOURCE_URL + 'sileodepictions/')
        text = ASSET_LINK.sub(move_asset, text)
        target.write_bytes(text.encode('utf-8', 'surrogateescape'))

    local = publish_small_debs(source, output, package_paths, priority)

    def move_package(match):
        path = package_name(match[1])
        return 'Filename: ' + (local[path] if path in local else relocate(path))

    packages = re.sub(r'(?m)^Filename: ([^\r\n]+)', move_package, packages)
    index = packages.encode('utf-8', 'surrogateescape')
    indexes = {'Packages': index, 'Packages.bz2': bz2.compress(index, compresslevel=9)}
    for name, content in indexes.items():
        (output / name).write_bytes(content)
    release = git(source, 'show', f'{revision}:Release').decode('utf-8').split('MD5Sum:', 1)[0].rstrip() + '\n'
    for heading, algo in [('MD5Sum', 'md5'), ('SHA256', 'sha256')]:
        release += heading + ':\n'
        for name, content in indexes.items():
            release += f' {hashlib.new(algo, content).hexdigest()} {len(content)} {name}\n'
    (output / 'Release').write_bytes(release.encode('utf-8'))
    (output / '.nojekyll').touch()
    site_bytes = sum(path.stat().st_size for path in output.rglob('*') if path.is_file())
    if site_bytes >= MAX_PAGES_BYTES:
        raise ValueError(f'Pages artifact is too large: {site_bytes:,} bytes.')
    return {
        'source_commit': revision,
        'sileo_source_url': SOURCE_URL,
        'raw_download_prefix': offsite,
        'packages_on_pages': len(local),
        'packages_on_raw': len(package_paths) - len(local),
        'pages_bytes': site_bytes,
        'package_count': len(package_paths),
        'linked_media_files': len(new_asset_links),
        'updated_media_links': sum(rewritten.values()),
        'updated_depictions': len(rewritten),
        'package_filename_corrections': package_path_fixes,
        'legacy_infodeb_files_in_pages': sorted(path for path in tracked if path.startswith('infodeb/') and keep(path)),
        'preexisting_missing_files': {key: sorted(value) for key, value in sorted(missing.items())},
        'metadata_corrections': dict(corrections),
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--report', type=Path)
    options = parser.parse_args()
    report = prepare_site(options.source.resolve(), options.output.resolve(), options.revision)
    text = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    if options.report:
        options.report.write_text(text, encoding='utf-8')
    print(text, end='', flush=True)
