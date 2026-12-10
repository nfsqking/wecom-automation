# -*- coding: utf-8 -*-
"""企业微信 5.x 本地数据库读取及群聊深链，移植自影刀项目的 wework_group_opener。

原数据库只读，解密副本和密钥保存在当前用户的本地缓存目录。
"""

import ctypes
import ctypes.wintypes as wt
import datetime
import hashlib
import json
import os
import re
import sqlite3
import struct
import subprocess
import time
from contextlib import closing
from pathlib import Path

__all__ = [
    "GroupOpenError",
    "find_group_roomid",
    "open_group_chat",
    "read_current_chat",
    "default_cache_root",
]

PAGE_SIZE = 4096
SQLITE_HEADER = b"SQLite format 3\x00"
WXSQLITE3_SALT = b"sAlT"
HEX_KEY_RE = re.compile(rb"x'([0-9a-fA-F]{32,192})'")

WXWORK_PROCESS = "WXWork.exe"
DEEP_LINK = "wxwork://openconversation?roomid={}"
DB_NAME = "session.db"


class GroupOpenError(RuntimeError):
    """按群名打开群聊失败，调用方应回退到原始搜索逻辑。"""


class _ChatSnapshotChanged(GroupOpenError):
    """主库改写或 WAL 重置，需要重新获取快照。"""


# ---------------------------------------------------------------------------
# AES-128：优先 pycryptodome，缺失时使用内置实现
# ---------------------------------------------------------------------------

def _aes_tables():
    """生成 AES 逆 S 盒与解密用 T 表（等价逆密码）。"""
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x ^= ((x << 1) ^ (0x1B if x & 0x80 else 0)) & 0xFF
    for i in range(255, 512):
        exp[i] = exp[i - 255]

    def mul(a, b):
        if a == 0 or b == 0:
            return 0
        return exp[log[a] + log[b]]

    sbox = [0] * 256
    inv_sbox = [0] * 256
    # 用指数/对数表构造正 S 盒（仿射变换），再求逆得到逆 S 盒。
    for a in range(256):
        inv = 0 if a == 0 else exp[255 - log[a]]
        s = inv
        for shift in range(1, 5):
            s ^= ((inv << shift) | (inv >> (8 - shift))) & 0xFF
        s ^= 0x63
        sbox[a] = s
        inv_sbox[s] = a

    td0 = [0] * 256
    td1 = [0] * 256
    td2 = [0] * 256
    td3 = [0] * 256
    for i in range(256):
        a = inv_sbox[i]
        td0[i] = (mul(a, 14) << 24) | (mul(a, 9) << 16) | (mul(a, 13) << 8) | mul(a, 11)
        td1[i] = (mul(a, 11) << 24) | (mul(a, 14) << 16) | (mul(a, 9) << 8) | mul(a, 13)
        td2[i] = (mul(a, 13) << 24) | (mul(a, 11) << 16) | (mul(a, 14) << 8) | mul(a, 9)
        td3[i] = (mul(a, 9) << 24) | (mul(a, 13) << 16) | (mul(a, 11) << 8) | mul(a, 14)
    return sbox, inv_sbox, td0, td1, td2, td3, exp, log


_AES_SBOX, _AES_INV_SBOX, _TD0, _TD1, _TD2, _TD3, _AES_EXP, _AES_LOG = _aes_tables()
_AES_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _gf_mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _AES_EXP[_AES_LOG[a] + _AES_LOG[b]]


def _inv_mix_column_word(word):
    b0 = (word >> 24) & 0xFF
    b1 = (word >> 16) & 0xFF
    b2 = (word >> 8) & 0xFF
    b3 = word & 0xFF
    return (
        ((_gf_mul(b0, 14) ^ _gf_mul(b1, 11) ^ _gf_mul(b2, 13) ^ _gf_mul(b3, 9)) << 24)
        | ((_gf_mul(b0, 9) ^ _gf_mul(b1, 14) ^ _gf_mul(b2, 11) ^ _gf_mul(b3, 13)) << 16)
        | ((_gf_mul(b0, 13) ^ _gf_mul(b1, 9) ^ _gf_mul(b2, 14) ^ _gf_mul(b3, 11)) << 8)
        | (_gf_mul(b0, 11) ^ _gf_mul(b1, 13) ^ _gf_mul(b2, 9) ^ _gf_mul(b3, 14))
    )


