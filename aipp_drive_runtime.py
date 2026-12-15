import io
import os
import re
import zipfile
import xml.etree.ElementTree as ET
import base64
import copy
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from project_intelligence import analyze_documents, build_project_boot_structure_review_proposal
from project_intelligence_ai import analyze_with_ai

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

DRIVE_API = "https://www.googleapis.com/drive/v3"
PROJECT_BOOT = "PROJECT_BOOT.md"
AUTHORITY_LOG = "AUTHORITY_LOG.md"
SESSION_STATE = "AIPP_SESSION_STATE.json"
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
GOOGLE_SHEET_MIME = "application/vnd.google-apps.spreadsheet"
GOOGLE_SLIDES_MIME = "application/vnd.google-apps.presentation"
FOLDER_MIME = "application/vnd.google-apps.folder"
PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
ZIP_MIME = "application/zip"
TEXT_MIME_TYPES = {
    "text/html",
    "text/plain", "text/markdown", "text/x-markdown", "text/csv",
    "text/x-python", "text/x-script.python", "application/x-python-code",
    "text/javascript", "application/javascript", "text/typescript",
    "application/json", "application/xml", "application/x-yaml", "text/yaml",
}
ZIP_TEXT_EXTENSIONS = {".md", ".markdown", ".txt", ".json", ".yaml", ".yml", ".csv", ".xml", ".py", ".js", ".ts", ".toml"}
TASK_ID_RE = re.compile(r"\bTASK[-_ ]?\d+\b", re.IGNORECASE)
NON_TASK_CANDIDATE_SOURCES = {AUTHORITY_LOG, "AIPP.md", SESSION_STATE}


