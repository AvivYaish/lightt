# Usage: left-click for night light, middle-click for HDR, double left-click for both, scroll for night light strength, hold right for 0.25s and scroll for brightness.
# Installation: `python -m pip install pywin32 pynput`
# For external screen brightness control, install PowerToys and keep Power Display running: https://github.com/microsoft/PowerToys/releases
import ctypes as ct, json, os, re, struct, subprocess as sp, sys, threading, time, traceback, winreg as reg
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from functools import cache
from ctypes import wintypes as wt

import commctrl as cc, pythoncom, win32com.client, win32con as wc, win32gui as gui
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
_stamps, _failures, _tray = {}, {}, []  # _tray: (window, icon id) once the icon exists, for popups

def _report(source, error=None):  # Print new failure and show in a tray popup
  text = error and (f'{type(error).__name__}: {error}' if isinstance(error, BaseException) else str(error))
  if text and _failures.get(source) != text:
    if sys.stderr:  # None under pythonw
      print(f'lightt: {source}: {text}', file=sys.stderr, flush=True)
      if isinstance(error, BaseException): traceback.print_exception(error, file=sys.stderr)
    with suppress(gui.error, TypeError, ValueError): gui.Shell_NotifyIcon(gui.NIM_MODIFY, (*_tray, gui.NIF_INFO, 0, 0, '', text[:255], 15000, f'lightt: {source}'[:63], gui.NIIF_WARNING))
  _failures[source] = text
  return text
