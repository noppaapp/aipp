import base64
import hashlib
import hmac
import json
import os
import subprocess
import threading
import uuid
import sys
import time
from pathlib import Path

from flask import Flask, jsonify, request
from ai.model_router import DEFAULT_MODELS
from ai.providers import configured_adapter, ProviderError

from aipp_drive_runtime import (
    get_access_token,
    find_project_boot,
    find_authority_log,
    read_file_text,
    write_authority_approval,
    write_completion_approval,
    read_session_state,
    write_session_state,
    discover_task_candidates,
    list_workspace_tree,
    list_workspace_inventory,
    get_credentials,
)
from project_intelligence import (
    analyze_documents,
    build_boot_version_update_proposal,
    build_project_boot_structure_review_proposal,
)
from project_intelligence_ai import analyze_with_ai, _document_chunks
from ai.preflight import build_semantic_call_plan, build_semantic_pilot_call_plan
from aipp_authority import proposal_id, signing_message, verify_signature

app = Flask(__name__)
ROOT = Path(__file__).resolve().parent
SESSION_STATE_PATH = Path("/tmp/aipp_session_state.json")

# Document text and scan checkpoints are retained in process RAM only. They are
# deliberately not written to disk or Google Drive.
_WORKSPACE_SCAN_CACHES = {}
_WORKSPACE_SCAN_CACHES_LOCK = threading.Lock()


def _workspace_scan_cache(folder_id):
    with _WORKSPACE_SCAN_CACHES_LOCK:
        return _WORKSPACE_SCAN_CACHES.setdefault(
            folder_id, {"inventory": {}, "inventory_initialized": False, "documents": {}}
        )


_SEMANTIC_PREFLIGHTS = {}
_SEMANTIC_PREFLIGHTS_LOCK = threading.Lock()
_SEMANTIC_PREFLIGHT_TTL_SECONDS = 900


class SemanticPreflightRequired(RuntimeError):
    pass


def _configured_semantic_models():
    enabled = {
        "gemini": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
        "groq": bool(os.environ.get("GROQ_API_KEY", "").strip()),
        "openrouter": bool(os.environ.get("OPENROUTER_API_KEY", "").strip()),
        "claude": bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()),
    }
    return tuple(item for item in DEFAULT_MODELS if enabled.get(item.provider, False))


