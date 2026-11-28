# drive.py — all Google Drive logic lives here (concern-split from the agent loop).
# Auth is shared from the original list_drive.py pattern. The service object is
# built ONCE at module load — re-authing per call would spawn browser prompts
# mid-run. Only what list_folder needs lives here for now; download/sha256
# helpers come later.
import os
import sys
import threading

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from googleapiclient.discovery import build

from core.paths import CREDENTIALS_PATH, TOKEN_PATH

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER_MIME = "application/vnd.google-apps.folder"

# Native Google Editors files (Docs/Sheets/Slides) have no binary body — get_media
# 403s with "Use Export with Docs Editors files". They must be fetched via
# export_media, which renders them to a real format. We export to PDF so the file
# rejoins the normal pipeline (hash → pdf_mode_detector → text/image translate)
# exactly like a binary PDF. Any Google-native mime maps to PDF; unknown native
# types fall through to PDF too (the safe, universally-supported export target).
_GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."
_EXPORT_MIME = "application/pdf"

# Transient errors (dropped sockets, SSL resets, 5xx) over a long run must not
# kill the loop. googleapiclient retries these with exponential backoff when
# .execute(num_retries=...) is set. BrokenPipeError is an OSError subclass and
# is covered by that retry path.
_NUM_RETRIES = 5


class DriveAuthRequired(RuntimeError):
    """The stored Google token is missing or dead and a browser sign-in is
    needed, but this process may not wait for one (or waited and got none)."""


# Seconds to wait for the browser sign-in. Set by scripts/run_agent.sh for
# "Run now" (--force) runs, where the owner is at the keyboard.
INTERACTIVE_ENV = "TARGUM_DRIVE_INTERACTIVE_AUTH"
_TTY_SIGNIN_TIMEOUT = 300
EXIT_SIGNIN_NEEDED = 3   # `python -m core.drive` exit status, read by run_agent.sh


def _signin_timeout():
    """Seconds this process may wait for a browser sign-in, or None when it
    must not start one. Allowed from a terminal, or when INTERACTIVE_ENV holds
    a positive number of seconds. A scheduled launchd run has neither: the
    2026-11-26 run waited 44 hours on a sign-in nobody saw."""
    raw = os.environ.get(INTERACTIVE_ENV, "").strip()
    if raw:
        try:
            seconds = int(raw)
        except ValueError:
            return None
        return seconds if seconds > 0 else None
    try:
        return _TTY_SIGNIN_TIMEOUT if sys.stdin.isatty() else None
    except (AttributeError, ValueError):   # stdin closed or replaced
        return None


def get_credentials():
    creds = None
    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if not creds or not creds.valid:
        why = "no stored Google token"
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                # Refresh token revoked/expired (invalid_grant): the cached token
                # is dead, so drop it; a browser sign-in is the only way back.
                why = f"Google refused the stored token ({e.args[0] if e.args else e})"
                creds = None
        if not creds or not creds.valid:
            timeout = _signin_timeout()
            if timeout is None:
                raise DriveAuthRequired(
                    f"{why}; a browser sign-in is needed and this run may not "
                    "wait for one")
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
            try:
                creds = flow.run_local_server(port=0, timeout_seconds=timeout)
            except WSGITimeoutError as e:
                raise DriveAuthRequired(
                    f"{why}; no browser sign-in within {timeout}s") from e
        with open(TOKEN_PATH, "w") as f:
            f.write(creds.to_json())
    return creds


# Built lazily on first use (not at import) so `import drive` doesn't trigger
# OAuth — keeps Drive logic importable without credentials (tests, pre-pass).
# Credentials are created ONCE (no re-auth mid-run, lock so a cold start can't
# trigger two interactive OAuth flows); the service object is PER-THREAD —
# googleapiclient services ride on httplib2, which is not thread-safe, and the
# SDK path downloads concurrently via asyncio.to_thread (a shared service there
# fails with corrupted responses, e.g. "'NoneType' object has no attribute
# 'read'").
_creds = None
_creds_lock = threading.Lock()
_local = threading.local()


def get_service():
    service = getattr(_local, "service", None)
    if service is None:
        global _creds
        with _creds_lock:
            if _creds is None:
                _creds = get_credentials()
        service = build("drive", "v3", credentials=_creds)
        _local.service = service
    return service


