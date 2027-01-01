import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

import local
import store
from local import cli as local_cli
from store import cli as store_cli


@pytest.fixture
def runner():
    return CliRunner()


PRUNE = ['--prune-prefix', 'incoming/old disk']


class TestSha1sum:

    def test_sha1sum_command(self, capsys):
        with patch('local.os.walk') as mock_walk:
            mock_walk.return_value = [
                ('/base', [], ['a.txt', 'b.jpg']),
            ]
            with patch('local.sha1') as mock_sha1:
                mock_sha1.side_effect = ['sha_a', 'sha_b']

                raw_func = local_cli.commands['sha1sum'].callback
                raw_func('/base')

                captured = capsys.readouterr()
                assert 'sha_a: /base/a.txt' in captured.out
                assert 'sha_b: /base/b.jpg' in captured.out


class TestIndex:

    def _tree(self, tmp_path, files):
        """Create real files under tmp_path; return the root dir path (str)."""
        root = tmp_path / 'tree'
        for rel, content in files.items():
            f = root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(content)
        return str(root)

    def test_index_writes_real_db(self, tmp_path, runner):
        root = self._tree(tmp_path, {
            'a.txt': b'hello',
            'b.jpg': b'world',
        })
        dbpath = str(tmp_path / 'idx.db')

        result = runner.invoke(local_cli, ['index', '--dbpath', dbpath, root])
        assert result.exit_code == 0
        assert 'a.txt' in result.output
        assert 'b.jpg' in result.output

        conn = store.connect(dbpath)
        rows = conn.execute('SELECT uri, sha1, path, size, extra FROM files').fetchall()
        conn.close()
        assert len(rows) == 2
        by_name = {r[0].rsplit('/', 1)[-1]: r for r in rows}
        # size column populated; fileName captured in extra.
        assert by_name['a.txt'][3] == len(b'hello')
        assert store.loads(by_name['a.txt'][4])['fileName'] == 'a.txt'
        # uri is a file:// absolute path
        assert by_name['a.txt'][0].startswith('file://')

    def test_index_then_store_ls_reads_back(self, tmp_path, runner):
        root = self._tree(tmp_path, {'x.txt': b'data'})
        dbpath = str(tmp_path / 'idx2.db')

        result = runner.invoke(local_cli, ['index', '--dbpath', dbpath, root])
        assert result.exit_code == 0

        # store ls reads the db the index wrote.
        import hashlib
        sha = hashlib.sha1(b'data').hexdigest()
        ls = runner.invoke(store_cli, ['ls', dbpath])
        assert ls.exit_code == 0
        assert sha in ls.output
        assert 'x.txt' in ls.output

    def test_index_then_store_dupes(self, tmp_path, runner):
        # Two files with identical content share a sha1 -> dupes reports them.
        root = self._tree(tmp_path, {
            'one.txt': b'same-content',
            'sub/two.txt': b'same-content',
            'uniq.txt': b'different',
        })
        dbpath = str(tmp_path / 'idx3.db')
        assert runner.invoke(local_cli, ['index', '--dbpath', dbpath, root]).exit_code == 0

        dupes = runner.invoke(store_cli, ['dupes', dbpath])
        assert dupes.exit_code == 0
        lines = dupes.output.splitlines()
        assert len(lines) == 1  # exactly one duplicated sha1 group
        sha1, uris = lines[0].split('\t')
        assert sorted(uris.split(' ')) == [f'file://{root}/one.txt', f'file://{root}/sub/two.txt']

    def test_index_default_dbpath(self, tmp_path, runner):
        root = self._tree(tmp_path, {'a.txt': b'hi'})
        # isolate default '.mop.db' inside the CliRunner filesystem
        with runner.isolated_filesystem():
            result = runner.invoke(local_cli, ['index', root])
            assert result.exit_code == 0
            import os
            assert os.path.exists('.mop.db')

    def test_index_hashes_only_new_and_changed_files(self, tmp_path, runner):
        root = self._tree(tmp_path, {'same.txt': b'same', 'edited.txt': b'old'})
        dbpath = str(tmp_path / 'incr.db')
        assert runner.invoke(local_cli, ['index', '--dbpath', dbpath, root]).exit_code == 0
        self._tree(tmp_path, {'edited.txt': b'newer', 'added.txt': b'add'})
        second = runner.invoke(local_cli, ['index', '--dbpath', dbpath, root])
        assert 'edited.txt' in second.output
        assert 'added.txt' in second.output
        assert 'same.txt' not in second.output

    def test_index_drops_missing_files_under_path_only(self, tmp_path, runner):
        import os
        root = self._tree(tmp_path, {'a/gone.txt': b'1', 'a/kept.txt': b'2', 'a_b/gone.txt': b'3'})
        dbpath = str(tmp_path / 'gone.db')
        runner.invoke(local_cli, ['index', '--dbpath', dbpath, root])
        os.remove(os.path.join(root, 'a/gone.txt'))
        os.remove(os.path.join(root, 'a_b/gone.txt'))
        runner.invoke(local_cli, ['index', '--dbpath', dbpath, os.path.join(root, 'a')])
        uris = [u for (u,) in store.connect(dbpath).execute('SELECT uri FROM files ORDER BY uri')]
        assert [u.split('/tree/')[1] for u in uris] == ['a/kept.txt', 'a_b/gone.txt']

    def test_index_missing_path_keeps_rows(self, tmp_path, runner):
        import os
        root = self._tree(tmp_path, {'a.txt': b'1'})
        dbpath = str(tmp_path / 'unmounted.db')
        runner.invoke(local_cli, ['index', '--dbpath', dbpath, root])
        os.rename(root, root + '-moved')
        assert runner.invoke(local_cli, ['index', '--dbpath', dbpath, root]).exit_code != 0
        assert store.connect(dbpath).execute('SELECT COUNT(*) FROM files').fetchone()[0] == 1

    def test_index_handles_nested_dirs(self, tmp_path, runner):
        root = self._tree(tmp_path, {'sub/deep.txt': b'deep'})
        dbpath = str(tmp_path / 'nested.db')
        result = runner.invoke(local_cli, ['index', '--dbpath', dbpath, root])
        assert result.exit_code == 0
        assert 'deep.txt' in result.output
        conn = store.connect(dbpath)
        uris = [r[0] for r in conn.execute('SELECT uri FROM files')]
        conn.close()
        assert len(uris) == 1
        assert uris[0].endswith('sub/deep.txt')

    def test_index_skips_unreadable_file(self, tmp_path, runner):
        # regression: one unreadable file must not abort the whole walk.
        root = self._tree(tmp_path, {'bad.txt': b'x', 'good.txt': b'y'})
        dbpath = str(tmp_path / 'unreadable.db')

        from local import sha1 as real_local_sha1

        def fake_sha1(path, *a, **kw):
            if path.endswith('bad.txt'):
                raise PermissionError(13, 'denied')
            return real_local_sha1(path)

        with patch('local.sha1', side_effect=fake_sha1):
            result = runner.invoke(local_cli, ['index', '--dbpath', dbpath, root])

        assert result.exit_code == 0
        assert 'good.txt' in result.output
        conn = store.connect(dbpath)
        uris = [r[0] for r in conn.execute('SELECT uri FROM files')]
        conn.close()
        assert len(uris) == 1
        assert uris[0].endswith('good.txt')


