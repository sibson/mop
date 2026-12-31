#!/usr/bin/env python3

import hashlib, json, os, re, shutil, subprocess, sys
from datetime import datetime

import click

import store


EMPTY_SHA1 = 'da39a3ee5e6b4b0d3255bfef95601890afd80709'


def sha1(filename, num_blocks=128):
    h = hashlib.sha1()
    with open(filename,'rb') as f:
        for chunk in iter(lambda: f.read(num_blocks*h.block_size), b''):
            h.update(chunk)
    return h.hexdigest()


def network_mount(path, mounts):
    path = os.path.realpath(path)
    best = ('', '')
    for line in mounts.splitlines():
        source, _, rest = line.partition(' on ')
        point = re.split(r' type | \(', rest)[0]
        if (path == point or path.startswith(point.rstrip('/') + '/')) and len(point) > len(best[1]):
            best = (source, point)
    return best[0] if best[0].startswith('//') or ':/' in best[0] else None


def require_local(dbpath, path, allow_network):
    mounts = subprocess.run(['mount'], capture_output=True, text=True, check=True).stdout
    for p, allowed in ((dbpath, False), (path, allow_network)):
        source = network_mount(p, mounts) if p and not allowed else None
        if source:
            hint = '' if p == dbpath else ', or pass --allow-network'
            raise click.ClickException(f'{p} is on a network mount ({source}): run mop on that host{hint}')


allow_network_option = click.option('--allow-network', is_flag=True,
                                    help='Work on files over a network mount (slow; the index must still be local)')


def walk(path):
    def unreadable(e):
        click.echo(f'SKIP {e.filename}: {e}', err=True)
    for dirpath, _, filenames in os.walk(path, onerror=unreadable):
        for name in filenames:
            yield os.path.abspath(os.path.join(dirpath, name))


def refresh(conn, path):
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        raise click.ClickException(f'{path} is not a directory')
    known = {uri: (size, json.loads(extra or '{}').get('mtime')) for uri, size, extra in conn.execute(
        "SELECT uri, size, extra FROM files WHERE uri LIKE ? ESCAPE '\\'",
        (store._like_prefix(f'file://{path}/'),))}
    hashed = same = errored = 0
    for fpath in walk(path):
        uri = f'file://{fpath}'
        try:
            st = os.stat(fpath)
            before = known.pop(uri, None)
            if before == (st.st_size, st.st_mtime_ns):
                same += 1
                continue
            sha, name = sha1(fpath), os.path.basename(fpath)
            store.FileMetaData(uri, sha, fpath, fileName=name, size=st.st_size, mtime=st.st_mtime_ns).write(conn)
            click.echo(f'{sha} {name}')
            hashed += 1
            if hashed % 500 == 0:
                conn.commit()
        except OSError as e:
            errored += 1
            click.echo(f'SKIP {fpath}: {e}', err=True)
    conn.executemany('DELETE FROM files WHERE uri = ?', [(u,) for u in known])
    conn.commit()
    click.echo(f'index: {hashed} hashed, {same} unchanged, {len(known)} gone, {errored} unreadable', err=True)


def fresh_sha1(path):
    try:
        return sha1(path)
    except OSError:
        return None


