"""Record only literature actually present at the answer provider boundary.

A retrieval or a separate assessor's input is not an answer exposure. Display
artifacts contain host-rendered literature only, never the whole conversation.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import re

from ..artifact_refs import ArtifactRefV1, canonical_json_bytes, validate_relative_artifact_path

_BOUNDARY = ContextVar("caelab_answer_delivery", default=None)
_SUFFIX = "\n... [절단됨]"


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parts(messages):
    """Decode the provider's final user message and ordered tool return fields."""
    user = None
    tools = []
    for message in messages:
        content = message.get("content")
        if message.get("role") == "user" and user is None and isinstance(content, str):
            user = content
        if message.get("role") == "tool":
            tools.append(content)
        elif isinstance(content, list):
            tools.extend(block["content"] for block in content if block.get("type") == "tool_result")
    return user or "", tools


def observe_http(payload):
    """Called only at the HTTP send boundary, after each adapter's conversions."""
    observe = _BOUNDARY.get()
    if observe is None:
        return
    if "contents" in payload:  # Gemini transmits a JSON object, not the incoming tool string.
        parts = [part for m in payload["contents"] if m["role"] == "user" for part in m["parts"]]
        user = next((part["text"] for part in parts if "text" in part), "")
        tools = [canonical_json_bytes(part["functionResponse"]["response"]).decode()
                 for part in parts if "functionResponse" in part]
        observe(user, tools)
    else:
        observe(*_parts(payload["messages"]))


def observe_cli_started():
    """The subscribed CLI has inherited the UTF-8 prompt via stdin."""
    observe = _BOUNDARY.get()
    if observe is not None:
        observe()


@contextmanager
def answer_boundary(provider, messages, round_number, record):
    if record is None:
        yield
        return
    if not getattr(provider, "records_answer_transport", False):
        # A custom step implementation receives these messages directly.
        record(round_number, *_parts(messages))
        yield
        return

    def delivered(user=None, tools=None):
        # CLI structured actions embed the same strings verbatim behind role
        # prefixes. Only the transport can confirm the process actually started.
        if user is None:
            user, tools = _parts(messages)
        record(round_number, user, tools)

    token = _BOUNDARY.set(delivered)
    try:
        yield
    finally:
        _BOUNDARY.reset(token)


def capture(round_number, user, tools, initial, offset, dispatches):
    """Match only the host's own record offsets. Arbitrary text may contain fake JSON."""
    batch = []
    # Both limits append markers. Even an identical run of dots in a source
    # must not be counted as evidence that was present beyond the cutoff.
    user = user.removesuffix("...[절단]").removesuffix("\n... [프롬프트 상한 절단]")
    for start, rendered, cid in initial:
        start += offset
        if start >= len(user):
            continue
        display = user[start:start + len(rendered)]
        if display != rendered:
            # The character cap may end in a partially encoded string. Capture
            # only the actual host record prefix, never unrelated prompt text.
            common = 0
            for left, right in zip(display, rendered):
                if left != right:
                    break
                common += 1
            display = display[:common]
        if display:
            batch.append(({"round": round_number, "kind": "initial", "citation_id": cid,
                           "offset": start, "truncated": display != rendered}, display))
    for i, display in enumerate(tools):
        if i >= len(dispatches) or not isinstance(display, str):
            continue
        event, materials = dispatches[i]
        if "collected_refs" not in event:
            continue
        batch.append(({"round": round_number, "kind": "knowledge.search",
                       "dispatch_index": i, "dispatch_round": event["round"],
                       "call_id": event["call"]["call_id"],
                       "collected_ids": [m["citation_id"] for m in materials]}, display))
    return batch


def _initial_text(record, display, source):
    if not record["truncated"]:
        row = json.loads(display)
        cid = source["citation_id"]
        if (row["citation"] != cid or row["citation_tag"] != f"[근거: {cid}]"
                or row["text"] != source["text"]):
            raise ValueError("Initial literature record mismatch")
        return row["text"]
    # JSON escapes occupy multiple characters on the wire. Decode the longest
    # complete prefix of the final text field without synthesizing a character.
    head, sep, tail = display.partition(', "text": "')
    if not sep or not tail:
        return ""
    fields = json.loads(head + "}")
    cid = source["citation_id"]
    if fields.get("citation") != cid or fields.get("citation_tag") != f"[근거: {cid}]":
        return ""
    encoded = json.dumps(source["text"], ensure_ascii=False)[1:-1]
    tail = tail[:len(encoded)]
    if not encoded.startswith(tail):
        raise ValueError("Initial literature prefix mismatch")
    for trim in range(6):  # JSON escape longest incomplete suffix is five characters.
        try:
            return json.loads('"' + tail[:len(tail) - trim] + '"')
        except ValueError:
            continue
    return ""