def _tree(tmp_path, files):
    root = tmp_path / 'tree'
    for rel, content in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content)
    return str(root)


class TestTrash:

    def test_moves_preserving_layout_and_logs(self, tmp_path, runner):
        root = _tree(tmp_path, {'a/b/c.txt': b'x'})
        r = runner.invoke(local_cli, ['trash', '--root', root, 'a/b/c.txt'])
        assert r.exit_code == 0
        import os
        assert not os.path.exists(os.path.join(root, 'a/b/c.txt'))
        assert os.path.exists(os.path.join(root, '.trash/a/b/c.txt'))
        log = open(os.path.join(root, '.trash/trashed.log')).read()
        assert 'a/b/c.txt' in log

    def test_dry_run_changes_nothing(self, tmp_path, runner):
        root = _tree(tmp_path, {'x.txt': b'x'})
        r = runner.invoke(local_cli, ['trash', '--root', root, '--dry-run', 'x.txt'])
        assert r.exit_code == 0
        assert 'would trash: x.txt' in r.output
        import os
        assert os.path.exists(os.path.join(root, 'x.txt'))
        assert not os.path.exists(os.path.join(root, '.trash'))

    def test_skips_outside_root(self, tmp_path, runner):
        root = _tree(tmp_path, {'x.txt': b'x'})
        outside = str(tmp_path / 'elsewhere.txt')
        (tmp_path / 'elsewhere.txt').write_bytes(b'y')
        r = runner.invoke(local_cli, ['trash', '--root', root, outside])
        assert r.exit_code == 0
        assert 'outside-root' in r.output
        import os
        assert os.path.exists(outside)

    def test_skips_missing(self, tmp_path, runner):
        root = _tree(tmp_path, {'here.txt': b'x'})
        r = runner.invoke(local_cli, ['trash', '--root', root, 'gone.txt'])
        assert r.exit_code == 0
        assert 'SKIP missing' in r.output

    def test_reads_stdin(self, tmp_path, runner):
        root = _tree(tmp_path, {'one.txt': b'1', 'two.txt': b'2'})
        r = runner.invoke(local_cli, ['trash', '--root', root, '-'],
                          input='one.txt\ntwo.txt\n')
        assert r.exit_code == 0
        import os
        assert os.path.exists(os.path.join(root, '.trash/one.txt'))
        assert os.path.exists(os.path.join(root, '.trash/two.txt'))

    def test_symlinked_folder_does_not_reach_outside_root(self, tmp_path, runner):
        root = _tree(tmp_path, {'x.txt': b'x'})
        (tmp_path / 'outside').mkdir()
        (tmp_path / 'outside/f').write_bytes(b'f')
        os.symlink(tmp_path / 'outside', root + '/link')
        r = runner.invoke(local_cli, ['trash', '--root', root, 'link/f'])
        assert 'outside-root' in r.output
        assert (tmp_path / 'outside/f').exists()

    def test_symlink_is_trashed_not_its_target(self, tmp_path, runner):
        root = _tree(tmp_path, {'x.txt': b'x'})
        os.symlink('x.txt', root + '/link')
        runner.invoke(local_cli, ['trash', '--root', root, 'link'])
        assert os.path.islink(root + '/.trash/link')
        assert os.path.exists(root + '/x.txt')

    def test_symlinked_folder_in_the_trash_does_not_lead_outside(self, tmp_path, runner):
        root = _tree(tmp_path, {'folder/f': b'f'})
        (tmp_path / 'outside').mkdir()
        os.mkdir(root + '/.trash')
        os.symlink(tmp_path / 'outside', root + '/.trash/folder')
        r = runner.invoke(local_cli, ['trash', '--root', root, 'folder/f'])
        assert r.exit_code == 1
        assert os.path.exists(root + '/folder/f')
        assert not os.listdir(tmp_path / 'outside')

    def test_symlinked_root_accepts_either_spelling(self, tmp_path, runner):
        root = _tree(tmp_path, {'a': b'a', 'b': b'b'})
        alias = str(tmp_path / 'alias')
        os.symlink(root, alias)
        r = runner.invoke(local_cli, ['trash', '--root', alias, alias + '/a', root + '/b'])
        assert '2 trashed' in r.output

    def test_failed_move_exits_with_an_error(self, tmp_path, runner):
        root = _tree(tmp_path, {'a': b'new', '.trash/a': b'old', 'b': b'b'})
        r = runner.invoke(local_cli, ['trash', '--root', root, 'a', 'b'])
        assert r.exit_code == 1
        assert '1 trashed, 0 skipped, 1 errored' in r.output

    def test_prune_prefix_allows_matching_path(self, tmp_path, runner):
        root = _tree(tmp_path, {'incoming/x.txt': b'x'})
        r = runner.invoke(local_cli, ['trash', '--root', root,
                                       '--prune-prefix', 'incoming/', 'incoming/x.txt'])
        assert r.exit_code == 0
        import os
        assert os.path.exists(os.path.join(root, '.trash/incoming/x.txt'))

    def test_prune_prefix_refuses_path_outside_it(self, tmp_path, runner):
        root = _tree(tmp_path, {'2020/keep.txt': b'x'})
        r = runner.invoke(local_cli, ['trash', '--root', root,
                                       '--prune-prefix', 'incoming/', '2020/keep.txt'])
        assert r.exit_code == 0
        assert 'outside-prefix' in r.output
        import os
        assert os.path.exists(os.path.join(root, '2020/keep.txt'))


