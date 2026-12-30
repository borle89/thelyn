"""Fixed, operator-issued Host Agent removal and authenticated completion ledger."""
import re
import secrets
from .agent_release_naming import UPDATER_RUNTIME_NAME

_JOB = re.compile(r"[0-9a-f]{32}")
_AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
_DOMAIN = b"commander-agent-uninstall-v1\x00"
_UPDATER = f"/opt/homelab-commander-agent/{UPDATER_RUNTIME_NAME}"


class AgentUninstall:
    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS agent_uninstalls(
          job_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, status TEXT NOT NULL,
          reason TEXT, signature TEXT)""")

    def get(self, agent_id, job_id):
        if not isinstance(job_id, str) or not _JOB.fullmatch(job_id):
            raise ValueError("invalid uninstall job")
        row = self.db.execute("SELECT status,reason FROM agent_uninstalls WHERE agent_id=? AND job_id=?",
                              (agent_id, job_id)).fetchone()
        if row is None:
            raise ValueError("unknown uninstall job")
        return {"agent_id": agent_id, "job_id": job_id, "status": row[0], "reason": row[1],
                "local_command": f"sudo {_UPDATER} --system-uninstall {job_id}",
                "receipt_retry_command": f"sudo /var/lib/homelab-commander-agent-uninstall-{job_id}/retry.sh"}

    def last(self, agent_id):
        row = self.db.execute("SELECT job_id FROM agent_uninstalls WHERE agent_id=? ORDER BY rowid DESC LIMIT 1",
                              (agent_id,)).fetchone()
        return None if row is None else self.get(agent_id, row[0])

    def completed(self):
        return [self.get(name,job) for name,job in self.db.execute(
            "SELECT agent_id,job_id FROM agent_uninstalls WHERE status='completed' ORDER BY rowid DESC LIMIT 10")]

    def removed(self):
        return {r[0] for r in self.db.execute(
            """SELECT DISTINCT agent_id FROM agent_uninstalls WHERE status='completed'
               AND agent_id NOT IN (SELECT agent_id FROM agent)""")}

    async def start(self, gateway, agent_id):
        from .host_client import HostClientError
        if not isinstance(agent_id, str) or not _AGENT.fullmatch(agent_id):
            raise ValueError("invalid agent id")
        enrolled = self.db.execute("SELECT 1 FROM agent WHERE agent_id=?", (agent_id,)).fetchone()
        previous = self.last(agent_id)
        if not enrolled:
            if previous and previous["status"] == "completed":
                return previous
            raise ValueError("unknown agent")
        if previous and previous["status"] == "pending":
            job_id = previous["job_id"]
        else:
            job_id = secrets.token_hex(16)
            with self.db:
                self.db.execute("INSERT INTO agent_uninstalls VALUES (?,?,?,NULL,NULL)",
                                (job_id, agent_id, "pending"))
        if agent_id not in gateway.sessions:
            reason = "agent_offline"
        else:
            try:
                reply = await gateway.request(agent_id, {"operation": "uninstall", "job_id": job_id})
                reason = "awaiting_receipt" if reply == {"status": "accepted", "job_id": job_id} else "request_unconfirmed"
            except HostClientError:
                reason = "request_unconfirmed"
        # A concurrent receipt may already have completed the job.
        with self.db:
            self.db.execute("UPDATE agent_uninstalls SET reason=? WHERE job_id=? AND status='pending'",
                            (reason, job_id))
        return self.get(agent_id, job_id)

    def receipt(self, body):
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from .host_client import _decode_link
        if not isinstance(body, dict) or set(body) != {"uninstall_job","agent_id","status","signature"}:
            raise ValueError("invalid uninstall receipt")
        name, job, status, signature = (body[k] for k in ("agent_id","uninstall_job","status","signature"))
        if (not isinstance(name, str) or not _AGENT.fullmatch(name) or not isinstance(job, str)
                or not _JOB.fullmatch(job) or status not in ("completed", "failed")):
            raise ValueError("invalid uninstall receipt")
        existing = self.db.execute("SELECT status,signature FROM agent_uninstalls WHERE job_id=? AND agent_id=?",
                                   (job, name)).fetchone()
        if existing is None:
            raise ValueError("unknown uninstall job")
        if existing == (status, signature):
            return self.get(name, job)
        if existing[0] != "pending":
            raise ValueError("uninstall job already decided")
        key = self.db.execute("SELECT public_key FROM agent WHERE agent_id=?", (name,)).fetchone()
        if key is None:
            raise ValueError("agent not enrolled")
        message = _DOMAIN + name.encode() + b"\x00" + job.encode() + b"\x00" + status.encode()
        try:
            Ed25519PublicKey.from_public_bytes(key[0]).verify(_decode_link(signature,64), message)
        except InvalidSignature:
            raise ValueError("invalid uninstall receipt") from None
        with self.db:
            self.db.execute("UPDATE agent_uninstalls SET status=?, signature=?, reason=? WHERE job_id=?",
                            (status, signature, None if status=="completed" else "host_cleanup_failed", job))
            if status == "completed":
                self.db.execute("DELETE FROM agent WHERE agent_id=?", (name,))
                self.db.execute("DELETE FROM pairing WHERE agent_id=?", (name,))
        return self.get(name, job)


def uninstall_actions(env):
    if not env.get("HOMELAB_COMMANDER_AGENT_GATEWAY_SOCKET"):
        return None
    from .host_client import _gateway_call
    return (lambda agent_id: _gateway_call(agent_id, {"operation": "uninstall_start"}, environ=env),
            lambda agent_id, job_id: _gateway_call(agent_id, {"operation": "uninstall_status", "job_id": job_id}, environ=env))
