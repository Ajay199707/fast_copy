# TurboCopy

A fast, low-impact Windows desktop utility for copying, moving, zipping, and extracting large folders and files—with direct Windows Explorer right-click integration.

## Features

- **Fast Multi-Threaded File Transfer**
  - Uses native Windows `CopyFileExW` when uncapped (supporting server-side SMB copy and `COPY_FILE_NO_BUFFERING` for files >= 8 MB) and parallel `os.scandir()` directory scanning.
  - Three performance modes: **Low Impact (8 workers)**, **Balanced (16 workers)**, and **Max Speed (32 workers)**.
  - Optional **Speed Cap (MB/s)** using a thread-safe token bucket limiter.
  - Live progress bar (bytes copied, GB/MB progress, speed, and ETA) with **Pause/Resume** and **Cancel**.
- **Windows Explorer Right-Click Menu**
  - Click **Add to Right-Click Menu** once to register:
    - **Copy with TurboCopy** (right-click a folder)
    - **Paste with TurboCopy** (copy files/folders with `Ctrl+C`, then right-click inside a folder)
    - **Zip with TurboCopy** (right-click any file or folder)
    - **Zip Clipboard Here with TurboCopy** (copy with `Ctrl+C`, then right-click inside destination)
    - **Extract with TurboCopy** (right-click any `.zip` file)
- **Fast Zip & Parallel Extract**
  - **Fast Zip**: Parallel file reading with `ZIP_STORED` (fastest) by default, or optional `Compress Zip` (`ZIP_DEFLATED` level 1) and Zip64 support for >4 GB archives.
  - **Extract Zip**: Multi-threaded `.zip` extraction with Zip-Slip path protection.
- **Sync, Move & Conflict Options**
  - **Incremental Sync** (skips unchanged files by size and timestamp).
  - **Move** mode (deletes source files only after verified copy).
  - **If Exists** conflict policy: `Overwrite`, `Skip`, or `Keep Both`.
  - Skips locked/unreadable files without aborting the whole transfer and writes `%LOCALAPPDATA%\TurboCopy\last_error_log.txt`.
  - Saves your preferences in `%LOCALAPPDATA%\TurboCopy\settings.json` and supports **Auto-close right-click jobs**.

## Run from Source

Requires Python 3.10+ on Windows (`tkinter` included with standard Python; `tkinterdnd2` is optional for drag-and-drop).

```powershell
python fast_copier.py
```

## Build Standalone `.exe`

```powershell
pip install pyinstaller
pyinstaller --onefile --windowed --name TurboCopy fast_copier.py
```

Run `dist\TurboCopy.exe` and click **Add to Right-Click Menu** to use TurboCopy without Python installed.