def _semantic_model_signature(models=None):
    models = tuple(models if models is not None else _configured_semantic_models())
    payload = [
        {"provider": item.provider, "model": item.model, "priority": item.priority}
        for item in models
    ]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _documents_fingerprint(documents):
    payload = [
        {"name": str(item.get("name") or ""), "text": str(item.get("text") or "")}
        for item in documents
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _claim_semantic_preflight(preflight_id, expected_mode="FULL"):
    if not isinstance(preflight_id, str) or not preflight_id.strip():
        raise SemanticPreflightRequired(
            "HALT: Önce KOTA ÖN KONTROLÜ tamamlanmalı. AI analizi başlatılmadı."
        )
    now = time.time()
    with _SEMANTIC_PREFLIGHTS_LOCK:
        record = _SEMANTIC_PREFLIGHTS.get(preflight_id)
        if not isinstance(record, dict):
            raise SemanticPreflightRequired(
                "HALT: Ön kontrol kaydı bulunamadı veya Runtime yeniden başladı. Ön kontrolü tekrar çalıştır."
            )
        if str(record.get("mode") or "FULL").upper() != str(expected_mode or "FULL").upper():
            raise SemanticPreflightRequired(
                "HALT: Ön kontrol modu başlatılacak işlemle eşleşmiyor. Doğru modda ön kontrolü yenile."
            )
        if now - float(record.get("created_at", 0)) > _SEMANTIC_PREFLIGHT_TTL_SECONDS:
            _SEMANTIC_PREFLIGHTS.pop(preflight_id, None)
            raise SemanticPreflightRequired(
                "HALT: Ön kontrolün süresi doldu. AI analizi başlamadı; ön kontrolü yenile."
            )
        if record.get("model_signature") != _semantic_model_signature():
            _SEMANTIC_PREFLIGHTS.pop(preflight_id, None)
            raise SemanticPreflightRequired(
                "HALT: AI sağlayıcı yapılandırması ön kontrolden sonra değişti. Ön kontrolü yenile."
            )
        return _SEMANTIC_PREFLIGHTS.pop(preflight_id)


def _validate_preflight_documents(record, workspace, documents):
    if not isinstance(record, dict):
        raise SemanticPreflightRequired(
            "HALT: Geçerli ön kontrol kaydı yok. AI analizi başlatılmadı."
        )
    expected = (record.get("workspace_fingerprints") or {}).get(workspace)
    actual = _documents_fingerprint(documents)
    if expected != actual:
        raise SemanticPreflightRequired(
            f"HALT: {workspace} Drive belgeleri ön kontrolden sonra değişti. "
            "AI analizi başlatılmadı; ön kontrolü tekrar çalıştır."
        )


def _load_session_state():
    try:
        if SESSION_STATE_PATH.exists():
            return json.loads(SESSION_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass

    # Render instances can restart or lose their ephemeral /tmp state.
    # Restore the canonical session snapshot from Drive before falling back
    # to a full workspace scan during an approved execution.
    try:
        folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
        if not folder_id:
            return None
        token = get_access_token()
        persisted = read_session_state(token, folder_id)
        if isinstance(persisted, dict):
            restored = persisted if isinstance(persisted.get("result"), dict) else {"result": persisted}
            SESSION_STATE_PATH.write_text(json.dumps(restored, ensure_ascii=False), encoding="utf-8")
            print("AIPP_SESSION_STATE_RESTORED source=Google Drive", flush=True)
            return restored
    except Exception as exc:
        print(f"AIPP_SESSION_STATE_RESTORE_ERROR type={type(exc).__name__}", flush=True)
    return None

def _save_session_state(payload):
    try:
        SESSION_STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        print(f"AIPP_SESSION_STATE_SAVE_ERROR type={type(exc).__name__}", flush=True)


def _token_fingerprint(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12] if value else "NONE"


def _require_runtime_token(body=None):
    expected = os.environ.get("AIPP_RUNTIME_TOKEN", "").strip()
    if not expected:
        # Fail closed: a missing server-side secret must never disable auth.
        return jsonify(
            {
                "ok": False,
                "error": "Runtime authentication is not configured",
            }
        ), 503

    body = body or {}
    supplied_token = str(body.get("_runtime_token") or "").strip()
    if supplied_token:
        supplied = supplied_token
    else:
        supplied_header = request.headers.get("X-AIPP-Runtime-Token", "")
        if not supplied_header:
            supplied_header = request.headers.get("Authorization", "")
        supplied = supplied_header[7:] if supplied_header.startswith("Bearer ") else supplied_header

    expected_fp = _token_fingerprint(expected)
    supplied_fp = _token_fingerprint(supplied) if supplied else "NONE"
    print(
        f"AIPP_AUTH_CHECK expected={expected_fp} supplied={supplied_fp} "
        f"transport={'body' if supplied_token else 'header'}",
        flush=True,
    )

    if not hmac.compare_digest(supplied, expected):
        return jsonify(
            {
                "ok": False,
                "error": "Invalid runtime token",
                "token_fingerprint": expected_fp,
                "supplied_fingerprint": supplied_fp,
            }
        ), 401


def _oauth_client_fingerprint():
    try:
        client_id, _ = get_credentials()
        return _token_fingerprint(client_id)
    except Exception:
        return "INVALID_OR_MISSING"


def _semantic_result_is_complete(result):
    """Only fully synthesized semantic results may enter the actionable intelligence queue."""
    return (
        isinstance(result, dict)
        and result.get("available") is True
        and result.get("complete") is True
        and str(result.get("status") or "").upper() == "COMPLETE"
    )


def _drive_context(include_ai=True, recovery_mode=False, preflight_record=None, semantic_pilot=False):
    if include_ai and preflight_record is None:
        raise SemanticPreflightRequired(
            "HALT: Geçerli kota ön kontrolü olmadan AI analizi başlatılamaz."
        )
    token = get_access_token()
    folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
    if not folder_id:
        raise RuntimeError("HALT: GDRIVE_FOLDER_ID is empty")

    # One metadata-only tree listing serves canonical-file lookup and discovery.
    files = list_workspace_tree(token, folder_id)
    boot_info = find_project_boot(token, folder_id, files)
    if not boot_info:
        raise RuntimeError("HALT: PROJECT_BOOT.md not found in configured Drive folder")
    authority_info = find_authority_log(token, folder_id, files)
    authority_text = ""

    if recovery_mode:
        boot_text = read_file_text(token, boot_info)
        if boot_text is None:
            raise RuntimeError("HALT: PROJECT_BOOT.md could not be read from Google Drive")
        if authority_info:
            authority_text = read_file_text(token, authority_info)
            if authority_text is None:
                raise RuntimeError("HALT: AUTHORITY_LOG.md could not be read from Google Drive")
        # A stale-approval recovery only needs the canonical boot and protocol
        # documents. Scanning every PDF in both AIPP and Noppa during this
        # request caused avoidable memory pressure and worker termination.
        protocol_info = next((item for item in files if item.get("name") == "AIPP.md"), None)
        protocol_text = read_file_text(token, protocol_info) if protocol_info else ""
        if protocol_text is None:
            protocol_text = ""
        intelligence = {
            "version": "1.1.1",
            "findings": [],
            "proposals": [],
            "drive_scan": {
                "files_scanned": 2 if protocol_info else 1,
                "documents_read": 2 if protocol_info else 1,
                "documents_unreadable": 0,
                "folders_scanned": 0,
                "task_candidates": 0,
            },
            "project_scopes": {
                "AIPP": {
                    "configured": True,
                    "documents_scanned": 2 if protocol_info else 1,
                    "status": "TARGETED_RECOVERY_SCAN",
                },
                "NOPPA": {
                    "configured": False,
                    "status": "NOT_SCANNED_FOR_RECOVERY",
                    "message": "Recovery intentionally skips unrelated workspace documents.",
                },
            },
            "semantic": {
                "enabled": False,
                "available": False,
                "reason": "targeted recovery does not call semantic AI",
            },
        }
        boot_review = build_project_boot_structure_review_proposal(boot_text, boot_info.get("id"))
        if boot_review:
            intelligence["findings"].append({
                "type": "project_boot_incomplete",
                "file_name": "PROJECT_BOOT.md",
                "evidence": boot_review["evidence"],
            })
            intelligence["proposals"].append(boot_review)
        boot_proposal = build_boot_version_update_proposal(
            boot_text, boot_info.get("id"), protocol_text
        )
        if boot_proposal:
            intelligence["findings"].append({
                "type": "boot_version_mismatch",
                "file_name": "PROJECT_BOOT.md",
                "evidence": boot_proposal["evidence"],
            })
            intelligence["proposals"].append(boot_proposal)
        return boot_text, authority_text, [], intelligence

    workspace_cache = _workspace_scan_cache(folder_id)
    candidates, documents, drive_scan = discover_task_candidates(
        token, folder_id, True, files, workspace_cache
    )
    if include_ai and preflight_record is not None:
        _validate_preflight_documents(preflight_record, "AIPP", documents)
    documents_by_id = {item.get("id"): item.get("text") for item in documents}
    boot_text = documents_by_id.get(boot_info.get("id"))
    if boot_text is None:
        boot_text = read_file_text(token, boot_info)
    if boot_text is None:
        raise RuntimeError("HALT: PROJECT_BOOT.md could not be read from Google Drive")
    if authority_info:
        authority_text = documents_by_id.get(authority_info.get("id"))
        if authority_text is None:
            authority_text = read_file_text(token, authority_info)
        if authority_text is None:
            raise RuntimeError("HALT: AUTHORITY_LOG.md could not be read from Google Drive")
    intelligence = analyze_documents(documents)
    intelligence["drive_scan"] = drive_scan
    intelligence["project_scopes"] = {
        "AIPP": {"configured": True, "documents_scanned": len(documents), "status": "SCANNED"}
    }

    # Analyze Noppa separately: its project state must not be confused with
    # AIPP's canonical boot, authority log, or task lifecycle.
    noppa_folder_id = os.environ.get("NOPPA_GDRIVE_FOLDER_ID", "").strip()
    if noppa_folder_id:
        try:
            noppa_files = list_workspace_tree(token, noppa_folder_id)
            noppa_cache = _workspace_scan_cache(noppa_folder_id)
            _, noppa_documents, noppa_scan = discover_task_candidates(
                token, noppa_folder_id, True, noppa_files, noppa_cache
            )
            if include_ai and preflight_record is not None:
                _validate_preflight_documents(preflight_record, "NOPPA", noppa_documents)
            noppa_intelligence = analyze_documents(noppa_documents)
            for finding in noppa_intelligence.get("findings", []):
                finding["project"] = "NOPPA"
                for evidence in finding.get("evidence", []):
                    evidence["project"] = "NOPPA"
            for proposal in noppa_intelligence.get("proposals", []):
                proposal["project"] = "NOPPA"
                proposal["target"] = f"[NOPPA] {proposal.get('target', 'Proje incelemesi')}"
                for evidence in proposal.get("evidence", []):
                    evidence["project"] = "NOPPA"
            intelligence["findings"].extend(noppa_intelligence.get("findings", []))
            intelligence["proposals"].extend(noppa_intelligence.get("proposals", []))
            intelligence["project_scopes"]["NOPPA"] = {
                "configured": True, "documents_scanned": len(noppa_documents),
                "status": "SCANNED", "drive_scan": noppa_scan,
                "findings": len(noppa_intelligence.get("findings", [])),
                "proposals": len(noppa_intelligence.get("proposals", [])),
            }
            if include_ai:
                noppa_semantic = analyze_with_ai(noppa_documents, cache_key=f"NOPPA:{noppa_folder_id}", max_batches=1 if semantic_pilot else None)
                intelligence.setdefault("project_semantic", {})["NOPPA"] = noppa_semantic
                if _semantic_result_is_complete(noppa_semantic):
                    for finding in noppa_semantic.get("findings", []):
                        finding["project"] = "NOPPA"
                        for evidence in finding.get("evidence", []):
                            evidence["project"] = "NOPPA"
                    for proposal in noppa_semantic.get("proposals", []):
                        proposal["project"] = "NOPPA"
                        proposal["target"] = f"[NOPPA] {proposal.get('target', 'Proje incelemesi')}"
                        for evidence in proposal.get("evidence", []):
                            evidence["project"] = "NOPPA"
                    intelligence["findings"].extend(noppa_semantic.get("findings", []))
                    intelligence["proposals"].extend(noppa_semantic.get("proposals", []))
                    intelligence["project_scopes"]["NOPPA"]["ai_status"] = "COMPLETE"
                else:
                    intelligence["project_scopes"]["NOPPA"]["ai_status"] = str(noppa_semantic.get("status") or "UNAVAILABLE").upper()
            else:
                intelligence.setdefault("project_semantic", {})["NOPPA"] = {
                    "enabled": False, "available": False, "reason": "status endpoint does not run AI"
                }
            print(
                "NOPPA_DRIVE_DISCOVERY "
                f"files={noppa_scan.get('files_scanned', 0)} "
                f"readable={noppa_scan.get('documents_read', len(noppa_documents))} "
                f"unreadable={noppa_scan.get('documents_unreadable', 0)} "
                f"findings={len(noppa_intelligence.get('findings', []))} "
                f"proposals={len(noppa_intelligence.get('proposals', []))} "
                f"ai={intelligence['project_scopes']['NOPPA'].get('ai_status', 'NOT_RUN')}",
                flush=True,
            )
        except Exception as exc:
            print(f"NOPPA_DRIVE_DISCOVERY_ERROR type={type(exc).__name__} message={str(exc)[:240]}", flush=True)
            if include_ai and preflight_record is not None:
                raise
            intelligence["project_scopes"]["NOPPA"] = {
                "configured": True, "status": "ACCESS_ERROR", "error": str(exc)[:240]
            }
    else:
        if include_ai and preflight_record is not None:
            _validate_preflight_documents(preflight_record, "NOPPA", [])
        intelligence["project_scopes"]["NOPPA"] = {
            "configured": False, "status": "NOT_CONFIGURED",
            "message": "Set NOPPA_GDRIVE_FOLDER_ID to the Noppa Google Drive folder ID."
        }

    if include_ai:
        semantic = analyze_with_ai(documents, cache_key=f"AIPP:{folder_id}", max_batches=1 if semantic_pilot else None)
        intelligence["semantic"] = semantic
        if _semantic_result_is_complete(semantic):
            intelligence["proposals"].extend(semantic.get("proposals", []))
            intelligence["findings"].extend(semantic.get("findings", []))
        intelligence["proposals"].sort(key=lambda p: (str(p.get("finding_type", "")), str(p.get("target", "")), str(p.get("action", ""))))
    else:
        intelligence["semantic"] = {"enabled": False, "available": False, "reason": "status endpoint does not run AI"}

    # A malformed canonical boot must be reviewed before any version-only update is proposed.
    boot_review = build_project_boot_structure_review_proposal(boot_text, boot_info.get("id"))
    if boot_review:
        intelligence["findings"].append({
            "type": "project_boot_incomplete",
            "file_name": "PROJECT_BOOT.md",
            "evidence": boot_review["evidence"],
        })
        intelligence["proposals"].append(boot_review)

    # Create a passive version proposal only when the canonical boot structure is valid.
    protocol_text = next((doc.get("text", "") for doc in documents if doc.get("name") == "AIPP.md"), "")
    boot_proposal = build_boot_version_update_proposal(boot_text, boot_info.get("id"), protocol_text)
    if boot_proposal:
        intelligence["findings"].append({
            "type": "boot_version_mismatch",
            "file_name": "PROJECT_BOOT.md",
            "evidence": boot_proposal["evidence"],
        })
        intelligence["proposals"].append(boot_proposal)
    return boot_text, authority_text, candidates, intelligence


def _run_aipp(command, task=None, max_attempts=3, include_ai=True, reuse_persisted_state=False, authority_text_override=None, reset_session_state=False, recovery_mode=False, preflight_record=None, semantic_pilot=False):
    session_state = None if reset_session_state else _load_session_state()
    if isinstance(session_state, dict) and isinstance(session_state.get("result"), dict):
        session_state = session_state["result"]
    else:
        session_state = None
    if reuse_persisted_state and session_state:
        boot_text, authority_text, candidates, intelligence = "", "", [], {"version":"0","findings":[],"proposals":[]}
    else:
        boot_text, authority_text, candidates, intelligence = _drive_context(
            include_ai=include_ai, recovery_mode=recovery_mode,
            preflight_record=preflight_record, semantic_pilot=semantic_pilot,
        )
    if semantic_pilot:
        # A pilot is diagnostic only: no discovered tasks or proposals may enter
        # the operator's actionable queue.
        candidates = []
        intelligence["proposals"] = []
        intelligence["semantic_pilot"] = True

    env = os.environ.copy()
    # Session snapshots can become large after a full Drive scan. Never pass
    # them as base64 environment variables: execve can reject the whole process
    # with E2BIG even when project intelligence itself is sent over stdin.
    env.pop("AIPP_SESSION_STATE_B64", None)
    env["AIPP_RUNNER_STDIN"] = "1"
    env["AIPP_PROJECT_BOOT_B64"] = base64.b64encode(boot_text.encode()).decode()
    if authority_text_override is not None:
        authority_text = authority_text_override
    env["AIPP_AUTHORITY_LOG_B64"] = base64.b64encode(authority_text.encode()).decode()
    env["AIPP_DISCOVERED_TASKS_B64"] = base64.b64encode(
        json.dumps(candidates, ensure_ascii=False).encode()
    ).decode()
    env.pop("AIPP_PROJECT_INTELLIGENCE_B64", None)
    env.pop("AIPP_PROJECT_INTELLIGENCE_STDIN", None)
    # Send all potentially large session/analysis data in one ephemeral stdin
    # envelope. The runner reads stdin once and serves both payloads from RAM.
    intelligence_input = json.dumps({
        "project_intelligence": intelligence,
        "session_state": session_state,
    }, ensure_ascii=False)

    cmd = [
        sys.executable,
        str(ROOT / "aipp_runner.py"),
        command,
        "--workspace",
        str(ROOT),
        "--max-attempts",
        str(max_attempts),
    ]
    if task:
        cmd.extend(["--task", task])

    result = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        input=intelligence_input,
        capture_output=True,
        text=True,
        timeout=300,
    )

    stdout = result.stdout.strip()
    stderr = result.stderr.strip()
    payload = None
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            for line in reversed(stdout.splitlines()):
                candidate = line.strip()
                if not candidate:
                    continue
                try:
                    parsed = json.loads(candidate)
                    if isinstance(parsed, dict):
                        payload = parsed
                        break
                except json.JSONDecodeError:
                    continue

    return result.returncode, payload, stdout, stderr


@app.get("/health")
def health():
    # Public liveness endpoint: expose no OAuth or credential-derived identifiers.
    return jsonify(
        {
            "ok": True,
            "runner": "AIPP Standalone Cloud Runtime",
            "source": "Google Drive",
        }
    )


@app.get("/api/status")
def status():
    auth_error = _require_runtime_token()
    if auth_error:
        return auth_error
    try:
        # Status remains strictly read-only: it never runs the runner or AI.
        # It restores the durable session snapshot from Drive so refresh cannot
        # erase an active queue or decision.
        token = get_access_token()
        folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
        persisted = read_session_state(token, folder_id) if folder_id else None
        if isinstance(persisted, dict) and isinstance(persisted.get("result"), dict):
            persisted = persisted["result"]
        if isinstance(persisted, dict) and persisted.get("task_lifecycle"):
            persisted = dict(persisted)
            persisted["ok"] = True
            persisted["source"] = "Google Drive"
            persisted["runtime"] = "AIPP Standalone Cloud Runtime"
            persisted["oauth_client_fingerprint"] = _oauth_client_fingerprint()
            return jsonify(persisted)
        return jsonify(
            {
                "ok": True,
                "source": "Google Drive",
                "runtime": "AIPP Standalone Cloud Runtime",
                "status": "READY",
                "project_boot": False,
                "authority_log": False,
                "task_candidates": [],
                "candidate_count": 0,
                "oauth_client_fingerprint": _oauth_client_fingerprint(),
            }
        )
    except Exception as exc:
        print(
            f"AIPP_STATUS_FAILED type={type(exc).__name__} "
            f"message={str(exc)[:500]}",
            flush=True,
        )
        return jsonify(
            {
                "ok": False,
                "source": "Google Drive",
                "runtime": "AIPP Standalone Cloud Runtime",
                "oauth_client_fingerprint": _oauth_client_fingerprint(),
                "error": str(exc),
            }
        ), 500



@app.get("/api/preflight")
def semantic_preflight():
    """Read-only Drive content preflight. Never invokes an AI provider or writes to Drive."""
    auth_error = _require_runtime_token()
    if auth_error:
        return auth_error

    preflight_mode = str(request.args.get("mode") or "FULL").strip().upper()
    if preflight_mode not in {"FULL", "PILOT"}:
        return jsonify({"ok": False, "error": "Unsupported preflight mode"}), 400
    semantic_enabled = os.environ.get("AIPP_SEMANTIC_ANALYSIS", "").strip().lower() in {
        "1", "true", "yes", "on"
    }
    models = _configured_semantic_models()
    model_candidates = [
        {"provider": item.provider, "model": item.model}
        for item in models
    ]

    try:
        token = get_access_token()
        workspaces = []
        workspace_fingerprints = {}
        for label, env_name in (
            ("AIPP", "GDRIVE_FOLDER_ID"),
            ("NOPPA", "NOPPA_GDRIVE_FOLDER_ID"),
        ):
            folder_id = os.environ.get(env_name, "").strip()
            if not folder_id:
                workspace_fingerprints[label] = _documents_fingerprint([])
                workspaces.append({
                    "workspace": label,
                    "status": "NOT_CONFIGURED",
                    "documents_read": 0,
                    "chunk_count": 0,
                    "plan": build_semantic_call_plan(0, len(models)),
                })
                continue

            files = list_workspace_tree(token, folder_id)
            _, documents, drive_scan = discover_task_candidates(
                token, folder_id, True, files, _workspace_scan_cache(folder_id)
            )
            workspace_fingerprints[label] = _documents_fingerprint(documents)
            chunk_count = len(_document_chunks(documents))
            plan = (
                build_semantic_pilot_call_plan(chunk_count, len(models), max_batches=1)
                if preflight_mode == "PILOT"
                else build_semantic_call_plan(chunk_count, len(models))
            )
            workspaces.append({
                "workspace": label,
                "status": "READY" if documents else "NO_READABLE_DOCUMENTS",
                "files_scanned": drive_scan.get("files_scanned", len(files)),
                "documents_read": drive_scan.get("documents_read", len(documents)),
                "documents_unreadable": drive_scan.get("documents_unreadable", 0),
                "chunk_count": chunk_count,
                "plan": plan,
            })

        total_calls = sum(item["plan"]["logical_model_calls"] for item in workspaces)
        total_attempts = sum(item["plan"]["provider_attempt_upper_bound"] for item in workspaces)
        preflight_id = uuid.uuid4().hex
        with _SEMANTIC_PREFLIGHTS_LOCK:
            expired = [
                key for key, value in _SEMANTIC_PREFLIGHTS.items()
                if time.time() - float(value.get("created_at", 0)) > _SEMANTIC_PREFLIGHT_TTL_SECONDS
            ]
            for key in expired:
                _SEMANTIC_PREFLIGHTS.pop(key, None)
            _SEMANTIC_PREFLIGHTS[preflight_id] = {
                "created_at": time.time(),
                "mode": preflight_mode,
                "model_signature": _semantic_model_signature(models),
                "workspace_fingerprints": workspace_fingerprints,
            }
        return jsonify({
            "ok": True,
            "status": (
                "SEMANTIC_DISABLED" if not semantic_enabled else
                "NO_PROVIDER_CONFIGURED" if not models else "PREFLIGHT_READY"
            ),
            "mode": (
                "READ_ONLY_CONTROLLED_PILOT_PREFLIGHT"
                if preflight_mode == "PILOT" else "READ_ONLY_DRIVE_CONTENT_PREFLIGHT"
            ),
            "preflight_purpose": preflight_mode,
            "pilot_max_batches": 1 if preflight_mode == "PILOT" else None,
            "semantic_analysis_enabled": semantic_enabled,
            "provider_candidates": model_candidates,
            "preflight_id": preflight_id,
            "preflight_expires_in_seconds": _SEMANTIC_PREFLIGHT_TTL_SECONDS,
            "max_http_attempts_per_model": 3,
            "workspaces": workspaces,
            "totals": {
                "logical_model_calls": total_calls,
                "provider_attempt_upper_bound": total_attempts,
            },
            "ai_provider_requests_sent": 0,
            "drive_writes_performed": False,
            "document_content_persisted": False,
            "note": (
                (
                    "Pilot preflight only estimates one sample batch per workspace. "
                    "The pilot does not run cross-batch synthesis, create actionable proposals, "
                    "or write a session state to Drive. "
                ) if preflight_mode == "PILOT" else ""
            ) + (
                "Drive documents were read to calculate exact chunk counts. "
                "No AI provider was called; source text remains in process RAM only."
            ),
        })
    except Exception as exc:
        print(
            f"AIPP_PREFLIGHT_FAILED type={type(exc).__name__} "
            f"message={str(exc)[:300]}",
            flush=True,
        )
        return jsonify({
            "ok": False,
            "status": "PREFLIGHT_FAILED",
            "ai_provider_requests_sent": 0,
            "drive_writes_performed": False,
            "error": str(exc)[:300],
        }), 500


@app.get("/api/diagnostics")
def diagnostics():
    """Authenticated, read-only readiness flags; never returns secret values."""
    auth_error = _require_runtime_token()
    if auth_error:
        return auth_error
    providers = {
        "gemini": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
        "groq": bool(os.environ.get("GROQ_API_KEY", "").strip()),
        "openrouter": bool(os.environ.get("OPENROUTER_API_KEY", "").strip()),
        "claude": bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()),
    }
    return jsonify({
        "ok": True,
        "semantic_analysis_enabled": os.environ.get("AIPP_SEMANTIC_ANALYSIS", "").strip().lower() in {"1", "true", "yes", "on"},
        "providers": providers,
        "configured_provider_count": sum(providers.values()),
        "fallback_order": ["gemini", "groq", "openrouter", "claude"],
        "aipp_drive_configured": bool(os.environ.get("GDRIVE_FOLDER_ID", "").strip()),
        "noppa_drive_configured": bool(os.environ.get("NOPPA_GDRIVE_FOLDER_ID", "").strip()),
        "authority_gate_configured": bool(os.environ.get("AIPP_AUTHORITY_PUBKEY", "").strip()),
    })


