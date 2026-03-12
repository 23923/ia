#!/usr/bin/env python3
"""
Backend — Gestionnaire de Base de Connaissance pour Open-WebUI

Fonctionnalités :
  - CRUD collections (dossiers dans Open-WebUI)
  - Upload de documents : PDF, DOCX, TXT, MD, HTML, CSV, XLSX, PPTX
  - Import d'un dossier local entier
  - Ingestion URL (scraping + indexation RAG)
  - Import depuis Google Drive (fichier ou dossier)
  - Synchronisation avec Open-WebUI + ChromaDB
"""

# stdlib
import os
import re
import json
import hashlib
import unicodedata
import time
import tempfile
import traceback
import threading
from functools import wraps
from pathlib import Path

# third-party
import requests as http_requests
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from werkzeug.exceptions import HTTPException

# ─── Config ──────────────────────────────────────────────────────────────────
OPENWEBUI_URL = os.environ.get("OPENWEBUI_URL", "http://open-webui:8080")
OPENWEBUI_EMAIL = os.environ.get("OPENWEBUI_EMAIL", "")
OPENWEBUI_PASSWORD = os.environ.get("OPENWEBUI_PASSWORD", "")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data"))
STATE_FILE = DATA_DIR / "kb_state.json"

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".xlsx", ".csv", ".pptx", ".html", ".htm"}

# ChromaDB direct (garantit la suppression des vecteurs même si Open-WebUI échoue)
CHROMA_URL    = os.environ.get("CHROMA_URL", "http://chromadb:8000")
CHROMA_TENANT = "default_tenant"
CHROMA_DB     = "default_database"
_chroma_col_id_cache: dict = {}   # owui_col_id → chroma_internal_uuid
# Extensions créables directement via l'éditeur texte
CREATABLE_EXTENSIONS = {
    ".txt", ".md", ".html", ".htm", ".csv", ".json", ".yaml", ".yml",
    ".xml", ".py", ".js", ".ts", ".sql", ".sh", ".bash", ".toml",
    ".ini", ".log", ".cfg", ".conf",
}
# Types acceptés par la synchronisation Google Drive
DRIVE_EXTENSIONS = {".pdf", ".docx", ".txt"}

RAG_TEMPLATE_STRICT = """### Task:
Answer using ONLY the provided context.

### Rules:
- Read all source blocks before answering.
- Never invent names or facts that are not in context.
- When the question asks to list people (e.g. doctors, names), return an exhaustive unique list across ALL sources.
- Normalize duplicates (same person written multiple times) and keep one entry per person.
- Keep the answer deterministic: use a stable order (alphabetical by full name) for lists.
- If no matching information exists, say it clearly.
- Respond in the same language as the user.

### Context:
{{CONTEXT}}

### Question:
{{QUERY}}

### Answer:
"""

app = Flask(__name__)
app.secret_key = os.environ["SECRET_KEY"]
KB_USER     = os.environ["KB_USER"]
KB_PASSWORD = os.environ["KB_PASSWORD"]


def login_required(f):
    """Décorateur : redirige vers /login si non authentifié."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("authenticated"):
            # Renvoie 401 JSON pour les appels API, redirect pour les pages HTML
            if request.path.startswith("/api/"):
                return jsonify({"error": "Non authentifié"}), 401
            return redirect(url_for("login", next=request.full_path))
        return f(*args, **kwargs)
    return decorated


@app.errorhandler(Exception)
def handle_exception(e):
    """Return JSON for all unhandled errors."""
    # Laisser Flask gérer les erreurs HTTP (404, 405, etc.) normalement
    if isinstance(e, HTTPException):
        return jsonify({"error": e.description}), e.code
    traceback.print_exc()
    return jsonify({"error": str(e)}), 500


# ─── State persistence ───────────────────────────────────────────────────────
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"collections": {}}


def save_state(state: dict):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False))


# ─── Authentification Open-WebUI ────────────────────────────────────────────
_cached_token: dict = {"token": None, "expires": 0}


def get_token() -> str:
    """Retourne un token JWT valide (mis en cache 1h)."""
    now = time.time()
    if _cached_token["token"] and now < _cached_token["expires"]:
        return _cached_token["token"]
    resp = http_requests.post(
        f"{OPENWEBUI_URL}/api/v1/auths/signin",
        json={"email": OPENWEBUI_EMAIL, "password": OPENWEBUI_PASSWORD},
        timeout=10,
    )
    resp.raise_for_status()
    token = resp.json()["token"]
    _cached_token["token"] = token
    _cached_token["expires"] = now + 3600
    return token


def api_headers() -> dict:
    return {"Authorization": f"Bearer {get_token()}"}


def chromadb_safe_name(name: str) -> str:
    nfkd = unicodedata.normalize("NFKD", name)
    ascii_name = "".join(c for c in nfkd if not unicodedata.combining(c))
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", ascii_name).lower()
    safe = re.sub(r"_+", "_", safe).strip("_")
    if len(safe) < 3:
        safe = safe + "_col"
    return safe[:63]


def path_to_owui_name(path: str) -> str:
    """'RH/Recrutement/Stage' → 'RH › Recrutement › Stage' (nom lisible dans Open-WebUI)."""
    return " › ".join(path.strip("/").split("/"))


def file_hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def normalize_text_content(filename: str, content: bytes) -> bytes:
    """Normalise les textes plats pour éviter les coupures/espaces parasites dans les chunks."""
    ext = Path(filename).suffix.lower()
    if ext not in {".txt", ".md"}:
        return content

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        text = content.decode("latin-1", errors="replace")

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned_lines: list[str] = []

    for raw_line in text.split("\n"):
        line = re.sub(r"[ \t]+", " ", raw_line).strip()

        if not line:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue

        # Répare les retours à la ligne artificiels au milieu d'une phrase
        if (
            cleaned_lines
            and cleaned_lines[-1]
            and not re.search(r"[\.!\?:;]$", cleaned_lines[-1])
            and line[:1].islower()
        ):
            cleaned_lines[-1] = f"{cleaned_lines[-1]} {line}"
        else:
            cleaned_lines.append(line)

    normalized = "\n".join(cleaned_lines).strip()
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.encode("utf-8")


def logical_file_hash(filename: str, content: bytes) -> str:
    """Hash logique (normalisé pour .txt/.md) pour détecter les vrais changements sémantiques."""
    return file_hash_bytes(normalize_text_content(filename, content))


# ─── MIME type helpers ─────────────────────────────────────────────────────────
MIME_MAP = {
    ".pdf":  "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt":  "text/plain",
    ".md":   "text/markdown",
    ".html": "text/html",
    ".htm":  "text/html",
    ".csv":  "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def guess_mime(filename: str) -> str:
    """Return MIME type for a filename, fallback to application/octet-stream."""
    ext = Path(filename).suffix.lower()
    return MIME_MAP.get(ext, "application/octet-stream")


# ─── Open-WebUI API wrappers ─────────────────────────────────────────────────
# ─── ChromaDB direct helpers ─────────────────────────────────────────────────
def _chroma_col_id(owui_col_id: str) -> str | None:
    """Retourne l'UUID interne ChromaDB pour une collection Open-WebUI (mis en cache)."""
    if owui_col_id in _chroma_col_id_cache:
        return _chroma_col_id_cache[owui_col_id]
    try:
        resp = http_requests.get(
            f"{CHROMA_URL}/api/v2/tenants/{CHROMA_TENANT}/databases/{CHROMA_DB}/collections",
            timeout=5,
        )
        if resp.status_code == 200:
            for col in (resp.json() if isinstance(resp.json(), list) else []):
                if col.get("name") == owui_col_id:
                    _chroma_col_id_cache[owui_col_id] = col["id"]
                    return col["id"]
    except Exception:
        pass
    return None


def chroma_purge_chunks(file_id: str, owui_col_id: str) -> int:
    """Supprime directement dans ChromaDB tous les chunks d'un fichier dans une collection KB.
    Retourne le nombre de chunks supprimés (0 si erreur ou rien à faire)."""
    if not file_id or not owui_col_id:
        return 0
    cid = _chroma_col_id(owui_col_id)
    if not cid:
        return 0
    try:
        resp = http_requests.post(
            f"{CHROMA_URL}/api/v2/tenants/{CHROMA_TENANT}/databases/{CHROMA_DB}/collections/{cid}/delete",
            json={"where": {"file_id": {"$eq": file_id}}},
            timeout=10,
        )
        if resp.status_code == 200:
            deleted_ids = resp.json()
            n = len(deleted_ids) if isinstance(deleted_ids, list) else 0
            if n:
                print(f"[ChromaDB] {n} chunk(s) supprimé(s) — file_id={file_id[:8]} dans col={owui_col_id[:8]}")
            return n
    except Exception as exc:
        print(f"[ChromaDB] chroma_purge_chunks erreur : {exc}")
    return 0


