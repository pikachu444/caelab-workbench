"""Resolve only literature that actually reached an answer, against its original publication.

The provider's source:chunk tag is an alias local to the answer. A verified
citation separately identifies the request, permission, document and exact
displayed span. No operation searches the current corpus or accepts a file
path from a model.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import uuid

from ..artifact_refs import (
    ArtifactRefV1, EvidenceEnvelopeV1, ProducerIdentity, canonical_json_bytes,
    canonical_sha256, validate_relative_artifact_path,
)
from . import corpus
from .contracts import CorpusChunkSpec, RoleReadPolicyV1, map_corpus_source_kind_to_envelope

_PRODUCER = ProducerIdentity("caelab.assist.literature_citations", "1.0")
_SHA = re.compile("[0-9a-f]{64}")


def _require(condition):
    if not condition:
        raise ValueError("Literature citation integrity mismatch")


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _header(request_id, context_hash, role_policy, index_sha256, corpus_revision):
    policy = (role_policy if isinstance(role_policy, RoleReadPolicyV1)
              else RoleReadPolicyV1.from_dict(role_policy))
    _require(request_id and _SHA.fullmatch(context_hash) and "knowledge" in policy.allowed_evidence_sources)
    return {"schema_version": 1, "request_id": request_id, "request_context_hash": context_hash,
            "role_policy_sha256": policy.policy_sha256, "index_sha256": index_sha256,
            "corpus_revision": corpus_revision}


def _path(root, digest):
    _require(_SHA.fullmatch(digest))
    relative = f"literature/{digest}"
    validate_relative_artifact_path(f"{root.name}/{relative}", root=root.parent)
    return root / relative


def _ref(role, sha, size):
    return ArtifactRefV1(id=f"{role}:{sha}", role=role, path=f"literature/{sha}",
                         sha256=sha, size=size, producer=_PRODUCER,
                         format_id="utf8" if role == "document_chunk" else "original").to_dict()


def _retain(root, raw, role):
    digest = _hash(raw)
    target = _path(root, digest)
    target.parent.mkdir(exist_ok=True, parents=True)
    try:
        with target.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        with target.open("rb") as stream:
            _require(hashlib.file_digest(stream, "sha256").hexdigest() == digest)
    return _ref(role, digest, len(raw))


def _read(root, ref, role):
    # Derive paths from the expected digest; never open a caller-supplied path.
    digest = ref["sha256"]
    raw = _path(root, digest).read_bytes()
    _require(_hash(raw) == digest and canonical_json_bytes(ref) == canonical_json_bytes(_ref(role, digest, len(raw))))
    return raw


def _public_uri(value):
    if not isinstance(value, str) or re.search(r"[\s\\?#\x00-\x1f]", value):
        return None
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").rstrip(".")
        if (parsed.scheme not in {"http", "https"} or not host or parsed.username is not None
                or parsed.port == 0 or "%" in host or host.endswith((".local", ".localhost", ".internal", ".lan"))):
            return None
    except ValueError:
        return None
    try:
        return value if ipaddress.ip_address(host).is_global else None
    except ValueError:
        return value if "." in host and not re.fullmatch(r"[0-9.]+", host) else None


def _copy_allowed(license_data):
    name = license_data["id"]
    return (isinstance(name, str) and name.strip().casefold() not in {"", "unknown", "noassertion", "none"}
            and (license_data["redistribution"] is True
                 or license_data["redistribution"] in ("allowed", "notice_required")))


def _capture_source(pin, source, root, check):
    # Read and verify every required notice before allowing any new copy.
    pin.check_authority()
    license_data = source.license
    notices = [pin.read(item["path"], item["sha256"]) for item in license_data.get("notice_files", ())]
    if license_data.get("notice_required") or license_data["redistribution"] == "notice_required":
        _require(notices)
    corpus._check_cancel(check)
    raw = pin.read(f"sources/{source.local_relative_path}", source.sha256)
    _require(len(raw) == source.byte_length and all(n.strip() for n in notices))
    corpus._check_cancel(check)
    origin = {
        "corpus_id": pin.manifest.corpus_id, "manifest_sha256": pin.manifest_sha256,
        "overlay_sha256": pin.overlay_sha256, "source_kind": source.source_kind,
        "source_revision": source.commit, "url": _public_uri(source.uri),
        "extraction_quality": source.extraction_quality, "pdf": corpus._is_paginated(source),
        "license": {"id": license_data["id"], "source_uri": _public_uri(license_data["source_uri"]),
                    "redistribution": license_data["redistribution"],
                    "notice_required": license_data.get("notice_required", False),
                    "notice_refs": [_retain(root, n, "literature_notice") for n in notices]},
        "source_ref": _retain(root, raw, "document_source"),
    }
    return origin


def _content(raw, origin, check):
    corpus._check_cancel(check)
    text, offsets = corpus._document_text(raw, pdf=origin["pdf"], check_cancelled=check)
    corpus._check_cancel(check)
    _, starts, ends = corpus._line_spans(text)
    return text, offsets, starts, ends


def _restore_source(root, origin, check):
    _require(set(origin) == {"corpus_id", "manifest_sha256", "overlay_sha256", "source_kind", "source_revision",
                             "url", "extraction_quality", "pdf", "license", "source_ref"})
    license_data = origin["license"]
    _require(set(license_data) == {"id", "source_uri", "redistribution", "notice_required", "notice_refs"})
    _require(_SHA.fullmatch(origin["manifest_sha256"])
             and (origin["overlay_sha256"] is None or _SHA.fullmatch(origin["overlay_sha256"]))
             and type(origin["pdf"]) is bool and origin["extraction_quality"] in {"verified", "complete"}
             and _public_uri(origin["url"]) == origin["url"]
             and _public_uri(license_data["source_uri"]) == license_data["source_uri"]
             and type(license_data["notice_required"]) is bool and _copy_allowed(license_data))
    notices = license_data["notice_refs"]
    _require(isinstance(notices, list))
    if license_data["notice_required"] or license_data["redistribution"] == "notice_required":
        _require(notices)
    for ref in notices:
        corpus._check_cancel(check)
        _require(_read(root, ref, "literature_notice").strip())
    return _content(_read(root, origin["source_ref"], "document_source"), origin, check)


def _shown(item):
    alias = item["citation_id"]
    _require(item["source"] == "knowledge" and isinstance(alias, str) and alias and item["text"].strip()
             and _hash(item["text"].encode()) == item["text_sha256"])
    return alias


def _match(item, spec):
    """A tool or prompt may have clipped the tail, including part of a line."""
    text = item["text"]
    _require(spec.citation == item["citation_id"] and spec.text.startswith(text))
    partial = text != spec.text
    breaks = [offset for offset in spec.page_breaks or () if offset < len(text)]
    expected = {
        "document_sha256": spec.document_sha256, "edition": spec.edition,
        "line_start": spec.line_start, "line_end": spec.line_start + len(text.splitlines()) - 1,
        "char_start": spec.char_start, "char_end": spec.char_start + len(text),
        "page_start": spec.page_start, "page_end": spec.page_start + len(breaks) if spec.page_start else None,
        "source_text_sha256": spec.text_sha256 if partial else None,
    }
    _require(canonical_json_bytes({k: item.get(k) for k in expected}) == canonical_json_bytes(expected)
             and canonical_json_bytes(item.get("page_breaks", [])) == canonical_json_bytes(breaks))


def _uuid(kind, fields):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"caelab/{kind}/v1/{canonical_sha256(fields)}"))


def _restore_chunk(locator, content):
    text, offsets, starts, ends = content
    _require(not {"text", "coverage_facets"}.intersection(locator))
    spec = CorpusChunkSpec.from_dict({**locator, "coverage_facets": {},
                                     "text": text[locator["char_start"]:locator["char_end"]]})
    _require(spec.line_end <= len(ends) and spec.char_start == starts[spec.line_start - 1]
             and spec.char_end == ends[spec.line_end - 1] and spec.char_end - spec.char_start == len(spec.text))
    if offsets is not None:
        _require(spec.page_start and spec.page_end < len(offsets))
        spec = corpus._verify_pdf_page_span(spec, offsets)
    else:
        _require(spec.page_start is None)
    return spec


def _entry(header, item, spec, origin, display_ref):
    _require(spec.document_sha256 == origin["source_ref"]["sha256"]
             and item["source_kind"] == origin["source_kind"] and item["review_status"] == "approved"
             and header["corpus_revision"] and _SHA.fullmatch(header["index_sha256"]))
    _match(item, spec)
    # Retain the full chunk locator and hash, never the undisplayed tail.
    locator = {k: v for k, v in spec.to_dict().items() if k not in {"text", "coverage_facets"}}
    span = {key: item[key] for key in ("line_start", "line_end", "char_start", "char_end")}
    payload = {
        "corpus_id": origin["corpus_id"], "corpus_revision": header["corpus_revision"],
        "source_id": spec.source_id, "source_ref": origin["source_ref"],
        "chunk_id": spec.chunk_id, "chunk_ref": display_ref, "document_sha256": spec.document_sha256,
        "text_sha256": item["text_sha256"], "edition": spec.edition, "span": span,
        "page_start": item["page_start"], "page_end": item["page_end"], "section_path": list(spec.section_path),
    }
    owner = {"scope": "consumer", "id": f"expert:{header['request_id']}"}
    envelope = EvidenceEnvelopeV1.create(
        id=_uuid("document", {**header, "payload": payload, "origin": origin, "locator": locator}),
        kind="document_chunk", payload=payload,
        provenance={"producer": _PRODUCER, "artifact_owners": {
            ref["id"]: owner for ref in (origin["source_ref"], display_ref)},
            "sources": [{"source_kind": map_corpus_source_kind_to_envelope(origin["source_kind"]),
                         "source_id": spec.source_id, "source_revision": origin["source_revision"], "url": origin["url"]}]},
        availability={"state": "available", "reason_codes": [], "missing_artifact_ids": []},
    )
    record = {
        "schema_version": 1, "request_context_hash": header["request_context_hash"],
        "role_policy_sha256": header["role_policy_sha256"], "citation_kind": "document_chunk",
        "source_labels": ["knowledge"], "renderer_id": "cae-literature-utf8", "renderer_version": "1",
        "display_ref": display_ref, "text_sha256": item["text_sha256"],
        "source": {"envelope_id": envelope.id, **{key: payload[key] for key in
                   ("source_ref", "chunk_ref", "document_sha256", "text_sha256", "span")}},
    }
    record["citation_id"] = _uuid("citation", record)
    return {"status": "verified", "locator": locator, "envelope": envelope.to_dict(), "record": record}


def _not_archived(pin, item, status="source_unavailable"):
    result = {"status": status}
    if isinstance(pin, corpus._SourcePin):
        spec = pin.chunks.get(item["citation_id"])
        if (spec is not None and item.get("document_sha256") == spec.document_sha256
                and item.get("edition") == spec.edition and item.get("source_kind") == spec.source_kind):
            source = pin.sources[spec.source_id]
            result["source"] = {"source_id": spec.source_id, "chunk_id": spec.chunk_id,
                                "source_kind": spec.source_kind, "edition": spec.edition,
                                "document_sha256": spec.document_sha256, "url": _public_uri(source.uri)}
    return result


def freeze_unavailable(root, request_id, *, index, shown, context_hash, role_policy):
    """Seal the original request identity and public metadata without any filesystem access."""
    header = _header(request_id, context_hash, role_policy, getattr(index, "index_digest", None),
                     getattr(index, "corpus_revision", None))
    pin = getattr(index, "_source_pin", None)
    links = {}
    for item in shown:
        alias = _shown(item)
        _require(alias not in links)
        links[alias] = _not_archived(pin, item)
    return {**header, "documents": {}, "citations": links}


def freeze(root, request_id, *, index, shown, context_hash, role_policy, check_cancelled=None):
    """Capture only displayed, approved, redistributable sources from the request's verified index."""
    root = Path(root)
    header = _header(request_id, context_hash, role_policy, getattr(index, "index_digest", None),
                     getattr(index, "corpus_revision", None))
    pin = getattr(index, "_source_pin", None)
    if pin is not None:
        _require(isinstance(pin, corpus._SourcePin) and pin.directory.name == header["index_sha256"]
                 and pin.manifest.revision == header["corpus_revision"])
    documents, links = {}, {}
    for item in shown:
        corpus._check_cancel(check_cancelled)
        alias = _shown(item)
        _require(alias not in links)
        links[alias] = _not_archived(pin, item)
        if pin is None:
            continue
        _require(alias in pin.chunks)
        spec = pin.chunks[alias]
        _match(item, spec)
        source = pin.sources[spec.source_id]
        _require(spec.review_status == item["review_status"] and spec.source_kind == item["source_kind"])
        if not _copy_allowed(source.license) or not source.local_relative_path:
            continue
        if spec.review_status != "approved" or source.extraction_quality not in {"verified", "complete"}:
            links[alias] = _not_archived(pin, item, "unreviewed")
            continue
        _require(index.approved_sources.get(source.source_id) == {
            "source_id": source.source_id, "document_sha256": source.sha256, "edition": source.edition,
            "extraction_quality": source.extraction_quality, "status": "approved",
            "index_sha256": header["index_sha256"], "manifest_sha256": pin.manifest_sha256,
            "overlay_sha256": pin.overlay_sha256,
        })
        if source.source_id not in documents:
            try:
                origin = _capture_source(pin, source, root, check_cancelled)
            except FileNotFoundError:
                continue  # Absent before capture. An absent archived file on reopening is corruption.
            documents[source.source_id] = origin
        # The pinned chunk was already extracted and checked against these
        # exact bytes by the corpus loader. Defer re-extraction to reopening.
        corpus._check_cancel(check_cancelled)
        display_ref = _retain(root, item["text"].encode(), "document_chunk")
        links[alias] = _entry(header, item, spec, documents[source.source_id], display_ref)
    return {**header, "documents": documents, "citations": links}


