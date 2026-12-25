"""Durable receipts for deliberate, authenticated operator Tune executions.

This is not another approval queue. The injected registered dispatcher makes
the one central policy decision using its trusted operator actor. This store
only prevents repeating a submitted long-running action and reports outcomes.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import re
import secrets
import sqlite3

from .compose_update import valid_update

OPERATION = "compose.compose_update_service"
POLICY_ACTION = "container.update"
_RECEIPT = re.compile(r"[a-f0-9]{32}")
_TERMINAL = frozenset({"applied", "already_running", "not_applied", "unconfirmed", "denied"})
_RESULT_KEYS = {"project", "service", "reference", "previous_image_id", "requested_image_id",
                "previous_containers", "containers", "outcome", "reason",
                "unrelated_services_unchanged", "mounts_preserved", "requested_image_running"}


class TuneApplyError(ValueError):
    pass


def _result(response):
    if not isinstance(response, dict) or type(response.get("isError")) is not bool:
        return {"outcome": "unconfirmed"}
    try:
        text = response["content"][0]["text"]
        if response["isError"]:
            if text == "operation forbidden":
                return {"outcome": "denied", "reason": "operation_forbidden"}
            # A transport, audit or unexpected approval failure does not prove
            # that an operation which started could not have changed anything.
            return {"outcome": "unconfirmed"}
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("outcome") not in _TERMINAL:
            return {"outcome": "unconfirmed"}
        return {key: value for key, value in data.items() if key in _RESULT_KEYS}
    except (KeyError, IndexError, TypeError, ValueError):
        return {"outcome": "unconfirmed"}


class TuneApplyJobs:
    """One trusted CE operator context, an existing binding and central invoke seam."""
    def __init__(self, path, *, binding, invocation_policy, invoke_registered):
        actor = invocation_policy.actor
        if (getattr(actor.role, "value", None) != "operator" or not actor.identity
                or binding.id != OPERATION or binding.tool != "operation_execute" or binding.read_only):
            raise TuneApplyError("Trusted Tune operator binding unavailable")
        self.path = path
        self.binding = binding
        self.policy = invocation_policy
        self.actor_id = actor.identity
        self.invoke = invoke_registered
        self._progress = {}
        self._observers = {}
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS tune_apply_receipt (
                id TEXT PRIMARY KEY, actor TEXT NOT NULL, parameters TEXT NOT NULL,
                state TEXT NOT NULL, result TEXT)""")
            # This controller is the sole owner of its worker. Once a process
            # has lost an execution receipt's worker, never replay its request.
            db.execute("UPDATE tune_apply_receipt SET state='unconfirmed', result=? "
                       "WHERE state IN ('queued','running')",
                       (json.dumps({"outcome": "unconfirmed", "reason": "worker_restarted"}),))
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tune-apply")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def supports(self, target):
        options = self.binding.parameters.get("properties", {}).get("target", {}).get("enum")
        return isinstance(target, str) and (target in options if isinstance(options, (list, tuple)) else target == "local")

    @staticmethod
    def new_receipt():
        return secrets.token_hex(16)

    def _parameters(self, params):
        if not isinstance(params, dict) or "target" not in params or not self.supports(params["target"]):
            raise TuneApplyError("Selected Compose target unavailable")
        args = {key: value for key, value in params.items() if key != "target"}
        if not valid_update(args):
            raise TuneApplyError("Invalid exact service update")
        args["expected_containers"] = sorted(args["expected_containers"])
        # Legacy single local adapter requires no target parameter; named
        # bindings are dispatched with the same trusted target selection.
        if "target" in self.binding.parameters.get("properties", {}):
            args["target"] = params["target"]
        try:
            request = self.policy.request(self.binding, args)
        except (ValueError, TypeError, OSError) as exc:
            raise TuneApplyError("Tune action policy resolution unavailable") from exc
        if getattr(request, "actions", ()) != (POLICY_ACTION,):
            raise TuneApplyError("Tune action policy mapping unavailable")
        return args

    @classmethod
    def for_operator_server(cls, path, server):
        """Wire the runtime's private operator dispatcher, never public MCP."""
        binding = server.operation_bindings.get(("operation_execute", OPERATION))
        if (binding is None or getattr(server, "invocation_policy", None) is None
                or not callable(getattr(server, "invoke_operator", None))):
            raise TuneApplyError("Trusted operator dispatcher unavailable")
        return cls(path, binding=binding, invocation_policy=server.invocation_policy,
                   invoke_registered=lambda actual, params, *, operator_deliberate:
                   server.invoke_operator(actual.id, params))

    def prepare(self, params):
        # The exact checked selection lives in server state, not hidden form
        # fields. Preparation is never execution or an approval decision.
        self._parameters(params)
        canonical = json.dumps(params, sort_keys=True, separators=(",", ":"))
        receipt = self.new_receipt()
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO tune_apply_receipt VALUES (?,?,?,'prepared',NULL)",
                       (receipt, self.actor_id, canonical))
        return receipt

    def submit(self, receipt_id):
        if not isinstance(receipt_id, str) or not _RECEIPT.fullmatch(receipt_id):
            raise TuneApplyError("Invalid Tune request receipt")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT actor, parameters, state FROM tune_apply_receipt WHERE id=?",
                             (receipt_id,)).fetchone()
            if row is None or row[0] != self.actor_id:
                raise TuneApplyError("Tune receipt not found")
            if row[2] != "prepared":
                return receipt_id
            args = self._parameters(json.loads(row[1]))
            db.execute("UPDATE tune_apply_receipt SET state='queued' WHERE id=? AND actor=? AND state='prepared'",
                       (receipt_id, self.actor_id))
        from .web_progress import current_callback
        callback=current_callback()
        if callback is not None:
            self._observers[receipt_id]=callback
        try:
            self.pool.submit(self._run, receipt_id, args)
        except RuntimeError:
            self._finish(receipt_id, {"outcome": "unconfirmed", "reason": "worker_unavailable"})
            self._observers.pop(receipt_id,None)
        return receipt_id

    def _run(self, receipt, args):
        with closing(self._connect()) as db, db:
            claimed = db.execute("UPDATE tune_apply_receipt SET state='running' "
                                 "WHERE id=? AND actor=? AND state='queued'", (receipt, self.actor_id)).rowcount
        if claimed != 1:
            return
        try:
            # One central registered dispatch. The deliberate flag is supplied
            # by this trusted operator controller, never accepted from the Web
            # payload or exposed as a new public MCP argument.
            from .web_progress import observe
            def report(event):
                if event.get("phase") in {"download","install","verify"}:
                    self._progress[receipt] = dict(event)
                    callback=self._observers.get(receipt)
                    if callback is not None:
                        callback(event)
            with observe(report):
                response = self.invoke(self.binding, args, operator_deliberate=True)
            data = _result(response)
        except Exception:
            data = {"outcome": "unconfirmed", "reason": "dispatch_unconfirmed"}
        self._finish(receipt, data)
        self._progress.pop(receipt,None)
        self._observers.pop(receipt,None)

    def _finish(self, receipt, data):
        with closing(self._connect()) as db, db:
            db.execute("UPDATE tune_apply_receipt SET state=?,result=? WHERE id=? AND actor=? "
                       "AND state IN ('queued','running')",
                       (data["outcome"], json.dumps(data), receipt, self.actor_id))

    def status(self, receipt_id):
        if not isinstance(receipt_id, str) or not _RECEIPT.fullmatch(receipt_id):
            raise TuneApplyError("Invalid Tune request receipt")
        with closing(self._connect()) as db:
            row = db.execute("SELECT state,result FROM tune_apply_receipt WHERE id=? AND actor=?",
                             (receipt_id, self.actor_id)).fetchone()
        if row is None:
            raise TuneApplyError("Tune receipt not found")
        result = {"receipt": receipt_id, "status": row[0],
                  "result": json.loads(row[1]) if row[1] else None}
        progress = self._progress.get(receipt_id)
        if row[0]=="running" and progress is not None:
            result["progress"] = progress
        return result

    def close(self):
        self.pool.shutdown(wait=True)
