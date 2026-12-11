import io
import os
import csv
import json
import hmac
import logging
from datetime import datetime
from typing import List, Dict, Any, Optional
from fastapi import FastAPI, UploadFile, File, HTTPException, Header, Body
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pypdf import PdfReader
import chromadb
from chromadb.config import Settings as ChromaSettings
from dotenv import load_dotenv
import urllib.request
import urllib.error

# Try optional python-docx
try:
    import docx
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

# Setup logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


# Suppress noisy external loggers
logging.getLogger("chromadb.telemetry.posthog").setLevel(logging.CRITICAL)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_DIR)

# Load environment variables (supports backend/.env or project root .env)
load_dotenv()
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
load_dotenv(os.path.join(BASE_DIR, ".env"))

app = FastAPI(title="RAG - Chatbot Backend", version="2.0.0")

# Runtime configuration
DEFAULT_ALLOWED_ORIGINS = "http://127.0.0.1:8000,http://localhost:8000,http://localhost:5173,http://127.0.0.1:5173"
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS).split(",")
    if origin.strip()
]
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
DEFAULT_MODEL = os.getenv("OLLAMA_CHAT_MODEL", "llama3.2:3b")
EMBEDDING_MODEL = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")

try:
    MAX_UPLOAD_SIZE_MB = int(os.getenv("MAX_UPLOAD_SIZE_MB", "25"))
    if MAX_UPLOAD_SIZE_MB < 1:
        raise ValueError
except ValueError:
    raise RuntimeError("MAX_UPLOAD_SIZE_MB must be a positive whole number.")

MAX_UPLOAD_SIZE_BYTES = MAX_UPLOAD_SIZE_MB * 1024 * 1024

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Text Splitter with sentence/paragraph awareness
def split_text(text: str, chunk_size: int = 900, chunk_overlap: int = 150) -> List[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]

    chunks = []
    start = 0
    text_len = len(text)

    while start < text_len:
        end = start + chunk_size
        if end >= text_len:
            chunks.append(text[start:].strip())
            break

        # Priority 1: paragraph split
        split_point = text.rfind('\n\n', start + chunk_size - 200, end)
        # Priority 2: line split
        if split_point == -1:
            split_point = text.rfind('\n', start + chunk_size - 150, end)
        # Priority 3: sentence split
        if split_point == -1:
            split_point = text.rfind('. ', start + chunk_size - 100, end)
            if split_point != -1:
                split_point += 1  # include the period
        # Priority 4: space split
        if split_point == -1:
            split_point = text.rfind(' ', start + chunk_size - 100, end)

        if split_point != -1 and split_point > start:
            chunks.append(text[start:split_point].strip())
            start = max(start + 1, split_point - chunk_overlap)
        else:
            chunks.append(text[start:end].strip())
            start = end - chunk_overlap

    return [c for c in chunks if c and len(c.strip()) > 10]


# Document Parsers with page number and section awareness
def extract_pdf_chunks(content: bytes, filename: str) -> List[Dict[str, Any]]:
    reader = PdfReader(io.BytesIO(content))
    chunks = []
    chunk_idx = 0
    for page_num, page in enumerate(reader.pages, start=1):
        try:
            page_text = page.extract_text() or ""
            if not page_text.strip():
                continue
            page_slices = split_text(page_text, chunk_size=850, chunk_overlap=150)
            for slice_text in page_slices:
                chunks.append({
                    "text": slice_text,
                    "page_number": page_num,
                    "section": f"Page {page_num}",
                    "chunk_index": chunk_idx,
                    "doc_name": filename,
                    "file_type": "pdf"
                })
                chunk_idx += 1
        except Exception as pe:
            logger.warning(f"Error parsing page {page_num} of {filename}: {pe}")
    return chunks