def _expand_decrypt_keys(key):
    """AES-128 密钥扩展 + 等价逆密码所需的 InvMixColumns 变换。"""
    words = list(struct.unpack("!4I", key))
    for i in range(4, 44):
        temp = words[i - 1]
        if i % 4 == 0:
            temp = ((temp << 8) | (temp >> 24)) & 0xFFFFFFFF
            temp = (
                (_AES_SBOX[(temp >> 24) & 0xFF] << 24)
                | (_AES_SBOX[(temp >> 16) & 0xFF] << 16)
                | (_AES_SBOX[(temp >> 8) & 0xFF] << 8)
                | _AES_SBOX[temp & 0xFF]
            ) ^ (_AES_RCON[i // 4 - 1] << 24)
        words.append(words[i - 4] ^ temp)

    # 前 4 个与后 4 个轮密钥字保持不变，中间 9 组做 InvMixColumns，
    # 之后每轮才能直接用含 InvMixColumns 的 Td 表。
    round_keys = []
    for rnd in range(10, -1, -1):
        round_keys.extend(words[rnd * 4: rnd * 4 + 4])
    for index in range(4, 40):
        round_keys[index] = _inv_mix_column_word(round_keys[index])
    return round_keys


def _aes_decrypt_block(rk, c0, c1, c2, c3):
    td0, td1, td2, td3 = _TD0, _TD1, _TD2, _TD3
    s0, s1, s2, s3 = c0 ^ rk[0], c1 ^ rk[1], c2 ^ rk[2], c3 ^ rk[3]
    for rnd in range(1, 10):
        pos = rnd * 4
        t0 = (td0[s0 >> 24] ^ td1[(s3 >> 16) & 0xFF]
              ^ td2[(s2 >> 8) & 0xFF] ^ td3[s1 & 0xFF] ^ rk[pos])
        t1 = (td0[s1 >> 24] ^ td1[(s0 >> 16) & 0xFF]
              ^ td2[(s3 >> 8) & 0xFF] ^ td3[s2 & 0xFF] ^ rk[pos + 1])
        t2 = (td0[s2 >> 24] ^ td1[(s1 >> 16) & 0xFF]
              ^ td2[(s0 >> 8) & 0xFF] ^ td3[s3 & 0xFF] ^ rk[pos + 2])
        t3 = (td0[s3 >> 24] ^ td1[(s2 >> 16) & 0xFF]
              ^ td2[(s1 >> 8) & 0xFF] ^ td3[s0 & 0xFF] ^ rk[pos + 3])
        s0, s1, s2, s3 = t0, t1, t2, t3
    inv = _AES_INV_SBOX
    p0 = ((inv[s0 >> 24] << 24) | (inv[(s3 >> 16) & 0xFF] << 16)
          | (inv[(s2 >> 8) & 0xFF] << 8) | inv[s1 & 0xFF]) ^ rk[40]
    p1 = ((inv[s1 >> 24] << 24) | (inv[(s0 >> 16) & 0xFF] << 16)
          | (inv[(s3 >> 8) & 0xFF] << 8) | inv[s2 & 0xFF]) ^ rk[41]
    p2 = ((inv[s2 >> 24] << 24) | (inv[(s1 >> 16) & 0xFF] << 16)
          | (inv[(s0 >> 8) & 0xFF] << 8) | inv[s3 & 0xFF]) ^ rk[42]
    p3 = ((inv[s3 >> 24] << 24) | (inv[(s2 >> 16) & 0xFF] << 16)
          | (inv[(s1 >> 8) & 0xFF] << 8) | inv[s0 & 0xFF]) ^ rk[43]
    return p0 & 0xFFFFFFFF, p1 & 0xFFFFFFFF, p2 & 0xFFFFFFFF, p3 & 0xFFFFFFFF


def _pure_python_cbc_decrypt(key, iv, data):
    rk = _expand_decrypt_keys(key)
    out = bytearray(len(data))
    unpack_from = struct.unpack_from
    pack_into = struct.pack_into
    i0, i1, i2, i3 = unpack_from("!4I", iv)
    for offset in range(0, len(data), 16):
        c0, c1, c2, c3 = unpack_from("!4I", data, offset)
        p0, p1, p2, p3 = _aes_decrypt_block(rk, c0, c1, c2, c3)
        pack_into("!4I", out, offset, p0 ^ i0, p1 ^ i1, p2 ^ i2, p3 ^ i3)
        i0, i1, i2, i3 = c0, c1, c2, c3
    return bytes(out)


try:  # 快路径：装了 pycryptodome 就用它
    from Crypto.Cipher import AES as _PYCRYPTO_AES

    _CRYPTO_AES = _PYCRYPTO_AES
except Exception:  # noqa: BLE001 - 缺失时用内置实现
    _CRYPTO_AES = None


def _aes_cbc_decrypt(key, iv, data):
    if _CRYPTO_AES is not None:
        return _CRYPTO_AES.new(key, _CRYPTO_AES.MODE_CBC, iv).decrypt(bytes(data))
    return _pure_python_cbc_decrypt(key, iv, bytes(data))


# ---------------------------------------------------------------------------
# wxSQLite3 AES-128 页面解密（企业微信 5.x 数据库格式）
# ---------------------------------------------------------------------------

def _modmult(a, b, c, m, s):
    q = s // a
    s = b * (s - a * q) - c * q
    if s < 0:
        s += m
    return s


def _initial_vector(page_no):
    """对应 SQLite3MultipleCiphers 的 sqlite3mcGenerateInitialVector()。"""
    z = page_no + 1
    buffer = bytearray(16)
    for idx in range(4):
        z = _modmult(52774, 40692, 3791, 2147483399, z)
        buffer[idx * 4: idx * 4 + 4] = struct.pack("<I", z & 0xFFFFFFFF)
    return hashlib.md5(buffer).digest()


def _page_key(raw_key, page_no):
    return hashlib.md5(raw_key + struct.pack("<I", page_no) + WXSQLITE3_SALT).digest()


def _is_plain_page(page):
    return page[:len(SQLITE_HEADER)] == SQLITE_HEADER


def _has_plain_header_fragment(page):
    """新版 wxSQLite3 AES 模式把 SQLite 头 16..23 字节留在明文。"""
    if len(page) < 24:
        return False
    header = page[16:24]
    size = (header[0] << 8) | header[1]
    if size == 1:
        size = 65536
    return (
        512 <= size <= 65536
        and (size & (size - 1)) == 0
        and header[5] == 0x40
        and header[6] == 0x20
        and header[7] == 0x20
    )


def _decrypt_page(raw_key, page, page_no):
    data = bytearray(page)
    if page_no == 1 and _has_plain_header_fragment(data):
        fragment = bytes(data[16:24])
        data[16:24] = data[8:16]
        data[16:] = _aes_cbc_decrypt(
            _page_key(raw_key, page_no), _initial_vector(page_no), data[16:]
        )
        if bytes(data[16:24]) != fragment:
            raise ValueError("wxSQLite3 AES-128 密钥校验失败")
        data[:16] = SQLITE_HEADER
        return bytes(data)
    return _aes_cbc_decrypt(
        _page_key(raw_key, page_no), _initial_vector(page_no), data
    )


def _looks_like_sqlite_page1(page):
    return (
        page[:len(SQLITE_HEADER)] == SQLITE_HEADER
        and len(page) >= 108
        and page[100] in (0x02, 0x05, 0x0A, 0x0D)
    )


def _verify_key(raw_key, page1):
    if len(raw_key) != 16 or len(page1) < PAGE_SIZE:
        return False
    try:
        return _looks_like_sqlite_page1(_decrypt_page(raw_key, page1[:PAGE_SIZE], 1))
    except Exception:  # noqa: BLE001 - 任意异常都视为密钥不匹配
        return False


def _decrypt_database(src, dst, raw_key):
    total = (os.path.getsize(src) + PAGE_SIZE - 1) // PAGE_SIZE
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".tmp"
    with open(src, "rb") as fin, open(tmp, "wb") as fout:
        for page_no in range(1, total + 1):
            page = fin.read(PAGE_SIZE)
            if not page:
                break
            if len(page) < PAGE_SIZE:
                page += b"\x00" * (PAGE_SIZE - len(page))
            fout.write(_decrypt_page(raw_key, page, page_no))
    os.replace(tmp, dst)
    # 旧的 WAL/SHM 属于上一份副本，留着会让 sqlite3 读到不一致的页。
    for suffix in ("-wal", "-shm"):
        stale = dst + suffix
        if os.path.exists(stale):
            try:
                os.remove(stale)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 进程与内存：提取 session.db 的 raw key
# ---------------------------------------------------------------------------

_kernel32 = ctypes.windll.kernel32
_psapi = ctypes.windll.psapi

# 64 位 Python 调 32 位客户端进程时必须显式声明，避免句柄/地址被当成 C int 截断。
_kernel32.OpenProcess.restype = wt.HANDLE
_kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
_kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
_kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.c_void_p]
_kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.c_void_p]
_kernel32.ReadProcessMemory.argtypes = [
    wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
    ctypes.POINTER(ctypes.c_size_t),
]
_kernel32.VirtualQueryEx.argtypes = [
    wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
]
_kernel32.VirtualQueryEx.restype = ctypes.c_size_t
_psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD]
_INVALID_HANDLE = ctypes.c_void_p(-1).value

_MEM_COMMIT = 0x1000
_PAGE_READABLE = frozenset({0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80})


class _MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_uint64),
        ("AllocationBase", ctypes.c_uint64),
        ("AllocationProtect", wt.DWORD),
        ("_pad1", wt.DWORD),
        ("RegionSize", ctypes.c_uint64),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
        ("_pad2", wt.DWORD),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _iter_process_pids(exe_name=WXWORK_PROCESS):
    """用 Toolhelp 快照列出同名进程，返回 [(pid, 工作集字节)]，按内存降序。"""
    snapshot = _kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snapshot or snapshot == _INVALID_HANDLE:
        return []
    entry = _PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    found = []
    try:
        if not _kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return []
        while True:
            if entry.szExeFile.lower() == exe_name.lower():
                found.append((int(entry.th32ProcessID), _working_set(int(entry.th32ProcessID))))
            if not _kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        _kernel32.CloseHandle(snapshot)
    found.sort(key=lambda item: item[1], reverse=True)
    return found


def _working_set(pid):
    handle = _kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return 0
    try:
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if _psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
        return 0
    finally:
        _kernel32.CloseHandle(handle)