@cache
def _find_cli():
  folders = os.environ.get('PATH', '') + os.path.expandvars(r';%LOCALAPPDATA%\PowerToys\bin;%ProgramFiles%\PowerToys\bin')  # default installs
  for root, key in ((reg.HKEY_CURRENT_USER, 'Environment'), (reg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment')):
    with suppress(OSError), reg.OpenKey(root, key) as k: folders += ';' + reg.ExpandEnvironmentStrings(reg.QueryValueEx(k, 'Path')[0])
  return next((p for d in folders.replace('"', '').split(';') if os.path.isabs(d) and os.path.isfile(p := os.path.join(d, 'PowerToys.PowerDisplay.CLI.exe'))), None)
_cli = lambda: path if (path := _find_cli()) and os.path.isfile(path) else _find_cli.cache_clear() or _find_cli()  # Search again only when missing

_decode_uint = lambda raw: sum((byte & 127) << (7 * index) for index, byte in enumerate(raw))
_encode_uint = lambda value: bytes((value >> i & 127) | (128 if value >> (i + 7) else 0) for i in range(0, max(1, value.bit_length()), 7))

def _record(layout: bytes, change=None, *, preview=False) -> re.Match[bytes]:
  name = 'windows.data.bluelightreduction.' + ('settings' if layout == _SETTINGS else 'bluelightreductionstate')
  with reg.OpenKey(reg.HKEY_CURRENT_USER, _KEY.format(name), 0, reg.KEY_QUERY_VALUE | (reg.KEY_SET_VALUE if change else 0)) as key:
    raw, kind = reg.QueryValueEx(key, 'Data')
    record = re.fullmatch(_RECORD_HEAD + rb'(?P<body>CB\x01\0%s\0)\0\0\0' % layout, raw) if kind == reg.REG_BINARY else None
    if record is None or _decode_uint(record['size']) != len(record['body']):
      raise ValueError('Unsupported or unavailable Windows Night Light record')
    if change is None or (body := change(record)) is None:
      return record
    if reg.QueryValueEx(key, 'Data') != (raw, kind):
      raise RuntimeError('Try again: Night Light changed during edit.')
    stamp = max(int(time.time()), _decode_uint(record['stamp']) + 2, _stamps.get(name, 0) + 2)
    reg.SetValueEx(key, 'Data', 0, kind, _HEAD + _encode_uint(stamp) + _LIST + _encode_uint(len(body)) + body + bytes(3))
    _stamps[name] = stamp
  if preview: time.sleep(0.05)  # Clear preview after applying strength
  return _record(layout, (lambda old: old['body'].removesuffix(_PREVIEW + b'\0') + b'\0' if old['preview'] == _PREVIEW else None) if preview else None)

_kelvin = lambda record: value // 2 if (value := _decode_uint(record['temp'] or b'')) in range(2400, 13001, 2) else 4000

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

ct.windll.user32.CreateIcon.restype = wt.HICON
@cache  # Keep 12 icons instead of redrawing 4096 pixels per change
def _icon(night: bool | None, hdr: int) -> int:
  color = {None: b'\xa7\xa7\xa7\xff', True: b'\xff\xc2\x82\xff', False: b'\x21\xb3\xff\xff'}[night]
  def pixel(x, y):
    distance = (x - 52)**2 + (y - 11)**2
    if distance < 64 and (hdr == 0 or hdr == 1 and distance > 25):
      return b'\xbf\xf2\x54\xff' if hdr == 0 else b'\xa7\xa7\xa7\xff'
    return color if (x - 28)**2 + (y - 33)**2 < 576 and not (night and (x - 40)**2 + (y - 27)**2 < 484) else bytes(4)
  return ct.windll.user32.CreateIcon(None, 64, 64, 1, 32, bytes(512), b''.join(pixel(x, y) for y in range(64) for x in range(64)))

def _paths() -> dict[bytes, bool] | None:  # Screens showing a desktop, including built-in ones (target adapter LUID + id)
  user, n, m = ct.windll.user32, wt.UINT(), wt.UINT()
  for _ in range(3):  # Paths can change between sizing and querying while displays change
    error = user.GetDisplayConfigBufferSizes(2, ct.byref(n), ct.byref(m))
    paths, modes = ct.create_string_buffer(72 * n.value), ct.create_string_buffer(64 * m.value)
    if (error := error or user.QueryDisplayConfig(2, ct.byref(n), paths, ct.byref(m), modes, None)) != 122: break
  return None if error else {paths.raw[72 * i + 20:72 * i + 32]: struct.unpack_from('<I', paths, 72 * i + 36)[0] in (11, 13, 0x80000000) for i in range(n.value)}

def _hdr(toggle=False) -> int:  # Return: 0 on, 1 off, 2 unsupported, 3 unavailable
  if (screens := _paths()) is None: return 3
  def call(target, kind, size, value=0):  # kinds: 9/15 read advanced colour, 10/16 set it (15 and 16 since Windows 11 24H2)
    packet = ct.create_string_buffer(struct.pack('<II12sI', kind, size, target, value), size)
    if not getattr(ct.windll.user32, 'DisplayConfig%sDeviceInfo' % ('Set' if kind in (10, 16) else 'Get'))(packet):
      return struct.unpack_from('<I', packet, 20)[0]
  states = {}
  for target in screens:
    if (v := call(target, 15, 36)) is not None:
      states[target] = v >> 4 & 1, v >> 5 & 1, 16
    elif (v := call(target, 9, 32)) is not None:
      states[target] = v & 1, v >> 1 & 1, 10
  if not (hdr := {t: s for t, s in states.items() if s[0]}):
    return 2 if states else 3
  on = any(s[1] for s in hdr.values())
  for target, (_, _, kind) in hdr.items() if toggle else ():
    if call(target, kind, 24, not on) is None: _report('HDR', 'HDR switch refused')
  return _hdr() if toggle else 1 - on

_wmi = cache(lambda: pythoncom.CoInitialize() or win32com.client.GetObject(r'winmgmts:\\.\root\wmi'))  # Connect once (this is slow)

def _builtin(steps=0, known=None) -> dict[str, int]:  # Built-in panels don't use DDC/CI but WMI exposes brightness
  try:
    levels = {m.InstanceName: m.CurrentBrightness for m in _wmi().InstancesOf('WmiMonitorBrightness') if m.Active}
    if not steps: return _report('Built-in brightness') or levels
    targets = {name: max(0, min(100, (known or {}).get(name, level) + 5 * steps)) for name, level in levels.items()}
    for method in _wmi().InstancesOf('WmiMonitorBrightnessMethods'):
      if method.InstanceName in targets:
        inputs = method.Methods_('WmiSetBrightness').InParameters.SpawnInstance_()
        inputs.Properties_('Timeout').Value, inputs.Properties_('Brightness').Value = 0, targets[method.InstanceName]
        method.ExecMethod_('WmiSetBrightness', inputs)
    return targets
  except (pythoncom.com_error, AttributeError) as e:
    _wmi.cache_clear()  # Reconnect next time, including after WMI restarts
    return _report('Built-in brightness', e) and {}

def main():
  user = ct.windll.user32
  user.SetProcessDpiAwarenessContext(ct.c_void_p(-4))
  gui.InitCommonControls()
  size, bounds, popup, dpi = wt.SIZE(), wt.RECT(), wt.RECT(), wt.UINT(base := user.GetDpiForSystem())  # 360x30 at the sign-in screen's scale
  window = gui.CreateWindowEx(wc.WS_EX_TOPMOST | wc.WS_EX_NOACTIVATE | wc.WS_EX_TOOLWINDOW, cc.PROGRESS_CLASS, '', wc.WS_POPUP | cc.PBS_SMOOTH, 0, 0, 0, 0, 0, 0, 0, None)
  hwnd, icon_id, _tray[:] = wt.HWND(window), ct.create_string_buffer(struct.pack('<I4xQI20x', 40, window, 1)), (window, 1)  # NOTIFYICONIDENTIFIER
  ct.windll.uxtheme.SetWindowTheme(hwnd, '', '')
  tray, wheel, level_ready, night_changed, hdr_done, refresh_timer, popup_timer, NIGHT, HDR, EXIT = *range(wc.WM_APP, wc.WM_APP + 5), 0x5001, 0x5100, 1, 2, 3
  state, shown, remainder, skip_release = (None, 3), None, [0, 0, 0], False  # Remainder: night, brightness, pending night steps
  gesture, jobs, hide_at = None, [], 0.0

  def publish_icon(new_state=None):  # Retry if explorer drops or times out tray calls while displays change
    nonlocal state, shown
    state = new_state or state
    for operation in (gui.NIM_MODIFY, gui.NIM_ADD) if state != shown else ():
      with suppress(gui.error):
        gui.Shell_NotifyIcon(operation, (window, 1, gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP, tray, _icon(*state), 'lightt'))
        shown = _report('Tray icon') or state
        return
    if state != shown: _report('Tray icon', "Explorer didn't accept tray icon, retrying every 1.5s")
  def set_hdr(code):  # code from _hdr: 3 if no answer
    _report('HDR', code == 3 and "Windows didn't report the screens' HDR state")
    publish_icon((state[0], code))
  def update_night(steps=None):
    on = kelvin = None
    try: on, kelvin = change_night_light(steps)
    except (OSError, ValueError, RuntimeError) as e: _report('Night Light', e)
    else: _report('Night Light')
    publish_icon((on, state[1]))
    if kelvin is not None:
      show_level(round((6500 - kelvin) / 53), night=True)
  def menu_command():
    update_night()
    with ExitStack() as cleanup:
      cleanup.callback(gui.PostMessage, window, wc.WM_NULL)
      cleanup.callback(gui.DestroyMenu, menu := gui.CreatePopupMenu())
      for flags, command, text in ((0, NIGHT, 'Night Light: ' + {None: 'Unknown', False: 'Off', True: 'On'}[state[0]]), (wc.MF_GRAYED if state[1] >= 2 else 0, HDR, 'HDR: ' + ('On', 'Off', 'Unsupported', 'Unavailable')[state[1]]), (0, EXIT, 'Exit')):
        gui.AppendMenu(menu, flags, command, text)
      with suppress(gui.error): gui.SetForegroundWindow(window)  # Show menu even if refused
      return gui.TrackPopupMenu(menu, wc.TPM_RIGHTBUTTON | wc.TPM_RETURNCMD | wc.TPM_NONOTIFY, *gui.GetCursorPos(), 0, window, None)
  def on_click(_, button):
    nonlocal skip_release
    action = actions.get(menu_command() if button == wc.WM_CONTEXTMENU else clicks.get(button))
    if action and (button != wc.WM_LBUTTONUP or not skip_release): action()
    if button in (wc.WM_LBUTTONDOWN, wc.WM_LBUTTONUP, wc.WM_LBUTTONDBLCLK):
      skip_release = button == wc.WM_LBUTTONDBLCLK  # First release already toggled Night Light
  def brightness(steps, baseline, ready_at):
    known = ((not baseline.exception() and baseline.result()) or brightness(0, None, 0)) if steps else {}
    if steps and not known: return {}
    outside = {n: v for n, v in known.items() if n.isdigit()}  # Power Display numbers monitors
    levels = (_builtin(steps, known) if any((_paths() or {None: True}).values()) else {}) | (external(steps, outside) if outside or not steps else {})
    time.sleep(0 if steps else max(0, ready_at - time.monotonic()))
    return levels
  def external(steps, known):
    args = ('up' if steps > 0 else 'down', '-n', ','.join(known), '--brightness', '--step', str(5 * abs(steps))) if steps else ('get', '--setting', 'brightness')
    try:
      if not (cli := _cli()): raise FileNotFoundError('PowerToys.PowerDisplay.CLI.exe not found, install to control external screens.')
      run = sp.run([cli, *args, '--json'], stdin=sp.DEVNULL, capture_output=True, encoding='utf-8', errors='replace', creationflags=sp.CREATE_NO_WINDOW, timeout=5 + 3 * len(known))
      if run.returncode or not (replies := [json.loads(line) for line in run.stdout.splitlines() if line.startswith('{')]) or any(r.get('isError') for r in replies):
        raise RuntimeError((run.stderr.strip() or run.stdout.strip())[:200] or f'exit code {run.returncode}')
      if not steps:
        levels = {str(m['monitor']['number']): int(s['display'][:-1]) for m in replies[0]['monitors'] for s in m['settings'] if s['supported'] and s['display']}
        _report('Power Display', sum(not b for b in (_paths() or {}).values()) > len(levels) and 'An external screen has no brightness reading. Is Power Display running, with DDC/CI on in the screen menu?')
        return levels
      if (actual := {str(r['monitor']['number']): int(r['afterDisplay'][:-1]) for r in replies}).keys() == known.keys(): return actual
      known = known | actual
    except Exception as e: _report('Power Display', e)  # Any tool, timeout, or output problem
    return known | {n: v for n, v in external(0, {}).items() if n in known} if steps else {}
  def brightness_bar(steps=0, _=0):
    if jobs and jobs[-1][1].done(): jobs[:] = jobs[-1:]
    if gesture and (steps or not jobs):
      if len(jobs) > 1 and steps * jobs[-1][0] > 0 and jobs[-1][1].cancel(): steps += jobs.pop()[0]  # merge queued steps
      jobs.append((steps, job := pool.submit(brightness, steps, jobs[-1][1] if jobs else None, gesture)))
      job.add_done_callback(lambda _: gui.PostMessage(window, level_ready, 0, 0))
    if jobs and jobs[0][1].done() and not _report('Brightness', jobs[0][1].exception()) and (levels := jobs[0][1].result().values()):
      for steps, _ in jobs[1:]:
        levels = [max(0, min(100, level + 5 * steps)) for level in levels]
      show_level(round(sum(levels) / len(levels)))
  def on_scroll(event, position):
    nonlocal gesture, jobs, hide_at
    inside = not ct.windll.shell32.Shell_NotifyIconGetRect(icon_id, ct.byref(bounds)) and gui.PtInRect((bounds.left, bounds.top, bounds.right, bounds.bottom), (ct.c_short(position).value, ct.c_short(position >> 16).value))
    now = time.monotonic()
    if event == wc.WM_RBUTTONDOWN:
      gesture, jobs, remainder[1] = now + 0.25 if inside else False, [], 0
      brightness_bar()
    elif event == wc.WM_RBUTTONUP or gesture is not None and not (user.GetAsyncKeyState(1) | user.GetAsyncKeyState(2)) & 0x8000:
      deadline, gesture, jobs, hide_at = gesture, None, [], hide_at or 0  # Releases over elevated windows never reach hook
      if event == wc.WM_RBUTTONUP and inside and deadline and now < deadline:
        on_click(0, wc.WM_CONTEXTMENU)
    elif (inside and gesture is None) or (gesture and now >= gesture):
      held = gesture is not None
      remainder[held] += ct.c_short(event >> 16).value
      if steps := int(remainder[held] / wc.WHEEL_DELTA):
        remainder[held] -= steps * wc.WHEEL_DELTA
        if held:
          brightness_bar(steps)
        else:  # Apply notches arriving while busy together
          remainder[2] += steps
          if remainder[2] == steps: gui.PostMessage(window, night_changed, 0, 0)
  def show_level(level, night=False):
    nonlocal hide_at
    if night or hide_at is not None or level != gui.SendMessage(window, cc.PBM_GETPOS, 0, 0):
      exclude = bounds
      with suppress(gui.error):
        host = gui.GetAncestor(gui.WindowFromPoint(((bounds.left + bounds.right) // 2, (bounds.top + bounds.bottom) // 2)), wc.GA_ROOT)
        if host and gui.GetClassName(host) in ('NotifyIconOverflowWindow', 'TopLevelWindowForOverflowXamlIsland'):
          exclude = wt.RECT(*gui.GetWindowRect(host))
      anchor = wt.POINT((bounds.left + bounds.right) // 2, exclude.top)
      ct.windll.shcore.GetDpiForMonitor(ct.c_void_p(user.MonitorFromPoint(anchor, 2)), 0, ct.byref(dpi), ct.byref(wt.UINT()))  # Scale to tray's screen
      size.cx, size.cy = 360 * dpi.value // base, 30 * dpi.value // base
      gui.SetWindowRgn(window, gui.CreateRoundRectRgn(0, 0, size.cx + 1, size.cy + 1, size.cy, size.cy), True)
      if user.CalculatePopupWindowPosition(ct.byref(anchor), ct.byref(size), wc.TPM_CENTERALIGN | wc.TPM_BOTTOMALIGN | 0x10000, ct.byref(exclude), ct.byref(popup)):  # TPM_WORKAREA
        gui.SendMessage(window, cc.PBM_SETBARCOLOR, 0, 0x206AB6 if night else 0xD98232)
        gui.SendMessage(window, cc.PBM_SETPOS, level, 0)
        gui.SetWindowPos(window, wc.HWND_TOPMOST, popup.left, popup.top, size.cx, size.cy, wc.SWP_NOACTIVATE | wc.SWP_SHOWWINDOW)
        hide_at = time.monotonic() + 1.2 if night else None
        user.SetTimer(hwnd, popup_timer, 100, None)
  def on_timer(timer, _):
    nonlocal shown
    if timer == refresh_timer:
      set_hdr(_hdr())
      shown, probe = None, shown  # Probe fails if Explorer lost icon
      with suppress(gui.error):
        shown = gui.Shell_NotifyIcon(gui.NIM_MODIFY, (window, 1, gui.NIF_MESSAGE, tray)) or probe
      update_night()
    elif timer == popup_timer and hide_at is not None and time.monotonic() >= hide_at:
      user.KillTimer(hwnd, timer), gui.ShowWindow(window, wc.SW_HIDE)
    elif timer == popup_timer:
      gui.SetWindowPos(window, wc.HWND_TOPMOST, 0, 0, 0, 0, wc.SWP_NOMOVE | wc.SWP_NOSIZE | wc.SWP_NOACTIVATE)
  def apply_night(*_):  # Pending scroll steps and refresh when Night Light changed
    steps, remainder[2] = remainder[2], 0
    update_night(steps or None)
  def watch():  # Refresh as soon as Night Light changes anywhere (Action Center, Settings, schedule)
    try:
      with reg.OpenKey(reg.HKEY_CURRENT_USER, _KEY.rsplit('\\', 2)[0], 0, reg.KEY_NOTIFY) as key:
        while not (code := ct.windll.advapi32.RegNotifyChangeKeyValue(ct.c_void_p(int(key)), True, 4, None, False)):  # REG_NOTIFY_CHANGE_LAST_SET
          gui.PostMessage(window, night_changed, 0, 0)  # Skip HDR/tray checks (other settings share this)
      raise ct.WinError(code)
    except OSError as e: _report('Night Light updates', e)  # The 1.5 s check carries on
  def wheel_hook(message, data):
    if message in (wc.WM_MOUSEWHEEL, wc.WM_RBUTTONDOWN, wc.WM_RBUTTONUP):
      gui.PostMessage(window, wheel, data.mouseData if message == wc.WM_MOUSEWHEEL else message, (data.pt.y << 16) | (data.pt.x & 0xffff))
    return False

  actions = {NIGHT: lambda: update_night(0), HDR: lambda: pool.submit(_hdr, True).add_done_callback(lambda job: gui.PostMessage(window, hdr_done, job.result(), 0)), EXIT: lambda: gui.PostQuitMessage(0)}
  clicks = {wc.WM_LBUTTONUP: NIGHT, wc.WM_MBUTTONUP: HDR, wc.WM_LBUTTONDBLCLK: HDR}
  handlers = {tray: on_click, wheel: on_scroll, level_ready: brightness_bar, night_changed: apply_night, hdr_done: lambda code, _: set_hdr(code), wc.WM_TIMER: on_timer, gui.RegisterWindowMessage('TaskbarCreated'): lambda *_: on_timer(refresh_timer, 0)}
  def dispatch(_, msg, w, l):  # or pythonw would lose errors
    try: return handlers[msg](w, l) or 0
    except Exception as e: return _report('lightt', e) and 0
  gui.SetWindowLong(window, wc.GWL_WNDPROC, dict.fromkeys(handlers, dispatch))
  pool = ThreadPoolExecutor(max_workers=1)
  try:
    publish_icon()
    threading.Thread(target=watch, daemon=True).start()
    with Listener(win32_event_filter=wheel_hook):
      on_timer(refresh_timer, 0)
      user.SetTimer(hwnd, refresh_timer, 1500, None)
      gui.PumpMessages()
  finally:
    pool.shutdown(wait=False, cancel_futures=True)
    with suppress(gui.error):
      gui.Shell_NotifyIcon(gui.NIM_DELETE, (window, 1))
    gui.DestroyWindow(window)

if __name__ == '__main__':
  _instance_mutex = CreateMutex(None, False, r'Local\lightt')
  if ct.GetLastError() != 183:
    main()
    ct.windll.kernel32.ExitProcess(0)  # No wait for unanswered brightness calls