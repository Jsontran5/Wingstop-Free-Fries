import contextlib
import gc
import glob
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import undetected_chromedriver as uc
from selenium.webdriver.chrome.service import Service

try:
    import fcntl
except ImportError:
    fcntl = None

_THREAD_LOCK = threading.Lock()
_CACHED_VERSION = {}

RENDER_CHROME_CANDIDATES = (
    "/opt/render/project/.render/chrome/opt/google/chrome/google-chrome",
    "/opt/render/project/.render/chrome/opt/google/chrome/chrome",
)

TEMP_PROFILE_PREFIXES = (
    "panda_uc_",
    "wingstop_chrome_",
    "rubios_chrome_",
    ".org.chromium.",
    ".com.google.Chrome.",
)


class ChromeBusyError(RuntimeError):
    """Raised when another Chrome survey is already running."""


def get_render_chrome_binary():
    """Return Render's Chrome executable path when running on Render, else None."""
    for path in RENDER_CHROME_CANDIDATES:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def get_chrome_version_main(binary_location=None):
    """Detect and cache the installed Chrome major version number."""
    exe = binary_location or get_render_chrome_binary() or uc.find_chrome_executable()
    if not exe or not os.path.exists(exe):
        return None

    if exe in _CACHED_VERSION:
        return _CACHED_VERSION[exe]

    # On Windows, Chrome stores a version-named directory right beside chrome.exe
    parent = os.path.dirname(exe)
    if os.path.isdir(parent):
        versions = [
            int(m.group(1))
            for entry in os.listdir(parent)
            if (m := re.match(r"^(\d+)\.\d+\.\d+\.\d+$", entry))
        ]
        if versions:
            _CACHED_VERSION[exe] = max(versions)
            return _CACHED_VERSION[exe]

    # On Linux/macOS, invoke `<chrome> --version` with a generous timeout
    try:
        out = subprocess.check_output(
            [exe, "--version"],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
        )
        m = re.search(r"(\d+)\.\d+\.\d+", out)
        if m:
            _CACHED_VERSION[exe] = int(m.group(1))
            return _CACHED_VERSION[exe]
    except Exception as e:
        print(f"Warning: could not detect Chrome version from {exe}: {e}")

    return None


def get_cached_driver_path(version_main=None):
    """Download/patch ChromeDriver once per major version and reuse the cached binary."""
    try:
        patcher = uc.Patcher(version_main=version_main or 0)
        ext = ".exe" if os.name == "nt" else ""
        cached_path = os.path.join(
            patcher.data_path, f"uc_driver_v{version_main or 'auto'}{ext}"
        )
        if os.path.exists(cached_path) and patcher.is_binary_patched(cached_path):
            return cached_path
        patcher.auto()
        if os.path.exists(patcher.executable_path):
            shutil.copy2(patcher.executable_path, cached_path)
            os.chmod(cached_path, 0o755)
            return cached_path
    except Exception as e:
        print(f"Warning: could not prepare cached ChromeDriver: {e}")
    return None


def build_chrome_service(version_main=None, log_path=None):
    """Build a Selenium Chrome Service pinned to the cached driver (no Selenium Manager network calls)."""
    driver_path = get_cached_driver_path(version_main)
    kwargs = {}
    if driver_path:
        kwargs["executable_path"] = driver_path
    if log_path:
        kwargs["log_output"] = log_path
    return Service(**kwargs)


def apply_low_memory_chrome_options(options, headless=True, disable_images=True):
    """Apply container-safe, low-RAM Chrome flags suitable for 512 MB Render instances."""
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-software-rasterizer")
    options.add_argument("--window-size=800,600")
    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-background-networking")
    options.add_argument("--disable-default-apps")
    options.add_argument("--disable-sync")
    options.add_argument("--disable-translate")
    options.add_argument("--mute-audio")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disk-cache-size=1")
    options.add_argument("--media-cache-size=1")
    options.add_argument("--renderer-process-limit=1")
    options.add_argument("--js-flags=--max-old-space-size=96")
    options.add_argument(
        "--disable-features=Translate,BackForwardCache,AcceptCHFrame,MediaRouter,OptimizationHints"
    )
    if disable_images:
        options.add_argument("--blink-settings=imagesEnabled=false")

    render_binary = get_render_chrome_binary()
    if render_binary:
        options.binary_location = render_binary