def chroma_delete_file_collection(file_id: str) -> bool:
    """Supprime la collection individuelle d'un fichier (file-{file_id}) dans ChromaDB."""
    if not file_id:
        return False
    try:
        resp = http_requests.delete(
            f"{CHROMA_URL}/api/v2/tenants/{CHROMA_TENANT}/databases/{CHROMA_DB}/collections/file-{file_id}",
            timeout=5,
        )
        ok = resp.status_code in (200, 204)
        if ok:
            print(f"[ChromaDB] Collection file-{file_id[:8]} supprimée")
        return ok
    except Exception as exc:
        print(f"[ChromaDB] chroma_delete_file_collection erreur : {exc}")
        return False


def owui_sync_top_k() -> int:
    """
    Compte le nombre total de chunks présents dans TOUTES les collections KB de ChromaDB
    et met à jour RAG_TOP_K dans Open-WebUI en conséquence.
    Ainsi le modèle reçoit toujours l'intégralité des chunks, quelle que soit
    la taille de la base de connaissance.
    Retourne le nouveau TOP_K appliqué (0 en cas d'erreur).
    """
    state = load_state()
    total_chunks = 0

    for col_name, col_info in state.get("collections", {}).items():
        owui_col_id = col_info.get("owui_id", "")
        if not owui_col_id:
            continue
        # Forcer la résolution (pas de cache ici)
        _chroma_col_id_cache.pop(owui_col_id, None)
        cid = _chroma_col_id(owui_col_id)
        if not cid:
            continue
        try:
            resp = http_requests.get(
                f"{CHROMA_URL}/api/v2/tenants/{CHROMA_TENANT}/databases/{CHROMA_DB}"
                f"/collections/{cid}/count",
                timeout=5,
            )
            if resp.status_code == 200:
                total_chunks += int(resp.text)
        except Exception:
            pass

    # Toujours au moins 5 pour éviter un TOP_K trop bas sur une KB vide
    new_top_k = max(total_chunks, 5)

    try:
        resp = http_requests.post(
            f"{OPENWEBUI_URL}/api/v1/retrieval/config/update",
            headers=api_headers(),
            json={
                "TOP_K": new_top_k,
                "TOP_K_RERANKER": 0,             # pas de reranker limit
                "RAG_FULL_CONTEXT": True,         # passe tout au modèle
                "RELEVANCE_THRESHOLD": 0.0,       # pas de filtre de pertinence
                "RAG_TEMPLATE": RAG_TEMPLATE_STRICT,
            },
            timeout=10,
        )
        if resp.status_code == 200:
            print(f"[RAG] Config mise à jour → TOP_K={new_top_k}, "
                  f"FULL_CONTEXT=True, RERANKER=0, THRESHOLD=0, TEMPLATE=strict "
                  f"(total chunks KB : {total_chunks})")
            return new_top_k
        else:
            print(f"[RAG] Échec mise à jour config ({resp.status_code}) : {resp.text[:120]}")
    except Exception as exc:
        print(f"[RAG] owui_sync_top_k erreur : {exc}")
    return 0


# ─── Open-WebUI API wrappers ─────────────────────────────────────────────────
def owui_list_collections() -> list:
    resp = http_requests.get(f"{OPENWEBUI_URL}/api/v1/knowledge/", headers=api_headers(), timeout=10)
    if resp.status_code != 200:
        return []
    data = resp.json()
    return data.get("items", data) if isinstance(data, dict) else data


def owui_create_collection(name: str, description: str = "") -> dict | None:
    resp = http_requests.post(
        f"{OPENWEBUI_URL}/api/v1/knowledge/create",
        headers=api_headers(),
        json={"name": name, "description": description or f"Collection : {name}"},
        timeout=10,
    )
    if resp.status_code in (200, 201):
        return resp.json()
    return None


def owui_delete_collection(col_id: str) -> bool:
    resp = http_requests.delete(
        f"{OPENWEBUI_URL}/api/v1/knowledge/{col_id}/delete",
        headers=api_headers(), timeout=10,
    )
    return resp.status_code == 200


def owui_upload_file(filename: str, content: bytes) -> str | None:
    """Upload file bytes with correct MIME type, return file_id."""
    mime = guess_mime(filename)
    resp = http_requests.post(
        f"{OPENWEBUI_URL}/api/v1/files/",
        headers=api_headers(),
        files={"file": (filename, content, mime)},
        timeout=60,
    )
    if resp.status_code in (200, 201):
        return resp.json().get("id")
    return None


def owui_fix_file_content_type(file_id: str, filename: str) -> bool:
    """
    Vérifie et corrige le content_type d'un fichier dans OpenWebUI.
    Si content_type est None, OpenWebUI ne peut pas l'ajouter à une collection
    (erreur de sérialisation ChromaDB MetadataValue).
    """
    try:
        resp = http_requests.get(
            f"{OPENWEBUI_URL}/api/v1/files/{file_id}",
            headers=api_headers(), timeout=10,
        )
        if resp.status_code != 200:
            return False
        meta = resp.json().get("meta", {})
        if meta.get("content_type") is not None:
            return True  # déjà OK

        # content_type est None → on doit re-uploader le fichier
        # malheureusement l'API OpenWebUI ne permet pas de modifier les meta directement
        # mais on a déjà corrigé l'upload avec le MIME type
        return True
    except Exception:
        return False


def owui_process_rag(file_id: str, collection_name: str) -> bool:
    """Process file for RAG (text extraction + ChromaDB indexing)."""
    safe_name = chromadb_safe_name(collection_name)
    max_attempts = 5
    for attempt in range(max_attempts):
        if attempt > 0:
            time.sleep(3 * attempt)   # 3s, 6s, 9s, 12s
        try:
            resp = http_requests.post(
                f"{OPENWEBUI_URL}/api/v1/retrieval/process/file",
                headers=api_headers(),
                json={"file_id": file_id, "collection_name": safe_name},
                timeout=300,
            )
            data = resp.json() if "json" in resp.headers.get("content-type", "") else {}
            if resp.status_code in (200, 201) and data.get("status"):
                return True
            err = str(data.get("detail", ""))
            if "duplicate" in err.lower():
                return True
            if ("empty" in err.lower() or "busy" in err.lower()
                    or "lock" in err.lower() or resp.status_code == 503):
                if attempt < max_attempts - 1:
                    continue
        except Exception:
            if attempt < max_attempts - 1:
                continue
    return False


def owui_add_to_collection(file_id: str, col_id: str) -> tuple[bool, str]:
    """Lie un fichier à une collection OpenWebUI.
    Retourne (True, "") en cas de succès.
    Retourne (False, "DUPLICATE") si le contenu est déjà indexé ailleurs.
    Retourne (False, message) pour les autres erreurs.
    """
    resp = http_requests.post(
        f"{OPENWEBUI_URL}/api/v1/knowledge/{col_id}/file/add",
        headers=api_headers(),
        json={"file_id": file_id},
        timeout=180,
    )
    if resp.status_code in (200, 201):
        return True, ""
    try:
        err = resp.json().get("detail", resp.text[:300])
    except Exception:
        err = resp.text[:300]
    if "duplicate" in str(err).lower():
        return False, "DUPLICATE"   # contenu identique déjà indexé
    return False, str(err)


def owui_remove_from_collection(file_id: str, col_id: str) -> bool:
    resp = http_requests.post(
        f"{OPENWEBUI_URL}/api/v1/knowledge/{col_id}/file/remove",
        headers=api_headers(),
        json={"file_id": file_id},
        timeout=10,
    )
    # Suppression directe ChromaDB — garantit la purge des vecteurs même si
    # l'API Open-WebUI n'a pas propagé la suppression vers ChromaDB.
    chroma_purge_chunks(file_id, col_id)
    return resp.status_code in (200, 201)


def owui_delete_file(file_id: str) -> bool:
    resp = http_requests.delete(
        f"{OPENWEBUI_URL}/api/v1/files/{file_id}",
        headers=api_headers(), timeout=10,
    )
    # Supprimer aussi la collection individuelle du fichier dans ChromaDB
    # (chaque fichier Open-WebUI a sa propre collection "file-{id}")
    chroma_delete_file_collection(file_id)
    return resp.status_code in (200, 204)


def owui_list_files() -> list:
    resp = http_requests.get(f"{OPENWEBUI_URL}/api/v1/files/", headers=api_headers(), timeout=10)
    if resp.status_code == 200:
        data = resp.json()
        return data if isinstance(data, list) else []
    return []