def extract_docx_chunks(content: bytes, filename: str) -> List[Dict[str, Any]]:
    if not HAS_DOCX:
        raise HTTPException(status_code=500, detail="python-docx library is not installed on the server.")
    
    doc = docx.Document(io.BytesIO(content))
    chunks = []
    current_section = "Overview"
    buffer = []
    buf_len = 0
    chunk_idx = 0

    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        style_name = para.style.name if para.style else ""
        if "Heading" in style_name or "Title" in style_name:
            if buffer and buf_len > 200:
                chunks.append({
                    "text": "\n".join(buffer),
                    "page_number": 1,
                    "section": current_section,
                    "chunk_index": chunk_idx,
                    "doc_name": filename,
                    "file_type": "docx"
                })
                chunk_idx += 1
                buffer = []
                buf_len = 0
            current_section = txt
            continue

        buffer.append(txt)
        buf_len += len(txt)
        if buf_len >= 850:
            chunks.append({
                "text": "\n".join(buffer),
                "page_number": 1,
                "section": current_section,
                "chunk_index": chunk_idx,
                "doc_name": filename,
                "file_type": "docx"
            })
            chunk_idx += 1
            buffer = buffer[-1:] if buffer else []
            buf_len = sum(len(b) for b in buffer)

    if buffer:
        chunks.append({
            "text": "\n".join(buffer),
            "page_number": 1,
            "section": current_section,
            "chunk_index": chunk_idx,
            "doc_name": filename,
            "file_type": "docx"
        })

    return chunks

def extract_csv_chunks(content: bytes, filename: str) -> List[Dict[str, Any]]:
    decoded = content.decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(decoded))
    rows = list(reader)
    if not rows:
        return []

    header = rows[0]
    data_rows = rows[1:]
    chunks = []
    chunk_idx = 0
    batch_size = 6

    for i in range(0, len(data_rows), batch_size):
        batch = data_rows[i:i + batch_size]
        text_lines = [f"Table Headers: {', '.join(header)}"]
        for row_num, r in enumerate(batch, start=i + 1):
            row_desc = " | ".join(f"{h}: {val}" for h, val in zip(header, r) if val.strip())
            text_lines.append(f"Row {row_num}: {row_desc}")

        chunk_text = "\n".join(text_lines)
        chunks.append({
            "text": chunk_text,
            "page_number": 1,
            "section": f"Rows {i+1}-{min(i+batch_size, len(data_rows))}",
            "chunk_index": chunk_idx,
            "doc_name": filename,
            "file_type": "csv"
        })
        chunk_idx += 1

    return chunks

def extract_text_chunks(content: bytes, filename: str, ext: str) -> List[Dict[str, Any]]:
    text = content.decode("utf-8", errors="replace")
    lines = text.split("\n")
    chunks = []
    current_section = "General"
    buffer = []
    buf_len = 0
    chunk_idx = 0

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            if buffer and buf_len > 250:
                chunks.append({
                    "text": "\n".join(buffer),
                    "page_number": 1,
                    "section": current_section,
                    "chunk_index": chunk_idx,
                    "doc_name": filename,
                    "file_type": ext
                })
                chunk_idx += 1
                buffer = []
                buf_len = 0
            current_section = stripped.lstrip("#").strip() or "Section"
            continue

        buffer.append(line)
        buf_len += len(line) + 1
        if buf_len >= 900:
            chunks.append({
                "text": "\n".join(buffer),
                "page_number": 1,
                "section": current_section,
                "chunk_index": chunk_idx,
                "doc_name": filename,
                "file_type": ext
            })
            chunk_idx += 1
            buffer = buffer[-2:] if len(buffer) >= 2 else []
            buf_len = sum(len(b) for b in buffer)

    if buffer and any(b.strip() for b in buffer):
        chunks.append({
            "text": "\n".join(buffer),
            "page_number": 1,
            "section": current_section,
            "chunk_index": chunk_idx,
            "doc_name": filename,
            "file_type": ext
        })

    return chunks


