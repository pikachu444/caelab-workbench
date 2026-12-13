"""Publication-pinned evidence, independent of the active search index or an LLM."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

import pytest

from caelab.artifact_refs import EvidenceEnvelopeV1, canonical_json_bytes
from caelab.assist import corpus, discussions, knowledge, literature_citations as citations, literature_delivery
from caelab.assist.contracts import build_role_read_policy
from test_assist_d20_tools import _make_sample_corpus


CONTEXT = "a" * 64
POLICY = build_role_read_policy("theory", ("knowledge",)).to_dict()
SAMPLE = Path(__file__).resolve().parents[1] / "docs/tutorials/assets/poisson/manifest.json"


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _publish(base, *, rights="notice_required", approved=True, quality="verified", pdf=False):
    built, path = _make_sample_corpus(base, approved=approved)
    data = json.loads(path.read_bytes())
    source = data["sources"][0]
    locator = dict(source_id=source["source_id"], chunk_id="whole", line_start=1, line_end=2,
                   section_path=["Equations"])
    if pdf:
        # A real two-page PDF, including a page transition within the chunk.
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        writer = PdfWriter()
        for text in ("Weak form", "Boundary"):
            page = writer.add_blank_page(width=180, height=180)
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 10 90 Td ({text}) Tj ET".encode())
            page[NameObject("/Contents")] = writer._add_object(stream)
        body = io.BytesIO()
        writer.write(body)
        raw = body.getvalue()
        source.update(local_relative_path="edition.pdf", source_format="pdf",
                      parser={"id": "pdf", "version": "1"})
        locator.update(page_start=1, page_end=2)
    else:
        raw = ("한글 · Δ🌍\r\n" + "나" * 2480 + "HIDDEN_TAIL\n").encode()
    (path.parent / source["local_relative_path"]).write_bytes(raw)
    source.update(byte_length=len(raw), sha256=_sha(raw), extraction_quality=quality)
    source["license"].update(redistribution=rights)
    path.write_bytes(canonical_json_bytes(data))
    overlay = base / "overlay.json"
    overlay.write_bytes(canonical_json_bytes({"schema_version": 1, "chunks": [locator]}))
    receipt = corpus.build_corpus(path, output_root=built, review_overlay_path=overlay)
    index, _ = corpus.load_corpus_bundle(built)
    return index, Path(receipt.index_dir)


def _show(index, *, take=None):
    item = discussions._knowledge_entry_material(knowledge._to_entry(index.chunks[0]), {})
    tag = item["citation_id"]
    rendered = json.dumps({"citation": tag, "citation_tag": f"[근거: {tag}]", "text": item["text"]},
                          ensure_ascii=False)
    prefix = rendered if take is None else rendered.partition(', "text": "')[0] + ', "text": "' + json.dumps(
        item["text"][:take], ensure_ascii=False)[1:-1]
    delivery, = literature_delivery.capture(1, prefix, [], [(0, rendered, tag)], 0, [])
    materials = {}
    literature_delivery._project(*delivery, {tag: item}, materials)
    return list(materials.values())


def _freeze(root, index, shown, *, request="one", context=CONTEXT, **kwargs):
    return citations.freeze(root, request, index=index, shown=shown, context_hash=context,
                            role_policy=POLICY, **kwargs)


def _args(index, shown):
    return dict(context_hash=CONTEXT, role_policy=POLICY, shown=shown,
                index_sha256=index.index_digest, corpus_revision=index.corpus_revision)


def test_poisson_full_document_deduplicates_on_disk_but_ids_are_request_scoped(tmp_path):
    corpus.build_corpus(SAMPLE, output_root=tmp_path / "corpus")
    index, _ = corpus.load_corpus_bundle(tmp_path / "corpus")
    root, shown = tmp_path / "assets", _show(index)
    first = _freeze(root, index, shown)
    second = _freeze(root, index, shown, request="two", context="b" * 64)
    alias = "poisson:caelab-scipy-2d-pde-api-0000"
    summary = citations.verify(root, "one", first, **_args(index, shown))[alias]
    assert summary["status"] == "verified" and uuid.UUID(summary["citation_id"]).version == 5
    assert summary["citation_id"] != second["citations"][alias]["record"]["citation_id"]
    raw = SAMPLE.with_name("manual.md").read_bytes()
    assert summary["document_sha256"] == summary["text_sha256"] == _sha(raw)
    assert list((root / "literature").iterdir()) == [root / "literature" / _sha(raw)]
    assert first["citations"][alias]["record"]["source_labels"] == ["knowledge"]


def test_display_prefix_with_actual_unicode_and_notice_survives_a_move_and_fresh_process(tmp_path):
    root = tmp_path / "assets"
    with tempfile.TemporaryDirectory() as ephemeral:
        index, directory = _publish(Path(ephemeral))
        shown = _show(index, take=400)
        item, = shown
        # Publishing a different edition must not replace this request's source.
        (directory.parent.parent / "current.json").write_bytes(b"{}")
        manifest = _freeze(root, index, shown)
        record = manifest["citations"][item["citation_id"]]
        envelope = EvidenceEnvelopeV1.from_dict(record["envelope"])
        display = (root / record["record"]["display_ref"]["path"]).read_bytes()
        source = (root / envelope.payload["source_ref"].path).read_bytes()
        assert "HIDDEN_TAIL" in source.decode() and "HIDDEN_TAIL" not in canonical_json_bytes(manifest).decode()
        assert display.decode() == source.decode()[:400] == item["text"]
        assert envelope.payload["span"] == {"line_start": 1, "line_end": 2, "char_start": 0, "char_end": 400}
        assert envelope.payload["chunk_ref"].sha256 == _sha(display) == item["text_sha256"]
        assert record["locator"]["text_sha256"] == item["source_text_sha256"] != _sha(display)
        assert record["record"]["source"]["envelope_id"] == envelope.id
        assert str(directory) not in str(manifest) and "calculix_contact.md" not in str(manifest)
        notice, = manifest["documents"]["calculix-contact"]["license"]["notice_refs"]
        assert (root / notice["path"]).read_bytes() == b"Synthetic test license"
        args = _args(index, shown)
        expected = citations.verify(root, "one", manifest, **args)
        (root / "proof.json").write_bytes(canonical_json_bytes([manifest, args]))
    assert not directory.exists()
    moved = tmp_path / "다른 문서" / "assets"
    shutil.copytree(root, moved)
    script = (
        "from pathlib import Path;import json,sys;from caelab.assist import literature_citations as c;"
        "root=Path(sys.argv[1]);m,a=json.loads((root/'proof.json').read_bytes());"
        "print(json.dumps(c.verify(root,'one',m,**a)))"
    )
    env = dict(os.environ, CAELAB_CORPUS_INDEX_DIR=str(directory),
               PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    check = subprocess.run([sys.executable, "-B", "-c", script, str(moved)], cwd=moved,
                           capture_output=True, timeout=15, env=env, check=True)
    assert json.loads(check.stdout) == expected


@pytest.mark.parametrize("take,end", [(10, 1), (11, 2), (None, 2)])
def test_pdf_prefix_stops_at_the_actual_page_boundary(tmp_path, take, end):
    index, _ = _publish(tmp_path, pdf=True)
    shown = _show(index, take=take)
    root = tmp_path / "assets"
    manifest = _freeze(root, index, shown)
    payload = next(iter(manifest["citations"].values()))["envelope"]["payload"]
    assert payload["page_start"] == 1 and payload["page_end"] == end
    assert payload["span"]["line_end"] == end
    assert shown[0]["text"] == "Weak form\nBoundary\n"[:take]
    assert citations.verify(root, "one", manifest, **_args(index, shown))


@pytest.mark.parametrize("rights,approved,quality,status", [
    ("prohibited", True, "verified", "source_unavailable"),
    ("restricted", True, "verified", "source_unavailable"),
    ("local_only", True, "verified", "source_unavailable"),
    (False, True, "verified", "source_unavailable"),
    ("allowed", False, "verified", "unreviewed"),
    ("allowed", True, "partial", "unreviewed"),
])
def test_restricted_or_unapproved_documents_are_never_copied_or_issued(tmp_path, rights, approved, quality, status):
    index, _ = _publish(tmp_path, rights=rights, approved=approved, quality=quality)
    root, shown = tmp_path / "assets", _show(index)
    manifest = _freeze(root, index, shown)
    info, = citations.verify(root, "one", manifest, **_args(index, shown)).values()
    assert info["status"] == status and info["citation_id"] is None and not root.exists()
    assert info["url"] == "https://example.invalid/ccx/2.22"
    assert info["edition"] == "2.22" and info["document_sha256"] == shown[0]["document_sha256"]
    legacy = _freeze(root, None, shown)
    assert legacy["citations"][shown[0]["citation_id"]] == {"status": "source_unavailable"}


@pytest.mark.parametrize("file", ["manifest.json", "reviews.json", "licenses/LICENSE", "sources/calculix_contact.md"])
def test_source_or_rights_replaced_before_freeze_yields_no_copied_assets(tmp_path, file):
    index, directory = _publish(tmp_path)
    target = directory / file
    target.write_bytes(target.read_bytes() + b" ")
    with pytest.raises(ValueError):
        _freeze(tmp_path / "assets", index, _show(index))
    assert not (tmp_path / "assets").exists()


@pytest.mark.parametrize("which", ["source", "notice", "excerpt"])
def test_archived_files_are_rechecked_independently_of_the_live_index(tmp_path, which):
    index, _ = _publish(tmp_path)
    root, shown = tmp_path / "assets", _show(index, take=400)
    manifest = _freeze(root, index, shown)
    doc = manifest["documents"]["calculix-contact"]
    target = {"source": doc["source_ref"], "notice": doc["license"]["notice_refs"][0],
              "excerpt": next(iter(manifest["citations"].values()))["record"]["display_ref"]}[which]
    path = root / target["path"]
    path.write_bytes(b"?" + path.read_bytes()[1:])
    with pytest.raises(ValueError):
        citations.verify(root, "one", manifest, **_args(index, shown))
    with pytest.raises(ValueError):
        _freeze(root, index, shown)


def test_preexisting_missing_notice_is_unavailable_and_no_copy_is_attempted(tmp_path):
    index, directory = _publish(tmp_path)
    (directory / "licenses/LICENSE").unlink()
    root, shown = tmp_path / "assets", _show(index)
    manifest = _freeze(root, index, shown)
    info, = citations.verify(root, "one", manifest, **_args(index, shown)).values()
    assert info["status"] == "source_unavailable" and info["citation_id"] is None
    assert not root.exists()


def test_request_permissions_edition_span_alias_and_issuer_cannot_be_substituted(tmp_path):
    index, _ = _publish(tmp_path)
    root, shown = tmp_path / "assets", _show(index, take=400)
    manifest = _freeze(root, index, shown)
    args = _args(index, shown)
    alias = shown[0]["citation_id"]
    forbidden = build_role_read_policy("interpretation", ("result_summary",))
    for changes in ({"context_hash": "d" * 64}, {"index_sha256": "e" * 64},
                    {"role_policy": forbidden}, {"corpus_revision": "different"},
                    {"shown": [*shown, *shown]}, {"shown": []},
                    {"shown": [dict(shown[0], edition="2.23")]},
                    {"shown": [dict(shown[0], line_start=True)]},
                    {"shown": [dict(shown[0], source_text_sha256="9" * 64)]}):
        with pytest.raises(ValueError):
            citations.verify(root, "one", manifest, **{**args, **changes})
    for field, key, value in (("record", "citation_id", str(uuid.uuid4())), ("record", "source_labels", []),
                              ("envelope", "kind", "manual"), ("locator", "char_start", True),
                              ("locator", "chunk_id", "aliased")):
        forged = json.loads(canonical_json_bytes(manifest))
        forged["citations"][alias][field][key] = value
        with pytest.raises(ValueError):
            citations.verify(root, "one", forged, **args)
    with pytest.raises(RuntimeError, match="cancel"):
        _freeze(tmp_path / "empty", index, shown, check_cancelled=lambda: True)
    assert not (tmp_path / "empty").exists()


def test_same_edition_new_publication_with_same_alias_cannot_claim_the_old_display(tmp_path):
    original, _ = _publish(tmp_path)
    shown = _show(original, take=400)
    source_dir = tmp_path / "corpus_src"
    current = source_dir / "calculix_contact.md"
    new_text = current.read_bytes().replace(b"HIDDEN_TAIL", b"OTHER_TAIL!")
    current.write_bytes(new_text)
    manifest = json.loads((source_dir / "manifest.json").read_bytes())
    manifest["sources"][0].update(sha256=_sha(new_text), byte_length=len(new_text))
    (source_dir / "manifest.json").write_bytes(canonical_json_bytes(manifest))
    corpus.build_corpus(source_dir / "manifest.json", output_root=tmp_path / "corpus_idx",
                        review_overlay_path=tmp_path / "overlay.json")
    replacement, _ = corpus.load_corpus_bundle(tmp_path / "corpus_idx")
    assert replacement.index_digest != original.index_digest
    assert original.chunks[0].citation == replacement.chunks[0].citation
    assert shown[0]["text"] == _show(replacement, take=400)[0]["text"]
    root = tmp_path / "assets"
    pack = _freeze(root, original, shown)
    with pytest.raises(ValueError):
        _freeze(root, replacement, shown)
    with pytest.raises(ValueError):
        citations.verify(root, "one", pack, **_args(replacement, shown))
    original.approved_sources.clear()
    with pytest.raises(ValueError):
        _freeze(root, original, shown)


@pytest.mark.parametrize("where", ["publication", "archive"])
def test_no_link_traversal_even_for_identical_bytes(tmp_path, where):
    index, directory = _publish(tmp_path)
    root = tmp_path / "assets"
    shown = _show(index)
    if where == "archive":
        pack = _freeze(root, index, shown)
        link = root / "literature"
    else:
        link = directory / "sources"
    target = tmp_path / "redirected"
    assert link.resolve().is_relative_to(tmp_path.resolve()) and not target.exists()
    link.rename(target)
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="Junction|Symlink|reparse"):
        if where == "archive":
            citations.verify(root, "one", pack, **_args(index, shown))
        else:
            _freeze(root, index, shown)


def test_license_and_original_reference_are_bound_to_the_issued_citation(tmp_path):
    index, _ = _publish(tmp_path)
    root, shown = tmp_path / "assets", _show(index, take=400)
    pack = _freeze(root, index, shown)
    for changes in ({"redistribution": "restricted"}, {"notice_refs": []}, {"id": "unknown"},
                    {"id": "another-license"}, {"source_uri": "file:///local/profile-name"}):
        forged = json.loads(canonical_json_bytes(pack))
        forged["documents"]["calculix-contact"]["license"].update(changes)
        with pytest.raises(ValueError):
            citations.verify(root, "one", forged, **_args(index, shown))


def test_aborted_capture_keeps_pinned_identity_and_safe_metadata_without_disk_access(tmp_path, monkeypatch):
    index, _ = _publish(tmp_path)
    shown, root = _show(index), tmp_path / "no-assets"
    with monkeypatch.context() as isolated:
        isolated.setattr(Path, "open", lambda *a, **k: pytest.fail("Unexpected file access"))
        manifest = citations.freeze_unavailable(root, "one", index=index, shown=shown,
                                               context_hash=CONTEXT, role_policy=POLICY)
        summary, = citations.verify(root, "one", manifest, **_args(index, shown)).values()
    assert summary == {"status": "source_unavailable", "citation_id": None,
                       "document_sha256": shown[0]["document_sha256"], "text_sha256": shown[0]["text_sha256"],
                       "edition": "2.22", "url": "https://example.invalid/ccx/2.22"}
    assert not root.exists() and not manifest["documents"]
    origin = next(iter(manifest["citations"].values()))["source"]
    assert origin["source_id"] == "calculix-contact" and origin["chunk_id"] == "whole"
    for key, value in (("url", "file:///private"), ("edition", "other"), ("document_sha256", "a" * 64)):
        with monkeypatch.context() as changed:
            changed.setitem(origin, key, value)
            with pytest.raises(ValueError):
                citations.verify(root, "one", manifest, **_args(index, shown))


@pytest.mark.parametrize("unsafe", [
    "file:///local/private", "C:\\Users\\private", "https://login:secret@example.test/doc",
    "https://example.test/download?token=secret", "http://localhost/doc", "http://127.0.0.1/doc",
    "http://[::1]/doc", "http://10.1.2.3/doc", "https://example.test/path#secret",
    "https://example.test\n/token", "http://private.local/doc", "https://example.test:invalid/doc",
])
def test_unavailable_sources_never_publish_local_credentials_or_nonpublic_urls(tmp_path, unsafe):
    built, source = _make_sample_corpus(tmp_path, approved=True)
    config = json.loads(source.read_bytes())
    config["sources"][0]["uri"] = unsafe
    config["sources"][0]["license"]["redistribution"] = "local_only"
    source.write_bytes(canonical_json_bytes(config))
    corpus.build_corpus(source, output_root=built)
    index, _ = corpus.load_corpus_bundle(built)
    root, shown = tmp_path / "assets", _show(index)
    manifest = _freeze(root, index, shown)
    summary, = citations.verify(root, "one", manifest, **_args(index, shown)).values()
    assert summary["status"] == "source_unavailable" and summary["url"] is None
    assert unsafe not in str(manifest) and not root.exists()


def test_cancel_during_pdf_revalidation_without_parsing_pdf_twice_at_capture(tmp_path, monkeypatch):
    index, _ = _publish(tmp_path, pdf=True)
    root, shown = tmp_path / "assets", _show(index)
    with monkeypatch.context() as capture:
        capture.setattr(corpus, "_document_text", lambda *a, **k: pytest.fail("Duplicate PDF extraction"))
        manifest = _freeze(root, index, shown)
    original = corpus.rag._clean_pdf_text
    pages = []

    def page(text):
        pages.append(text)
        return original(text)

    monkeypatch.setattr(corpus.rag, "_clean_pdf_text", page)
    with pytest.raises(RuntimeError, match="cancel"):
        citations.verify(root, "one", manifest, **_args(index, shown), check_cancelled=lambda: bool(pages))
    assert len(pages) == 1