def _classify_provider_smoke_test_error(exc):
    detail = str(exc) or type(exc).__name__
    exception_type = type(exc).__name__
    cause = getattr(exc, "__cause__", None)
    cause_type = type(cause).__name__ if cause is not None else None
    http_status = None
    if "HTTP " in detail:
        try:
            http_status = int(detail.split("HTTP ", 1)[1].split(":", 1)[0])
        except (TypeError, ValueError):
            http_status = None
    body = detail.split(":", 1)[1].strip() if ":" in detail else ""
    error_type = ""
    error_code = ""
    message = ""
    try:
        payload = json.loads(body)
        error = payload.get("error", payload) if isinstance(payload, dict) else {}
        if isinstance(error, dict):
            error_type = str(error.get("type") or "")[:80]
            error_code = str(error.get("code") or "")[:120]
            message = " ".join(str(error.get("message") or "").split())[:240]
    except (ValueError, TypeError):
        pass

    if http_status == 403 and error_type == "permissions_error":
        status = "MODEL_PERMISSION_BLOCKED"
        message = message or "Groq model erişim izni reddedildi."
    elif http_status == 403 and ("1010" in body or "cloudflare" in body.lower()):
        status = "EDGE_BLOCKED"
        message = "Groq isteği ağ güvenlik katmanında engellendi."
    elif http_status == 403:
        status = "ACCESS_DENIED_403"
        message = message or "Groq erişimi reddetti; organizasyon/proje izni veya ağ engeli olabilir."
    elif http_status == 429:
        status = "RATE_LIMITED_429"
        message = message or "Groq kota veya hız sınırını uyguladı."
    elif http_status == 400 and error_code == "json_validate_failed":
        status = "JSON_MODE_VALIDATION_ERROR"
        message = message or "Groq isteği aldı ancak JSON çıktı doğrulaması başarısız oldu."
    elif http_status == 400:
        status = "BAD_REQUEST_400"
        message = message or "Groq isteğinin parametrelerini kabul etmedi."
    elif http_status == 401:
        status = "AUTHENTICATION_FAILED_401"
        message = message or "Groq API anahtarı doğrulanmadı."
    elif "AI provider request failed:" in detail:
        reported_type = detail.rsplit(":", 1)[-1].strip()
        transport_type = reported_type if reported_type in {
            "URLError", "TimeoutError", "SSLError", "ConnectionError", "gaierror"
        } else (cause_type or "UnknownTransportError")
        if transport_type == "TimeoutError":
            status = "NETWORK_TIMEOUT"
            message = "Groq bağlantısı zaman aşımına uğradı."
        else:
            status = "NETWORK_ERROR"
            message = f"Groq API sunucusuna ağ bağlantısı kurulamadı ({transport_type})."
        error_code = f"transport_{transport_type}"
    elif "AI provider response did not contain message text" in detail or "AI provider returned empty message text" in detail:
        status = "INVALID_PROVIDER_RESPONSE"
        message = "Groq yanıt verdi ancak beklenen metin alanını döndürmedi."
    else:
        status = "PROVIDER_ERROR"
        message = f"Groq bağlantı testi AIPP içinde başarısız oldu ({exception_type})."

    return {
        "status": status,
        "http_status": http_status,
        "error_type": error_type or None,
        "error_code": error_code or None,
        "exception_type": exception_type,
        "cause_type": cause_type,
        "message": message,
    }