# Vector Store Implementation
class VectorStore:
    def __init__(self, persist_directory=None):
        if persist_directory is None:
            backend_db = os.path.join(BASE_DIR, "chroma_db")
            root_db = os.path.join(PROJECT_ROOT, "chroma_db")
            persist_directory = backend_db if os.path.exists(backend_db) else (root_db if os.path.exists(root_db) else backend_db)
        self.persist_directory = persist_directory
        self.client = None
        self.collection = None
        self.load()

    def load(self):
        try:
            self.client = chromadb.PersistentClient(
                path=self.persist_directory,
                settings=ChromaSettings(anonymized_telemetry=False)
            )
            self.collection = self.client.get_or_create_collection(
                name="rag_documents",
                metadata={"hnsw:space": "cosine"}
            )
            logger.info(f"Initialized ChromaDB persistent client at '{self.persist_directory}' with collection 'rag_documents'.")
        except Exception as e:
            logger.error(f"Error loading ChromaDB: {e}")
            raise e

    @property
    def documents(self) -> Dict[str, Dict[str, Any]]:
        try:
            results = self.collection.get(include=["metadatas"])
            docs = {}
            if results and results.get("metadatas"):
                for meta in results["metadatas"]:
                    if not meta:
                        continue
                    doc_name = meta.get("doc_name")
                    added_at = meta.get("added_at", "")
                    page_number = int(meta.get("page_number", 1))
                    file_type = meta.get("file_type", "")
                    if doc_name:
                        if doc_name not in docs:
                            docs[doc_name] = {
                                "chunks_count": 0,
                                "added_at": added_at,
                                "file_type": file_type,
                                "pages_count": 1
                            }
                        docs[doc_name]["chunks_count"] += 1
                        if page_number > docs[doc_name]["pages_count"]:
                            docs[doc_name]["pages_count"] = page_number
            return docs
        except Exception as e:
            logger.error(f"Error retrieving documents list from ChromaDB: {e}")
            return {}

    def get_document_chunks(self, doc_name: str) -> List[Dict[str, Any]]:
        try:
            results = self.collection.get(
                where={"doc_name": doc_name},
                include=["documents", "metadatas"]
            )
            chunks = []
            if results and results.get("documents"):
                docs = results["documents"]
                metas = results["metadatas"]
                for i in range(len(docs)):
                    meta = metas[i] if metas else {}
                    chunks.append({
                        "text": docs[i],
                        "page_number": meta.get("page_number", 1),
                        "section": meta.get("section", ""),
                        "chunk_index": meta.get("chunk_index", i)
                    })
            chunks.sort(key=lambda c: c["chunk_index"])
            return chunks
        except Exception as e:
            logger.error(f"Error retrieving chunks for {doc_name}: {e}")
            return []

    def add_document(self, doc_name: str, chunks: List[Dict[str, Any]], embeddings: List[List[float]]):
        self.delete_document(doc_name)
        added_at = datetime.now().isoformat()
        
        texts = [c["text"] for c in chunks]
        ids = [f"{doc_name}_chunk_{i}" for i in range(len(chunks))]
        metadatas = [
            {
                "doc_name": doc_name,
                "added_at": added_at,
                "page_number": int(c.get("page_number", 1)),
                "section": str(c.get("section", "")),
                "chunk_index": int(c.get("chunk_index", i)),
                "file_type": str(c.get("file_type", "txt"))
            }
            for i, c in enumerate(chunks)
        ]

        try:
            batch_size = 200
            for i in range(0, len(texts), batch_size):
                self.collection.add(
                    ids=ids[i:i + batch_size],
                    embeddings=embeddings[i:i + batch_size],
                    documents=texts[i:i + batch_size],
                    metadatas=metadatas[i:i + batch_size]
                )
            logger.info(f"Added document '{doc_name}' ({len(texts)} chunks) with rich metadata to ChromaDB.")
        except Exception as e:
            logger.error(f"Error adding document to ChromaDB: {e}")
            raise e

    def delete_document(self, doc_name: str) -> bool:
        try:
            existing = self.collection.get(where={"doc_name": doc_name}, limit=1)
            has_chunks = bool(existing and existing.get("ids") and len(existing["ids"]) > 0)
            if has_chunks or doc_name in self.documents:
                self.collection.delete(where={"doc_name": doc_name})
                logger.info(f"Deleted document '{doc_name}' from ChromaDB.")
                return True
            return False
        except Exception as e:
            logger.error(f"Error deleting document from ChromaDB: {e}")
            return False

    def clear(self):
        try:
            self.client.delete_collection("rag_documents")
            self.collection = self.client.get_or_create_collection(
                name="rag_documents",
                metadata={"hnsw:space": "cosine"}
            )
            logger.info("Cleared all collections from ChromaDB.")
        except Exception as e:
            logger.error(f"Error clearing ChromaDB: {e}")

    def search(
        self,
        query_emb: List[float],
        top_k: int = 5,
        doc_filter: Optional[List[str]] = None,
        min_score: float = 0.25
    ) -> List[Dict[str, Any]]:
        try:
            where_clause = None
            if doc_filter:
                if len(doc_filter) == 1:
                    where_clause = {"doc_name": doc_filter[0]}
                else:
                    where_clause = {"doc_name": {"$in": doc_filter}}

            query_kwargs = {
                "query_embeddings": [query_emb],
                "n_results": min(top_k * 2, 20)  # fetch more candidates to filter by score
            }
            if where_clause:
                query_kwargs["where"] = where_clause

            results = self.collection.query(**query_kwargs)

            formatted_results = []
            if results and results.get("documents"):
                documents = results["documents"][0]
                metadatas = results["metadatas"][0]
                distances = results["distances"][0] if "distances" in results else None

                for i in range(len(documents)):
                    meta = metadatas[i] if metadatas and metadatas[i] else {}
                    doc_name = meta.get("doc_name", "Unknown")
                    page_number = meta.get("page_number", 1)
                    section = meta.get("section", "")
                    text = documents[i]
                    distance = distances[i] if distances is not None else 0.0
                    score = 1.0 - distance

                    if score >= min_score:
                        formatted_results.append({
                            "doc_name": doc_name,
                            "page_number": page_number,
                            "section": section,
                            "text": text,
                            "score": round(score, 3)
                        })

                # Sort by score descending and keep top_k
                formatted_results.sort(key=lambda r: r["score"], reverse=True)
                return formatted_results[:top_k]

            return []
        except Exception as e:
            logger.error(f"Error querying ChromaDB: {e}")
            return []