def _db_owner_pids(db_path, candidate_pids):
    """用重启管理器问 Windows：哪些 WXWork 进程正持有该数据库文件。"""
    class _RM_UNIQUE_PROCESS(ctypes.Structure):
        _fields_ = [("dwProcessId", wt.DWORD), ("ProcessStartTime", wt.FILETIME)]

    class _RM_PROCESS_INFO(ctypes.Structure):
        _fields_ = [
            ("Process", _RM_UNIQUE_PROCESS),
            ("strAppName", wt.WCHAR * 256),
            ("strServiceShortName", wt.WCHAR * 64),
            ("ApplicationType", wt.DWORD),
            ("AppStatus", wt.DWORD),
            ("TSSessionId", wt.DWORD),
            ("bRestartable", wt.BOOL),
        ]

    try:
        restart_mgr = ctypes.WinDLL("rstrtmgr")
        restart_mgr.RmStartSession.argtypes = (ctypes.POINTER(wt.DWORD), wt.DWORD, wt.LPWSTR)
        restart_mgr.RmRegisterResources.argtypes = (
            wt.DWORD, wt.UINT, ctypes.POINTER(wt.LPCWSTR), wt.UINT,
            ctypes.c_void_p, wt.UINT, ctypes.c_void_p,
        )
        restart_mgr.RmGetList.argtypes = (
            wt.DWORD, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT),
            ctypes.POINTER(_RM_PROCESS_INFO), ctypes.POINTER(wt.DWORD),
        )
        restart_mgr.RmEndSession.argtypes = (wt.DWORD,)
        session = wt.DWORD()
        key = ctypes.create_unicode_buffer(33)
        if restart_mgr.RmStartSession(ctypes.byref(session), 0, key) != 0:
            return []
        try:
            files = [
                path for path in (db_path, db_path + "-wal", db_path + "-shm")
                if os.path.isfile(path)
            ]
            resources = (wt.LPCWSTR * len(files))(*files)
            if restart_mgr.RmRegisterResources(
                session, len(files), resources, 0, None, 0, None
            ) != 0:
                return []
            needed, count, reboot = wt.UINT(), wt.UINT(), wt.DWORD()
            result = restart_mgr.RmGetList(
                session, ctypes.byref(needed), ctypes.byref(count), None,
                ctypes.byref(reboot),
            )
            if result != 234 or not needed.value:
                return []
            apps = (_RM_PROCESS_INFO * needed.value)()
            count.value = needed.value
            if restart_mgr.RmGetList(
                session, ctypes.byref(needed), ctypes.byref(count), apps,
                ctypes.byref(reboot),
            ) != 0:
                return []
            return [
                app.Process.dwProcessId for app in apps[:count.value]
                if app.Process.dwProcessId in candidate_pids
            ]
        finally:
            restart_mgr.RmEndSession(session)
    except (OSError, AttributeError):
        return []


def _read_mem(handle, address, size):
    buffer = ctypes.create_string_buffer(size)
    read = ctypes.c_size_t(0)
    if _kernel32.ReadProcessMemory(
        handle, int(address), buffer, size, ctypes.byref(read)
    ):
        return buffer.raw[:read.value]
    return None


def _iter_regions(handle):
    """枚举可读内存区域，返回 [(base, size)]。"""
    regions = []
    address = 0
    info = _MEMORY_BASIC_INFORMATION()
    while address < 0x7FFFFFFFFFFF:
        if _kernel32.VirtualQueryEx(
            handle, int(address), ctypes.byref(info), ctypes.sizeof(info)
        ) == 0:
            break
        if (
            info.State == _MEM_COMMIT
            and info.Protect in _PAGE_READABLE
            and 0 < info.RegionSize < 512 * 1024 * 1024
        ):
            regions.append((int(info.BaseAddress), int(info.RegionSize)))
        next_address = info.BaseAddress + info.RegionSize
        if next_address <= address:
            break
        address = next_address
    return regions


def _candidate_keys(hex_text):
    """把内存里的 hex 片段切成若干个 16 字节候选密钥。"""
    keys = []
    for start in (0, 32, 64, 96):
        chunk = hex_text[start:start + 32]
        if len(chunk) == 32:
            keys.append(chunk)
    tail = hex_text[-32:]
    if tail not in keys:
        keys.append(tail)
    return keys


def _scan_hex_literals(handle, regions, page1, deadline=None):
    """先扫 x'...' 形式的密钥缓存（覆盖绝大多数版本）。"""
    for base, size in regions:
        if deadline is not None and time.time() > deadline:
            return None
        data = _read_mem(handle, base, size)
        if not data:
            continue
        for match in HEX_KEY_RE.finditer(data):
            try:
                text = match.group(1).decode()
            except Exception:  # noqa: BLE001
                continue
            for candidate in _candidate_keys(text):
                try:
                    key = bytes.fromhex(candidate)
                except ValueError:
                    continue
                if _verify_key(key, page1):
                    return key
    return None


def _find_region(regions, starts, address, length=4):
    index = _bisect_right(starts, address) - 1
    if index < 0:
        return None
    base, end, data = regions[index]
    if base <= address and address + length <= end:
        return base, end, data
    return None


def _bisect_right(values, target):
    low, high = 0, len(values)
    while low < high:
        middle = (low + high) // 2
        if target < values[middle]:
            high = middle
        else:
            low = middle + 1
    return low


def _read_u32(regions, starts, address):
    region = _find_region(regions, starts, address, 4)
    if not region:
        return None
    base, _end, data = region
    return struct.unpack_from("<I", data, address - base)[0]


def _scan_cipher_structs(handle, regions, page1, max_seconds=60.0):
    """兜底：找 WXWork 5.x 内存里的 wxSQLite3 AES cipher 结构体。"""
    start_time = time.time()
    memory = []
    total = 0
    for base, size in regions:
        data = _read_mem(handle, base, size)
        if data:
            memory.append((base, base + len(data), data))
            total += len(data)
            if total > 1536 * 1024 * 1024:
                # 留一份防止多开账号时把内存读穿。
                break
    memory.sort(key=lambda item: item[0])
    starts = [item[0] for item in memory]
    page_sizes = {512, 1024, 2048, 4096, 8192, 16384, 32768, 65536}
    pattern = re.compile(b"[\x01\x02]\x00\x00\x00")

    for base, _end, data in memory:
        for match in pattern.finditer(data):
            offset = match.start()
            if offset % 4 or offset + 0x40 > len(data):
                continue
            if time.time() - start_time > max_seconds:
                return None
            if struct.unpack_from("<I", data, offset + 4)[0] not in (1, 2, 4096, 8192, 16384):
                continue
            aes_ctx = struct.unpack_from("<I", data, offset + 0x2C)[0]
            if not _find_region(memory, starts, aes_ctx, 0x40):
                continue
            holder = _read_u32(memory, starts, base + offset + 0x30)
            if holder is None or not _find_region(memory, starts, holder, 8):
                continue
            page_size_obj = _read_u32(memory, starts, holder + 4)
            if page_size_obj is None or not _find_region(memory, starts, page_size_obj + 0x24, 4):
                continue
            if _read_u32(memory, starts, page_size_obj + 0x24) not in page_sizes:
                continue
            raw_key = data[offset + 8: offset + 24]
            if len(raw_key) != 16 or len(set(raw_key)) < 6:
                continue
            if _verify_key(raw_key, page1):
                return raw_key
    return None


def _extract_key(db_path, timeout=None):
    """从运行中的 WXWork.exe 提取该数据库的 raw key。"""
    pids = _iter_process_pids()
    if not pids:
        raise GroupOpenError("未检测到运行中的企业微信（WXWork.exe），无法提取数据库密钥")
    if timeout is None:
        timeout = float(os.environ.get("WEWORK_KEY_SCAN_TIMEOUT", "25"))
    deadline = time.time() + max(1.0, timeout)

    candidates = [pid for pid, _ in pids]
    owners = _db_owner_pids(db_path, set(candidates))
    if owners:
        candidates.sort(key=lambda pid: pid not in owners)

    with open(db_path, "rb") as handle:
        page1 = handle.read(PAGE_SIZE)
    if len(page1) < PAGE_SIZE:
        raise GroupOpenError("session.db 过小，可能不是有效的数据库文件")
    if _is_plain_page(page1):
        raise GroupOpenError("session.db 未加密，当前流程不适用")

    for pid in candidates:
        if time.time() >= deadline:
            break
        handle = _kernel32.OpenProcess(0x0010 | 0x0400, False, pid)
        if not handle:
            continue
        try:
            regions = _iter_regions(handle)
            key = _scan_hex_literals(handle, regions, page1, deadline)
            if key is None:
                key = _scan_cipher_structs(
                    handle, regions, page1,
                    max_seconds=max(1.0, deadline - time.time()),
                )
            if key is not None:
                return key
        finally:
            _kernel32.CloseHandle(handle)
    raise GroupOpenError("未能从企业微信进程内存中提取 session.db 密钥")


# ---------------------------------------------------------------------------
# 本地缓存
# ---------------------------------------------------------------------------

_CACHE_ROOT = None