class TestDedup:

    def _indexed(self, tmp_path, runner, files):
        root = _tree(tmp_path, files)
        dbpath = str(tmp_path / 'idx.db')
        assert runner.invoke(local_cli, ['index', '--dbpath', dbpath, root]).exit_code == 0
        return root, dbpath

    def test_apply_trashes_removable_keeps_survivor(self, tmp_path, runner):
        root, db = self._indexed(tmp_path, runner, {
            '2015/photo.jpg': b'same-bytes',
            'incoming/old disk/photo.jpg': b'same-bytes',
        })
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root, '--apply'])
        assert r.exit_code == 0
        assert '1 confirmed' in r.output
        import os
        assert not os.path.exists(os.path.join(root, 'incoming/old disk/photo.jpg'))
        assert os.path.exists(os.path.join(root, '.trash/incoming/old disk/photo.jpg'))
        assert os.path.exists(os.path.join(root, '2015/photo.jpg'))  # survivor stays

    def test_dry_run_does_not_move(self, tmp_path, runner):
        root, db = self._indexed(tmp_path, runner, {
            '2015/p.jpg': b'dup',
            'incoming/old disk/p.jpg': b'dup',
        })
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root])
        assert r.exit_code == 0
        assert 'would trash' in r.output
        import os
        assert os.path.exists(os.path.join(root, 'incoming/old disk/p.jpg'))
        assert not os.path.exists(os.path.join(root, '.trash'))

    def test_changed_survivor_does_not_count(self, tmp_path, runner):
        import os
        root, db = self._indexed(tmp_path, runner, {'2015/p': b'dup', 'incoming/p': b'dup'})
        with open(os.path.join(root, '2015/p'), 'wb') as fh:
            fh.write(b'rot')
        r = runner.invoke(local_cli, ['dedup', '--dbpath', db, '--root', root, '--prune-prefix', 'incoming', '--apply'])
        assert '1 groups without a live survivor' in r.output
        assert os.path.exists(os.path.join(root, 'incoming/p'))

    def test_fresh_hash_mismatch_is_not_trashed(self, tmp_path, runner):
        # indexed as identical, but the removable file changed after indexing:
        # the fresh recompute must catch it and refuse to delete.
        root, db = self._indexed(tmp_path, runner, {
            '2015/p.jpg': b'original',
            'incoming/old disk/p.jpg': b'original',
        })
        import os
        with open(os.path.join(root, 'incoming/old disk/p.jpg'), 'wb') as fh:
            fh.write(b'TAMPERED-now-different')
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root, '--apply'])
        assert r.exit_code == 0
        assert 'MISMATCH' in r.output
        assert '1 mismatch' in r.output
        assert os.path.exists(os.path.join(root, 'incoming/old disk/p.jpg'))  # not trashed

    def test_no_survivor_outside_prefix_is_skipped(self, tmp_path, runner):
        # both copies live under the prune prefix -> nothing is safe to remove
        root, db = self._indexed(tmp_path, runner, {
            'incoming/old disk/a/p.jpg': b'dup',
            'incoming/old disk/b/p.jpg': b'dup',
        })
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root, '--apply'])
        assert r.exit_code == 0
        assert '0 confirmed' in r.output
        import os
        assert os.path.exists(os.path.join(root, 'incoming/old disk/a/p.jpg'))
        assert os.path.exists(os.path.join(root, 'incoming/old disk/b/p.jpg'))

    def test_copy_in_trash_is_not_a_survivor(self, tmp_path, runner):
        root, db = self._indexed(tmp_path, runner, {
            '.trash/2015/p.jpg': b'dup',
            'incoming/old disk/p.jpg': b'dup',
        })
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root, '--apply'])
        assert r.exit_code == 0
        assert '0 confirmed' in r.output
        import os
        assert os.path.exists(os.path.join(root, 'incoming/old disk/p.jpg'))

    def test_symlink_is_not_a_survivor(self, tmp_path, runner):
        import os
        root = _tree(tmp_path, {'incoming/old disk/a.jpg': b'only-copy'})
        os.makedirs(os.path.join(root, '2015'))
        os.symlink(os.path.join(root, 'incoming/old disk/a.jpg'), os.path.join(root, '2015/a.jpg'))
        db = str(tmp_path / 'idx.db')
        assert runner.invoke(local_cli, ['index', '--dbpath', db, root]).exit_code == 0
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root, '--apply'])
        assert r.exit_code == 0
        assert '0 confirmed' in r.output
        assert os.path.exists(os.path.join(root, 'incoming/old disk/a.jpg'))

    def test_survivor_outside_root_does_not_count(self, tmp_path, runner):
        import os
        root = _tree(tmp_path, {'incoming/old disk/a.jpg': b'dup'})
        other = tmp_path / 'elsewhere'
        other.mkdir()
        (other / 'a.jpg').write_bytes(b'dup')
        db = str(tmp_path / 'idx.db')
        assert runner.invoke(local_cli, ['index', '--dbpath', db, root]).exit_code == 0
        assert runner.invoke(local_cli, ['index', '--dbpath', db, str(other)]).exit_code == 0
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root, '--apply'])
        assert r.exit_code == 0
        assert '0 confirmed' in r.output
        assert os.path.exists(os.path.join(root, 'incoming/old disk/a.jpg'))

    def test_existing_trash_entry_is_never_overwritten(self, tmp_path, runner):
        import os
        root, db = self._indexed(tmp_path, runner, {
            '.trash/incoming/old disk/a.jpg': b'v1-only-copy',
            '2016/a.jpg': b'v2',
            'incoming/old disk/a.jpg': b'v2',
        })
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root, '--apply'])
        assert r.exit_code == 0
        assert 'ERROR' in r.output
        assert open(os.path.join(root, '.trash/incoming/old disk/a.jpg'), 'rb').read() == b'v1-only-copy'
        assert os.path.exists(os.path.join(root, 'incoming/old disk/a.jpg'))

    def test_log_written_per_move_survives_abort(self, tmp_path, runner, monkeypatch):
        import shutil
        root, db = self._indexed(tmp_path, runner, {
            '2015/a': b'a', 'incoming/old disk/a': b'a',
            '2015/b': b'b', 'incoming/old disk/b': b'b',
        })
        real, calls = shutil.move, []
        def move(s, d):
            calls.append(s)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(s, d)
        monkeypatch.setattr(local.shutil, 'move', move)
        runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root, '--apply'])
        log = open(os.path.join(root, '.trash/trashed.log')).read().splitlines()
        assert len(log) == 1

    def test_prefix_without_slash_does_not_match_sibling(self, tmp_path, runner):
        import os
        root, db = self._indexed(tmp_path, runner, {'NEWER/a': b'a', '2015/a': b'a'})
        r = runner.invoke(local_cli, ['dedup', '--dbpath', db, '--root', root,
                                      '--prune-prefix', 'incoming', '--apply'])
        assert r.exit_code == 0
        assert os.path.exists(os.path.join(root, 'NEWER/a'))

    def test_empty_prefix_is_rejected(self, tmp_path, runner):
        import os
        root, db = self._indexed(tmp_path, runner, {'a/x': b'x', 'b/x': b'x'})
        r = runner.invoke(local_cli, ['dedup', '--dbpath', db, '--root', root,
                                      '--prune-prefix', '', '--apply'])
        assert r.exit_code != 0
        assert os.path.exists(os.path.join(root, 'a/x'))
        assert os.path.exists(os.path.join(root, 'b/x'))

    def test_missing_db_is_an_error(self, tmp_path, runner):
        import os
        root = _tree(tmp_path, {'a': b'a'})
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', str(tmp_path / 'typo.db'),
                                      '--root', root])
        assert r.exit_code != 0
        assert not os.path.exists(tmp_path / 'typo.db')

    def test_prefix_dir_symlink_to_survivor_is_not_removable(self, tmp_path, runner):
        import os
        root = _tree(tmp_path, {'2015/a.jpg': b'only-copy'})
        os.makedirs(os.path.join(root, 'incoming'))
        os.symlink(os.path.join(root, '2015'), os.path.join(root, 'incoming/link'))
        db = str(tmp_path / 'idx.db')
        for p in (root, os.path.join(root, 'incoming/link')):
            assert runner.invoke(local_cli, ['index', '--dbpath', db, p]).exit_code == 0
        r = runner.invoke(local_cli, ['dedup', '--dbpath', db, '--root', root,
                                      '--prune-prefix', 'incoming/', '--apply'])
        assert r.exit_code == 0
        assert '0 confirmed' in r.output
        assert os.path.exists(os.path.join(root, '2015/a.jpg'))

    def test_symlinked_root_still_dedups(self, tmp_path, runner):
        import os
        real = _tree(tmp_path, {'2015/a': b'x', 'incoming/a': b'x'})
        link = str(tmp_path / 'link')
        os.symlink(real, link)
        db = str(tmp_path / 'idx.db')
        assert runner.invoke(local_cli, ['index', '--dbpath', db, link]).exit_code == 0
        r = runner.invoke(local_cli, ['dedup', '--dbpath', db, '--root', link,
                                      '--prune-prefix', 'incoming/', '--apply'])
        assert r.exit_code == 0
        assert '1 confirmed' in r.output
        assert os.path.exists(os.path.join(real, '.trash/incoming/a'))
        assert os.path.exists(os.path.join(real, '2015/a'))

    def test_nested_trash_dir_is_excluded(self, tmp_path, runner):
        import os
        root, db = self._indexed(tmp_path, runner, {
            'bin/old/2015/p.jpg': b'dup',
            'incoming/old disk/p.jpg': b'dup',
        })
        r = runner.invoke(local_cli, ['dedup', *PRUNE, '--dbpath', db, '--root', root,
                                      '--trash-dir', 'bin/old', '--apply'])
        assert r.exit_code == 0
        assert '0 confirmed' in r.output
        assert os.path.exists(os.path.join(root, 'incoming/old disk/p.jpg'))

    def test_limit_stops_after_n(self, tmp_path, runner):
        root, db = self._indexed(tmp_path, runner, {
            '2015/a.jpg': b'aaa', 'incoming/old disk/a.jpg': b'aaa',
            '2015/b.jpg': b'bbb', 'incoming/old disk/b.jpg': b'bbb',
        })
        r = runner.invoke(local_cli,
                          ['dedup', *PRUNE, '--dbpath', db, '--root', root, '--apply', '--limit', '1'])
        assert r.exit_code == 0
        assert '1 confirmed' in r.output
        import os
        trashed = [os.path.exists(os.path.join(root, '.trash/incoming/old disk/a.jpg')),
                   os.path.exists(os.path.join(root, '.trash/incoming/old disk/b.jpg'))]
        assert sum(trashed) == 1  # stopped after exactly one