vector_store = VectorStore()


# Ollama Helper Functions

def ollama_request(endpoint: str, payload: dict, timeout: int = 180) -> dict:
    """Send a JSON request to the local Ollama server."""
    url = f"{OLLAMA_BASE_URL.rstrip('/')}{endpoint}"
    data = json.dumps(payload).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST"
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Cannot connect to Ollama at {OLLAMA_BASE_URL}. "
            "Make sure Ollama is running."
        ) from exc


def generate_embeddings(
    texts: List[str],
    is_query: bool = False
) -> List[List[float]]:
    """Generate document or query embeddings using Ollama."""
    if not texts:
        return []

    try:
        result = ollama_request(
            "/api/embed",
            {
                "model": EMBEDDING_MODEL,
                "input": texts
            },
            timeout=300
        )

        embeddings = result.get("embeddings", [])

        if len(embeddings) != len(texts):
            raise RuntimeError(
                "Ollama returned an unexpected number of embeddings."
            )

        return embeddings

    except Exception as exc:
        logger.error(f"Ollama embedding error: {exc}")
        raise HTTPException(
            status_code=502,
            detail=f"Ollama embedding error: {str(exc)}"
        )


def build_system_prompt(persona: str, context_str: str) -> str:
    persona_instructions = {
        "concise": "Provide clear, concise, and direct answers in bullet points. Highlight the key facts directly without conversational filler.",
        "deep": "Provide an in-depth, rigorous analysis. Cross-reference points, explore nuances, and provide detailed explanations supported by the text.",
        "executive": "Format your response as an executive briefing: High-Level Takeaway, Key Strategic Points, and Action Items.",
        "technical": "Provide precise technical details, specifications, formulas, or code snippets where applicable.",
        "standard": "Answer truthfully and comprehensively using clear, structured Markdown with headings and bullet points."
    }

    style_guide = persona_instructions.get(
        persona.lower(),
        persona_instructions["standard"]
    )

    return (
        f"You are RAG - Chatbot, an intelligent and grounded RAG AI Assistant.\\n"
        f"Style Directive: {style_guide}\\n\\n"
        "CORE RULES:\\n"
        "1. Base your answer ONLY on the provided Context below.\\n"
        "2. If the answer cannot be found in the Context or no documents are present, state clearly and politely that you don't have enough information from the uploaded documents.\\n"
        "3. DO NOT fabricate facts or assumptions not directly supported by the text.\\n"
        "4. Whenever citing facts, include citations in the format [Source N] (e.g. [Source 1], [Source 2]).\\n"
        "5. Keep the formatting clean and readable using GitHub-flavored markdown.\\n\\n"
        f"--- CONTEXT FROM DOCUMENTS ---\\n{context_str}\\n--- END CONTEXT ---"
    )