def _kill_linux_chrome_processes(cmdline_substring=None):
    """Safely SIGKILL Chrome/ChromeDriver processes on Linux via /proc without touching sh/gunicorn."""
    if os.name == "nt" or not os.path.isdir("/proc"):
        return

    protected_pids = {1, os.getpid(), os.getppid()}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid in protected_pids:
            continue
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="ignore") as f:
                comm = f.read().strip()
            is_chrome_proc = (
                comm in ("chrome", "chrome_crashpad", "chromedriver", "google-chrome")
                or comm.startswith("uc_driver_")
            )
            if not is_chrome_proc:
                continue
            if cmdline_substring:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmdline = f.read().decode("utf-8", errors="ignore")
                if cmdline_substring not in cmdline:
                    continue
            os.kill(pid, 9)
        except OSError:
            pass


def sweep_zombie_chrome():
    """On Linux, kill any orphaned Chrome/ChromeDriver processes and wipe stale /tmp profiles.

    Must ONLY be called while holding the global chrome_session_lock so no active session is killed.
    """
    if os.name == "nt":
        return

    _kill_linux_chrome_processes()
    time.sleep(0.2)

    tmp_dir = tempfile.gettempdir()
    for prefix in TEMP_PROFILE_PREFIXES:
        for path in glob.glob(os.path.join(tmp_dir, f"{prefix}*")):
            shutil.rmtree(path, ignore_errors=True)
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    gc.collect()


def cleanup_chrome_session(driver=None, user_data_dir=None, log_path=None):
    """Best-effort teardown of a Chrome WebDriver session, its processes, and temp files."""
    browser_pid = getattr(driver, "browser_pid", None) if driver else None
    if driver is not None:
        try:
            driver.quit()
        except Exception:
            pass

    if os.name != "nt":
        if browser_pid:
            try:
                os.kill(browser_pid, 9)
            except Exception:
                pass
        if user_data_dir:
            _kill_linux_chrome_processes(cmdline_substring=user_data_dir)
        time.sleep(0.2)

    if user_data_dir:
        shutil.rmtree(user_data_dir, ignore_errors=True)

    if log_path and os.path.exists(log_path):
        try:
            os.remove(log_path)
        except OSError:
            pass

    gc.collect()


def print_tail_of_log(log_path, max_lines=25):
    """Print the tail of a ChromeDriver log file to aid production debugging."""
    if not log_path or not os.path.exists(log_path):
        return
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-max_lines:]
        if lines:
            print("--- ChromeDriver log tail ---")
            print("".join(lines).rstrip())
            print("-----------------------------")
    except Exception:
        pass


@contextlib.contextmanager
def chrome_session_lock(wait_seconds=0):
    """Serialize Chrome runs across threads and processes to stay within 512 MB RAM."""
    acquired_thread = _THREAD_LOCK.acquire(
        blocking=(wait_seconds > 0),
        timeout=wait_seconds if wait_seconds > 0 else -1,
    )
    if not acquired_thread:
        raise ChromeBusyError(
            "Another survey is already running. Please try again in a minute."
        )

    lock_file = None
    try:
        if fcntl is not None:
            lock_path = os.path.join(tempfile.gettempdir(), "wff_chrome.lock")
            lock_file = open(lock_path, "w")
            deadline = time.monotonic() + wait_seconds
            while True:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ChromeBusyError(
                            "Another survey is already running. Please try again in a minute."
                        )
                    time.sleep(0.25)

        sweep_zombie_chrome()
        yield
    finally:
        if lock_file is not None:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                lock_file.close()
            except Exception:
                pass
        _THREAD_LOCK.release()
