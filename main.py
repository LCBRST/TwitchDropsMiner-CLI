"""
TwitchDropsMiner — CLI entry point.

The original `main.py` was tkinter-based; this version is purely terminal-driven.
Set the env var `TDM_GUI=1` to opt back into the original GUI build.
"""

from __future__ import annotations

import io
import os
import sys
import signal
import asyncio
import logging
import argparse
import warnings
import traceback
from datetime import datetime
from logging.handlers import RotatingFileHandler


def _configure_ssl_contexts_once() -> None:
    """
    Stop truststore from reloading the system CA store on every connection.

    ``truststore.inject_into_ssl()`` wraps ``SSLContext.wrap_bio`` so that the
    operating system's certificate store is configured each time a context is
    wrapped, and asyncio wraps the context once per *connection*. That means
    every new TLS connection re-reads and re-parses the whole CA bundle: ~20 ms
    of CPU here, and the miner opens a new connection for every stream segment
    it watches. The store does not change while the process runs, so configuring
    each context the first time it is used is enough; the platform-specific
    peer verification still runs for every connection.

    Keyed on the context, not on the connector: aiohttp reuses one context per
    connector, but creates a connector per session (the imported browser
    session and the saved login have one each).
    """
    import ssl
    import threading
    import weakref

    try:
        from truststore._api import _configure_context, _original_SSLContext
    except (ImportError, AttributeError):
        # A truststore version without the private pieces we rely on: keep its
        # (slower, but correct) behaviour rather than guessing.
        return
    if getattr(_configure_context, "__module__", "") != "truststore._openssl":
        # Windows and macOS implement this hook by disabling the built-in
        # verification for the duration of the wrap, because their own check
        # runs after the handshake. Skipping that disable would break them,
        # and the hook is cheap there anyway - only the OpenSSL implementation
        # re-reads the CA bundle, so only it is safe to call once.
        return

    configured: weakref.WeakSet = weakref.WeakSet()
    lock = threading.Lock()

    def wrap_bio(self, *args, **kwargs):
        ctx = getattr(self, "_ctx", None)
        if ctx is None:
            # Not a truststore context; nothing to configure.
            return _original_SSLContext.wrap_bio(self, *args, **kwargs)
        if self not in configured:
            with lock:
                if self not in configured:
                    with _configure_context(ctx):
                        configured.add(self)
        return ctx.wrap_bio(*args, **kwargs)

    ssl.SSLContext.wrap_bio = wrap_bio


def _reap_orphans_now() -> None:
    """
    Collect reparented children, without touching the worker.

    Called only when no worker of ours is running: at that moment every child
    this process has is an orphan from the previous one (a browser's renderers
    survive the worker for an instant, or longer if it was killed outright),
    so a waitpid(-1) cannot steal the status of a process somebody is waiting
    for.
    """
    if os.name != "posix":
        return
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except (ChildProcessError, OSError):
            return
        if pid == 0:
            return


def _watchdog_supervise() -> int:
    """Supervise a worker process, restarting it after a crash.

    Runs only in the top-level launcher. The worker is spawned with
    ``TDM_WORKER=1`` in its environment so it skips this branch and runs the
    normal entry point. Returns the worker's final exit code.
    """
    import time
    import subprocess

    # Exit codes that mean "don't restart":
    #   0 = clean shutdown, 2 = argparse usage error, 3 = lock held
    #   (another instance running), 4 = settings load failure.
    no_restart = {0, 2, 3, 4}
    env = dict(os.environ)
    env["TDM_WORKER"] = "1"

    # Reconstruct argv so it works both from source (`python main.py`) and from
    # a frozen binary (`./TwitchDropsMiner-CLI`), where sys.argv[0] == sys.executable.
    if sys.argv and os.path.realpath(sys.argv[0]) == os.path.realpath(sys.executable):
        relaunch = [sys.executable, *sys.argv[1:]]
    else:
        relaunch = [sys.executable, *sys.argv]

    delay = 5.0
    while True:
        # Anything the previous worker's browser left behind has had the pause
        # between restarts to die; collect it before the next worker starts.
        _reap_orphans_now()
        start = time.monotonic()
        proc = subprocess.Popen(relaunch, env=env)

        def _forward(signum, _frame):
            try:
                proc.send_signal(signum)
            except Exception:
                pass

        prev_int = signal.signal(signal.SIGINT, _forward)
        prev_term = signal.signal(signal.SIGTERM, _forward)
        try:
            code = proc.wait()
        finally:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
        _reap_orphans_now()

        if code in no_restart:
            return code

        ran = time.monotonic() - start
        try:
            from twitchdropsminer.common.constants import LOG_DIR
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_DIR / "restart.log", "a", encoding="utf8") as fh:
                fh.write(
                    f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\t"
                    f"worker exited (code={code}, ran={ran:.0f}s), "
                    f"restarting in {delay:.0f}s\n"
                )
        except Exception:
            pass
        time.sleep(delay)
        # Back off if the worker keeps crashing immediately after launch.
        delay = 5.0 if ran >= 10 else min(delay * 2, 60.0)