# Document Store for Full Clean Document Preview
DOC_STORE_DIR = os.path.join(BASE_DIR, "document_store")
if not os.path.exists(DOC_STORE_DIR) and os.path.exists(os.path.join(PROJECT_ROOT, "document_store")):
    DOC_STORE_DIR = os.path.join(PROJECT_ROOT, "document_store")

DOC_FILES_DIR = os.path.join(DOC_STORE_DIR, "files")
DOC_PARSED_DIR = os.path.join(DOC_STORE_DIR, "parsed")
os.makedirs(DOC_FILES_DIR, exist_ok=True)
os.makedirs(DOC_PARSED_DIR, exist_ok=True)

import re

def save_parsed_document(doc_name: str, file_type: str, pages_data: List[Dict[str, Any]]) -> Dict[str, Any]:
    full_text = "\n\n".join(p.get("text", "") for p in pages_data)
    data = {
        "doc_name": doc_name,
        "file_type": file_type,
        "total_pages": len(pages_data),
        "pages": pages_data,
        "full_text": full_text
    }
    json_path = os.path.join(DOC_PARSED_DIR, f"{doc_name}.json")
    try:
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Error saving parsed doc {doc_name}: {e}")
    return data

def get_parsed_document(doc_name: str) -> Optional[Dict[str, Any]]:
    json_path = os.path.join(DOC_PARSED_DIR, f"{doc_name}.json")
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Error reading parsed doc {doc_name}: {e}")

    # Fallback: check if raw file exists
    raw_path = os.path.join(DOC_FILES_DIR, doc_name)
    if os.path.exists(raw_path):
        try:
            with open(raw_path, "rb") as f:
                content = f.read()
            lower = doc_name.lower()
            if lower.endswith(".pdf"):
                pages = []
                reader = PdfReader(io.BytesIO(content))
                for page_idx, page in enumerate(reader.pages, start=1):
                    p_raw = page.extract_text() or ""
                    paras = [p.strip() for p in re.split(r'\n\s*\n', p_raw) if p.strip()]
                    clean_paras = [" ".join(l.strip() for l in p.split('\n') if l.strip()) for p in paras if p]
                    pages.append({"page_number": page_idx, "paragraphs": clean_paras, "text": "\n\n".join(clean_paras)})
                return save_parsed_document(doc_name, "pdf", pages)
        except Exception as e:
            logger.error(f"Error parsing raw file {doc_name}: {e}")

    # Fallback: reconstruct from ChromaDB chunks
    chunks = vector_store.get_document_chunks(doc_name)
    if not chunks:
        return None

    # Group by page number or stitch
    pages_map = {}
    for c in chunks:
        pnum = c.get("page_number", 1)
        pages_map.setdefault(pnum, []).append(c)

    pages_data = []
    if len(pages_map) == 1 and 1 in pages_map:
        full_text = chunks[0]["text"]
        for i in range(1, len(chunks)):
            nxt = chunks[i]["text"]
            merged = False
            for k in range(min(len(full_text), len(nxt), 400), 15, -1):
                if full_text.endswith(nxt[:k]):
                    full_text += nxt[k:]
                    merged = True
                    break
            if not merged:
                full_text += "\n\n" + nxt

        page_splits = re.split(r'(Page\s+\d+\s+of\s+\d+)', full_text, flags=re.IGNORECASE)
        current_page_num = 1
        page_contents = {1: []}
        i = 0
        while i < len(page_splits):
            part = page_splits[i].strip()
            match = re.match(r'Page\s+(\d+)\s+of\s+(\d+)', part, flags=re.IGNORECASE)
            if match:
                current_page_num = int(match.group(1))
                page_contents.setdefault(current_page_num, []).append(part)
            else:
                if part:
                    page_contents.setdefault(current_page_num, []).append(part)
            i += 1

        for pnum in sorted(page_contents.keys()):
            p_text = "\n\n".join(page_contents[pnum])
            raw_paras = [p.strip() for p in re.split(r'\n\s*\n', p_text) if p.strip()]
            clean_paras = [" ".join(l.strip() for l in p.split('\n') if l.strip()) for p in raw_paras if p]
            pages_data.append({
                "page_number": pnum,
                "paragraphs": clean_paras,
                "text": "\n\n".join(clean_paras)
            })
    else:
        for pnum in sorted(pages_map.keys()):
            p_text = "\n\n".join(c["text"] for c in pages_map[pnum])
            raw_paras = [p.strip() for p in re.split(r'\n\s*\n', p_text) if p.strip()]
            clean_paras = [" ".join(l.strip() for l in p.split('\n') if l.strip()) for p in raw_paras if p]
            pages_data.append({
                "page_number": pnum,
                "paragraphs": clean_paras,
                "text": "\n\n".join(clean_paras)
            })

    return save_parsed_document(doc_name, "doc", pages_data)