def _request(url, method="GET", data=None, token=None, content_type=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if content_type:
        headers["Content-Type"] = content_type
    with urlopen(Request(url, data=data, headers=headers, method=method), timeout=12) as response:
        return response.read()


def get_credentials():
    import json
    raw = os.environ.get("GDRIVE_CREDENTIALS", "").strip()
    if not raw:
        raise RuntimeError("HALT: GDRIVE_CREDENTIALS is empty")
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            client_id = data.get("client_id") or data.get("installed", {}).get("client_id") or data.get("web", {}).get("client_id")
            client_secret = data.get("client_secret") or data.get("installed", {}).get("client_secret") or data.get("web", {}).get("client_secret")
            client_id = client_id.strip() if isinstance(client_id, str) else client_id
            client_secret = client_secret.strip() if isinstance(client_secret, str) else client_secret
            if client_id and client_secret:
                return client_id, client_secret
    except json.JSONDecodeError:
        pass
    parts = raw.replace(";", " ").split()
    if len(parts) >= 2:
        return parts[0], parts[1]
    raise RuntimeError("HALT: GDRIVE_CREDENTIALS must contain Client ID and Client Secret")


def get_access_token():
    import json
    client_id, client_secret = get_credentials()
    refresh_token = os.environ.get("GCP_REFRESH_TOKEN", "").strip()
    if not refresh_token:
        raise RuntimeError("HALT: GCP_REFRESH_TOKEN is empty")
    payload = urlencode({"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token, "grant_type": "refresh_token"}).encode()
    try:
        result = json.loads(_request("https://oauth2.googleapis.com/token", "POST", payload, content_type="application/x-www-form-urlencoded"))
    except HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")
            parsed = json.loads(detail)
            error_code = parsed.get("error", "unknown")
            error_description = parsed.get("error_description", "")
        except Exception:
            error_code = "unknown"
            error_description = ""
        print(
            f"GOOGLE_OAUTH_TOKEN_ERROR http={exc.code} error={error_code} "
            f"description={error_description}",
            flush=True,
        )
        raise RuntimeError(
            f"HALT: Google OAuth token exchange failed http={exc.code} "
            f"error={error_code} description={error_description}"
        ) from exc
    if "access_token" not in result:
        raise RuntimeError("HALT: Google OAuth did not return an access token")
    return result["access_token"]


def list_workspace_children(token, folder_id):
    import json
    query = f"'{folder_id}' in parents and trashed=false"
    fields = "files(id,name,mimeType,size,modifiedTime,version,md5Checksum,parents,capabilities(canDownload)),nextPageToken"
    files, page_token = [], None
    while True:
        params_data = {"q": query, "fields": fields, "pageSize": 1000, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true", "orderBy": "modifiedTime desc"}
        if page_token:
            params_data["pageToken"] = page_token
        result = json.loads(_request(f"{DRIVE_API}/files?{urlencode(params_data)}", token=token))
        files.extend(result.get("files", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            return files


def list_workspace_tree(token, root_folder_id):
    discovered, visited, pending = [], set(), [root_folder_id]
    while pending:
        folder_id = pending.pop()
        if folder_id in visited:
            continue
        visited.add(folder_id)
        children = list_workspace_children(token, folder_id)
        discovered.extend(children)
        pending.extend(child["id"] for child in children if child.get("mimeType") == FOLDER_MIME)
    print(f"DRIVE_TREE_DISCOVERY folders={len(visited)} files={len(discovered)}")
    return discovered



SENSITIVE_NAME_RE = re.compile(
    r"(credential|secret|token|oauth|private.?key|service.?account|password|\.env)",
    re.IGNORECASE,
)


def list_workspace_inventory(token, root_folder_id):
    """Return Drive metadata only; never download or export file contents."""
    discovered = list_workspace_tree(token, root_folder_id)
    by_id = {item.get("id"): item for item in discovered if item.get("id")}
    folder_paths = {root_folder_id: ""}
    records = []

    def path_for(item):
        item_id = item.get("id")
        if item_id in folder_paths:
            return folder_paths[item_id]
        parents = item.get("parents") or []
        parent_id = parents[0] if parents else root_folder_id
        parent = by_id.get(parent_id)
        parent_path = path_for(parent) if parent else ""
        name = str(item.get("name") or "(unnamed)")
        result = f"{parent_path}/{name}".strip("/")
        if item.get("mimeType") == FOLDER_MIME and item_id:
            folder_paths[item_id] = result
        return result

    for item in discovered:
        name = str(item.get("name") or "(unnamed)")
        mime = item.get("mimeType", "")
        records.append({
            "id": item.get("id"),
            "name": name,
            "path": path_for(item),
            "mime_type": mime,
            "size_bytes": int(item["size"]) if str(item.get("size", "")).isdigit() else None,
            "modified_time": item.get("modifiedTime"),
            "item_type": "folder" if mime == FOLDER_MIME else "file",
            "sensitive_name_warning": bool(SENSITIVE_NAME_RE.search(name)),
        })

    records.sort(key=lambda item: (item["path"].casefold(), item["id"] or ""))
    return {
        "root_folder_id": root_folder_id,
        "total_items": len(records),
        "folder_count": sum(item["item_type"] == "folder" for item in records),
        "file_count": sum(item["item_type"] == "file" for item in records),
        "sensitive_name_warning_count": sum(item["sensitive_name_warning"] for item in records),
        "items": records,
    }


def find_project_boot(token, folder_id, files=None):
    all_files = files if files is not None else list_workspace_tree(token, folder_id)
    files = [file_info for file_info in all_files if file_info.get("name") == PROJECT_BOOT]
    if not files:
        suspects = [{"name": f.get("name"), "mimeType": f.get("mimeType"), "id": f.get("id"), "parents": f.get("parents", [])} for f in all_files if "project" in f.get("name", "").lower() or "boot" in f.get("name", "").lower()]
        print(f"DRIVE_PROJECT_BOOT_MISSING expected={PROJECT_BOOT} suspects={suspects}")
        return None
    if len(files) > 1:
        ids = ",".join(file_info.get("id", "") for file_info in files)
        raise RuntimeError(f"HALT: multiple {PROJECT_BOOT} files found in configured Drive workspace: {ids}")
    file_info = files[0]
    print(f"DRIVE_PROJECT_BOOT_FOUND id={file_info.get('id')} mimeType={file_info.get('mimeType')} modifiedTime={file_info.get('modifiedTime')}")
    return file_info


def find_session_state(token, folder_id):
    all_files = list_workspace_tree(token, folder_id)
    files = [file_info for file_info in all_files if file_info.get("name") == SESSION_STATE]
    if len(files) > 1:
        ids = ",".join(file_info.get("id", "") for file_info in files)
        raise RuntimeError(f"HALT: multiple {SESSION_STATE} files found in configured Drive workspace: {ids}")
    return files[0] if files else None


def read_session_state(token, folder_id):
    info = find_session_state(token, folder_id)
    if not info:
        return None
    raw = read_file_text(token, info)
    if not raw:
        return None
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        return None


def write_session_state(token, folder_id, state):
    content = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    info = find_session_state(token, folder_id)
    if info:
        endpoint = f"https://www.googleapis.com/upload/drive/v3/files/{info.get('id')}?{urlencode({'uploadType': 'media', 'supportsAllDrives': 'true'})}"
        _request(endpoint, method="PATCH", data=content.encode("utf-8"), token=token, content_type="application/json")
        return
    metadata = json.dumps({"name": SESSION_STATE, "parents": [folder_id], "mimeType": "application/json"}).encode("utf-8")
    created = json.loads(_request(f"{DRIVE_API}/files?{urlencode({'supportsAllDrives': 'true'})}", method="POST", data=metadata, token=token, content_type="application/json"))
    endpoint = f"https://www.googleapis.com/upload/drive/v3/files/{created['id']}?{urlencode({'uploadType': 'media', 'supportsAllDrives': 'true'})}"
    _request(endpoint, method="PATCH", data=content.encode("utf-8"), token=token, content_type="application/json")


def find_authority_log(token, folder_id, files=None):
    all_files = files if files is not None else list_workspace_tree(token, folder_id)
    files = [file_info for file_info in all_files if file_info.get("name") == AUTHORITY_LOG]
    if not files:
        print(f"DRIVE_AUTHORITY_LOG_MISSING expected={AUTHORITY_LOG}")
        return None
    if len(files) > 1:
        ids = ",".join(file_info.get("id", "") for file_info in files)
        raise RuntimeError(f"HALT: multiple {AUTHORITY_LOG} files found in configured Drive workspace: {ids}")
    file_info = files[0]
    print(f"DRIVE_AUTHORITY_LOG_FOUND id={file_info.get('id')} mimeType={file_info.get('mimeType')} modifiedTime={file_info.get('modifiedTime')}")
    return file_info


def write_authority_approval(token, folder_id, task, timestamp, approver, signature):
    """Persist an externally signed human approval in the canonical Drive Authority Log."""
    from aipp_authority import parse_authority_log_text, proposal_id
    if not approver or not signature:
        raise RuntimeError("HALT: signed human approval is required")
    pid = proposal_id(task)
    info = find_authority_log(token, folder_id)
    header = (
        "# AUTHORITY_LOG\n\n"
        "| Proposal ID | Task ID | Decision | Timestamp | Approver | Signature |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
    )
    if info:
        current = read_file_text(token, info) or ""
        if any(row.get("proposal_id") == pid and row.get("task_id") == task.get("id")
               and row.get("decision") == "APPROVED" for row in parse_authority_log_text(current)):
            return current
        content = current.rstrip() + ("\n" if current.strip() else header)
    else:
        metadata = json.dumps({"name": AUTHORITY_LOG, "parents": [folder_id], "mimeType": "text/markdown"}).encode("utf-8")
        created = json.loads(_request(f"{DRIVE_API}/files?{urlencode({'supportsAllDrives': 'true'})}", method="POST", data=metadata, token=token, content_type="application/json"))
        info = {"id": created["id"]}
        content = header.rstrip() + "\n"
    content += f"| {pid} | {task.get('id')} | APPROVED | {timestamp} | {approver} | {signature} |\n"
    endpoint = f"https://www.googleapis.com/upload/drive/v3/files/{info.get('id')}?{urlencode({'uploadType': 'media', 'supportsAllDrives': 'true'})}"
    _request(endpoint, method="PATCH", data=content.encode("utf-8"), token=token, content_type="text/markdown")
    return content


def write_completion_approval(token, folder_id, task, timestamp, approver, signature):
    """Persist an externally signed human completion decision in the canonical Drive Authority Log."""
    from aipp_authority import parse_authority_log_text
    pid = task.get("proposal_id")
    task_id = task.get("id")
    if not pid or not task_id or str(task.get("status", "")).upper() != "VERIFIED":
        raise RuntimeError("HALT: completion approval requires a verified task and its original proposal ID")
    if not approver or not signature:
        raise RuntimeError("HALT: signed completion approval is required")
    info = find_authority_log(token, folder_id)
    header = (
        "# AUTHORITY_LOG\n\n"
        "| Proposal ID | Task ID | Decision | Timestamp | Approver | Signature |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- |\n"
    )
    if info:
        current = read_file_text(token, info) or ""
        if any(row.get("proposal_id") == pid and row.get("task_id") == task_id
               and row.get("decision") == "COMPLETED" for row in parse_authority_log_text(current)):
            return current
        content = current.rstrip() + ("\n" if current.strip() else header)
    else:
        metadata = json.dumps({"name": AUTHORITY_LOG, "parents": [folder_id], "mimeType": "text/markdown"}).encode("utf-8")
        created = json.loads(_request(f"{DRIVE_API}/files?{urlencode({'supportsAllDrives': 'true'})}", method="POST", data=metadata, token=token, content_type="application/json"))
        info = {"id": created["id"]}
        content = header.rstrip() + "\n"
    content += f"| {pid} | {task_id} | COMPLETED | {timestamp} | {approver} | {signature} |\n"
    endpoint = f"https://www.googleapis.com/upload/drive/v3/files/{info.get('id')}?{urlencode({'uploadType': 'media', 'supportsAllDrives': 'true'})}"
    _request(endpoint, method="PATCH", data=content.encode("utf-8"), token=token, content_type="text/markdown")
    return content


def _download_binary(token, file_id):
    endpoint = f"{DRIVE_API}/files/{file_id}?{urlencode({'alt': 'media', 'supportsAllDrives': 'true'})}"
    return _request(endpoint, token=token)


def _read_pdf(raw):
    # Avoid letting unusually large or complex PDFs exhaust the small runtime.
    if PdfReader is None or len(raw) > 8 * 1024 * 1024:
        return None
    try:
        reader = PdfReader(io.BytesIO(raw), strict=False)
        if len(reader.pages) > 40:
            return None
        chunks = []
        for page in reader.pages:
            try:
                page_text = page.extract_text() or ""
            except Exception:
                continue
            chunks.append(page_text[:100_000])
        return "\n".join(chunks)[:1_000_000]
    except Exception:
        return None


def _read_docx(raw):
    """Extract plain text from a bounded DOCX archive without extra dependencies."""
    if len(raw) > 8 * 1024 * 1024:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > 4 * 1024 * 1024:
                return None
            root = ET.fromstring(archive.read(info))
        namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs = []
        for paragraph in root.iter(namespace + "p"):
            parts = []
            for node in paragraph.iter():
                if node.tag == namespace + "t":
                    parts.append(node.text or "")
                elif node.tag == namespace + "tab":
                    parts.append(chr(9))
                elif node.tag == namespace + "br":
                    parts.append(chr(10))
            value = "".join(parts).strip()
            if value:
                paragraphs.append(value)
        return chr(10).join(paragraphs) if paragraphs else None
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError):
        return None


def _read_zip(raw):
    try:
        chunks = []
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for info in archive.infolist():
                # Archives can contain credentials even when the outer ZIP name looks harmless.
                if (
                    info.is_dir()
                    or SENSITIVE_NAME_RE.search(Path(info.filename).name)
                    or Path(info.filename).suffix.lower() not in ZIP_TEXT_EXTENSIONS
                    or info.file_size > 2_000_000
                ):
                    continue
                try:
                    chunks.append(f"\n--- {info.filename} ---\n{archive.read(info).decode('utf-8-sig', errors='replace')}")
                except Exception:
                    continue
        return "".join(chunks) if chunks else None
    except (zipfile.BadZipFile, OSError):
        return None


def read_file_text(token, file_info):
    file_id, mime = file_info["id"], file_info.get("mimeType")
    # Enforce sensitive-name exclusion before any Drive download or export.
    file_name = str(file_info.get("name") or "")
    if SENSITIVE_NAME_RE.search(file_name):
        print(f"DRIVE_FILE_CONTENT_SKIPPED reason=sensitive_filename name={file_name!r}", flush=True)
        return None
    if mime == FOLDER_MIME:
        return None
    if mime in {GOOGLE_DOC_MIME, GOOGLE_SLIDES_MIME}:
        endpoint = f"{DRIVE_API}/files/{file_id}/export?{urlencode({'mimeType': 'text/plain', 'supportsAllDrives': 'true'})}"
        try:
            return _request(endpoint, token=token).decode("utf-8-sig", errors="replace")
        except (HTTPError, URLError, TimeoutError):
            return None
    if mime == GOOGLE_SHEET_MIME:
        endpoint = f"{DRIVE_API}/files/{file_id}/export?{urlencode({'mimeType': 'text/csv', 'supportsAllDrives': 'true'})}"
        try:
            return _request(endpoint, token=token).decode("utf-8-sig", errors="replace")
        except HTTPError:
            return None
    if mime in TEXT_MIME_TYPES:
        try:
            return _download_binary(token, file_id).decode("utf-8-sig", errors="replace")
        except (HTTPError, URLError, TimeoutError, UnicodeDecodeError):
            return None
    if mime == PDF_MIME:
        # Skip oversized PDFs before downloading them into the limited runtime.
        try:
            declared_size = int(file_info.get("size") or 0)
            if declared_size > 8 * 1024 * 1024:
                return None
            return _read_pdf(_download_binary(token, file_id))
        except (HTTPError, URLError, TimeoutError, ValueError):
            return None
    if mime == DOCX_MIME:
        try:
            return _read_docx(_download_binary(token, file_id))
        except (HTTPError, URLError, TimeoutError):
            return None
    if mime == ZIP_MIME:
        try:
            return _read_zip(_download_binary(token, file_info["id"]))
        except HTTPError:
            return None
    return None



def project_boot_safe_diagnostics(text):
    """Return parser-compatibility signals without exposing canonical file content."""
    lines = str(text or "").splitlines()
    return {
        "line_count": len(lines),
        "character_count": len(str(text or "")),
        "project_heading": any(line.startswith("# PROJECT_BOOT:") for line in lines),
        "workspace_status_field": any("**Workspace Status:**" in line for line in lines),
        "active_state_field": any("**Active State:**" in line for line in lines),
        "task_table_rows": sum(
            1 for line in lines
            if line.lstrip().startswith("|")
            and len([cell for cell in line.strip().strip("|").split("|")]) >= 4
        ),
    }

def log_project_boot_safe_diagnostics(text):
    """Log only structural booleans/counts; never log canonical content."""
    result = project_boot_safe_diagnostics(text)
    print(
        "DRIVE_PROJECT_BOOT_STRUCTURE "
        + " ".join(f"{key}={value}" for key, value in result.items()),
        flush=True,
    )
    return result

def _publish_env_value(name, value, label, missing_message):
    """Publish an ephemeral Actions variable and mask its value in job logs."""
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    env_file = os.environ.get("GITHUB_ENV")
    if not env_file:
        raise RuntimeError(missing_message)
    # GITHUB_ENV values are available to later steps. Mask them first because
    # Actions may print step environments in logs, and this repository is public.
    print(f"::add-mask::{encoded}", flush=True)
    with open(env_file, "a", encoding="utf-8") as handle:
        handle.write(f"{name}={encoded}\n")
    print(f"{label}_PUBLISHED transport=GITHUB_ENV storage=ephemeral", flush=True)


def publish_boot_to_runtime_env(text):
    """Pass canonical Drive content through the ephemeral Actions environment."""
    _publish_env_value(
        "AIPP_PROJECT_BOOT_B64", text, "DRIVE_CANONICAL_STATE",
        "HALT: GITHUB_ENV is unavailable; refusing to materialize PROJECT_BOOT.md on disk",
    )


def publish_authority_to_runtime_env(text):
    """Pass canonical human authority decisions through ephemeral Actions transport."""
    _publish_env_value(
        "AIPP_AUTHORITY_LOG_B64", text, "DRIVE_AUTHORITY",
        "HALT: GITHUB_ENV is unavailable; refusing to materialize AUTHORITY_LOG.md on disk",
    )


def publish_task_candidates_to_runtime_env(candidates):
    """Pass discovered task metadata through the masked ephemeral Actions environment."""
    value = json.dumps(candidates, ensure_ascii=False, separators=(",", ":"))
    _publish_env_value(
        "AIPP_DISCOVERED_TASKS_B64", value, "DRIVE_TASK_CANDIDATES",
        "HALT: GITHUB_ENV is unavailable; refusing to materialize discovered Drive tasks on disk",
    )


def publish_project_intelligence_to_runtime_env(intelligence):
    """Pass validated project findings/proposals through masked ephemeral Actions transport."""
    value = json.dumps(intelligence, ensure_ascii=False, separators=(",", ":"))
    _publish_env_value(
        "AIPP_PROJECT_INTELLIGENCE_B64", value, "DRIVE_PROJECT_INTELLIGENCE",
        "HALT: GITHUB_ENV is unavailable; refusing to persist project intelligence",
    )


def _drive_metadata_signature(file_info):
    """Stable metadata fingerprint; never includes downloaded document content."""
    fields = (
        "id", "name", "mimeType", "size", "modifiedTime", "version",
        "md5Checksum", "parents", "capabilities",
    )
    return json.dumps(
        {key: file_info.get(key) for key in fields},
        sort_keys=True,
        ensure_ascii=False,
    )


MAX_DOCUMENT_CACHE_BYTES = 24 * 1024 * 1024


def discover_task_candidates(
    token,
    folder_id,
    include_documents=False,
    files=None,
    workspace_cache=None,
):
    """Discover a Drive tree and reuse unchanged document text in process RAM only."""
    files = files if files is not None else list_workspace_tree(token, folder_id)
    candidates, readable, unreadable, scanned_files = [], 0, 0, 0
    documents = []
    scanned_items = []
    mime_counts = {}

    inventory = {
        item.get("id"): _drive_metadata_signature(item)
        for item in files if item.get("id")
    }
    previous_inventory = (
        workspace_cache.get("inventory", {})
        if isinstance(workspace_cache, dict) else {}
    )
    inventory_initialized = bool(
        isinstance(workspace_cache, dict)
        and workspace_cache.get("inventory_initialized")
    )
    current_ids = set(inventory)
    previous_ids = set(previous_inventory)
    files_added = len(current_ids - previous_ids) if inventory_initialized else len(current_ids)
    files_removed = len(previous_ids - current_ids) if inventory_initialized else 0
    files_changed = (
        sum(
            1 for item_id in current_ids & previous_ids
            if inventory[item_id] != previous_inventory[item_id]
        )
        if inventory_initialized else 0
    )

    document_cache = (
        workspace_cache.setdefault("documents", {})
        if isinstance(workspace_cache, dict) else None
    )
    if document_cache is not None:
        for stale_id in list(document_cache):
            if stale_id not in current_ids:
                document_cache.pop(stale_id, None)

    # Keep concurrency low because PDF parsing is memory-intensive on the free runtime.
    # Cached documents are reused without downloading or exporting their contents.
    file_texts = [None] * len(files)
    total_documents = sum(1 for item in files if item.get("mimeType") != FOLDER_MIME)
    completed_documents = 0
    documents_reused = 0
    documents_reread = 0
    documents_policy_skipped = 0

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {}
        for index, item in enumerate(files):
            if item.get("mimeType") == FOLDER_MIME:
                continue
            file_id = item.get("id")
            signature = _drive_metadata_signature(item)
            cached = document_cache.get(file_id) if document_cache is not None and file_id else None
            if (
                isinstance(cached, dict)
                and cached.get("signature") == signature
                and (cached.get("text") is not None or cached.get("skipped") is True)
            ):
                file_texts[index] = cached.get("text")
                if cached.get("skipped") is True:
                    documents_policy_skipped += 1
                    source = "POLICY_CACHE"
                else:
                    documents_reused += 1
                    source = "CACHE"
                completed_documents += 1
                print(
                    f"DRIVE_READ_PROGRESS completed={completed_documents} "
                    f"total={total_documents} name={item.get('name', '')!r} "
                    f"readable={file_texts[index] is not None} source={source}",
                    flush=True,
                )
                continue
            if SENSITIVE_NAME_RE.search(str(item.get("name") or "")):
                file_texts[index] = None
                documents_policy_skipped += 1
                completed_documents += 1
                if document_cache is not None and file_id:
                    document_cache[file_id] = {
                        "signature": signature, "text": None, "skipped": True, "size_bytes": 0,
                    }
                print(
                    f"DRIVE_READ_PROGRESS completed={completed_documents} "
                    f"total={total_documents} name={item.get('name', '')!r} "
                    "readable=False source=POLICY",
                    flush=True,
                )
                continue
            documents_reread += 1
            futures[pool.submit(read_file_text, token, item)] = (index, item, signature)

        for future in as_completed(futures):
            index, item, signature = futures[future]
            try:
                file_texts[index] = future.result()
            except Exception as exc:
                print(
                    f"DRIVE_FILE_READ_ERROR name={item.get('name', '')!r} "
                    f"type={type(exc).__name__} message={str(exc)[:200]}",
                    flush=True,
                )
                file_texts[index] = None
            text = file_texts[index]
            file_id = item.get("id")
            if text is not None and document_cache is not None and file_id:
                document_cache[file_id] = {
                    "signature": signature,
                    "text": text,
                    "size_bytes": len(text.encode("utf-8")),
                }
            completed_documents += 1
            print(
                f"DRIVE_READ_PROGRESS completed={completed_documents} "
                f"total={total_documents} name={item.get('name', '')!r} "
                f"readable={text is not None} source=DRIVE",
                flush=True,
            )

    if isinstance(workspace_cache, dict):
        workspace_cache["inventory"] = inventory
        workspace_cache["inventory_initialized"] = True

    # Bound retained raw text. The cache is ephemeral RAM, never a disk/Drive artifact.
    if document_cache is not None:
        cache_bytes = sum(
            int(value.get("size_bytes", 0))
            for value in document_cache.values()
            if isinstance(value, dict)
        )
        while cache_bytes > MAX_DOCUMENT_CACHE_BYTES and document_cache:
            oldest_id = next(iter(document_cache))
            evicted = document_cache.pop(oldest_id)
            cache_bytes -= int(evicted.get("size_bytes", 0)) if isinstance(evicted, dict) else 0
        if cache_bytes > 0:
            print(
                f"DRIVE_READ_CACHE retained_bytes={cache_bytes} "
                f"limit_bytes={MAX_DOCUMENT_CACHE_BYTES}",
                flush=True,
            )

    for file_info, text in zip(files, file_texts):
        mime = file_info.get("mimeType", "")
        mime_counts[mime] = mime_counts.get(mime, 0) + 1
        if mime == FOLDER_MIME:
            continue
        scanned_files += 1
        readable_flag = text is not None
        if readable_flag:
            readable += 1
            documents.append({
                "id": file_info.get("id"),
                "name": file_info.get("name"),
                "mimeType": mime,
                "modifiedTime": file_info.get("modifiedTime"),
                "text": text,
            })
        else:
            unreadable += 1
        scanned_items.append({
            "id": file_info.get("id"),
            "name": file_info.get("name"),
            "mimeType": mime,
            "readable": readable_flag,
            "analyzed": False,
            "modifiedTime": file_info.get("modifiedTime"),
        })
        haystack = f"{file_info.get('name', '')}\n{text or ''}"
        ids = [] if file_info.get("name") in NON_TASK_CANDIDATE_SOURCES else sorted(
            {m.upper().replace("_", "-").replace(" ", "-") for m in TASK_ID_RE.findall(haystack)}
        )
        completed_ids = set()
        if text:
            for task_id in ids:
                escaped = re.escape(task_id)
                if re.search(
                    rf"{escaped}.*?(?:status|Status).*?(?:COMPLETED|completed)",
                    text,
                    re.IGNORECASE | re.DOTALL,
                ):
                    completed_ids.add(task_id)
        active_ids = [task_id for task_id in ids if task_id not in completed_ids]
        print(
            f"DRIVE_FILE name={file_info.get('name', '')!r} mime={mime} "
            f"readable={readable_flag} task_ids={ids} completed_task_ids={sorted(completed_ids)}",
            flush=True,
        )
        if active_ids:
            candidates.append({
                "id": file_info["id"],
                "name": file_info.get("name"),
                "mimeType": mime,
                "task_ids": active_ids,
                "parents": file_info.get("parents", []),
            })
    mime_summary = ",".join(f"{key}:{value}" for key, value in sorted(mime_counts.items()))
    folder_count = sum(1 for file_info in files if file_info.get("mimeType") == FOLDER_MIME)
    discovery_state = (
        "FROZEN" if inventory_initialized and not (files_added or files_removed or files_changed)
        else ("INITIALIZED" if not inventory_initialized else "UPDATED")
    )
    document_read_state = "FROZEN" if documents_reread == 0 else "UPDATED"
    scan_summary = {
        "files_scanned": scanned_files,
        "documents_read": readable,
        "documents_unreadable": unreadable,
        "documents_reused": documents_reused,
        "documents_reread": documents_reread,
        "documents_policy_skipped": documents_policy_skipped,
        "discovery_state": discovery_state,
        "document_read_state": document_read_state,
        "files_added": files_added,
        "files_removed": files_removed,
        "files_changed": files_changed,
        "folders_scanned": folder_count,
        "task_candidates": len(candidates),
        "mime_types": mime_counts,
        "files": scanned_items,
    }
    print(
        f"DRIVE_DISCOVERY files={scanned_files} readable={readable} "
        f"unreadable={unreadable} reused={documents_reused} reread={documents_reread} "
        f"discovery={discovery_state} reading={document_read_state} "
        f"task_candidates={len(candidates)} folders={folder_count} mime_types={mime_summary}",
        flush=True,
    )
    return (candidates, documents, scan_summary) if include_documents else candidates

def reconcile_discovered_tasks(state, candidates):
    result = copy.deepcopy(state)
    lifecycle = result.setdefault("task_lifecycle", {})
    for status in ("NOW", "DEFERRED", "BLOCKED", "FUTURE", "REFERENCE", "COMPLETED"):
        lifecycle.setdefault(status, None if status == "NOW" else [])
    result.setdefault("authority_gate", {})
    existing_ids = set()
    for status in ("DEFERRED", "BLOCKED", "FUTURE", "REFERENCE", "COMPLETED"):
        for task in lifecycle.get(status) or []:
            if isinstance(task, dict) and task.get("id"):
                existing_ids.add(task["id"])
    now_task = lifecycle.get("NOW")
    if isinstance(now_task, dict) and now_task.get("id"):
        existing_ids.add(now_task["id"])
    for candidate in candidates or []:
        for task_id in candidate.get("task_ids", []):
            if task_id in existing_ids:
                continue
            lifecycle["FUTURE"].append({"id": task_id, "status": "PROPOSED", "source": {"file_id": candidate.get("id"), "file_name": candidate.get("name")}})
            existing_ids.add(task_id)
    result["authority_gate"]["pending_approval"] = None
    result["authority_gate"]["last_action"] = "WORKSPACE_DISCOVERY_PROPOSALS"
    return result


def main():
    token = get_access_token()
    folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
    if not folder_id:
        raise RuntimeError("HALT: GDRIVE_FOLDER_ID is empty")
    boot_info = find_project_boot(token, folder_id)
    if not boot_info:
        raise RuntimeError("HALT: PROJECT_BOOT.md not found in configured Drive folder")
    boot_text = read_file_text(token, boot_info)
    if boot_text is None:
        raise RuntimeError("HALT: PROJECT_BOOT.md could not be read from Google Drive")
    log_project_boot_safe_diagnostics(boot_text)
    publish_boot_to_runtime_env(boot_text)

    authority_info = find_authority_log(token, folder_id)
    if authority_info:
        authority_text = read_file_text(token, authority_info)
        if authority_text is None:
            raise RuntimeError("HALT: AUTHORITY_LOG.md could not be read from Google Drive")
        publish_authority_to_runtime_env(authority_text)
    else:
        publish_authority_to_runtime_env("")

    # One Drive scan supplies task discovery and both deterministic/semantic
    # project intelligence. Do not rescan the workspace in a later workflow step.
    candidates, documents, scan_summary = discover_task_candidates(
        token, folder_id, include_documents=True
    )
    publish_task_candidates_to_runtime_env(candidates)

    intelligence = analyze_documents(documents)
    intelligence["drive_scan"] = scan_summary
    intelligence["project_scopes"] = {
        "AIPP": {
            "configured": True,
            "documents_scanned": len(documents),
            "status": "SCANNED",
        }
    }
    semantic = analyze_with_ai(documents, cache_key=f"AIPP:{folder_id}")
    intelligence["semantic"] = semantic
    if semantic.get("available"):
        intelligence["proposals"].extend(semantic.get("proposals", []))
        intelligence["findings"].extend(semantic.get("findings", []))

    # Noppa is a separate project scope. Never mix its findings or task
    # candidates into AIPP's canonical task lifecycle.
    noppa_folder_id = os.environ.get("NOPPA_GDRIVE_FOLDER_ID", "").strip()
    if noppa_folder_id and noppa_folder_id != folder_id:
        try:
            _, noppa_documents, noppa_scan = discover_task_candidates(
                token, noppa_folder_id, include_documents=True
            )
            noppa_intelligence = analyze_documents(noppa_documents)
            for finding in noppa_intelligence.get("findings", []):
                finding["project"] = "NOPPA"
                for evidence in finding.get("evidence", []):
                    evidence["project"] = "NOPPA"
            for proposal in noppa_intelligence.get("proposals", []):
                proposal["project"] = "NOPPA"
                proposal["target"] = f"[NOPPA] {proposal.get('target', 'Project review')}"
                for evidence in proposal.get("evidence", []):
                    evidence["project"] = "NOPPA"

            noppa_semantic = analyze_with_ai(
                noppa_documents, cache_key=f"NOPPA:{noppa_folder_id}"
            )
            if noppa_semantic.get("available"):
                for finding in noppa_semantic.get("findings", []):
                    finding["project"] = "NOPPA"
                    for evidence in finding.get("evidence", []):
                        evidence["project"] = "NOPPA"
                for proposal in noppa_semantic.get("proposals", []):
                    proposal["project"] = "NOPPA"
                    proposal["target"] = f"[NOPPA] {proposal.get('target', 'Project review')}"
                    for evidence in proposal.get("evidence", []):
                        evidence["project"] = "NOPPA"
                noppa_intelligence["findings"].extend(noppa_semantic.get("findings", []))
                noppa_intelligence["proposals"].extend(noppa_semantic.get("proposals", []))

            intelligence["findings"].extend(noppa_intelligence.get("findings", []))
            intelligence["proposals"].extend(noppa_intelligence.get("proposals", []))
            intelligence.setdefault("project_semantic", {})["NOPPA"] = noppa_semantic
            intelligence["project_scopes"]["NOPPA"] = {
                "configured": True,
                "documents_scanned": len(noppa_documents),
                "status": "SCANNED",
                "drive_scan": noppa_scan,
                "findings": len(noppa_intelligence.get("findings", [])),
                "proposals": len(noppa_intelligence.get("proposals", [])),
                "ai_status": noppa_semantic.get("status", "UNKNOWN"),
            }
            print(
                "NOPPA_DRIVE_DISCOVERY "
                f"files={noppa_scan.get('files_scanned', 0)} "
                f"readable={noppa_scan.get('documents_read', len(noppa_documents))} "
                f"findings={len(noppa_intelligence.get('findings', []))} "
                f"proposals={len(noppa_intelligence.get('proposals', []))} "
                f"ai={noppa_semantic.get('status', 'UNKNOWN')}",
                flush=True,
            )
        except Exception as exc:
            intelligence["project_scopes"]["NOPPA"] = {
                "configured": True,
                "status": "ACCESS_ERROR",
                "error_type": type(exc).__name__,
            }
            print(
                f"NOPPA_DRIVE_DISCOVERY_ERROR type={type(exc).__name__}",
                flush=True,
            )
    elif noppa_folder_id:
        intelligence["project_scopes"]["NOPPA"] = {
            "configured": False,
            "status": "SAME_ROOT_AS_AIPP",
            "message": "Noppa root must be distinct from the AIPP root.",
        }
    else:
        intelligence["project_scopes"]["NOPPA"] = {
            "configured": False,
            "status": "NOT_CONFIGURED",
            "message": "Set NOPPA_GDRIVE_FOLDER_ID to the Noppa Google Drive folder ID.",
        }

    boot_review = build_project_boot_structure_review_proposal(boot_text, boot_info.get("id"))
    if boot_review:
        intelligence["findings"].append({
            "type": "project_boot_incomplete",
            "file_name": PROJECT_BOOT,
            "evidence": boot_review["evidence"],
        })
        intelligence["proposals"].append(boot_review)

    publish_project_intelligence_to_runtime_env(intelligence)
    print(
        "DRIVE_PROJECT_INTELLIGENCE_READY "
        f"documents={len(documents)} findings={len(intelligence.get('findings', []))} "
        f"proposals={len(intelligence.get('proposals', []))} "
        f"semantic_status={semantic.get('status', 'UNKNOWN')} "
        f"semantic_complete={semantic.get('complete', False)}",
        flush=True,
    )
    print(f"DRIVE_RECONCILIATION_READY candidates={len(candidates)} authority_gate=REQUIRED")
    print("DRIVE_CANONICAL_STATE_READY source=PROJECT_BOOT.md authority_source=AUTHORITY_LOG.md runtime_state=purely_ephemeral")


if __name__ == "__main__":
    main()