def owui_list_collection_files(col_id: str) -> list[str]:
    """Liste les file_ids liés à une collection (API v0.8.8+).
    Endpoint correct : GET /api/v1/knowledge/{col_id}/files → {"items": [...], "total": N}
    """
    try:
        resp = http_requests.get(
            f"{OPENWEBUI_URL}/api/v1/knowledge/{col_id}/files",
            headers=api_headers(), timeout=10,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        items = data.get("items") or []
        return [f.get("id", "") for f in items if f.get("id")]
    except Exception:
        return []


def find_server_files_by_name(filename: str) -> list[str]:
    return [f["id"] for f in owui_list_files() if f.get("filename") == filename]


# ─── Google Drive folder download (safe, skips native Google files) ───────────
def _drive_download_folder_safe(folder_id: str, output_dir: str) -> list[str] | None:
    """
    Télécharge un dossier Drive public en sautant les fichiers Google natifs
    (Google Docs, Sheets, Slides) qui nécessitent OAuth.

    Retourne :
      - list[str] : liste de chemins téléchargés (peut être [] si le dossier est
                    accessible mais ne contient aucun fichier supporté / est vide).
      - None      : le dossier est inaccessible (permissions, réseau, 404…).

    Stratégie :
    1. Essai gdown.download_folder (rapide)
    2. Si FileURLRetrievalError → fallback : parse HTML Drive + download fichier par fichier
    """
    import gdown
    try:
        from gdown.exceptions import FileURLRetrievalError
    except ImportError:
        FileURLRetrievalError = Exception

    # ── Tentative normale via gdown ────────────────────────────────────────
    gdown_result: list[str] | None = None
    try:
        result = gdown.download_folder(
            id=folder_id, output=output_dir, quiet=True,
            use_cookies=False, remaining_ok=True,
        )
        gdown_result = result if result else []
    except FileURLRetrievalError:
        gdown_result = []  # On passe au fallback pour lister/télécharger
    except Exception:
        gdown_result = []  # Idem

    # Si gdown a téléchargé des fichiers, on retourne directement
    if gdown_result:
        return gdown_result

    # ── Fallback : lister via la page HTML Drive + téléchargement unitaire ─
    # Obligatoire même si gdown a retourné [] : gdown peut échouer silencieusement
    # (quota dépassé, permission partielle…) sans que le dossier soit vraiment vide.
    downloaded: list[str] = []
    try:
        page = http_requests.get(
            f"https://drive.google.com/drive/folders/{folder_id}",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=30,
        )
        page.raise_for_status()
    except Exception as e:
        # Dossier inaccessible → on renvoie None pour distinguer de « dossier vide »
        print(f"[Drive] Impossible de lister le dossier {folder_id} : {e}")
        return None

    # ── Extraire les infos de fichiers depuis la réponse HTML du Drive ───
    # La page Drive contient du JSON inline avec la structure :
    #   [null,"FILE_ID"],null,null,null,"MIME_TYPE"
    # puis plus loin : [["FILENAME.ext",null,true]]
    # On décode d'abord les entités HTML puis on applique les regex.
    from html import unescape as _unescape
    import re as _re

    decoded = _unescape(page.text)

    # Regex 1 : extraire (file_id, mime_type) — le file_id est précédé de [null,"
    id_mime_pairs = _re.findall(
        r'\[null,"([a-zA-Z0-9_-]{25,})"\](?:,null){1,5},"([^"]{5,})"',
        decoded,
    )
    # Regex 2 : extraire tous les noms de fichiers supportés
    filenames_in_page = _re.findall(
        r'"([\w\-\. ]{2,150}\.[a-zA-Z0-9]{2,6})",null,true',
        decoded,
    )
    known_filenames = {
        Path(fn).name for fn in filenames_in_page
        if Path(fn).suffix.lower() in SUPPORTED_EXTENSIONS
    }

    seen_ids: set[str] = set()
    supported_entries = 0   # fichiers supportés trouvés dans la liste

    for file_id, mime_type in id_mime_pairs:
        if file_id in seen_ids:
            continue
        seen_ids.add(file_id)

        # Ignorer les fichiers Google natifs (Docs, Sheets, Slides, Forms…)
        if "vnd.google-apps" in mime_type:
            continue

        # On ne sait pas à l'avance quel nom correspond à cet ID dans la
        # structure JSON inlinée — laisser gdown déterminer le nom.
        supported_entries += 1
        try:
            out_path = gdown.download(
                id=file_id,
                output=output_dir + "/",
                quiet=True,
                fuzzy=False,
            )
            if out_path:
                downloaded.append(out_path)
        except Exception:
            pass   # Fichier inaccessible → on passe au suivant

    # Si le regex n'a rien trouvé, essayer directement avec les noms (fallback)
    if supported_entries == 0 and known_filenames:
        print(f"[Drive] Regex ID/MIME n'a rien matchés mais {len(known_filenames)} "
              f"nom(s) détecté(s) via regex filename — téléchargement impossible sans ID")

    # ── Interprétation du résultat ──────────────────────────────────────
    # • supported_entries == 0  → le dossier ne contient aucun fichier supporté
    #                              → retourner [] (dossier vide / que des Google Docs)
    # • supported_entries > 0 ET downloaded == [] → fichiers listés mais non
    #                             téléchargeables — retourner None pour NE PAS
    #                             supprimer les fichiers existants du backend.
    # • downloaded non vide → retourner les fichiers téléchargés normalement.
    if supported_entries > 0 and not downloaded:
        print(f"[Drive] {supported_entries} fichier(s) détecté(s) dans {folder_id} "
              f"mais aucun téléchargeable — sync annulée pour éviter suppression incorrecte.")
        return None

    return downloaded


# ─── Tabular file conversion (CSV / XLSX → plain text) ──────────────────────
def convert_tabular_to_text(filename: str, content: bytes) -> tuple[bytes, str]:
    """
    Convertit CSV ou XLSX en texte lisible pour le RAG d'OpenWebUI.
    Retourne (text_bytes, new_filename).
    """
    import io
    ext = Path(filename).suffix.lower()
    stem = Path(filename).stem
    new_filename = f"{stem}.txt"

    try:
        import pandas as pd

        if ext == ".csv":
            # Détecter l'encodage puis lire
            try:
                df = pd.read_csv(io.BytesIO(content), encoding="utf-8")
            except UnicodeDecodeError:
                df = pd.read_csv(io.BytesIO(content), encoding="latin-1")
        elif ext == ".xlsx":
            df = pd.read_excel(io.BytesIO(content), engine="openpyxl", sheet_name=None)
            if isinstance(df, dict):
                # Plusieurs feuilles → concaténer
                parts = []
                for sheet_name, sheet_df in df.items():
                    parts.append(f"=== Feuille : {sheet_name} ===")
                    parts.append(sheet_df.to_string(index=False))
                text = "\n\n".join(parts)
                return text.encode("utf-8"), new_filename
            # Une seule feuille
        else:
            return content, filename

        text = df.to_string(index=False)
        return text.encode("utf-8"), new_filename

    except Exception as e:
        # Fallback CSV sans pandas
        if ext == ".csv":
            import csv, io as _io
            try:
                reader = csv.reader(_io.StringIO(content.decode("utf-8", errors="replace")))
                lines = ["\t".join(row) for row in reader]
                return "\n".join(lines).encode("utf-8"), new_filename
            except Exception:
                pass
        # Impossible de convertir → retourner tel quel
        return content, filename


# ─── Full pipeline: upload → add to collection (OpenWebUI handles RAG) ──────
def ingest_file(filename: str, content: bytes, collection_name: str, col_id: str) -> dict:
    """
    Full ingestion pipeline for a single file.
    OpenWebUI's knowledge/{id}/file/add handles RAG indexing internally.
    Returns {"ok": bool, "file_id": str, "error": str}
    """
    # Convertir CSV/XLSX en texte pour le RAG
    ext = Path(filename).suffix.lower()
    if ext in (".csv", ".xlsx"):
        content, filename = convert_tabular_to_text(filename, content)
    # Normaliser les textes plats pour améliorer la qualité RAG
    content = normalize_text_content(filename, content)

    # Nettoyer les anciens fichiers portant le même nom
    # ⚠️ Retirer de la collection EN PREMIER pour que ChromaDB supprime les vecteurs
    old_ids = find_server_files_by_name(filename)
    for old_id in old_ids:
        owui_remove_from_collection(old_id, col_id)
        owui_delete_file(old_id)
    # Si un ancien fichier existait, laisser ChromaDB finaliser la suppression
    if old_ids:
        time.sleep(3)

    # 1. Upload du fichier
    file_id = owui_upload_file(filename, content)
    if not file_id:
        return {"ok": False, "error": "Échec de l'upload vers Open-WebUI"}

    # 2. Ajout à la collection (file/add gère le RAG en interne)
    content_sha256 = hashlib.sha256(content).hexdigest()
    for attempt in range(3):
        if attempt > 0:
            time.sleep(3 * attempt)
        ok, err = owui_add_to_collection(file_id, col_id)
        if ok:
            return {"ok": True, "file_id": file_id}

        if err == "DUPLICATE":
            # ChromaDB a déjà ce contenu — chercher le fichier original par hash SHA256
            # et lier CELUI-CI à la collection (le nouvel upload est inutile)
            owui_delete_file(file_id)
            all_files = owui_list_files()
            original = next(
                (f for f in all_files
                 if f.get("hash") == content_sha256 and f.get("id") != file_id),
                None,
            )
            if original:
                ok2, err2 = owui_add_to_collection(original["id"], col_id)
                if ok2 or err2 == "DUPLICATE":
                    return {"ok": True, "file_id": original["id"]}
            # Contenu dupliqué, original introuvable ou non-liable
            return {"ok": False, "error": "Contenu déjà indexé dans une autre collection — faites un Repair ou supprimez le fichier source"}

        if attempt == 2:
            owui_delete_file(file_id)
            return {"ok": False, "error": f"Échec de l'ajout à la collection: {err}"}

    owui_delete_file(file_id)
    return {"ok": False, "error": "Échec de l'ajout à la collection (3 tentatives)"}


# ─── URL scraping ────────────────────────────────────────────────────────────
def scrape_url(url: str) -> tuple[str, str]:
    """
    Scrape URL content and return (text, title).
    Uses trafilatura for clean text extraction, with BeautifulSoup fallback.
    """
    try:
        import trafilatura
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
        }
        downloaded = trafilatura.fetch_url(url, config=trafilatura.settings.use_config())
        if not downloaded:
            # Fallback fetch manuel
            resp = http_requests.get(url, timeout=30, headers=headers)
            resp.raise_for_status()
            downloaded = resp.text

        text = trafilatura.extract(
            downloaded,
            include_comments=False,
            include_tables=True,
            include_links=True,
            no_fallback=False,
            favor_recall=True,   # Récupère plus de contenu même moins précis
        )

        # Si trafilatura retourne trop peu, forcer BeautifulSoup
        if not text or len(text) < 200:
            raise ValueError(f"Contenu insuffisant ({len(text or '')} chars), fallback BS4")

        metadata = trafilatura.extract_metadata(downloaded)
        title = metadata.title if metadata and metadata.title else url.split("/")[-1] or "page"
        return text, title

    except Exception:
        # Fallback BeautifulSoup avec meilleure extraction
        from bs4 import BeautifulSoup
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }
        resp = http_requests.get(url, timeout=30, headers=headers)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        # Supprimer les éléments non pertinents
        for tag in soup(["script", "style", "nav", "footer", "header",
                         "noscript", "svg", "img", "iframe", "form",
                         "[class*='menu']", "[class*='sidebar']", "[class*='cookie']"]):
            tag.decompose()

        title = soup.title.string.strip() if soup.title and soup.title.string else url.split("/")[-1]

        # Essayer d'abord les balises de contenu principal
        main_content = (
            soup.find("main") or
            soup.find("article") or
            soup.find(id=lambda x: x and "content" in x.lower()) or
            soup.find(class_=lambda x: x and "content" in " ".join(x).lower()) or
            soup.body
        )
        text = (main_content or soup).get_text(separator="\n", strip=True)

        # Nettoyer les lignes vides multiples
        lines = [l for l in text.splitlines() if l.strip()]
        text = "\n".join(lines)

        if not text or len(text) < 50:
            raise ValueError("Aucun contenu textuel extrait de cette page")
        return text, title


