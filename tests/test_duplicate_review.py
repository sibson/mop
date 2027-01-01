import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

import local
import store

SCRIPT = Path(__file__).parent.parent / 'duplicate-review.py'


@pytest.mark.parametrize('name', ['IMG #1.jpg', '50%20off.jpg', 'what?.jpg', 'a.heic'])
def test_both_copies_are_shown(tmp_path, name):
    for folder in ('archive', 'incoming'):
        (tmp_path / folder).mkdir()
    photo = tmp_path / 'archive' / name
    Image.new('RGB', (64, 64)).save(photo)
    (tmp_path / 'incoming/copy').with_suffix(photo.suffix).write_bytes(photo.read_bytes())
    local.refresh(store.connect(str(tmp_path / 'i.db'), create=True), str(tmp_path / 'archive'))

    subprocess.run([sys.executable, SCRIPT, tmp_path / 'i.db', tmp_path / 'incoming', '--out', tmp_path / 'out.html'],
                   check=True)
    page = (tmp_path / 'out.html').read_text()
    assert page.count('data:image/jpeg') == 2
    assert f'{photo}<' in page
