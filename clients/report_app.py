
import time
import requests
import win32gui
import win32process
import psutil
import ctypes
import signal
import atexit
import sys
import os

if __package__:
    from .status_heartbeat import OFFLINE, Reporter, idle_seconds
else:  # Also support running clients/report_app.py directly.
    from status_heartbeat import OFFLINE, Reporter, idle_seconds

user32 = ctypes.windll.User32

APP_MAP = {
    "StartMenuExperienceHost.exe": "开始菜单",
    "electron.exe": "Electron应用开发",
    "ShellExperienceHost.exe": "操作菜单",
    "OpenWith.exe": "打开方式",
    "Notepad.exe": "记事本",
    "SearchUI.exe": "搜索",
    "SearchHost.exe": "开始菜单",
    "RuntimeBroker.exe": "运行时代理",
    "filezilla.exe": "FileZilla",
    "Unknown": "睡眠状态",
    "LockAPP.exe": "锁屏",
    "LockApp.exe": "锁屏",
    "LockAPP": "锁屏",
    "PhoneExperienceHost.exe": "电脑-手机助手",
    "Photos.exe": "照片查看器",
    "WindowsTerminal.exe": "Terminal",
    "cmd.exe": "命令提示符",
    "ApplicationFrameHost.exe": "系统设置",
    "WINWORD.EXE": "Word 文档",
    "EXCEL.EXE": "Excel表格",
    "POWERPNT.EXE": "PPT演示文稿",
    "ONENOTE.EXE": "OneNote",
    "Typora.exe": "Typora编辑器",
    "msedge.exe": "Edge浏览器",
    "Code.exe": "VSCode 编辑器",
    "Clash for Windows.exe": "Clash",
    "Taskmgr.exe": "任务管理器",
    "steamwebhelper.exe": "Steam",
    "WeChat.exe": "微信",
    "QQ.exe": "QQ",
    "explorer.exe": "文件资源管理器",
    "QQMusic.exe": "QQ音乐",
    "XMind.exe": "XMind思维导图",
    "WPS.exe": "WPS办公",
    "WPSPDF.exe": "WPS PDF",
    "WPSWriter.exe": "WPS文字",
    "WPSPresentation.exe": "WPS演示",
    "WPSSpreadsheets.exe": "WPS表格",
    "BaiduNetdisk.exe": "百度网盘",
    "OneDrive.exe": "OneDrive",
    "Notion.exe": "Notion",
    "Postman.exe": "Postman",
    "GitHubDesktop.exe": "GitHub Desktop",
    "obs64.exe": "OBS Studio",
    "Obsidian.exe": "Obsidian",
    "ChatGPT.exe": "ChatGPT",
}

SERVER_URL = os.environ.get('SLEEPY_SERVER_URL', 'http://127.0.0.1:9010').rstrip('/') + '/set'
SECRET = os.environ.get('SLEEPY_STATUS_SECRET', '')

if not SECRET:
    raise RuntimeError('SLEEPY_STATUS_SECRET is required; configure local.env.bat before starting this helper.')


def is_locked():
    return user32.GetForegroundWindow() == 0


def get_active_window_process_name_by_hwnd(hwnd):
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        process = psutil.Process(pid)
        return process.name()
    except Exception:
        return "Unknown"


def send_report(status, app_name):
    timestamp = int(time.time())
    params = {
        "secret": SECRET,
        "status": status,
        "app_name": app_name,
        "timestamp": timestamp
    }
    try:
        response = requests.get(SERVER_URL, params=params, timeout=(3, 5))
        response.raise_for_status()
        if response.json().get("success") is True:
            print(f"已上报：{app_name}")
            return True
        print("上报未成功，下次轮询重试")
    except (requests.RequestException, ValueError, AttributeError) as exc:
        # 请求 URL 含密钥，日志只记录错误类型。
        print("上报失败：", type(exc).__name__)
    return False


def report_shutting_down():
    """程序退出时上报关机状态"""
    send_report(*OFFLINE)


# 只注册 atexit（SIGINT/SIGTERM 触发 sys.exit 时会自动调用 atexit）
atexit.register(report_shutting_down)
# signal handler 触发 sys.exit 即可，不单独上报
def handle_exit(signum=None, frame=None):
    sys.exit(0)

signal.signal(signal.SIGINT, handle_exit)
signal.signal(signal.SIGTERM, handle_exit)



def foreground_status():
    if is_locked():
        return 1, "锁屏"
    hwnd = win32gui.GetForegroundWindow()
    app_name = get_active_window_process_name_by_hwnd(hwnd)
    return 0, APP_MAP.get(app_name, "未登记应用")


reporter = Reporter(send_report)
while True:
    reporter.poll(time.monotonic(), idle_seconds(), foreground_status)
    time.sleep(5)