@app.post("/api/diagnostics/provider-test/groq")
def groq_provider_smoke_test():
    auth_error = _require_runtime_token(request.get_json(silent=True) or {})
    if auth_error:
        return auth_error
    if not os.environ.get("GROQ_API_KEY", "").strip():
        return jsonify({
            "ok": False, "provider": "groq", "model": "openai/gpt-oss-120b",
            "status": "NOT_CONFIGURED", "message": "Groq API anahtarı sunucuda tanımlı değil.",
        }), 503

    model = next((item for item in DEFAULT_MODELS if item.provider == "groq"), None)
    if model is None:
        return jsonify({"ok": False, "status": "MODEL_NOT_CONFIGURED", "message": "Groq test modeli bulunamadı."}), 500

    started = time.monotonic()
    try:
        result = configured_adapter("groq").execute(model, {
            "capabilities": ("text", "reasoning"),
            "system": "Return only valid JSON with exactly two keys: findings and proposals. Both values must be arrays.",
            "prompt": "Return this exact empty result object: {\\"findings\\": [], \\"proposals\\": []}.",
            "json_output": True,
            "max_output_tokens": 128,
            "reasoning_effort": "low",
        })
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if (
            not isinstance(result, dict)
            or set(result) != {"findings", "proposals"}
            or not isinstance(result.get("findings"), list)
            or not isinstance(result.get("proposals"), list)
        ):
            print("AIPP_PROVIDER_SMOKE_TEST provider=groq outcome=INVALID_JSON_STRUCTURE", flush=True)
            return jsonify({
                "ok": False, "provider": "groq", "model": model.model,
                "status": "INVALID_RESPONSE", "message": "Groq yanıt verdi ancak anlamsal analiz JSON yapısı doğrulanamadı.",
                "duration_ms": elapsed_ms,
            }), 502
        print(f"AIPP_PROVIDER_SMOKE_TEST provider=groq model={model.model} outcome=SUCCESS duration_ms={elapsed_ms}", flush=True)
        return jsonify({
            "ok": True, "provider": "groq", "model": model.model,
            "status": "CONNECTED", "message": "Groq tek istekli bağlantı testi başarılı.",
            "duration_ms": elapsed_ms,
        })
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        failure = _classify_provider_smoke_test_error(exc)
        print(
            "AIPP_PROVIDER_SMOKE_TEST provider=groq "
            f"outcome=FAILED status={failure['status']} http_status={failure['http_status']} "
            f"error_code={failure['error_code'] or 'none'} "
            f"exception_type={failure['exception_type']} cause_type={failure['cause_type'] or 'none'} "
            f"duration_ms={elapsed_ms}",
            flush=True,
        )
        return jsonify({
            "ok": False, "provider": "groq", "model": model.model,
            **failure, "duration_ms": elapsed_ms,
        }), 502


