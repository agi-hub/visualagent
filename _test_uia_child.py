import ctypes
import time
import uiautomation as uia

user32 = ctypes.windll.user32
uia = uia

root = uia.GetRootControl()
target = None
for c in root.GetChildren():
    if 'Notepad' in (c.Name or '') or '记事本' in (c.Name or ''):
        target = c
        break
if target is None:
    print('no notepad')
    raise SystemExit

target.SetFocus()
time.sleep(0.5)

# keybd_event: Alt down, F down, F up, Alt up
user32.keybd_event(0x12, 0, 0, 0)      # ALT down
user32.keybd_event(0x46, 0, 0, 0)      # F down
user32.keybd_event(0x46, 0, 2, 0)      # F up
user32.keybd_event(0x12, 0, 2, 0)      # ALT up
time.sleep(1.2)

found = False
for c in root.GetChildren():
    cn = c.ClassName or ''
    if '32768' in cn:
        found = True
        try:
            r = c.BoundingRectangle
            print('POPUP rect:', r.left, r.top, r.width(), r.height(),
                  'hwnd:', c.NativeWindowHandle)
            for it in c.GetChildren()[:10]:
                ir = it.BoundingRectangle
                print('  ', it.ControlTypeName, repr(it.Name)[:16],
                      ir.left, ir.top, ir.width(), ir.height())
        except Exception as e:
            print('  ERR', repr(e)[:80])
if not found:
    print('no #32768 popup window present')