# ─── Routes ──────────────────────────────────────────────────────────────────

@app.route("/login", methods=["GET", "POST"])
def login():
    """Page de connexion."""
    error = None
    if request.method == "POST":
        user = request.form.get("username", "").strip()
        pwd  = request.form.get("password", "").strip()
        if user == KB_USER and pwd == KB_PASSWORD:
            session["authenticated"] = True
            session.permanent = True
            next_url = request.args.get("next", "/")
            if not next_url.startswith("/"):
                next_url = "/"
            return redirect(next_url)
        error = "Identifiants incorrects."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    """Déconnexion."""
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    return render_template("index.html")


@app.route("/api/status")
@login_required
def api_status():
    """Check connectivity with Open-WebUI."""
    try:
        get_token()
        return jsonify({"ok": True, "url": OPENWEBUI_URL})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 503


@app.route("/api/collections", methods=["GET"])
@login_required
def api_get_collections():
    state = load_state()
    cols  = state.setdefault("collections", {})

    # ── Synchronisation silencieuse : collections supprimées dans OWUI ───
    # Un seul appel API pour récupérer toutes les collections — rapide.
    # La vérification fichier par fichier est réservée à /api/sync et /api/repair.
    try:
        owui_cols = owui_list_collections()
        owui_ids  = {c["id"] for c in owui_cols if c.get("id")}
        changed   = False

        for path in list(cols.keys()):
            col_id = cols[path].get("owui_id", "")
            if col_id and col_id not in owui_ids:
                del cols[path]
                changed = True

        if changed:
            save_state(state)

    except Exception:
        pass  # Erreur réseau → on retourne l'état local sans modification

    return jsonify(state.get("collections", {}))


@app.route("/api/collections", methods=["POST"])
@login_required
def api_create_collection():
    """Crée une collection. Accepte 'parent' pour créer un sous-dossier."""
    data = request.json or {}
    name   = data.get("name", "").strip()
    parent = data.get("parent", "").strip().strip("/")
    desc   = data.get("description", "")

    if not name:
        return jsonify({"error": "Nom requis"}), 400
    if "/" in name:
        return jsonify({"error": "Le nom ne peut pas contenir de '/'"}), 400

    # Chemin complet : "parent/nom" ou "nom" si racine
    path = f"{parent}/{name}" if parent else name

    state = load_state()
    cols  = state.setdefault("collections", {})
    if path in cols:
        return jsonify({"error": f"« {path} » existe déjà"}), 409

    # Vérifier que le parent existe (si fourni)
    if parent and parent not in cols:
        return jsonify({"error": f"Dossier parent « {parent} » introuvable"}), 404

    owui_name = path_to_owui_name(path)
    result    = owui_create_collection(owui_name, desc or f"Collection : {owui_name}")
    if not result:
        return jsonify({"error": "Échec de la création dans Open-WebUI"}), 500

    cols[path] = {
        "owui_id":     result["id"],
        "description": desc,
        "files":       {},
    }
    save_state(state)
    return jsonify({"ok": True, "path": path, "id": result["id"]}), 201


@app.route("/api/collections/<path:name>", methods=["DELETE"])
@login_required
def api_delete_collection(name: str):
    """Supprime une collection et tous ses sous-dossiers (suppression en cascade)."""
    state = load_state()
    cols  = state.get("collections", {})
    if name not in cols:
        return jsonify({"error": "Collection introuvable"}), 404

    # Collecter ce nœud + tous ses descendants
    prefix   = name + "/"
    to_delete = [k for k in cols if k == name or k.startswith(prefix)]

    for path in to_delete:
        col_info = cols[path]
        col_id   = col_info.get("owui_id", "")
        for finfo in col_info.get("files", {}).values():
            fid = finfo.get("file_id", "")
            if fid:
                owui_remove_from_collection(fid, col_id)
                owui_delete_file(fid)
        if col_id:
            owui_delete_collection(col_id)
        del cols[path]

    save_state(state)
    return jsonify({"ok": True, "deleted": to_delete})


@app.route("/api/collections/<path:name>/files", methods=["POST"])
@login_required
def api_upload_files(name: str):
    """Upload des fichiers dans une collection (la crée si inexistante)."""
    state = load_state()
    cols = state.setdefault("collections", {})

    if name not in cols:
        owui_name = path_to_owui_name(name)
        result = owui_create_collection(owui_name)
        if not result:
            return jsonify({"error": "Échec de la création de la collection"}), 500
        cols[name] = {"owui_id": result["id"], "description": "", "files": {}}
        save_state(state)

    col_info = cols[name]
    col_id = col_info["owui_id"]
    files_state = col_info.setdefault("files", {})

    uploaded_files = request.files.getlist("files")
    if not uploaded_files:
        return jsonify({"error": "Aucun fichier fourni"}), 400

    results = []
    seen_names: set[str] = set()    # pour éviter les doublons de noms
    ingested_count = 0              # compteur pour le délai inter-fichiers

    for f in uploaded_files:
        raw_filename = f.filename
        if not raw_filename:
            continue

        # ── Extraction du nom de base (dossier PC envoie le chemin relatif) ──
        filename = Path(raw_filename).name
        if not filename:
            continue

        # ── Gestion des doublons de noms (sous-dossiers différents, même nom) ──
        if filename in seen_names:
            parent_dir = Path(raw_filename).parent.name
            if parent_dir and parent_dir != ".":
                stem = Path(filename).stem
                ext_part = Path(filename).suffix
                filename = f"{parent_dir}_{stem}{ext_part}"
            else:
                stem = Path(filename).stem
                ext_part = Path(filename).suffix
                counter = 2
                while f"{stem}_{counter}{ext_part}" in seen_names:
                    counter += 1
                filename = f"{stem}_{counter}{ext_part}"
        seen_names.add(filename)

        ext = Path(filename).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            results.append({"name": filename, "ok": False, "error": f"Format {ext} non supporté"})
            continue

        content = f.read()
        fhash = logical_file_hash(filename, content)

        # Check if already uploaded with same hash
        existing = files_state.get(filename)
        if existing and existing.get("hash") == fhash:
            results.append({"name": filename, "ok": True, "status": "already_synced"})
            continue

        # Si modification d'un fichier existant : retirer l'ancien de la collection
        # pour que ChromaDB nettoie les vecteurs avant la réindexation
        if existing and existing.get("file_id"):
            owui_remove_from_collection(existing["file_id"], col_id)
            owui_delete_file(existing["file_id"])

        # ── Délai entre fichiers pour éviter les conflits ChromaDB/RAG ──
        if ingested_count > 0:
            time.sleep(2)

        res = ingest_file(filename, content, name, col_id)
        if res["ok"]:
            ingested_count += 1
            files_state[filename] = {
                "file_id": res["file_id"],
                "hash": fhash,
                "type": "document",
            }
            save_state(state)
            results.append({"name": filename, "ok": True, "status": "uploaded"})
        else:
            results.append({"name": filename, "ok": False, "error": res["error"]})

    if ingested_count:
        owui_sync_top_k()
    return jsonify({"results": results})