def default_cache_root():
    """缓存写入用户目录，避免污染安装目录和包源码。"""
    global _CACHE_ROOT
    if _CACHE_ROOT is not None:
        return _CACHE_ROOT
    override = os.environ.get("WEWORK_GROUP_CACHE")
    if override:
        _CACHE_ROOT = Path(override)
        return _CACHE_ROOT
    base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    _CACHE_ROOT = Path(base) / "wecom-automation"
    return _CACHE_ROOT


def _account_cache(data_dir):
    normalized = os.path.normpath(os.path.abspath(str(data_dir)))
    digest = hashlib.sha256(normalized.lower().encode("utf-8")).hexdigest()
    root = default_cache_root() / digest[:16].upper()
    return {
        "root": root,
        "keys": root / "keys.json",
        "session": root / "decrypted" / DB_NAME,
    }


def _source_latest(data_dir):
    latest = 0.0
    for name in (DB_NAME, DB_NAME + "-wal"):
        path = os.path.join(data_dir, name)
        try:
            latest = max(latest, os.path.getmtime(path))
        except OSError:
            pass
    return latest




# ---------------------------------------------------------------------------
# 账号目录发现
# ---------------------------------------------------------------------------

def _documents_dirs():
    dirs = []
    try:
        buffer = ctypes.create_unicode_buffer(260)
        # CSIDL_PERSONAL = 5；Shell 返回的路径与 PowerShell 的 Resolve-Path 一致。
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buffer) == 0:
            dirs.append(buffer.value)
    except Exception:  # noqa: BLE001
        pass
    profile = os.environ.get("USERPROFILE")
    if profile:
        dirs.append(os.path.join(profile, "Documents"))
    unique = []
    for item in dirs:
        if item and os.path.normpath(item) not in unique:
            unique.append(os.path.normpath(item))
    return unique


def _selection_file():
    return default_cache_root() / "selection.json"


def _open_session_data_dirs():
    """从运行中的 WXWork.exe 文件句柄取得实际使用的账号 Data 目录。"""
    pids = {pid for pid, _ in _iter_process_pids()}
    if not pids:
        return []

    class _HANDLE_ENTRY(ctypes.Structure):
        _fields_ = [
            ("object", ctypes.c_void_p),
            ("pid", ctypes.c_size_t),
            ("handle", ctypes.c_size_t),
            ("access", wt.DWORD),
            ("backtrace", wt.WORD),
            ("type", wt.WORD),
            ("attributes", wt.DWORD),
            ("reserved", wt.DWORD),
        ]

    try:
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtQuerySystemInformation.argtypes = [
            wt.ULONG, ctypes.c_void_p, wt.ULONG, ctypes.POINTER(wt.ULONG),
        ]
        ntdll.NtQuerySystemInformation.restype = wt.LONG
        _kernel32.DuplicateHandle.argtypes = [
            wt.HANDLE, wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.HANDLE),
            wt.DWORD, wt.BOOL, wt.DWORD,
        ]
        _kernel32.GetCurrentProcess.restype = wt.HANDLE
        _kernel32.GetFileType.argtypes = [wt.HANDLE]
        _kernel32.GetFileType.restype = wt.DWORD
        _kernel32.GetFinalPathNameByHandleW.argtypes = [
            wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD,
        ]
        _kernel32.GetFinalPathNameByHandleW.restype = wt.DWORD

        size = 1 << 20
        while size <= 64 << 20:
            buffer = ctypes.create_string_buffer(size)
            needed = wt.ULONG()
            status = ntdll.NtQuerySystemInformation(
                64, buffer, size, ctypes.byref(needed),
            )
            if status & 0xFFFFFFFF == 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH
                size = max(size * 2, needed.value + 4096)
                continue
            if status != 0:
                return []
            break
        else:
            return []

        count = ctypes.c_size_t.from_buffer(buffer).value
        offset = 2 * ctypes.sizeof(ctypes.c_size_t)
        if count > (size - offset) // ctypes.sizeof(_HANDLE_ENTRY):
            return []
        entries = (_HANDLE_ENTRY * count).from_buffer(buffer, offset)
        processes = {pid: _kernel32.OpenProcess(0x40, False, pid) for pid in pids}
        found, seen = [], set()
        path_buffer = ctypes.create_unicode_buffer(32768)
        try:
            for entry in entries:
                process = processes.get(entry.pid)
                if not process:
                    continue
                duplicate = wt.HANDLE()
                if not _kernel32.DuplicateHandle(
                    process, entry.handle, _kernel32.GetCurrentProcess(),
                    ctypes.byref(duplicate), 0, False, 2,
                ):
                    continue
                try:
                    if _kernel32.GetFileType(duplicate) != 1:  # FILE_TYPE_DISK
                        continue
                    length = _kernel32.GetFinalPathNameByHandleW(
                        duplicate, path_buffer, len(path_buffer), 0,
                    )
                    if not 0 < length < len(path_buffer):
                        continue
                    path = path_buffer.value
                    if path.startswith("\\\\?\\UNC\\"):
                        path = "\\\\" + path[8:]
                    elif path.startswith("\\\\?\\"):
                        path = path[4:]
                    if os.path.basename(path).lower() not in (
                        DB_NAME, DB_NAME + "-wal", DB_NAME + "-shm",
                    ):
                        continue
                    data_dir = os.path.dirname(path)
                    key = os.path.normcase(os.path.normpath(data_dir))
                    if key not in seen and os.path.isfile(os.path.join(data_dir, DB_NAME)):
                        seen.add(key)
                        found.append(data_dir)
                finally:
                    _kernel32.CloseHandle(duplicate)
        finally:
            for process in processes.values():
                if process:
                    _kernel32.CloseHandle(process)
        return found
    except (OSError, AttributeError, ValueError):
        return []


def _auto_wxwork_roots():
    """句柄发现不可用时，在固定磁盘的前三层寻找 WXWork。"""
    kernel32 = ctypes.windll.kernel32
    kernel32.GetLogicalDrives.restype = wt.DWORD
    kernel32.GetDriveTypeW.argtypes = [wt.LPCWSTR]
    kernel32.GetDriveTypeW.restype = wt.UINT
    drives = kernel32.GetLogicalDrives()
    found = []
    for index in range(26):
        if not drives & (1 << index):
            continue
        drive = "{}:\\".format(chr(ord("A") + index))
        if kernel32.GetDriveTypeW(drive) != 3:  # DRIVE_FIXED
            continue
        candidates = [(drive, 0)]
        while candidates:
            parent, depth = candidates.pop()
            root = os.path.join(parent, "WXWork")
            if os.path.isdir(root):
                found.append(root)
            if depth >= 2:
                continue
            try:
                with os.scandir(parent) as entries:
                    for item in entries:
                        try:
                            if item.name.lower() != "wxwork" and item.is_dir(follow_symlinks=False):
                                candidates.append((item.path, depth + 1))
                        except OSError:
                            continue
            except OSError:
                pass
    return found


def _data_dirs_in_root(base):
    if not os.path.isdir(base):
        return []
    try:
        entries = os.listdir(base)
    except OSError:
        return []
    return [os.path.join(base, name, "Data") for name in entries
            if os.path.isfile(os.path.join(base, name, "Data", DB_NAME))]


def _candidate_data_dirs(explicit=None):
    """列出含 session.db 的账号 Data 目录，按最近活跃时间降序。"""
    if explicit:
        if not os.path.isfile(os.path.join(explicit, DB_NAME)):
            raise GroupOpenError("所选目录没有 session.db：{}".format(explicit))
        return [os.path.abspath(explicit)]

    live_dirs = _open_session_data_dirs()
    found = list(live_dirs)
    configured = os.environ.get("WEWORK_DATA_ROOT", "").strip()
    bases = ([os.path.abspath(os.path.expandvars(os.path.expanduser(configured)))]
             if configured else [])
    bases.extend(os.path.join(documents, "WXWork") for documents in _documents_dirs())
    for base in dict.fromkeys(os.path.normpath(item) for item in bases):
        found.extend(_data_dirs_in_root(base))

    selection = _selection_file()
    if selection.is_file():
        try:
            with open(selection, encoding="utf-8") as handle:
                saved = json.load(handle).get("dataDir")
            if saved and os.path.isfile(os.path.join(saved, DB_NAME)) and saved not in found:
                found.append(saved)
        except (OSError, ValueError):
            pass

    if not live_dirs and (not found or _iter_process_pids()):
        auto_roots = _auto_wxwork_roots()
        bases.extend(auto_roots)
        for base in auto_roots:
            found.extend(_data_dirs_in_root(base))

    found = list(dict.fromkeys(found))
    found.sort(key=_source_latest, reverse=True)
    if not found:
        raise GroupOpenError(
            "未找到企业微信账号的 Data\\session.db；已检查 WXWork 根目录：{}".format(
                "、".join(bases) or "无")
        )
    return found


