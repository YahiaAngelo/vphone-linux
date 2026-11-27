Warwin - an iPhone emulator for Windows
=======================================

Warwin runs the real iPhone operating system (iOS) in a window on your PC.

STARTING
  Double-click Warwin.exe.

  The first time, Warwin sets everything up for you and shows each step: it checks your graphics
  card and disk space, downloads iOS from Apple (about 12 GB), builds your virtual iPhone and
  starts it. This takes a while. If it gets interrupted, just open Warwin.exe again; it continues
  where it stopped.

  Warwin runs in the Rio terminal. If you don't have it, the first start installs it for you (for
  your user only, no admin rights); if that isn't possible, it uses the normal Windows terminal.

  After that, your iPhone starts in about two minutes, unlocked on the Home Screen.

IN THE WARWIN WINDOW
  s  save a screenshot (into the screenshots folder)
  i  install apps: pick .ipa files and they're installed on the iPhone
  r  restart the iPhone
  d  close this window but keep the iPhone running (open Warwin.exe again to come back)
  q  shut the iPhone down

IN THE IPHONE WINDOW
  click = tap            drag = swipe              mouse wheel = scroll
  right-click = long press                         Ctrl + wheel = pinch to zoom
  middle-click or Ctrl+Shift+H = Home              Ctrl+Shift+A = app switcher
  Ctrl+L = lock          Ctrl+S = screenshot
  Ctrl+C / V / X / Z / A = copy / paste / cut / undo / select all inside iOS

FOLDERS
  phones\       your virtual iPhones
  screenshots\  screenshots you take
  logs\         a log of each session (useful if something goes wrong)
  cache\        downloads and the graphics cache (safe to delete; refilled when needed)
  runtime\      the emulator and its helpers (don't change)

YOU NEED
  Windows 11 (64-bit), 8+ CPU cores, 16 GB RAM, a Vulkan graphics card with current drivers,
  about 60 GB free disk space, and internet for the first start.
