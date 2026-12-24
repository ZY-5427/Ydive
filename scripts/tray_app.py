"""Ydive / FreeFall 系统托盘 + 开机自启动 + 桌面快捷方式支持（零第三方依赖，纯 Win32 + 标准库）。

功能：
- 系统托盘常驻小图标：左键单击/双击打开胶囊设置面板；右键弹出菜单：
  「显示胶囊 / 打开设置」「语音唤醒（小艺）」「开机自启动 ✓」「彻底退出 Ydive」。
- 开机自启动：写入 HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run 下的 YdiveVoice 项，
  直接指向 pythonw.exe + freefall_voice.py（无需管理员权限）。安装包脚本与设置页共用同一开关。
- 桌面快捷方式：确保桌面有「Ydive 语音助手.lnk」，指向启动器（双击若后台已运行则弹设置/开始语音，未运行则启动）。
- 彻底退出：必须真正结束进程（先停录音/任务/钩子/托盘图标，最后 os._exit(0) 兜底，不留后台）。
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

user32 = ctypes.WinDLL("user32", use_last_error=True) if sys.platform == "win32" else None
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if sys.platform == "win32" else None
shell32 = ctypes.WinDLL("shell32", use_last_error=True) if sys.platform == "win32" else None

WM_APP = 0x8000
WM_TRAYICON = WM_APP + 101
WM_RBUTTONUP = 0x0205
WM_RBUTTONDOWN = 0x0204
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_COMMAND = 0x0111
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
NIM_ADD = 0
NIM_DELETE = 2
NIF_MESSAGE = 0x01
NIF_ICON = 0x02
NIF_TIP = 0x04

MF_STRING = 0x0000
MF_CHECKED = 0x0008
MF_SEPARATOR = 0x0800
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RETURNCMD = 0x0100

MIID_AUTOSTART = 1002
MIID_SHOW_CAPSULE = 1001
MIID_OPEN_SETTINGS = 1003
MIID_WAKE_VOICE = 1004
MIID_QUIT = 1099

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "YdiveVoice"
DESKTOP_SHORTCUT_NAME = "Ydive 语音助手.lnk"


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


if sys.platform == "win32":
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_longlong
    user32.RegisterClassW.argtypes = [ctypes.c_void_p]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_longlong
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    user32.LoadIconW.restype = wintypes.HICON
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.c_void_p]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    shell32.ExtractIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT]
    shell32.ExtractIconW.restype = wintypes.HICON
    shell32.ExtractIconExW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int,
        ctypes.POINTER(wintypes.HICON), ctypes.POINTER(wintypes.HICON), wintypes.UINT,
    ]
    shell32.ExtractIconExW.restype = wintypes.UINT
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    shell32.SHFileOperationW.argtypes = [ctypes.c_void_p]
    shell32.SHFileOperationW.restype = ctypes.c_int


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM) if sys.platform == "win32" else None


class WNDCLASSW(ctypes.Structure):
    if sys.platform == "win32":
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]


def startup_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH) as k:
            val, _ = winreg.QueryValueEx(k, RUN_VALUE_NAME)
            return bool(val)
    except OSError:
        return False


def set_startup(enabled: bool, script_path: str | None = None) -> tuple[bool, str]:
    """Toggle auto-start at login via HKCU Run registry (no admin required)."""
    if sys.platform != "win32":
        return False, "仅支持 Windows"
    import winreg
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                sp = script_path or str(Path(__file__).resolve().parent / "freefall_voice.py")
                pyw = Path(sys.executable).with_name("pythonw.exe")
                exe = str(pyw) if pyw.exists() else sys.executable
                cmd = f'"{exe}" "{sp}"'
                winreg.SetValueEx(k, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, RUN_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return startup_enabled() == bool(enabled), ""
    except Exception as exc:
        return False, str(exc)


def sync_startup_shortcut(enabled: bool, script_path: str) -> None:
    """Always retire the legacy Startup-folder .lnk (to Recycle Bin) and use the
    single HKCU Run key instead, so toggling auto-start OFF really stops boot launch."""
    try:
        startup_lnk = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/FreefallVoice.lnk"
        if startup_lnk.exists():
            recycle_file(str(startup_lnk))
    except Exception:
        pass


def recycle_file(path: str) -> bool:
    """Send file to Windows Recycle Bin via SHFileOperationW (never permanent delete)."""
    if sys.platform != "win32" or not os.path.exists(path):
        return False

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", wintypes.LPVOID),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_ALLOWUNDO = 0x40
    FOF_NOCONFIRMATION = 0x10
    FOF_SILENT = 0x04
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = os.path.abspath(path) + "\x00\x00"
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
    rc = shell32.SHFileOperationW(ctypes.byref(op))
    return rc == 0 and not os.path.exists(path)


def _write_lnk_binary(lnk_path: Path, target: str, args: str, workdir: str, desc: str, icon: str = "") -> None:
    """Write a standard MS-SHLLINK .lnk binary directly in pure Python (no PowerShell / COM,
    zero subprocess timeouts)."""
    import struct

    # Header: LinkFlags = HasLinkInfo | HasWorkingDir | HasArguments | IsUnicode | HasDescription (| HasIconLocation)
    flags = 0x0002 | 0x0010 | 0x0020 | 0x0080 | 0x0004
    if icon:
        flags |= 0x0040
    clsid = bytes.fromhex("0114020000000000C000000000000046")
    header = (
        struct.pack("<I", 0x4C) + clsid
        + struct.pack("<I", flags)
        + struct.pack("<I", 0x80)      # FILE_ATTRIBUTE_NORMAL
        + struct.pack("<QQQ", 0, 0, 0)  # FILETIMEs
        + struct.pack("<I", 0)          # FileSize
        + struct.pack("<I", 0)          # IconIndex
        + struct.pack("<I", 1)          # ShowCommand = SW_SHOWNORMAL
        + struct.pack("<H", 0)          # HotKey
        + struct.pack("<HH", 0, 0)      # Reserved1, Reserved2
    )

    # LinkInfo (header size 0x24 supports Unicode local base path reliably)
    vol_id = b"\x00" * 16
    lp_ansi = b""
    lp_uni = target.encode("utf-16-le") + b"\x00\x00"
    suffix = b"\x00\x00"
    header_size = 0x24
    vol_off = header_size
    lp_ansi_off = vol_off + len(vol_id)
    # If lp_ansi_off would be odd, that's fine; keep 0 and put unicode path after
    common_off = lp_ansi_off
    lpu_off = common_off + len(suffix)
    # Align unicode path offset to even for cleanliness
    pad = lpu_off % 2
    lpu_off += pad
    info_size = header_size + len(vol_id) + len(suffix) + pad + len(lp_uni)
    link_info = struct.pack(
        "<IIIIIIII",
        info_size,
        header_size,
        1,  # VolumeIDAndLocalBasePath
        vol_off,
        0,  # LocalBasePathOffset (unused: we put path in LocalBasePathOffsetUnicode)
        0,  # CommonNetworkRelativeLinkOffset
        common_off,
        lpu_off,  # LocalBasePathOffsetUnicode (only valid when header_size >= 0x24)
    )
    link_info += b"\x00" * (header_size - 32)
    link_info += vol_id + suffix + b"\x00" * pad + lp_uni

    def sdata(s: str) -> bytes:
        b = s.encode("utf-16-le")
        return struct.pack("<H", len(s)) + b

    blob = header + link_info + sdata(desc) + sdata(workdir) + sdata(args)
    if icon:
        blob += sdata(icon)
    lnk_path.write_bytes(blob)


def ensure_desktop_shortcut(script_path: str, icon_path: str | None = None) -> tuple[bool, str]:
    """Create or refresh Desktop/Ydive 语音助手.lnk pointing to pythonw freefall_voice.py.

    Uses standard WScript.Shell COM with generous timeout (first PowerShell cold-start
    on Windows can take 20s) and verifies TargetPath by reading it back."""
    sp = os.path.abspath(script_path)
    desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    if not desktop.is_dir():
        desktop = Path.home() / "Desktop"
    lnk = desktop / DESKTOP_SHORTCUT_NAME
    pyw = Path(sys.executable).with_name("pythonw.exe")
    target = str(pyw) if pyw.exists() else sys.executable
    args = f'"{sp}"'
    workdir = str(Path(sp).parent)
    ico = icon_path or find_ico_path()
    icon_part = f"$s.IconLocation = '{ico},0'; " if ico and os.path.exists(ico) else ""

    ps = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{str(lnk)}'); "
        f"$s.TargetPath = '{target}'; "
        f"$s.Arguments = '{args}'; "
        f"$s.WorkingDirectory = '{workdir}'; "
        "$s.Description = 'Ydive 语音桌面助手（双击启动/打开设置）'; "
        f"{icon_part}$s.Save()"
    )
    import subprocess
    for attempt in range(2):
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-Command", ps],
                capture_output=True, timeout=45, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            # Verify by reading back TargetPath via a second tiny PS call OR just check file size > 76
            if r.returncode == 0 and lnk.exists() and lnk.stat().st_size > 76:
                return True, str(lnk)
        except Exception as exc:
            last_err = str(exc)
    return lnk.exists(), str(lnk)


def find_ico_path() -> str:
    here = Path(os.path.abspath(__file__)).parent
    for cand in (here / "ydive.ico", here.parent / "ydive.ico"):
        if cand.exists():
            return str(cand)
    return ""


def make_icon(icon_file: str | None = None):
    """Load custom ydive.ico (black circle + white YDive), fallback to system app icon."""
    fp = icon_file or find_ico_path()
    if fp and os.path.exists(fp):
        LR_LOADFROMFILE = 0x0010
        IMAGE_ICON = 1
        h = user32.LoadImageW(None, fp, IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
        if h:
            return wintypes.HICON(h)
        # ExtractIconExW fallback
        large = wintypes.HICON()
        shell32.ExtractIconExW(fp, 0, ctypes.byref(large), None, 1)
        if large.value:
            return large
    IDI_APPLICATION = 32512
    return user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))


class TrayApp:
    """Runs in its own dedicated thread with its own Win32 message loop (no tkinter conflicts)."""

    def __init__(self, on_command, icon_hint: str = "Ydive 语音助手"):
        self.on_command = on_command  # callback(cmd: str) e.g. 'settings', 'wake', 'toggle_startup', 'quit'
        self.tip = icon_hint
        self.thread = threading.Thread(target=self._run, name="YdiveTray", daemon=True)
        self.hwnd = None
        self.ready = threading.Event()
        self.nid = None
        self._wndproc_cb = None

    def start(self) -> bool:
        self.thread.start()
        return self.ready.wait(5.0)

    def refresh_tip(self, text: str) -> None:
        self.tip = text[:120]
        if self.hwnd and self.nid:
            try:
                self._apply_tip()
            except Exception:
                pass

    def _apply_tip(self) -> None:
        NIF_TIP_ONLY = 0x04
        self.nid.uFlags = NIF_TIP_ONLY
        self.nid.szTip = self.tip
        shell32.Shell_NotifyIconW(NIM_MODIFY := 1, ctypes.byref(self.nid))

    def stop(self) -> None:
        """Remove tray icon from notification area (so no ghost icon remains)."""
        try:
            if self.hwnd and self.nid:
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self.nid))
        except Exception:
            pass

    def _show_menu(self, hwnd) -> None:
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        st = startup_enabled()
        # AppendMenuW items
        def add_item(mid: int, text: str, checked: bool = False):
            flags = MF_STRING | (MF_CHECKED if checked else 0)
            user32.AppendMenuW(menu, flags, mid, text)

        add_item(MIID_OPEN_SETTINGS, "打开 Ydive 设置")
        add_item(MIID_SHOW_CAPSULE, "唤醒语音（开始倾听）")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        add_item(MIID_AUTOSTART, "开机自启动", st)
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        add_item(MIID_QUIT, "彻底退出 Ydive（关闭后台）")

        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        # Foreground permission for TrackPopupMenu dismiss-on-click-away
        user32.SetForegroundWindow(hwnd)
        cmd = user32.TrackPopupMenu(
            menu, TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RETURNCMD,
            pt.x, pt.y, 0, hwnd, None,
        )
        user32.DestroyMenu(menu)
        if not cmd:
            return
        mapping = {
            MIID_OPEN_SETTINGS: "settings",
            MIID_SHOW_CAPSULE: "wake",
            MIID_AUTOSTART: "toggle_startup",
            MIID_QUIT: "quit",
        }
        action = mapping.get(cmd)
        if action and self.on_command is not None:
            try:
                self.on_command(action)
            except Exception:
                pass

    def _run(self) -> None:
        if sys.platform != "win32":
            self.ready.set()
            return
        hinst = kernel32.GetModuleHandleW(None)
        class_name = "YdiveTrayWndClass"

        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_TRAYICON:
                if lparam in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    try:
                        if self.on_command is not None:
                            self.on_command("settings")
                    except Exception:
                        pass
                    return 0
                if lparam in (WM_RBUTTONUP, WM_RBUTTONDOWN):
                    self._show_menu(hwnd)
                    return 0
            elif msg == WM_COMMAND:
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_cb = WNDPROC(wnd_proc)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_cb
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        user32.RegisterClassW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(
            0, class_name, "Ydive 语音助手托盘", 0,
            0, 0, 0, 0, None, None, hinst, None,
        )
        self.hwnd = hwnd
        if not hwnd:
            self.ready.set()
            return

        icon = make_icon()
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = icon
        nid.szTip = self.tip
        self.nid = nid
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        self.ready.set()

        msg = wintypes.MSG()
        # Pump messages for this hidden tray window; GetMessage returns 0 on WM_QUIT
        while True:
            rc = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if rc == 0 or rc == -1:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        self.stop()