def download_bytes(file_id):
    """Download a Drive file's raw bytes, VERIFIED COMPLETE against Drive's own
    `size` metadata. Reuses the module-level service — no re-auth.

    Why the verify loop: a dropped connection can make get_media().execute()
    return SILENTLY TRUNCATED bytes — it succeeds with a short body and raises
    nothing, so execute(num_retries=…) never re-attempts (that retry only covers
    exceptions raised *during* the request). Truncated bytes then get hashed and
    translated, silently corrupting the vault (the run-2 casualty). So we compare
    the downloaded length to Drive's reported size and re-download on mismatch,
    raising if it never completes — the caller (read_file_logic) turns the raise
    into status:'error' rather than translating a partial file."""
    meta = get_service().files().get(
        fileId=file_id, fields="size, mimeType"
    ).execute(num_retries=_NUM_RETRIES)

    # Native Google Editors files have no downloadable body — export them to PDF
    # instead. export_media reports no size, so there's nothing to length-verify;
    # the API returns the whole rendered PDF or raises (retried via num_retries).
    if meta.get("mimeType", "").startswith(_GOOGLE_NATIVE_PREFIX):
        return get_service().files().export_media(
            fileId=file_id, mimeType=_EXPORT_MIME
        ).execute(num_retries=_NUM_RETRIES)

    size = meta.get("size")
    expected = int(size) if size is not None else None  # Google-native files lack size

    last_len = None
    for _ in range(_NUM_RETRIES + 1):
        data = get_service().files().get_media(fileId=file_id).execute(num_retries=_NUM_RETRIES)
        # expected is None only for non-binary Google files (never our PDFs) —
        # nothing to verify against, so accept.
        if expected is None or len(data) == expected:
            return data
        last_len = len(data)  # short read → loop and re-download
    raise IOError(
        f"download_bytes: {file_id} truncated after {_NUM_RETRIES + 1} attempts — "
        f"got {last_len} bytes, Drive reports {expected}"
    )


def file_md5(file_id):
    """Drive's md5Checksum for a file — a content-derived checksum that changes
    ONLY when the bytes change (sync-immune, unlike modifiedTime which churns on
    the synced notebook folder). Cheap metadata call, NO byte download. Returns
    None for native Google Docs (Sheets/Docs/Slides have no md5Checksum) — our
    corpus is all binary PDFs, so that's the rare fall-through case."""
    meta = get_service().files().get(
        fileId=file_id, fields="md5Checksum"
    ).execute(num_retries=_NUM_RETRIES)
    return meta.get("md5Checksum")  # None → native Google file → gate N/A


def file_meta(file_id):
    """md5Checksum + modifiedTime in ONE metadata call, no byte download.
    md5 is the freshness signal for binary files; modifiedTime is the fallback
    for native Google files, which have no md5 (see dedup.modified_unchanged).
    Returns {"md5Checksum": ...|absent, "modifiedTime": ...}."""
    return get_service().files().get(
        fileId=file_id, fields="md5Checksum, modifiedTime"
    ).execute(num_retries=_NUM_RETRIES)


def folder_name(folder_id):
    """The Drive name of one folder (or file). Cheap metadata call."""
    return get_service().files().get(
        fileId=folder_id, fields="name"
    ).execute(num_retries=_NUM_RETRIES)["name"]


def list_folder_children(folder_id, include_md5=False):
    """Direct children of a Drive folder — NOT recursive. The agent walks the
    tree itself via repeated calls. Paginates so 100+ file folders don't truncate.
    Returns [{name, id, type, mime_type}] where type is "folder" or "file".

    include_md5=True additionally requests md5Checksum + modifiedTime and adds
    them to each child dict (md5 is None for folders / native Google files;
    modifiedTime is their freshness fallback). Used by the deterministic
    pre-pass (prepass.py) to diff bytes vs the manifest WITHOUT downloading. The
    agent's list_folder tool leaves it False, so its tool result is unchanged."""
    fields_files = "id, name, mimeType" + (
        ", md5Checksum, modifiedTime" if include_md5 else "")
    query = f"'{folder_id}' in parents and trashed = false"
    children = []
    page_token = None
    while True:
        resp = get_service().files().list(
            q=query,
            fields=f"nextPageToken, files({fields_files})",
            pageSize=100,
            pageToken=page_token,
        ).execute(num_retries=_NUM_RETRIES)
        for f in resp.get("files", []):
            mime = f["mimeType"]
            child = {
                "name": f["name"],
                "id": f["id"],
                "type": "folder" if mime == FOLDER_MIME else "file",
                "mime_type": mime,
            }
            if include_md5:
                child["md5Checksum"] = f.get("md5Checksum")  # None for folders/native
                child["modifiedTime"] = f.get("modifiedTime")
            children.append(child)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return children


if __name__ == "__main__":
    # Sign-in check for scripts/run_agent.sh: `python -m core.drive`.
    # Exit 0 = token usable (refreshed, or signed in when that is allowed),
    # EXIT_SIGNIN_NEEDED = a browser sign-in is needed, 1 = anything else
    # (network, missing credentials.json) — the wrapper treats 1 as inconclusive.
    try:
        get_credentials()
    except DriveAuthRequired as e:
        print(f"Drive sign-in needed: {e}", file=sys.stderr)
        sys.exit(EXIT_SIGNIN_NEEDED)
    except Exception as e:
        print(f"Drive sign-in check failed: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
    print("Drive sign-in OK")
