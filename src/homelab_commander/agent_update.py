"""One-host, explicit outbound agent updates and durable result tracking."""
import asyncio
from contextlib import asynccontextmanager
import re
import uuid
import time

_VERSION = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?")
_PLATFORM = re.compile(r"linux/(?:amd64|arm64)")
_AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
_JOB_ID = re.compile(r"[a-f0-9]{32}")


def matches(pattern, value):
    return isinstance(value, str) and len(value) <= 64 and pattern.fullmatch(value) is not None


def version_health(report):
    return (set(report) == {"status", "protocol", "version", "platform"}
            and report["status"] == "ok" and type(report["protocol"]) is int
            and report["protocol"] == 1 and matches(_VERSION, report["version"])
            and matches(_PLATFORM, report["platform"]))


@asynccontextmanager
async def cache_pin(cache, version, platform):
    context = cache.pin(version, platform)
    entering = asyncio.create_task(asyncio.to_thread(context.__enter__))
    try:
        await asyncio.shield(entering)
    except asyncio.CancelledError:
        # The worker may still be entering; release after entry actually settles.
        try:
            await entering
        except Exception:
            pass
        else:
            await asyncio.to_thread(context.__exit__, None, None, None)
        raise
    try:
        yield
    finally:
        await asyncio.to_thread(context.__exit__, None, None, None)


