"""Dispose a confirmed download through its original, exclusively held NTFS handle."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import os

from .audit import checked_file,token,ReviewRequired


class _Info(ct.Structure):
    _fields_=[('attrs',wt.DWORD),('created',wt.FILETIME),('accessed',wt.FILETIME),
              ('written',wt.FILETIME),('volume',wt.DWORD),('size_high',wt.DWORD),
              ('size_low',wt.DWORD),('links',wt.DWORD),('high',wt.DWORD),('low',wt.DWORD)]


def dispose(path,key,sha):
    if os.name!='nt':
        raise ReviewRequired('当前系统不能通过独占文件句柄核实清单，保留原件')
    p=checked_file(path)
    if (p.suffix.lower()!='.xlsx' or
           not ('command-files' in p.parts and 'component-state' in p.parts or
                'jst_catalog_sync' in p.parts and 'downloads' in p.parts)):
        raise ReviewRequired('非受管新暂存件')
    s=p.stat()
    if token(s.st_dev,s.st_ino,s.st_ctime_ns,s.st_mtime_ns,s.st_size)!=key:
        raise ReviewRequired('暂存件身份已变，请核实')
    k=ct.WinDLL('kernel32',use_last_error=True)
    k.CreateFileW.restype=wt.HANDLE
    k.CreateFileW.argtypes=(wt.LPCWSTR,wt.DWORD,wt.DWORD,wt.LPVOID,wt.DWORD,wt.DWORD,wt.HANDLE)
    k.GetFileInformationByHandle.argtypes=(wt.HANDLE,ct.POINTER(_Info))
    k.GetFileInformationByHandleEx.argtypes=(wt.HANDLE,ct.c_int,wt.LPVOID,wt.DWORD)
    k.ReadFile.argtypes=(wt.HANDLE,wt.LPVOID,wt.DWORD,ct.POINTER(wt.DWORD),wt.LPVOID)
    k.SetFileInformationByHandle.argtypes=(wt.HANDLE,ct.c_int,wt.LPVOID,wt.DWORD)
    k.CloseHandle.argtypes=(wt.HANDLE,)
    # GENERIC_READ | DELETE, no sharing, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT.
    h=k.CreateFileW(str(p),0x80010000,0,None,3,0x00200000,None)
    if h in (None,wt.HANDLE(-1).value):
        raise ct.WinError(ct.get_last_error())
    try:
        def verify():
            meta=_Info()
            if not k.GetFileInformationByHandle(h,ct.byref(meta)):
                raise ct.WinError(ct.get_last_error())
            # Match Python's 64-bit volume serial and 128-bit file id.
            # BY_HANDLE_FILE_INFORMATION alone returns only a 32-bit serial.
            fid=ct.create_string_buffer(24)
            if not k.GetFileInformationByHandleEx(h,18,fid,ct.sizeof(fid)):
                raise ct.WinError(ct.get_last_error())
            if (meta.links!=1 or meta.attrs & (0x400|0x10|0x1) or int.from_bytes(fid.raw[:8],'little')!=s.st_dev
                    or int.from_bytes(fid.raw[8:],'little')!=s.st_ino or (meta.size_high<<32|meta.size_low)!=s.st_size):
                raise ReviewRequired('受管文件的卷、编号、占用或引用不符，已停止')
        verify()
        buf=ct.create_string_buffer(512*1024)
        part=wt.DWORD()
        digest=hashlib.sha256()
        while True:
            if not k.ReadFile(h,buf,len(buf),ct.byref(part),None):
                raise ct.WinError(ct.get_last_error())
            if not part.value:
                break
            digest.update(buf.raw[:part.value])
        if digest.hexdigest()!=sha:
            raise ReviewRequired('独占复核时发现内容变化，原件保留')
        verify()
        # FileDispositionInfo, normal disposition on close. No path-based
        # unlink fallback, including on unsupported volumes and read-only files.
        delete=ct.c_ubyte(1)
        if not k.SetFileInformationByHandle(h,4,ct.byref(delete),ct.sizeof(delete)):
            raise ct.WinError(ct.get_last_error())
    finally:
        if not k.CloseHandle(h):
            raise ct.WinError(ct.get_last_error())
    if p.exists() or p.is_symlink():
        raise ReviewRequired('请按原清单编号核实处置结果，禁止再次执行')