class TestNetworkMounts:

    @pytest.mark.parametrize('line, source', [
        ('/dev/sdb1 100 50 50 50% /srv/files', None),
        ('/dev/disk9s1 100 50 50 50% /Volumes/a:/b', None),
        ('//me@nas.local/Photos 100 50 50 50% /Volumes/My Photos', '//me@nas.local/Photos'),
        ('//10.0.0.1/Photos 100 50 50 50% /mnt/cifs', '//10.0.0.1/Photos'),
        ('nas:/export 100 50 50 50% /mnt/nfs', 'nas:/export'),
    ])
    def test_network_mount(self, line, source, monkeypatch):
        df = subprocess.CompletedProcess([], 0, f'Filesystem 1024-blocks Used Available Capacity Mounted on\n{line}\n')
        monkeypatch.setattr(local.subprocess, 'run', lambda *args, **kwargs: df)
        assert local.network_mount('/x') == source

    def test_real_df_accepts_a_local_path(self, tmp_path):
        assert local.network_mount(str(tmp_path)) is None

    def test_network_files_need_a_flag_and_index_must_be_local(self, tmp_path, runner, monkeypatch):
        root = _tree(tmp_path, {'photos/a.txt': b'1'})
        db, remote = str(tmp_path / 'i.db'), root + '/photos'
        monkeypatch.setattr(local, 'network_mount', lambda p: '//nas/x' if p.startswith(remote) else None)

        def index(*args):
            return runner.invoke(local_cli, ['index', *args]).exit_code
        assert index('--dbpath', db, remote) != 0
        assert index('--allow-network', '--dbpath', db, remote) == 0
        assert index('--allow-network', '--dbpath', remote + '/i.db', remote) != 0


