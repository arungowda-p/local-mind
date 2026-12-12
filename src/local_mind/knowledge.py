from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import urlparse

import chromadb
from sentence_transformers import SentenceTransformer

from local_mind.config import settings

log = logging.getLogger(__name__)


def _chunk_text(text: str, size: int, overlap: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    chunks: list[str] = []
    start = 0
    while start < len(words):
        end = start + size
        chunks.append(" ".join(words[start:end]))
        start += size - overlap
    return chunks


@dataclass
class KnowledgeStore:
    _embed_model: SentenceTransformer | None = field(default=None, repr=False)
    _chroma: chromadb.ClientAPI | None = field(default=None, repr=False)
    _collection: Any = field(default=None, repr=False)
    _collection_name: str = "knowledge"

    def _ensure_embed(self) -> SentenceTransformer:
        if self._embed_model is None:
            log.info("Loading embedding model: %s", settings.embed_model_name)
            self._embed_model = SentenceTransformer(
                settings.embed_model_name,
                device="cpu",
            )
        return self._embed_model

    def _ensure_chroma(self) -> Any:
        if self._collection is not None:
            return self._collection
        settings.chroma_dir.mkdir(parents=True, exist_ok=True)
        self._chroma = chromadb.PersistentClient(path=str(settings.chroma_dir))
        self._collection = self._chroma.get_or_create_collection(
            name=self._collection_name,
            metadata={"hnsw:space": "cosine"},
        )
        return self._collection

    def _embed(self, texts: list[str]) -> list[list[float]]:
        model = self._ensure_embed()
        vecs = model.encode(texts, show_progress_bar=False, normalize_embeddings=True)
        return vecs.tolist()

    # ── Ingestion ────────────────────────────────────────────────────────────
    def _store(self, key: str, chunks: list[str], base_meta: dict[str, Any]) -> int:
        """Replace all chunks for `key` (url/source) with the new ones."""
        col = self._ensure_chroma()
        field_name = "url" if "url" in base_meta else "source"
        try:
            col.delete(where={field_name: key})  # drop stale chunks from older versions
        except Exception as e:
            log.debug("delete-before-upsert failed for %s: %s", key, e)
        embeddings = self._embed(chunks)
        ids = [hashlib.sha256(f"{key}::{i}".encode()).hexdigest()[:16] for i in range(len(chunks))]
        metas = []
        for i in range(len(chunks)):
            m = {k: v for k, v in base_meta.items() if v not in (None, "")}
            m["chunk_idx"] = i
            metas.append(m)
        # Chroma limits batch sizes; upsert in slices.
        step = 2000
        for i in range(0, len(chunks), step):
            col.upsert(
                ids=ids[i : i + step],
                embeddings=embeddings[i : i + step],
                documents=chunks[i : i + step],
                metadatas=metas[i : i + step],
            )
        return len(chunks)

    def learn_page(self, page: Any) -> dict[str, Any]:
        """Ingest a scraper.Page (already fetched + extracted)."""
        text = page.text or ""
        if len(text.strip()) < 50:
            return {"url": page.url, "status": "skipped", "reason": "too little text extracted"}
        chunks = _chunk_text(text, settings.chunk_size, settings.chunk_overlap)
        if not chunks:
            return {"url": page.url, "status": "skipped", "reason": "no chunks"}
        title = (page.title or "").strip()
        if title:
            chunks = [f"[{title}]\n{c}" for c in chunks]
        n = self._store(
            page.url,
            chunks,
            {
                "url": page.url,
                "title": title[:300],
                "domain": urlparse(page.final_url or page.url).netloc,
                "content_type": page.content_type,
                "date": page.date,
                "fetched_at": int(page.fetched_at),
            },
        )
        log.info("Stored %d chunks from %s", n, page.url)
        return {"url": page.url, "title": title, "status": "learned", "chunks": n,
                "words": page.word_count, "rendered": page.rendered, "cached": page.from_cache}

    def learn_url(self, url: str, js: str = "auto", use_cache: bool = True) -> dict[str, Any]:
        from local_mind.scraper import ScrapeError, default_fetcher, scrape

        log.info("Fetching %s", url)
        try:
            # Explicit user request: allow LAN/intranet hosts.
            page = scrape(url, default_fetcher(), js=js, use_cache=use_cache, allow_private=True)
        except ScrapeError as e:
            return {"url": url, "status": "skipped", "reason": str(e)}
        return self.learn_page(page)

    def learn_site(self, url: str, **opts: Any) -> Iterator[dict[str, Any]]:
        """Crawl a site and ingest every page. Yields progress events."""
        from local_mind.scraper import CrawlOptions, default_fetcher, iter_crawl

        co = CrawlOptions(**{k: v for k, v in opts.items() if v is not None})
        total_chunks = 0
        for evt in iter_crawl(url, default_fetcher(), co):
            if evt["type"] == "page":
                page = evt["page"]
                try:
                    res = self.learn_page(page)
                except Exception as e:
                    res = {"url": page.url, "status": "error", "reason": str(e)[:200]}
                total_chunks += int(res.get("chunks", 0) or 0)
                yield {"type": "page", "depth": evt["depth"], **res}
            elif evt["type"] == "done":
                yield {**evt, "chunks": total_chunks}
            else:
                yield evt

    def learn_text(self, text: str, source: str = "paste", title: str = "") -> dict[str, Any]:
        chunks = _chunk_text(text, settings.chunk_size, settings.chunk_overlap)
        if not chunks:
            return {"source": source, "status": "empty"}
        n = self._store(source, chunks, {"source": source, "title": title[:300]})
        return {"source": source, "status": "learned", "chunks": n}

    def forget(self, key: str) -> dict[str, Any]:
        """Remove everything learned from a URL or source label."""
        col = self._ensure_chroma()
        before = col.count()
        for field_name in ("url", "source"):
            try:
                col.delete(where={field_name: key})
            except Exception:
                pass
        return {"key": key, "removed": before - col.count()}

    def sources(self, limit: int = 500) -> list[dict[str, Any]]:
        """List distinct learned sources with chunk counts."""
        col = self._ensure_chroma()
        got = col.get(include=["metadatas"], limit=200_000)
        agg: dict[str, dict[str, Any]] = {}
        for m in got.get("metadatas") or []:
            key = (m or {}).get("url") or (m or {}).get("source") or "?"
            e = agg.setdefault(key, {"key": key, "title": m.get("title", ""), "chunks": 0,
                                     "fetched_at": m.get("fetched_at")})
            e["chunks"] += 1
        return sorted(agg.values(), key=lambda e: -(e.get("fetched_at") or 0))[:limit]

    def query(self, text: str, top_k: int | None = None) -> list[dict[str, Any]]:
        col = self._ensure_chroma()
        if col.count() == 0:
            return []
        k = min(top_k or settings.rag_top_k, col.count())
        emb = self._embed([text])
        results = col.query(query_embeddings=emb, n_results=k, include=["documents", "metadatas", "distances"])
        out: list[dict[str, Any]] = []
        docs = results.get("documents") or [[]]
        metas = results.get("metadatas") or [[]]
        dists = results.get("distances") or [[]]
        for doc, meta, dist in zip(docs[0], metas[0], dists[0]):
            out.append({"text": doc, "meta": meta, "distance": dist})
        return out

    def stats(self) -> dict[str, Any]:
        col = self._ensure_chroma()
        return {"collection": self._collection_name, "documents": col.count()}

    def clear(self) -> dict[str, str]:
        if self._chroma is not None:
            self._chroma.delete_collection(self._collection_name)
            self._collection = None
            self._collection = self._ensure_chroma()
        return {"status": "cleared"}


knowledge = KnowledgeStore()
