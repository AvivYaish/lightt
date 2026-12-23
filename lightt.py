# Usage: left-click for night light, middle-click for HDR, double left-click for both, scroll for night light strength, hold right for 0.25s and scroll for brightness.
# Installation: `python -m pip install pywin32 pynput`
# For external screen brightness control, install PowerToys and keep Power Display running: https://github.com/microsoft/PowerToys/releases
import ctypes as ct, json, os, re, struct, subprocess as sp, sys, threading, time, traceback, winreg as reg
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import cache
from ctypes import wintypes as wt

import commctrl as cc, pythoncom, win32com.client, win32con as wc, win32event, win32gui as gui, win32process
from pynput.mouse import Listener

_KEY = r'Software\Microsoft\Windows\CurrentVersion\CloudStore\Store\DefaultAccount\Current\default${0}\{0}'
_BODY, _LIST, _PREVIEW = b'CB\1\0', b'\x2a\x2b\x0e', b'\xc2\x46\1'
_HEAD = _BODY + b'\x0a\2\1\0\x2a\6'
_UINT = rb'(?:[\x80-\xff]{0,8}[\0-\x7f]|[\x80-\xff]{9}[\0\1])'
_CLOCK = rb'(?:\x0e[\0-\x17])?(?:\x2e[\0-\x3b])?\0'
_RECORD = rb'%s(?P<stamp>%s)%s(?P<size>%s)(?P<body>%s%%s\0)\0\0\0' % (re.escape(_HEAD), _UINT, re.escape(_LIST), _UINT, re.escape(_BODY))
_STATE = rb'(?P<on>\x10\0|)(?:\xd0\x0a[\0\2])?(?:\xc6\x14%s)?(?P<usable>\xc2\x1e\1|)' % _UINT
_SETTINGS = (rb'(?P<schedule>(?:\x02[\0\1])?(?:\xc2\x0a[\0\1])?(?:\xca\x14%s)?(?:\xca\x1e%s)?)'
             rb'(?:\xcf\x28(?P<temp>%s))?(?P<solar>(?:\xca\x32%s)?(?:\xca\x3c%s)?)(?P<preview>\xc2\x46[\0\1]|)'
             % (_CLOCK, _CLOCK, _UINT, _CLOCK, _CLOCK))
_STEP, _LINGER = 5, 1.2  # For Night Light strength and brightness alike: percent per wheel notch, seconds the bar stays after the last input
_stamps, _failures, _tray = {}, {}, []  # _tray: (window, icon id) once the window exists
_user = ct.WinDLL('user32')  # Own instance: return types set here don't leak to other libraries
_user.CreateIcon.restype = wt.HICON

_step = lambda level, steps: max(0, min(100, level + _STEP * steps))
_decode_uint = lambda raw: sum((byte & 127) << (7 * index) for index, byte in enumerate(raw))
_encode_uint = lambda value: bytes((value >> i & 127) | (128 if value >> (i + 7) else 0) for i in range(0, max(1, value.bit_length()), 7))

class _IconId(ct.Structure):  # NOTIFYICONIDENTIFIER, laid out for 32- or 64-bit Python alike
  _fields_ = ('size', wt.DWORD), ('window', wt.HWND), ('id', wt.UINT), ('guid', ct.c_byte * 16)

def _in_explorer(point) -> bool:  # Tray icons live in Explorer's windows; checking that takes no call into Explorer
  with suppress(gui.error): return win32process.GetWindowThreadProcessId(gui.WindowFromPoint(point))[1] == win32process.GetWindowThreadProcessId(gui.FindWindow('Shell_TrayWnd', None))[1]
  return True  # No taskbar found: ask for the icon's place as before

def _shell(operation, *fields):  # Every tray call: add, modify, probe, popup, delete
  gui.Shell_NotifyIcon(operation, (*_tray, *fields))

def _report(source, error=None):  # Print new failure and show in a tray popup
  text = error and (f'{type(error).__name__}: {error}' if isinstance(error, BaseException) else str(error))
  if text and _failures.get(source) != text:
    if sys.stderr:  # None under pythonw
      print(f'lightt: {source}: {text}', file=sys.stderr, flush=True)
      if isinstance(error, BaseException): traceback.print_exception(error, file=sys.stderr)
    with suppress(gui.error, TypeError, ValueError): _shell(gui.NIM_MODIFY, gui.NIF_INFO, 0, 0, '', text[:255], 15000, f'lightt: {source}'[:63], gui.NIIF_WARNING)
  _failures[source] = text
  return text