# API Endpoints

@app.get("/api/health")
def health_check():
    """Health check endpoint for Docker container probes and load balancers."""
    return {"status": "ok", "timestamp": datetime.now().isoformat()}

@app.get("/api/check-key")
def check_key():
    """Checks whether Ollama is running and returns available local models."""
    try:
        url = f"{OLLAMA_BASE_URL.rstrip('/')}/api/tags"
        request = urllib.request.Request(url)

        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode("utf-8"))

        models = data.get("models", [])

        return {
            "configured": True,
            "default_model": DEFAULT_MODEL,
            "available_models": [
                {"id": model["name"], "name": model["name"]}
                for model in models
            ]
        }

    except Exception as exc:
        logger.error(f"Ollama connection error: {exc}")
        return {
            "configured": False,
            "default_model": DEFAULT_MODEL,
            "available_models": []
        }

@app.get("/api/documents")
def list_documents():
    """Returns lists of currently uploaded files with rich metadata."""
    return [
        {
            "name": name,
            "chunks_count": info["chunks_count"],
            "added_at": info["added_at"],
            "file_type": info.get("file_type", "txt"),
            "pages_count": info.get("pages_count", 1)
        }
        for name, info in vector_store.documents.items()
    ]

@app.get("/api/documents/{doc_name:path}/preview")
def preview_document(doc_name: str):
    """Returns real structured pages, paragraphs, and content of a document."""
    doc_data = get_parsed_document(doc_name)
    if not doc_data:
        raise HTTPException(status_code=404, detail="Document not found or has no content")
    return doc_data

@app.delete("/api/documents/{doc_name:path}")
def delete_document(doc_name: str):
    """Deletes a document from the index and cache."""
    deleted_chroma = vector_store.delete_document(doc_name)

    # Also clean up parsed and raw cache files if present
    raw_path = os.path.join(DOC_FILES_DIR, doc_name)
    json_path = os.path.join(DOC_PARSED_DIR, f"{doc_name}.json")
    deleted_file = False
    for p in [raw_path, json_path]:
        if os.path.exists(p):
            try:
                os.remove(p)
                deleted_file = True
            except Exception as e:
                logger.warning(f"Failed to remove cached file {p}: {e}")

    if not deleted_chroma and not deleted_file:
        raise HTTPException(status_code=404, detail="Document not found")
    return {"message": f"Successfully deleted document '{doc_name}'"}

@app.delete("/api/clear")
def clear_store():
    """Clears all indexed documents and local caches."""
    vector_store.clear()
    for folder in [DOC_FILES_DIR, DOC_PARSED_DIR]:
        if os.path.exists(folder):
            for fname in os.listdir(folder):
                fpath = os.path.join(folder, fname)
                try:
                    if os.path.isfile(fpath):
                        os.remove(fpath)
                except Exception:
                    pass
    return {"message": "All documents and embeddings cleared successfully."}