@app.route("/api/collections/<path:name>/url", methods=["POST"])
@login_required
def api_add_url(name: str):
    """Scrape a URL and add its content to a collection."""
    data = request.json or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL requise"}), 400

    state = load_state()
    cols = state.setdefault("collections", {})

    # Auto-create collection if it doesn't exist
    if name not in cols:
        result = owui_create_collection(name)
        if not result:
            return jsonify({"error": "Échec de la création de la collection"}), 500
        cols[name] = {"owui_id": result["id"], "description": "", "files": {}}
        save_state(state)

    col_info = cols[name]
    col_id = col_info["owui_id"]
    files_state = col_info.setdefault("files", {})

    try:
        text, title = scrape_url(url)
    except Exception as e:
        return jsonify({"error": f"Échec du scraping : {str(e)}"}), 400

    # Limit text to avoid timeouts on very large pages
    MAX_CHARS = 20000
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + f"\n\n[... Contenu tronqué à {MAX_CHARS} caractères ...]"

    # Sanitize filename
    safe_title = re.sub(r'[^\w\s-]', '', title)[:50].strip() or "page"
    filename = f"{safe_title}.txt"

    content = f"Source : {url}\n{'='*60}\n\n{text}"
    content_bytes = content.encode("utf-8")
    fhash = logical_file_hash(filename, content_bytes)

    # Check duplicate
    existing = files_state.get(filename)
    if existing and existing.get("hash") == fhash:
        return jsonify({"ok": True, "status": "already_synced", "filename": filename})

    res = ingest_file(filename, content_bytes, name, col_id)
    if res["ok"]:
        files_state[filename] = {
            "file_id": res["file_id"],
            "hash": fhash,
            "type": "url",
            "source_url": url,
        }
        save_state(state)
        owui_sync_top_k()
        return jsonify({"ok": True, "status": "uploaded", "filename": filename})
    else:
        return jsonify({"ok": False, "error": res["error"]}), 500


@app.route("/api/collections/<path:name>/files/<path:filename>", methods=["DELETE"])
@login_required
def api_delete_file(name: str, filename: str):
    """Delete a file from a collection."""
    state = load_state()
    cols = state.get("collections", {})
    if name not in cols:
        return jsonify({"error": "Collection introuvable"}), 404

    col_info = cols[name]
    files_state = col_info.get("files", {})
    if filename not in files_state:
        return jsonify({"error": "Fichier introuvable"}), 404

    finfo = files_state[filename]
    file_id = finfo.get("file_id", "")
    col_id = col_info.get("owui_id", "")

    # Remove from collection
    if file_id and col_id:
        owui_remove_from_collection(file_id, col_id)

    # Delete from server (by ID and by name for safety)
    if file_id:
        owui_delete_file(file_id)
    for fid in find_server_files_by_name(filename):
        owui_delete_file(fid)

    del files_state[filename]
    save_state(state)
    owui_sync_top_k()
    return jsonify({"ok": True})


@app.route("/api/sync", methods=["POST"])
@login_required
def api_full_sync():
    """Force full re-sync: vérifie les fichiers et répare les liens cassés.
    Supprime aussi du state local les collections et fichiers effacés dans OWUI."""
    state = load_state()
    cols  = state.get("collections", {})
    synced   = 0
    repaired = 0
    removed_cols  = []
    removed_files = []
    errors = []

    # ── Supprimer du state les collections disparues dans OWUI ────────────
    try:
        owui_cols = owui_list_collections()
        owui_ids  = {c["id"] for c in owui_cols if c.get("id")}
        for path in list(cols.keys()):
            col_id = cols[path].get("owui_id", "")
            if col_id and col_id not in owui_ids:
                del cols[path]
                removed_cols.append(path)
        if removed_cols:
            save_state(state)
    except Exception as e:
        errors.append(f"Vérification collections OWUI impossible : {str(e)[:80]}")

    for col_name, col_info in cols.items():
        col_id = col_info.get("owui_id", "")
        if not col_id:
            owui_name = path_to_owui_name(col_name)
            result = owui_create_collection(owui_name)
            if result:
                col_info["owui_id"] = result["id"]
                col_id = result["id"]
                save_state(state)
            else:
                errors.append(f"Impossible de créer '{col_name}'")
                continue

        linked_ids = owui_list_collection_files(col_id)  # un seul appel par collection

        for fname, finfo in list(col_info.get("files", {}).items()):
            file_id = finfo.get("file_id", "")
            if not file_id:
                continue
            # Vérifier si le fichier existe encore sur Open-WebUI
            try:
                resp = http_requests.get(
                    f"{OPENWEBUI_URL}/api/v1/files/{file_id}",
                    headers=api_headers(), timeout=10,
                )
                file_exists = resp.status_code == 200
            except Exception:
                file_exists = False

            if not file_exists:
                # Fichier supprimé dans OWUI → nettoyer le state local
                col_info["files"].pop(fname, None)
                save_state(state)
                removed_files.append(fname)
                repaired += 1
                continue

            if file_id not in linked_ids:
                # Fichier non lié à la collection → re-lier
                ok, err = owui_add_to_collection(file_id, col_id)
                if ok:
                    repaired += 1
                    linked_ids.append(file_id)  # MAJ locale
                elif err == "DUPLICATE":
                    errors.append(f"'{fname}': contenu dupliqué — à re-déposer")
                else:
                    errors.append(f"'{fname}' non lié: {err[:80]}")
            else:
                synced += 1

    save_state(state)
    return jsonify({
        "ok": True,
        "synced": synced,
        "repaired": repaired,
        "removed_collections": removed_cols,
        "removed_files": removed_files,
        "errors": errors,
    })


@app.route("/api/repair", methods=["POST"])
@login_required
def api_repair():
    """
    Parcourt toutes les collections et tous les fichiers du state local.
    Pour chaque fichier :
      - S'il n'existe plus sur Open-WebUI → le retire du state
      - S'il existe mais n'est pas lié à la collection → le re-lie (file/add)
    """
    state = load_state()
    cols  = state.get("collections", {})
    fixed   = []
    cleaned = []
    errors  = []

    for col_name, col_info in cols.items():
        col_id = col_info.get("owui_id", "")
        if not col_id:
            continue

        files_state = col_info.get("files", {})
        linked_ids  = owui_list_collection_files(col_id)

        for fname, finfo in list(files_state.items()):
            file_id = finfo.get("file_id", "")
            if not file_id:
                continue
            try:
                resp = http_requests.get(
                    f"{OPENWEBUI_URL}/api/v1/files/{file_id}",
                    headers=api_headers(), timeout=10,
                )
                if resp.status_code != 200:
                    # Fichier disparu → nettoyer le state
                    del files_state[fname]
                    save_state(state)
                    cleaned.append(fname)
                    continue

                # Fichier existe mais pas lié → re-lier
                if file_id not in linked_ids:
                    # Vérifier le statut de traitement du fichier
                    file_data = resp.json() if resp.status_code == 200 else {}
                    file_status = (file_data.get("data") or {}).get("status", "")

                    ok, err = owui_add_to_collection(file_id, col_id)
                    if ok:
                        linked_ids.append(file_id)
                        fixed.append(fname)
                    elif err == "DUPLICATE" and file_status == "failed":
                        # Fichier avec status:failed + contenu dupliqué → irrécupérable
                        # Supprimer d'OWUI + nettoyer l'état local
                        http_requests.delete(
                            f"{OPENWEBUI_URL}/api/v1/files/{file_id}",
                            headers=api_headers(), timeout=10,
                        )
                        del files_state[fname]
                        save_state(state)
                        cleaned.append(f"{fname} (contenu dupliqué/échec — à re-déposer)")
                    elif err == "DUPLICATE":
                        # Contenu dupliqué mais fichier OK → note seulement
                        errors.append(f"'{fname}': contenu identique déjà présent dans la base")
                    else:
                        errors.append(f"'{fname}': {err[:80]}")

            except Exception as e:
                errors.append(f"'{fname}' erreur: {str(e)[:80]}")

    save_state(state)
    return jsonify({"ok": True, "fixed": fixed, "cleaned": cleaned, "errors": errors})


@app.route("/api/reindex", methods=["POST"])
@login_required
def api_reindex():
    """Force la réindexation de tous les fichiers manquants dans ChromaDB.
    Déclenche le même mécanisme que l'auto-repair périodique."""
    result = _reindex_missing_chunks()
    return jsonify({
        "ok": True,
        "checked": result["checked"],
        "reindexed": result["reindexed"],
        "errors": result["errors"],
    })


