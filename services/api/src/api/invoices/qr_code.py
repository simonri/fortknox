"""The QR encoder Accounted's invoice PDF used: a port of node-qrcode 1.5.4's `QRCode.create` (lib/core/qrcode.js and
the core modules it calls) for one byte-mode segment, so the bank-app code's module path is the one Accounted drew,
module for module (version choice, codeword interleaving, Reed-Solomon over GF(256)/0x11D, the mask penalty rules N1-N4
with node-qrcode's own counting, and the format and version information).

Python QR libraries choose differently from node-qrcode for the same payload (segno's matrices differed on 386 of 400
seeded payloads), and the vector path is compared byte for byte, so the encoder is ported rather than replaced.
"""

from dataclasses import dataclass

_EC_LEVEL_BITS = {"L": 1, "M": 0, "Q": 3, "H": 2}
_EC_LEVEL_INDEX = {"L": 0, "M": 1, "Q": 2, "H": 3}

# utils.js CODEWORDS_COUNT and error-correction-code.js EC_BLOCKS_TABLE / EC_CODEWORDS_TABLE (version 1..40, L M Q H).
_CODEWORDS_COUNT = (
  0, 26, 44, 70, 100, 134, 172, 196, 242, 292, 346, 404, 466, 532, 581, 655, 733, 815, 901, 991, 1085,
  1156, 1258, 1364, 1474, 1588, 1706, 1828, 1921, 2051, 2185, 2323, 2465, 2611, 2761, 2876, 3034, 3196, 3362, 3532, 3706,
)  # fmt: skip
_EC_BLOCKS = (
  1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 1, 2, 2, 4, 1, 2, 4, 4, 2, 4, 4, 4, 2, 4, 6, 5, 2, 4, 6, 6, 2, 5, 8, 8,
  4, 5, 8, 8, 4, 5, 8, 11, 4, 8, 10, 11, 4, 9, 12, 16, 4, 9, 16, 16, 6, 10, 12, 18, 6, 10, 17, 16, 6, 11, 16, 19,
  6, 13, 18, 21, 7, 14, 21, 25, 8, 16, 20, 25, 8, 17, 23, 25, 9, 17, 23, 34, 9, 18, 25, 30, 10, 20, 27, 32,
  12, 21, 29, 35, 12, 23, 34, 37, 12, 25, 34, 40, 13, 26, 35, 42, 14, 28, 38, 45, 15, 29, 40, 48, 16, 31, 43, 51,
  17, 33, 45, 54, 18, 35, 48, 57, 19, 37, 51, 60, 19, 38, 53, 63, 20, 40, 56, 66, 21, 43, 59, 70, 22, 45, 62, 74,
  24, 47, 65, 77, 25, 49, 68, 81,
)  # fmt: skip
_EC_CODEWORDS = (
  7, 10, 13, 17, 10, 16, 22, 28, 15, 26, 36, 44, 20, 36, 52, 64, 26, 48, 72, 88, 36, 64, 96, 112,
  40, 72, 108, 130, 48, 88, 132, 156, 60, 110, 160, 192, 72, 130, 192, 224, 80, 150, 224, 264, 96, 176, 260, 308,
  104, 198, 288, 352, 120, 216, 320, 384, 132, 240, 360, 432, 144, 280, 408, 480, 168, 308, 448, 532,
  180, 338, 504, 588, 196, 364, 546, 650, 224, 416, 600, 700, 224, 442, 644, 750, 252, 476, 690, 816,
  270, 504, 750, 900, 300, 560, 810, 960, 312, 588, 870, 1050, 336, 644, 952, 1110, 360, 700, 1020, 1200,
  390, 728, 1050, 1260, 420, 784, 1140, 1350, 450, 812, 1200, 1440, 480, 868, 1290, 1530, 510, 924, 1350, 1620,
  540, 980, 1440, 1710, 570, 1036, 1530, 1800, 570, 1064, 1590, 1890, 600, 1120, 1680, 1980, 630, 1204, 1770, 2100,
  660, 1260, 1860, 2220, 720, 1316, 1950, 2310, 750, 1372, 2040, 2430,
)  # fmt: skip