class AgentUpdateJobs:
    """Gateway-owned jobs. An interrupted or uncertain job is never replayed."""
    def __init__(self, gateway, cache, *, timeout=120, poll=0.25):
        self.gateway, self.cache = gateway, cache
        self.timeout, self.poll = timeout, poll
        self.db = gateway.registry.db
        self.tasks = set()
        self.observed_versions = {}
        self.receipt_checked = {}
        self.receipt_task = None
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS agent_updates (
                job_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, version TEXT NOT NULL,
                status TEXT NOT NULL, reason TEXT
            );
            CREATE TABLE IF NOT EXISTS agent_update_evidence (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT UNIQUE NOT NULL,
                agent_id TEXT NOT NULL, candidate TEXT NOT NULL, installed TEXT NOT NULL,
                status TEXT NOT NULL, reason TEXT, occurred INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_update_receipt_expected (
                job_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, candidate TEXT NOT NULL,
                sha256 TEXT NOT NULL, installed TEXT NOT NULL, platform TEXT NOT NULL, created INTEGER NOT NULL
            );
            UPDATE agent_updates SET status='unconfirmed' , reason='gateway_restarted'
            WHERE status IN ('queued', 'awaiting_reconnect');
        """)

    def start(self, agent_id, version):
        if not matches(_VERSION, version) or not matches(_AGENT_ID, agent_id):
            raise ValueError("Invalid host-agent update")
        session = self.gateway.sessions.get(agent_id)
        if session is None:
            with self.db:
                self.db.execute("INSERT INTO agent_update_evidence(job_id,agent_id,candidate,installed,status,reason,occurred) "
                                "VALUES(?,?,?,'unknown','failed_before_switch','agent_not_connected',?)",
                                (uuid.uuid4().hex, agent_id, version, int(time.time())))
            return {"status": "failed_before_switch", "reason": "agent_not_connected"}
        with self.db:
            active = self.db.execute(
                "SELECT job_id FROM agent_updates WHERE agent_id=? AND status IN ('queued','awaiting_reconnect')",
                (agent_id,),
            ).fetchone()
            if active:
                return {"status": "busy", "job_id": active[0]}
            job = uuid.uuid4().hex
            self.db.execute("INSERT INTO agent_updates VALUES (?,?,?,'queued',NULL)", (job, agent_id, version))
        task = asyncio.create_task(self._run(job, agent_id, version, session))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return self.status(agent_id, job)

    def status(self, agent_id, job_id):
        if not matches(_AGENT_ID, agent_id) or not matches(_JOB_ID, job_id):
            raise ValueError("Invalid host-agent job reference")
        row = self.db.execute("SELECT version,status,reason FROM agent_updates WHERE job_id=? AND agent_id=?",
                              (job_id, agent_id)).fetchone()
        if row is None:
            return {"status": "not_found"}
        version, status, reason = row
        result = {"job_id": job_id, "agent_id": agent_id, "version": version, "status": status}
        if reason:
            result["reason"] = reason
        return result

    def _record(self, job, status, reason=None):
        terminal = ("succeeded", "failed_before_switch", "rolled_back", "rollback_failed")
        with self.db:
            current = self.db.execute("SELECT status FROM agent_updates WHERE job_id=?", (job,)).fetchone()
            if current is None or current[0] in terminal:
                return
            self.db.execute("UPDATE agent_updates SET status=?,reason=? WHERE job_id=?", (status, reason, job))
            if status in terminal:
                row = self.db.execute("SELECT agent_id,version FROM agent_updates WHERE job_id=?", (job,)).fetchone()
                if row is not None:
                    expected = self.db.execute("SELECT installed FROM agent_update_receipt_expected WHERE job_id=?", (job,)).fetchone()
                    self.db.execute("INSERT OR IGNORE INTO agent_update_evidence("
                                    "job_id,agent_id,candidate,installed,status,reason,occurred) VALUES(?,?,?,?,?,?,?)",
                                    (job, row[0], row[1], self.observed_versions.get(job, expected[0] if expected else "unknown"),
                                     status, reason, int(time.time())))
            # Unconfirmed is not proof of failure or rollback.
            if status not in ("queued", "awaiting_reconnect"):
                self.observed_versions.pop(job, None)
                if status in terminal: self.receipt_checked.pop(job, None)

    async def _read_receipt(self, job, session):
        """Actual authenticated terminal receipt, matched against durable job and executing version."""
        row = self.db.execute("SELECT agent_id,candidate,sha256,installed,platform FROM agent_update_receipt_expected WHERE job_id=?",
                              (job,)).fetchone()
        if row is None:
            return False
        agent, candidate, digest, installed, platform = row
        try:
            receipt = await asyncio.wait_for(self.gateway.request(
                agent, {"operation": "update_receipt", "job_id": job}, expected=session), min(5, self.timeout))
            if (not isinstance(receipt, dict) or set(receipt) not in (
                    {"job_id","version","sha256","status"}, {"job_id","version","sha256","status","previous_sha256"})
                    or receipt["job_id"] != job or receipt["version"] != candidate or receipt["sha256"] != digest):
                return False
            outcome = receipt["status"]
            if outcome not in ("succeeded","rolled_back","rollback_failed","failed_before_switch"):
                return False
            if outcome in ("succeeded", "rolled_back"):
                if outcome == "rolled_back" and (not isinstance(receipt.get("previous_sha256"), str)
                       or not re.fullmatch(r"[a-f0-9]{64}", receipt["previous_sha256"])):
                    return False
                # Native receipt query checked the actual executing binary digest.
                # Independently confirm the authenticated session's exact restored/updated version and platform.
                health = await asyncio.wait_for(self.gateway.request(
                    agent, {"operation": "health"}, expected=session), min(5, self.timeout))
                version = candidate if outcome == "succeeded" else installed
                if not version_health(health) or health["version"] != version or health["platform"] != platform:
                    return False
            self._record(job, outcome, {"rolled_back": "native_update_rolled_back",
                         "rollback_failed": "native_rollback_failed",
                         "failed_before_switch": "native_update_failed_before_switch"}.get(outcome))
            return True
        except Exception:
            # Missing/old agent, dropped connection or malformed receipt is not a failure outcome.
            return False

    async def reconcile_receipts(self):
        """Read only previously accepted correlated jobs after an uncertain result or gateway restart."""
        now = time.monotonic()
        rows = self.db.execute("""SELECT r.job_id,r.agent_id FROM agent_update_receipt_expected r
            JOIN agent_updates j ON j.job_id=r.job_id WHERE j.status='unconfirmed'""").fetchall()
        pending = []
        for job, agent in sorted(rows, key=lambda row: self.receipt_checked.get(row[0], (None, -1000))[1]):
            session = self.gateway.sessions.get(agent)
            checked_session, checked_at = self.receipt_checked.get(job, (None, -1000))
            if session is not None and (session is not checked_session or now - checked_at >= 30):
                self.receipt_checked[job] = (session, now)
                pending.append(self._read_receipt(job, session))
                if len(pending) >= 4:
                    break
        if pending:
            await asyncio.gather(*pending)

    def start_receipt_reconciliation(self):
        async def run():
            while True:
                try:
                    await self.reconcile_receipts()
                except Exception:
                    # Update reconciliation is observational; do not stop the gateway.
                    pass
                await asyncio.sleep(5)
        if self.receipt_task is None:
            self.receipt_task = asyncio.create_task(run())

    async def close(self):
        if self.receipt_task is not None:
            self.receipt_task.cancel()
            await asyncio.gather(self.receipt_task, return_exceptions=True)
        for task in self.tasks.copy():
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _run(self, job, agent_id, version, original):
        from .host_client import HostClientError, _agent_operation

        sent = False
        try:
            before = await self.gateway.request(agent_id, {"operation": "health"}, expected=original)
            if not version_health(before):
                self._record(job, "failed_before_switch", "agent_update_protocol_unavailable")
                return
            self.observed_versions[job] = before["version"]
            if before["version"] == version:
                self._record(job, "failed_before_switch", "already_installed")
                return
            platform = before["platform"]
            artifact_platform = platform.replace("/", "-", 1)
            async with cache_pin(self.cache, version, artifact_platform):
                artifact = await asyncio.to_thread(self.cache.resolve, version, artifact_platform)
                if artifact["version"] != version:
                    raise ValueError("Unexpected artifact")
                spec = {key: artifact[key] for key in ("version", "artifact_url", "sha256")}
                inventory = {"schema_version": 1, "version": version, "platform": artifact_platform,
                             "files": [{"path": "rootine-host-agent", "sha256": spec["sha256"]}]}
                request = {"operation": "update", "inventory": inventory, **spec}
                _agent_operation(request)
                if self.gateway.sessions.get(agent_id) is not original:
                    self._record(job, "failed_before_switch", "agent_session_changed_before_send")
                    return
                # Probe the fixed internal receipt operation. An old agent or updater
                # leaves the update request byte shape and existing behavior unchanged.
                receipt_capable = False
                try:
                    support = await asyncio.wait_for(self.gateway.request(agent_id,
                        {"operation": "update_receipt", "job_id": job}, expected=original), min(5, self.timeout))
                    receipt_capable = support == {"status": "not_found"}
                except Exception:
                    pass
                if self.gateway.sessions.get(agent_id) is not original:
                    self._record(job, "failed_before_switch", "agent_session_changed_before_send")
                    return
                if receipt_capable:
                    request["job_id"] = job
                    _agent_operation(request)
                    with self.db:
                        self.db.execute("INSERT INTO agent_update_receipt_expected VALUES (?,?,?,?,?,?,?)",
                            (job, agent_id, version, spec["sha256"], before["version"], platform, int(time.time())))
                self._record(job, "awaiting_reconnect")
                sent = True
                try:
                    reply = await self.gateway.request(agent_id, request, expected=original)
                    if reply != {"status": "accepted", "version": version}:
                        self._record(job, "unconfirmed", "update_acceptance_not_confirmed")
                        return
                except HostClientError:
                    # The old process can disappear after accepting but before replying.
                    pass
                checked = None
                next_receipt = 0.0
                async with asyncio.timeout(self.timeout):
                    while True:
                        replacement = self.gateway.sessions.get(agent_id)
                        if receipt_capable and replacement is not None and time.monotonic() >= next_receipt:
                            next_receipt = time.monotonic() + min(1, max(self.poll, self.timeout / 4))
                            if await self._read_receipt(job, replacement):
                                return
                        if replacement is not None and replacement is not original and replacement is not checked:
                            try:
                                after = await self.gateway.request(agent_id, {"operation": "health"},
                                                                   expected=replacement)
                            except HostClientError:
                                after = {}
                            if version_health(after):
                                checked = replacement
                            if checked is replacement and after["version"] == version and after["platform"] == platform:
                                try:
                                    confirmation = await self.gateway.request(agent_id, {
                                        "operation": "update_confirm", "version": version, "sha256": spec["sha256"],
                                    }, expected=replacement)
                                except HostClientError:
                                    confirmation = None
                                if not receipt_capable:
                                    if confirmation == {"status": "confirmed", "version": version}:
                                        self._record(job, "succeeded")
                                    else:
                                        self._record(job, "unconfirmed", "update_confirmation_not_acknowledged")
                                    return
                                # The replacement acknowledgement is necessary for the native updater,
                                # not proof it committed: wait for the worker's terminal receipt.
                        await asyncio.sleep(self.poll)
        except asyncio.CancelledError:
            self._record(job, "unconfirmed" if sent else "failed_before_switch", "gateway_interrupted")
            raise
        except TimeoutError:
            self._record(job, "unconfirmed" if sent else "failed_before_switch", "update_confirmation_timeout")
        except Exception:
            self._record(job, "unconfirmed" if sent else "failed_before_switch",
                         "update_result_unknown" if sent else "update_prerequisite_unavailable")


def update_actions(env):
    """Reuse the local gateway transport; share the two actions with the Web operator."""
    if not (env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET")
            and env.get("HOMELAB_COMMANDER_AGENT_ARTIFACT_CONFIG")):
        return None
    from .host_client import _gateway_call

    def start(agent_id, version):
        return _gateway_call(agent_id, {"operation": "update_start", "version": version})

    def status(agent_id, job_id):
        return _gateway_call(agent_id, {"operation": "update_status", "job_id": job_id})

    return start, status


def update_api_operations(actions):
    start, status = actions
    agent_id = {"type": "string", "pattern": "^" + _AGENT_ID.pattern + "$"}

    def validates(field, pattern):
        return lambda args: (set(args) == {"agent_id", field} and matches(_AGENT_ID, args["agent_id"])
                             and matches(pattern, args[field]))

    return {
        "write": (("update", "Queue an explicit update for one connected host agent and exact version. Use the enrolled agent_id from discovery, not a target alias.",
                   start, {"agent_id": agent_id, "version": {"type": "string", "pattern": "^" + _VERSION.pattern + "$"}},
                   {}, validates("version", _VERSION)),),
        "read": (("update_status", "Read the status of one host-agent update job using the original enrolled agent_id and returned job_id.",
                  status, {"agent_id": agent_id, "job_id": {"type": "string", "pattern": "^" + _JOB_ID.pattern + "$"}},
                  {}, validates("job_id", _JOB_ID)),),
    }