def trash_dupes(conn, root, removable, survivor, keep_one=False, apply=False, limit=0, trash_dir='.trash'):
    trashed, freed, mismatch, nosurv = set(), 0, 0, 0
    groups = conn.execute('SELECT sha1 FROM files WHERE sha1 != ? GROUP BY sha1 HAVING COUNT(*) > 1',
                          (EMPTY_SHA1,)).fetchall()
    for (sha,) in groups:
        candidates, keepers = {}, {}
        for uri, size in conn.execute('SELECT uri, size FROM files WHERE sha1 = ?', (sha,)):
            p = os.path.realpath(uri.removeprefix('file://'))
            rel = os.path.relpath(p, root)
            if rel.split(os.sep)[0] == '..' or _under(rel, trash_dir) or not os.path.isfile(p):
                continue
            if removable(rel):
                candidates[p] = (p, rel, size or 0)
            elif survivor(rel):
                keepers[p] = (p, rel, size or 0)
        if not candidates or not (keepers or keep_one):
            continue
        ranked = sorted((keepers or candidates).values(), key=lambda k: (len(k[1]), k[1]))
        kept = next((k for k in ranked if fresh_sha1(k[0]) == sha), None)
        if kept is None:
            nosurv += 1
            continue
        for p, rel, size in candidates.values():
            if p == kept[0]:
                continue
            if fresh_sha1(p) != sha:
                mismatch += 1
                click.echo(f'MISMATCH (not trashing): {rel}', err=True)
                continue
            if apply:
                try:
                    _trash_move(root, trash_dir, p, rel)
                except OSError as e:
                    click.echo(f'ERROR {rel}: {e}', err=True)
                    continue
            click.echo(f'{"trashed" if apply else "would trash"}: {rel}')
            trashed.add(p)
            freed += size
            if limit and len(trashed) >= limit:
                break
        if limit and len(trashed) >= limit:
            break
    click.echo(f'{"" if apply else "dry-run: "}{len(trashed)} confirmed ({freed / 1024**3:.2f} GB), '
               f'{mismatch} mismatch, {nosurv} groups without a live survivor', err=True)
    return trashed


@click.group()
def cli():
    pass


@cli.command()
@click.argument('path')
@click.option('--recursive')
def sha1sum(path, recursive):
    for dirpath, dirnames, filenames in os.walk(path):
        for f in filenames:
            filename = os.path.join(dirpath, f)
            print(f'{sha1(filename)}: {filename}')


@cli.command()
@click.option('--dbpath', envvar='MOP_DB', default='.mop.db')
@allow_network_option
@click.argument('path')
def index(dbpath, allow_network, path):
    require_local(dbpath, path, allow_network)
    refresh(store.connect(dbpath, create=True), path)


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


def _resolve_under_root(root, raw, trash_dir, prune_prefix=None):
    """Map an input path to (abspath, rel-to-root), or (None, reason)."""
    src = raw[len('file://'):] if raw.startswith('file://') else raw
    if not os.path.isabs(src):
        src = os.path.join(root, src)
    src = os.path.abspath(src)
    rel = os.path.relpath(src, root)
    if rel == '.' or rel.startswith('..') or os.path.isabs(rel):
        return None, 'outside-root'
    if _under(rel, trash_dir):
        return None, 'already-trashed'
    if prune_prefix and not rel.startswith(prune_prefix):
        return None, 'outside-prefix'
    return src, rel


def _trash_move(root, trash_dir, src, rel):
    dst = os.path.join(root, trash_dir, rel)
    if os.path.lexists(dst):
        raise FileExistsError(f'already in trash: {dst}')
    os.makedirs(os.path.dirname(dst), exist_ok=True)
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
    require_local(None, root, allow_network)
    root = os.path.abspath(root)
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
            click.echo(f'SKIP {rel}: {raw}', err=True); skipped += 1; continue
        if not os.path.exists(src):
            click.echo(f'SKIP missing: {rel}', err=True); skipped += 1; continue
        if dry_run:
            click.echo(f'would trash: {rel}'); moved += 1; continue
        try:
            _trash_move(root, trash_dir, src, rel)
            moved += 1; click.echo(f'trashed: {rel}')
        except OSError as e:
            errored += 1; click.echo(f'ERROR {rel}: {e}', err=True)

    click.echo(f'{"dry-run: " if dry_run else ""}'
               f'{moved} trashed, {skipped} skipped, {errored} errored', err=True)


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
    Stale index rows or changed files surface as mismatches and are never
    removed. Dry run unless --apply.
    """
    require_local(dbpath, root, allow_network)
    trash_dupes(store.connect(dbpath), os.path.realpath(root),
                removable=lambda rel: rel.startswith(prune_prefix), survivor=lambda rel: True,
                apply=apply, limit=limit, trash_dir=trash_dir)


if __name__ == '__main__':
    cli()
