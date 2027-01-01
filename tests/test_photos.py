import json
import os
import random
import struct

import pillow_heif
import pytest
from click.testing import CliRunner
from PIL import EpsImagePlugin, ExifTags, Image, ImageDraw, PngImagePlugin

import local
import photos
import store
from store import cli as store_cli


def picture(seed=1, size=(800, 600)):
    r = random.Random(seed)
    return Image.frombytes('RGB', (16, 12), r.randbytes(16 * 12 * 3)).resize(size, Image.Resampling.BICUBIC)


def exif_bytes(orientation, resolution):
    def entry(tag, value):
        if isinstance(value, str):
            return struct.pack('<HHI4s', tag, 2, 4, value.encode()[:4])
        return struct.pack('<HHIHH', tag, 3, 1, value, 0)
    entries = entry(0x0112, orientation) + entry(0x011A, resolution)
    return b'Exif\0\0II*\0' + struct.pack('<IH', 8, 2) + entries + bytes(4)


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / 'photos'
    path.mkdir()
    return path


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / 'photos.db')


def index(folder, db):
    result = CliRunner().invoke(local.cli, ['index', '--dbpath', db, str(folder)])
    assert result.exit_code == 0, result.output
    return result


def similar(db, *args):
    result = CliRunner().invoke(local.cli, ['similar', '--dbpath', db, *args])
    assert result.exit_code == 0, result.output
    return [line.split('\t') for line in result.stdout.splitlines()]


def names(rows):
    return {tuple(os.path.basename(p) for p in row[5:7]) for row in rows}


def photo_rows(db):
    return {os.path.basename(path): tuple(row) for path, *row in store.connect(db).execute(
        'SELECT path, width, height, fingerprint FROM files JOIN photos USING (sha1)')}


UNREADABLE = (0, 0, None)


def before_heic(db):
    conn = store.connect(db)
    conn.execute('UPDATE photos SET width = NULL, height = NULL WHERE width = 0')
    conn.commit()


