Warwin - an iPhone emulator for Windows
=======================================

Warwin runs the real iPhone operating system (iOS) in a window on your PC.

STARTING
  Double-click Warwin.exe.

  The first time, Warwin sets everything up for you and shows each step:
   - If you don't have the Rio terminal, it downloads Rio's official portable version into
     runtime\rio (for your user only, no admin rights). If that fails, it uses the normal
     Windows terminal.
   - It checks your graphics card, free disk space (about 60 GB) and internet connection.
   - With no iPhone yet, it offers to make one (and starts by itself after 15 seconds): it
     downloads iOS from Apple (about 12 GB), installs it and starts your iPhone. This takes
     2-3 hours. You can press q or close the window at any time; the next start continues
     where it stopped.
  Tip: if you already have Apple's two .ipsw files, put them in the downloads folder first.

  After that, your iPhone starts in about two minutes, unlocked on the Home Screen.
  Existing phones use the native launcher by default. Set WARWIN_PYTHON=1 to
  use the Python launcher. Use WARWIN_SPLASH=0 to skip the startup splash.
  Warwin.exe --headless starts a stopped phone without a phone window.

IN THE WARWIN WINDOW
  s  save a screenshot (into the screenshots folder)
  i  install apps: choose local .ipa files or search with ipatool
  h  restart without the phone window, or restart with it again
  m  start or stop the local MCP server; the terminal shows its URL
  c  register Warwin with installed Claude Code, Codex, omp and OpenCode clients
  r  restart the iPhone
  d  close this window but keep the iPhone running (open Warwin.exe again to come back)
  q  shut the iPhone down

  Choose Open the App Store in Warwin from Install App. Setup, sign-in and
  search stay in this terminal. You can remember the local ipatool keyring
  passphrase in Windows Credential Manager.
  Files go in downloads\apps. Warwin queues a downloaded IPA only if you
  confirm. Apps that require App Store installation still need the App Store.
  PowerShell also supports Warwin.exe --ipatool search or download.

IN THE IPHONE WINDOW
  Right-side buttons: Home, App Switcher, Lock, Screenshot.
  Keep the Warwin terminal open to use Install App, Restart, and Quit.
  click = tap            drag = swipe              mouse wheel = scroll
  right-click = long press                         Ctrl + wheel = pinch to zoom
  middle-click or Ctrl+Shift+H = Home              Ctrl+Shift+A = app switcher
  Ctrl+L = lock          Ctrl+S = screenshot
  Ctrl+C / V / X / Z / A = copy / paste / cut / undo / select all inside iOS

FOLDERS
  phones\       your virtual iPhones
  screenshots\  screenshots you take
  logs\         a log of each session (useful if something goes wrong)
  downloads\    Apple's iOS files (can be deleted once your iPhone is made)
  cache\        the graphics cache and setup work files (safe to delete)
  runtime\      the emulator and its helpers (don't change)

YOU NEED
  Windows 11 (64-bit), 8+ CPU cores, 16 GB RAM, a Vulkan graphics card with current drivers,
  about 60 GB free disk space, and internet for the first start.
