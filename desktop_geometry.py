"""Work-area sizing and absolute positioning for TrialFleet windows."""
import os
from typing import NamedTuple


class Rect(NamedTuple):
    x: int
    y: int
    width: int
    height: int

    @property
    def right(self):
        return self.x + self.width

    @property
    def bottom(self):
        return self.y + self.height

    def intersect(self, other):
        left, top = max(self.x, other.x), max(self.y, other.y)
        right, bottom = min(self.right, other.right), min(self.bottom, other.bottom)
        return Rect(left, top, right - left, bottom - top) if left < right and top < bottom else None

    def contains(self, rect):
        return self.intersect(rect) == rect

    def fit(self, rect):
        width, height = min(rect.width, self.width), min(rect.height, self.height)
        return Rect(min(max(rect.x, self.x), self.right - width),
                    min(max(rect.y, self.y), self.bottom - height), width, height)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT),
                    ("work", wintypes.RECT), ("flags", wintypes.DWORD)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    user32.GetMonitorInfoW.argtypes = (wintypes.HANDLE, ctypes.POINTER(MonitorInfo))
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, wintypes.UINT)
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    user32.GetAsyncKeyState.restype = ctypes.c_short
    MonitorCallback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
                                        ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    user32.EnumDisplayMonitors.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.RECT),
                                          MonitorCallback, wintypes.LPARAM)
    user32.EnumDisplayMonitors.restype = wintypes.BOOL

    def from_native(rect):
        return Rect(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)

    def frame_handle(window):
        handle = window.winfo_id()
        return user32.GetAncestor(handle, 2) or handle  # GA_ROOT, without following the owner.

    def monitor_area(handle):
        info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
        if user32.GetMonitorInfoW(handle, ctypes.byref(info)):
            return from_native(info.work)


def work_area(window):
    if os.name == "nt":
        area = monitor_area(user32.MonitorFromWindow(frame_handle(window), 2))  # Nearest if off-screen.
        if area:
            return area
    return Rect(window.winfo_vrootx(), window.winfo_vrooty(),
                window.winfo_vrootwidth(), window.winfo_vrootheight())


def work_areas(window):
    if os.name != "nt":
        return [work_area(window)]
    areas = []

    @MonitorCallback
    def collect(handle, _dc, _bounds, _data):
        area = monitor_area(handle)
        if area:
            areas.append(area)
        return True

    user32.EnumDisplayMonitors(None, None, collect, 0)
    return areas or [work_area(window)]


def bounds(widget, *, frame=False):
    if os.name == "nt":
        rect = wintypes.RECT()
        handle = frame_handle(widget) if frame else widget.winfo_id()
        if user32.GetWindowRect(handle, ctypes.byref(rect)):
            return from_native(rect)
    return Rect(widget.winfo_rootx(), widget.winfo_rooty(), widget.winfo_width(), widget.winfo_height())


def place_window(window, rect):
    """Use signed virtual-screen coordinates on Windows, including monitors left of and above the primary."""
    if os.name == "nt":
        # Relative negative offsets in Tk geometry are measured from the far screen edge.
        if user32.SetWindowPos(frame_handle(window), None, *rect, 0x0014):  # NOZORDER | NOACTIVATE
            return
    window.geometry(f"{rect.width}x{rect.height}+{rect.x}+{rect.y}")


def center_dialog(dialog, parent):
    """Center the mapped dialog frame over its parent and keep it on that monitor."""
    dialog.update_idletasks()
    area = work_area(parent)
    owner = bounds(parent, frame=True)
    frame = bounds(dialog, frame=True)
    centered = Rect(owner.x + (owner.width - frame.width) // 2,
                    owner.y + (owner.height - frame.height) // 2, frame.width, frame.height)
    place_window(dialog, area.fit(centered))


def size_window(window, size, minimum):
    area = work_area(window)
    # Leave space for window decorations until the mapped frame can be measured.
    width, height = min(size[0], area.width - 24), min(size[1], area.height - 54)
    window.geometry(f"{max(1, width)}x{max(1, height)}")
    window.minsize(max(1, min(minimum[0], width)), max(1, min(minimum[1], height)))
    pending = None

    def fit():
        nonlocal pending
        pending = None
        if not window.winfo_ismapped() or window.state() != "normal":
            return
        # Let a title-bar drag cross monitors before clamping the frame.
        if os.name == "nt" and user32.GetAsyncKeyState(1) & 0x8000:
            pending = window.after(120, fit)
            return
        area = work_area(window)
        frame = bounds(window, frame=True)
        if os.name == "nt":
            client = bounds(window)
            min_width = max(1, min(minimum[0], area.width - (frame.width - client.width)))
            min_height = max(1, min(minimum[1], area.height - (frame.height - client.height)))
            if window.minsize() != (min_width, min_height):
                window.minsize(min_width, min_height)
        fitted = area.fit(frame)
        if fitted != frame:
            place_window(window, fitted)

    def schedule(event):
        nonlocal pending
        if event.widget == window:
            if pending is not None:
                window.after_cancel(pending)
            pending = window.after(120, fit)

    window.bind("<Configure>", schedule, add="+")
    window.bind("<Map>", schedule, add="+")
