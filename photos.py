import statistics
from collections import defaultdict

from PIL import ExifTags, Image, ImageOps, ImageStat


SUFFIXES = ('.jpg', '.jpeg', '.png', '.gif', '.tif', '.tiff', '.bmp')
FORMATS = ('JPEG', 'PNG', 'GIF', 'TIFF', 'BMP', 'WEBP')
BITS = 128
MIN_CONTRAST = 4


def shrink(path, side):
    with Image.open(path, formats=FORMATS) as img:
        width, height = img.size
        if img.getexif().get(ExifTags.Base.Orientation, 1) >= 5:
            width, height = height, width
        img.draft('L', (side, side))
        return ImageOps.exif_transpose(img).convert('L'), width, height


def brighter(pairs):
    return ''.join('1' if a > b else '0' for a, b in pairs)


def fingerprint(path):
    grey, width, height = shrink(path, 72)
    if ImageStat.Stat(grey).stddev[0] < MIN_CONTRAST:
        return width, height, None
    across = grey.resize((9, 8), Image.Resampling.BOX).tobytes()
    down = grey.resize((8, 9), Image.Resampling.BOX).tobytes()
    bits = brighter((across[r * 9 + c], across[r * 9 + c + 1]) for r in range(8) for c in range(8))
    bits += brighter((down[r * 8 + c], down[r * 8 + c + 8]) for r in range(8) for c in range(8))
    return width, height, f'{int(bits, 2):032x}'


def quarter_turn(print_):
    bits = f'{print_:0{BITS}b}'
    across, down = bits[:64], bits[64:]
    flipped = down.translate(str.maketrans('01', '10'))
    turned = [flipped[(7 - c) * 8 + r] for r in range(8) for c in range(8)]
    turned += [across[(7 - c) * 8 + r] for r in range(8) for c in range(8)]
    return int(''.join(turned), 2)


def turns(print_):
    result = [print_]
    for _ in range(3):
        result.append(quarter_turn(result[-1]))
    return result


def bands(print_, count):
    bits = f'{print_:0{BITS}b}'
    return [(i, bits[i::count]) for i in range(count)]


def candidates(prints, limit):
    buckets = defaultdict(list)
    for key, print_ in prints.items():
        for band in bands(print_, limit + 1):
            buckets[band].append((key, print_))
    for key, print_ in prints.items():
        close = {}
        for turn, turned in enumerate(turns(print_)):
            for band in bands(turned, limit + 1):
                for other, other_print in buckets.get(band, ()):
                    if other > key and (bits := (turned ^ other_print).bit_count()) <= limit:
                        close[other] = min(close.get(other, (bits, turn)), (bits, turn))
        for other, (bits, turn) in close.items():
            yield key, other, bits, turn


def match(path, other, turn):
    a = shrink(path, 128)[0].rotate(-90 * turn, expand=True)
    b = shrink(other, 128)[0]
    a, b = (i.resize((128, 128), Image.Resampling.BOX).tobytes() for i in (a, b))
    return statistics.correlation(a, b)
