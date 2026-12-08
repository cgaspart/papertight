"""Apple Pages (.pages, Pages 5 and later): a zip of IWA files, which are snappy-compressed protobuf messages.
No schema needed: text lives in TSWP.StorageArchive (type 2001, field 3) for the body, text boxes and rich table
cells, and in TST.TableDataList (type 6005, entries field 3, string field 3) for plain table cells.
ponytail: text only, cells in storage order rather than grid order, pictures in the document are not read."""
import zipfile
from pathlib import Path

from classeur.readers import Element, ReadResult

_MAX_MEMBER = 100 * 1024 * 1024  # a zip member that inflates past this is not a real Pages file
_MAX_TOTAL = 200 * 1024 * 1024   # total inflated bytes across all IWA members in one Pages archive
_MAX_PARTS = 2048                # cap archive member count against many-entry zip bombs
_ALLOWED_ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_DROP = {ord("￼"): None, ord(" "): "\n", ord(" "): "\n"}  # attachment marks, line breaks


def _varint(b: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        if shift >= 70:
            raise ValueError("varint exceeds 10 bytes")
        c = b[i]
        i += 1
        n |= (c & 0x7F) << shift
        shift += 7
        if c < 0x80:
            return n, i


def _unsnappy(b: bytes, *, max_size: int = _MAX_MEMBER) -> bytes:
    size, i = _varint(b, 0)
    if size > max_size:
        raise ValueError("snappy block declared size exceeds limit")
    out = bytearray()
    while i < len(b):
        tag = b[i]
        i += 1
        if tag & 3 == 0:  # literal
            n = tag >> 2
            if n >= 60:
                extra = n - 59
                n = int.from_bytes(b[i:i + extra], "little")
                i += extra
            length = n + 1
            if len(out) + length > size:
                raise ValueError("snappy block longer than declared")
            out += b[i:i + length]
            i += length
        else:  # copy from earlier output
            if tag & 3 == 1:
                n, off = 4 + ((tag >> 2) & 7), ((tag >> 5) << 8) | b[i]
                i += 1
            else:
                width = 2 if tag & 3 == 2 else 4
                n, off = (tag >> 2) + 1, int.from_bytes(b[i:i + width], "little")
                i += width
            if not 0 < off <= len(out):
                raise ValueError("bad snappy offset")
            if len(out) + n > size:
                raise ValueError("snappy block longer than declared")
            if off >= n:
                start = len(out) - off
                out.extend(out[start:start + n])
            else:
                pattern = bytes(out[-off:])
                reps, rem = divmod(n, off)
                if reps:
                    out.extend(pattern * reps)
                if rem:
                    out.extend(pattern[:rem])
    return bytes(out)


def _iwa(b: bytes, *, max_size: int = _MAX_MEMBER) -> bytes:
    """IWA framing: chunks of [0x00, 3-byte little-endian length, snappy block without CRC]."""
    out, i = bytearray(), 0
    while i < len(b):
        n = int.from_bytes(b[i + 1:i + 4], "little")
        remaining = max_size - len(out)
        if remaining < 0:
            raise ValueError("IWA stream exceeds size limit")
        out += _unsnappy(b[i + 4:i + 4 + n], max_size=remaining)
        i += 4 + n
    return bytes(out)


def _fields(b: bytes):
    i = 0
    while i < len(b):
        key, i = _varint(b, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(b, i)
        elif wire == 1:
            value, i = b[i:i + 8], i + 8
        elif wire == 5:
            value, i = b[i:i + 4], i + 4
        elif wire == 2:
            n, i = _varint(b, i)
            value, i = b[i:i + n], i + n
        else:
            raise ValueError(f"protobuf wire type {wire}")
        yield number, wire, value


def _objects(b: bytes):
    """(type, payload) for each message: a varint length, an ArchiveInfo naming message types and lengths, payloads."""
    i = 0
    while i < len(b):
        n, i = _varint(b, i)
        infos = [dict((f, v) for f, _, v in _fields(m)) for f, _, m in _fields(b[i:i + n]) if f == 2]
        i += n
        for info in infos:
            length = info.get(3, 0)
            yield info.get(1), b[i:i + length]
            i += length


def _raw(payload: bytes, number: int) -> list[bytes]:
    return [v for f, w, v in _fields(payload) if f == number and w == 2]


def _strings(payload: bytes, number: int) -> list[str]:
    return [v.decode("utf-8", "replace") for v in _raw(payload, number)]


def _texts(data: bytes) -> list[str]:
    out = []
    for kind, payload in _objects(data):
        if kind == 2001:
            out += _strings(payload, 3)
        elif kind == 6005:
            out += [s for entry in _raw(payload, 3) for s in _strings(entry, 3)]
    return out


def read_pages(path: Path) -> ReadResult:
    elements = []
    with zipfile.ZipFile(path) as z:
        all_infos = z.infolist()
        if len(all_infos) > _MAX_PARTS:
            raise ValueError("Pages archive has too many entries")
        names = list(dict.fromkeys(
            info.filename for info in all_infos
            if info.filename == "Index/Document.iwa" or info.filename.startswith("Index/Tables/DataList")
        ))
        if "Index/Document.iwa" not in names:
            raise ValueError("not a Pages 5+ file (no Index/Document.iwa)")
        zip_bytes = 0
        total_bytes = 0
        for name in names:
            info = z.getinfo(name)
            if info.compress_type not in _ALLOWED_ZIP_METHODS:
                raise ValueError(f"{name} uses unsupported compression")
            if info.file_size > _MAX_MEMBER:
                raise ValueError(f"{name} is too large")
            remaining_zip = _MAX_TOTAL - zip_bytes
            if remaining_zip <= 0:
                raise ValueError("Pages archive exceeds total size limit")
            limit = min(_MAX_MEMBER, remaining_zip)
            with z.open(info) as fh:
                raw = fh.read(limit + 1)
            if len(raw) > limit:
                raise ValueError(f"{name} is too large")
            zip_bytes += len(raw)
            remaining_total = _MAX_TOTAL - total_bytes
            if remaining_total <= 0:
                raise ValueError("Pages archive exceeds total size limit")
            unpacked = _iwa(raw, max_size=min(_MAX_MEMBER, remaining_total))
            total_bytes += len(unpacked)
            body = name == "Index/Document.iwa"
            for n, text in enumerate(_texts(unpacked), 1):
                lines = text.translate(_DROP).split("\n") if body else [text.translate(_DROP)]
                elements += [Element("paragraph" if body else "cell", line.strip(), locator={"part": name, "storage": n})
                             for line in lines if line.strip()]
    return ReadResult(method="pages", elements=elements)
