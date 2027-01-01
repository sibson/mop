# mop Design

## Purpose

mop indexes files across local filesystems and Backblaze B2, then diffs those
indexes to drive dedup/cleanup decisions. It follows the UNIX philosophy:
narrow commands, piped together, rather than one command that does everything.

## Architecture

```
mopcli.py          unified CLI entry point (click group of group)
  ├── b2.py         index/inspect/hide against a B2 bucket
  ├── local.py      index/trash/dedup/similar against a local filesystem
  │     └── photos.py photo fingerprints: make, turn, search, compare
  └── store.py      the index format itself: schema, connect(), FileMetaData,
                     and cross-index commands (ls, meta, missing, present,
                     merge, dupes, usage)
```

`b2.py` and `local.py` each know how to walk *their* source (bucket vs
filesystem) and produce `FileMetaData` rows. `store.py` owns everything about
what an index *is* — it has no bucket/filesystem-specific code. Each backend
writes into its own SQLite file; there is no shared/live database, and no
process holds a db open longer than one command invocation.

mop knows nothing about any particular archive. A workflow such as "file this
folder by capture year" lives with the archive it serves, and imports
`local.refresh()` and `local.trash_dupes()`, passing its own rules for which
files may go and which copies count as survivors.

Commands can also be run standalone (`./local.py ...`, `./b2.py ...`,
`./store.py ...`) — `mopcli.py` just wires the three click groups together
under one binary.

## Data model

One index = one SQLite file. Its `files` table is keyed by URI (the file's
location — `file:///path` or `b2://bucket/path`). `sha1` (content hash) is a
plain indexed column, not a separate maintained structure: dedup and
cross-index present/missing/merge are ordinary SQL over that index rather than
a hand-kept sha→uris mapping.

```sql
CREATE TABLE files (
    uri   TEXT PRIMARY KEY,   -- location: file:///path or b2://bucket/path
    sha1  TEXT NOT NULL,      -- content hash (dedup / cross-index key)
    path  TEXT NOT NULL,
    size  INTEGER,            -- bytes; NULL when unknown (source didn't report it)
    extra TEXT                -- JSON: remaining metadata (fileName, bucket, fileId, ...); NULL if none
);
CREATE INDEX idx_files_sha1 ON files(sha1);
```

Rationale:
- `uri` as primary key makes indexing an upsert (`INSERT OR REPLACE`) — no
  read-modify-write per file.
- `sha1` indexed, not primary, because it's not unique — many URIs share a
  hash (duplicates) by design. Grouping/filtering on it is index-driven SQL.
- `size` is a typed column (not buried in `extra`) because `usage` aggregates
  on it (`SUM`, `COUNT`, `WHERE size IS NULL`) — that only stays cheap as a
  real column.
- `extra` is open-ended JSON so each backend can carry its own metadata
  (`fileName`, `bucket`, `fileId`, ...) without schema churn or a column per
  backend-specific field.

### Photo fingerprints

```sql
CREATE TABLE photos (
    sha1        TEXT PRIMARY KEY,  -- same as files.sha1
    width       INTEGER,           -- pixels, after rotation; 0 if unreadable
    height      INTEGER,
    fingerprint TEXT               -- 128 bits as hex
);
```

- A fingerprint belongs to the content, so exact copies share a row and a moved
  file keeps its own. Rows stay when their files go, because a move looks like
  one file going and another arriving.
- No row means the photo has not been tried. A row without a fingerprint means
  it is nearly blank or, with a size of 0, unreadable; neither is tried again.
  A disk error stores no row, so the next run tries again.
- A NULL width was written before HEIC support, when a HEIC named `.jpg` was
  unreadable. `index` tries those photos once more.
- After adding another format, `DELETE FROM photos WHERE width = 0` makes
  `index` try the unreadable files again.
- Changing how fingerprints are made means emptying `photos`: `index` never
  recomputes a row that exists.

Each bit says whether one cell of a small grey grid is brighter than the next:
64 across a 9x8 grid and 64 down an 8x9 one. The two grids mirror each other,
so turning a photo by 90 degrees only reorders and flips bits, and sideways
copies are found without storing more. Cells that are about equal count the one
nearer the centre as brighter, because that rule also turns with the photo.

Pragmas on connect: `journal_mode=WAL`, `synchronous=NORMAL`. Callers control
their own transactions/commits — `store.connect()` never commits for you.

Full history and the reasoning behind this schema (it replaced a LevelDB
key/value store) is in [sqlite-migration-spec.md](sqlite-migration-spec.md).

## Command surface

| Area | Commands | Role |
|------|----------|------|
| `b2.py` | `login`, `sha1sum`, `index`, `usage`, `hide` | Read/inspect a B2 bucket; `hide` is the only mutation, and only marks objects for B2 lifecycle aging (not a delete) |
| `local.py` | `sha1sum`, `index`, `similar`, `trash`, `dedup` | Read/inspect a local tree; `similar` only reports; `trash`/`dedup` move files, never delete them outright |
| `store.py` | `mk`, `rm`, `truncate`, `ls`, `meta`, `missing`, `present`, `merge`, `dupes`, `usage` | Operate on index files directly: create/inspect/compare/combine, independent of where the index came from |

## Safety model

Nothing in mop deletes your files outright:
- `local.py trash`/`dedup` move files into `<root>/.trash/`, preserving
  relative path, and append an entry to `trashed.log` — recoverable by `mv`
  back, auditable by reading the log.
- `trash_dupes()` (behind `dedup`) re-hashes files fresh at removal time (never
  trusts the index alone) and only trashes a copy once a live survivor's hash
  is confirmed to match. If a caller's rules let the same copy be both
  removable and a survivor, one such copy stays; copies that may not be
  removed are kept first. Hardlinks, and other spellings of one path on a
  case-insensitive disk, are the same file and never count as two copies.
  A stale index row or a changed file surfaces as a mismatch and is left
  alone.
- `similar` never feeds `dedup`. Burst shots score as high as real copies with
  changed brightness, so a match is a suggestion for a person to check.
- `trash` moves exactly what it is given, without that check. Don't feed it
  index output to remove duplicates; use `dedup`.
- `index`, `similar`, `dedup` and `trash` refuse files on a network mount unless given
  `--allow-network`, and never open an index on one: SQLite's WAL mode is not
  safe there.
- `b2.py hide` marks an object hidden (B2's own soft-delete); it does not
  permanently remove it. `--dry-run` and `--log` make a real run inspectable
  and auditable before/after the fact.
- `store.py rm` deletes only mop indexes, which can be rebuilt. It refuses any
  other file.
- `store.py merge` is target-wins: a source index can only add new URIs, never
  overwrite an existing target row; a sha1 conflict on a shared URI is
  reported on stderr, not silently resolved.

## See also

- [sqlite-migration-spec.md](sqlite-migration-spec.md) — why the store is
  SQLite and not LevelDB, and the schema's design rationale in detail.