@app.post("/api/upload")
async def upload_files(files: List[UploadFile] = File(...)):
    """Upload, process, embed and index documents using Ollama."""
    processed_files = []

    for file in files:
        filename = file.filename or "unnamed-file"
        lower_name = filename.lower()

        logger.info(f"Processing uploaded file: {filename}")

        content = await file.read(MAX_UPLOAD_SIZE_BYTES + 1)

        if len(content) > MAX_UPLOAD_SIZE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"File {filename} is too large. Maximum size is {MAX_UPLOAD_SIZE_MB} MB."
            )

        chunks: List[Dict[str, Any]] = []

        try:
            if lower_name.endswith(".pdf"):
                chunks = extract_pdf_chunks(content, filename)
            elif lower_name.endswith((".docx", ".doc")):
                chunks = extract_docx_chunks(content, filename)
            elif lower_name.endswith(".csv"):
                chunks = extract_csv_chunks(content, filename)
            elif lower_name.endswith((".txt", ".md", ".json", ".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css", ".yaml", ".yml")):
                ext = lower_name.split(".")[-1]
                chunks = extract_text_chunks(content, filename, ext)
            else:
                chunks = extract_text_chunks(content, filename, "txt")

        except Exception as exc:
            logger.exception(f"Error parsing file {filename}")
            raise HTTPException(
                status_code=500,
                detail=f"Error parsing {filename}: {str(exc)}"
            )

        if not chunks:
            raise HTTPException(
                status_code=400,
                detail=f"File {filename} is empty or no readable text was extracted."
            )

        texts = [chunk["text"] for chunk in chunks]
        embeddings = generate_embeddings(texts)

        vector_store.add_document(filename, chunks, embeddings)

        pages = max(
            [chunk.get("page_number", 1) for chunk in chunks],
            default=1
        )

        processed_files.append({
            "filename": filename,
            "chunks": len(chunks),
            "pages": pages,
            "type": chunks[0].get("file_type", "txt")
        })

    return {
        "message": f"Successfully processed {len(processed_files)} file(s).",
        "files": processed_files
    }

def generate_followups(message: str, answer: str, model: str) -> List[str]:
    """Generate follow-up questions using Ollama."""
    try:
        prompt = (
            f"User question: {message}\n"
            f"Assistant answer: {answer[:500]}\n\n"
            "Give exactly 3 short relevant follow-up questions. "
            "Return only a JSON array of strings."
        )

        result = ollama_request(
            "/api/chat",
            {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False
            }
        )

        content = result.get("message", {}).get("content", "").strip()
        content = content.replace("```json", "").replace("```", "").strip()
        questions = json.loads(content)

        if isinstance(questions, list):
            return [str(q) for q in questions[:3]]

    except Exception as exc:
        logger.warning(f"Follow-up generation failed: {exc}")

    return []


@app.post("/api/chat")
def chat(
    message: str = Body(..., embed=True),
    history: List[Dict[str, str]] = Body(default=[], embed=True),
    persona: str = Body(default="standard", embed=True),
    doc_filter: Optional[List[str]] = Body(default=None, embed=True),
    model_name: Optional[str] = Body(default=None, embed=True)
):
    """Generate a grounded answer using Ollama."""
    active_model = model_name or DEFAULT_MODEL

    query_emb = generate_embeddings([message], is_query=True)[0]
    top_matches = vector_store.search(
        query_emb,
        top_k=5,
        doc_filter=doc_filter
    )

    context_parts = []

    for i, match in enumerate(top_matches):
        page_info = (
            f" (Page {match['page_number']})"
            if match.get("page_number", 1) > 1 else ""
        )
        section_info = (
            f" [{match['section']}]"
            if match.get("section")
            and match["section"] != f"Page {match.get('page_number', 1)}"
            else ""
        )

        context_parts.append(
            f"[Source {i+1}]: {match['doc_name']}{page_info}{section_info} "
            f"(Match: {int(match['score']*100)}%)\n"
            f"Content: {match['text']}"
        )

    context_str = (
        "\n\n".join(context_parts)
        if context_parts
        else "No relevant context found in documents."
    )

    system_instruction = build_system_prompt(persona, context_str)

    messages = [{"role": "system", "content": system_instruction}]

    for item in history:
        role = item.get("role", "user")
        role = "user" if role in ["user", "human"] else "assistant"

        messages.append({
            "role": role,
            "content": item.get("content", "")
        })

    messages.append({"role": "user", "content": message})

    try:
        result = ollama_request(
            "/api/chat",
            {
                "model": active_model,
                "messages": messages,
                "stream": False
            }
        )

        reply = result.get("message", {}).get("content", "")

        if not reply:
            raise RuntimeError("Ollama returned an empty response.")

        follow_ups = generate_followups(message, reply, active_model)

        return {
            "reply": reply,
            "sources": top_matches,
            "follow_ups": follow_ups
        }

    except Exception as exc:
        logger.exception("Error in Ollama chat generation")
        raise HTTPException(
            status_code=502,
            detail=f"Ollama chat failed: {str(exc)}"
        )


