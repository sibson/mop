#!/usr/bin/env python3

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import click

import photos
import store

EMPTY_SHA1 = 'da39a3ee5e6b4b0d3255bfef95601890afd80709'


def sha1(filename, num_blocks=128):
    h = hashlib.sha1()
    with open(filename,'rb') as f:
        for chunk in iter(lambda: f.read(num_blocks*h.block_size), b''):
            h.update(chunk)
    return h.hexdigest()


def fresh_sha1(path):
    try:
        return sha1(path)
    except OSError:
        return None


def network_mount(path):
    df = subprocess.run(['df', '-P', os.path.abspath(path)], capture_output=True, text=True)
    if df.returncode:
        raise click.ClickException(df.stderr.strip())
    source = df.stdout.splitlines()[-1].split()[0]
    return source if source.startswith('//') or ':/' in source else None


def require_local(path, allow_network, dbpath=None):
    if dbpath and (source := network_mount(os.path.dirname(os.path.realpath(dbpath)))):
        raise click.ClickException(f'{dbpath} is on a network mount ({source}): keep the index on a local disk')
    if not allow_network and (source := network_mount(path)):
        raise click.ClickException(f'{path} is on a network mount ({source}): '
                                   'run mop on that host, or pass --allow-network')


allow_network_option = click.option(
    '--allow-network', is_flag=True,
    help='Work on files over a network mount (slow; the index must still be local)')


@click.group()
def cli():
    pass


@cli.command()
@click.argument('path')
def sha1sum(path):
    for dirpath, dirnames, filenames in os.walk(path):
        for f in filenames:
            filename = os.path.join(dirpath, f)
            print(f'{sha1(filename)}: {filename}')


def write_photo(conn, sha, path):
    try:
        width, height, fingerprint = photos.fingerprint(path)
    except ValueError as e:
        click.echo(f'SKIP {path}: {e}', err=True)
        width, height, fingerprint = 0, 0, None
    conn.execute('INSERT OR REPLACE INTO photos VALUES(?, ?, ?, ?)', (sha, width, height, fingerprint))
    conn.commit()


def refresh(conn, path):
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        raise click.ClickException(f'{path} is not a directory')
    known = {uri: stamp for uri, *stamp in conn.execute(
        "SELECT uri, size, json_extract(extra, '$.mtime'), sha1 FROM files WHERE substr(uri, 1, length(?1)) = ?1",
        (f'file://{path}/',))}

    conn.executescript(store.SCHEMA)
    printed = {sha for (sha,) in conn.execute('SELECT sha1 FROM photos WHERE width IS NOT NULL')}
    hashed = same = fingerprinted = 0
    errored = []

    def unreadable(e, where=None):
        where = where or e.filename
        errored.append(where)
        click.echo(f'SKIP {click.format_filename(where)}: {e}', err=True)

    for dirpath, _, filenames in os.walk(path, onerror=unreadable):
        for filename in filenames:
            fpath = os.path.join(dirpath, filename)
            uri = f'file://{fpath}'
            try:
                uri.encode()
                st = os.stat(fpath)
                size, mtime, sha = known.pop(uri, (None, None, None))
                if [size, mtime] == [st.st_size, st.st_mtime_ns]:
                    same += 1
                else:
                    sha = sha1(fpath)
                    print(f'{sha} {filename}')
                    store.FileMetaData(uri, sha, fpath, fileName=filename,
                                       size=st.st_size, mtime=st.st_mtime_ns).write(conn)
                    conn.commit()
                    hashed += 1
                if sha not in printed and filename.lower().endswith(photos.SUFFIXES):
                    write_photo(conn, sha, fpath)
                    printed.add(sha)
                    fingerprinted += 1
            except (OSError, UnicodeEncodeError) as e:
                unreadable(e, fpath)

    # Gone means not seen in the walk. On a case-insensitive disk the old name
    # still exists after a case-only rename, and dedup would count one file twice.
    unwalked = tuple(f'file://{e}/' for e in errored)
    gone = [uri for uri in known if not f'{uri}/'.startswith(unwalked)]
    conn.executemany('DELETE FROM files WHERE uri = ?', [(uri,) for uri in gone])
    conn.commit()
    click.echo(f'index: {hashed} hashed, {same} unchanged, {len(gone)} gone, '
               f'{len(errored)} unreadable, {fingerprinted} fingerprinted', err=True)


