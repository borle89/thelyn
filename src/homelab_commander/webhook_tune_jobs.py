"""Track accepted native package apply jobs and publish only verified outcomes."""
import asyncio
import logging
import re
import sqlite3

_JOB = re.compile(r"[a-f0-9]{32}")
_TERMINAL = {"applied", "partial", "failed", "not_applied", "no_change", "not_candidate",
             "candidate_unavailable", "unsupported", "invalid", "unconfirmed"}


class PackageWebhookJobs:
    def __init__(self, gateway, outbox):
        self.gateway, self.outbox = gateway, outbox
        self.db = gateway.registry.db
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS outgoing_tune_package_job (
                agent TEXT NOT NULL, job TEXT NOT NULL, completed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(agent,job))""")

    def accepted(self, agent, request, reply):
        if request.get("operation") != "package_job" or request.get("action") != "apply":
            return
        job = request.get("job_id")
        if not isinstance(job, str) or not _JOB.fullmatch(job) or reply != {"status":"accepted","job_id":job}:
            return
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO outgoing_tune_package_job(agent,job) VALUES (?,?)", (agent,job))

    def observe(self, agent, result):
        if result.get("truncated") or result.get("next_offset") is not None:
            return
        job = result.get("job_id")
        if not isinstance(job,str) or not _JOB.fullmatch(job):
            return
        row = self.db.execute("SELECT completed FROM outgoing_tune_package_job WHERE agent=? AND job=?", (agent,job)).fetchone()
        status = result.get("status")
        if row is None or row[0] or result.get("action") != "apply" or status not in _TERMINAL:
            return
        manager = result.get("manager")
        if manager not in ("apt","dnf","apk") and status in {"applied","partial","failed","not_applied"}:
            return
        if status in {"applied","partial","failed","not_applied"}:
            changes = result.get("changes")
            if not isinstance(changes,list):
                return
            failures = False
            for change in changes:
                if not isinstance(change,dict):
                    continue
                name, old, candidate, after, state = (change.get(k) for k in ("name","before","candidate","after","status"))
                if not all(isinstance(v,str) and v for v in (name,old,candidate,after)):
                    continue
                if state not in {"applied","not_applied"}:
                    continue
                outcome = "succeeded" if state == "applied" else "failed"
                component = manager + ":" + name
                data = {"component":component,"target":"agent."+agent,"old_version":old,
                        "candidate_version":candidate,"outcome":outcome}
                if outcome == "failed":
                    failures = True
                    data.update(reason="package_not_applied",rollback="not_supported")
                self.outbox.publish("update.tune."+outcome,data,dedup_key=["native-package",agent,job,name])
            if status in {"failed","partial","not_applied"} and not failures:
                self.outbox.publish("update.tune.failed",
                                    {"component":manager+":package-job","target":"agent."+agent,"old_version":"unknown",
                                     "candidate_version":"unknown","outcome":"failed","reason":status,"rollback":"not_supported"},
                                    dedup_key=["native-package-job",agent,job])
        with self.db:
            self.db.execute("UPDATE outgoing_tune_package_job SET completed=1 WHERE agent=? AND job=?", (agent,job))

    async def tick(self):
        from .host_client import HostClientError
        pending = self.db.execute("SELECT agent,job FROM outgoing_tune_package_job WHERE completed=0").fetchall()
        parallel = asyncio.Semaphore(8)

        async def check(agent,job):
            async with parallel:
                session = self.gateway.sessions.get(agent)
                if session is None:
                    return
                try:
                    result = await asyncio.wait_for(self.gateway.request(
                        agent,{"operation":"package_job_status","job_id":job},expected=session),timeout=10)
                except (HostClientError,TimeoutError):
                    return
                if not isinstance(result, dict) or result.get("job_id") != job:
                    return
                if result.get("status") not in _TERMINAL:
                    return
                changes = result.get("changes")
                if not isinstance(changes, list):
                    return
                changes = list(changes)
                first = result
                offset = 0
                while result.get("next_offset") is not None:
                    next_offset = result["next_offset"]
                    if type(next_offset) is not int or next_offset != offset + len(result["changes"]) or next_offset <= offset:
                        return
                    offset = next_offset
                    try:
                        result = await asyncio.wait_for(self.gateway.request(
                            agent, {"operation": "package_job_status", "job_id": job, "offset": offset}, expected=session), timeout=10)
                    except (HostClientError, TimeoutError):
                        return
                    if (not isinstance(result, dict) or result.get("job_id") != job
                            or result.get("status") != first.get("status") or result.get("action") != first.get("action")
                            or not isinstance(result.get("changes"), list)):
                        return
                    changes.extend(result["changes"])
                if result.get("truncated"):
                    return
                self.observe(agent, {**first, "changes": changes, "truncated": False, "next_offset": None})
        await asyncio.gather(*(check(agent,job) for agent,job in pending))

    async def run(self):
        from .webhook_out import WebhookError
        while True:
            try:
                await self.tick()
            except (OSError, sqlite3.Error, ValueError, WebhookError):
                logging.getLogger(__name__).warning("Outgoing Tune package job evidence unavailable")
            await asyncio.sleep(10)
