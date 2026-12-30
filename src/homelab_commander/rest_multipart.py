"""Configured multipart form bodies for the named REST adapter."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import re
import secrets


_MEDIA_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_\x60|~-]+"
_MEDIA_TYPE = re.compile(rf"{_MEDIA_TOKEN}/{_MEDIA_TOKEN}")
_BOUNDARY_PREFIX = "thelyn-"
_BOUNDARY_BYTES = len(_BOUNDARY_PREFIX) + 32


@dataclass(frozen=True)
class MultipartSpec:
    required_files: tuple[str, ...]
    optional_files: tuple[str, ...]
    fields: tuple[str, ...]

    @classmethod
    def parse(cls, value, valid_name):
        if not isinstance(value, dict) or set(value) - {"files", "optional_files", "fields"}:
            raise ValueError
        groups = [value.get(key, []) for key in ("files", "optional_files", "fields")]
        if not all(isinstance(group, list) and all(map(valid_name, group)) for group in groups):
            raise ValueError
        required, optional, fields = groups
        names = required + optional + fields
        if not required or len(names) != len(set(names)):
            raise ValueError
        return cls(tuple(required), tuple(optional), tuple(fields))

    def schema(self):
        file_schema = {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "Original file basename, not a local path."},
                "content_type": {"type": "string", "description": "File media type; defaults to application/octet-stream."},
                "content_base64": {"type": "string", "description": "File bytes encoded as standard base64."},
            },
            "required": ["filename", "content_base64"],
            "additionalProperties": False,
        }
        properties = {
            "files": {
                "type": "object", "additionalProperties": False,
                "properties": {name: file_schema for name in self.required_files + self.optional_files},
                "required": list(self.required_files),
            },
        }
        if self.fields:
            properties["fields"] = {
                "type": "object", "additionalProperties": False,
                "properties": {name: {"type": "string"} for name in self.fields},
            }
        return {"type": "object", "properties": properties, "required": ["files"],
                "additionalProperties": False}

    def _parts(self, value, limit):
        if (not isinstance(value, dict) or set(value) - ({"files", "fields"} if self.fields else {"files"})):
            raise ValueError
        files, fields = value.get("files"), value.get("fields", {})
        if (not isinstance(files, dict) or not set(self.required_files) <= set(files)
                or set(files) - set(self.required_files + self.optional_files)
                or not isinstance(fields, dict) or set(fields) - set(self.fields)):
            raise ValueError

        # The existing REST request limit also bounds the multipart wire body.
        # Reserve the final delimiter and each part's framing before allocating
        # further parts; base64 decoding is itself bounded by the same budget.
        length = _BOUNDARY_BYTES + len(b"----\r\n")
        encoded_length = 0
        parts = []

        def append(header, data):
            nonlocal length
            length += _BOUNDARY_BYTES + len(b"--\r\n\r\n") + len(header) + len(data)
            if length > limit:
                raise ValueError
            parts.append(header + data)

        for name in self.fields:
            if name in fields:
                if not isinstance(fields[name], str) or len(fields[name]) > limit:
                    raise ValueError
                append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"),
                       fields[name].encode("utf-8"))

        for name in self.required_files + self.optional_files:
            if name not in files:
                continue
            entry = files[name]
            if (not isinstance(entry, dict) or not {"filename", "content_base64"} <= set(entry)
                    or set(entry) - {"filename", "content_type", "content_base64"}):
                raise ValueError
            filename = entry["filename"]
            media_type = entry.get("content_type", "application/octet-stream")
            encoded = entry["content_base64"]
            if (not isinstance(filename, str) or not filename or len(filename) > limit
                    or filename in (".", "..") or "/" in filename or "\\" in filename
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in filename)
                    or not isinstance(media_type, str) or len(media_type) > limit
                    or _MEDIA_TYPE.fullmatch(media_type) is None
                    or not isinstance(encoded, str)):
                raise ValueError
            encoded_length += len(encoded)
            if encoded_length > limit:
                raise ValueError
            data = base64.b64decode(encoded, validate=True)
            if base64.b64encode(data).decode("ascii") != encoded:
                raise ValueError
            # RFC 7578 permits UTF-8 filenames in deployed clients; quoted
            # header values are escaped, never interpolated with CR/LF.
            filename = filename.replace('"', r'\"')
            header = (f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                      f'Content-Type: {media_type}\r\n\r\n').encode("utf-8")
            append(header, data)
        return parts

    def valid(self, value, limit):
        try:
            self._parts(value, limit)
        except (ValueError, TypeError):
            return False
        return True

    def encode(self, value, limit):
        parts = self._parts(value, limit)
        boundary = _BOUNDARY_PREFIX + secrets.token_hex(16)
        delimiter = b"--" + boundary.encode("ascii")
        body = b"".join(delimiter + b"\r\n" + part + b"\r\n" for part in parts) + delimiter + b"--\r\n"
        return f"multipart/form-data; boundary={boundary}", body