@cli.command()
@click.option('--dbpath', envvar='MOP_DB', default='.mop.db')
@allow_network_option
@click.argument('path')
def index(dbpath, allow_network, path):
    require_local(path, allow_network, dbpath)
    refresh(store.connect(dbpath, create=True), path)


def load_photos(conn, filter_prefix, exclude_prefixes):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'photos'").fetchone():
        raise click.ClickException('no fingerprints in this index: run `local.py index` on it first')
    found = {}
    for sha, *photo in conn.execute(
            'SELECT sha1, path, width, height, fingerprint FROM photos JOIN files USING (sha1) '
            "WHERE fingerprint IS NOT NULL AND uri LIKE 'file://%' "
            'ORDER BY substr(path, 1, length(?1)) = ?1 DESC, path', (filter_prefix,)):
        if not photo[0].startswith(exclude_prefixes):
            found.setdefault(sha, photo)
    return found


def best_turn(path, other, close):
    try:
        return max(((round(photos.match(path, other, turn), 3), bits, turn) for bits, turn in close),
                   key=lambda scored: scored[0])
    except (OSError, ValueError) as e:
        click.echo(f'SKIP {path} and {other}: {e}', err=True)
        return None


def pair_line(small, large, bits, match, turn, as_json):
    (path, width, height), (other, other_width, other_height) = small, large
    same_size = width * height == other_width * other_height
    if as_json:
        return json.dumps({
            'bits': bits, 'match': match, 'turned': turn * 90, 'same_size': same_size,
            'smaller': {'path': path, 'width': width, 'height': height},
            'larger': {'path': other, 'width': other_width, 'height': other_height}})
    return '\t'.join([str(bits), '-' if match is None else str(match), f'{width}x{height}',
                      '=' if same_size else '<', f'{other_width}x{other_height}', path, other])


@cli.command()
@click.option('--dbpath', envvar='MOP_DB', required=True, type=click.Path(exists=True, dir_okay=False))
@click.option('--filter-prefix', default='',
              help='Only report pairs where a path starts with this')
@click.option('--exclude-prefix', multiple=True,
              help='Ignore photos whose path starts with this, e.g. /srv/photos/.trash/ (repeatable)')
@click.option('--max-bits', type=click.IntRange(0, photos.BITS - 1), default=11, show_default=True,
              help='Largest difference between two fingerprints, out of 128 bits')
@click.option('--min-match', type=click.FloatRange(0, 1), default=0.95, show_default=True,
              help='Lowest correlation between small grey copies; 0 skips this check and reads no photos')
@click.option('--json', 'as_json', is_flag=True,
              help='One JSON object per line; turned is how far to turn the smaller photo clockwise to match')
@allow_network_option
def similar(dbpath, filter_prefix, exclude_prefix, max_bits, min_match, as_json, allow_network):
    """List pairs of similar photos, the smaller first. Moves nothing.

    Columns: bits that differ, match, size, '<' or '=' (same number of pixels),
    size, path, path. Exact copies count as one photo, shown under one path.
    """
    require_local(dbpath, True, dbpath)
    found = load_photos(store.connect(dbpath), filter_prefix, exclude_prefix)
    if min_match and found:
        folder = os.path.commonpath([os.path.dirname(photo[0]) for photo in found.values()])
        if os.path.isdir(folder):
            require_local(folder, allow_network)
    wanted = {sha for sha, photo in found.items() if photo[0].startswith(filter_prefix)}
    prints = {sha: int(photo[3], 16) for sha, photo in found.items()}

    checked = pairs = 0
    for a, b, close in photos.candidates(prints, max_bits, wanted):
        checked += 1
        match = None
        bits, turn = close[0]
        if min_match:
            best = best_turn(found[a][0], found[b][0], close)
            if best is None or best[0] < min_match:
                continue
            match, bits, turn = best
        if not as_json and any(c in found[a][0] + found[b][0] for c in '\t\n\r'):
            click.echo(f'SKIP tab or newline in a name, use --json: {found[a][0]!r} {found[b][0]!r}', err=True)
            continue
        small, large = found[a][:3], found[b][:3]
        if small[1] * small[2] > large[1] * large[2]:
            small, large, turn = large, small, -turn % 4
        click.echo(pair_line(small, large, bits, match, turn, as_json))
        pairs += 1
    click.echo(f'similar: {len(found)} photos, {checked} candidates, {pairs} pairs', err=True)


