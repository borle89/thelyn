"""Tune HTTP handlers. Rendering and policy dispatch remain unchanged."""
from __future__ import annotations

from hmac import compare_digest
import re
import sqlite3
import subprocess
from urllib.parse import parse_qs, urlencode

from . import web_tune, web_tune_docker, web_progress


def tune_handler(*, operator, tune_actions, tune_package_worker, tune_package_apply,
                 tune_apply, read, current_catalog, _t, _subpage, _web_routes):
    """Bind the existing server dependencies to per-server route methods."""
    class TuneHandler:
        def _tune_page(self, query):
            from .host_client import HostClientError
            try:
                fields = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=4)
                if set(fields) - {"target", "job", "offset", "candidate_offset"} or any(len(values) != 1 for values in fields.values()):
                    raise ValueError
                selected = fields.get("target", [None])[0]
                job = fields.get("job", [None])[0]
                offset = int(fields.get("offset", ["0"])[0])
                candidate_offset = int(fields.get("candidate_offset", ["0"])[0])
                if candidate_offset < 0 or (candidate_offset and not selected):
                    raise ValueError
                if offset < 0 or (offset and (job is None or not selected)):
                    raise ValueError
                if job is not None and (selected is None or not re.fullmatch(r"[a-f0-9]{32}", job)):
                    raise ValueError
            except ValueError:
                self.send_error(400)
                return
            targets = []
            report = None
            error = False
            try:
                targets = tune_actions[0]()
                if selected is None and targets:
                    selected = targets[0]
                if selected is not None:
                    if selected not in targets:
                        self.send_error(400)
                        return
                    report = tune_actions[1](selected, candidate_offset) if candidate_offset else tune_actions[1](selected)
            except (HostClientError, OSError, ValueError):
                error = True
            job_result = None
            if job is not None and selected in targets:
                try:
                    job_result = web_tune.job_status(selected, job, offset)
                except (HostClientError, OSError, ValueError):
                    pass
            worker_ready = tune_package_worker is None
            if tune_package_worker is not None and selected in targets:
                try:
                    worker_ready = tune_package_worker(selected)
                except (HostClientError, OSError, ValueError):
                    worker_ready = False
            body = web_tune.render(targets, selected, report, operator.csrf, _t, error=error,
                                   package_apply=tune_package_apply is not None, job_id=job, job_result=job_result,
                                   worker_available=worker_ready)
            self._send(200, "text/html; charset=utf-8", _subpage("Tune", body).encode())

        def _tune_check(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 2048:
                    raise ValueError
                raw = self.rfile.read(count)
                if len(raw) != count:
                    raise ValueError
                fields = parse_qs(raw.decode(), strict_parsing=True, keep_blank_values=True, max_num_fields=2)
                if set(fields) != {"csrf", "target"} or any(len(v) != 1 for v in fields.values()):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            target = fields["target"][0]
            from .host_client import HostClientError
            try:
                if target not in tune_actions[0]():
                    self.send_error(400)
                    return
                tune_actions[2](target)
            except (HostClientError, OSError, ValueError):
                self.send_error(503)
                return
            self._send(303, "text/plain", b"", location=web_tune.PATH + "?" + urlencode({"target": target}))

        def _tune_package_submit(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 65536:
                    raise ValueError
                raw = self.rfile.read(count)
                if len(raw) != count:
                    raise ValueError
                fields = parse_qs(raw.decode(), strict_parsing=True, keep_blank_values=True, max_num_fields=65536)
                required = {"csrf", "target", "job", "mode"}
                if not required <= set(fields) or set(fields) - required - {"package"} or any(len(fields[k]) != 1 for k in required):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                target, job, mode = (fields[k][0] for k in ("target", "job", "mode"))
                names = fields.get("package", [])
                from .host_client import _is_package_job
                if (mode not in ("refresh", "selected", "all")
                        or not _is_package_job({"operation": "package_job", "job_id": job,
                                                "action": "refresh" if mode == "refresh" else "apply",
                                                "all": mode == "all", "packages": names})):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            from .host_client import HostClientError
            try:
                if target not in tune_actions[0]():
                    self.send_error(400)
                    return
                tune_package_apply(target, job, mode, names)
            except (HostClientError, OSError, ValueError):
                # Acceptance can be unknown after an interrupted request. Keep
                # its exact ID available for status; never blindly resubmit.
                pass
            if getattr(self,"_live_key",None):
                try:
                    web_progress.wait_receipt(lambda:web_tune.job_status(target,job), {"queued","running"})
                except (HostClientError,OSError,ValueError):
                    pass
            self._send(303, "text/plain", b"", location=web_tune.PATH + "?" + urlencode({"target": target, "job": job}))

        def _tune_docker_page(self, query, result=None, selected=None):
            try:
                fields = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
                if set(fields) - {"target"} or any(len(v) != 1 for v in fields.values()):
                    raise ValueError
                selected = fields.get("target", [selected])[0]
            except ValueError:
                self.send_error(400)
                return
            hosts, rows, failed = [], None, False
            try:
                if all(op in _web_routes(current_catalog()) for op in web_tune_docker.OPERATIONS):
                    hosts = [row["target"] for row in read({"operation": "docker.hosts", "parameters": {}})["hosts"]]
                    if selected is None and hosts:
                        selected = hosts[0]
                    if selected is not None:
                        if selected not in hosts:
                            self.send_error(400)
                            return
                        rows = read({"operation": "docker.update_inventory", "parameters": {"target": selected}})["items"]
            except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
                failed = True
            apply = None
            if tune_apply is not None and result is not None and tune_apply.supports(selected):
                from .tune_apply_jobs import TuneApplyError
                try:
                    params = web_tune_docker.selected_apply(selected, rows, result)
                    if params:
                        apply = (params, tune_apply.prepare(params))
                except (TuneApplyError, OSError, sqlite3.Error):
                    failed = True
            body = web_tune_docker.render(hosts, selected, rows, result, operator.csrf, _t, error=failed, apply=apply)
            self._send(200, "text/html; charset=utf-8", _subpage("Tune · Docker", body).encode())

        def _tune_docker_check(self):
            if not self._require_operator():
                return
            try:
                from .docker import FULL_ID
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                count = int(self.headers["Content-Length"])
                if not 0 < count <= 2048:
                    raise ValueError
                raw = self.rfile.read(count)
                if len(raw) != count:
                    raise ValueError
                fields = parse_qs(raw.decode(), strict_parsing=True, keep_blank_values=True, max_num_fields=3)
                if set(fields) != {"csrf", "target", "container_id"} or any(len(v) != 1 for v in fields.values()):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
                target, identity = fields["target"][0], fields["container_id"][0]
                if not FULL_ID.fullmatch(identity) or not all(op in _web_routes(current_catalog()) for op in web_tune_docker.OPERATIONS):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            try:
                hosts = read({"operation": "docker.hosts", "parameters": {}})["hosts"]
                if target not in {row["target"] for row in hosts}:
                    self.send_error(400)
                    return
                rows = read({"operation": "docker.update_inventory", "parameters": {"target": target}})["items"]
                if identity not in {row["id"] for row in rows}:
                    self.send_error(400)
                    return
                report = read({"operation": "docker.check_container_update",
                               "parameters": {"target": target, "container_id": identity}})
            except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
                self.send_error(503)
                return
            self._tune_docker_page("", result=report, selected=target)

        def _tune_apply_receipt(self, query):
            from .tune_apply_jobs import TuneApplyError
            try:
                fields = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
                if set(fields) != {"receipt"} or len(fields["receipt"]) != 1:
                    raise ValueError
                result = tune_apply.status(fields["receipt"][0])
            except (ValueError, TuneApplyError):
                self.send_error(404)
                return
            except (OSError, sqlite3.Error):
                self.send_error(503)
                return
            self._send(200, "text/html; charset=utf-8",
                       _subpage("Tune · Docker", web_tune_docker.render_receipt(result, _t)).encode())

        def _tune_apply_submit(self):
            if not self._require_operator():
                return
            try:
                if (len(self.headers.get_all("Content-Length", [])) != 1
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
                    raise ValueError
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 2048:
                    raise ValueError
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                fields = parse_qs(raw.decode(), strict_parsing=True, keep_blank_values=True, max_num_fields=2)
                if set(fields) != {"csrf", "receipt"} or any(len(v) != 1 for v in fields.values()):
                    raise ValueError
                if not compare_digest(fields["csrf"][0].encode(), operator.csrf.encode()):
                    self.send_error(403)
                    return
            except (ValueError, UnicodeError, OSError):
                self.send_error(400)
                return
            from .tune_apply_jobs import TuneApplyError
            try:
                receipt = tune_apply.submit(fields["receipt"][0])
            except TuneApplyError:
                self.send_error(400)
                return
            except (OSError, sqlite3.Error):
                self.send_error(503)
                return
            if getattr(self,"_live_key",None):
                try:
                    web_progress.wait_receipt(lambda:tune_apply.status(receipt), {"queued","running"})
                except (TuneApplyError,OSError,sqlite3.Error):
                    pass
            self._send(303, "text/plain", b"", location=web_tune_docker.PATH + "/receipt?" + urlencode({"receipt": receipt}))

    return TuneHandler
