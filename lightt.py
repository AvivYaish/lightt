# Usage: left-click for night light, middle-click for HDR, double left-click for both, scroll for night light strength, hold right for 0.25s and scroll for brightness.
# Installation: `python -m pip install pywin32 pynput``
# For HDR support, download HDRCmd.exe beside this script: https://github.com/res2k/HDRTray/releases
# For external monitor brightness control, install Microsoft PowerToys and keep Power Display running: https://github.com/microsoft/PowerToys/releases
import ctypes as ct
import json
import re
import subprocess as sp
import time
import winreg as reg
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from ctypes import wintypes as wt
from pathlib import Path

import commctrl as cc
import pythoncom
import win32com.client
import win32con as wc
import win32gui as gui
from pynput.mouse import Listener
from win32event import CreateMutex

_KEY = r'Software\Microsoft\Windows\CurrentVersion\CloudStore\Store\DefaultAccount\Current\default${0}\{0}'
_HEAD, _LIST, _PREVIEW = b'CB\1\0\x0a\2\1\0\x2a\6', b'\x2a\x2b\x0e', b'\xc2\x46\1'
_UINT = rb'(?:[\x80-\xff]{0,8}[\0-\x7f]|[\x80-\xff]{9}[\0\1])'
_CLOCK = rb'(?:\x0e[\0-\x17])?(?:\x2e[\0-\x3b])?\0'
_RECORD_HEAD = rb'%s(?P<stamp>%s)%s(?P<size>%s)' % (re.escape(_HEAD), _UINT, re.escape(_LIST), _UINT)
_STATE = rb'(?P<on>\x10\0|)(?:\xd0\x0a[\0\2])?(?:\xc6\x14%s)?(?P<usable>\xc2\x1e\1|)' % _UINT
_SETTINGS = (rb'(?P<schedule>(?:\x02[\0\1])?(?:\xc2\x0a[\0\1])?(?:\xca\x14%s)?(?:\xca\x1e%s)?)'
             rb'(?:\xcf\x28(?P<temp>%s))?(?P<solar>(?:\xca\x32%s)?(?:\xca\x3c%s)?)(?P<preview>\xc2\x46[\0\1]|)'
             % (_CLOCK, _CLOCK, _UINT, _CLOCK, _CLOCK))
_stamps = {}

def _decode_uint(raw):
  return sum((byte & 127) << (7 * index) for index, byte in enumerate(raw))
def _encode_uint(value):
  return bytes((value >> i & 127) | (128 if value >> (i + 7) else 0) for i in range(0, max(1, value.bit_length()), 7))

def _record(layout: bytes, change=None, *, preview=False) -> re.Match[bytes]:
  name = 'windows.data.bluelightreduction.' + ('settings' if layout == _SETTINGS else 'bluelightreductionstate')
  access = reg.KEY_QUERY_VALUE | (reg.KEY_SET_VALUE if change else 0)
  with reg.OpenKey(reg.HKEY_CURRENT_USER, _KEY.format(name), 0, access) as key:
    raw, kind = reg.QueryValueEx(key, 'Data')
    record = re.fullmatch(_RECORD_HEAD + rb'(?P<body>CB\x01\0%s\0)\0\0\0' % layout, raw) if kind == reg.REG_BINARY else None
    if record is None or _decode_uint(record['size']) != len(record['body']):
      raise ValueError('Unsupported or unavailable Windows Night Light record')
    if change is None or (body := change(record)) is None:
      return record
    if reg.QueryValueEx(key, 'Data') != (raw, kind):
      raise RuntimeError('Windows changed Night Light during the edit. Try again.')
    stamp = max(int(time.time()), _decode_uint(record['stamp']) + 2, _stamps.get(name, 0) + 2)
    reg.SetValueEx(key, 'Data', 0, kind, _HEAD + _encode_uint(stamp) + _LIST + _encode_uint(len(body)) + body + bytes(3))
    _stamps[name] = stamp
  if not preview:
    return _record(layout)
  try:
    time.sleep(0.05)  # Let Windows apply the strength before clearing preview.
  finally:
    record = _record(layout, lambda old: old['body'].removesuffix(_PREVIEW + b'\0') + b'\0' if old['preview'] == _PREVIEW else None)
  return record

def _kelvin(record):
  return value // 2 if (value := _decode_uint(record['temp'] or b'')) in range(2400, 13001, 2) else 4000

