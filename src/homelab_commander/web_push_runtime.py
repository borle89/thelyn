"""Opt-in Web UI lifecycle adapter for the existing approval queue.

The notification worker is server-side only. It never authenticates as a
browser, calls HTTP endpoints, refreshes idle sessions, or holds approval state.
"""
from __future__ import annotations

from http.server import ThreadingHTTPServer
import sys
import threading


class PushDispatchWorker:
    def __init__(self, push_service, queue, operator, *, interval=10.0, details=None):
        self.details = details
        self.push_service = push_service
        self.queue = queue
        self.operator = operator
        if interval <= 0:
            raise ValueError("notification check interval must be positive")
        self.interval = interval
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self.last_result = None

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        with self._lock:
            if self.running:
                return
            self._stop.clear()
            self._wake.clear()
            self._thread = threading.Thread(target=self._run, name="thelyn-web-push-dispatch", daemon=True)
            try:
                self._thread.start()
            except RuntimeError:
                self._thread = None
                raise

    def notify_pending(self):
        """Nonblocking wake after the existing runtime durably parks a request.

        Optional same-process hook; periodic queue reads also catch changes
        committed by the MCP process or made while the Web UI was stopped.
        No request fields are copied and no delivery runs on the caller thread.
        """
        self._wake.set()

    def _run(self):
        failed = False
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.last_result = self.push_service.dispatch_pending(
                    self.queue, self.operator, details=self.details, stopping=self._stop.is_set)
                failed = False
            except Exception:
                # A failed optional notification pass must not exit the Web UI
                # or block approval work. Report once per failure streak, with
                # no endpoint, exception details, credentials or job content.
                if not failed:
                    print("homelab-commander: browser notification dispatch unavailable", file=sys.stderr)
                failed = True
            if not self._stop.is_set():
                self._wake.wait(self.interval)

    def stop(self):
        self._stop.set()
        self._wake.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            # The normal transport has a 10-second timeout. Leave no unbounded
            # lifecycle wait if an injected sender misbehaves.
            thread.join(12)


def bind_web_push(push_service, policy_pages, *, interval=10.0):
    """Reuse the existing trusted single-account PolicyPages queue and actor.

    Supplying both is opt-in. The caller must pass the same trusted policy
    controller it gives to the Web UI, never a request-supplied identity.
    """
    if push_service is None or policy_pages is None:
        return None
    return PushDispatchWorker(push_service, policy_pages.queue, policy_pages.actor, interval=interval, details=policy_pages.notification_details)


class PushHTTPServer(ThreadingHTTPServer):
    """Start/stop the optional push worker with the existing HTTP server."""
    def __init__(self, server_address, handler, *, push_runtime=None):
        self.push_runtime = push_runtime
        super().__init__(server_address, handler)

    def serve_forever(self, poll_interval=0.5):
        if self.push_runtime is not None:
            try:
                self.push_runtime.start()
            except RuntimeError:
                print("homelab-commander: browser notification worker unavailable", file=sys.stderr)
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            if self.push_runtime is not None:
                self.push_runtime.stop()

    def server_close(self):
        if self.push_runtime is not None:
            self.push_runtime.stop()
        super().server_close()