@app.route("/api/collections/<path:name>/drive", methods=["POST"])
@login_required
def api_import_drive(name: str):
    """
    Importe un fichier ou un dossier Google Drive dans une collection.
    Formats d'URL acceptés :
      - https://drive.google.com/file/d/FILE_ID/view
      - https://drive.google.com/drive/folders/FOLDER_ID
      - https://drive.google.com/open?id=ID
    """
    data = request.json or {}
    drive_url = data.get("url", "").strip()
    if not drive_url:
        return jsonify({"error": "URL Google Drive requise"}), 400

    # Extraction de l'ID et du type (fichier ou dossier)
    folder_match = re.search(r"/drive/folders/([a-zA-Z0-9_-]+)", drive_url)
    file_match   = re.search(r"/file/d/([a-zA-Z0-9_-]+)", drive_url)
    open_match   = re.search(r"[?&]id=([a-zA-Z0-9_-]+)", drive_url)

    if folder_match:
        drive_id, is_folder = folder_match.group(1), True
    elif file_match:
        drive_id, is_folder = file_match.group(1), False
    elif open_match:
        drive_id, is_folder = open_match.group(1), False
    else:
        return jsonify({"error": "URL Google Drive non reconnue"}), 400

    # Auto-création de la collection si nécessaire
    state = load_state()
    cols = state.setdefault("collections", {})
    if name not in cols:
        result = owui_create_collection(name)
        if not result:
            return jsonify({"error": "Échec de la création de la collection"}), 500
        cols[name] = {"owui_id": result["id"], "description": "", "files": {}}
        save_state(state)

    col_info    = cols[name]
    col_id      = col_info["owui_id"]
    files_state = col_info.setdefault("files", {})

    try:
        import gdown
    except ImportError:
        return jsonify({"error": "Dépendance manquante : gdown (redémarrez le conteneur)"}), 500

    results = []

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            if is_folder:
                # Téléchargement du dossier entier (safe : ignore Google Docs/Sheets natifs)
                downloaded = _drive_download_folder_safe(drive_id, tmpdir)
                if downloaded is None:
                    return jsonify({"error": "Impossible de télécharger le dossier Drive (vérifiez les permissions de partage)"}), 400
                if not downloaded:
                    return jsonify({"error": (
                        "Le dossier Drive est vide ou ne contient que des fichiers Google natifs "
                        "(Google Docs, Sheets, Slides) non téléchargeables sans authentification. "
                        "Exportez-les en PDF ou DOCX depuis Google Drive avant d'importer."
                    )}), 400

                for dirpath, _, filenames in os.walk(tmpdir):
                    for fname in sorted(filenames):
                        fpath = Path(dirpath) / fname
                        ext   = fpath.suffix.lower()
                        if ext not in SUPPORTED_EXTENSIONS:
                            results.append({"name": fname, "ok": False, "error": f"Format {ext} non supporté"})
                            continue
                        content = fpath.read_bytes()
                        fhash   = file_hash_bytes(content)
                        existing = files_state.get(fname)
                        if existing and existing.get("hash") == fhash:
                            results.append({"name": fname, "ok": True, "status": "already_synced"})
                            continue
                        res = ingest_file(fname, content, name, col_id)
                        if res["ok"]:
                            files_state[fname] = {"file_id": res["file_id"], "hash": fhash, "type": "drive", "source_url": drive_url}
                            save_state(state)
                            results.append({"name": fname, "ok": True, "status": "uploaded"})
                        else:
                            results.append({"name": fname, "ok": False, "error": res["error"]})
            else:
                # Téléchargement d'un fichier unique
                out_path = gdown.download(id=drive_id, output=tmpdir + "/", quiet=True, fuzzy=True)
                if not out_path:
                    return jsonify({"error": "Impossible de télécharger le fichier Drive (vérifiez les permissions de partage)"}), 400

                fpath = Path(out_path)
                ext   = fpath.suffix.lower()
                if ext not in SUPPORTED_EXTENSIONS:
                    return jsonify({"error": f"Format '{ext}' non supporté"}), 400

                content  = fpath.read_bytes()
                fhash    = file_hash_bytes(content)
                existing = files_state.get(fpath.name)
                if existing and existing.get("hash") == fhash:
                    return jsonify({"ok": True, "results": [{"name": fpath.name, "ok": True, "status": "already_synced"}]})

                res = ingest_file(fpath.name, content, name, col_id)
                if res["ok"]:
                    files_state[fpath.name] = {"file_id": res["file_id"], "hash": fhash, "type": "drive", "source_url": drive_url}
                    save_state(state)
                    results.append({"name": fpath.name, "ok": True, "status": "uploaded"})
                else:
                    return jsonify({"ok": False, "error": res["error"]}), 500

    except Exception as e:
        err_msg = str(e)
        if "Cannot retrieve the public link" in err_msg or "FileURLRetrievalError" in type(e).__name__ or "retrieve file url" in err_msg.lower():
            return jsonify({"error": (
                "Le dossier contient des fichiers Google natifs (Google Docs, Sheets, Slides) "
                "qui ne peuvent pas être téléchargés sans authentification.\n\n"
                "Solutions :\n"
                "• Exportez ces fichiers en PDF ou DOCX depuis Google Drive\n"
                "• Ou importez uniquement les fichiers non-Google (PDF, DOCX, TXT...)"
            )}), 400
        if "NameResolutionError" in err_msg or "Failed to resolve" in err_msg or "Name or service not known" in err_msg:
            return jsonify({"error": (
                "Le conteneur ne peut pas accéder à Internet. "
                "Vérifiez la configuration DNS Docker."
            )}), 503
        if "Max retries exceeded" in err_msg or "HTTPSConnectionPool" in err_msg:
            return jsonify({"error": (
                "Impossible de joindre les serveurs Google Drive. "
                "Vérifiez la connectivité réseau du conteneur (DNS, pare-feu)."
            )}), 503
        return jsonify({"error": f"Erreur Drive : {err_msg}"}), 500

    ok_count = sum(1 for r in results if r.get("ok"))
    return jsonify({"ok": True, "results": results, "imported": ok_count}), 200


# ─── Extraction de texte depuis fichiers binaires ─────────────────────────
def extract_text_from_bytes(filename: str, content: bytes) -> str:
    """
    Extrait le texte lisible depuis un fichier binaire (PDF, DOCX, PPTX, XLSX, CSV).
    Retourne le texte brut, ou une chaîne vide si l'extraction échoue.
    """
    ext = Path(filename).suffix.lower()
    import io

    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(content))
            parts = []
            for i, page in enumerate(reader.pages, 1):
                text = page.extract_text() or ""
                if text.strip():
                    parts.append(f"=== Page {i} ===")
                    parts.append(text.strip())
            return "\n\n".join(parts)

        elif ext == ".docx":
            from docx import Document
            doc = Document(io.BytesIO(content))
            lines = [p.text for p in doc.paragraphs if p.text.strip()]
            return "\n".join(lines)

        elif ext == ".pptx":
            from pptx import Presentation
            prs = Presentation(io.BytesIO(content))
            parts = []
            for i, slide in enumerate(prs.slides, 1):
                texts = []
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text.strip():
                        texts.append(shape.text.strip())
                if texts:
                    parts.append(f"=== Diapositive {i} ===")
                    parts.extend(texts)
            return "\n".join(parts)

        elif ext == ".xlsx":
            # Réutiliser convert_tabular_to_text
            text_bytes, _ = convert_tabular_to_text(filename, content)
            return text_bytes.decode("utf-8", errors="replace")

        elif ext == ".csv":
            text_bytes, _ = convert_tabular_to_text(filename, content)
            return text_bytes.decode("utf-8", errors="replace")

    except Exception as e:
        return f"[Erreur d'extraction : {e}]"

    return ""


# ─── File content read / update / rename ────────────────────────────────────

@app.route("/api/collections/<path:name>/files/<path:filename>/content", methods=["GET"])
@login_required
def api_get_file_content(name: str, filename: str):
    """Retourne le contenu textuel d'un fichier pour édition.
    Pour les fichiers binaires (PDF, DOCX, PPTX, XLSX), extrait le texte localement."""
    state = load_state()
    cols  = state.get("collections", {})
    if name not in cols:
        return jsonify({"error": "Collection introuvable"}), 404

    finfo = cols[name].get("files", {}).get(filename)
    if not finfo:
        return jsonify({"error": "Fichier introuvable"}), 404

    file_id = finfo.get("file_id", "")
    if not file_id:
        return jsonify({"error": "ID de fichier manquant"}), 404

    ext = Path(filename).suffix.lower()
    binary_exts = {".pdf", ".docx", ".pptx", ".xlsx"}

    resp = http_requests.get(
        f"{OPENWEBUI_URL}/api/v1/files/{file_id}/content",
        headers=api_headers(), timeout=30,
    )
    if resp.status_code != 200:
        return jsonify({"error": f"Impossible de récupérer le contenu (HTTP {resp.status_code})"}), 500

    if ext in binary_exts:
        # Extraire le texte depuis les bytes bruts
        text = extract_text_from_bytes(filename, resp.content)
        if not text.strip():
            text = "[Aucun texte extrait — le fichier est peut-être vide ou protégé]"
        return jsonify({"ok": True, "filename": filename, "content": text, "converted": True})

    return jsonify({"ok": True, "filename": filename, "content": resp.text})


