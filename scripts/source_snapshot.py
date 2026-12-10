"""Export only reviewed upstream paths, reading blobs from one immutable Git revision."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess

from rules import (MAX_INCLUDE_DEPTH, MAX_SOURCE_BYTES, MAX_SOURCE_FILES, MAX_SOURCE_RULES,
                   json_text, parse_v2fly, read_json, selection_files, sha256, voice_rules)

VOICE_URL = "https://openai.com/chatgpt-voice.json"


class GitBlobs:
    def __init__(self, commands, output):
        self.commands = commands
        self.output = output

    def header(self, command, ref):
        self.commands.write(f"{command} {ref}\n".encode("ascii"))
        self.commands.flush()
        line = self.output.readline(160)
        match = re.fullmatch(rb"([0-9a-f]{40}) blob ([0-9]+)\n", line)
        if not match:
            raise ValueError(f"Missing or invalid Git blob: {ref}")
        return match[1].decode("ascii"), int(match[2])

    def read(self, ref, remaining):
        oid, size = self.header("info", ref)
        if size > remaining:
            raise ValueError(f"Source byte budget exceeded while reading {ref}")
        if self.header("contents", oid) != (oid, size):
            raise ValueError(f"Unexpected Git blob header: {ref}")
        body = self.output.read(size)
        if len(body) != size or self.output.read(1) != b"\n":
            raise OSError(f"Incomplete Git blob: {ref}")
        return body


@contextmanager
def open_git_blobs(repo):
    with subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch-command"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            yield GitBlobs(process.stdin, process.stdout)
            process.stdin.close()
            code = process.wait(timeout=30)
            if code:
                raise subprocess.CalledProcessError(code, process.args)
        finally:
            if process.poll() is None:
                process.kill()


def snapshot_from_repo(repo: Path, snapshot: Path, catalog, voice: bytes):
    """Export only consumed v2fly surfaces; select files never inherit includes."""
    revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    data = snapshot / "v2fly"
    data.mkdir(parents=True)
    recursive_names = {name for vendor in catalog["vendors"] for name in vendor.get("sources", [])}
    explicit_names = {filename for vendor in catalog["vendors"] for name in vendor.get("select", {})
                      for filename in selection_files(catalog, name)}
    written, expanded, rows_by_name = set(), set(), {}
    total_bytes = 0
    total_rules = 0

    def export(name, recurse, stack=()):
        nonlocal total_bytes, total_rules
        if name in stack:
            raise ValueError(f"Include cycle: {stack + (name,)}")
        if len(stack) >= MAX_INCLUDE_DEPTH:
            raise ValueError(f"Include depth exceeds {MAX_INCLUDE_DEPTH}: {stack + (name,)}")
        if not re.fullmatch(r"[a-z0-9!_-]+", name):
            raise ValueError(f"Unsafe source: {name}")
        if name not in written:
            if len(written) >= MAX_SOURCE_FILES:
                raise ValueError(f"Source file budget exceeds {MAX_SOURCE_FILES}")
            object_ref = f"{revision}:data/{name}"
            content = blobs.read(object_ref, MAX_SOURCE_BYTES - total_bytes)
            total_bytes += len(content)
            text = content.decode("utf-8")
            rows = list(parse_v2fly(text))
            total_rules += sum(not isinstance(rule, str) for rule, _ in rows)
            if total_rules > MAX_SOURCE_RULES:
                raise ValueError(f"Source rule budget exceeds {MAX_SOURCE_RULES}")
            (data / name).write_text(text, encoding="utf-8", newline="\n")
            written.add(name)
            rows_by_name[name] = rows
        else:
            rows = rows_by_name[name]
        if not recurse or name in expanded:
            return
        expanded.add(name)
        for rule, _ in rows:
            if isinstance(rule, str):
                export(rule, True, stack + (name,))

    with open_git_blobs(repo) as blobs:
        for name in sorted(recursive_names):
            export(name, True)
        for name in sorted(explicit_names):
            export(name, False)
        license_text = blobs.read(f"{revision}:LICENSE", MAX_SOURCE_BYTES - total_bytes)
    (snapshot / "V2FLY-LICENSE").write_bytes(license_text)
    voice_data = json.loads(voice)
    voice_rules(voice_data)
    (snapshot / "openai-voice.json").write_text(json_text(voice_data), encoding="utf-8", newline="\n")
    lock = {
        "v2fly_repository": "https://github.com/v2fly/domain-list-community",
        "v2fly_revision": revision,
        "voice_url": VOICE_URL,
        "sha256": {
            p.relative_to(snapshot).as_posix(): sha256(p.read_bytes())
            for p in sorted(snapshot.rglob("*")) if p.is_file()
        },
    }
    (snapshot / "lock.json").write_text(json_text(lock), encoding="utf-8", newline="\n")


def stabilize_lock(root: Path, snapshot: Path):
    """Keep the lock content-addressed; transient health belongs in run reports."""
    path = snapshot / "lock.json"
    lock = read_json(path)
    old_path = root / "sources/snapshot/lock.json"
    if old_path.exists():
        old = read_json(old_path)
        only_v2fly = lambda data: {key: value for key, value in data["sha256"].items() if key != "openai-voice.json"}
        if only_v2fly(old) == only_v2fly(lock):
            lock["v2fly_revision"] = old["v2fly_revision"]
    path.write_text(json_text(lock), encoding="utf-8", newline="\n")