def change_night_light(steps: int | None = None) -> tuple[bool, int | None]:
  def flip(record):
    ticks = _encode_uint(time.time_ns() // 100 + 116_444_736_000_000_000)
    return b'CB\1\0' + (b'' if record['on'] else b'\x10\0') + b'\xd0\x0a\2\xc6\x14' + ticks + record['usable'] + b'\0'
  on = bool(_record(_STATE, flip if steps == 0 else None)['on'])
  def adjust(record):
    current = _kelvin(record)
    target = max(1200, min(6500, current - 150 * steps))
    if target != current or record['preview'] == _PREVIEW:
      return b'CB\1\0' + record['schedule'] + b'\xcf\x28' + _encode_uint(2 * target) + record['solar'] + (_PREVIEW if on else b'') + b'\0'
  return on, _kelvin(_record(_SETTINGS, adjust, preview=on)) if steps else None

class _IconId(ct.Structure):
  _fields_ = [('size', wt.DWORD), ('window', wt.HWND), ('id', wt.UINT), ('guid', wt.BYTE * 16)]
ct.windll.user32.CreateIcon.restype = wt.HICON
def _icon(night: bool | None, hdr: int) -> int:
  color = {None: b'\xa7\xa7\xa7\xff', True: b'\xff\xc2\x82\xff', False: b'\x21\xb3\xff\xff'}[night]
  def pixel(x, y):
    distance = (x - 52)**2 + (y - 11)**2
    if distance < 64 and (hdr == 0 or hdr == 1 and distance > 25):
      return b'\xbf\xf2\x54\xff' if hdr == 0 else b'\xa7\xa7\xa7\xff'
    return color if (x - 28)**2 + (y - 33)**2 < 576 and not (night and (x - 40)**2 + (y - 27)**2 < 484) else bytes(4)
  return ct.windll.user32.CreateIcon(None, 64, 64, 1, 32, bytes(512), b''.join(pixel(x, y) for y in range(64) for x in range(64)))

def _hdr(exe: Path, toggle: bool) -> int:
  options = dict(creationflags=sp.CREATE_NO_WINDOW, stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=3)
  status = [exe, 'status', '--mode', 'exitcode']
  with suppress(OSError, sp.TimeoutExpired):
    code = sp.run(status, **options).returncode
    if toggle and code in (0, 1):
      sp.run([exe, ('off', 'on')[code]], **options)
      code = sp.run(status, **options).returncode
    return code if code in (0, 1, 2) else 3
  return 3

def _builtin(steps=0, known=None) -> dict[str, int]:
  # Built-in panels don't use DDC/CI; Windows exposes their brightness through WMI instead.
  with suppress(pythoncom.com_error, AttributeError):
    pythoncom.CoInitialize()
    wmi = win32com.client.GetObject(r'winmgmts:\\.\root\wmi')
    levels = {m.InstanceName: m.CurrentBrightness for m in wmi.InstancesOf('WmiMonitorBrightness') if m.Active}
    if not steps:
      return levels
    targets = {name: max(0, min(100, (known or {}).get(name, level) + 5 * steps)) for name, level in levels.items()}
    for method in wmi.InstancesOf('WmiMonitorBrightnessMethods'):
      if method.InstanceName in targets:
        inputs = method.Methods_('WmiSetBrightness').InParameters.SpawnInstance_()
        inputs.Properties_('Timeout').Value, inputs.Properties_('Brightness').Value = 0, targets[method.InstanceName]
        method.ExecMethod_('WmiSetBrightness', inputs)
    return targets
  return {}

def main():
  user = ct.windll.user32
  user.SetProcessDpiAwarenessContext(ct.c_void_p(-4))
  gui.InitCommonControls()
  size, bounds, popup = wt.SIZE(360, 30), wt.RECT(), wt.RECT()
  window = gui.CreateWindowEx(wc.WS_EX_TOPMOST | wc.WS_EX_NOACTIVATE | wc.WS_EX_TOOLWINDOW, cc.PROGRESS_CLASS, '', wc.WS_POPUP | cc.PBS_SMOOTH, 0, 0, size.cx, size.cy, 0, 0, 0, None)
  hwnd, icon_id = wt.HWND(window), _IconId(ct.sizeof(_IconId), window, 1)
  ct.windll.uxtheme.SetWindowTheme(hwnd, '', '')
  gui.SetWindowRgn(window, gui.CreateRoundRectRgn(0, 0, size.cx + 1, size.cy + 1, size.cy, size.cy), True)
  exe = Path(__file__).resolve().with_name('HDRCmd.exe')
  tray, wheel, hdr_ready, level_ready = range(wc.WM_APP, wc.WM_APP + 4)
  refresh_timer, popup_timer = 0x5001, 0x5100
  state, pending_hdr, remainder, skip_release = (None, 3), None, [0, 0], False
  gesture, jobs, hide_at = None, [], 0.0

  def request_hdr(toggle=False):
    nonlocal pending_hdr
    if exe.is_file() and (state[1] != 2 if toggle else pending_hdr is None or pending_hdr.done()):
      pending_hdr = pool.submit(lambda: gui.PostMessage(window, hdr_ready, _hdr(exe, toggle), 0))
  def publish_icon(new_state, operation=gui.NIM_MODIFY):
    nonlocal state
    if new_state != state or operation == gui.NIM_ADD:
      with ExitStack() as cleanup:
        state, icon = new_state, _icon(*new_state)
        cleanup.callback(gui.DestroyIcon, icon)
        gui.Shell_NotifyIcon(operation, (window, 1, gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP, tray, icon, 'lightt'))
  def update_night(steps=None):
    on, kelvin = None, None
    with suppress(OSError, ValueError, RuntimeError):
      on, kelvin = change_night_light(steps)
    publish_icon((on, state[1]))
    if kelvin is not None:
      show_level(round((6500 - kelvin) / 53), night=True)
  def menu_command():
    update_night()
    with ExitStack() as cleanup:
      menu = gui.CreatePopupMenu()
      cleanup.callback(gui.PostMessage, window, wc.WM_NULL)
      cleanup.callback(gui.DestroyMenu, menu)
      gui.AppendMenu(menu, 0, NIGHT, 'Night Light: ' + {None: 'Unknown', False: 'Off', True: 'On'}[state[0]])
      gui.AppendMenu(menu, wc.MF_GRAYED if state[1] == 2 or not exe.is_file() else 0, HDR, 'HDR: ' + ('On', 'Off', 'Unsupported', 'Unavailable')[state[1]])
      gui.AppendMenu(menu, 0, EXIT, 'Exit')
      gui.SetForegroundWindow(window)
      return gui.TrackPopupMenu(menu, wc.TPM_RIGHTBUTTON | wc.TPM_RETURNCMD | wc.TPM_NONOTIFY, *gui.GetCursorPos(), 0, window, None)
  def on_click(_, button):
    nonlocal skip_release
    action = actions.get(menu_command() if button == wc.WM_CONTEXTMENU else clicks.get(button))
    if action and (button != wc.WM_LBUTTONUP or not skip_release):
      action()
    if button in (wc.WM_LBUTTONDOWN, wc.WM_LBUTTONUP, wc.WM_LBUTTONDBLCLK):
      skip_release = button == wc.WM_LBUTTONDBLCLK  # The first release already toggled Night Light.
  def brightness(steps, baseline, ready_at):
    known = (baseline.result() or brightness(0, None, 0)) if steps else {}
    if steps and not known:
      return {}
    outside = {n: v for n, v in known.items() if n.isdigit()}  # Power Display numbers its monitors.
    levels = _builtin(steps, known) | (external(steps, outside) if outside or not steps else {})
    time.sleep(0 if steps else max(0, ready_at - time.monotonic()))
    return levels
  def external(steps, known):
    args = ('up' if steps > 0 else 'down', '-n', ','.join(known), '--brightness', '--step', str(5 * abs(steps))) if steps else ('get', '--setting', 'brightness')
    with suppress(OSError, sp.TimeoutExpired, ValueError, KeyError):
      output = sp.run(['PowerToys.PowerDisplay.CLI.exe', *args, '--json'], capture_output=True, creationflags=sp.CREATE_NO_WINDOW, timeout=5 + 3 * len(known)).stdout
      if not steps:
        return {str(m['monitor']['number']): int(s['display'][:-1]) for m in json.loads(output)['monitors'] for s in m['settings'] if s['supported'] and s['display']}
      actual = {str(r['monitor']['number']): int(r['afterDisplay'][:-1]) for r in map(json.loads, output.splitlines())}
      if actual.keys() == known.keys():
        return actual
      known = known | actual
    return known | {n: v for n, v in external(0, {}).items() if n in known} if steps else {}
  def brightness_bar(steps=0, _=0):
    if jobs and jobs[-1][1].done():
      jobs[:] = jobs[-1:]
    if gesture and (steps or not jobs):
      if len(jobs) > 1 and steps * jobs[-1][0] > 0 and jobs[-1][1].cancel():
        steps += jobs.pop()[0]
      job = pool.submit(brightness, steps, jobs[-1][1] if jobs else None, gesture)
      jobs.append((steps, job))
      job.add_done_callback(lambda _: gui.PostMessage(window, level_ready, 0, 0))
    if jobs and jobs[0][1].done() and (levels := jobs[0][1].result().values()):
      for steps, _ in jobs[1:]:
        levels = [max(0, min(100, level + 5 * steps)) for level in levels]
      show_level(round(sum(levels) / len(levels)))
  def on_scroll(event, position):
    nonlocal gesture, jobs, hide_at
    inside = not ct.windll.shell32.Shell_NotifyIconGetRect(ct.byref(icon_id), ct.byref(bounds)) and gui.PtInRect(
        (bounds.left, bounds.top, bounds.right, bounds.bottom), (ct.c_short(position).value, ct.c_short(position >> 16).value))
    now = time.monotonic()
    if event == wc.WM_RBUTTONDOWN:
      gesture, jobs, remainder[1] = now + 0.25 if inside else False, [], 0
      brightness_bar()
    elif event == wc.WM_RBUTTONUP:
      deadline, gesture, jobs, hide_at = gesture, None, [], hide_at or 0
      if inside and deadline and now < deadline:
        on_click(0, wc.WM_CONTEXTMENU)
    elif (inside and gesture is None) or (gesture and now >= gesture):
      held = gesture is not None
      remainder[held] += ct.c_short(event >> 16).value
      if steps := int(remainder[held] / wc.WHEEL_DELTA):
        remainder[held] -= steps * wc.WHEEL_DELTA
        (brightness_bar if held else update_night)(steps)
  def show_level(level, night=False):
    nonlocal hide_at
    if night or hide_at is not None or level != gui.SendMessage(window, cc.PBM_GETPOS, 0, 0):
      exclude = bounds
      with suppress(gui.error):
        host = gui.GetAncestor(gui.WindowFromPoint(((bounds.left + bounds.right) // 2, (bounds.top + bounds.bottom) // 2)), wc.GA_ROOT)
        if host and gui.GetClassName(host) in ('NotifyIconOverflowWindow', 'TopLevelWindowForOverflowXamlIsland'):
          exclude = wt.RECT(*gui.GetWindowRect(host))
      anchor = wt.POINT((bounds.left + bounds.right) // 2, exclude.top)
      if user.CalculatePopupWindowPosition(ct.byref(anchor), ct.byref(size), placement, ct.byref(exclude), ct.byref(popup)):
        gui.SendMessage(window, cc.PBM_SETBARCOLOR, 0, 0x206AB6 if night else 0xD98232)
        gui.SendMessage(window, cc.PBM_SETPOS, level, 0)
        gui.SetWindowPos(window, wc.HWND_TOPMOST, popup.left, popup.top, size.cx, size.cy, wc.SWP_NOACTIVATE | wc.SWP_SHOWWINDOW)
        hide_at = time.monotonic() + 1.2 if night else None
        user.SetTimer(hwnd, popup_timer, 100, None)
  def on_timer(timer, _):
    if timer == refresh_timer:
      update_night()
      request_hdr()
    elif timer == popup_timer and hide_at is not None and time.monotonic() >= hide_at:
      user.KillTimer(hwnd, timer)
      gui.ShowWindow(window, wc.SW_HIDE)
    elif timer == popup_timer:
      gui.SetWindowPos(window, wc.HWND_TOPMOST, 0, 0, 0, 0, wc.SWP_NOMOVE | wc.SWP_NOSIZE | wc.SWP_NOACTIVATE)
  def wheel_hook(message, data):
    if message in (wc.WM_MOUSEWHEEL, wc.WM_RBUTTONDOWN, wc.WM_RBUTTONUP):
      gui.PostMessage(window, wheel, data.mouseData if message == wc.WM_MOUSEWHEEL else message, (data.pt.y << 16) | (data.pt.x & 0xffff))
    return False

  NIGHT, HDR, EXIT = 1, 2, 3
  actions = {NIGHT: lambda: update_night(0), HDR: lambda: request_hdr(True), EXIT: lambda: gui.PostQuitMessage(0)}
  clicks = {wc.WM_LBUTTONUP: NIGHT, wc.WM_MBUTTONUP: HDR, wc.WM_LBUTTONDBLCLK: HDR}
  placement = wc.TPM_CENTERALIGN | wc.TPM_BOTTOMALIGN | 0x10000  # TPM_WORKAREA
  handlers = {tray: on_click, wheel: on_scroll, level_ready: brightness_bar, wc.WM_TIMER: on_timer, hdr_ready: lambda code, _: publish_icon((state[0], code)), gui.RegisterWindowMessage('TaskbarCreated'): lambda *_: publish_icon(state, gui.NIM_ADD)}
  gui.SetWindowLong(window, wc.GWL_WNDPROC, dict.fromkeys(handlers, lambda _, msg, w, l: handlers[msg](w, l) or 0))
  pool = ThreadPoolExecutor(max_workers=1)
  try:
    publish_icon(state, gui.NIM_ADD)
    with Listener(win32_event_filter=wheel_hook):
      on_timer(refresh_timer, 0)
      user.SetTimer(hwnd, refresh_timer, 1500, None)
      gui.PumpMessages()
  finally:
    pool.shutdown(cancel_futures=True)
    with suppress(gui.error):
      gui.Shell_NotifyIcon(gui.NIM_DELETE, (window, 1))
    gui.DestroyWindow(window)

if __name__ == '__main__':
  _instance_mutex = CreateMutex(None, False, r'Local\lightt')
  if ct.GetLastError() != 183:
    main()