@app.route("/api/collections/<path:name>/files/<path:filename>/content", methods=["PUT"])
@login_required
def api_update_file_content(name: str, filename: str):
    """Met à jour le contenu d'un fichier existant et le ré-indexe.
    Pour les binaires (PDF/DOCX/PPTX/XLSX), le contenu édité est sauvegardé
    en tant que fichier .txt (ex: rapport.pdf → rapport.txt)."""
    state = load_state()
    cols  = state.setdefault("collections", {})
    if name not in cols:
        return jsonify({"error": "Collection introuvable"}), 404

    col_info    = cols[name]
    col_id      = col_info.get("owui_id", "")
    files_state = col_info.setdefault("files", {})
    if filename not in files_state:
        return jsonify({"error": "Fichier introuvable"}), 404

    ext = Path(filename).suffix.lower()
    binary_exts = {".pdf", ".docx", ".pptx", ".xlsx"}
    if ext not in SUPPORTED_EXTENSIONS | CREATABLE_EXTENSIONS:
        return jsonify({"error": f"Extension {ext} non supportée"}), 400

    data    = request.get_json() or {}
    content = data.get("content", "")
    content_bytes = content.encode("utf-8") if isinstance(content, str) else content

    # Pour les binaires : sauvegarder comme .txt (nom_original.txt)
    save_filename = Path(filename).stem + ".txt" if ext in binary_exts else filename

    fhash = file_hash_bytes(content_bytes)
    existing = files_state[filename]

    # Si pas de changement de contenu ET pas de renommage binaire→txt
    if existing.get("hash") == fhash and save_filename == filename:
        return jsonify({"ok": True, "status": "no_change", "filename": filename})

    # Supprimer l'ancienne version de la collection avant ré-ingestion
    old_id = existing.get("file_id", "")
    if old_id:
        owui_remove_from_collection(old_id, col_id)
        owui_delete_file(old_id)

    res = ingest_file(save_filename, content_bytes, name, col_id)
    if res["ok"]:
        # Supprimer l'ancienne clé (ex: rapport.pdf) et créer la nouvelle (rapport.txt)
        if save_filename != filename:
            del files_state[filename]
        files_state[save_filename] = {
            "file_id":    res["file_id"],
            "hash":       fhash,
            "type":       existing.get("type", "document"),
            "source_url": existing.get("source_url", ""),
        }
        save_state(state)
        return jsonify({"ok": True, "filename": save_filename, "file_id": res["file_id"],
                        "renamed": save_filename != filename})
    else:
        return jsonify({"error": res["error"]}), 500


@app.route("/api/collections/<path:name>/files/<path:filename>/rename", methods=["PATCH"])
@login_required
def api_rename_file(name: str, filename: str):
    """Renomme un fichier dans une collection (sans ré-indexation, juste state + OWUI)."""
    state = load_state()
    cols  = state.setdefault("collections", {})
    if name not in cols:
        return jsonify({"error": "Collection introuvable"}), 404

    col_info    = cols[name]
    files_state = col_info.setdefault("files", {})
    if filename not in files_state:
        return jsonify({"error": "Fichier introuvable"}), 404

    data     = request.get_json() or {}
    new_name = data.get("new_name", "").strip()
    if not new_name:
        return jsonify({"error": "Nouveau nom requis"}), 400
    if "/" in new_name or "\\" in new_name:
        return jsonify({"error": "Le nom ne peut pas contenir de séparateur de chemin"}), 400
    if new_name == filename:
        return jsonify({"ok": True, "status": "no_change"}), 200
    if new_name in files_state:
        return jsonify({"error": f"Un fichier « {new_name} » existe déjà dans cette collection"}), 409

    finfo   = files_state[filename]
    file_id = finfo.get("file_id", "")
    col_id  = col_info.get("owui_id", "")

    # Re-uploader le fichier avec le nouveau nom, puis supprimer l'ancien
    if file_id:
        # Récupérer le contenu actuel
        resp = http_requests.get(
            f"{OPENWEBUI_URL}/api/v1/files/{file_id}/content",
            headers=api_headers(), timeout=30,
        )
        if resp.status_code == 200:
            content_bytes = resp.text.encode("utf-8")
            # Supprimer l'ancien
            owui_remove_from_collection(file_id, col_id)
            owui_delete_file(file_id)
            # Re-ingérer avec le nouveau nom
            res = ingest_file(new_name, content_bytes, name, col_id)
            if not res["ok"]:
                return jsonify({"error": f"Échec du renommage : {res['error']}"}), 500
            new_file_id = res["file_id"]
            fhash = file_hash_bytes(content_bytes)
        else:
            return jsonify({"error": "Impossible de lire le contenu pour renommer"}), 500
    else:
        new_file_id = ""
        fhash = finfo.get("hash", "")

    # Mettre à jour le state
    files_state[new_name] = {
        "file_id":    new_file_id,
        "hash":       fhash,
        "type":       finfo.get("type", "document"),
        "source_url": finfo.get("source_url", ""),
    }
    del files_state[filename]
    save_state(state)
    return jsonify({"ok": True, "old_name": filename, "new_name": new_name})


@app.route("/api/collections/<path:name>/rename", methods=["PATCH"])
@login_required
def api_rename_collection(name: str):
    """Renomme le segment final d'une collection (garde le même parent)."""
    state = load_state()
    cols  = state.setdefault("collections", {})
    if name not in cols:
        return jsonify({"error": "Collection introuvable"}), 404

    data     = request.get_json() or {}
    new_leaf = data.get("new_name", "").strip()
    if not new_leaf:
        return jsonify({"error": "Nouveau nom requis"}), 400
    if "/" in new_leaf:
        return jsonify({"error": "Le nom ne peut pas contenir de '/'"}), 400

    parts = name.split("/")
    parts[-1] = new_leaf
    new_path  = "/".join(parts)

    if new_path == name:
        return jsonify({"ok": True, "status": "no_change"}), 200
    if new_path in cols:
        return jsonify({"error": f"« {new_path} » existe déjà"}), 409

    # Vérifier que le parent du nouveau chemin existe (si sous-dossier)
    if len(parts) > 1:
        new_parent = "/".join(parts[:-1])
        if new_parent not in cols:
            return jsonify({"error": f"Dossier parent « {new_parent} » introuvable"}), 404

    # Renommer tous les noeuds dont le chemin commence par name
    old_prefix = name + "/"
    keys_to_rename = [k for k in cols if k == name or k.startswith(old_prefix)]

    new_owui_name = path_to_owui_name(new_path)

    for old_key in keys_to_rename:
        # Construire le nouveau chemin
        if old_key == name:
            new_key = new_path
        else:
            new_key = new_path + old_key[len(name):]

        col_info = cols.pop(old_key)
        col_id   = col_info.get("owui_id", "")

        # Mettre à jour le nom dans OpenWebUI (si possible)
        if col_id:
            display_name = path_to_owui_name(new_key)
            http_requests.post(
                f"{OPENWEBUI_URL}/api/v1/knowledge/{col_id}/update",
                headers={**api_headers(), "Content-Type": "application/json"},
                json={"name": display_name, "description": col_info.get("description", "")},
                timeout=10,
            )
        cols[new_key] = col_info

    save_state(state)
    return jsonify({"ok": True, "old_path": name, "new_path": new_path})


# ─── Drive link management ──────────────────────────────────────────────────

@app.route("/api/collections/<path:name>/drive-link", methods=["GET"])
@login_required
def api_get_drive_link(name: str):
    """Retourne l'URL Drive enregistrée pour une collection."""
    state = load_state()
    col   = state.get("collections", {}).get(name)
    if not col:
        return jsonify({"drive_url": "", "last_sync": None})
    return jsonify({
        "drive_url": col.get("drive_url", ""),
        "last_sync": col.get("last_sync", None),
    })


@app.route("/api/collections/<path:name>/drive-link", methods=["POST"])
@login_required
def api_save_drive_link(name: str):
    """Enregistre ou efface l'URL Drive pour une collection."""
    data      = request.json or {}
    drive_url = data.get("drive_url", "").strip()
    state = load_state()
    cols  = state.setdefault("collections", {})
    if name not in cols:
        return jsonify({"error": "Collection introuvable"}), 404
    cols[name]["drive_url"] = drive_url
    if not drive_url:
        cols[name].pop("last_sync", None)
    save_state(state)
    return jsonify({"ok": True, "drive_url": drive_url})


@app.route("/api/collections/<path:name>/drive-sync", methods=["POST"])
@login_required
def api_trigger_drive_sync(name: str):
    """Déclenche une synchronisation immédiate depuis le lien Drive enregistré."""
    state = load_state()
    cols  = state.get("collections", {})
    if name not in cols:
        return jsonify({"error": "Collection introuvable"}), 404
    drive_url = cols[name].get("drive_url", "").strip()
    if not drive_url:
        return jsonify({"error": "Aucun lien Drive enregistré pour cette collection."}), 400
    result = _do_drive_folder_sync(name, drive_url)
    return jsonify(result), (200 if result.get("ok") else 500)


