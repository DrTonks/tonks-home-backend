"""Windows session activity. Only the existing (status, app) pair leaves the PC."""
import ctypes

IDLE_SECONDS = 600
HEARTBEAT_SECONDS = 120
OFFLINE = (1, "关机中")


class LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]


def idle_seconds():
    info = LastInputInfo()
    info.cbSize = ctypes.sizeof(info)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    # Both timestamps are 32-bit milliseconds since boot, including wraparound.
    elapsed = (ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xffffffff
    return elapsed / 1000


class Reporter:
    def __init__(self, send):
        self.send = send
        self.last = None
        self.sent_at = 0

    def poll(self, now, idle, current):
        # On API failure don't invent activity. Keep the server's timeout fallback.
        if idle is None:
            return
        status = OFFLINE if idle >= IDLE_SECONDS else current()
        if status == self.last and (status == OFFLINE or now - self.sent_at < HEARTBEAT_SECONDS):
            return
        if self.send(*status):
            self.last = status
            self.sent_at = now
        else:
            # A timeout can mean the write succeeded but its response was lost.
            self.last = None