def _remember_data_dir(data_dir):
    path = _selection_file()
    try:
        os.makedirs(path.parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"dataDir": str(data_dir)}, handle, indent=2, ensure_ascii=False)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 群名 -> roomid
# ---------------------------------------------------------------------------

def _lookup_roomids(db_path, name):
    uri = Path(db_path).as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            rows = conn.execute(
                "SELECT name, roomname_remark, id FROM conversation_table WHERE id LIKE 'R:%'"
            ).fetchall()
    except sqlite3.Error:
        # 副本可能仍是 WAL 模式，加 immutable 走只读快照。
        with closing(sqlite3.connect(uri + "&immutable=1", uri=True, timeout=2)) as conn:
            rows = conn.execute(
                "SELECT name, roomname_remark, id FROM conversation_table WHERE id LIKE 'R:%'"
            ).fetchall()

    roomids = []
    for row_name, remark, conversation_id in rows:
        if not conversation_id:
            continue
        if name not in (str(row_name or "").strip(), str(remark or "").strip()):
            continue
        roomid = str(conversation_id)[2:]
        if roomid.isdigit() and roomid not in roomids:
            roomids.append(roomid)
    return roomids


def find_group_roomid(name, data_dir=None, deep_search=False, refresh=False, pid=None):
    """按完整群名查询 roomid，返回 dict(roomid/data_dir/database)。"""
    group_name = str(name or "").strip()
    if not group_name:
        raise GroupOpenError("群名不能为空")
    if re.search(r"[\r\n]", group_name):
        raise GroupOpenError("群名不能包含换行")

    directories = _candidate_data_dirs(data_dir)
    if pid is not None:
        directories = [item for item in directories
                       if int(pid) in _db_owner_pids(os.path.join(item, DB_NAME), {int(pid)})]
        if len(directories) != 1:
            raise GroupOpenError("无法唯一确定当前窗口所属账号")
    explicit = bool(data_dir)
    cold_dirs = set()
    if not explicit:
        # 有密钥缓存的账号先查；未缓存时查询所有正在使用数据库的账号。
        cached, cold = [], []
        for item in directories:
            cache = _account_cache(item)
            (cached if cache["keys"].is_file() else cold).append(item)
        if not deep_search:
            running = {pid for pid, _ in _iter_process_pids()}
            active = [item for item in cold if _db_owner_pids(os.path.join(item, DB_NAME), running)]
            cold = active or cold[:1]
            cold_dirs = set(cold) - set(active)
        directories = cached + cold

    matches = []
    failures = []
    for directory in directories:
        if matches and directory in cold_dirs:
            # 已有命中时不再为其它账号做耗时数秒的内存密钥提取。
            continue
        try:
            db_path = _ensure_chat_database(directory, DB_NAME, refresh=refresh)
            roomids = _lookup_roomids(db_path, group_name)
            for roomid in roomids:
                matches.append({"roomid": roomid, "data_dir": directory, "database": db_path})
        except GroupOpenError as error:
            failures.append("{}：{}".format(directory, error))
        except Exception as error:  # noqa: BLE001 - 单个账号失败不应中断整体
            failures.append("{}：{}".format(directory, error))
        if len(matches) > 1:
            break

    if not matches:
        detail = "；".join(failures) if failures else "目标群可能不在本机会话记录中"
        raise GroupOpenError("未找到完整群名 [{}]。{}".format(group_name, detail))
    if len(matches) > 1:
        choices = "；".join(
            "{} -> R:{}".format(item["data_dir"], item["roomid"]) for item in matches
        )
        if len({item["data_dir"] for item in matches}) > 1:
            raise GroupOpenError(
                "群名 [{}] 在多个账号中重复：{}，请指定 data_dir".format(group_name, choices)
            )
        raise GroupOpenError(
            "群名或备注 [{}] 对应多个会话：{}，请回退页面搜索".format(group_name, choices)
        )
    result = matches[0]
    result["name"] = group_name
    result["link"] = DEEP_LINK.format(result["roomid"])
    if not explicit:
        _remember_data_dir(result["data_dir"])
    return result


# ---------------------------------------------------------------------------
# 打开深链
# ---------------------------------------------------------------------------

def _open_link(link):
    try:
        os.startfile(link)  # noqa: S606 - 仅打开已注册的 wxwork 协议
        return
    except OSError:
        pass
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"wxwork\shell\open\command") as key:
            command = winreg.QueryValueEx(key, "")[0]
    except OSError as error:
        raise GroupOpenError("无法解析 wxwork 协议处理程序：{}".format(error))
    match = re.match(r'^\s*"([^"]+)"\s+"%1"\s*$', command)
    if not match:
        raise GroupOpenError("wxwork 协议命令行格式异常：{}".format(command))
    handler = match.group(1)
    if not os.path.isfile(handler):
        root = os.path.dirname(os.path.dirname(handler))
        candidates = [
            os.path.join(root, version, os.path.basename(handler))
            for version in os.listdir(root) if re.fullmatch(r"\d+(?:\.\d+){3}", version)
            and os.path.isfile(os.path.join(root, version, os.path.basename(handler)))
        ] if os.path.isdir(root) else []
        if len(candidates) != 1:
            raise GroupOpenError("wxwork 协议处理程序不存在：{}；可用版本：{}".format(
                handler, candidates))
        handler = candidates[0]
    subprocess.Popen([handler, link])


def open_link(link):
    """打开一条已解析好的深链（供调用方先查 roomid、再单独打开）。"""
    _open_link(link)


def open_group_chat(name, preview=False, data_dir=None, deep_search=False,
                    refresh=False):
    """按完整群名打开群聊；preview=True 时只解析不打开。"""
    info = find_group_roomid(
        name, data_dir=data_dir, deep_search=deep_search, refresh=refresh
    )
    info["opened"] = False
    if not preview:
        _open_link(info["link"])
        info["opened"] = True
    return info


# ---------------------------------------------------------------------------
# 当前会话消息：使用独立副本，避免影响 roomid 查询所用的 session.db 缓存
# ---------------------------------------------------------------------------

def _chat_source_latest(data_dir, db_name):
    latest = 0.0
    for name in (db_name, db_name + "-wal"):
        try:
            latest = max(latest, os.path.getmtime(os.path.join(data_dir, name)))
        except OSError:
            pass
    return latest


def _chat_database_key(data_dir, db_name, page1, refresh=False):
    path = _account_cache(data_dir)["keys"]
    try:
        with open(path, encoding="utf-8") as handle:
            saved = json.load(handle)
        if os.path.normcase(os.path.abspath(saved.get("_db_dir", ""))) != os.path.normcase(os.path.abspath(data_dir)):
            saved = {}
        key = bytes.fromhex(saved.get(db_name, {}).get("enc_key", ""))
        if not refresh and _verify_key(key, page1):
            return key
    except (OSError, ValueError, TypeError, AttributeError):
        saved = {}
    key = _extract_key(os.path.join(data_dir, db_name))
    saved["_db_dir"] = str(data_dir)
    saved[db_name] = {"enc_key": key.hex(), "salt": "", "size_mb": 0.0}
    os.makedirs(path.parent, exist_ok=True)
    temp = str(path) + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(saved, handle, indent=2, ensure_ascii=False)
    os.replace(temp, path)
    return key


