"""Bounded, source-preserving retrieval over an explicitly supplied corpus.

This is a Chinese/English lexical retriever, not an embedding model. Retrieved
text remains an untrusted quotation; a match is never a verified financial fact.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
from collections import Counter
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_DOCUMENT_CHARS = 1_000_000
MAX_PAGES = 1_000
# Match the context/assessor whole-quotation ceiling. Chunk boundaries and
# offsets are established at ingestion/search, never by truncating a citation
# after verification.
CHUNK_CHARS = 1_000
CHUNK_OVERLAP = 100
# Applies to the whole active company/PIT corpus, before optional type/query
# filters. A legal byte-sized upload can otherwise contain hundreds of thousands
# of short paragraphs and amplify into unbounded dictionaries and token counters.
MAX_CANDIDATE_CHUNKS = 4_000


class DocumentError(ValueError):
    """An upload cannot be accepted as a bounded source document."""


class RetrievalLimitError(DocumentError):
    """A fixed, content-free failure; never return a partial ranked corpus."""

    error_code = "RETRIEVAL_CHUNK_LIMIT_EXCEEDED"

    def __init__(self):
        super().__init__(self.error_code)


class SourceDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    company_id: str = Field(min_length=1, max_length=120, pattern=r"^[\w.:-]+$")
    title: str = Field(min_length=1, max_length=300)
    available_at: date
    source_uri: str = Field(default="", max_length=2_048)
    text: str = Field(min_length=1, max_length=MAX_DOCUMENT_CHARS)
    pages: list[str] = Field(default_factory=list, max_length=MAX_PAGES)
    synthetic: bool = False
    logical_document_id: str = Field(default="", max_length=160)
    version: int = Field(default=1, ge=1, le=1_000_000, strict=True)
    supersedes: list[str] = Field(default_factory=list, max_length=20)
    document_type: Literal["annual_report", "quarter_report", "transcript", "research_note", "other"] = (
        "other"
    )

    @field_validator("title", "company_id", "text")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("source text and identifiers must not be blank")
        if "\x00" in value:
            raise ValueError("NUL bytes are not accepted")
        return value

    @field_validator("source_uri")
    @classmethod
    def provenance_only_uri(cls, value: str) -> str:
        if any(ord(char) < 32 for char in value):
            raise ValueError("source_uri contains control characters")
        scheme = urlsplit(value).scheme.lower()
        if scheme and scheme not in {
            "https",
            "http",
            "urn",
            "upload",
            "internal",
            "library",
            "sharepoint",
            "file",
        }:
            raise ValueError("source_uri scheme is not supported")
        return value

    @model_validator(mode="after")
    def pages_match_text(self) -> SourceDocument:
        if self.pages and "\n\n".join(self.pages) != self.text:
            raise ValueError("text must equal pages joined by two newlines")
        if self.supersedes and not self.logical_document_id.strip():
            raise ValueError("explicit supersedes requires logical_document_id")
        if any(not item or len(item) > 200 or any(ord(c) < 32 for c in item) for item in self.supersedes):
            raise ValueError("supersedes must contain bounded resource identifiers")
        if len(set(self.supersedes)) != len(self.supersedes):
            raise ValueError("supersedes identifiers must be unique")
        return self


def document_digest(payload: dict[str, Any]) -> str:
    """Hash the exact JSON snapshot, including source/date metadata."""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def parse_document(
    content: bytes,
    filename: str,
    company_id: str,
    title: str,
    available_at: date,
    source_uri: str = "",
) -> SourceDocument:
    """Read UTF-8 TXT/Markdown or a text-layer PDF. No URL fetching or OCR.

    Limits bound accepted bytes, pages and extracted text. PDF parsing should
    remain inside the deployment's resource-limited ingestion process.
    """
    if not content or len(content) > MAX_DOCUMENT_BYTES:
        raise DocumentError("document must contain 1 byte to 10 MiB")
    suffix = Path(filename).suffix.lower()
    pages: list[str] = []
    if suffix in {".txt", ".md", ".markdown"}:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise DocumentError("text uploads must use UTF-8 encoding") from exc
    elif suffix == ".pdf":
        if not content.startswith(b"%PDF-"):
            raise DocumentError("invalid PDF signature")
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(content), strict=True)
            if reader.is_encrypted:
                raise DocumentError("encrypted PDFs are not supported")
            if len(reader.pages) > MAX_PAGES:
                raise DocumentError("PDF exceeds the 1000-page limit")
            size = 0
            for page in reader.pages:
                value = page.extract_text() or ""
                size += len(value) + 2
                if size > MAX_DOCUMENT_CHARS:
                    raise DocumentError("PDF extracted text exceeds the size limit")
                pages.append(value)
            text = "\n\n".join(pages)
        except DocumentError:
            raise
        except ImportError as exc:
            raise DocumentError("PDF support requires the pypdf dependency") from exc
        except Exception as exc:
            raise DocumentError("PDF could not be parsed; upload a text-layer PDF or UTF-8 text") from exc
        if not text.strip():
            raise DocumentError("PDF has no extractable text; OCR is not implemented")
    else:
        raise DocumentError("supported document formats are .txt, .md and text-layer .pdf")
    return SourceDocument(
        company_id=company_id,
        title=title,
        available_at=available_at,
        source_uri=source_uri,
        text=text,
        pages=pages,
    )


_EN_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "are",
        "was",
        "were",
        "of",
        "in",
        "on",
        "to",
        "a",
        "an",
        "is",
        "it",
    }
)


def _tokens(text: str) -> list[str]:
    result = [word for word in re.findall(r"[a-z][a-z0-9_]*", text.lower()) if word not in _EN_STOPWORDS]
    for segment in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", text):
        if len(segment) == 1:
            result.append(segment)
        else:
            result.extend(segment[index : index + 2] for index in range(len(segment) - 1))
    return result


def _resource(resource: dict[str, Any]) -> tuple[SourceDocument, str]:
    payload = resource.get("payload")
    if not isinstance(payload, dict) or not isinstance(resource.get("id"), str):
        raise DocumentError("source resource is missing its id or JSON payload")
    digest = document_digest(payload)
    expected = resource.get("content_hash")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected) or digest != expected:
        raise DocumentError("source resource content hash does not match its payload")
    return SourceDocument.model_validate(payload), digest


def resolve_document_versions(
    documents: list[dict[str, Any]],
    company_id: str,
    as_of: date,
) -> dict[str, Any]:
    """Resolve explicit replacement edges without silently picking a source.

    Only same-company, available documents are candidates. Independent sources
    never replace one another by date. Ambiguous versions stay active and are
    emitted as blocking structural conflicts for human resolution.
    """
    if len(documents) > 200:
        raise DocumentError("research corpus exceeds the 200-document bound")
    parsed: dict[str, tuple[dict[str, Any], SourceDocument, str]] = {}
    for resource in documents:
        document, digest = _resource(resource)
        if resource["id"] in parsed:
            raise DocumentError("duplicate document resource identifiers")
        parsed[resource["id"]] = (resource, document, digest)
    eligible = {
        identifier: entry
        for identifier, entry in parsed.items()
        if entry[1].company_id == company_id and entry[1].available_at <= as_of
    }
    if sum(len(entry[1].text) for entry in eligible.values()) > 5_000_000:
        raise DocumentError("research corpus exceeds the 5-million-character bound")
    excluded = [
        identifier
        for identifier, entry in parsed.items()
        if entry[1].company_id == company_id and entry[1].available_at > as_of
    ]
    conflicts: list[dict[str, Any]] = []
    protected: set[str] = set()
    groups: dict[tuple[str, int], list[str]] = {}
    for identifier, (_, document, _) in eligible.items():
        if document.logical_document_id:
            groups.setdefault((document.logical_document_id, document.version), []).append(identifier)

    def conflict(code: str, message: str, identifiers: list[str], logical_id: str) -> None:
        protected.update(identifiers)
        conflicts.append(
            {
                "code": code,
                "severity": "blocking",
                "message": message,
                "document_ids": identifiers,
                "logical_document_id": logical_id,
                "versions": [eligible[i][1].version for i in identifiers if i in eligible],
                "content_hashes": [eligible[i][2] for i in identifiers if i in eligible],
                "requires_review": True,
            }
        )

    for (logical_id, _version), identifiers in groups.items():
        if len({eligible[i][2] for i in identifiers}) > 1:
            conflict(
                "ambiguous_same_version",
                "同一逻辑资料与版本存在不同内容，不能自动选择。",
                identifiers,
                logical_id,
            )

    valid_edges: list[tuple[str, str]] = []
    for identifier, (_, document, _) in eligible.items():
        for older_id in document.supersedes:
            older_entry = parsed.get(older_id)
            # Do not reveal another company's content/hash via an invalid edge.
            if older_entry is None or older_entry[1].company_id != company_id:
                conflict(
                    "invalid_supersedes_target",
                    "替代关系指向未知或其他公司的资料。",
                    [identifier],
                    document.logical_document_id,
                )
                continue
            older = older_entry[1]
            valid = (
                older_id != identifier
                and older_id in eligible
                and document.logical_document_id
                and document.logical_document_id == older.logical_document_id
                and document.version > older.version
                and document.available_at >= older.available_at
            )
            if not valid:
                conflict(
                    "invalid_supersedes_order",
                    "替代关系必须同一逻辑资料、较高版本且可见日期不早于旧资料。",
                    [identifier, older_id],
                    document.logical_document_id,
                )
                continue
            valid_edges.append((identifier, older_id))
    archived_ids = {
        older for newer, older in valid_edges if newer not in protected and older not in protected
    }
    active_groups: dict[str, list[str]] = {}
    for identifier, (_, document, _) in eligible.items():
        if identifier not in archived_ids and document.logical_document_id:
            active_groups.setdefault(document.logical_document_id, []).append(identifier)
    for logical_id, identifiers in active_groups.items():
        if len({eligible[i][1].version for i in identifiers}) > 1:
            conflict(
                "unresolved_multiple_versions",
                "同一逻辑资料存在多个有效版本，缺少完整明确的替代关系。",
                identifiers,
                logical_id,
            )
    return {
        "active_documents": [
            entry[0] for identifier, entry in eligible.items() if identifier not in archived_ids
        ],
        "archived_documents": [
            entry[0] for identifier, entry in eligible.items() if identifier in archived_ids
        ],
        "conflicts": conflicts,
        "excluded_future_ids": excluded,
    }


def _chunks(
    resource: dict[str, Any], document: SourceDocument, digest: str
) -> Iterator[dict[str, Any]]:
    for page_number, page in enumerate(document.pages or [document.text], start=1):
        paragraphs = re.finditer(r"\S[\s\S]*?(?=\r?\n[ \t]*\r?\n|\Z)", page)
        for paragraph_number, match in enumerate(paragraphs, start=1):
            paragraph = match.group(0)
            for offset in range(0, len(paragraph), CHUNK_CHARS - CHUNK_OVERLAP):
                raw_quote = paragraph[offset : offset + CHUNK_CHARS]
                quote = raw_quote.strip()
                if not quote:
                    continue
                start = match.start() + offset + (len(raw_quote) - len(raw_quote.lstrip()))
                end = start + len(quote)
                locator = (
                    f"page {page_number}, paragraph {paragraph_number}, chars {start}:{end}"
                    if document.pages
                    else f"paragraph {paragraph_number}, chars {start}:{end}"
                )
                chunk_hash = hashlib.sha256(f"{digest}:{page_number}:{start}:{end}".encode()).hexdigest()
                yield {
                    "doc_id": resource["id"],
                    "chunk_id": chunk_hash,
                    "quote": quote,
                    "locator": locator,
                    "available_at": document.available_at.isoformat(),
                    "sha256": digest,
                    "content_hash": digest,
                    "company_id": document.company_id,
                    "title": document.title,
                    "source_uri": document.source_uri,
                    "synthetic": document.synthetic,
                    "logical_document_id": document.logical_document_id,
                    "version": document.version,
                    "document_type": document.document_type,
                }
                if offset + CHUNK_CHARS >= len(paragraph):
                    break


def _bounded_corpus_chunks(active_documents: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    count = 0
    for resource in active_documents:
        document, digest = _resource(resource)
        for chunk in _chunks(resource, document, digest):
            count += 1
            if count > MAX_CANDIDATE_CHUNKS:
                raise RetrievalLimitError()
            yield chunk


def validate_retrieval_budget(
    documents: list[dict[str, Any]], company_id: str, as_of: date
) -> int:
    """Validate every source/version first, then count the complete active corpus.

    This preflight stores no candidate list. Callers keep the unchanged original
    snapshot and its version-conflict result; overflow is an explicit failure,
    never permission to omit later documents, conflicts or low-ranked chunks.
    """
    resolution = resolve_document_versions(documents, company_id, as_of)
    return sum(1 for _ in _bounded_corpus_chunks(resolution["active_documents"]))


def retrieve(
    documents: list[dict[str, Any]],
    company_id: str,
    as_of: date,
    query: str,
    limit: int = 5,
    document_types: list[str] | None = None,
    *,
    diversify_sources: bool = False,
) -> list[dict[str, Any]]:
    """Search eligible snapshots only, excluding future and other-company data.

    Team authorization is the storage caller's responsibility. Company and PIT
    filters are additionally enforced here and cannot be supplied by a model.
    """
    if not 1 <= limit <= 20:
        raise ValueError("retrieval limit must be between 1 and 20")
    if not query or len(query) > 2_000:
        raise ValueError("retrieval query must contain 1 to 2000 characters")
    allowed_types = {"annual_report", "quarter_report", "transcript", "research_note", "other"}
    if document_types is not None and (not document_types or not set(document_types) <= allowed_types):
        raise ValueError("document_types must contain known document types")
    candidates: list[dict[str, Any]] = []
    resolution = resolve_document_versions(documents, company_id, as_of)
    for chunk in _bounded_corpus_chunks(resolution["active_documents"]):
        if document_types is not None and chunk["document_type"] not in document_types:
            continue
        candidates.append(chunk)
    query_terms = set(_tokens(query))
    if not query_terms or not candidates:
        return []
    counts = [Counter(_tokens(chunk["quote"])) for chunk in candidates]
    lengths = [sum(count.values()) for count in counts]
    average_length = sum(lengths) / len(lengths) or 1
    frequencies = Counter(term for count in counts for term in count if term in query_terms)
    results: list[dict[str, Any]] = []
    for chunk, count, length in zip(candidates, counts, lengths, strict=True):
        score = 0.0
        for term in query_terms:
            frequency = count[term]
            if frequency:
                inverse = math.log(
                    1 + (len(candidates) - frequencies[term] + 0.5) / (frequencies[term] + 0.5)
                )
                denominator = frequency + 1.2 * (0.25 + 0.75 * length / average_length)
                score += inverse * frequency * 2.2 / denominator
        if score > 0:
            results.append({**chunk, "score": round(score, 8), "retrieval_method": "lexical_bm25"})
    ranked = sorted(results, key=lambda chunk: (-chunk["score"], chunk["doc_id"], chunk["chunk_id"]))
    if not diversify_sources:
        return ranked[:limit]
    # The experiment changes selection only. It never changes source text,
    # eligibility, BM25 scores, quotation validation or result-count bounds.
    # Explicit versions of a logical source do not count as independent sources.
    chosen, remainder, seen_sources = [], [], set()
    for chunk in ranked:
        source_key = chunk["logical_document_id"] or chunk["doc_id"]
        if source_key in seen_sources:
            remainder.append(chunk)
        else:
            chosen.append(chunk)
            seen_sources.add(source_key)
    return (chosen + remainder)[:limit]


def lexical_topic_support(evidence: list[dict[str, Any]], queries: dict[str, str]) -> dict[str, bool]:
    """Code-owned scheduling hints, never factual support or topic completion.

    Call only after the existing citation gate. No source text, identity or
    financial value is copied into planner inputs. One lexical token can match;
    this intentionally makes no semantic or causal adequacy claim.
    """
    tokens = {token for item in evidence for token in _tokens(item.get("quote", ""))}
    return {topic: bool(tokens.intersection(_tokens(query))) for topic, query in queries.items()}


def validate_evidence(
    evidence: list[dict[str, Any]],
    documents: list[dict[str, Any]],
    company_id: str,
    as_of: date,
) -> list[str]:
    """Return gate errors for modified quotes, metadata, or missing sources."""
    eligible: dict[tuple[str, str], dict[str, Any]] = {}
    resolution = resolve_document_versions(documents, company_id, as_of)
    for chunk in _bounded_corpus_chunks(resolution["active_documents"]):
        eligible[(chunk["doc_id"], chunk["chunk_id"])] = chunk
    errors: list[str] = []
    for index, citation in enumerate(evidence):
        source = eligible.get((citation.get("doc_id"), citation.get("chunk_id")))
        if source is None:
            errors.append(
                f"evidence[{index}]: source is missing, out of scope, or unavailable as of analysis date"
            )
            continue
        protected = (
            "quote",
            "locator",
            "available_at",
            "sha256",
            "content_hash",
            "company_id",
            "title",
            "source_uri",
            "synthetic",
            "logical_document_id",
            "version",
            "document_type",
        )
        for key in protected:
            if citation.get(key) != source[key]:
                errors.append(f"evidence[{index}]: {key} differs from its source snapshot")
    return errors
