import functools, io, statistics
from collections import defaultdict
from pathlib import Path

import pillow_heif
from PIL import ExifTags, Image, ImageOps, ImageStat, UnidentifiedImageError


pillow_heif.register_heif_opener()

SUFFIXES = ('.jpg', '.jpeg', '.png', '.gif', '.tif', '.tiff', '.bmp', '.heic', '.heif')
FORMATS = ('JPEG', 'PNG', 'GIF', 'TIFF', 'BMP', 'WEBP', 'HEIF')
FORMATS_VERSION = 1
EXIF_BLOCKS = ('exif', 'Raw profile type exif')
MAX_BYTES = 2 ** 29
BITS = 128
MIN_CONTRAST = 4
SAME_GREY = 1


def cut_short(data):
    start = 0
    while start + 8 <= len(data):
        size, kind = int.from_bytes(data[start:start + 4]), data[start + 4:start + 8]
        if size == 1:
            size = int.from_bytes(data[start + 8:start + 16])
        if kind == b'mdat' and start + size > len(data):
            return True
        if size < 8:
            return False
        start += size
    return False


def shrink(path, side):
    if Path(path).stat().st_size > MAX_BYTES:
        raise ValueError('not a readable photo: file too large')
    data = Path(path).read_bytes()
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as img:
            if img.format == 'HEIF' and cut_short(data):
                raise ValueError('file is cut short')
            width, height = img.size
            if img.format != 'TIFF' and img.getexif().get(ExifTags.Base.Orientation) in (5, 6, 7, 8):
                width, height = height, width
            img.draft('L', (side, side))
            for block in EXIF_BLOCKS:
                img.info.pop(block, None)
            upright = ImageOps.exif_transpose(img)
            if upright.mode.startswith('I'):
                upright = upright.convert('I').point(lambda grey: grey / 256)
            return upright.convert('L'), width, height
    except UnidentifiedImageError as e:
        raise ValueError('not a readable photo: unknown format') from e
    except Exception as e:
        raise ValueError(f'not a readable photo: {e}') from e


def brighter(a, b, a_nearer_centre):
    return a_nearer_centre if abs(a - b) <= SAME_GREY else a > b


def fingerprint(path):
    grey, width, height = shrink(path, 72)
    if ImageStat.Stat(grey).stddev[0] < MIN_CONTRAST:
        return width, height, None
    across = grey.resize((9, 8), Image.Resampling.BOX).tobytes()
    down = grey.resize((8, 9), Image.Resampling.BOX).tobytes()
    bits = [brighter(across[r * 9 + c], across[r * 9 + c + 1], c >= 4) for r in range(8) for c in range(8)]
    bits += [brighter(down[i], down[i + 8], i >= 32) for i in range(64)]
    return width, height, f'{int("".join("1" if bit else "0" for bit in bits), 2):032x}'


def quarter_turn(print_):
    bits = f'{print_:0{BITS}b}'
    across, down = bits[:64], bits[64:]
    flipped = down.translate(str.maketrans('01', '10'))
    turned = [half[(7 - c) * 8 + r] for half in (flipped, across) for r in range(8) for c in range(8)]
    return int(''.join(turned), 2)


def turns(print_):
    result = [print_]
    for _ in range(3):
        result.append(quarter_turn(result[-1]))
    return result


def bands(print_, count):
    bits = f'{print_:0{BITS}b}'
    return [(i, bits[i::count]) for i in range(count)]


def candidates(prints, limit, wanted):
    buckets = defaultdict(list)
    for key, print_ in prints.items():
        for band in bands(print_, limit + 1):
            buckets[band].append((key, print_))
    for key, print_ in prints.items():
        if key not in wanted:
            continue
        close = defaultdict(set)
        for turn, turned in enumerate(turns(print_)):
            for band in bands(turned, limit + 1):
                for other, other_print in buckets.get(band, ()):
                    if other in wanted and other <= key:
                        continue
                    if (bits := (turned ^ other_print).bit_count()) <= limit:
                        close[other].add((bits, turn))
        for other, found in close.items():
            yield key, other, sorted(found)


@functools.lru_cache(maxsize=4096)
def small_copy(path):
    return shrink(path, 128)[0].resize((128, 128), Image.Resampling.BOX)


def match(path, other, turn):
    return statistics.correlation(small_copy(path).rotate(-90 * turn).tobytes(), small_copy(other).tobytes())