def _wal_checksum(data, endian, checksum=(0, 0)):
    first, second = checksum
    for x, y in struct.iter_unpack(endian + "II", data):
        first = (first + x + second) & 0xffffffff
        second = (second + y + first) & 0xffffffff
    return first, second


def _decrypt_chat_database_with_wal(source, target, key):
    """把已提交的 WAL 帧合入解密副本；企业微信原数据库保持只读。"""
    wal = source + "-wal"
    before = [os.stat(source)]
    try:
        with open(wal, "rb") as fin:
            before.append(os.fstat(fin.fileno()))
            wal_header = fin.read(32)
    except FileNotFoundError:
        wal_header = b""
    temp = target + ".building"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    try:
        _decrypt_database(source, temp, key)
        if len(before) == 2 and before[1].st_size >= 32:
            with open(wal, "rb") as fin:
                header = fin.read(32)
                if header != wal_header:
                    raise _ChatSnapshotChanged("WAL 读取期间发生重置")
                magic, _, page_size = struct.unpack(">III", header[:12])
                if magic not in (0x377f0682, 0x377f0683) or page_size != PAGE_SIZE:
                    raise GroupOpenError("WAL 格式不受支持")
                salt = header[16:24]
                endian = "<" if magic == 0x377f0682 else ">"
                checksum = _wal_checksum(header[:24], endian)
                if checksum != struct.unpack(">II", header[24:32]):
                    raise _ChatSnapshotChanged("WAL 文件头校验失败")
                frames, committed, committed_size = {}, None, None
                # 固定读取上界，允许客户端继续追加；不完整或未提交的尾部留待下次。
                for _ in range((before[1].st_size - 32) // (24 + PAGE_SIZE)):
                    frame = fin.read(24 + PAGE_SIZE)
                    if not frame or len(frame) != 24 + PAGE_SIZE:
                        break
                    page_no, db_size = struct.unpack(">II", frame[:8])
                    if not page_no or frame[8:16] != salt:
                        break
                    checksum = _wal_checksum(frame[:8] + frame[24:], endian, checksum)
                    if checksum != struct.unpack(">II", frame[16:24]):
                        break
                    frames[page_no] = frame[24:]
                    if db_size:
                        committed, committed_size = frames.copy(), db_size
            if committed:
                with open(temp, "r+b") as fout:
                    for page_no, page in committed.items():
                        fout.seek((page_no - 1) * PAGE_SIZE)
                        fout.write(_decrypt_page(key, page, page_no))
                    fout.truncate(committed_size * PAGE_SIZE)
        after = os.stat(source)
        if (before[0].st_size, before[0].st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise _ChatSnapshotChanged("主数据库读取期间发生改写")
        if len(before) == 2:
            try:
                with open(wal, "rb") as fin:
                    if fin.read(32) != wal_header or os.fstat(fin.fileno()).st_size < before[1].st_size:
                        raise _ChatSnapshotChanged("WAL 读取期间发生重置或截断")
            except FileNotFoundError as error:
                raise _ChatSnapshotChanged("WAL 读取期间被移除") from error
        with closing(sqlite3.connect(temp)) as conn:
            if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise GroupOpenError("解密副本完整性校验失败")
        snapshot_time = max(item.st_mtime_ns for item in before)
        os.utime(temp, ns=(snapshot_time, snapshot_time))
        os.replace(temp, target)
    except FileNotFoundError as error:
        raise _ChatSnapshotChanged("数据库或 WAL 读取期间被移除") from error
    finally:
        for path in (temp, temp + ".tmp"):
            if os.path.exists(path):
                os.remove(path)


def _ensure_chat_database(data_dir, db_name, refresh=False):
    if db_name not in ("session.db", "message.db", "user.db", "company.db"):
        raise ValueError("不支持的数据库")
    source = os.path.join(data_dir, db_name)
    cache = _account_cache(data_dir)
    target = str(cache["root"] / "chat" / db_name)
    if not refresh and os.path.isfile(target) and os.path.getmtime(target) >= _chat_source_latest(data_dir, db_name):
        return target
    with open(source, "rb") as handle:
        page1 = handle.read(PAGE_SIZE)
    for attempt in range(2):
        key = _chat_database_key(data_dir, db_name, page1, refresh=refresh or bool(attempt))
        try:
            for snapshot_attempt in range(3):
                try:
                    _decrypt_chat_database_with_wal(source, target, key)
                    return target
                except _ChatSnapshotChanged:
                    if snapshot_attempt == 2:
                        raise
                    time.sleep(0.03)
        except _ChatSnapshotChanged as error:
            raise GroupOpenError("{} 快照读取失败：{}".format(db_name, error)) from error
        except Exception as error:
            if attempt:
                raise GroupOpenError("{} 解密失败：{}".format(db_name, error)) from error
            # 缓存密钥可能过期；重取时不删除 roomid 查询正在使用的密钥。


def _read_varint(data, pos):
    value, shift = 0, 0
    while pos < len(data) and shift < 70:
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
        shift += 7
    raise ValueError("protobuf 整数无效")


def _protobuf_fields(data):
    fields, pos = [], 0
    while pos < len(data):
        tag, pos = _read_varint(data, pos)
        number, wire = tag >> 3, tag & 7
        if not number:
            raise ValueError("protobuf 字段编号无效")
        if wire == 0:
            value, pos = _read_varint(data, pos)
        elif wire == 2:
            length, pos = _read_varint(data, pos)
            value = data[pos:pos + length]
            pos += length
        elif wire in (1, 5):
            length = 8 if wire == 1 else 4
            value = data[pos:pos + length]
            pos += length
        else:
            raise ValueError("不支持的 protobuf 字段类型")
        if pos > len(data) or (wire in (1, 2, 5) and len(value) != length):
            raise ValueError("protobuf 字段不完整")
        fields.append((number, wire, value))
    return fields


def _field_bytes(fields, number):
    return next((value for field, wire, value in fields if field == number and wire == 2), None)


def _field_text(fields, number):
    value = _field_bytes(fields, number)
    return value.decode("utf-8").strip() if value else ""


def _decode_chat_content(content_type, raw, users=None, spaced_ids=None, quote_names=None, extra_content=None):
    """解析已知消息；结构未知时让调用方回退页面元素。"""
    if content_type in (0, 2):
        chunks, kinds = [], []
        for index, (number, wire, segment) in enumerate(_protobuf_fields(bytes(raw or b""))):
            if number != 1 or wire != 2:
                raise ValueError("文本消息结构未知")
            item = _protobuf_fields(segment)
            kind = next((value for field, field_wire, value in item
                         if field == 1 and field_wire == 0), None)
            payload = _field_bytes(item, 2)
            if payload is None:
                raise ValueError("文本消息缺少内容")
            inner = _protobuf_fields(payload)
            if kind == 10:
                # 这是提及对象的元数据。显示名称可能随备注或昵称更新，
                # 正文以实际文本片段为准，不要求两处名称一致。
                continue
            if kind in (0, 3):
                text = _field_bytes(inner, 1)
            elif kind == 5:
                name = _field_bytes(inner, 2)
                user_id = next((value for field, field_wire, value in inner
                                if field == 1 and field_wire == 0), None)
                display = (users or {}).get(user_id) or (name.decode("utf-8").strip() if name else "")
                if not display:
                    text = None
                else:
                    trailing = " " if user_id in (spaced_ids or ()) or (name and name.endswith(b" ")) else ""
                    text = ("@" + display + trailing).encode("utf-8")
            else:
                raise ValueError("文本消息片段类型未知：{}".format(kind))
            if text is None:
                layout = [(field, field_wire, len(value) if isinstance(value, bytes) else value)
                          for field, field_wire, value in inner]
                raise ValueError(
                    "文本消息片段内容缺失：片段序号={} 类型={} 内部字段={} "
                    "片段长度={} 片段前缀(hex)={}".format(
                        index, kind, layout, len(segment), segment[:96].hex()))
            chunks.append(text.decode("utf-8"))
            kinds.append(kind)
        if not chunks:
            raise ValueError("文本消息内容为空")
        for index in range(1, len(chunks) - 1):
            if chunks[index] == " " and kinds[index - 1] == kinds[index + 1] == 5:
                chunks[index] = "  "
        message = "".join(chunks)
        quote = re.fullmatch(r'"([^：\n]+)：?\n(.*?)"\n------\n(.*)', message, re.S)
        if quote:
            body, quoted = quote.group(3), quote.group(2)
            if not body.startswith("\n"):
                body = "\n" + body
            for display in (quote_names or users or {}).values():
                base = display.split("(", 1)[0]
                if display != base:
                    quoted = re.sub(
                        r"@{}(?:（[^）]*）\([^)]*\)|\([^)]*\))?(?=\s|$)".format(re.escape(base)),
                        "@" + display, quoted)
            return {"message_type": "引用", "quote_message_sender": quote.group(1).rstrip("：:") + ":",
                    "quote_message": quoted, "message": body}
        if extra_content:
            try:
                reference = _field_bytes(_protobuf_fields(bytes(extra_content)), 1002)
            except ValueError:
                reference = None
            if reference is not None and not message.rstrip().endswith("引用/回复："):
                message = message.rstrip() + "引用/回复："
        return {"message_type": "消息", "message": message}

    if content_type in (14, 15, 23, 101, 102):
        fields = _protobuf_fields(bytes(raw or b""))
        if content_type == 101 and not (_field_bytes(fields, 3) or _field_bytes(fields, 26)):
            raise ValueError("图片消息结构未知")
        field = 107 if content_type == 23 else 2
        name = _field_bytes(fields, field)
        if name is None and content_type == 23:
            name = _field_bytes(fields, 1)
        if content_type == 102 and (name is None or _field_bytes(fields, 3) is None):
            raise ValueError("文件消息结构未知")
        if content_type in (14, 101):
            return {"message_type": "图片", "message": ""}
        elif content_type == 23:
            duration = next((value for number, wire, value in fields
                             if number == 4 and wire == 0), 0)
            return {"message_type": "视频", "message": "{:02}:{:02}".format(duration // 60, duration % 60)}
        else:
            size = next((value for number, wire, value in fields
                         if number == 4 and wire == 0), 0)
            unit, amount = ("M", size / 1048576) if size >= 1048576 else ("K", size / 1024)
            filename = name.decode("utf-8") if name else ""
            if len(filename) > 40:
                filename = filename[:30] + "..." + filename[-10:]
            return {"message_type": "文件", "message": "{}\n{:.1f}{}".format(filename, amount, unit)}
    if content_type == 13:
        fields = _protobuf_fields(bytes(raw or b""))
        url = _field_bytes(fields, 1)
        label = _field_bytes(fields, 4)
        return {"message_type": "链接卡片", "message": "\n".join(
            part.decode("utf-8") for part in (label, url) if part)}
    if content_type == 1002:
        user_id = bytes(raw or b"").decode("ascii", errors="ignore")
        name = (users or {}).get(int(user_id)) if user_id.isdigit() else None
        return {"message_type": "系统消息", "message": "群成员事件（{}）".format(name) if name else "群成员事件"}
    if content_type == 1022:
        fields = _protobuf_fields(bytes(raw or b""))
        inner = _field_bytes(fields, 1)
        action = _field_bytes(_protobuf_fields(inner), 2) if inner else None
        return {"message_type": "系统消息", "message": action.decode("utf-8") if action else ""}
    if content_type in (1001, 1016):
        return {"message_type": "系统消息", "message": bytes(raw or b"").decode("utf-8")}
    if content_type == 1011:
        return {"message_type": "腾讯会议", "message": "会议通知"}
    if content_type == 1017:
        return {"message_type": "系统消息", "message": bytes(raw or b"").decode("utf-8")}

    fields = _protobuf_fields(bytes(raw or b""))
    if content_type == 22 and fields:
        return {"message_type": "视频", "message": ""}
    elif content_type == 78 and fields:
        return {"message_type": "消息", "message": "小程序"}
    elif content_type == 4:
        title = _field_text(fields, 2)
        if title:
            return {"message_type": "转发消息", "message": "聊天记录：" + title}
    elif content_type == 10:
        title = _field_text(fields, 3)
        if title:
            return {"message_type": "消息", "message": title}
    elif content_type == 31:
        card = _field_bytes(fields, 1)
        title = _field_text(_protobuf_fields(card), 1) if card else ""
        if title:
            return {"message_type": "链接卡片", "message": title}
    elif content_type == 38:
        title, body = _field_text(fields, 1), _field_text(fields, 2)
        if title:
            return {"message_type": "app消息", "message": "\n".join(x for x in (title, body) if x)}
    elif content_type == 80:
        markdown = _field_text(fields, 1)
        if markdown:
            return {"message_type": "Markdown", "message": re.sub(
                r"(?m)^#{1,6} +", "", markdown.replace("\r\n", "\n"))}
    elif content_type == 40:
        status = _field_text(fields, 3)
        if status:
            return {"message_type": "消息", "message": status}
    elif content_type == 41:
        name, company = _field_text(fields, 3), _field_text(fields, 4)
        if name:
            return {"message_type": "消息", "message": "名片 {}{}".format(
                name, "（{}）".format(company) if company else "")}
    elif content_type == 123:
        parts = []
        for number, wire, payload in fields:
            if number != 1 or wire != 2:
                continue
            item = _protobuf_fields(payload)
            kind = next((value for field, field_wire, value in item
                         if field == 5 and field_wire == 0), None)
            if kind == 14 and _field_bytes(item, 103):
                parts.append("")
            elif kind == 2:
                text_data = _field_bytes(item, 101)
                segment = _field_bytes(_protobuf_fields(text_data), 1) if text_data else None
                text_payload = _field_bytes(_protobuf_fields(segment), 2) if segment else None
                text = _field_text(_protobuf_fields(text_payload), 1) if text_payload else ""
                if not text:
                    raise ValueError("组合消息文本缺失")
                parts.append(text)
            else:
                raise ValueError("组合消息片段类型未知：{}".format(kind))
        if parts:
            return {"message_type": "组合消息", "message": "\n".join(part for part in parts if part)}
    elif content_type == 132:
        card = _field_bytes(fields, 6)
        title = _field_text(_protobuf_fields(card), 1) if card else ""
        if title:
            return {"message_type": "app消息", "message": title}
    elif content_type == 501:
        title, body = _field_text(fields, 2), _field_text(fields, 5)
        if title:
            return {"message_type": "app消息", "message": "\n".join(x for x in (title, body) if x)}
    elif content_type == 503:
        if any(number == 4 and wire == 2 for number, wire, _ in fields):
            return {"message_type": "腾讯会议", "message": "会议事件"}
    elif content_type == 529:
        title = _field_text(fields, 2)
        if title:
            return {"message_type": "app消息", "message": title}
    elif content_type in (561, 573):
        title = _field_text(fields, 1)
        if title:
            return {"message_type": "app消息", "message": title}
    elif content_type == 579:
        meeting = _field_bytes(fields, 1)
        title = _field_text(_protobuf_fields(meeting), 4) if meeting else ""
        if title:
            return {"message_type": "腾讯会议", "message": title}
    elif content_type == 1023:
        if any(number == 1 and wire == 0 for number, wire, _ in fields):
            return {"message_type": "系统消息", "message": "群成员事件"}
    elif content_type == 1073:
        action, meeting = _field_text(fields, 2), _field_text(fields, 3)
        if action or meeting:
            return {"message_type": "腾讯会议", "message": (action + meeting).strip()}
    raise ValueError("不支持的消息类型：{}".format(content_type))


def read_current_chat(pid, title, sub_num=0, start_time=None, end_time=None):
    """读取当前窗口账号内与标题唯一匹配的会话消息。"""
    title = str(title or "").strip()
    if not title:
        raise GroupOpenError("当前会话标题为空")
    directories = [item for item in _candidate_data_dirs()
                   if int(pid) in _db_owner_pids(os.path.join(item, "session.db"), {int(pid)})]
    if len(directories) != 1:
        raise GroupOpenError("无法唯一确定当前窗口所属账号")
    data_dir = directories[0]
    session_db = _ensure_chat_database(data_dir, "session.db")
    user_db = _ensure_chat_database(data_dir, "user.db")
    self_id = int(os.path.basename(os.path.dirname(data_dir)))
    users, display_names, quote_names, businesses, user_corps, internal_ids = {}, {}, {}, {}, {}, set()
    with closing(sqlite3.connect(Path(user_db).as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        self_row = conn.execute("SELECT corp_id FROM user_table WHERE id=?", (self_id,)).fetchone()
        self_corp = self_row[0] if self_row else None
        for uid, name, real_name, account, external_corp, corp_id, profile in conn.execute(
            "SELECT id, name, real_name, account, external_corp_name, corp_id, pb_content FROM user_table"
        ):
            uid = int(uid)
            base = real_name or name or account or str(uid)
            users[uid] = base
            user_corps[uid] = corp_id
            businesses[uid] = external_corp or "内部"
            if self_corp is not None and corp_id == self_corp:
                internal_ids.add(uid)
                try:
                    alias = _field_bytes(_protobuf_fields(bytes(profile or b"")), 22)
                    alias = alias.decode("utf-8") if alias else ""
                except (ValueError, UnicodeDecodeError):
                    alias = ""
                quote_names[uid] = "{}({})".format(base, alias) if alias else base
                display_names[uid] = quote_names[uid].replace("\ufe0f", "")
            else:
                display_names[uid] = base
    try:
        company_db = _ensure_chat_database(data_dir, "company.db")
        with closing(sqlite3.connect(Path(company_db).as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            corp_names = {cid: short or name for cid, name, short in conn.execute(
                "SELECT corpany_id, name, short_name FROM external_company_table_v2"
            )}
    except (OSError, sqlite3.Error, GroupOpenError):
        corp_names = {}
    for uid, corp_id in user_corps.items():
        if uid not in internal_ids:
            business = corp_names.get(corp_id) or (
                businesses[uid] if businesses[uid] != "内部" else "外部"
            )
            businesses[uid] = "个微" if business == "微信" else business

    title_without_count = re.sub(r"\s*[（(]\d+[)）]$", "", title).strip()
    matches, summary_matches, member_matches = [], [], []
    with closing(sqlite3.connect(Path(session_db).as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        for cid, name, remark, members in conn.execute(
            "SELECT id, name, roomname_remark, CAST(local_member_info AS BLOB) FROM conversation_table"
        ):
            names = {str(item).strip() for item in (name, remark) if item}
            if cid.startswith("R:") and not names and members:
                # 未命名群的界面成员顺序可能与本地记录不同，完整成员匹配仅作兜底。
                try:
                    member_ids = [next(value for field, wire, value in _protobuf_fields(item)
                                       if field == 1 and wire == 0)
                                  for number, wire, item in _protobuf_fields(bytes(members))
                                  if number == 1 and wire == 2]
                    if member_ids and all(uid in users for uid in member_ids):
                        member_titles = [users[uid] for uid in member_ids]
                        names.add("、".join(member_titles))
                        if (all("、" not in item for item in member_titles)
                                and sorted(title_without_count.split("、")) == sorted(member_titles)):
                            member_matches.append(cid)
                except (ValueError, StopIteration):
                    pass
            if cid.startswith("S:"):
                ids = [int(item) for item in re.findall(r"\d+", cid[2:])]
                others = [item for item in ids if item != self_id]
                names.update(users[item] for item in (others or ids) if item in users)
                names.update(display_names[item] for item in (others or ids) if item in display_names)
                for uid in others or ids:
                    corp_name = corp_names.get(user_corps.get(uid))
                    if uid in users and corp_name:
                        names.add("{}@{}".format(users[uid], corp_name))
            elif cid.startswith("M:"):
                uid = cid[2:]
                if uid.isdigit() and int(uid) in users:
                    uid = int(uid)
                    names.add(users[uid])
                    corp_name = corp_names.get(user_corps.get(uid))
                    if corp_name:
                        names.add("{}@{}".format(users[uid], corp_name))
            if title in names or (cid.startswith("R:") and title_without_count in names):
                matches.append(cid)
            elif any(title.startswith(item + " ") for item in names):
                # 会话列表 UIA 可能返回“名称 + 消息预览 + 日期”。
                summary_matches.append(cid)
        if not matches:
            matches = summary_matches or member_matches
        if len(matches) != 1:
            raise GroupOpenError("当前会话标题未能唯一匹配数据库会话（匹配 {} 个）".format(len(matches)))
        cid = matches[0]
        member_names = {int(uid): nick for uid, nick in conn.execute(
            "SELECT user_id, nick_name FROM conversation_user_table WHERE conversation_id=?", (cid,)
        ) if nick}
    mention_names = {**display_names, **member_names}

    message_db = _ensure_chat_database(data_dir, "message.db")
    lower = int(datetime.datetime.fromisoformat(start_time).timestamp()) if start_time else None
    upper = int(datetime.datetime.fromisoformat(end_time).timestamp()) if end_time else None
    limit = int(sub_num or 0)
    if limit < 0:
        raise ValueError("sub_num 不能为负数")
    rows = []
    with closing(sqlite3.connect(Path(message_db).as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables.intersection(("message_table", "message_small_table", "kf_message_tableV1")):
            raise GroupOpenError("数据库中未找到消息表")
        for table in ("message_table", "message_small_table", "kf_message_tableV1"):
            if table not in tables:
                continue
            # MAIL 的话题创建和 FILEASSIST 的空初始化记录没有可显示的正文。
            where, params = ["conversation_id=?", "content_type NOT IN (1002, 1011, 1988, 2101)"], [cid]
            if lower is not None:
                where.append("send_time>=?")
                params.append(lower)
            if upper is not None:
                where.append("send_time<=?")
                params.append(upper)
            query = ("SELECT message_id, server_id, sequence, sender_id, "
                     "content_type, send_time, content, CAST(extra_content AS BLOB) "
                     "FROM \"{}\" WHERE {} ORDER BY send_time DESC, server_id DESC, sequence DESC, message_id DESC".format(
                         table, " AND ".join(where)))
            if limit and lower is None and upper is None:
                query += " LIMIT ?"
                params.append(limit)
            rows.extend(conn.execute(query, params))
    if not rows:
        return []
    rows.sort(key=lambda row: (int(row[5] or 0), int(row[1] or row[2] or 0),
                               int(row[2] or 0), int(row[0] or 0)))
    seen, result = set(), []
    for mid, server_id, sequence, sender_id, content_type, send_time, content, extra_content in rows:
        identity = (int(server_id or 0), int(mid or 0), int(sequence or 0))
        if identity in seen:
            continue
        seen.add(identity)
        sender_id = int(sender_id or 0)
        msg_type = int(content_type or 0)
        sent_at = datetime.datetime.fromtimestamp(int(send_time))
        record = {
            "sender": member_names.get(sender_id) or display_names.get(sender_id) or users.get(sender_id) or str(sender_id or "系统"),
            "business": "自己" if sender_id == self_id else businesses.get(sender_id, "内部"),
            "sender_time": "{}-{}-{} {:02}:{:02}:{:02}".format(
                sent_at.year, sent_at.month, sent_at.day,
                sent_at.hour, sent_at.minute, sent_at.second),
        }
        try:
            record.update(_decode_chat_content(
                msg_type, content, mention_names, {self_id}, quote_names, extra_content))
        except ValueError as error:
            raise ValueError(
                "{}；消息ID={} 服务器ID={} 序列={} 类型={} 时间={} 正文长度={}".format(
                    error, mid, server_id, sequence, msg_type, sent_at, len(content or b""))) from error
        record["message"] = record["message"].replace("👉", "[右]")
        result.append(record)
    return result[-limit:] if limit and lower is None and upper is None else result
