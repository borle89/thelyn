"""Translate confirmed image-only Compose update results to Tune webhooks."""
import json
import logging
import re
import sqlite3

_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")


def target_name(binding, parameters):
    if isinstance(parameters.get("target"), str):
        return parameters["target"]
    names = binding.parameters.get("properties", {}).get("target", {}).get("enum", [])
    return names[0] if len(names) == 1 else "local"


def observe_candidate(box,binding,parameters,report):
    if report.get("status") != "digest_differs" or not isinstance(report.get("confirmed_candidate"),dict):
        return
    candidate = report["confirmed_candidate"]
    old,new = candidate.get("old_digest"),candidate.get("candidate_digest")
    if not all(isinstance(v,str) and _DIGEST.fullmatch(v) for v in (old,new)) or old == new:
        return
    if (report.get("kind") == "compose_service" and isinstance(report.get("project"),str)
            and isinstance(report.get("service"),str)):
        component = "compose:"+report["project"]+"/"+report["service"]
    else:
        identity = report.get("container_id")
        if not isinstance(identity,str) or not re.fullmatch(r"[a-f0-9]{64}",identity):
            return
        names = report.get("names")
        component = "docker:"+(names[0].lstrip("/") if isinstance(names,list) and names and isinstance(names[0],str) else identity)
    target = target_name(binding,parameters)
    box.publish("update.tune.available",
                {"component":component,"target":target,"old_version":old,"candidate_version":new,"outcome":"available"},
                dedup_key=["docker-candidate",target,component,new])


def observe(box, binding, parameters, text):
    if binding.id == "docker.check_container_update":
        report = json.loads(text)
        if isinstance(report,dict):
            observe_candidate(box,binding,parameters,report)
        return
    if binding.id != "compose.compose_update_service":
        return
    report = json.loads(text)
    if not isinstance(report, dict):
        return
    state = report.get("outcome")
    if state not in {"applied", "not_applied"}:
        # Already running, unconfirmed, denied and pre-validation errors are
        # not evidence of a successful or failed replacement.
        return
    project, service, old = (report.get(k) for k in ("project","service","previous_image_id"))
    reference = report.get("reference")
    if not all(isinstance(v,str) and v for v in (project,service,old,reference)):
        return
    candidate = reference.rsplit("@",1)[-1]
    if not _DIGEST.fullmatch(old) or not _DIGEST.fullmatch(candidate):
        return
    if state == "applied":
        if (report.get("mounts_preserved") is not True or report.get("unrelated_services_unchanged") is not True
                or not isinstance(report.get("requested_image_id"),str)
                or not _DIGEST.fullmatch(report["requested_image_id"])):
            return
        outcome = "succeeded"
    else:
        if report.get("reason") != "image_pull_unconfirmed":
            return
        outcome = "failed"
    target = target_name(binding,parameters)
    data = {"component":f"compose:{project}/{service}","target":target,
            "old_version":old,"candidate_version":candidate,"outcome":outcome}
    if outcome == "failed":
        data.update(reason="image_pull_unconfirmed",rollback="not_needed")
    # A verified recreation has an immutable resulting container membership.
    # A new actual attempt that cannot pull is a distinct failure.
    dedup = (["compose-apply",target,project,service,report.get("previous_containers"),
              report.get("containers"),candidate] if outcome == "succeeded" else None)
    box.publish("update.tune."+outcome,data,dedup_key=dedup)


def capture(binding, parameters, text):
    from . import platform_webhooks
    try:
        box = platform_webhooks.from_env()
        if box is not None:
            observe(box,binding,parameters,text)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, platform_webhooks.webhook_out.WebhookError):
        logging.getLogger(__name__).warning("Outgoing Tune Compose outcome unavailable")
