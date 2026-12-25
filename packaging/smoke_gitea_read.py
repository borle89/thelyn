#!/usr/bin/env python3
"""Read-only acceptance probe for an installed Commander MCP and a Gitea repository."""
import argparse
import json
import re
import subprocess
import sys


LISTS = ("issues", "milestones", "labels", "assignees", "boards")
_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def verify(command, repository, pull, expected_head, *, run_id=None, job_id=None, timeout=100):
    if (not command or not _REPO.fullmatch(repository)
            or set(repository.split("/")).intersection({".", ".."})
            or type(pull) is not int or pull <= 0
            or not _SHA.fullmatch(expected_head)
            or any(type(value) is not int or value <= 0 for value in (run_id, job_id) if value is not None)):
        raise ValueError("Provide a repository, PR number and its exact head")

    frames = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "commander-gitea-smoke", "version": "1"}}},
              {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    checks = []

    def add(resource, params, test):
        checks.append((resource, test))
        route = "operation_job" if resource == "ci_jobs" else "operation_query"
        frames.append({"jsonrpc": "2.0", "id": len(checks) + 1, "method": "tools/call",
                       "params": {"name": route, "arguments": {
                           "operation": "gitea." + resource,
                           "parameters": {"repository": repository, **params}}}})

    for name in LISTS:
        add(name, {}, lambda payload, key=name: isinstance(payload.get(key), list))
    add("pr_checks", {"number": pull}, lambda payload: all((
        payload["pull_request"]["number"] == pull,
        payload["pull_request"]["head_sha"] == expected_head,
        payload["status"]["head_sha"] == expected_head,
        payload["runs"]["head_sha"] == expected_head,
        isinstance(payload["status"]["statuses"], list),
        isinstance(payload["runs"]["runs"], list),
    )))
    if run_id is not None:
        for resource, field in (("ci_jobs", "jobs"), ("ci_artifacts", "artifacts")):
            add(resource, {"run_id": run_id, "sha": expected_head}, lambda payload, key=field: all((
                payload["run_id"] == run_id, payload["head_sha"] == expected_head,
                isinstance(payload[key], list),
            )))

    if job_id is not None:
        add("ci_job_log", {"job_id": job_id, "sha": expected_head, "lines": 15}, lambda payload: all((
            payload["job_id"] == job_id, payload["head_sha"] == expected_head,
            isinstance(payload["text"], str),
        )))

    process = subprocess.run(command, input="\n".join(map(json.dumps, frames)) + "\n",
                             capture_output=True, text=True, timeout=timeout, check=False)
    if process.returncode:
        raise RuntimeError("Commander MCP process failed")
    replies = {}
    for line in process.stdout.splitlines():
        frame = json.loads(line)
        if not isinstance(frame, dict) or type(frame.get("id")) is not int or frame["id"] in replies:
            raise RuntimeError("Invalid or duplicate Commander reply")
        replies[frame["id"]] = frame
    if (replies.get(1, {}).get("result", {}).get("protocolVersion") != "2025-06-18"
            or set(replies) != set(range(1, len(checks) + 2))):
        raise RuntimeError("Commander MCP replies incomplete")

    outcomes = {}
    for ident, (name, check) in enumerate(checks, 2):
        try:
            response = replies[ident]["result"]
            text = response["content"][0]
            if response.get("isError", False) or text["type"] != "text":
                raise ValueError("Unable to read data")
            payload = json.loads(text["text"])
            outcomes[name] = isinstance(payload, dict) and check(payload)
        except (IndexError, KeyError, TypeError, ValueError, AttributeError):
            outcomes[name] = False
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pull", type=int, required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--job-id", type=int)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    try:
        results = verify(command or [sys.executable, "-m", "homelab_commander.server"],
                         args.repository, args.pull, args.head, run_id=args.run_id, job_id=args.job_id)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, UnicodeError):
        print("Gitea read smoke: Commander transport or arguments failed", file=sys.stderr)
        return 2
    for name, result in results.items():
        print(f"{name}: {'OK' if result else 'FAILED'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