@cache
def _find_cli():
  folders = os.environ.get('PATH', '') + os.path.expandvars(r';%LOCALAPPDATA%\PowerToys\bin;%ProgramFiles%\PowerToys\bin')  # default installs
  for root, key in ((reg.HKEY_CURRENT_USER, 'Environment'), (reg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment')):
    with suppress(OSError), reg.OpenKey(root, key) as k: folders += ';' + reg.ExpandEnvironmentStrings(reg.QueryValueEx(k, 'Path')[0])
  return next((p for d in folders.replace('"', '').split(';') if os.path.isabs(d) and os.path.isfile(p := os.path.join(d, 'PowerToys.PowerDisplay.CLI.exe'))), None)
_cli = lambda: path if (path := _find_cli()) and os.path.isfile(path) else _find_cli.cache_clear() or _find_cli()  # Search again only when missing

def _record(layout: bytes, change=None, *, preview=False) -> re.Match[bytes]:
  name = 'windows.data.bluelightreduction.' + ('settings' if layout == _SETTINGS else 'bluelightreductionstate')
  with reg.OpenKey(reg.HKEY_CURRENT_USER, _KEY.format(name), 0, reg.KEY_QUERY_VALUE | (reg.KEY_SET_VALUE if change else 0)) as key:
    raw, kind = reg.QueryValueEx(key, 'Data')
    record = re.fullmatch(_RECORD % layout, raw) if kind == reg.REG_BINARY else None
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

def _level(record) -> int:  # Night Light strength in percent, as in Settings: 0 is 6500 K, 100 is 1200 K
  value = _decode_uint(record['temp'] or b'')
  return round((6500 - (value // 2 if value in range(2400, 13001, 2) else 4000)) / 53)

def change_night_light(steps: int | None = None) -> tuple[bool, int | None]:  # None reads, 0 toggles, others change strength
  def flip(record):
    ticks = _encode_uint(time.time_ns() // 100 + 116_444_736_000_000_000)
    return _BODY + (b'' if record['on'] else b'\x10\0') + b'\xd0\x0a\2\xc6\x14' + ticks + record['usable'] + b'\0'
  on = bool(_record(_STATE, flip if steps == 0 else None)['on'])
  def adjust(record):
    if (target := _step(_level(record), steps)) != _level(record) or record['preview'] == _PREVIEW:
      return _BODY + record['schedule'] + b'\xcf\x28' + _encode_uint(2 * (6500 - 53 * target)) + record['solar'] + (_PREVIEW if on else b'') + b'\0'
  return on, _level(_record(_SETTINGS, adjust, preview=on)) if steps else None

@cache  # Keep 12 icons instead of redrawing 4096 pixels per change
def _icon(night: bool | None, hdr: int) -> int:
  color = {None: b'\xa7\xa7\xa7\xff', True: b'\xff\xc2\x82\xff', False: b'\x21\xb3\xff\xff'}[night]
  def pixel(x, y):
    distance = (x - 52)**2 + (y - 11)**2
    if distance < 64 and (hdr == 0 or hdr == 1 and distance > 25):
      return b'\xbf\xf2\x54\xff' if hdr == 0 else b'\xa7\xa7\xa7\xff'
    return color if (x - 28)**2 + (y - 33)**2 < 576 and not (night and (x - 40)**2 + (y - 27)**2 < 484) else bytes(4)
  return _user.CreateIcon(None, 64, 64, 1, 32, bytes(512), b''.join(pixel(x, y) for y in range(64) for x in range(64)))

def _paths() -> dict[bytes, bool] | None:  # Screens showing a desktop (target adapter LUID + id): whether built-in
  n, m = wt.UINT(), wt.UINT()
  for _ in range(3):  # Paths can change between sizing and querying while displays change
    error = _user.GetDisplayConfigBufferSizes(2, ct.byref(n), ct.byref(m))
    paths, modes = ct.create_string_buffer(72 * n.value), ct.create_string_buffer(64 * m.value)
    if (error := error or _user.QueryDisplayConfig(2, ct.byref(n), paths, ct.byref(m), modes, None)) != 122: break
  return None if error else {paths.raw[72 * i + 20:72 * i + 32]: struct.unpack_from('<I', paths, 72 * i + 36)[0] in (6, 11, 13, 0x80000000) for i in range(n.value)}  # LVDS, eDP, UDI, internal

def _hdr(toggle=False) -> int:  # Return, as found before any toggle: 0 on, 1 off, 2 unsupported, 3 unavailable
  if (screens := _paths()) is None: return 3
  def call(target, kind, size, value=0):  # kinds: 9/15 read advanced colour, 10/16 set it (15 and 16 since Windows 11 24H2)
    packet = ct.create_string_buffer(struct.pack('<II12sI', kind, size, target, value), size)
    if not getattr(_user, 'DisplayConfig%sDeviceInfo' % ('Set' if kind in (10, 16) else 'Get'))(packet):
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
  return 1 - on

_wmi = cache(lambda: pythoncom.CoInitialize() or win32com.client.GetObject(r'winmgmts:\\.\root\wmi'))  # Connect once (this is slow)

def _builtin(steps, known) -> dict[str, int]:  # Built-in panels don't use DDC/CI but WMI exposes brightness
  try:
    levels = {m.InstanceName: m.CurrentBrightness for m in _wmi().InstancesOf('WmiMonitorBrightness') if m.Active}
    if not steps: return _report('Built-in brightness') or levels
    targets = {name: _step(known.get(name, level), steps) for name, level in levels.items()}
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
  _user.SetProcessDpiAwarenessContext(ct.c_void_p(-4))
  gui.InitCommonControls()
  size, bounds, popup, dpi = wt.SIZE(), wt.RECT(), wt.RECT(), wt.UINT(base := _user.GetDpiForSystem())  # 360x30 at the sign-in screen's scale
  window = gui.CreateWindowEx(wc.WS_EX_TOPMOST | wc.WS_EX_NOACTIVATE | wc.WS_EX_TOOLWINDOW, cc.PROGRESS_CLASS, '', wc.WS_POPUP | cc.PBS_SMOOTH, 0, 0, 0, 0, 0, 0, 0, None)
  hwnd, icon_id, _tray[:] = wt.HWND(window), _IconId(ct.sizeof(_IconId), window, 1), (window, 1)
  ct.windll.uxtheme.SetWindowTheme(hwnd, '', '')
  tray, wheel, level_ready, night_changed, refresh_timer, popup_timer, NIGHT, HDR, EXIT = *range(wc.WM_APP, wc.WM_APP + 4), 0x5001, 0x5100, 1, 2, 3
  state, shown, remainder, skip_release = (None, 3), None, [0, 0, 0], False  # Remainder: night, brightness, pending night steps
  gesture, jobs, hide_at, released, watching = None, [], 0.0, -9.0, False
  events, listener, hooked, cursor = [], None, [0, 0], None  # hooked: mouse events the hook saw by now, and by the last check

  def post(message, w=0, l=0):  # From any thread; never raises into the mouse hook or a finished job
    with suppress(gui.error): gui.PostMessage(window, message, w, l)
  def publish_icon(new_state=None):  # Retry if explorer drops or times out tray calls while displays change
    nonlocal state, shown
    state = new_state or state
    for operation in (gui.NIM_MODIFY, gui.NIM_ADD) if state != shown else ():
      with suppress(gui.error):
        _shell(operation, gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP | 0x80, tray, _icon(*state), 'lightt')  # NIF_SHOWTIP
        if operation == gui.NIM_ADD: _shell(gui.NIM_SETVERSION, 0, 0, 0, '', '', 4)  # Version 4 reports keyboard and touch menu requests
        shown = _report('Tray icon') or state
        return
    if state != shown: _report('Tray icon', "Explorer didn't accept tray icon, retrying every 1.5s")
  def update_night(steps=None):
    on = level = None
    try: on, level = change_night_light(steps)
    except (OSError, ValueError, RuntimeError) as e: _report('Night Light', e)
    else: _report('Night Light')
    publish_icon((on, state[1]))
    if level is not None: show_level(level, night=True)
  def show_menu(point):
    update_night()
    menu = gui.CreatePopupMenu()
    try:
      for flags, command, text in ((0, NIGHT, 'Night Light: ' + {None: 'Unknown', False: 'Off', True: 'On'}[state[0]]), (wc.MF_GRAYED if state[1] >= 2 else 0, HDR, 'HDR: ' + ('On', 'Off', 'Unsupported', 'Unavailable')[state[1]]), (0, EXIT, 'Exit')):
        gui.AppendMenu(menu, flags, command, text)
      with suppress(gui.error): gui.SetForegroundWindow(window)  # Show menu even if refused
      command = gui.TrackPopupMenu(menu, wc.TPM_RIGHTBUTTON | wc.TPM_RETURNCMD | wc.TPM_NONOTIFY, *point, 0, window, None)
    finally:
      gui.DestroyMenu(menu), post(wc.WM_NULL)
    actions.get(command, bool)()
  def on_click(anchor, event):  # Tray message: event in the low word and, for version 4, where to open a menu in anchor
    nonlocal skip_release
    button = event & 0xffff
    if button == wc.WM_CONTEXTMENU:  # From keyboard or touch: mouse right-clicks are on_scroll's, which tells them from holds
      if time.monotonic() > released + 1: show_menu((ct.c_short(anchor).value, ct.c_short(anchor >> 16).value))
    elif (action := actions.get(clicks.get(button))) and (button != wc.WM_LBUTTONUP or not skip_release): action()
    if button in (wc.WM_LBUTTONDOWN, wc.WM_LBUTTONUP, wc.WM_LBUTTONDBLCLK):
      skip_release = button == wc.WM_LBUTTONDBLCLK  # First release already toggled Night Light
  def brightness(steps, baseline, ready_at):
    known = ((not baseline.exception() and baseline.result()) or brightness(0, None, 0)) if steps else {}
    if steps and not known: return {}
    outside = {n: v for n, v in known.items() if n.isdigit()}  # Power Display numbers monitors
    screens = (_paths() or {0: True, 1: False}).values()  # Built-in or not; try both kinds if unknown
    levels = (_builtin(steps, known) if any(screens) else {}) | (external(steps, outside) if outside or not steps and not all(screens) else {})
    time.sleep(0 if steps else max(0, ready_at - time.monotonic()))
    return levels
  def external(steps, known):
    source = 'Power Display' if not steps else 'Power Display change'  # Apart, or each good reading would let a refused change pop up again
    args = ('up' if steps > 0 else 'down', '-n', ','.join(known), '--brightness', '--step', str(_STEP * abs(steps))) if steps else ('get', '--setting', 'brightness')
    try:
      if not (cli := _cli()): raise FileNotFoundError('PowerToys.PowerDisplay.CLI.exe not found, install to control external screens.')
      run = sp.run([cli, *args, '--json'], stdin=sp.DEVNULL, capture_output=True, encoding='utf-8', errors='replace', creationflags=sp.CREATE_NO_WINDOW, timeout=5 + 3 * len(known))
      if run.returncode or not (replies := [json.loads(line) for line in run.stdout.splitlines() if line.startswith('{')]) or any(r.get('isError') for r in replies):
        raise RuntimeError((run.stderr.strip() or run.stdout.strip())[:200] or f'exit code {run.returncode}')
      if not steps:
        levels = {str(m['monitor']['number']): int(s['display'][:-1]) for m in replies[0]['monitors'] for s in m['settings'] if s['supported'] and s['display']}
        _report(source, sum(not b for b in (_paths() or {}).values()) > len(levels) and 'An external screen has no brightness reading. Is Power Display running, with DDC/CI on in the screen menu?')
        return levels
      if (actual := {str(r['monitor']['number']): int(r['afterDisplay'][:-1]) for r in replies}).keys() == known.keys(): return _report(source) or actual
      known = known | actual
    except Exception as e: _report(source, e)  # Any tool, timeout, or output problem
    return known | {n: v for n, v in external(0, {}).items() if n in known} if steps else {}
  def brightness_bar(steps=0, _=0):
    if jobs and jobs[-1][1].done(): jobs[:] = jobs[-1:]
    if gesture and (steps or not jobs):
      if len(jobs) > 1 and steps * jobs[-1][0] > 0 and jobs[-1][1].cancel(): steps += jobs.pop()[0]  # merge queued steps
      jobs.append((steps, job := pool.submit(brightness, steps, jobs[-1][1] if jobs else None, gesture)))
      job.add_done_callback(lambda _: post(level_ready))
    if jobs and jobs[0][1].done() and not _report('Brightness', jobs[0][1].exception()) and (levels := jobs[0][1].result().values()):
      for steps, _ in jobs[1:]:
        levels = [_step(level, steps) for level in levels]
      show_level(round(sum(levels) / len(levels)))
  def on_scroll(now, event, position):  # now: the hook's clock, so a busy window can't stretch a click into a hold
    nonlocal gesture, jobs, hide_at, released
    inside = lambda: _in_explorer(position) and not ct.windll.shell32.Shell_NotifyIconGetRect(ct.byref(icon_id), ct.byref(bounds)) and gui.PtInRect((bounds.left, bounds.top, bounds.right, bounds.bottom), position)  # Asks Explorer: only when the answer matters
    if event == wc.WM_RBUTTONDOWN:
      gesture, jobs, remainder[1] = now + 0.25 if inside() else False, [], 0
      brightness_bar()
    elif event == wc.WM_RBUTTONUP or gesture is not None and not (_user.GetAsyncKeyState(1) | _user.GetAsyncKeyState(2)) & 0x8000:
      deadline, gesture, jobs, hide_at, released = gesture, None, [], hide_at or now + _LINGER, now
      if event == wc.WM_RBUTTONUP and deadline and now < deadline and inside():
        show_menu(gui.GetCursorPos())
    elif gesture and now >= gesture or gesture is None and inside():
      held = gesture is not None
      remainder[held] += ct.c_short(event >> 16).value
      if steps := int(remainder[held] / wc.WHEEL_DELTA):
        remainder[held] -= steps * wc.WHEEL_DELTA
        if held:
          brightness_bar(steps)
        else:  # Apply notches arriving while busy together
          remainder[2] += steps
          if remainder[2] == steps: post(night_changed)
  def show_level(level, night=False):
    nonlocal hide_at
    if night or hide_at is not None or level != gui.SendMessage(window, cc.PBM_GETPOS, 0, 0):
      exclude, middle = bounds, (bounds.left + bounds.right) // 2
      with suppress(gui.error):
        host = gui.GetAncestor(gui.WindowFromPoint((middle, (bounds.top + bounds.bottom) // 2)), wc.GA_ROOT)
        if host and gui.GetClassName(host) in ('NotifyIconOverflowWindow', 'TopLevelWindowForOverflowXamlIsland'):
          exclude = wt.RECT(*gui.GetWindowRect(host))
      anchor = wt.POINT(middle, exclude.top)
      ct.windll.shcore.GetDpiForMonitor(ct.c_void_p(_user.MonitorFromPoint(anchor, 2)), 0, ct.byref(dpi), ct.byref(wt.UINT()))  # Scale to tray's screen
      size.cx, size.cy = 360 * dpi.value // base, 30 * dpi.value // base
      gui.SetWindowRgn(window, region := gui.CreateRoundRectRgn(0, 0, size.cx + 1, size.cy + 1, size.cy, size.cy), True)
      region.Detach()  # The window owns it now: pywin32 mustn't delete it
      if _user.CalculatePopupWindowPosition(ct.byref(anchor), ct.byref(size), wc.TPM_CENTERALIGN | wc.TPM_BOTTOMALIGN | 0x10000, ct.byref(exclude), ct.byref(popup)):  # TPM_WORKAREA
        gui.SendMessage(window, cc.PBM_SETBARCOLOR, 0, 0x206AB6 if night else 0xD98232)
        gui.SendMessage(window, cc.PBM_SETPOS, level, 0)
        gui.SetWindowPos(window, wc.HWND_TOPMOST, popup.left, popup.top, size.cx, size.cy, wc.SWP_NOACTIVATE | wc.SWP_SHOWWINDOW)
        hide_at = time.monotonic() + _LINGER if night else None
        _user.SetTimer(hwnd, popup_timer, 100, None)
  def on_timer(timer, _=0):
    nonlocal state, shown, cursor
    if timer == refresh_timer:
      state = state[0], _hdr()
      _report('HDR', state[1] == 3 and "Windows didn't report the screens' HDR state")
      try: _shell(gui.NIM_MODIFY, gui.NIF_MESSAGE, tray)  # Fails if Explorer lost icon
      except gui.error: shown = None
      with suppress(gui.error):
        if (position := gui.GetCursorPos()) != cursor and hooked[0] == hooked[1]: install_hook()  # First time, or Windows dropped a hook that once answered slowly
        cursor, hooked[1] = position, hooked[0]
      update_night() if not watching else publish_icon()  # Poll Night Light only without the registry watcher
    elif timer == popup_timer and hide_at is not None and time.monotonic() >= hide_at:
      _user.KillTimer(hwnd, timer), gui.ShowWindow(window, wc.SW_HIDE)
    elif timer == popup_timer:
      if gesture: on_scroll(time.monotonic(), 0, (0, 0))  # Releases over elevated windows never reach hook: end the gesture here
      gui.SetWindowPos(window, wc.HWND_TOPMOST, 0, 0, 0, 0, wc.SWP_NOMOVE | wc.SWP_NOSIZE | wc.SWP_NOACTIVATE)
  def apply_night(*_):  # Pending scroll steps and refresh when Night Light changed
    steps, remainder[2] = remainder[2], 0
    update_night(steps or None)
  def watch():  # Refresh as soon as Night Light changes anywhere (Action Center, Settings, schedule)
    nonlocal watching
    try:
      changed = win32event.CreateEvent(None, False, False, None)
      with reg.OpenKey(reg.HKEY_CURRENT_USER, _KEY.rsplit('\\', 2)[0], 0, reg.KEY_NOTIFY) as key:
        while not (code := ct.windll.advapi32.RegNotifyChangeKeyValue(ct.c_void_p(int(key)), True, 4, ct.c_void_p(changed.handle), True)):  # REG_NOTIFY_CHANGE_LAST_SET
          watching = True
          post(night_changed)  # After watching again, so nothing changes unseen. Skip HDR/tray checks (other settings share this)
          win32event.WaitForSingleObject(changed, win32event.INFINITE)
      raise ct.WinError(code)
    except (OSError, gui.error) as e: _report('Night Light updates', e)
    watching = False  # The 1.5 s check takes over
  def wheel_hook(message, data):  # Runs for every mouse event anywhere: keep it tiny
    hooked[0] += 1
    if message in (wc.WM_MOUSEWHEEL, wc.WM_RBUTTONDOWN, wc.WM_RBUTTONUP):
      events.append((time.monotonic(), data.mouseData if message == wc.WM_MOUSEWHEEL else message, (data.pt.x, data.pt.y)))
      post(wheel)
    return False
  def install_hook():
    nonlocal listener
    if listener: listener.stop(), listener.join(1)  # Never two hooks: each would report every event
    listener = Listener(win32_event_filter=wheel_hook)
    listener.start()
  def drain(*_):
    while events: on_scroll(*events.pop(0))

  actions = {NIGHT: lambda: update_night(0), HDR: lambda: hdr_pool.submit(_hdr, True).add_done_callback(lambda job: job.cancelled() or (_report('HDR switch', job.exception()), post(wc.WM_TIMER, refresh_timer))), EXIT: lambda: gui.PostQuitMessage(0)}
  clicks = {wc.WM_LBUTTONUP: NIGHT, wc.WM_MBUTTONUP: HDR, wc.WM_LBUTTONDBLCLK: HDR}
  handlers = {tray: on_click, wheel: drain, level_ready: brightness_bar, night_changed: apply_night, wc.WM_TIMER: on_timer, gui.RegisterWindowMessage('TaskbarCreated'): lambda *_: on_timer(refresh_timer)}
  def dispatch(_, msg, w, l):  # or pythonw would lose errors
    try: return handlers[msg](w, l) or 0
    except Exception as e: return _report('lightt', e) and 0
  gui.SetWindowLong(window, wc.GWL_WNDPROC, dict.fromkeys(handlers, dispatch))
  pool, hdr_pool = ThreadPoolExecutor(max_workers=1), ThreadPoolExecutor(max_workers=1)  # Brightness (WMI needs one thread), HDR: neither waits for the other
  try:
    publish_icon()  # First, so start-up failures can show their popup
    threading.Thread(target=watch, daemon=True).start()
    on_timer(refresh_timer)  # Also installs the mouse hook
    _user.SetTimer(hwnd, refresh_timer, 1500, None)
    gui.PumpMessages()
  finally:
    if listener: listener.stop()
    for workers in (pool, hdr_pool): workers.shutdown(wait=False, cancel_futures=True)
    with suppress(gui.error): _shell(gui.NIM_DELETE)
    gui.DestroyWindow(window)

if __name__ == '__main__':
  _mutex = ct.WinDLL('kernel32', use_last_error=True).CreateMutexW(None, False, r'Local\lightt')  # Held until exit
  if ct.get_last_error() != 183:  # ERROR_ALREADY_EXISTS: lightt is running
    main()
    os._exit(0)  # No wait for unanswered brightness calls