@app.post("/api/chat/stream")
def chat_stream(
    message: str = Body(..., embed=True),
    history: List[Dict[str, str]] = Body(default=[], embed=True),
    persona: str = Body(default="standard", embed=True),
    doc_filter: Optional[List[str]] = Body(default=None, embed=True),
    model_name: Optional[str] = Body(default=None, embed=True)
):
    """Stream grounded answers from Ollama using SSE."""
    active_model = model_name or DEFAULT_MODEL

    def event_generator():
        try:
            yield (
                f"event: status\ndata: "
                f"{json.dumps({'step': 'retrieving', 'message': 'Searching knowledge base...'})}\n\n"
            )

            query_emb = generate_embeddings([message], is_query=True)[0]
            top_matches = vector_store.search(
                query_emb,
                top_k=5,
                doc_filter=doc_filter
            )

            yield (
                f"event: sources\ndata: "
                f"{json.dumps({'sources': top_matches})}\n\n"
            )

            yield (
                f"event: status\ndata: "
                f"{json.dumps({'step': 'analyzing', 'message': 'Analyzing document context...'})}\n\n"
            )

            context_parts = []

            for i, match in enumerate(top_matches):
                page_info = (
                    f" (Page {match['page_number']})"
                    if match.get("page_number", 1) > 1 else ""
                )
                section_info = (
                    f" [{match['section']}]"
                    if match.get("section")
                    and match["section"] != f"Page {match.get('page_number', 1)}"
                    else ""
                )

                context_parts.append(
                    f"[Source {i+1}]: {match['doc_name']}{page_info}{section_info} "
                    f"(Match: {int(match['score']*100)}%)\n"
                    f"Content: {match['text']}"
                )

            context_str = (
                "\n\n".join(context_parts)
                if context_parts
                else "No relevant context found in documents."
            )

            system_instruction = build_system_prompt(persona, context_str)

            messages = [
                {"role": "system", "content": system_instruction}
            ]

            for item in history:
                role = item.get("role", "user")
                role = "user" if role in ["user", "human"] else "assistant"

                messages.append({
                    "role": role,
                    "content": item.get("content", "")
                })

            messages.append({"role": "user", "content": message})

            yield (
                f"event: status\ndata: "
                f"{json.dumps({'step': 'generating', 'message': 'Generating answer with Ollama...'})}\n\n"
            )

            request = urllib.request.Request(
                f"{OLLAMA_BASE_URL.rstrip('/')}/api/chat",
                data=json.dumps({
                    "model": active_model,
                    "messages": messages,
                    "stream": True
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST"
            )

            full_reply_text = ""

            with urllib.request.urlopen(request, timeout=300) as response:
                for line in response:
                    if not line.strip():
                        continue

                    data = json.loads(line.decode("utf-8"))
                    chunk_text = data.get("message", {}).get("content", "")

                    if chunk_text:
                        full_reply_text += chunk_text

                        yield (
                            f"event: delta\ndata: "
                            f"{json.dumps({'delta': chunk_text})}\n\n"
                        )

                    if data.get("done"):
                        break

            follow_ups = generate_followups(
                message,
                full_reply_text,
                active_model
            )

            if follow_ups:
                yield (
                    f"event: suggestions\ndata: "
                    f"{json.dumps({'suggestions': follow_ups})}\n\n"
                )

            yield (
                f"event: done\ndata: "
                f"{json.dumps({'reply': full_reply_text, 'sources': top_matches})}\n\n"
            )

        except Exception as exc:
            logger.exception("Error in Ollama streaming")

            yield (
                f"event: error\ndata: "
                f"{json.dumps({'error': f'Ollama request failed: {str(exc)}', 'status_code': 502})}\n\n"
            )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )
# Mount static files (look in backend/static, then project root static/)
static_dir = os.path.join(BASE_DIR, "static")
if not os.path.exists(static_dir):
    static_dir = os.path.join(PROJECT_ROOT, "static")
if not os.path.exists(static_dir):
    os.makedirs(static_dir)

app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    host = os.getenv("HOST", "0.0.0.0" if os.getenv("PORT") else "127.0.0.1")
    uvicorn.run("main:app", host=host, port=port, reload=False)
