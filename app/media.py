"""Local media retention. Call under the application and storage locks."""
import hashlib
import json
import re
import wave
from pathlib import Path

from .config import MEDIA_EXTENSIONS, check_local_directory
from .source import protected_read, stream_digest
from .storage import digest, read_json, validate_segments, write_json


def identity(path):
    check_local_directory(path.parent)
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & 1024 or path.is_symlink()
            or info.st_nlink != 1 or not path.is_file() or not info.st_size):
        raise ValueError("Unsafe media")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def receipt(store, path):
    return store.root / ("upload-" + hashlib.sha256(path.name.encode()).hexdigest() + ".json")


def mark_upload(store, path, sha):
    write_json(receipt(store, path), {"identity": identity(path), "sha256": sha}, exclusive=True)


def saved(store, key):
    project = store.project(key)
    meta = store.metadata(key)
    if (meta["status"] not in ("DRAFT", "VALIDATED") or meta.get("error_code")
            or meta["test"] or meta["limit_seconds"] is not None
            or meta["source_unchanged"] is not True or meta["source_mtime_unchanged"] is not True
            or meta["source_sha256_before"] != meta["source_sha256_after"]):
        raise ValueError("Source required")
    raw = project / "raw_transcript.json"
    original = read_json(raw)["segments"]
    current = store.working(key)
    for segments in (original, current["segments"]):
        validate_segments(segments, meta["duration_seconds"])
        if len(segments) != meta["segment_count"] or not any(s["text"].strip() for s in segments):
            raise ValueError("Incomplete transcript")
    def timing(segments):
        return [(s["start"], s["end"]) for s in segments]
    if timing(original) != timing(current["segments"]) or digest(raw) != meta["raw_sha256"]:
        raise ValueError("Changed transcript")
    return meta, current


def fingerprint(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def references(store, path):
    refs = []
    check_local_directory(store.projects)
    for folder in store.projects.iterdir():
        if not re.fullmatch("[a-f0-9]{32}", folder.name):
            continue
        project = store.project(folder.name)
        ref = Path(read_json(project / "source_reference.json")["path"])
        if not ref.is_absolute() or str(ref).startswith("\\\\") or ".." in ref.parts:
            raise ValueError("Unknown reference")
        if ref == path or ref.resolve() == path.resolve():
            refs.append(folder.name)
    return refs


def playback_identity(audio, duration):
    info = identity(audio)
    with wave.open(str(audio), "rb") as wav:
        if (wav.getparams()[:3] != (1, 2, 16000) or wav.getnframes() < 1
                or abs(wav.getnframes()/16000 - duration) > .001
                or info[2] < 44 + wav.getnframes()*2):
            raise ValueError("Invalid playback")
    return info


def inbox_file(store, name):
    if (not re.fullmatch(r"[a-f0-9]{10}_[^/\\:]+", name) or Path(name).name != name
            or Path(name).suffix.lower() not in MEDIA_EXTENSIONS):
        raise ValueError("Not an upload")
    return store.inbox / name


def inbox_plan(store, name, original_sha=None):
    path = inbox_file(store, name)
    info = identity(path)
    refs = references(store, path)
    if len(refs) != 1:
        raise ValueError("Missing or shared reference")
    key = refs[0]
    meta, current = saved(store, key)
    audio = store.project(key) / "work" / "audio.wav"
    if original_sha is not None and meta.get("playback_removed") and not audio.exists():
        audio_info = validated_pdf(store.project(key), meta, current)
    else:
        audio_info = playback_identity(audio, meta["duration_seconds"])
    sha = meta["source_sha256_after"]
    if original_sha is None:
        if read_json(receipt(store, path)) != {"identity": info, "sha256": sha}:
            raise ValueError("Not owned")
        # The upload receipt and both hashes of the protected source agree.
        # Avoid an additional read of the entire video after the worker exits.
    elif original_sha != sha or digest(path) != sha:
        raise ValueError("Changed upload")
    token = fingerprint([name, info, key, meta, current, audio_info])
    return path, info, token


def validated_pdf(project, meta, current):
    version = int(meta["version"])
    snapshot = read_json(project / f"validated_v{version}.json")
    pdf = project / "exports" / f"transcription_v{version}.pdf"
    data = pdf.read_bytes()
    if (meta["status"] != "VALIDATED" or snapshot["validation"] != "VALIDATED"
            or any(snapshot[k] != v for k, v in current.items())
            or not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF")):
        raise ValueError("Validation required")
    return hashlib.sha256(data).hexdigest()


def playback_plan(store, key):
    project = store.project(key)
    meta, current = saved(store, key)
    pdf_sha = validated_pdf(project, meta, current)
    path = project / "work" / "audio.wav"
    info = playback_identity(path, meta["duration_seconds"])
    if references(store, path):
        raise ValueError("Playback used as source")
    return path, info, fingerprint([key, meta, current, info, pdf_sha])


def cleanup(store, payload, release):
    def apply(path, info, token):
        if release:
            if payload.get("confirmed") is not True or payload.get("token") != token or identity(path) != info:
                raise ValueError("New preview required")
            path.unlink()
        return {"bytes": info[2], "token": token}

    if "project" in payload:
        key = payload["project"]
        result = apply(*playback_plan(store, key))
        if release:
            store.metadata(key, playback_removed=True)
        return result
    name = payload["name"]
    candidate = inbox_file(store, name)
    external = Path(payload.get("original", ""))
    if (not external.is_absolute() or ".." in external.parts or str(external).startswith("\\\\")
            or external.name.casefold() != name[11:].casefold()):
        raise ValueError("Original required")
    original_info = identity(external)
    if external.resolve().is_relative_to(store.root.resolve()) or original_info[2] != identity(candidate)[2]:
        raise ValueError("Original must be outside application storage")
    # Keep the read-only original protected until the selected copy is released.
    with protected_read(external) as stream:
        path, info, token = inbox_plan(store, name, stream_digest(stream))
        if identity(external) != original_info:
            raise ValueError("Original changed")
        return apply(path, info, fingerprint([token, str(external), original_info]))


def after_success(store, path, key):
    if path.parent != store.inbox or not receipt(store, path).is_file():
        return
    if Path(read_json(store.project(key) / "source_reference.json")["path"]) != path:
        return
    candidate, info, _ = inbox_plan(store, path.name)
    if identity(candidate) == info:
        candidate.unlink()
        receipt(store, candidate).unlink()