class TestRemovableSurvivors:

    def _dedup(self, tmp_path, files, survivors, gone=()):
        root = Path(_tree(tmp_path, files)).resolve()
        conn = store.connect(str(tmp_path / 'k.db'), create=True)
        local.refresh(conn, str(root))
        for rel in gone:
            (root / rel).unlink()
        local.trash_dupes(conn, str(root), lambda rel: rel.startswith('in/'),
                          lambda rel: rel.startswith(survivors), apply=True)
        return [rel for rel in sorted(files) if (root / rel).exists()]

    def test_keeps_one_copy(self, tmp_path):
        files = {'in/a': b'x', 'in/sub/a': b'x', 'in/b': b'y'}
        assert self._dedup(tmp_path, files, 'in/') == ['in/a', 'in/b']

    def test_missing_copy_is_never_the_one_kept(self, tmp_path):
        files = {'in/a': b'x', 'in/sub/a': b'x'}
        assert self._dedup(tmp_path, files, 'in/', gone=['in/a']) == ['in/sub/a']

    def test_unlisted_copy_outside_does_not_count(self, tmp_path):
        files = {'in/a': b'x', 'other/a': b'x', '2015/b': b'y', 'in/b': b'y'}
        assert self._dedup(tmp_path, files, ('2015/', 'in/')) == ['2015/b', 'in/a', 'other/a']

    def test_root_may_be_a_symlink(self, tmp_path):
        root, link = _tree(tmp_path, {'in/a': b'x', '2015/a': b'x'}), tmp_path / 'link'
        link.symlink_to(root)
        conn = store.connect(str(tmp_path / 'l.db'), create=True)
        local.refresh(conn, str(link))
        trashed = local.trash_dupes(conn, str(link), lambda rel: rel.startswith('in/'),
                                    lambda rel: rel.startswith('2015/'))
        assert len(trashed) == 1

    def test_copy_outside_is_kept_over_a_removable_one(self, tmp_path):
        files = {'in/a': b'x', '2015/summer/a': b'x'}
        assert self._dedup(tmp_path, files, ('2015/', 'in/')) == ['2015/summer/a']