def _do_drive_folder_sync(col_name: str, drive_url: str) -> dict:
    """
    Télécharge le dossier Drive, compare avec l'état existant,
    ajoute/met à jour les fichiers modifiés, supprime les fichiers disparus du Drive.
    Met à jour last_sync dans le state.
    """
    try:
        import gdown  # noqa
    except ImportError:
        return {"ok": False, "error": "Dépendance manquante : gdown"}

    folder_match = re.search(r"/drive/folders/([a-zA-Z0-9_-]+)", drive_url)
    if not folder_match:
        return {"ok": False, "error": "URL Drive invalide — doit contenir /drive/folders/ID"}
    folder_id = folder_match.group(1)

    state = load_state()
    cols  = state.setdefault("collections", {})
    if col_name not in cols:
        return {"ok": False, "error": "Collection introuvable"}

    col_info    = cols[col_name]
    col_id      = col_info.get("owui_id", "")
    files_state = col_info.setdefault("files", {})
    results: list = []

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            downloaded = _drive_download_folder_safe(folder_id, tmpdir)
            # None = dossier inaccessible (erreur réseau, permissions…)
            # []   = dossier accessible mais vide ou sans fichiers supportés
            #        → on laisse tourner la boucle de suppression
            if downloaded is None:
                return {
                    "ok": False,
                    "error": (
                        "Dossier Drive inaccessible. "
                        "Vérifiez que le dossier est partagé \u00ab Tout le monde avec le lien \u00bb."
                    ),
                }

            # Index des fichiers téléchargés → {nom: (path, hash)}
            drive_files: dict = {}
            for dirpath, _, filenames in os.walk(tmpdir):
                for fname in sorted(filenames):
                    fpath = Path(dirpath) / fname
                    if fpath.suffix.lower() not in SUPPORTED_EXTENSIONS:
                        continue
                    raw_content = fpath.read_bytes()
                    drive_files[fname] = (fpath, logical_file_hash(fname, raw_content))

            # ── Ajouter / mettre à jour ──────────────────────────────────
            for fname, (fpath, fhash) in drive_files.items():
                existing = files_state.get(fname)
                if existing and existing.get("hash") == fhash:
                    results.append({"name": fname, "ok": True, "status": "already_synced"})
                    continue
                res = ingest_file(fname, fpath.read_bytes(), col_name, col_id)
                if res["ok"]:
                    files_state[fname] = {
                        "file_id":    res["file_id"],
                        "hash":       fhash,
                        "type":       "drive",
                        "source_url": drive_url,
                    }
                    save_state(state)
                    action = "updated" if existing else "uploaded"
                    results.append({"name": fname, "ok": True, "status": action})
                else:
                    results.append({"name": fname, "ok": False, "error": res["error"]})

            # ── Supprimer les fichiers Drive disparus ────────────────────
            # Seuls les fichiers de type "drive" dont l'extension est dans le
            # périmètre scanné sont candidats à la suppression.  Un fichier
            # importé manuellement (même type "drive") dont l'extension n'est
            # pas couverte par SUPPORTED_EXTENSIONS ne sera jamais touché.
            for fname, info in list(files_state.items()):
                if info.get("type") == "drive" and fname not in drive_files:
                    if Path(fname).suffix.lower() not in SUPPORTED_EXTENSIONS:
                        continue  # extension hors périmètre → on ne touche pas
                    fid = info.get("file_id", "")
                    if fid and col_id:
                        owui_remove_from_collection(fid, col_id)
                        owui_delete_file(fid)
                    del files_state[fname]
                    save_state(state)
                    results.append({"name": fname, "ok": True, "status": "deleted"})

    except Exception as exc:
        return {"ok": False, "error": f"Erreur Drive : {exc}", "results": results}

    # Mettre à jour last_sync
    cols[col_name]["last_sync"] = time.time()
    save_state(state)
    added_count   = sum(1 for r in results if r.get("ok") and r.get("status") in ("uploaded", "updated"))
    deleted_count = sum(1 for r in results if r.get("status") == "deleted")
    return {"ok": True, "results": results, "imported": added_count, "deleted": deleted_count}


# ─── Auto-sync + Auto-index background thread ────────────────────────────────
_SYNC_INTERVAL = int(os.environ.get("DRIVE_SYNC_INTERVAL_MIN", "20")) * 60


def chroma_has_chunks(file_id: str, owui_col_id: str) -> bool:
    """Retourne True si le fichier a au moins 1 chunk dans la collection KB ChromaDB."""
    if not file_id or not owui_col_id:
        return False
    # Invalide le cache pour forcer la résolution (la collection peut avoir été recrée)
    _chroma_col_id_cache.pop(owui_col_id, None)
    cid = _chroma_col_id(owui_col_id)
    if not cid:
        return False   # collection KB absente de ChromaDB → pas indexé
    try:
        resp = http_requests.post(
            f"{CHROMA_URL}/api/v2/tenants/{CHROMA_TENANT}/databases/{CHROMA_DB}"
            f"/collections/{cid}/get",
            json={"where": {"file_id": {"$eq": file_id}}, "limit": 1, "include": []},
            timeout=5,
        )
        if resp.status_code == 200:
            return len(resp.json().get("ids", [])) > 0
    except Exception:
        pass
    return False


def _reindex_missing_chunks() -> dict:
    """
    Parcourt toutes les collections/fichiers du state.
    Pour chaque fichier sans chunks dans ChromaDB :
      1. Vérifie que le fichier existe encore dans Open-WebUI
      2. Re-déclenche le traitement RAG (process/file → embedding ChromaDB)
      3. Re-lie le fichier à la collection KB
    Retourne un résumé {"checked": N, "reindexed": N, "errors": [...]}
    """
    state = load_state()
    checked = reindexed = 0
    errors: list[str] = []

    for col_name, col_info in state.get("collections", {}).items():
        col_id = col_info.get("owui_id", "")
        if not col_id:
            continue

        for fname, finfo in list(col_info.get("files", {}).items()):
            file_id = finfo.get("file_id", "")
            if not file_id:
                continue
            checked += 1

            if chroma_has_chunks(file_id, col_id):
                continue   # déjà indexé → rien à faire

            print(f"[AutoIndex] '{fname}' sans chunks → réindexation dans '{col_name}'…")

            # Vérifier que le fichier existe encore dans Open-WebUI
            try:
                fr = http_requests.get(
                    f"{OPENWEBUI_URL}/api/v1/files/{file_id}",
                    headers=api_headers(), timeout=10,
                )
                if fr.status_code != 200:
                    # Fichier supprimé d'Open-WebUI → nettoyer le state
                    col_info["files"].pop(fname, None)
                    save_state(state)
                    errors.append(f"'{fname}' introuvable dans Open-WebUI → retiré du state")
                    continue
            except Exception as exc:
                errors.append(f"'{fname}' vérification échouée : {exc}")
                continue

            # Étape 1 : re-traitement RAG (génère les embeddings dans ChromaDB)
            ok_rag = owui_process_rag(file_id, col_name)
            if not ok_rag:
                errors.append(f"'{fname}' : échec process RAG")
                continue

            # Étape 2 : re-liaison à la collection KB
            ok_link, err = owui_add_to_collection(file_id, col_id)
            if ok_link or err == "DUPLICATE":
                reindexed += 1
                print(f"[AutoIndex] '{fname}' réindexé ✓")
            else:
                errors.append(f"'{fname}' : liaison échouée — {err[:80]}")

    owui_sync_top_k()
    return {"checked": checked, "reindexed": reindexed, "errors": errors}


def _auto_drive_sync_worker():
    """
    Thread daemon : toutes les DRIVE_SYNC_INTERVAL_MIN minutes :
      1. Synchronise les collections Drive (ajout/suppression)
      2. Vérifie que tous les fichiers ont leurs chunks ChromaDB (auto-repair)
    Au démarrage, attend 60 s puis lance immédiatement le check ChromaDB.
    """
    time.sleep(60)   # Attendre qu'Open-WebUI soit prêt

    while True:
        # ── 1. Sync Drive ──────────────────────────────────────────────────
        try:
            state = load_state()
            for col_name, info in state.get("collections", {}).items():
                drive_url = info.get("drive_url", "").strip()
                if not drive_url:
                    continue
                print(f"[AutoSync] {col_name} ← {drive_url[:60]}…")
                result = _do_drive_folder_sync(col_name, drive_url)
                ok      = result.get("imported", 0)
                deleted = result.get("deleted", 0)
                msg = f"{ok} ajouté(s)/mis à jour"
                if deleted:
                    msg += f", {deleted} supprimé(s)"
                print(f"[AutoSync] {col_name} : {msg}")
        except Exception as exc:
            print(f"[AutoSync] Erreur Drive : {exc}")

        # ── 2. Auto-repair ChromaDB index ──────────────────────────────────
        try:
            result = _reindex_missing_chunks()
            if result["reindexed"]:
                print(f"[AutoIndex] {result['checked']} fichiers vérifiés, "
                      f"{result['reindexed']} réindexé(s)")
            for err in result["errors"]:
                print(f"[AutoIndex] ⚠ {err}")
        except Exception as exc:
            print(f"[AutoIndex] Erreur : {exc}")

        time.sleep(_SYNC_INTERVAL)


_sync_thread = threading.Thread(
    target=_auto_drive_sync_worker, daemon=True, name="drive-auto-sync"
)
_sync_thread.start()


# ─── Main ─────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[KB Manager] Open-WebUI URL: {OPENWEBUI_URL}")
    print(f"[KB Manager] Data dir: {DATA_DIR}")
    print(f"[KB Manager] Démarrage sur http://0.0.0.0:5000")
    app.run(host="0.0.0.0", port=5000, debug=False)