@app.get("/api/inventory")
def inventory():
    """Authenticated, read-only metadata inventory for configured Drive roots."""
    auth_error = _require_runtime_token()
    if auth_error:
        return auth_error
    try:
        token = get_access_token()
        roots = []
        configured = [
            ("AIPP", os.environ.get("GDRIVE_FOLDER_ID", "").strip()),
            ("NOPPA", os.environ.get("NOPPA_GDRIVE_FOLDER_ID", "").strip()),
        ]
        seen = set()
        for label, folder_id in configured:
            if not folder_id or folder_id in seen:
                continue
            seen.add(folder_id)
            inventory_data = list_workspace_inventory(token, folder_id)
            inventory_data["workspace"] = label
            roots.append(inventory_data)
        if not roots:
            return jsonify({"ok": False, "error": "No Drive inventory roots are configured."}), 503
        total_items = sum(root["total_items"] for root in roots)
        response = jsonify({
            "ok": True,
            "source": "Google Drive",
            "mode": "READ_ONLY_METADATA",
            "content_downloaded": False,
            "ai_analysis_performed": False,
            "drive_writes_performed": False,
            "total_items": total_items,
            "workspaces": roots,
        })
        response.headers["Content-Disposition"] = 'attachment; filename="aipp-drive-inventory.json"'
        response.headers["Cache-Control"] = "no-store"
        return response
    except Exception as exc:
        print(
            f"AIPP_INVENTORY_FAILED type={type(exc).__name__} "
            f"message={str(exc)[:300]}",
            flush=True,
        )
        return jsonify({"ok": False, "source": "Google Drive", "error": str(exc)}), 500


RUNTIME_JOBS = {}
RUNTIME_JOBS_LOCK = threading.Lock()


def _is_review_only_task(task):
    if not isinstance(task, dict):
        return False
    finding_type = (task.get("source") or {}).get("finding_type")
    return (
        finding_type in {"workspace_review_required", "project_boot_incomplete", "actionable_untracked_idea"}
        or str(task.get("change_action") or "").upper() == "REVIEW"
    )