class TestSameFileUnderTwoNames:

    def _apply(self, tmp_path, runner, root, *args):
        db = str(tmp_path / 'i.db')
        assert runner.invoke(local_cli, ['index', '--dbpath', db, root]).exit_code == 0
        return runner.invoke(local_cli, ['dedup', '--dbpath', db, '--root', root, '--prune-prefix', 'in',
                                         '--apply', *args])

    def test_hardlink_is_not_a_second_copy(self, tmp_path, runner):
        root = _tree(tmp_path, {'in/a': b'x', 'keep/b': b'y'})
        os.link(root + '/in/a', root + '/keep/a')
        r = self._apply(tmp_path, runner, root)
        assert '0 confirmed' in r.output
        assert os.path.exists(root + '/in/a')

    def test_other_spelling_is_not_a_second_copy(self, tmp_path, runner):
        root = _tree(tmp_path, {'in/a': b'x', 'keep/b': b'y'})
        if not os.path.exists(root + '/IN/a'):
            pytest.skip('case-sensitive disk')
        os.symlink(root + '/IN/a', root + '/keep/a')
        self._apply(tmp_path, runner, root)
        assert os.path.exists(root + '/in/a')

    def test_copy_trashed_under_its_other_spelling_is_skipped(self, tmp_path):
        root = _tree(tmp_path, {'in/a': b'x', 'keep/a': b'x'})
        if not os.path.exists(root + '/IN/a'):
            pytest.skip('case-sensitive disk')
        os.symlink(root + '/IN/a', root + '/in/link')
        conn = store.connect(str(tmp_path / 'i.db'), create=True)
        local.refresh(conn, root)
        trashed = local.trash_dupes(conn, root, lambda rel: rel.lower().startswith('in/'),
                                    lambda rel: rel.startswith('keep/'), apply=True)
        assert len(trashed) == 1
        assert os.path.exists(root + '/keep/a')

    def test_trash_dir_given_with_dot_prefix_is_recognised(self, tmp_path, runner):
        root = _tree(tmp_path, {'in/a': b'x', '.trash/keep/a': b'x'})
        self._apply(tmp_path, runner, root, '--trash-dir', './.trash')
        assert os.path.exists(root + '/in/a')

    def test_symlinked_trash_is_recognised(self, tmp_path, runner):
        root = _tree(tmp_path, {'in/a': b'x', 'bin/keep/a': b'x'})
        os.symlink(root + '/bin', root + '/.trash')
        self._apply(tmp_path, runner, root)
        assert os.path.exists(root + '/in/a')


