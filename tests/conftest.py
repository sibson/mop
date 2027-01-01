import pytest

import store


@pytest.fixture
def db_path(tmp_path):
    """Path (str) to a fresh, empty sqlite db file created with the schema."""
    path = str(tmp_path / 'test.db')
    conn = store.connect(path, create=True)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def seed(tmp_path):
    """Return a helper that seeds rows into a db and commits.

    Usage:
        path = seed('a.db', [
            ('uri', 'sha1', 'path'),                 # positional
            ('uri', 'sha1', 'path', {'size': 100}),  # + kwargs dict
        ])

    The db is created if it does not exist. Returns the db path (str).
    """
    def _seed(name, rows):
        path = str(tmp_path / name)
        conn = store.connect(path, create=True)
        for row in rows:
            uri, sha1, p = row[0], row[1], row[2]
            kwargs = row[3] if len(row) > 3 else {}
            store.FileMetaData(uri, sha1, p, **kwargs).write(conn)
        conn.commit()
        conn.close()
        return path

    return _seed