class TestSimilar:

    def test_reports_the_smaller_copy_first(self, folder, db):
        img = picture()
        img.save(folder / 'a.jpg')
        img.resize((240, 180)).save(folder / 'b.jpg', quality=60)
        picture(2).save(folder / 'other.jpg')
        index(folder, db)
        [(bits, match, size, relation, other_size, path, other)] = similar(db)
        assert int(bits) <= 11 and float(match) >= 0.95
        assert (size, relation, other_size) == ('240x180', '<', '800x600')
        assert (path, other) == (str(folder / 'b.jpg'), str(folder / 'a.jpg'))

    def test_json_has_the_same_pair(self, folder, db):
        img = picture()
        img.save(folder / 'a.jpg')
        img.save(folder / 'a.png')
        index(folder, db)
        result = CliRunner().invoke(local.cli, ['similar', '--dbpath', db, '--json'])
        pair = json.loads(result.stdout)
        assert pair['same_size'] and pair['turned'] == 0
        assert {pair['smaller']['path'], pair['larger']['path']} == {
            str(folder / 'a.jpg'), str(folder / 'a.png')}

    @pytest.mark.parametrize('degrees', [90, 180, 270])
    def test_finds_a_sideways_copy(self, folder, db, degrees):
        img = picture()
        img.save(folder / 'a.png')
        img.resize((400, 300)).rotate(degrees, expand=True).save(folder / 'turned.png')
        index(folder, db)
        assert names(similar(db)) == {('turned.png', 'a.png')}
        [line] = similar(db, '--json')
        assert json.loads(line[0])['turned'] == degrees

    @pytest.mark.parametrize('degrees', [90, 180, 270])
    @pytest.mark.parametrize('suffix', ['png', 'jpg'])
    def test_finds_a_sideways_copy_with_a_plain_sky(self, folder, db, degrees, suffix):
        img = picture()
        img.paste('white', (0, 0, 800, 200))
        img.save(folder / 'a.png')
        img.resize((400, 300)).rotate(degrees, expand=True).save(folder / f'turned.{suffix}')
        index(folder, db)
        assert names(similar(db)) == {(f'turned.{suffix}', 'a.png')}

    @pytest.mark.parametrize('degrees', [90, 180, 270])
    def test_checks_every_turn_when_the_fingerprints_tie(self, folder, db, degrees):
        img = Image.new('L', (800, 600), 10)
        draw = ImageDraw.Draw(img)
        draw.ellipse((340, 100, 460, 500), fill=230)
        draw.ellipse((370, 130, 430, 230), fill=60)
        img.save(folder / 'a.png')
        img.resize((400, 300)).rotate(degrees, expand=True).save(folder / 'turned.png')
        index(folder, db)
        [line] = similar(db, '--json')
        assert json.loads(line[0])['turned'] == degrees

    def test_second_check_rejects_a_candidate(self, folder, db):
        img = picture()
        img.save(folder / 'a.png')
        img.resize((400, 300)).save(folder / 'b.png')
        index(folder, db)
        picture(2).save(folder / 'b.png')
        assert similar(db) == []
        assert [row[1] for row in similar(db, '--min-match', '0')] == ['-']

    def test_network_photos_need_a_flag_and_index_must_be_local(self, folder, db, monkeypatch):
        img = picture()
        img.save(folder / 'a.png')
        img.resize((400, 300)).save(folder / 'b.png')
        index(folder, db)

        def run(*args):
            return CliRunner().invoke(local.cli, ['similar', '--dbpath', db, *args]).exit_code
        monkeypatch.setattr(local, 'network_mount', lambda p: '//nas/x' if p == str(folder) else None)
        assert run() == 1
        assert run('--allow-network') == 0
        assert run('--min-match', '0') == 0
        monkeypatch.setattr(local, 'network_mount', lambda p: '//nas/x')
        assert run('--allow-network') == 1

    def test_a_missing_photo_is_skipped(self, folder, db):
        img = picture()
        for name in ('a.png', 'b.jpg', 'c.jpg'):
            img.save(folder / name, quality=80 if name == 'b.jpg' else 90)
        index(folder, db)
        os.remove(folder / 'a.png')
        assert {frozenset(pair) for pair in names(similar(db))} == {frozenset({'b.jpg', 'c.jpg'})}

    def test_a_name_with_a_newline_is_only_in_json(self, folder, db):
        img = picture()
        img.save(folder / 'a.png')
        img.resize((400, 300)).save(folder / 'b\nother.png')
        index(folder, db)
        assert similar(db) == []
        [line] = similar(db, '--json')
        assert json.loads(line[0])['smaller']['path'] == str(folder / 'b\nother.png')

    def test_prefixes(self, folder, db):
        img = picture()
        for sub, size in (('old', 800), ('new', 400), ('.trash', 200)):
            (folder / sub).mkdir()
            img.resize((size, size * 3 // 4)).save(folder / sub / f'{size}.jpg')
        index(folder, db)
        assert len(similar(db)) == 3
        assert names(similar(db, '--exclude-prefix', f'{folder}/.trash/')) == {('400.jpg', '800.jpg')}
        assert names(similar(db, '--filter-prefix', f'{folder}/old/')) == {
            ('400.jpg', '800.jpg'), ('200.jpg', '800.jpg')}

    def test_an_exact_copy_is_shown_under_the_filtered_path(self, folder, db):
        img = picture()
        for sub in ('a', 'b'):
            (folder / sub).mkdir()
            img.save(folder / sub / 'same.jpg')
        img.resize((400, 300)).save(folder / 'a' / 'small.jpg')
        index(folder, db)
        [row] = similar(db, '--filter-prefix', f'{folder}/b/')
        assert row[5:7] == [f'{folder}/a/small.jpg', f'{folder}/b/same.jpg']

    def test_an_index_without_fingerprints_says_so(self, db):
        conn = store.connect(db, create=True)
        conn.execute('DROP TABLE photos')
        result = CliRunner().invoke(local.cli, ['similar', '--dbpath', db])
        assert result.exit_code == 1
        assert 'no fingerprints in this index' in result.output


class TestIndexFingerprints:

    def test_an_existing_index_gains_them_without_hashing(self, folder, db, monkeypatch):
        picture().save(folder / 'a.jpg')
        index(folder, db)
        conn = store.connect(db)
        conn.execute('DROP TABLE photos')
        conn.commit()
        monkeypatch.setattr(local, 'sha1', None)
        assert '0 hashed, 1 unchanged' in index(folder, db).stderr
        assert photo_rows(db)['a.jpg'][2]

    def test_a_script_can_refresh_an_older_index(self, folder, db):
        picture().save(folder / 'a.jpg')
        conn = store.connect(db, create=True)
        conn.execute('DROP TABLE photos')
        local.refresh(conn, str(folder))
        assert photo_rows(db)['a.jpg'][2]

    def test_each_content_is_decoded_once(self, folder, db, monkeypatch):
        picture().save(folder / 'a.jpg')
        picture().save(folder / 'video.jpg')
        (folder / 'copy.jpg').write_bytes((folder / 'a.jpg').read_bytes())
        (folder / 'video.jpg').write_bytes(b'\0\0\0\x14ftypqt  ')
        assert '2 fingerprinted' in index(folder, db).stderr
        os.rename(folder / 'a.jpg', folder / 'moved.jpg')
        monkeypatch.setattr(photos, 'fingerprint', None)
        assert '0 fingerprinted' in index(folder, db).stderr

    def test_a_changed_photo_gets_a_new_one(self, folder, db):
        picture().save(folder / 'a.jpg')
        index(folder, db)
        before = photo_rows(db)['a.jpg']
        picture(2, (400, 300)).save(folder / 'a.jpg')
        index(folder, db)
        after = photo_rows(db)['a.jpg']
        assert after[:2] == (400, 300)
        assert after[2] != before[2]

    @pytest.mark.parametrize('suffix', ['png', 'tif'])
    def test_exif_rotation_is_applied(self, folder, db, suffix):
        img = picture()
        img.save(folder / 'a.png')
        exif = Image.Exif()
        exif[ExifTags.Base.Orientation] = 6
        img.rotate(90, expand=True).save(folder / f'exif.{suffix}', exif=exif)
        index(folder, db)
        rows = photo_rows(db)
        assert rows[f'exif.{suffix}'] == rows['a.png']

    def test_a_nearly_blank_photo_has_a_size_but_no_fingerprint(self, folder, db):
        Image.effect_noise((300, 200), 3).save(folder / 'dark.png')
        index(folder, db)
        assert photo_rows(db)['dark.png'] == (300, 200, None)

    def test_damaged_photos_are_named_and_the_rest_indexed(self, folder, db):
        picture().save(folder / 'whole.jpg')
        data = (folder / 'whole.jpg').read_bytes()
        (folder / 'cut.jpg').write_bytes(data[:len(data) // 2])
        (folder / 'empty.jpg').write_bytes(b'')
        result = index(folder, db)
        for name in ('cut.jpg', 'empty.jpg'):
            assert f'SKIP {folder}/{name}: not a readable photo' in result.stderr
            assert photo_rows(db)[name] == UNREADABLE
        assert photo_rows(db)['whole.jpg'][2]

    def test_postscript_named_jpg_never_reaches_ghostscript(self, folder, db, monkeypatch):
        picture().save(folder / 'a.jpg', format='EPS')
        calls = []
        monkeypatch.setattr(EpsImagePlugin, 'Ghostscript', lambda *args, **kwargs: calls.append(args))
        assert 'not a readable photo' in index(folder, db).stderr
        assert calls == []

    def test_multi_picture_jpegs_are_read(self, folder, db):
        img = picture()
        img.save(folder / 'a.jpg', format='MPO', save_all=True, append_images=[img])
        index(folder, db)
        assert photo_rows(db)['a.jpg'][2]

    def test_a_huge_file_is_not_read(self, folder, db, monkeypatch):
        picture().save(folder / 'video.jpg')
        monkeypatch.setattr(photos, 'MAX_BYTES', 100)
        monkeypatch.setattr(photos.Path, 'read_bytes', None)
        assert 'file too large' in index(folder, db).stderr
        assert photo_rows(db)['video.jpg'] == UNREADABLE

    def test_a_huge_photo_does_not_stop_the_index(self, folder, db, monkeypatch):
        monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', 100)
        picture().save(folder / 'huge.jpg')
        assert 'not a readable photo' in index(folder, db).stderr

    def test_malformed_exif_in_a_png_text_block_does_not_hide_a_photo(self, folder, db):
        exif = exif_bytes(6, 'high')
        text = PngImagePlugin.PngInfo()
        text.add_text('Raw profile type exif', f'\nexif\n{len(exif):8}\n{exif.hex()}\n')
        picture().save(folder / 'a.png', pnginfo=text)
        index(folder, db)
        width, height, fingerprint = photo_rows(db)['a.png']
        assert (width, height) == (600, 800)
        assert fingerprint

    @pytest.mark.parametrize('name, options', [('a.jpg', {}), ('a.tif', {'compression': 'tiff_lzw'})])
    def test_a_read_error_is_tried_again_next_time(self, folder, db, name, options):
        picture().save(folder / name, **options)
        index(folder, db)
        conn = store.connect(db)
        conn.execute('DELETE FROM photos')
        conn.commit()
        os.chmod(folder / name, 0)
        try:
            assert '1 unreadable' in index(folder, db).stderr
        finally:
            os.chmod(folder / name, 0o644)
        assert photo_rows(db) == {}
        index(folder, db)
        assert photo_rows(db)[name][2]

    @pytest.mark.parametrize('suffix', ['png', 'tif'])
    def test_sixteen_bit_grey_matches_its_eight_bit_copy(self, folder, db, suffix):
        grey = picture().convert('L')
        grey.save(folder / 'a.png')
        grey.convert('I').point(lambda v: v * 257).convert('I;16').save(folder / f'deep.{suffix}')
        index(folder, db)
        assert [set(pair) for pair in names(similar(db))] == [{'a.png', f'deep.{suffix}'}]

    @pytest.mark.parametrize('suffix', ['png', 'jpg'])
    @pytest.mark.parametrize('orientation, resolution, size', [('six', 72, (800, 600)), (6, 'high', (600, 800))])
    def test_malformed_exif_does_not_hide_a_photo(self, folder, db, suffix, orientation, resolution, size):
        picture().save(folder / f'a.{suffix}', exif=exif_bytes(orientation, resolution))
        index(folder, db)
        width, height, fingerprint = photo_rows(db)[f'a.{suffix}']
        assert (width, height) == size
        assert fingerprint


class TestHeic:

    @pytest.mark.parametrize('thumbnails, decoded', [([320], (320, 240)), ([64], (800, 600)), ([], (800, 600))])
    def test_decodes_the_thumbnail_if_it_is_large_enough(self, folder, thumbnails, decoded):
        picture().save(folder / 'a.heic', thumbnails=thumbnails)
        grey, width, height = photos.shrink(folder / 'a.heic', 72)
        assert grey.size == decoded
        assert (width, height) == (800, 600)

    @pytest.mark.parametrize('thumbnails', [[320], []])
    def test_matches_a_smaller_jpeg(self, folder, db, thumbnails):
        img = picture()
        img.save(folder / 'a.HEIC', format='HEIF', thumbnails=thumbnails)
        img.resize((400, 300)).save(folder / 'b.jpg')
        index(folder, db)
        assert names(similar(db)) == {('b.jpg', 'a.HEIC')}

    @pytest.mark.parametrize('orientation', range(1, 9))
    @pytest.mark.parametrize('thumbnails', [[320], []])
    def test_rotation_is_applied_once(self, folder, db, orientation, thumbnails):
        img = picture()
        exif = Image.Exif()
        exif[ExifTags.Base.Orientation] = orientation
        img.save(folder / 'a.heic', exif=exif.tobytes(), thumbnails=thumbnails)
        img.save(folder / 'b.png', exif=exif)
        stored = pillow_heif.open_heif(folder / 'a.heic')
        still_tagged = Image.Exif()
        still_tagged.load(stored.info['exif'])
        assert still_tagged[ExifTags.Base.Orientation] == orientation
        index(folder, db)
        rows = photo_rows(db)
        size = (600, 800) if orientation > 4 else (800, 600)
        assert rows['a.heic'][:2] == rows['b.png'][:2] == stored.size == size
        [line] = similar(db, '--json')
        assert json.loads(line[0])['turned'] == 0

    def test_a_cut_file_is_reported_once(self, folder, db):
        img = picture(size=(1600, 1200))
        img.save(folder / 'whole.heic', tile_size=512)
        data = (folder / 'whole.heic').read_bytes()
        (folder / 'cut.heic').write_bytes(data[:len(data) * 9 // 10])
        (folder / 'empty.heic').write_bytes(b'')
        stderr = index(folder, db).stderr
        assert f'SKIP {folder}/cut.heic: not a readable photo: file is cut short' in stderr
        assert f'SKIP {folder}/empty.heic: not a readable photo' in stderr
        rows = photo_rows(db)
        assert rows['cut.heic'] == rows['empty.heic'] == UNREADABLE
        assert rows['whole.heic'][2]
        assert 'SKIP' not in index(folder, db).stderr

    def test_an_older_index_gains_them_without_reading_the_rest_again(self, folder, db, monkeypatch):
        for seed, (name, fmt) in enumerate((('a.jpg', 'JPEG'), ('b.heic', 'HEIF'), ('named.jpg', 'HEIF'))):
            picture(seed).save(folder / name, format=fmt)
        monkeypatch.setattr(photos, 'SUFFIXES', ('.jpg',))
        monkeypatch.setattr(photos, 'FORMATS', ('JPEG',))
        index(folder, db)
        assert photo_rows(db)['named.jpg'] == UNREADABLE
        before_heic(db)
        monkeypatch.undo()
        monkeypatch.setattr(local, 'sha1', None)
        assert '0 hashed, 3 unchanged, 0 gone, 0 unreadable, 2 fingerprinted' in index(folder, db).stderr
        assert all(row[2] for row in photo_rows(db).values())
        assert '0 fingerprinted' in index(folder, db).stderr

    def test_an_older_index_merged_in_later_gains_them_too(self, folder, db, tmp_path, monkeypatch):
        index(folder, db)
        picture().save(folder / 'named.jpg', format='HEIF')
        older = str(tmp_path / 'older.db')
        monkeypatch.setattr(photos, 'FORMATS', ('JPEG',))
        index(folder, older)
        before_heic(older)
        monkeypatch.undo()
        assert CliRunner().invoke(store_cli, ['merge', db, older]).exit_code == 0
        assert '1 fingerprinted' in index(folder, db).stderr
        assert photo_rows(db)['named.jpg'][2]


class TestCandidates:

    @pytest.mark.parametrize('limit', [0, 5, 11, 30])
    def test_finds_every_pair_a_full_comparison_finds(self, limit):
        r = random.Random(limit)
        prints = {}
        for i in range(60):
            base = r.getrandbits(photos.BITS)
            prints[f'{i}a'] = base
            for bit in r.sample(range(photos.BITS), r.randrange(40)):
                base ^= 1 << bit
            prints[f'{i}b'] = r.choice(photos.turns(base))
        expected = {(a, b) for a in prints for b in prints if a < b and min(
            (turned ^ prints[b]).bit_count() for turned in photos.turns(prints[a])) <= limit}
        assert expected or limit == 0
        assert {(a, b) for a, b, *_ in photos.candidates(prints, limit, set(prints))} == expected
        wanted = set(r.sample(sorted(prints), 30))
        found = [frozenset(pair[:2]) for pair in photos.candidates(prints, limit, wanted)]
        assert len(found) == len(set(found))
        assert set(found) == {frozenset(pair) for pair in expected if wanted & set(pair)}

    def test_four_quarter_turns_come_back_to_the_start(self):
        fingerprint = random.Random(1).getrandbits(photos.BITS)
        assert photos.quarter_turn(photos.turns(fingerprint)[-1]) == fingerprint


class TestStore:

    def _with_photo(self, seed, name, sha):
        path = seed(name, [(f'file:///{sha}.jpg', sha, f'/{sha}.jpg')])
        conn = store.connect(path)
        conn.execute('INSERT INTO photos VALUES (?, 4, 3, ?)', (sha, 'f' * 32))
        conn.commit()
        conn.close()
        return path

    def test_merge_copies_fingerprints(self, seed):
        target = self._with_photo(seed, 't.db', 'one')
        source = self._with_photo(seed, 's.db', 'two')
        assert CliRunner().invoke(store_cli, ['merge', target, source]).exit_code == 0
        assert set(photo_rows(target)) == {'one.jpg', 'two.jpg'}

    def test_merge_takes_a_source_from_before_fingerprints(self, seed):
        target = self._with_photo(seed, 't.db', 'one')
        source = self._with_photo(seed, 's.db', 'two')
        conn = store.connect(source)
        conn.execute('DROP TABLE photos')
        conn.commit()
        conn.close()
        result = CliRunner().invoke(store_cli, ['merge', target, source])
        assert result.exit_code == 0, result.output
        assert set(photo_rows(target)) == {'one.jpg'}

    def test_truncate_drops_fingerprints(self, seed):
        path = self._with_photo(seed, 't.db', 'one')
        CliRunner().invoke(store_cli, ['truncate', path])
        assert store.connect(path).execute('SELECT COUNT(*) FROM photos').fetchone() == (0,)