_BYTE_MODE_BIT = 1 << 2
_G15 = (1 << 10) | (1 << 8) | (1 << 5) | (1 << 4) | (1 << 2) | (1 << 1) | (1 << 0)
_G15_MASK = (1 << 14) | (1 << 12) | (1 << 10) | (1 << 4) | (1 << 1)
_G18 = (1 << 12) | (1 << 11) | (1 << 10) | (1 << 9) | (1 << 8) | (1 << 5) | (1 << 2) | (1 << 0)

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
  _EXP[_i] = _x
  _LOG[_x] = _i
  _x <<= 1
  if _x & 0x100:
    _x ^= 0x11D
for _i in range(255, 512):
  _EXP[_i] = _EXP[_i - 255]


class QrDataTooLongError(ValueError):
  """node-qrcode's 'The amount of data is too big to be stored in a QR Code'."""


@dataclass(frozen=True)
class QrModules:
  size: int
  # Row-major, one int (0 light / 1 dark) per module, as BitMatrix.data.
  data: tuple[int, ...]


def _bch_digit(value: int) -> int:
  digit = 0
  while value != 0:
    digit += 1
    value >>= 1
  return digit


def _symbol_size(version: int) -> int:
  return version * 4 + 17


def _char_count_bits(version: int) -> int:
  return 8 if version < 10 else 16


def _ec_total(version: int, level: str) -> int:
  return _EC_CODEWORDS[(version - 1) * 4 + _EC_LEVEL_INDEX[level]]


def _ec_blocks(version: int, level: str) -> int:
  return _EC_BLOCKS[(version - 1) * 4 + _EC_LEVEL_INDEX[level]]


def _byte_capacity(version: int, level: str) -> int:
  data_bits = (_CODEWORDS_COUNT[version] - _ec_total(version, level)) * 8
  return (data_bits - (_char_count_bits(version) + 4)) // 8


def _gf_mul(x: int, y: int) -> int:
  if x == 0 or y == 0:
    return 0
  return _EXP[_LOG[x] + _LOG[y]]


def _poly_mul(p1: list[int], p2: list[int]) -> list[int]:
  coeff = [0] * (len(p1) + len(p2) - 1)
  for i, a in enumerate(p1):
    for j, b in enumerate(p2):
      coeff[i + j] ^= _gf_mul(a, b)
  return coeff


def _poly_mod(dividend: list[int], divisor: list[int]) -> list[int]:
  result = list(dividend)
  while len(result) - len(divisor) >= 0:
    coeff = result[0]
    for i, d in enumerate(divisor):
      result[i] ^= _gf_mul(d, coeff)
    offset = 0
    while offset < len(result) and result[offset] == 0:
      offset += 1
    result = result[offset:]
  return result


def _rs_encode(data: list[int], degree: int) -> list[int]:
  gen = [1]
  for i in range(degree):
    gen = _poly_mul(gen, [1, _EXP[i]])
  remainder = _poly_mod(data + [0] * degree, gen)
  start = degree - len(remainder)
  return [0] * start + remainder if start > 0 else remainder


class _Matrix:
  def __init__(self, size: int) -> None:
    self.size = size
    self.data = [0] * (size * size)
    self.reserved = [False] * (size * size)

  def set(self, row: int, col: int, value: int | bool, reserved: bool = False) -> None:
    index = row * self.size + col
    self.data[index] = int(value)
    if reserved:
      self.reserved[index] = True

  def get(self, row: int, col: int) -> int:
    return self.data[row * self.size + col]


def _finder_patterns(m: _Matrix) -> None:
  size = m.size
  for row, col in ((0, 0), (size - 7, 0), (0, size - 7)):
    for r in range(-1, 8):
      if row + r <= -1 or size <= row + r:
        continue
      for c in range(-1, 8):
        if col + c <= -1 or size <= col + c:
          continue
        dark = (0 <= r <= 6 and c in (0, 6)) or (0 <= c <= 6 and r in (0, 6)) or (2 <= r <= 4 and 2 <= c <= 4)
        m.set(row + r, col + c, dark, True)


def _timing_patterns(m: _Matrix) -> None:
  for r in range(8, m.size - 8):
    value = r % 2 == 0
    m.set(r, 6, value, True)
    m.set(6, r, value, True)


