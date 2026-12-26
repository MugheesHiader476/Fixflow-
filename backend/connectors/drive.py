"""Drive v3 changes and structure-preserving Workspace exports, including shared drives."""

import json
from pathlib import PurePosixPath
from urllib.parse import quote
from uuid import uuid4

from backend.connectors.base import OAuthConnector
from backend.connectors.core import ConnectorError, cursor_record, number, record, records, string, strings
from backend.schemas.connectors import (
    Credentials,
    FetchResult,
    Provider,
    QueryResult,
    QuerySpec,
    Resource,
    ResourcePage,
    Selection,
    SyncPage,
)

FILE_FIELDS = (
    "id,name,mimeType,version,createdTime,modifiedTime,owners,parents,driveId,"
    "permissions,trashed,capabilities(canDownload)"
)
EXPORTS = {
    "application/vnd.google-apps.document": (
        ".docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    "application/vnd.google-apps.spreadsheet": (
        ".xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    "application/vnd.google-apps.presentation": (
        ".pptx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ),
}
FOLDER = "application/vnd.google-apps.folder"


def file_resource(file: dict[str, object]) -> Resource:
    identifier, mime = string(file["id"]), string(file["mimeType"])
    return Resource(
        id=("folder:" if mime == FOLDER else "file:") + identifier,
        name=string(file["name"]),
        kind="folder" if mime == FOLDER else "drive_file",
        version=string(file.get("version", file.get("modifiedTime", "unknown"))),
        parent_id=next(iter(strings(file.get("parents", []))), None),
        metadata={
            "file_id": identifier,
            "mime_type": mime,
            "parents": file.get("parents", []),
            "shared_drive": file.get("driveId"),
            "owners": file.get("owners", []),
            "created_at": file.get("createdTime"),
            "updated_at": file.get("modifiedTime"),
            "provider_permissions": file.get("permissions"),
            "can_download": record(file.get("capabilities", {})).get("canDownload"),
        },
    )


def drive_id(value: str) -> str:
    identifier = value.split(":", 1)[-1]
    if not identifier or len(identifier) > 300 or not all(c.isalnum() or c in "_-" for c in identifier):
        raise ConnectorError("invalid_resource", "Invalid Drive resource identifier")
    return identifier


class GoogleDriveConnector(OAuthConnector):
    provider: Provider = "google_drive"
    authorization_endpoint = "https://accounts.google.com/o/oauth2/v2/auth"
    exchange_endpoint = "https://oauth2.googleapis.com/token"
    api_root = "https://www.googleapis.com/drive/v3"
    scopes = (
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/drive.readonly",
    )
    # Create and edit only the files FixFlow itself creates; existing files stay read-only.
    write_scope = "https://www.googleapis.com/auth/drive.file"

    @property
    def authorization_scopes(self) -> tuple[str, ...]:
        return self.scopes + ((self.write_scope,) if self.config.drive_write_enabled else ())

    async def create_document(self, title: str, text: str) -> str:
        """Create one owner-approved Google Doc in My Drive from plain text; never retried."""
        boundary = "fixflow-" + uuid4().hex
        metadata = json.dumps({"name": title, "mimeType": "application/vnd.google-apps.document"})
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{metadata}\r\n"
            f"--{boundary}\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n{text}\r\n--{boundary}--\r\n"
        ).encode()
        result = record(
            await self.http.request(
                "POST",
                "https://www.googleapis.com/upload/drive/v3/files",
                token=await self.access_token(),
                params={"uploadType": "multipart", "fields": "id"},
                content=body,
                headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                retry=False,
            )
        )
        return drive_id(string(result["id"]))

    async def handle_callback(self, code: str, verifier: str) -> tuple[Credentials, str, str, dict[str, object]]:
        credentials = await self.exchange(code, verifier)
        identity = record(
            await self.http.request(
                "GET",
                "https://openidconnect.googleapis.com/v1/userinfo",
                token=credentials.access_token.get_secret_value(),
            )
        )
        await self.get("/about", {"fields": "user"}, token=credentials.access_token.get_secret_value())
        return credentials, string(identity["sub"]), string(identity["email"]), {"email": string(identity["email"])}

    async def list_resources(self, cursor: str | None = None, *, limit: int | None = None) -> ResourcePage:
        state = cursor_record(cursor) if cursor else {"phase": "drives"}
        if state.get("phase") not in {"drives", "files"}:
            raise ConnectorError("invalid_query", "Resource discovery cursor is invalid")
        params: dict[str, str | int] = {"pageSize": min(self.config.page_size, limit or self.config.page_size)}
        if state.get("token"):
            params["pageToken"] = string(state["token"])
        if state.get("phase") == "drives":
            result = await self.get("/drives", params)
            refs = [
                Resource(id="drive:" + string(d["id"]), name=string(d["name"]), kind="shared_drive")
                for d in records(result.get("drives", []))
            ]
            if result.get("nextPageToken"):
                next_state = {"phase": "drives", "token": result["nextPageToken"]}
                return ResourcePage(resources=refs, next_cursor=json.dumps(next_state))
            if refs:
                return ResourcePage(resources=refs, next_cursor=json.dumps({"phase": "files"}))
            # Without shared drives an empty first page reads as "no access"; list My Drive files at once.
            params.pop("pageToken", None)
        params.update(
            q="trashed=false",
            fields=f"nextPageToken,files({FILE_FIELDS})",
            supportsAllDrives="true",
            includeItemsFromAllDrives="true",
        )
        result = await self.get("/files", params)
        token = result.get("nextPageToken")
        return ResourcePage(
            resources=[file_resource(f) for f in records(result.get("files", []))],
            next_cursor=json.dumps({"phase": "files", "token": token}) if token else None,
        )

    async def initial_sync(self, selection: Selection, state: dict[str, object]) -> SyncPage:
        start = (
            state.get("start_token")
            or (await self.get("/changes/startPageToken", {"supportsAllDrives": "true"}))["startPageToken"]
        )
        index = number(state.get("index", 0))
        known = strings(state.get("folders", []))
        queue = strings(state.get("folder_queue", []))
        drive_tokens = record(state.get("drive_tokens", {}))
        if not queue and index >= len(selection.resource_ids):
            return SyncPage(
                complete=True, checkpoint={"page_token": start, "folders": known, "drive_tokens": drive_tokens}
            )
        if not queue:
            queue = [selection.resource_ids[index]]
            index += 1
        current = queue[0]
        identifier = drive_id(current)
        file = None
        if not state.get("list_token"):
            if current.startswith("drive:"):
                shared_drive = identifier
            else:
                file = await self.get(
                    "/files/" + quote(identifier, safe=""), {"fields": FILE_FIELDS, "supportsAllDrives": "true"}
                )
                shared_drive = string(file["driveId"]) if file.get("driveId") else ""
            if shared_drive and string(shared_drive) not in drive_tokens:
                marker = await self.get(
                    "/changes/startPageToken", {"supportsAllDrives": "true", "driveId": string(shared_drive)}
                )
                drive_tokens = {**drive_tokens, string(shared_drive): string(marker["startPageToken"])}
        if current.startswith("file:"):
            if file is None:
                raise ConnectorError("invalid_resource", "Drive file metadata is unavailable")
            next_state = {
                "start_token": start,
                "index": index,
                "folders": known,
                "folder_queue": queue[1:],
                "drive_tokens": drive_tokens,
            }
            ref = file_resource(file)
            return SyncPage(
                resources=[ref] if file.get("trashed") is not True and self.matches_type(ref, selection) else [],
                next_state=next_state,
                checkpoint={"page_token": start, "folders": known, "drive_tokens": drive_tokens},
                complete=index >= len(selection.resource_ids) and len(queue) == 1,
            )
        params: dict[str, str | int] = {
            "pageSize": self.config.page_size,
            "fields": f"nextPageToken,files({FILE_FIELDS})",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "q": "trashed=false",
        }
        if current.startswith("drive:"):
            params.update(corpora="drive", driveId=identifier)
        else:
            # Query syntax is constructed only from validated IDs, never raw user query text.
            params["q"] = f"trashed=false and '{identifier}' in parents"
            known = list(dict.fromkeys([*known, identifier]))
        if state.get("list_token"):
            params["pageToken"] = string(state["list_token"])
        result = await self.get("/files", params)
        refs = [file_resource(file) for file in records(result.get("files", []))]
        children = [ref.id for ref in refs if ref.kind == "folder" and drive_id(ref.id) not in known]
        known = list(dict.fromkeys([*known, *(drive_id(ref.id) for ref in refs if ref.kind == "folder")]))
        if len(known) > self.config.max_sync_resources:
            raise ConnectorError("too_large", "Selected folder tree exceeds the configured synchronization limit")
        token = result.get("nextPageToken")
        remaining = queue.copy() if token else queue[1:]
        # Shared drive listing already covers descendants; folder selections need breadth-first traversal.
        if not current.startswith("drive:"):
            remaining = list(dict.fromkeys([*remaining, *children]))
        next_state = {
            "start_token": start,
            "index": index,
            "list_token": token or "",
            "folder_queue": remaining,
            "folders": known,
            "drive_tokens": drive_tokens,
        }
        return SyncPage(
            resources=[ref for ref in refs if ref.kind != "folder" and self.matches_type(ref, selection)],
            next_state=next_state,
            checkpoint={"page_token": start, "folders": known, "drive_tokens": drive_tokens},
            complete=not token and not remaining and index >= len(selection.resource_ids),
        )

    @staticmethod
    def matches_type(resource: Resource, selection: Selection) -> bool:
        return not selection.mime_types or resource.metadata.get("mime_type") in selection.mime_types

    async def scan_subtree(self, selection: Selection, state: dict[str, object]) -> SyncPage:
        """List one page of a folder that entered the selected tree, instead of re-scanning everything."""
        subtree = strings(state.get("subtree", []))
        folders = strings(state.get("folders", []))
        drive_tokens = record(state.get("drive_tokens", {}))
        current = drive_id(subtree[0])
        params: dict[str, str | int] = {
            "pageSize": self.config.page_size,
            "fields": f"nextPageToken,files({FILE_FIELDS})",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            # Query syntax is constructed only from validated IDs, never raw user query text.
            "q": f"trashed=false and '{current}' in parents",
        }
        if state.get("subtree_page"):
            params["pageToken"] = string(state["subtree_page"])
        result = await self.get("/files", params)
        refs = [file_resource(file) for file in records(result.get("files", []))]
        children = [drive_id(ref.id) for ref in refs if ref.kind == "folder" and drive_id(ref.id) not in folders]
        folders = list(dict.fromkeys([*folders, *children]))
        if len(folders) > self.config.max_sync_resources:
            raise ConnectorError("too_large", "Selected folder tree exceeds the configured synchronization limit")
        token = result.get("nextPageToken")
        remaining = [*(subtree if token else subtree[1:]), *("folder:" + child for child in children)]
        feeds = ["", *sorted(drive_tokens)]
        checkpoint = {"page_token": state.get("page_token"), "folders": folders, "drive_tokens": drive_tokens}
        return SyncPage(
            resources=[ref for ref in refs if ref.kind != "folder" and self.matches_type(ref, selection)],
            next_state={
                **checkpoint,
                "feed_index": state.get("feed_index", 0),
                "subtree": remaining,
                "subtree_page": token or "",
            },
            checkpoint=checkpoint,
            complete=not remaining and number(state.get("feed_index", 0)) >= len(feeds),
        )

    async def incremental_sync(self, selection: Selection, state: dict[str, object]) -> SyncPage:
        if strings(state.get("subtree", [])):
            return await self.scan_subtree(selection, state)
        drive_tokens = record(state.get("drive_tokens", {}))
        # User and shared-drive change IDs have different namespaces. Never use a
        # user cursor for a shared drive, or advance one feed past another.
        if any(drive_id(value) not in drive_tokens for value in selection.resource_ids if value.startswith("drive:")):
            return (await self.initial_sync(selection, {})).model_copy(update={"reconcile": True})
        feeds = ["", *sorted(drive_tokens)]
        feed_index = number(state.get("feed_index", 0))
        if feed_index >= len(feeds):
            # Every feed was read before a subtree scan finished; nothing is left for this run.
            checkpoint = {key: state.get(key) for key in ("page_token", "folders", "drive_tokens")}
            return SyncPage(next_state=state, checkpoint=checkpoint, complete=True)
        feed = feeds[feed_index]
        marker = drive_tokens.get(feed) if feed else state.get("page_token")
        if not marker:
            return await self.initial_sync(selection, {})
        params: dict[str, str | int] = {
            "pageToken": string(marker),
            "pageSize": self.config.page_size,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "fields": f"nextPageToken,newStartPageToken,changes(changeType,driveId,fileId,removed,file({FILE_FIELDS}))",
        }
        if feed:
            params["driveId"] = feed
        try:
            result = await self.get("/changes", params)
        except ConnectorError as error:
            if error.code == "stale_cursor":
                return (await self.initial_sync(selection, {})).model_copy(update={"reconcile": True})
            raise
        folders = strings(state.get("folders", []))
        selected_drives = {drive_id(value) for value in selection.resource_ids if value.startswith("drive:")}
        refs: list[Resource] = []
        removed: list[str] = []
        entered: list[str] = []
        for change in records(result.get("changes", [])):
            if change.get("changeType") == "drive":
                return (await self.initial_sync(selection, {})).model_copy(update={"reconcile": True})
            identifier = "file:" + string(change["fileId"])
            if change.get("removed") is True:
                if string(change["fileId"]) in folders:
                    return (await self.initial_sync(selection, {})).model_copy(update={"reconcile": True})
                removed.append(identifier)
                continue
            file = record(change["file"])
            ref = file_resource(file)
            if ref.kind == "folder":
                outcome = self.folder_change(file, selection, folders, selected_drives)
                if outcome == "reconcile":
                    return (await self.initial_sync(selection, {})).model_copy(update={"reconcile": True})
                if outcome == "entered":
                    # Files below it are listed by a subtree scan; later changes in this page see it now.
                    folders = [*folders, string(file["id"])]
                    entered.append("folder:" + string(file["id"]))
                continue
            eligible = (
                identifier in selection.resource_ids
                or bool(set(strings(file.get("parents", []))) & set(folders))
                or file.get("driveId") in selected_drives
            )
            if file.get("trashed") is True or not eligible or not self.matches_type(ref, selection):
                removed.append(identifier)
            else:
                refs.append(ref)
        token = result.get("nextPageToken") or result.get("newStartPageToken")
        if not token:
            raise ConnectorError("invalid_response", "Drive change feed omitted its continuation token")
        if feed:
            drive_tokens = {**drive_tokens, feed: string(token)}
        checkpoint = {
            "page_token": state.get("page_token") if feed else token,
            "folders": folders,
            "drive_tokens": drive_tokens,
        }
        next_index = feed_index if result.get("nextPageToken") else feed_index + 1
        return SyncPage(
            resources=refs,
            deleted_ids=removed,
            next_state={**checkpoint, "feed_index": next_index, "subtree": entered, "subtree_page": ""},
            checkpoint=checkpoint,
            complete=next_index >= len(feeds) and not entered,
        )

    @staticmethod
    def folder_change(
        file: dict[str, object], selection: Selection, folders: list[str], selected_drives: set[str]
    ) -> str:
        """Decide what a folder change needs: nothing, a subtree scan, or a full reconciliation.

        A full reconciliation is kept only where descendants may have left the selection.
        """
        identifier = string(file["id"])
        known = identifier in folders
        in_drive = file.get("driveId") in selected_drives
        if file.get("trashed") is True:
            return "reconcile" if known or in_drive else "ignore"
        if in_drive:
            # Shared-drive selections match descendants by drive, so moves and renames inside need nothing.
            return "ignore"
        inside = "folder:" + identifier in selection.resource_ids or bool(
            set(strings(file.get("parents", []))) & (set(folders) - {identifier})
        )
        if known:
            return "ignore" if inside else "reconcile"
        return "entered" if inside else "ignore"

    async def fetch_resource(self, resource: Resource, selection: Selection) -> FetchResult:
        identifier = drive_id(resource.id)
        file = await self.get(
            "/files/" + quote(identifier, safe=""), {"fields": FILE_FIELDS, "supportsAllDrives": "true"}
        )
        if file.get("trashed") is True:
            return FetchResult(removed_ids=[resource.id])
        capabilities = record(file.get("capabilities", {}))
        if capabilities.get("canDownload") is False:
            raise ConnectorError("inaccessible", "Drive file owner disabled downloads")
        ref = file_resource(file)
        if not self.matches_type(ref, selection):
            return FetchResult(removed_ids=[resource.id])
        mime = string(file["mimeType"])
        if mime == FOLDER or (mime.startswith("application/vnd.google-apps.") and mime not in EXPORTS):
            raise ConnectorError("unsupported", "This Drive resource does not support document export")
        permissions = records(file.get("permissions", []))
        if file.get("driveId"):
            permissions = []
            params: dict[str, str | int] = {
                "supportsAllDrives": "true",
                "fields": "nextPageToken,permissions(id,type,role,emailAddress,domain)",
                "pageSize": 100,
            }
            while True:
                result = await self.get("/files/" + quote(identifier, safe="") + "/permissions", params)
                permissions.extend(records(result.get("permissions", [])))
                if len(permissions) > self.config.max_sync_resources:
                    raise ConnectorError("too_large", "Drive permission list exceeds the configured limit")
                if not result.get("nextPageToken"):
                    break
                params["pageToken"] = string(result["nextPageToken"])
            ref.metadata["provider_permissions"] = permissions
        name = string(file["name"])
        if mime in EXPORTS:
            extension, export_mime = EXPORTS[mime]
            filename = PurePosixPath(name).stem + extension
            data = await self.download("/files/" + quote(identifier, safe="") + "/export", {"mimeType": export_mime})
            ref.metadata["original_mime_type"] = mime
            mime = export_mime
        else:
            filename = name
            data = await self.download(
                "/files/" + quote(identifier, safe=""), {"alt": "media", "supportsAllDrives": "true"}
            )
        return FetchResult(envelopes=[await self.binary(ref, data, filename, mime, permissions=permissions)])

    async def handle_event(self, event: dict[str, object]) -> list[Resource]:
        return []  # Channel notifications wake the authoritative changes feed.

    async def structured_query(self, query: QuerySpec, selection: Selection) -> QueryResult:
        if query.sender or query.recipient or query.start_date or query.end_date:
            raise ConnectorError("invalid_query", "Drive structured queries support selected resource discovery only")
        selected = [query.resource_id] if query.resource_id else selection.resource_ids
        if not set(selected) <= set(selection.resource_ids):
            raise ConnectorError("inaccessible", "Query references an unselected Drive resource")
        page = await self.list_resources(query.cursor, limit=query.limit)
        resources = [ref for ref in page.resources if ref.id in selected]
        return QueryResult(
            resources=resources if query.operation == "list" else [],
            count=len(resources),
            exact=page.next_cursor is None,
            next_cursor=page.next_cursor,
        )

    async def health_check(self) -> bool:
        await self.get("/about", {"fields": "user"})
        return True