def _excerpts(record, display, sources):
    if record["kind"] == "initial":
        cid = record["citation_id"]
        yield cid, _initial_text(record, display, sources[cid])
        return
    result = json.loads(display)
    if result.get("status") != "ok":
        return  # An envelope containing only a summary or opaque excerpt has no hits.
    if result["call_id"] != record["call_id"]:
        raise ValueError("Literature tool call identity mismatch")
    for hit in result["data"].get("hits", ()):
        cid = hit["citation"]
        if cid not in record["collected_ids"]:
            continue
        source = sources[cid]
        if (hit["citation_tag"] != f"[근거: {cid}]" or cid != f"{hit['source_id']}:{hit['chunk_id']}"
                or hit["text_sha256"] != source["text_sha256"]
                or hit.get("document_sha256") != source.get("document_sha256")):
            raise ValueError("Literature hit identity mismatch")
        text = hit["text"]
        if text != source["text"]:
            if not text.endswith(_SUFFIX):
                raise ValueError("Unknown literature truncation")
            text = text[:-len(_SUFFIX)]
        yield cid, text


def _project(record, display, sources, materials):
    spans = []
    for cid, text in _excerpts(record, display, sources):
        source = sources[cid]
        if not source["text"].startswith(text):
            raise ValueError("Shown passage differs from source")
        body = re.sub(r"\[근거:\s*[^]]+\]", "", text).strip()
        if (not body or body == source.get("topic")
                or all(re.fullmatch(r"#{1,6}\s+[^\n]+", line.strip()) for line in body.splitlines() if line.strip())):
            continue
        sha = _sha(text)
        spans.append({"citation_id": cid, "start": 0, "end": len(text), "text_sha256": sha,
                      "source_text_sha256": source["text_sha256"]})
        # This renderer only clips suffixes. Preserve each round above, and use
        # the longest actual prefix for the existing per-ID discussion view.
        if cid in materials and len(materials[cid]["text"]) >= len(text):
            continue
        item = dict(source)
        if text != source["text"]:
            item.update(text=text, text_sha256=sha, source_text_sha256=source["text_sha256"])
            if item.get("char_start") is not None:
                item["char_end"] = item["char_start"] + len(text)
            if item.get("line_start") is not None:
                item["line_end"] = item["line_start"] + len(text.splitlines()) - 1
            if item.get("page_start") is not None:
                breaks = [i for i in item.get("page_breaks", ()) if i < len(text)]
                item["page_end"] = item["page_start"] + len(breaks)
                if "page_breaks" in item:
                    item["page_breaks"] = breaks
        materials[cid] = item
    return spans


def freeze(root, request_id, collected, deliveries, producer):
    """Write immutable, deduplicated UTF-8 displays only from the settling thread."""
    sources = {}
    for item in collected:
        prior = sources.setdefault(item["citation_id"], item)
        if prior["text_sha256"] != item["text_sha256"] or prior.get("document_sha256") != item.get("document_sha256"):
            raise ValueError("Conflicting sources for a literature citation")
    materials, records, refs = {}, [], {}
    for record, display in deliveries:
        sha = _sha(display)
        if sha not in refs:
            path = f"requests/{request_id}/literature/{sha}.utf8"
            target = root / validate_relative_artifact_path(path, root=root)
            target.parent.mkdir(parents=True, exist_ok=True)
            raw = display.encode("utf-8")
            with target.open("xb") as stream:
                stream.write(raw)
            refs[sha] = ArtifactRefV1(id=f"literature-display:{request_id}:{len(refs)}",
                                      path=path, sha256=sha, size=len(raw), role="literature_display",
                                      format_id="cae-literature-display-v1", producer=producer).to_dict()
        records.append({**record, "display_ref": refs[sha],
                        "spans": _project(record, display, sources, materials)})
    # Full displayed sources already live in the frozen material list.
    collection = [item if item != materials.get(cid) else
                  {"citation_id": cid, "text_sha256": item["text_sha256"], "from_display": True}
                  for cid, item in sources.items()]
    return list(materials.values()), {"schema_version": 1, "collection": collection, "deliveries": records}


