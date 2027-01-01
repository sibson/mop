# mop
Collection of CLI commands to help de-dupe, merge and manage files between local and remote systems. Mop follows the UNIX philosophy of combining commands together to build pipelines


# Setup

Managed with [uv](https://docs.astral.sh/uv/). The index store is native SQLite
(Python stdlib) — no system libraries to build:

```
make setup                     # uv sync
```

Run commands via `uv run`:

```
uv run mopcli.py --help
```

Or use individual scripts:
- `uv run b2.py` — Backblaze B2 operations
- `uv run local.py` — Local filesystem operations
- `uv run store.py` — Index database analysis


## Indexing

### Backblaze
```
./b2.py index --recursive --dbpath mybucket.db MyBucket
```
This replaces the index with what is in the bucket now. If the listing fails,
the old index stays as it was.

### Local filesystem
```
./local.py index --dbpath somedir.db /home/myuser/somedir
```
Run it again to update the index: only new and changed files (by size and
modification time) are hashed, and files that are gone are dropped.

Photos also get a fingerprint and their pixel size, for
[finding similar photos](#finding-similar-photos). The first run on an index
from before fingerprints decodes every photo once, without hashing anything
again. An index from before HEIC support decodes only its HEIC photos and the
files it could not read.

Run mop on the machine that holds the files. The index can't be on a network
mount, and files on one need `--allow-network`. `MOP_DB` and `MOP_ROOT` set
the default `--dbpath` and `--root`.

## Removing duplicates
```
./local.py dedup --dbpath photos.db --root /srv/photos --prune-prefix incoming/          # dry run
./local.py dedup --dbpath photos.db --root /srv/photos --prune-prefix incoming/ --apply
```
Scripts with their own rules about which copy to keep can import
`local.refresh()` and `local.trash_dupes()`.

## Finding similar photos
Checksums miss the same picture saved at another size or with other tags.
`similar` lists pairs that look alike, the smaller one first:
```
./local.py similar --dbpath photos.db --exclude-prefix /srv/photos/.trash/
2	0.971	180x240	<	1704x2272	/srv/photos/small.jpg	/srv/photos/large.jpg
```
The columns are the bits that differ between the fingerprints (of 128), how
well small grey copies match (1 is identical), size, `<` or `=` for fewer or
the same number of pixels, size, and both paths. `--json` prints one object per
line. A name with a tab or newline appears only there.

**Look before you remove anything.** Shots taken seconds apart score as high as
real copies with changed brightness, so no setting separates them. `similar`
only reports. Pairs with `<` are more likely to be real copies than pairs with
`=`:
```
./local.py similar --dbpath photos.db | awk -F'\t' '$4 == "<"'
```

Copies turned sideways are found. Nearly blank photos are left out because they
all look alike. Files over 512 MiB are never read as photos.

HEIC photos are compared by their built-in thumbnail when it is a true small
copy, and decoded in full otherwise. Most HEICs that are cut short are reported
as unreadable. Other damage can go unnoticed, so open a HEIC in full before
removing its JPEG copy.


## Storage Auditing

### Live bucket usage (no database needed)
```
./b2.py usage --top 20 MyBucket
```

### From an indexed database (requires `size` in metadata)
```
./store.py usage --top 20 --csv mybucket.db
```


## Cross-Index Operations

### List files present in targetindex AND source indexes
```
./store.py present targetindex someindex1 someindex2
```

### List files missing from targetindex but present in sources
```
./store.py missing targetindex someindex1 someindex2
```

### Find duplicates within a single index
```
./store.py dupes mybucket.db
```

### Merge indexes
```
./store.py merge targetindex sourceindex1 sourceindex2
```
The target must exist. To merge into a new index, create it first with
`./store.py mk targetindex`.


## Action: Hide/Delete Files

### Hide files matching a RegEx
```
./store.py meta b2.mybucket | jq -r 'select(.path | test(".\\.DS_Store")) | .path' | ./b2.py hide MyBucket -
```

### Hide files in a Bucket if they exist in another bucket
```
./store.py present newbucket oldbucket | cut -f 2 | ./b2.py hide oldbucket -
```
`hide` stops before hiding anything if a `b2://` URI names another bucket.


# Development

## DB Format

A single SQLite file. One row per indexed file, keyed by URI (its location);
`sha1` (the content hash) is an indexed column, so duplicate detection and
cross-index present/missing are derived by query rather than a separately
maintained index.

```sql
CREATE TABLE files (
    uri   TEXT PRIMARY KEY,   -- location, e.g. b2://bucket/path or file:///path
    sha1  TEXT NOT NULL,      -- content hash (dedup / cross-index key)
    path  TEXT NOT NULL,
    size  INTEGER,            -- bytes; NULL when unknown
    extra TEXT                -- JSON: fileName, bucket, fileId, ... (NULL if none)
);
CREATE INDEX idx_files_sha1 ON files(sha1);

CREATE TABLE photos (
    sha1        TEXT PRIMARY KEY,  -- same as files.sha1
    width       INTEGER,           -- pixels, after rotation; 0 if unreadable
    height      INTEGER,
    fingerprint TEXT               -- 128 bits as hex; NULL if nearly blank or unreadable
);
```

`merge` is target-wins: a source never overwrites an existing target URI. When a
source disagrees on a URI's `sha1`, the target value is kept and the conflict is
reported on stderr.

## Metadata

### b2
    URI: b2://bucket/path
    sha1:
    fileName:
    fileId:
    size:    (bytes, since mop b2 index fix)

### Local
    URI: file:///path
    sha1:
    fileName:

## Testing

```
make test          # or: uv run pytest tests/ -v
make lint
```
