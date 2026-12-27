"""Send leftover files to the Windows Recycle Bin.

On a local fixed drive, Cleanup uses the Recycle Bin and never falls back
to a permanent delete. A path that cannot be recycled stays where it is.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

log = logging.getLogger("rummagarr")

RECYCLE_UNAVAILABLE = "Recycle Bin not available here"
RECYCLE_UNVERIFIED = "could not verify in Recycle Bin"
MAX_PATH_CHARS = 259
DRIVE_FIXED = 3
FOF_ALLOWUNDO = 0x40
FOFX_RECYCLEONDELETE = 0x00080000
FOFX_EARLYFAILURE = 0x00100000
COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
S_OK = 0
TOKEN_QUERY = 0x0008
TokenUser = 1

# IFileOperation / IShellItem
_CLSID_FileOperation = "{3AD05575-8857-4850-9277-11B85BDB8E09}"
_IID_IFileOperation = "{947AAB5F-0A5C-4C13-B4D6-4BF7836FC9F8}"
_IID_IShellItem = "{43826D1E-E718-42EE-BC55-A1E261C37BFE}"


class RecycleError(RuntimeError):
    """The file was not sent to the Recycle Bin."""


def recycle_unavailable_message() -> str:
    return RECYCLE_UNAVAILABLE


def _is_windows() -> bool:
    return os.name == "nt" and sys.platform == "win32"


def _norm_text(path: str | Path) -> str:
    return str(path).replace("/", "\\")


def is_unc_path(path: str | Path) -> bool:
    text = _norm_text(path).strip()
    folded = text.casefold()
    if folded.startswith("\\\\?\\unc\\"):
        return True
    if folded.startswith("\\\\"):
        return True
    if text.startswith("//"):
        return True
    return False


def path_too_long(path: str | Path) -> bool:
    return len(str(path)) > MAX_PATH_CHARS


def _has_dotdot(path: Path) -> bool:
    return any(part == ".." for part in path.parts)


def _is_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if os.name == "nt":
        try:
            import stat as statmod

            st = path.lstat()
            attrs = getattr(st, "st_file_attributes", 0)
            reparse = getattr(statmod, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            if attrs & reparse:
                return True
        except OSError:
            return True
    return False


def contained_in_root(root: Path, target: Path) -> bool:
    """True when target's real path stays strictly inside root.

    Symlinks and junctions are not followed out of the root. A target that
    is itself a link is refused.
    """
    try:
        root = Path(root)
        target = Path(target)
    except TypeError:
        return False
    if is_unc_path(root) or is_unc_path(target):
        return False
    if _has_dotdot(root) or _has_dotdot(target):
        return False
    try:
        if _is_reparse(root):
            return False
        current = Path(os.path.abspath(target))
        root_abs = Path(os.path.abspath(root))
        # Walk from the target up to the root without following links.
        seen: set[str] = set()
        while True:
            key = str(current)
            if key in seen:
                return False
            seen.add(key)
            if current.exists() and _is_reparse(current):
                return False
            if current == root_abs:
                break
            parent = current.parent
            if parent == current:
                return False
            current = parent
        root_real = Path(os.path.realpath(root))
        target_real = Path(os.path.realpath(target))
        root_abs = Path(os.path.abspath(root))
        target_abs = Path(os.path.abspath(target))
    except OSError:
        return False
    if target_real == root_real or target_abs == root_abs:
        return False
    try:
        target_real.relative_to(root_real)
        target_abs.relative_to(root_abs)
    except ValueError:
        return False
    return True


def _volume_root_for(path: Path) -> str:
    """Mount point for path. GetVolumePathNameW runs before the volume GUID lookup."""
    if not _is_windows():
        return str(Path(path).anchor or path)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    GetVolumePathNameW = kernel32.GetVolumePathNameW
    GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    GetVolumePathNameW.restype = wintypes.BOOL
    buf = ctypes.create_unicode_buffer(261)
    if not GetVolumePathNameW(str(path), buf, 261):
        raise RecycleError(RECYCLE_UNAVAILABLE)
    return buf.value


def volume_guid_for(path: Path) -> str:
    mount = _volume_root_for(path)
    if not _is_windows():
        return mount
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    GetVolumeNameForVolumeMountPointW = kernel32.GetVolumeNameForVolumeMountPointW
    GetVolumeNameForVolumeMountPointW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    GetVolumeNameForVolumeMountPointW.restype = wintypes.BOOL
    buf = ctypes.create_unicode_buffer(261)
    name = mount if mount.endswith("\\") else mount + "\\"
    if not GetVolumeNameForVolumeMountPointW(name, buf, 261):
        raise RecycleError(RECYCLE_UNAVAILABLE)
    return buf.value


def drive_type_for(path: Path) -> int:
    if not _is_windows():
        return 0
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    GetDriveTypeW = kernel32.GetDriveTypeW
    GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    GetDriveTypeW.restype = wintypes.UINT
    mount = _volume_root_for(path)
    name = mount if mount.endswith("\\") else mount + "\\"
    return int(GetDriveTypeW(name))


def _read_reg_dword(hive, key: str, name: str):
    import winreg

    try:
        with winreg.OpenKey(hive, key) as handle:
            value, kind = winreg.QueryValueEx(handle, name)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RecycleError(RECYCLE_UNAVAILABLE) from exc
    if kind not in {winreg.REG_DWORD, winreg.REG_QWORD, winreg.REG_SZ}:
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def recycle_bin_disabled(volume_guid: str = "") -> bool:
    """True when Windows will not keep deleted files in the Recycle Bin."""
    if not _is_windows():
        return True
    import winreg

    policy_keys = (
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"),
    )
    try:
        for hive, key in policy_keys:
            flag = _read_reg_dword(hive, key, "NoRecycleFiles")
            if flag:
                return True
        bitbucket = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket"
        nuke = _read_reg_dword(winreg.HKEY_CURRENT_USER, bitbucket, "NukeOnDelete")
        if nuke:
            return True
        capacity = _read_reg_dword(winreg.HKEY_CURRENT_USER, bitbucket, "MaxCapacity")
        if capacity == 0:
            return True
        guid = _volume_guid_token(volume_guid)
        if guid:
            volume_key = bitbucket + "\\Volume\\" + guid
            volume_nuke = _read_reg_dword(winreg.HKEY_CURRENT_USER, volume_key, "NukeOnDelete")
            if volume_nuke:
                return True
            volume_cap = _read_reg_dword(winreg.HKEY_CURRENT_USER, volume_key, "MaxCapacity")
            if volume_cap == 0:
                return True
    except RecycleError:
        raise
    except OSError as exc:
        raise RecycleError(RECYCLE_UNAVAILABLE) from exc
    return False


def _volume_guid_token(volume_guid: str) -> str:
    text = (volume_guid or "").strip().rstrip("\\")
    if not text:
        return ""
    start = text.find("{")
    end = text.find("}", start + 1)
    if start >= 0 and end > start:
        return text[start : end + 1]
    return text


def current_user_sid() -> str:
    if not _is_windows():
        raise RecycleError(RECYCLE_UNAVAILABLE)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    OpenProcessToken = advapi32.OpenProcessToken
    OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    OpenProcessToken.restype = wintypes.BOOL
    GetTokenInformation = advapi32.GetTokenInformation
    ConvertSidToStringSidW = advapi32.ConvertSidToStringSidW
    ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    token = wintypes.HANDLE()
    if not OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise RecycleError(RECYCLE_UNAVAILABLE)
    try:
        needed = wintypes.DWORD(0)
        GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not GetTokenInformation(token, TokenUser, buf, needed, ctypes.byref(needed)):
            raise RecycleError(RECYCLE_UNAVAILABLE)
        sid_ptr = ctypes.c_void_p.from_buffer(buf).value
        out = wintypes.LPWSTR()
        if not ConvertSidToStringSidW(sid_ptr, ctypes.byref(out)):
            raise RecycleError(RECYCLE_UNAVAILABLE)
        try:
            return str(out.value or "")
        finally:
            kernel32.LocalFree(out)
    finally:
        kernel32.CloseHandle(token)


def recycle_bin_available(root: Path) -> bool:
    """True when this complete folder can send files to the Recycle Bin."""
    try:
        recycle_precheck(Path(root), None)
        return True
    except RecycleError:
        return False
    except Exception:
        log.exception("Could not check Recycle Bin availability")
        return False


def recycle_precheck(root: Path, targets: list[Path] | None = None) -> None:
    """Refuse when the Recycle Bin cannot be used. Raises RecycleError."""
    root = Path(root)
    if not _is_windows():
        raise RecycleError(RECYCLE_UNAVAILABLE)
    if is_unc_path(root):
        raise RecycleError(RECYCLE_UNAVAILABLE)
    if path_too_long(root):
        raise RecycleError(RECYCLE_UNAVAILABLE)
    try:
        dtype = drive_type_for(root)
    except RecycleError:
        raise
    except Exception as exc:
        raise RecycleError(RECYCLE_UNAVAILABLE) from exc
    if dtype != DRIVE_FIXED:
        raise RecycleError(RECYCLE_UNAVAILABLE)
    try:
        guid = volume_guid_for(root)
    except RecycleError:
        raise
    except Exception as exc:
        raise RecycleError(RECYCLE_UNAVAILABLE) from exc
    try:
        disabled = recycle_bin_disabled(guid)
    except RecycleError:
        raise
    except Exception as exc:
        raise RecycleError(RECYCLE_UNAVAILABLE) from exc
    if disabled:
        raise RecycleError(RECYCLE_UNAVAILABLE)
    root_guid = guid.casefold()
    for target in targets or []:
        target = Path(target)
        if is_unc_path(target) or path_too_long(target):
            raise RecycleError(RECYCLE_UNAVAILABLE)
        if not contained_in_root(root, target):
            raise RecycleError(RECYCLE_UNAVAILABLE)
        try:
            other = volume_guid_for(target)
        except Exception as exc:
            raise RecycleError(RECYCLE_UNAVAILABLE) from exc
        if other.casefold() != root_guid:
            raise RecycleError(RECYCLE_UNAVAILABLE)
        if drive_type_for(target) != DRIVE_FIXED:
            raise RecycleError(RECYCLE_UNAVAILABLE)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]


def _guid(text: str) -> _GUID:
    guid = _GUID()
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    hr = ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(guid))
    if hr != S_OK:
        raise RecycleError(RECYCLE_UNAVAILABLE)
    return guid


def _com_method(ptr, index, restype, *argtypes):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    func = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(func)


def _release(ptr) -> None:
    if not ptr:
        return
    release = _com_method(ptr, 2, ctypes.c_ulong)
    release(ptr)


def _shell_item(path: Path):
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    SHCreateItemFromParsingName = shell32.SHCreateItemFromParsingName
    SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    SHCreateItemFromParsingName.restype = ctypes.HRESULT
    item = ctypes.c_void_p()
    iid = _guid(_IID_IShellItem)
    hr = SHCreateItemFromParsingName(str(path), None, ctypes.byref(iid), ctypes.byref(item))
    if hr != S_OK or not item:
        raise RecycleError(RECYCLE_UNAVAILABLE)
    return item


def _ifile_operation_recycle(path: Path) -> None:
    """Recycle one path with IFileOperation. Never falls back to a permanent delete."""
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.HRESULT
    hr_init = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    initialized = hr_init in {S_OK, 1}  # S_OK or S_FALSE
    operation = ctypes.c_void_p()
    item = None
    try:
        clsid = _guid(_CLSID_FileOperation)
        iid = _guid(_IID_IFileOperation)
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.HRESULT
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(iid),
            ctypes.byref(operation),
        )
        if hr != S_OK or not operation:
            raise RecycleError(RECYCLE_UNAVAILABLE)
        set_flags = _com_method(operation, 5, ctypes.HRESULT, wintypes.DWORD)
        flags = FOFX_RECYCLEONDELETE | FOF_ALLOWUNDO | FOFX_EARLYFAILURE
        if set_flags(operation, flags) != S_OK:
            raise RecycleError(RECYCLE_UNAVAILABLE)
        item = _shell_item(path)
        delete_item = _com_method(operation, 18, ctypes.HRESULT, ctypes.c_void_p, ctypes.c_void_p)
        if delete_item(operation, item, None) != S_OK:
            raise RecycleError(RECYCLE_UNAVAILABLE)
        perform = _com_method(operation, 21, ctypes.HRESULT)
        if perform(operation) != S_OK:
            raise RecycleError(RECYCLE_UNAVAILABLE)
        aborted = wintypes.BOOL()
        get_aborted = _com_method(operation, 22, ctypes.HRESULT, ctypes.POINTER(wintypes.BOOL))
        if get_aborted(operation, ctypes.byref(aborted)) != S_OK or aborted.value:
            raise RecycleError(RECYCLE_UNAVAILABLE)
    finally:
        if item:
            _release(item)
        if operation:
            _release(operation)
        if initialized:
            ole32.CoUninitialize()


def _recycle_bin_dir(root: Path, sid: str) -> Path:
    mount = Path(_volume_root_for(root))
    return mount / "$Recycle.Bin" / sid


def _read_i_record(info_path: Path) -> tuple[str, int]:
    """Original path and deletion FILETIME from a Recycle Bin $I file."""
    data = info_path.read_bytes()
    if len(data) < 24:
        raise RecycleError(RECYCLE_UNVERIFIED)
    version = int.from_bytes(data[0:8], "little")
    deleted = int.from_bytes(data[16:24], "little")
    if version >= 2:
        if len(data) < 28:
            raise RecycleError(RECYCLE_UNVERIFIED)
        chars = int.from_bytes(data[24:28], "little")
        raw = data[28 : 28 + chars * 2]
        return raw.decode("utf-16le", errors="strict").rstrip("\x00"), deleted
    raw = data[24:]
    return raw.decode("utf-16le", errors="ignore").split("\x00", 1)[0], deleted


def _read_i_original_path(info_path: Path) -> str:
    path, _deleted = _read_i_record(info_path)
    return path


def filetime_to_unix(filetime: int) -> float:
    return (int(filetime) / 10_000_000) - 11_644_473_600


def _i_matches(entry: Path, wanted: str, *, now: float | None = None, max_age: float = 300.0) -> bool:
    name = entry.name
    if not name.startswith("$I") and not name.startswith("$i"):
        return False
    try:
        recorded, deleted = _read_i_record(entry)
    except (OSError, RecycleError, UnicodeError):
        return False
    if _norm_text(recorded).casefold() != wanted:
        return False
    if now is None:
        return True
    try:
        stamp = filetime_to_unix(deleted)
    except (OverflowError, ValueError, OSError):
        return False
    return abs(now - stamp) <= max_age


def _scan_i_folder(folder: Path, wanted: str, *, now: float | None = None) -> bool:
    try:
        entries = list(folder.iterdir())
    except OSError:
        return False
    for entry in entries:
        if _i_matches(entry, wanted, now=now):
            return True
    return False


def find_in_recycle_bin(original: Path, root: Path, *, sid: str | None = None, now: float | None = None) -> bool:
    """True when $Recycle.Bin holds an $I record for this original path."""
    sid = sid or current_user_sid()
    wanted = _norm_text(original).casefold()
    folder = _recycle_bin_dir(root, sid)
    stamp = time.time() if now is None else now
    if _scan_i_folder(folder, wanted, now=stamp):
        return True
    mount = Path(_volume_root_for(root))
    recycle_root = mount / "$Recycle.Bin"
    try:
        others = list(recycle_root.iterdir())
    except OSError as exc:
        raise RecycleError(RECYCLE_UNVERIFIED) from exc
    for other in others:
        if not other.is_dir():
            continue
        if other.name.casefold() == sid.casefold():
            continue
        if _scan_i_folder(other, wanted, now=stamp):
            return True
    return False


def verify_recycled(original: Path, root: Path, *, attempts: int = 8, delay: float = 0.05) -> None:
    """Fail closed unless the file left its path and showed up in the Recycle Bin."""
    original = Path(original)
    last_error: Exception | None = None
    for _ in range(max(1, attempts)):
        try:
            gone = not original.exists()
            found = find_in_recycle_bin(original, root)
            if gone and found:
                return
        except RecycleError as exc:
            last_error = exc
        except OSError as exc:
            last_error = exc
        time.sleep(delay)
    raise RecycleError(RECYCLE_UNVERIFIED) from last_error


def recycle_file(path: Path, root: Path) -> None:
    """Send one file to the Recycle Bin after the volume and registry checks."""
    path = Path(path)
    root = Path(root)
    recycle_precheck(root, [path])
    if not path.is_file() or path.is_symlink():
        raise RecycleError(RECYCLE_UNAVAILABLE)
    _ifile_operation_recycle(path)
    verify_recycled(path, root)
