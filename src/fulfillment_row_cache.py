"""Optional verified projections. Nothing here represents a user decision or an order.

Only Windows, same OS user and same physical database. Source bytes and business
authority are verified by the caller on *every* use. All files are dispensable.
No executable or user-controlled object deserialization. A corrupt/missing entry,
an unsupported column type, or a cache quota limit selects the normal reader.
"""
import ctypes
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import zlib

from io_stages import trace
import snapshot_json as codec


# A template, adapter, mapping, identity, unit rule, or projection schema change
# requires its own version. Filename changes never change raw row coordinates.
FORMAT = 'fulfillment-raw-v1'
MiB = 1024 * 1024
LIMIT = 96 * MiB
PACKED = 12 * MiB
QUOTA = 384 * MiB


def _windows(data, context, *, writing):
    """Use the Windows user data protection provider without any interactive prompt."""
    from ctypes import wintypes as wt

    class Blob(ctypes.Structure):
        _fields_ = [('length', wt.DWORD), ('data', ctypes.c_void_p)]

    def blob(data):
        return Blob(len(data), ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p))

    api = ctypes.WinDLL('crypt32', use_last_error=True)
    fn = api.CryptProtectData if writing else api.CryptUnprotectData
    pointer = ctypes.POINTER(Blob)
    fn.argtypes = [pointer, ctypes.c_void_p, pointer, ctypes.c_void_p, ctypes.c_void_p,
                   wt.DWORD, pointer]
    fn.restype = wt.BOOL
    out = Blob()
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    release = kernel.LocalFree
    release.argtypes = [ctypes.c_void_p]
    release.restype = ctypes.c_void_p
    if not fn(ctypes.byref(blob(data)), None, ctypes.byref(blob(context)), None,
              None, 1, ctypes.byref(out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out.data, out.length)
    finally:
        release(out.data)


def address(database, kind, version, basis):
    if os.name != 'nt' or not database:
        return None
    try:
        p = Path(database).resolve(strict=True)
        st = p.stat()
        if not p.is_file() or not st.st_ino:
            return None
        context = [FORMAT, kind, version, str(p).casefold(), st.st_dev, st.st_ino, basis]
        key = sha256(codec.dumps(context).encode('utf-8')).digest()
        directory = p.parent / '.fulfillment-reads'
        # Never follow a redirected index to another directory.
        if directory.resolve() != directory:
            return None
        return directory / (key.hex()+'.bin'), key
    except (OSError, TypeError, ValueError, RuntimeError):
        return None


def read(entry):
    if not entry:
        return None
    path, key = entry
    try:
        if path.resolve() != path or path.stat().st_size > PACKED:
            return None
        with path.open('rb') as f:
            data = f.read(PACKED+1)
        if len(data) > PACKED:
            return None
        packed = _windows(data, key, writing=False)
        decoder = zlib.decompressobj()
        body = decoder.decompress(packed, LIMIT + 1)
        if (not decoder.eof or decoder.unused_data or len(body) > LIMIT or
                body[:32] != key or sha256(body[64:]).digest() != body[32:64]):
            return None
        return codec.loads(body[64:])
    except FileNotFoundError:
        return None
    except (ValueError, TypeError, OSError, zlib.error, RecursionError, MemoryError):
        trace('只读索引不可用', basis=key.hex()[:12])
        return None


def write(entry, obj):
    """Bounded, optional, same-volume atomic replacement of this index key only."""
    if not entry:
        return False
    path, key = entry
    temp = None
    try:
        encoded = json.dumps(obj, default=codec.encode_default, allow_nan=False,
                             ensure_ascii=False, separators=(',', ':')).encode('utf8')
        if len(encoded) + 64 > LIMIT:
            return False
        packed = zlib.compress(key + sha256(encoded).digest() + encoded, level=1)
        if len(packed) > PACKED:
            return False
        data = _windows(packed, key, writing=True)
        if len(data) > PACKED:
            return False
        path.parent.mkdir(exist_ok=True)
        if path.resolve() != path:
            return False
        size = 0
        with os.scandir(path.parent) as files:
            for item in files:
                size += item.stat(follow_symlinks=False).st_size
                if size + len(data) > QUOTA:
                    return False
        with tempfile.NamedTemporaryFile(prefix='.saving-', dir=path.parent, delete=False) as out:
            temp = Path(out.name)
            out.write(data)
        os.replace(temp, path)
        return True
    except (ValueError, TypeError, OSError, zlib.error, RecursionError, MemoryError):
        trace('沿用原件核实', basis=key.hex()[:12])
        return False
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