def _execute_run(body):
    try:
        command = str(body.get("command") or "BAŞLA").upper()
        task = str(body.get("task") or "").strip() or None
        max_attempts = int(body.get("max_attempts") or 3)
        if max_attempts < 1 or max_attempts > 5:
            raise RuntimeError("HALT: max_attempts must be between 1 and 5")

        body.pop("_runtime_token", None)
        authority_override = None
        persisted = None if command == "PILOT" else _load_session_state()
        if isinstance(persisted, dict) and isinstance(persisted.get("result"), dict):
            persisted = persisted["result"]
        if command == "BAŞLA" and isinstance(persisted, dict) and persisted.get("task_lifecycle"):
            # Reuse only a genuinely active session. A persisted snapshot with
            # an empty FUTURE queue can contain stale intelligence from a
            # previous scan; returning it unchanged makes the panel fall back
            # to HAZIR forever even though the workspace has fresh proposals.
            lifecycle = persisted.get("task_lifecycle", {})
            future = lifecycle.get("FUTURE", [])
            now = lifecycle.get("NOW")
            gate = persisted.get("authority_gate", {})
            status = str(persisted.get("status") or "").upper()
            protected_session = bool(
                now
                or gate.get("pending_approval")
                or status in {
                    "RUNNING",
                    "EXECUTING",
                    "IN_PROGRESS",
                    "AWAITING_AUTHORITY",
                    "APPROVED",
                }
            )
            active_session = bool(future or protected_session)
            # An explicit panel start can refresh a proposal-only snapshot,
            # but must never discard a task already in NOW or awaiting approval.
            force_refresh = bool(body.get("force_refresh"))
            if active_session and not (force_refresh and not protected_session):
                return jsonify({"ok": True, "command": command, "result": persisted,
                                "stdout": json.dumps(persisted, ensure_ascii=False),
                                "stderr": "", "reused_session": True,
                                "oauth_client_fingerprint": _oauth_client_fingerprint()}), 200
        if command == "REQUEST_APPROVAL" and task:
            # Never launch a workspace scan as a side effect of an approval click.
            # A stale proposal must stop here; the operator can explicitly start
            # a new scan and then review the newly generated proposal.
            current_future = (persisted or {}).get("task_lifecycle", {}).get("FUTURE", []) if isinstance(persisted, dict) else []
            if not any(isinstance(item, dict) and item.get("id") == task for item in current_future):
                return jsonify({
                    "ok": False, "command": command, "task": task,
                    "stale_proposal": True,
                    "error": (
                        f"Öneri {task} artık güncel değil. Hiçbir tarama veya işlem başlatılmadı. "
                        "Çalışma alanını yenilemek için BAŞLAT düğmesine bas; sonra güncel öneriyi incele."
                    ),
                    "oauth_client_fingerprint": _oauth_client_fingerprint(),
                }), 409
        if command == "RECOVER_STALE_APPROVAL":
            if not task:
                raise RuntimeError("HALT: --task is required to recover a stale approval.")
            token = get_access_token()
            folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
            if not folder_id:
                raise RuntimeError("HALT: GDRIVE_FOLDER_ID is empty")
            drive_current = read_session_state(token, folder_id)
            if isinstance(drive_current, dict) and isinstance(drive_current.get("result"), dict):
                drive_current = drive_current["result"]
            current = drive_current if isinstance(drive_current, dict) else persisted
            lifecycle = (current or {}).get("task_lifecycle", {})
            active = lifecycle.get("NOW")
            if not isinstance(active, dict) or active.get("id") != task or str(active.get("status", "")).upper() != "APPROVED":
                raise RuntimeError("HALT: only the exact currently approved task can be recovered")
            supported = {"GITHUB_PROOF_BRANCH", "GITHUB_TARGET_TEXT_FILE", "GDRIVE_PROJECT_BOOT_TEXT"}
            if active.get("external_action") in supported:
                raise RuntimeError("HALT: this task already has a supported action; recovery is not allowed")
            # Revoke and persist the stale approval BEFORE any full Drive scan.
            # Previously, the old APPROVED snapshot remained canonical until the
            # entire scan finished; a timeout therefore made the panel resurrect it.
            stale = dict(active)
            old_id = str(active.get("id"))
            suffix = hashlib.sha256(old_id.encode("utf-8")).hexdigest()[:8].upper()
            stale["superseded_task_id"] = old_id
            stale["id"] = f"STALE-APPROVAL-{suffix}"
            stale["status"] = "STALE_APPROVAL_REVOKED"
            recovery_state = json.loads(json.dumps(current))
            recovery_lifecycle = recovery_state.setdefault("task_lifecycle", {})
            recovery_lifecycle["NOW"] = None
            # The revoked task must not remain visible in FUTURE while recovery
            # is running. Otherwise the panel can render it as a fresh proposal
            # before the recovery operation has finished.
            recovery_lifecycle["FUTURE"] = [
                item for item in recovery_lifecycle.get("FUTURE", [])
                if not isinstance(item, dict) or str(item.get("id") or "") != old_id
            ]
            recovery_lifecycle.setdefault("REFERENCE", []).append(stale)
            recovery_state["status"] = "RECOVERY_IN_PROGRESS"
            recovery_state["recovery_job"] = {
                "status": "IN_PROGRESS",
                "superseded_task_id": old_id,
                "started_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
                "stage": "WORKSPACE_SCAN",
            }
            recovery_gate = recovery_state.setdefault("authority_gate", {})
            recovery_gate["pending_approval"] = None
            recovery_gate["pending_proposal_id"] = None
            recovery_gate["last_action"] = "STALE_APPROVAL_REVOKED_RECOVERY_IN_PROGRESS"
            recovery_snapshot = {
                "result": recovery_state,
                "saved_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
            }
            _save_session_state(recovery_snapshot)
            # This Drive write is the commit point: do not begin scanning unless
            # the canonical snapshot no longer contains the old active approval.
            write_session_state(token, folder_id, recovery_state)

            # Recovery is deterministic and does not call the slow semantic AI provider.
            code, refreshed, stdout, stderr = _run_aipp(
                "BAŞLA", None, max_attempts, include_ai=False,
                reuse_persisted_state=False, reset_session_state=True,
                recovery_mode=True,
            )
            if code != 0 or not isinstance(refreshed, dict):
                recovery_state["status"] = "RECOVERY_FAILED"
                recovery_state["recovery_job"]["status"] = "FAILED"
                recovery_state["recovery_job"]["stage"] = "WORKSPACE_SCAN"
                recovery_state["recovery_job"]["error"] = (stderr or "Workspace scan failed")[:500]
                recovery_snapshot = {
                    "result": recovery_state,
                    "saved_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
                }
                _save_session_state(recovery_snapshot)
                write_session_state(token, folder_id, recovery_state)
                raise RuntimeError(stderr or "HALT: fresh workspace analysis failed; stale approval remains revoked")
            new_lifecycle = refreshed.setdefault("task_lifecycle", {})
            new_lifecycle["NOW"] = None
            new_lifecycle.setdefault("REFERENCE", []).append(stale)
            refreshed["recovery_job"] = {
                "status": "COMPLETED",
                "superseded_task_id": old_id,
                "completed_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
            }
            new_future = new_lifecycle.setdefault("FUTURE", [])
            if new_future:
                fresh = new_future[0]
                fresh_id = str(fresh.get("id") or "INTEL-RECOVERED")
                fresh["id"] = f"{fresh_id}-REAUTH-{suffix}"
                fresh["title"] = str(fresh.get("title") or "Yeni öneri") + " (yeniden onay gerekli)"
                refreshed["intelligence_queue"] = [
                    fresh["id"] if item == fresh_id else item
                    for item in refreshed.get("intelligence_queue", [])
                ]
                for entry in (refreshed.get("project_intelligence") or {}).get("queue", []):
                    if entry.get("id") == fresh_id:
                        entry["id"] = fresh["id"]
                        entry["title"] = fresh["title"]
                refreshed["status"] = "PROPOSAL_READY"
                refreshed.setdefault("authority_gate", {})["pending_approval"] = None
                refreshed["authority_gate"]["pending_proposal_id"] = None
                refreshed["authority_gate"]["last_action"] = "STALE_APPROVAL_REVOKED_REQUIRES_NEW_APPROVAL"
            else:
                refreshed["status"] = "COMPLETED"
                refreshed.setdefault("authority_gate", {})["pending_approval"] = None
                refreshed["authority_gate"]["pending_proposal_id"] = None
                refreshed["authority_gate"]["last_action"] = "STALE_APPROVAL_REVOKED_NO_ACTIONABLE_PROPOSAL"
            snapshot = {"result": refreshed, "saved_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()}
            _save_session_state(snapshot)
            write_session_state(token, folder_id, refreshed)
            return jsonify({
                "ok": True, "command": command, "task": task, "result": refreshed,
                "stdout": json.dumps(refreshed, ensure_ascii=False), "stderr": "",
                "stale_approval_revoked": True,
                "oauth_client_fingerprint": _oauth_client_fingerprint(),
            }), 200

        if command == "APPROVE":
            if not task:
                raise RuntimeError("HALT: --task is required.")
            token = get_access_token()
            folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
            if not folder_id:
                raise RuntimeError("HALT: GDRIVE_FOLDER_ID is empty")
            # The panel's status endpoint reads the canonical Drive snapshot,
            # while this process also keeps a local /tmp cache. Always prefer
            # Drive here so an approval cannot be checked against stale local state.
            drive_current = read_session_state(token, folder_id)
            if isinstance(drive_current, dict) and isinstance(drive_current.get("result"), dict):
                drive_current = drive_current["result"]
            current = drive_current if isinstance(drive_current, dict) and drive_current.get("task_lifecycle") else (
                persisted if isinstance(persisted, dict) else None
            )
            if current:
                _save_session_state({"result": current, "saved_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()})
            if not current or not current.get("task_lifecycle"):
                code0, current, _, err0 = _run_aipp("REQUEST_APPROVAL", task, max_attempts, include_ai=False)
                if code0 != 0 or not current:
                    raise RuntimeError(err0 or "HALT: approval request could not be validated")
            # Make duplicate approval submissions safe: if the same task has
            # already moved from FUTURE to NOW, preserve that approved state and
            # let the operator continue with EXECUTE_APPROVED instead of failing.
            now_task = current.get("task_lifecycle", {}).get("NOW")
            if isinstance(now_task, dict) and now_task.get("id") == task and str(now_task.get("status", "")).upper() in {"APPROVED", "NOW"}:
                return jsonify({
                    "ok": True,
                    "command": command,
                    "task": task,
                    "result": current,
                    "stdout": json.dumps(current, ensure_ascii=False),
                    "stderr": "",
                    "already_approved": True,
                    "oauth_client_fingerprint": _oauth_client_fingerprint(),
                }), 200
            future = current.get("task_lifecycle", {}).get("FUTURE", [])
            approved_task = next((item for item in future if item.get("id") == task), None)
            if not approved_task:
                # An approval click must never silently trigger BAŞLA. A stale
                # proposal is rejected without scanning or changing the queue;
                # the operator must explicitly start a fresh workspace scan.
                return jsonify({
                    "ok": False, "command": command, "task": task,
                    "stale_proposal": True,
                    "error": (
                        f"Öneri {task} artık güncel değil. Onay verilmedi ve hiçbir tarama başlatılmadı. "
                        "Çalışma alanını yenilemek için BAŞLAT düğmesine bas; sonra güncel öneriyi incele."
                    ),
                    "oauth_client_fingerprint": _oauth_client_fingerprint(),
                }), 409
            if _is_review_only_task(approved_task):
                return jsonify({
                    "ok": False,
                    "command": command,
                    "task": task,
                    "review_only": True,
                    "error": (
                        "Bu kayıt yalnızca inceleme içindir. Authority kaydı yazılmadı "
                        "ve yürütme yapılmadı."
                    ),
                    "oauth_client_fingerprint": _oauth_client_fingerprint(),
                }), 409
            pubkey = os.environ.get("AIPP_AUTHORITY_PUBKEY", "").strip()
            if not pubkey:
                raise RuntimeError("HALT: AIPP_AUTHORITY_PUBKEY is not configured. Unsigned approval is disabled.")
            approver = str(body.get("approver") or "").strip()
            timestamp = str(body.get("timestamp") or "").strip()
            signature = str(body.get("signature") or "").strip()
            pid = proposal_id(approved_task)
            if not (approver and timestamp and signature):
                from datetime import datetime, timezone
                timestamp = datetime.now(timezone.utc).isoformat()
                approver = "operator"
                message = signing_message(pid, task, "APPROVED", timestamp, approver).decode("utf-8")
                return jsonify({
                    "ok": False,
                    "error": "Signed human approval is required.",
                    "authority_challenge": {
                        "proposal_id": pid, "task_id": task, "decision": "APPROVED",
                        "timestamp": timestamp, "approver": approver, "message": message,
                    },
                }), 428
            from datetime import datetime, timezone
            try:
                signed_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                age_seconds = abs((datetime.now(timezone.utc) - signed_at).total_seconds())
            except (TypeError, ValueError):
                raise RuntimeError("HALT: approval timestamp is invalid")
            if signed_at.tzinfo is None or age_seconds > 600:
                raise RuntimeError("HALT: approval signature challenge expired")
            message = signing_message(pid, task, "APPROVED", timestamp, approver)
            if not verify_signature(pubkey, message, signature):
                raise RuntimeError("HALT: invalid human approval signature")
            write_authority_approval(token, folder_id, approved_task, timestamp, approver, signature)
            authority_info = find_authority_log(token, folder_id)
            if authority_info:
                authority_override = read_file_text(token, authority_info)
                if authority_override is None:
                    raise RuntimeError("HALT: AUTHORITY_LOG.md could not be read from Google Drive")
        if command == "EXECUTE_APPROVED":
            # APPROVE has already been completed by the preceding operator action.
            # Re-running APPROVE here would search FUTURE again after the proposal
            # has already moved to NOW, causing a false "task not found" halt.
            # Continue directly from the persisted APPROVED/NOW session state.
            code, payload, stdout, stderr = _run_aipp(
                "EXECUTE",
                task,
                max_attempts,
                include_ai=False,
                reuse_persisted_state=True,
            )
        else:
            reuse = command in {"REQUEST_APPROVAL", "APPROVE", "EXECUTE", "VERIFY", "CONTINUE", "COMPLETE"}
            include_ai = command in {"BAŞLA", "PILOT"}
            if command == "COMPLETE":
                pubkey = os.environ.get("AIPP_AUTHORITY_PUBKEY", "").strip()
                if not pubkey:
                    raise RuntimeError("HALT: AIPP_AUTHORITY_PUBKEY is not configured. Unsigned completion is disabled.")
                token = get_access_token()
                folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
                if not folder_id:
                    raise RuntimeError("HALT: GDRIVE_FOLDER_ID is empty")
                drive_current = read_session_state(token, folder_id)
                if isinstance(drive_current, dict) and isinstance(drive_current.get("result"), dict):
                    drive_current = drive_current["result"]
                current_task = (drive_current or {}).get("task_lifecycle", {}).get("NOW")
                if not isinstance(current_task, dict) or current_task.get("id") != task:
                    raise RuntimeError("HALT: completion target is not the current active task")
                if str(current_task.get("status", "")).upper() != "VERIFIED":
                    raise RuntimeError("HALT: only a VERIFIED task can receive completion approval")
                pid = str(current_task.get("proposal_id") or "").strip()
                if not pid:
                    raise RuntimeError("HALT: completion target has no original proposal ID")
                approver = str(body.get("approver") or "").strip()
                timestamp = str(body.get("timestamp") or "").strip()
                signature = str(body.get("signature") or "").strip()
                if not (approver and timestamp and signature):
                    from datetime import datetime, timezone
                    timestamp = datetime.now(timezone.utc).isoformat()
                    approver = "operator"
                    message = signing_message(pid, task, "COMPLETED", timestamp, approver).decode("utf-8")
                    return jsonify({
                        "ok": False,
                        "error": "Signed completion approval is required.",
                        "authority_challenge": {
                            "proposal_id": pid, "task_id": task, "decision": "COMPLETED",
                            "timestamp": timestamp, "approver": approver, "message": message,
                        },
                    }), 428
                from datetime import datetime, timezone
                try:
                    signed_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                    age_seconds = abs((datetime.now(timezone.utc) - signed_at).total_seconds())
                except (TypeError, ValueError):
                    raise RuntimeError("HALT: completion timestamp is invalid")
                if signed_at.tzinfo is None or age_seconds > 600:
                    raise RuntimeError("HALT: completion signature challenge expired")
                message = signing_message(pid, task, "COMPLETED", timestamp, approver)
                if not verify_signature(pubkey, message, signature):
                    raise RuntimeError("HALT: invalid human completion signature")
                authority_override = write_completion_approval(
                    token, folder_id, current_task, timestamp, approver, signature
                )
            preflight_record = (
                _claim_semantic_preflight(
                    body.get("preflight_id"), expected_mode="PILOT" if command == "PILOT" else "FULL"
                )
                if include_ai else None
            )
            code, payload, stdout, stderr = _run_aipp(
                command, task, max_attempts, include_ai=include_ai,
                reuse_persisted_state=reuse, authority_text_override=authority_override,
                reset_session_state=(command == "PILOT"),
                preflight_record=preflight_record, semantic_pilot=(command == "PILOT"),
            )
        response_result = {
            "ok": code == 0,
            "pilot_only": command == "PILOT",
            "drive_writes_performed": False if command == "PILOT" else None,
            "command": command,
            "task": task,
            "result": payload,
            "stdout": stdout,
            "stderr": stderr,
            "oauth_client_fingerprint": _oauth_client_fingerprint(),
        }
        if code == 0 and payload and command != "PILOT":
            _save_session_state({"result": payload, "saved_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()})
            token = get_access_token()
            folder_id = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
            if folder_id:
                write_session_state(token, folder_id, payload)
        return (
            jsonify(response_result),
            200 if code == 0 else 422,
        )
    except SemanticPreflightRequired as exc:
        print(
            f"AIPP_PREFLIGHT_GATE_BLOCKED command={command} message={str(exc)[:240]}",
            flush=True,
        )
        return jsonify({
            "ok": False,
            "status": "PREFLIGHT_REQUIRED",
            "error": str(exc),
            "ai_provider_requests_sent": 0,
        }), 409
    except Exception as exc:
        print(
            f"AIPP_RUN_FAILED command={command} type={type(exc).__name__} "
            f"message={str(exc)[:500]}",
            flush=True,
        )
        return jsonify(
            {
                "ok": False,
                "source": "Google Drive",
                "runtime": "AIPP Standalone Cloud Runtime",
                "oauth_client_fingerprint": _oauth_client_fingerprint(),
                "error": str(exc),
            }
        ), 500


def _run_runtime_job(job_id, body):
    try:
        payload = dict(body)
        payload.pop("_aipp_background_execution", None)
        with app.app_context():
            outcome = _execute_run(payload)
            if isinstance(outcome, tuple):
                response, status_code = outcome
            else:
                response, status_code = outcome, getattr(outcome, "status_code", 200)
            data = response.get_json(silent=True) if hasattr(response, "get_json") else outcome
        with RUNTIME_JOBS_LOCK:
            RUNTIME_JOBS[job_id].update({
                "status": "COMPLETED" if 200 <= int(status_code) < 300 else "FAILED",
                "data": data,
                "http_status": int(status_code),
            })
    except Exception as exc:
        print(
            f"AIPP_RUNTIME_JOB_FAILED job_id={job_id} type={type(exc).__name__} "
            f"message={str(exc)[:500]}",
            flush=True,
        )
        with RUNTIME_JOBS_LOCK:
            RUNTIME_JOBS[job_id].update({
                "status": "FAILED",
                "data": {"ok": False, "error": str(exc)},
                "http_status": 500,
            })


@app.post("/api/run")
def run():
    body = request.get_json(silent=True) or {}
    auth_error = _require_runtime_token(body)
    if auth_error:
        return auth_error
    if body.pop("_aipp_background_execution", False):
        return _execute_run(body)
    command = str(body.get("command") or "BAŞLA").upper()
    if command not in {"BAŞLA", "PILOT"}:
        return _execute_run(body)

    with RUNTIME_JOBS_LOCK:
        active_id = next(
            (job_id for job_id, job in RUNTIME_JOBS.items() if job.get("status") == "RUNNING"),
            None,
        )
        if active_id:
            return jsonify({"ok": True, "job_id": active_id, "status": "RUNNING", "reused_job": True}), 202
        while len(RUNTIME_JOBS) >= 100:
            removable = next(
                (job_id for job_id, job in RUNTIME_JOBS.items() if job.get("status") != "RUNNING"),
                None,
            )
            if removable is None:
                return jsonify({"ok": False, "error": "Runtime job capacity reached; retry after an active scan finishes."}), 429
            RUNTIME_JOBS.pop(removable, None)
        job_id = uuid.uuid4().hex
        RUNTIME_JOBS[job_id] = {"status": "RUNNING"}
    payload = dict(body)
    payload["_aipp_background_execution"] = True
    threading.Thread(target=_run_runtime_job, args=(job_id, payload), daemon=True).start()
    return jsonify({"ok": True, "job_id": job_id, "status": "RUNNING"}), 202


@app.get("/api/jobs/<job_id>")
def runtime_job_status(job_id):
    auth_error = _require_runtime_token()
    if auth_error:
        return auth_error
    with RUNTIME_JOBS_LOCK:
        job = RUNTIME_JOBS.get(job_id)
        if not job:
            return jsonify({"ok": False, "error": "Runtime job not found; the service may have restarted."}), 404
        snapshot = dict(job)
    if snapshot["status"] == "RUNNING":
        return jsonify({"ok": True, "job_id": job_id, "status": "RUNNING"}), 200
    if snapshot["status"] == "FAILED":
        # Job status is a successful status lookup even when the job itself failed.
        # Return an envelope so the panel can distinguish FAILED from transport errors
        # and preserve the actual failure reason for the operator.
        return jsonify({
            "ok": False,
            "job_id": job_id,
            "status": "FAILED",
            "data": snapshot.get("data") or {"ok": False, "error": "Runtime scan failed."},
            "http_status": int(snapshot.get("http_status") or 500),
        }), 200
    return jsonify({"ok": True, "job_id": job_id, "status": "COMPLETED", "data": snapshot.get("data")}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
