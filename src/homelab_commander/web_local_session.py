"""Native browser session for the single local operator.

Ordinary sessions live in memory and bind to the running MCP service.
Only opt-in remembered sessions persist, as digests, in the private operator DB.
"""
from secrets import token_urlsafe
from threading import Lock
from time import monotonic

from .web_bootstrap import WebBootstrapError
from .web_oidc import SESSION_SECONDS, cookie, cookie_value

LOCAL_COOKIE = "__Host-commander_local"
IDLE_SECONDS = 3600

class LocalSessions:
    def __init__(self, clock=monotonic, *, store=None, generation=None):
        self.clock = clock
        self.lock = Lock()
        self.sessions = {}
        self.store = store
        self.generation = generation

    def _core_generation(self):
        if self.generation is not None:
            try:
                result = self.generation()
                if isinstance(result, str) and result:
                    return result
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return None

    def begin(self, username, remember=False):
        now = self.clock()
        token = token_urlsafe(32)
        if remember and self.store is not None:
            self.store.remember_session(token, username, SESSION_SECONDS)
        else:
            generation = self._core_generation() if not remember else None
            with self.lock:
                self.sessions = {key: value for key, value in self.sessions.items() if value[1] > now}
                self.sessions[token] = (username, now + (SESSION_SECONDS if remember else IDLE_SECONDS), remember, generation)
        if remember:
            return cookie(LOCAL_COOKIE, token, SESSION_SECONDS)
        return f"{LOCAL_COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Lax"

    def username(self, headers, *, touch=True):
        token = cookie_value(headers, LOCAL_COOKIE)
        if not token:
            return None
        now = self.clock()
        with self.lock:
            entry = self.sessions.get(token)
        if entry is None:
            if self.store is not None:
                try:
                    return self.store.remembered_username(token)
                except (WebBootstrapError, UnicodeError):
                    pass
            return None
        name, expires, remember, generation = entry
        current = self._core_generation() if not remember else None
        with self.lock:
            # A concurrent logout is final. A temporarily unavailable core cannot
            # establish a new generation; the next healthy check verifies it.
            if token not in self.sessions:
                return None
            name, expires, remember, generation = self.sessions[token]
            if expires <= now or (current is not None and current != generation):
                self.sessions.pop(token, None)
                return None
            if touch and not remember:
                self.sessions[token] = (name, now + IDLE_SECONDS, False, generation)
            return name

    def logout(self, headers):
        token = cookie_value(headers, LOCAL_COOKIE)
        with self.lock:
            self.sessions.pop(token, None)
        if token and self.store is not None:
            self.store.forget_session(token)
        return cookie(LOCAL_COOKIE, "", 0)