class TestRefreshKeepsRows:

    def _uris(self, conn):
        return [u for (u,) in conn.execute('SELECT uri FROM files ORDER BY uri')]

    def test_name_that_is_not_utf8_is_reported_and_the_rest_indexed(self, tmp_path, capsys):
        root = _tree(tmp_path, {'z': b'z'})
        try:
            Path(os.fsdecode(os.fsencode(root) + b'/a\xff')).write_bytes(b'a')
        except OSError:
            pytest.skip('disk refuses names that are not UTF-8')
        conn = store.connect(str(tmp_path / 'i.db'), create=True)
        local.refresh(conn, root)
        assert self._uris(conn) == [f'file://{root}/z']
        assert '1 unreadable' in capsys.readouterr().err

    def test_folder_differing_only_in_case_is_left_alone(self, tmp_path):
        root = _tree(tmp_path, {'photos/a': b'a'})
        conn = store.connect(str(tmp_path / 'i.db'), create=True)
        other = f'file://{root}/PHOTOS/b'
        store.FileMetaData(other, 'sha', f'{root}/PHOTOS/b').write(conn)
        local.refresh(conn, root + '/photos')
        assert other in self._uris(conn)

    @pytest.mark.parametrize('locked', ['.', 'sub', 'sub/deeper'])
    def test_unreadable_folder_is_not_gone(self, tmp_path, locked):
        root = _tree(tmp_path, {'a': b'a', 'sub/b': b'b', 'sub/deeper/c': b'c'})
        conn = store.connect(str(tmp_path / 'i.db'), create=True)
        local.refresh(conn, root)
        before = self._uris(conn)
        locked_path = os.path.normpath(os.path.join(root, locked))
        os.chmod(locked_path, 0)
        try:
            local.refresh(conn, root)
        finally:
            os.chmod(locked_path, 0o755)
        assert self._uris(conn) == before

    def test_file_that_cannot_be_checked_is_not_gone(self, tmp_path, monkeypatch):
        root = _tree(tmp_path, {'a': b'a', 'b': b'b'})
        conn = store.connect(str(tmp_path / 'i.db'), create=True)
        local.refresh(conn, root)
        before = self._uris(conn)
        real = os.stat

        def stat(path, *args, **kwargs):
            if str(path) == root + '/a':
                raise OSError(5, 'Input/output error', path)
            return real(path, *args, **kwargs)
        monkeypatch.setattr(local.os, 'stat', stat)
        local.refresh(conn, root)
        assert self._uris(conn) == before