# ---------------------------------------------------------------------------
# Trash: a recoverable alternative to rm, shared by the `trash` and `dedup`
# commands. Files move into ROOT/<trash-dir> keeping their relative layout, and
# every move is appended to <trash-dir>/trashed.log.
# ---------------------------------------------------------------------------

def _norm_prefix(ctx, param, value):
    if value is None:
        return None
    value = value.strip('/')
    if not value:
        raise click.BadParameter('must name a directory under ROOT')
    return value + '/'


def _under(rel, d):
    d = d.strip('/')
    return rel == d or rel.startswith(d + os.sep)


def _inside(path, directory):
    return os.path.isdir(directory) and any(os.path.samefile(d, directory) for d in Path(path).parents)


def _resolve_under_root(root, raw, trash_dir, prune_prefix=None):
    """Map an input path to (abspath, rel-to-root), or (None, reason)."""
    src = raw[len('file://'):] if raw.startswith('file://') else raw
    if not os.path.isabs(src):
        src = os.path.join(root, src)
    parent, name = os.path.split(os.path.abspath(src))
    src = os.path.join(os.path.realpath(parent), name)
    rel = os.path.relpath(src, root)
    if rel == '.' or _under(rel, os.pardir):
        return None, 'outside-root'
    if _under(rel, trash_dir):
        return None, 'already-trashed'
    if prune_prefix and not rel.startswith(prune_prefix):
        return None, 'outside-prefix'
    return src, rel


def _trash_move(root, trash_dir, src, rel):
    dst = os.path.join(os.path.realpath(os.path.join(root, trash_dir)), rel)
    folder = os.path.dirname(dst)
    if os.path.realpath(folder) != folder:
        raise OSError(f'a folder in the trash is a symlink: {folder}')
    if os.path.lexists(dst):
        raise FileExistsError(f'already in trash: {dst}')
    os.makedirs(folder, exist_ok=True)
    shutil.move(src, dst)
    with open(os.path.join(root, trash_dir, 'trashed.log'), 'a') as fh:
        fh.write(f'{datetime.now().isoformat(timespec="seconds")}\t{rel}\n')
        fh.flush()
        os.fsync(fh.fileno())


@cli.command()
@click.option('--root', envvar='MOP_ROOT', required=True,
              help='Base directory; only files under it may be trashed')
@click.option('--prune-prefix', default=None, callback=_norm_prefix,
              help='Only files under this (root-relative) prefix may be trashed -- '
                   'same guard dedup already applies, opt-in here since trash is '
                   'also used for one-off paths that are not prefix-shaped')
@click.option('--trash-dir', default='.trash',
              help='Recovery directory under ROOT (default: .trash)')
@click.option('--dry-run', is_flag=True, help='Show what would move, change nothing')
@allow_network_option
@click.argument('paths', nargs=-1)
def trash(root, prune_prefix, trash_dir, dry_run, allow_network, paths):
    """Move files into ROOT/<trash-dir> preserving their relative path.

    PATHS may be file:// URIs, absolute paths, or paths relative to ROOT; pass
    '-' to read newline-separated paths from stdin (pipeline style), e.g.

        cut -f2 confirmed.tsv | ./local.py trash --root /srv/photos \\
            --prune-prefix incoming/ -
    """
    require_local(root, allow_network)
    root = os.path.realpath(root)
    items = []
    for p in paths:
        if p == '-':
            items.extend(line.strip() for line in sys.stdin if line.strip())
        else:
            items.append(p)

    moved = skipped = errored = 0
    for raw in items:
        src, rel = _resolve_under_root(root, raw, trash_dir, prune_prefix)
        if src is None:
            click.echo(f'SKIP {rel}: {raw}', err=True)
            skipped += 1
            continue
        if not os.path.exists(src):
            click.echo(f'SKIP missing: {rel}', err=True)
            skipped += 1
            continue
        if dry_run:
            click.echo(f'would trash: {rel}')
            moved += 1
            continue
        try:
            _trash_move(root, trash_dir, src, rel)
            moved += 1
            click.echo(f'trashed: {rel}')
        except OSError as e:
            errored += 1
            click.echo(f'ERROR {rel}: {e}', err=True)

    click.echo(f'{"dry-run: " if dry_run else ""}'
               f'{moved} trashed, {skipped} skipped, {errored} errored', err=True)
    if errored:
        sys.exit(1)