def verify(root, request_id, manifest, *, shown, context_hash, role_policy, index_sha256, corpus_revision,
           check_cancelled=None):
    """Recheck the archived files and locations independently of the current index."""
    root = Path(root)
    header = _header(request_id, context_hash, role_policy, index_sha256, corpus_revision)
    docs, links = manifest["documents"], manifest["citations"]
    _require(isinstance(docs, dict) and isinstance(links, dict))
    _require(canonical_json_bytes(manifest) == canonical_json_bytes({**header, "documents": docs, "citations": links}))
    contents, results, issued = {}, {}, set()
    for item in shown:
        corpus._check_cancel(check_cancelled)
        alias = _shown(item)
        _require(alias not in results and alias in links)
        entry = links[alias]
        status, cid = entry["status"], None
        if status in {"source_unavailable", "unreviewed"}:
            _require(set(entry) in ({"status"}, {"status", "source"}))
            source = entry.get("source", {})
            if "source" in entry:
                _require(set(source) == {"source_id", "chunk_id", "source_kind", "edition", "document_sha256", "url"}
                         and alias == f"{source['source_id']}:{source['chunk_id']}"
                         and all(source[key] == item[key] for key in ("source_kind", "edition", "document_sha256"))
                         and _public_uri(source["url"]) == source["url"])
            url = source.get("url")
        else:
            source_id = entry["locator"]["source_id"]
            _require(source_id in docs)
            if source_id not in contents:
                contents[source_id] = _restore_source(root, docs[source_id], check_cancelled)
            display_ref = entry["record"]["display_ref"]
            _require(_read(root, display_ref, "document_chunk") == item["text"].encode())
            spec = _restore_chunk(entry["locator"], contents[source_id])
            expected = _entry(header, item, spec, docs[source_id], display_ref)
            _require(canonical_json_bytes(expected) == canonical_json_bytes(entry))
            url = docs[source_id]["url"]
            cid = entry["record"]["citation_id"]
            _require(cid not in issued)
            issued.add(cid)
        results[alias] = {"status": status, "citation_id": cid, "document_sha256": item.get("document_sha256"),
                          "text_sha256": item["text_sha256"], "edition": item.get("edition"), "url": url}
    _require(results.keys() == links.keys() and contents.keys() == docs.keys())
    return results