if __name__ == "__main__":
    from multiprocessing import freeze_support
    freeze_support()

    # Crash auto-restart: unless we're already the supervised worker (or the
    # user opted out), re-launch ourselves under a supervisor that restarts us
    # whenever we die (including OOM kills, which the worker can't catch itself).
    if os.environ.get("TDM_WORKER") != "1" and "--no-watchdog" not in sys.argv:
        sys.exit(_watchdog_supervise())

    if sys.version_info < (3, 10):
        raise RuntimeError("Python 3.10 or higher is required")

    try:
        import truststore
        truststore.inject_into_ssl()
        _configure_ssl_contexts_once()
    except ImportError:
        pass

    from twitchdropsminer.common.translate import _
    from twitchdropsminer.core.twitch import Twitch
    from twitchdropsminer.common.settings import Settings
    from twitchdropsminer.common.version import __version__
    from twitchdropsminer.common.exceptions import CaptchaRequired, ReloadRequest, SignInRequired
    from twitchdropsminer.auth.login_server import start_reason
    from twitchdropsminer.common.utils import lock_file
    from twitchdropsminer.common.constants import LOGGING_LEVELS, FILE_FORMATTER, LOG_DIR, LOCK_PATH

    warnings.simplefilter("default", ResourceWarning)

    class ParsedArgs(argparse.Namespace):
        _verbose: int
        _debug_ws: bool
        _debug_gql: bool
        log: bool
        tray: bool
        dump: bool
        shell_enabled: bool
        token: str | None

        @property
        def logging_level(self) -> int:
            return LOGGING_LEVELS[min(self._verbose, 4)]

        @property
        def debug_ws(self) -> int:
            if self._debug_ws:
                return logging.DEBUG
            elif self._verbose >= 4:
                return logging.INFO
            return logging.NOTSET

        @property
        def debug_gql(self) -> int:
            if self._debug_gql:
                return logging.DEBUG
            elif self._verbose >= 4:
                return logging.INFO
            return logging.NOTSET

    parser = argparse.ArgumentParser(
        prog="twitch-drops-miner",
        description="Mine timed Twitch drops from the terminal.",
    )
    parser.add_argument("--version", action="version", version=f"v{__version__} (CLI)")
    parser.add_argument("-v", dest="_verbose", action="count", default=0,
                        help="Increase log verbosity (repeat up to -vvvv)")
    parser.add_argument("--tray", action="store_true",
                        help="Ignored in CLI mode (kept for compatibility)")
    parser.add_argument("--log", action="store_true", help="Tee logs to log.txt")
    parser.add_argument("--dump", action="store_true", help="Dump GQL responses")
    parser.add_argument("--no-shell", dest="shell_enabled", action="store_false",
                        default=True, help="Run without an interactive command prompt")
    parser.add_argument("--no-watchdog", dest="no_watchdog", action="store_true",
                        help="Disable the crash auto-restart supervisor")
    parser.add_argument("--token", default=None,
                        help="Path to a file with an OAuth token to seed cookies.jar")
    parser.add_argument("--debug-ws", dest="_debug_ws", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--debug-gql", dest="_debug_gql", action="store_true",
                        help=argparse.SUPPRESS)
    args: ParsedArgs = parser.parse_args(namespace=ParsedArgs())

    try:
        settings = Settings(args)
    except Exception:
        sys.stderr.write("Failed to load settings:\n")
        sys.stderr.write(traceback.format_exc())
        sys.exit(4)

    def _seed_token(token_path: str) -> None:
        from twitchdropsminer.common.constants import COOKIES_PATH, CLIENT_TYPE_PREFERENCE
        with open(token_path, "r", encoding="utf8") as fh:
            token = fh.read().strip()
        if not token:
            raise ValueError("token file is empty")
        if COOKIES_PATH.exists():
            return
        import aiohttp
        jar = aiohttp.CookieJar()
        # Which client the token belongs to is only known after asking Twitch, so
        # store it under every client the app is able to select - the matching one
        # picks it up on the next start, and the others never look at it.
        for client_info in CLIENT_TYPE_PREFERENCE:
            jar.update_cookies({"auth-token": token}, client_info.CLIENT_URL)
        jar.save(COOKIES_PATH)

    async def main() -> int:
        try:
            _.set_language(settings.language)
        except ValueError:
            pass

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_file = LOG_DIR / f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.log"

        if settings.logging_level > logging.DEBUG:
            logging.getLogger().addHandler(logging.NullHandler())
        log = logging.getLogger("TwitchDrops")
        # Emit INFO+ at minimum so the file log always captures useful state;
        # the console handler is explicitly capped to settings.logging_level.
        log.setLevel(min(settings.logging_level, logging.INFO))
        file_handler = RotatingFileHandler(
            log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf8"
        )
        file_handler.setFormatter(FILE_FORMATTER)
        file_handler.setLevel(logging.INFO)
        log.addHandler(file_handler)
        logging.getLogger("TwitchDrops.gql").setLevel(settings.debug_gql)
        logging.getLogger("TwitchDrops.websocket").setLevel(settings.debug_ws)

        # A previous run that was killed outright could not clean up the browser
        # it owned, and nothing else may still be waiting to. Doing this here,
        # under the instance lock, means a crashed run never leaves browsers
        # accumulating across restarts.
        reaper = None
        try:
            from twitchdropsminer.auth.browser_cdp import (
                clean_stale_profiles,
                kill_orphaned_browsers,
                reap_orphans,
            )

            kill_orphaned_browsers()
            clean_stale_profiles()
            reap_orphans()
            reaper = reap_orphans
        except Exception:
            log.debug("Could not check for browsers left behind by an earlier run")

        if reaper is not None and os.getpid() == 1:
            # This process is the container's init: every process a browser or
            # a crashed worker orphans is reparented here, and nothing else
            # reaps them. A slow sweep keeps `top` free of zombies without
            # racing the child watcher, which is told which pids it owns.
            async def _reap_loop(collect=reaper) -> None:
                while True:
                    await asyncio.sleep(60)
                    collect()

            asyncio.create_task(_reap_loop(), name="reap-orphans")

        if args.token:
            try:
                _seed_token(args.token)
            except Exception as exc:
                sys.stderr.write(f"warning: --token seed failed: {exc}\n")

        client = Twitch(settings)
        loop = asyncio.get_running_loop()

        # Route unhandled task exceptions and any escaped exception to the file log.
        def _loop_exc_handler(loop, context):
            log.critical(
                f"Event loop exception: {context.get('message', 'unknown')}",
                exc_info=context.get("exception"),
            )

        loop.set_exception_handler(_loop_exc_handler)

        def _sys_excepthook(exc_type, exc_value, exc_tb):
            log.critical("Unhandled exception", exc_info=(exc_type, exc_value, exc_tb))

        sys.excepthook = _sys_excepthook

        if sys.platform != "win32":
            loop.add_signal_handler(signal.SIGINT, lambda *_a: client.gui.close())
            loop.add_signal_handler(signal.SIGTERM, lambda *_a: client.gui.close())

        exit_status = 0
        while True:
            try:
                await client.run()
            except ReloadRequest:
                client.print(_("gui", "status", "exiting"))
                await client.shutdown()
                client = Twitch(settings)
                continue
            except CaptchaRequired:
                exit_status = 1
                client.prevent_close()
                client.print(_("error", "captcha"))
            except SignInRequired as error:
                # Not a crash: there is simply no way in from here, and the
                # address to sign in at - or the reason there is not one - is
                # what the user needs, not a traceback.
                exit_status = 1
                client.prevent_close()
                client.print(
                    _("cli", "signin", "required").format(
                        reason=start_reason(error.reason)
                    )
                )
            except Exception:
                exit_status = 1
                client.prevent_close()
                client.print("Fatal error encountered:\n")
                client.print(traceback.format_exc())
                log.critical("Fatal error encountered", exc_info=True)
            break

        if sys.platform != "win32":
            loop.remove_signal_handler(signal.SIGINT)
            loop.remove_signal_handler(signal.SIGTERM)

        client.print(_("gui", "status", "exiting"))
        await client.shutdown()

        if not client.gui.close_requested:
            client.gui.tray.change_icon("error")
            client.print(_("status", "terminated"))
            client.gui.status.update(_("gui", "status", "terminated"))
            client.gui.grab_attention(sound=True)

        await client.gui.wait_until_closed()
        client.save(force=True)
        client.gui.stop()
        client.gui.close_window()
        return exit_status

    file: io.TextIOWrapper | None = None
    try:
        success, file = lock_file(LOCK_PATH)
        if not success:
            sys.stderr.write(
                "Another instance is already running. "
                "Remove lock.file if you're sure that's wrong.\n"
            )
            sys.exit(3)
        try:
            sys.exit(asyncio.run(main()))
        except KeyboardInterrupt:
            sys.exit(0)
    finally:
        if file is not None:
            file.close()
