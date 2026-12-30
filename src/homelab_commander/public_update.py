"""Resolve a selected signed public release without accepting browser image references."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import quote
from urllib.request import Request, urlopen

from . import __version__, release_channels
from .release_check import installed_commander, version_key

FINGERPRINT = "a7760e084001d7a5160c9dec46ce10fc8239ef367c4f5af8871a226f5aa59288"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
STANDARD = "standard-ce"


def configured(env):
    return bool(release_channels.public_catalog_url() and
                env.get("HOMELAB_COMMANDER_SELF_UPDATE_QUEUE") and
                env.get("HOMELAB_COMMANDER_SELF_UPDATE_REPOSITORY") == release_channels.PUBLIC_REGISTRY_REPOSITORY)


def selected(env, channel=None, version=None):
    if not configured(env):
        raise ValueError("Public updater not configured")
    actions = release_channels.actions(env)
    state = actions["status"]() if actions else {}
    key = state.get("channel")
    chosen = state.get("versions", {}).get(key)
    installed = installed_commander(env, __version__)
    if (state.get("status") != "fresh" or not chosen or version_key(installed) is None
            or version_key(chosen.get("version")) is None
            or version_key(chosen["version"]) <= version_key(installed)
            or (channel is not None and channel != key)
            or (version is not None and version != chosen["version"])):
        raise ValueError("Selected public release changed or is not newer")
    return key, chosen["version"]


def _download(url, limit=1024*1024):
    req = Request(url, headers={"User-Agent":"Thelyn public update"})
    with urlopen(req, timeout=15) as result:
        body = result.read(limit+1)
    if len(body)>limit:
        raise ValueError("Release evidence is too large")
    return body


def evidence(version, *, expected_channel=None, download=_download):
    repo = release_channels.PUBLIC_RELEASE_REPOSITORY
    registry = release_channels.PUBLIC_REGISTRY_REPOSITORY
    if not repo or not registry or not version.startswith("v") or version_key(version) is None:
        raise ValueError("Public release version unavailable")
    api = "https://api.github.com/repos/" + repo + "/releases/tags/" + quote(version,safe="")
    entry = json.loads(download(api))
    if (entry.get("tag_name") != version or entry.get("draft") or
            (expected_channel is not None and bool(entry.get("prerelease")) != (expected_channel == "beta"))):
        raise ValueError("Selected release is no longer public")
    names = {a.get("name") for a in entry.get("assets",[]) if isinstance(a,dict)}
    required = ("release-ed25519.pub.pem", "SHA256SUMS", "SHA256SUMS.sig", "release-evidence.json")
    if not set(required) <= names:
        raise ValueError("Signed release evidence unavailable")
    base = "https://github.com/" + repo + "/releases/download/" + quote(version,safe="") + "/"
    with tempfile.TemporaryDirectory() as folder:
        root=Path(folder)
        for name in required:
            (root/name).write_bytes(download(base+name))
        key = root/required[0]
        pub = subprocess.check_output(["openssl","pkey","-pubin","-in",key,"-outform","DER"],stderr=subprocess.DEVNULL,timeout=10)
        if hashlib.sha256(pub).hexdigest()!=FINGERPRINT:
            raise ValueError("Release signing identity unavailable")
        subprocess.run(["openssl","pkeyutl","-verify","-pubin","-inkey",key,"-rawin","-in",root/"SHA256SUMS",
                        "-sigfile",root/"SHA256SUMS.sig"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True,timeout=10)
        data = (root/"release-evidence.json").read_bytes()
        checks = [line.split() for line in (root/"SHA256SUMS").read_text().splitlines()]
        expected = [line[0] for line in checks if len(line)==2 and line[1].lstrip("*")=="release-evidence.json"]
        if expected != [hashlib.sha256(data).hexdigest()]:
            raise ValueError("Release evidence checksum unavailable")
        value=json.loads(data)
    if value.get("version") != version.removeprefix("v"):
        raise ValueError("Release evidence version mismatch")
    result={}
    for component,suffix in (("core",""),("http","-https")):
        rows=[i for i in value.get("images",[]) if i.get("component")==component]
        tag=registry+":"+version+suffix
        if (len(rows)!=1 or rows[0].get("tag")!=tag or not DIGEST.fullmatch(rows[0].get("digest",""))
                or not DIGEST.fullmatch(rows[0].get("config_id",""))):
            raise ValueError("Release component unavailable")
        result[component]={"tag":tag,"digest":rows[0]["digest"],"config_id":rows[0]["config_id"]}
    return result