def _alignment_coords(version: int) -> list[int]:
  if version == 1:
    return []
  pos_count = version // 7 + 2
  size = _symbol_size(version)
  intervals = 26 if size == 145 else -(-(size - 13) // (2 * pos_count - 2)) * 2
  positions = [size - 7]
  for i in range(1, pos_count - 1):
    positions.append(positions[i - 1] - intervals)
  positions.append(6)
  return positions[::-1]


def _alignment_patterns(m: _Matrix, version: int) -> None:
  pos = _alignment_coords(version)
  n = len(pos)
  for i in range(n):
    for j in range(n):
      if (i == 0 and j == 0) or (i == 0 and j == n - 1) or (i == n - 1 and j == 0):
        continue
      row, col = pos[i], pos[j]
      for r in range(-2, 3):
        for c in range(-2, 3):
          m.set(row + r, col + c, r in (-2, 2) or c in (-2, 2) or (r == 0 and c == 0), True)


def _version_info(m: _Matrix, version: int) -> None:
  d = version << 12
  while _bch_digit(d) - _bch_digit(_G18) >= 0:
    d ^= _G18 << (_bch_digit(d) - _bch_digit(_G18))
  bits = (version << 12) | d
  for i in range(18):
    row = i // 3
    col = i % 3 + m.size - 8 - 3
    mod = ((bits >> i) & 1) == 1
    m.set(row, col, mod, True)
    m.set(col, row, mod, True)


def _format_info(m: _Matrix, level: str, mask: int) -> None:
  data = (_EC_LEVEL_BITS[level] << 3) | mask
  d = data << 10
  while _bch_digit(d) - _bch_digit(_G15) >= 0:
    d ^= _G15 << (_bch_digit(d) - _bch_digit(_G15))
  bits = ((data << 10) | d) ^ _G15_MASK
  size = m.size
  for i in range(15):
    mod = ((bits >> i) & 1) == 1
    if i < 6:
      m.set(i, 8, mod, True)
    elif i < 8:
      m.set(i + 1, 8, mod, True)
    else:
      m.set(size - 15 + i, 8, mod, True)
    if i < 8:
      m.set(8, size - i - 1, mod, True)
    elif i < 9:
      m.set(8, 15 - i - 1 + 1, mod, True)
    else:
      m.set(8, 15 - i - 1, mod, True)
  m.set(size - 8, 8, 1, True)


def _place_data(m: _Matrix, data: list[int]) -> None:
  size = m.size
  inc = -1
  row = size - 1
  bit_index = 7
  byte_index = 0
  col = size - 1
  while col > 0:
    if col == 6:
      col -= 1
    while True:
      for c in range(2):
        if not m.reserved[row * size + col - c]:
          dark = byte_index < len(data) and ((data[byte_index] >> bit_index) & 1) == 1
          m.set(row, col - c, dark)
          bit_index -= 1
          if bit_index == -1:
            byte_index += 1
            bit_index = 7
      row += inc
      if row < 0 or size <= row:
        row -= inc
        inc = -inc
        break
    col -= 2


def _codewords(payload: bytes, version: int, level: str) -> list[int]:
  bits: list[int] = []

  def put(num: int, length: int) -> None:
    bits.extend((num >> (length - i - 1)) & 1 for i in range(length))

  put(_BYTE_MODE_BIT, 4)
  put(len(payload), _char_count_bits(version))
  for byte in payload:
    put(byte, 8)
  total = _CODEWORDS_COUNT[version]
  ec_total = _ec_total(version, level)
  data_bits = (total - ec_total) * 8
  if len(bits) + 4 <= data_bits:
    put(0, 4)
  while len(bits) % 8 != 0:
    bits.append(0)
  for i in range((data_bits - len(bits)) // 8):
    put(0x11 if i % 2 else 0xEC, 8)
  buffer = [int("".join(map(str, bits[i : i + 8])), 2) for i in range(0, len(bits), 8)]

  blocks = _ec_blocks(version, level)
  data_total = total - ec_total
  group2 = total % blocks
  group1 = blocks - group2
  ec_count = total // blocks - data_total // blocks
  dc_data: list[list[int]] = []
  ec_data: list[list[int]] = []
  offset = 0
  for b in range(blocks):
    size = data_total // blocks if b < group1 else data_total // blocks + 1
    block = buffer[offset : offset + size]
    dc_data.append(block)
    ec_data.append(_rs_encode(block, ec_count))
    offset += size
  out: list[int] = []
  for i in range(max(len(b) for b in dc_data)):
    out.extend(block[i] for block in dc_data if i < len(block))
  for i in range(ec_count):
    out.extend(block[i] for block in ec_data)
  return out


def _mask_at(pattern: int, i: int, j: int) -> bool:
  if pattern == 0:
    return (i + j) % 2 == 0
  if pattern == 1:
    return i % 2 == 0
  if pattern == 2:
    return j % 3 == 0
  if pattern == 3:
    return (i + j) % 3 == 0
  if pattern == 4:
    return (i // 2 + j // 3) % 2 == 0
  if pattern == 5:
    return (i * j) % 2 + (i * j) % 3 == 0
  if pattern == 6:
    return ((i * j) % 2 + (i * j) % 3) % 2 == 0
  return ((i * j) % 3 + (i + j) % 2) % 2 == 0


def _apply_mask(pattern: int, m: _Matrix) -> None:
  size = m.size
  for col in range(size):
    for row in range(size):
      index = row * size + col
      if not m.reserved[index]:
        m.data[index] ^= int(_mask_at(pattern, row, col))


def _penalty(m: _Matrix) -> int:
  size = m.size
  get = m.get
  points = 0
  for row in range(size):
    same_col = same_row = 0
    last_col: int | None = None
    last_row: int | None = None
    for col in range(size):
      module = get(row, col)
      if module == last_col:
        same_col += 1
      else:
        if same_col >= 5:
          points += 3 + (same_col - 5)
        last_col = module
        same_col = 1
      module = get(col, row)
      if module == last_row:
        same_row += 1
      else:
        if same_row >= 5:
          points += 3 + (same_row - 5)
        last_row = module
        same_row = 1
    if same_col >= 5:
      points += 3 + (same_col - 5)
    if same_row >= 5:
      points += 3 + (same_row - 5)
  n2 = 0
  for row in range(size - 1):
    for col in range(size - 1):
      last = get(row, col) + get(row, col + 1) + get(row + 1, col) + get(row + 1, col + 1)
      if last in (4, 0):
        n2 += 1
  points += n2 * 3
  n3 = 0
  for row in range(size):
    bits_col = bits_row = 0
    for col in range(size):
      bits_col = ((bits_col << 1) & 0x7FF) | get(row, col)
      if col >= 10 and bits_col in (0x5D0, 0x05D):
        n3 += 1
      bits_row = ((bits_row << 1) & 0x7FF) | get(col, row)
      if col >= 10 and bits_row in (0x5D0, 0x05D):
        n3 += 1
  points += n3 * 40
  dark = sum(m.data)
  # Math.abs(Math.ceil((dark * 100 / count) / 5) - 10) in doubles.
  ratio = (dark * 100 / len(m.data)) / 5
  ceil = int(ratio) if ratio == int(ratio) else int(ratio) + 1
  points += abs(ceil - 10) * 10
  return points


def create_byte_qr(payload: bytes, level: str = "M") -> QrModules:
  """`QRCode.create([{ mode: 'byte', data: payload }], { errorCorrectionLevel: level }).modules`."""
  version = next((v for v in range(1, 41) if len(payload) <= _byte_capacity(v, level)), None)
  if version is None:
    raise QrDataTooLongError("The amount of data is too big to be stored in a QR Code")
  data = _codewords(payload, version, level)
  m = _Matrix(_symbol_size(version))
  _finder_patterns(m)
  _timing_patterns(m)
  _alignment_patterns(m, version)
  _format_info(m, level, 0)
  if version >= 7:
    _version_info(m, version)
  _place_data(m, data)
  best, lowest = 0, None
  for p in range(8):
    _format_info(m, level, p)
    _apply_mask(p, m)
    score = _penalty(m)
    _apply_mask(p, m)
    if lowest is None or score < lowest:
      lowest, best = score, p
  _apply_mask(best, m)
  _format_info(m, level, best)
  return QrModules(size=m.size, data=tuple(m.data))