def trash_dupes(conn, root, removable, survivor, apply=False, limit=0, trash_dir='.trash'):
    root = os.path.realpath(root)
    trash_path = os.path.join(root, trash_dir)
    groups = conn.execute(
        'SELECT sha1 FROM files WHERE sha1 != ? GROUP BY sha1 HAVING COUNT(*) > 1',
        (EMPTY_SHA1,)).fetchall()

    trashed = set()
    bytes_freed = mismatch = nosurv = 0
    for (sha,) in groups:
        if limit and len(trashed) >= limit:
            break
        copies = {}
        for uri, size in conn.execute('SELECT uri, size FROM files WHERE sha1 = ?', (sha,)):
            p = os.path.realpath(uri.removeprefix('file://'))
            rel = os.path.relpath(p, root)
            if rel.split(os.sep)[0] != '..' and os.path.isfile(p) and not _inside(p, trash_path):
                copies[rel] = (p, size or 0)
        dupes = {rel for rel in copies if removable(rel)}
        survivors = sorted(filter(survivor, copies), key=lambda rel: (rel in dupes, len(rel), rel))
        if not dupes or not survivors:
            continue

        kept = next((rel for rel in survivors if fresh_sha1(copies[rel][0]) == sha), None)
        if kept is None:
            nosurv += 1
            continue

        for rel in sorted(dupes - {kept}):
            if limit and len(trashed) >= limit:
                break
            p, size = copies[rel]
            if fresh_sha1(p) != sha:
                mismatch += 1
                click.echo(f'MISMATCH (not trashing): {rel}', err=True)
                continue
            if os.path.samefile(p, copies[kept][0]):
                click.echo(f'SAME FILE as {kept} (not trashing): {rel}', err=True)
                continue
            if apply:
                try:
                    _trash_move(root, trash_dir, p, rel)
                except OSError as e:
                    click.echo(f'ERROR {rel}: {e}', err=True)
                    continue
            click.echo(f'{"trashed" if apply else "would trash"}: {rel}')
            trashed.add(p)
            bytes_freed += size

    click.echo(f'{"" if apply else "dry-run: "}{len(trashed)} confirmed '
               f'({bytes_freed / 1024**3:.2f} GB), {mismatch} mismatch, '
               f'{nosurv} groups without a live survivor', err=True)
    return trashed


@cli.command()
@click.option('--dbpath', envvar='MOP_DB', required=True, type=click.Path(exists=True, dir_okay=False),
              help='Index used to find candidate duplicate groups')
@click.option('--root', envvar='MOP_ROOT', required=True,
              help='Mount root; resolves indexed paths and holds the trash dir')
@click.option('--prune-prefix', required=True, callback=_norm_prefix,
              help='Only files under this (root-relative) prefix are candidates for removal')
@click.option('--trash-dir', default='.trash')
@click.option('--limit', type=int, default=0,
              help='Stop after N confirmed removals (0 = all); useful for a cautious first batch')
@click.option('--apply', is_flag=True, help='Trash confirmed dupes (default: dry run, change nothing)')
@allow_network_option
def dedup(dbpath, root, prune_prefix, trash_dir, limit, apply, allow_network):
    """Trash exact duplicates, re-verifying content with a FRESH hash.

    The index is used only to find candidate groups (files sharing a recorded
    sha1). Before removing anything, a fresh sha1 is recomputed from the current
    bytes of the removable copy and of a surviving copy OUTSIDE --prune-prefix;
    the removable is trashed only when both hashes match the index.
    A removable copy that changed since it was indexed is reported as a mismatch
    and kept. Indexed files that no longer exist are ignored. Dry run unless
    --apply.
    """
    require_local(root, allow_network, dbpath)
    trash_dupes(store.connect(dbpath), root,
                removable=lambda rel: rel.startswith(prune_prefix),
                survivor=lambda rel: not rel.startswith(prune_prefix),
                apply=apply, limit=limit, trash_dir=trash_dir)


if __name__ == '__main__':
    cli()