def bind_events(events, manifest):
    """Separate collection from actual answer exposures, including unsent tools."""
    dispatch = [ev for ev in events if ev.get("stage") == "tool_dispatch"]
    for index, event in enumerate(dispatch):
        if "collected_refs" not in event:
            continue
        shown = {}
        rounds = []
        for record in manifest["deliveries"]:
            if record.get("dispatch_index") != index:
                continue
            rounds.append(record["round"])
            for span in record["spans"]:
                cid = span["citation_id"]
                if cid not in shown or shown[cid]["end"] < span["end"]:
                    shown[cid] = span
        event["answer_rounds"] = rounds
        visible = []
        for ref in event["collected_refs"]:
            span = shown.get(ref["citation"])
            if span is None:
                continue
            if span["source_text_sha256"] != ref["text_sha256"]:
                raise ValueError("Literature dispatch hash mismatch")
            if span["text_sha256"] != ref["text_sha256"]:
                ref = {**ref, "text_sha256": span["text_sha256"],
                       "source_text_sha256": span["source_text_sha256"]}
            visible.append(ref)
        event["evidence_refs"] = visible
        event["limits"] = {**event["limits"], "valid_count": len(visible),
                           "truncated": event["limits"].get("truncated", False)
                           or bool(rounds and visible != event["collected_refs"])}


def verify(root, turn, manifest, events):
    """Replay the stored bytes without re-rendering a prompt or loading the active corpus."""
    if manifest.get("schema_version") != 1:
        raise ValueError("Unsupported literature display version")
    shown = [m for m in turn["provided_materials"] if m["source"] == "knowledge"]
    by_id = {m["citation_id"]: m for m in shown}
    sources = {}
    for raw in manifest["collection"]:
        cid = raw["citation_id"]
        item = by_id[cid] if raw.get("from_display") else raw
        if cid in sources or _sha(item["text"]) != raw["text_sha256"]:
            raise ValueError("Collected literature hash mismatch")
        sources[cid] = item
    tools = [ev for ev in events if ev.get("stage") == "tool_dispatch"]
    for tool in tools:
        for ref in tool.get("collected_refs", ()):
            item = sources[ref["citation"]]
            if item["text_sha256"] != ref["text_sha256"] or item.get("document_sha256") != ref.get("document_sha256"):
                raise ValueError("Collected literature differs from tool reference")
    materials = {}
    for rec in manifest["deliveries"]:
        ref = ArtifactRefV1.from_dict(rec["display_ref"])
        if (ref.role != "literature_display" or ref.format_id != "cae-literature-display-v1"
                or ref.path != f"requests/{turn['id']}/literature/{ref.sha256}.utf8"):
            raise ValueError("Literature display identity mismatch")
        raw = (root / validate_relative_artifact_path(ref.path, root=root)).read_bytes()
        if len(raw) != ref.size or hashlib.sha256(raw).hexdigest() != ref.sha256:
            raise ValueError("Literature display SHA256 mismatch")
        if rec["kind"] == "knowledge.search":
            i = rec["dispatch_index"]
            if type(i) is not int or not 0 <= i < len(tools):
                raise ValueError("Unknown literature dispatch")
            tool = tools[i]
            if (tool["call"]["call_id"] != rec["call_id"] or tool["round"] != rec["dispatch_round"]
                    or [r["citation"] for r in tool["collected_refs"]] != rec["collected_ids"]
                    or tool["round"] >= rec["round"]):
                raise ValueError("Literature tool round mismatch")
        elif rec["kind"] != "initial":
            raise ValueError("Unknown literature display kind")
        if _project(rec, raw.decode("utf-8"), sources, materials) != rec["spans"]:
            raise ValueError("Literature display span mismatch")
    if list(materials.values()) != shown or list(materials) != turn["citations"]["shown_ids"]:
        raise ValueError("Literature delivery differs from the evidence pack")
    check = [dict(tool) for tool in tools]
    bind_events(check, manifest)
    if check != tools:
        raise ValueError("Literature dispatch differs from its returned evidence")
    return list(sources.values())
