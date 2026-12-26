"""GitHub App access is restricted to repositories authorized by both the user and installation."""

import json
import mimetypes
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import PurePosixPath
from urllib.parse import quote

import jwt

from backend.connectors.base import OAuthConnector
from backend.connectors.core import ConnectorError, cursor_record, number, record, records, string, unbase64
from backend.processing.pipeline.inspection import CODE_LANGUAGES, EXTENSIONS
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
from backend.schemas.pipeline import digest


class GitHubConnector(OAuthConnector):
    provider: Provider = "github"
    authorization_endpoint = "https://github.com/login/oauth/authorize"
    exchange_endpoint = "https://github.com/login/oauth/access_token"
    api_root = "https://api.github.com"

    @property
    def observed_installations(self) -> dict[str, object]:
        return getattr(self, "_observed_installations", {})

    def api_headers(self) -> dict[str, str]:
        return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": self.config.github_api_version}

    async def array(
        self, path: str, params: dict[str, str | int] | None = None, *, token: str | None = None
    ) -> list[dict[str, object]]:
        result = records(
            await self.http.request(
                "GET",
                self.api_root + path,
                token=token or await self.access_token(),
                params=params,
                headers=self.api_headers(),
            )
        )
        await self.success()
        return result

    async def handle_callback(self, code: str, verifier: str) -> tuple[Credentials, str, str, dict[str, object]]:
        credentials = await self.exchange(code, verifier)
        user = await self.get("/user", token=credentials.access_token.get_secret_value())
        return credentials, str(number(user["id"])), string(user["login"]), {"login": string(user["login"])}

    async def list_resources(self, cursor: str | None = None) -> ResourcePage:
        state = cursor_record(cursor)
        installation_page = number(state.get("installation_page", 1))
        installation_ids = state.get("installations")
        total = number(state.get("total", 0))
        if installation_ids is None:
            result = await self.get("/user/installations", {"per_page": 100, "page": installation_page})
            installation_ids = [
                number(item["id"])
                for item in records(result.get("installations", []))
                if str(item.get("app_id")) == self.config.github_app_id
            ]
            total = number(result.get("total_count", 0))
        if not isinstance(installation_ids, list):
            raise ConnectorError("invalid_resource", "Invalid repository discovery cursor")
        index = number(state.get("index", 0))
        if index >= len(installation_ids):
            next_cursor = (
                json.dumps({"installation_page": installation_page + 1}) if installation_page * 100 < total else None
            )
            return ResourcePage(resources=[], next_cursor=next_cursor)
        installation = number(installation_ids[index])
        page = number(state.get("repository_page", 1))
        result = await self.get(
            f"/user/installations/{installation}/repositories", {"per_page": self.config.page_size, "page": page}
        )
        refs = [
            Resource(
                id=str(number(repo["id"])),
                name=string(repo["full_name"]),
                kind="repository",
                metadata={
                    "full_name": string(repo["full_name"]),
                    "installation_id": installation,
                    "default_branch": string(repo["default_branch"]),
                    "private": repo.get("private", True),
                },
            )
            for repo in records(result.get("repositories", []))
        ]
        more = page * self.config.page_size < number(result.get("total_count", 0))
        next_state = {
            "installations": installation_ids,
            "index": index if more else index + 1,
            "repository_page": page + 1 if more else 1,
            "installation_page": installation_page,
            "total": total,
        }
        complete = not more and index + 1 >= len(installation_ids) and installation_page * 100 >= total
        return ResourcePage(resources=refs, next_cursor=None if complete else json.dumps(next_state))

    async def repository(self, identifier: str) -> dict[str, object]:
        if not identifier.isdigit():
            raise ConnectorError("invalid_resource", "Choose an authorized repository ID")
        repo = await self.get("/repositories/" + identifier)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", string(repo["full_name"])):
            raise ConnectorError("invalid_response", "Provider returned an invalid repository name")
        return repo

    def repository_access(self, repo: dict[str, object]) -> list[dict[str, object]]:
        return [
            {
                "type": "user",
                "id": self.account.external_account_id if self.account else "",
                "role": "reader",
                "repository_id": str(number(repo["id"])),
                "private": repo.get("private"),
                "user_permissions": repo.get("permissions"),
            }
        ]

    def app_jwt(self) -> str:
        if self.config.github_private_key is None or self.config.github_app_id is None:
            raise ConnectorError("not_configured", "GitHub App signing is not configured")
        now = int(time.time())
        try:
            return jwt.encode(
                {"iat": now - 60, "exp": now + 540, "iss": self.config.github_app_id},
                self.config.github_private_key.get_secret_value().replace("\\n", "\n"),
                algorithm="RS256",
            )
        except (ValueError, jwt.PyJWTError) as error:
            raise ConnectorError("not_configured", "GitHub App signing key is invalid") from error

    async def installation_token(self, repo: dict[str, object], selection: Selection) -> str:
        # The user-token repository probe has already enforced the user's current access.
        installation = await self.get("/repos/" + string(repo["full_name"]) + "/installation", token=self.app_jwt())
        if str(installation.get("app_id")) != self.config.github_app_id:
            raise ConnectorError("inaccessible", "Repository is not installed for this GitHub App")
        self._observed_installations = {
            **self.observed_installations,
            str(number(repo["id"])): number(installation["id"]),
        }
        permissions: dict[str, object] = {"metadata": "read"}
        if set(selection.categories) & {"code", "commits", "releases"}:
            permissions["contents"] = "read"
        if "issues" in selection.categories:
            permissions["issues"] = "read"
        if "pull_requests" in selection.categories:
            permissions["pull_requests"] = "read"
        result = record(
            await self.http.request(
                "POST",
                f"{self.api_root}/app/installations/{number(installation['id'])}/access_tokens",
                token=self.app_jwt(),
                payload={"repository_ids": [number(repo["id"])], "permissions": permissions},
                headers=self.api_headers(),
            )
        )
        return string(result["token"])

    async def write_token(self, repo: dict[str, object], *, contents: bool = False) -> str:
        """Short-lived token for one repository, minted per owner-approved action: comments, or a pull request."""
        if not self.config.github_write_enabled:
            raise ConnectorError("missing_scope", "Enable GitHub comments on the server first")
        installation = await self.get("/repos/" + string(repo["full_name"]) + "/installation", token=self.app_jwt())
        if str(installation.get("app_id")) != self.config.github_app_id:
            raise ConnectorError("inaccessible", "Repository is not installed for this GitHub App")
        try:
            result = record(
                await self.http.request(
                    "POST",
                    f"{self.api_root}/app/installations/{number(installation['id'])}/access_tokens",
                    token=self.app_jwt(),
                    payload={
                        "repository_ids": [number(repo["id"])],
                        "permissions": {
                            "metadata": "read",
                            "issues": "write",
                            "pull_requests": "write",
                            **({"contents": "write"} if contents else {}),
                        },
                    },
                    headers=self.api_headers(),
                )
            )
        except ConnectorError as error:
            if error.code in {"inaccessible", "provider_error"}:
                raise ConnectorError(
                    "missing_scope",
                    "Give the GitHub App Issues and Pull requests write permission"
                    + (" and Contents write permission" if contents else "")
                    + ", then retry",
                ) from error
            raise
        return string(result["token"])

    async def comment(self, full_name: str, issue_number: int, body: str, token: str) -> str:
        result = record(
            await self.http.request(
                "POST",
                f"{self.api_root}/repos/{full_name}/issues/{issue_number}/comments",
                token=token,
                payload={"body": body},
                headers=self.api_headers(),
                retry=False,
            )
        )
        identifier = str(result.get("id", ""))
        if not identifier.isdigit():
            raise ValueError("Invalid GitHub comment identity")
        return identifier

    async def open_pull_request(
        self,
        full_name: str,
        change: dict[str, object],
        files: list[dict[str, object]],
        token: str,
        before_push: Callable[[], Awaitable[None]],
    ) -> str:
        """Commit the files on a new branch from the change's base commit and open a draft pull request."""
        api = f"{self.api_root}/repos/{full_name}"

        async def post(path: str, payload: dict[str, object]) -> dict[str, object]:
            return record(
                await self.http.request(
                    "POST", api + path, token=token, payload=payload, headers=self.api_headers(), retry=False
                )
            )

        tree: list[dict[str, object]] = []
        for item in files:
            entry: dict[str, object] = {"path": string(item["path"]), "mode": "100644", "type": "blob"}
            if item.get("content") is None:
                entry["sha"] = None
            else:
                blob = await post("/git/blobs", {"content": string(item["content"]), "encoding": "utf-8"})
                entry["sha"] = string(blob["sha"])
            tree.append(entry)
        base_sha = string(change["base_sha"])
        created_tree = await post("/git/trees", {"base_tree": base_sha, "tree": tree})
        commit = await post(
            "/git/commits",
            {"message": string(change["title"]), "tree": string(created_tree["sha"]), "parents": [base_sha]},
        )
        await before_push()
        await post("/git/refs", {"ref": "refs/heads/" + string(change["branch"]), "sha": string(commit["sha"])})
        pull = await post(
            "/pulls",
            {
                "title": string(change["title"]),
                "head": string(change["branch"]),
                "base": string(change["base_branch"]),
                "body": string(change["body"]),
                "draft": True,
            },
        )
        identifier = str(pull.get("number", ""))
        if not identifier.isdigit():
            raise ValueError("Invalid pull request identity")
        return identifier

    async def create_release(
        self, full_name: str, release: dict[str, object], token: str, before_push: Callable[[], Awaitable[None]]
    ) -> str:
        """Create an owner-approved release as a GitHub draft: nothing is published or tagged until the owner
        publishes it on GitHub."""
        await before_push()
        result = record(
            await self.http.request(
                "POST",
                f"{self.api_root}/repos/{full_name}/releases",
                token=token,
                payload={
                    "tag_name": string(release["tag_name"]),
                    "target_commitish": string(release["target"]),
                    "name": string(release["name"]),
                    "body": string(release["body"]),
                    "draft": True,
                    "prerelease": False,
                },
                headers=self.api_headers(),
                retry=False,
            )
        )
        identifier = str(result.get("id", ""))
        if not identifier.isdigit():
            raise ValueError("Invalid release identity")
        return identifier

    async def code_inventory(
        self, name: str, head: str, state: dict[str, object]
    ) -> tuple[list[dict[str, object]], dict[str, object], bool]:
        """Persist each subtree/page so a truncated recursive tree remains resumable."""
        cache = records(state.get("tree_cache", []))
        queue = records(state.get("tree_queue", []))
        offset = number(state.get("tree_offset", 0))
        scanned = number(state.get("tree_scanned", 0))
        if not cache and not queue and not scanned:
            tree = await self.get(f"/repos/{name}/git/trees/{quote(head, safe='')}", {"recursive": "1"})
            if tree.get("truncated") is True:
                queue = [{"sha": head, "prefix": ""}]
            else:
                entries = records(tree.get("tree", []))
                scanned = len(entries)
                cache = [item for item in entries if item.get("type") == "blob"]
        elif not cache and queue:
            current, queue = queue[0], queue[1:]
            tree = await self.get(f"/repos/{name}/git/trees/{quote(string(current['sha']), safe='')}")
            if tree.get("truncated") is True:
                raise ConnectorError("too_large", "A single repository directory exceeds the provider tree limit")
            entries = records(tree.get("tree", []))
            scanned += len(entries)
            prefix = string(current["prefix"])
            for item in entries:
                path = prefix + string(item["path"])
                if item.get("type") == "tree":
                    queue.append({"sha": string(item["sha"]), "prefix": path + "/"})
                elif item.get("type") == "blob":
                    cache.append({**item, "path": path})
        if scanned > self.config.max_sync_resources:
            raise ConnectorError("too_large", "Repository exceeds the configured resource limit")
        items = cache[offset : offset + self.config.page_size]
        next_offset = offset + len(items)
        if next_offset >= len(cache):
            cache, next_offset = [], 0
        more = bool(cache or queue)
        return (
            items,
            {
                "tree_cache": cache,
                "tree_queue": queue,
                "tree_offset": next_offset,
                "tree_scanned": scanned,
            },
            more,
        )

    async def code_changes(self, name: str, base: str, head: str) -> list[dict[str, object]] | None:
        """Files changed between two heads, or None when only a full tree listing is safe.

        The compare API lists up to 300 files, and only a fast-forward guarantees that every
        change since the stored head is in that list (a force push may have dropped commits).
        """
        try:
            result = await self.get(
                f"/repos/{name}/compare/{quote(base, safe='')}...{quote(head, safe='')}", {"per_page": 1}
            )
        except ConnectorError as error:
            if error.code in {"not_found", "invalid_response"}:
                return None  # The old head no longer exists (history rewritten).
            raise
        files = records(result.get("files", []))
        if result.get("status") != "ahead" or len(files) >= 300:
            return None
        return files

    @staticmethod
    def code_ref(repo_id: str, branch: str, path: str, sha: str, metadata: dict[str, object]) -> Resource:
        return Resource(
            id=f"{repo_id}:file:{branch}:{path}",
            name=path,
            kind="source_file",
            parent_id=repo_id,
            version=sha,
            metadata={
                **metadata,
                "file_path": path,
                "blob_sha": sha,
                "sync_group": f"repository:{repo_id}:code:{branch}",
                "language": CODE_LANGUAGES.get(PurePosixPath(path).suffix.lower()),
                "file_role": "readme"
                if PurePosixPath(path).name.lower().startswith("readme")
                else "documentation"
                if PurePosixPath(path).suffix.lower() in {".md", ".rst", ".txt"}
                else "source",
            },
        )

    async def initial_sync(self, selection: Selection, state: dict[str, object]) -> SyncPage:
        index = number(state.get("index", 0))
        heads = record(state.get("heads", {}))
        since = state.get("since")
        started = state.get("started") or datetime.now(UTC).isoformat()
        checkpoint = {"since": started, "heads": heads}
        if index >= len(selection.resource_ids):
            return SyncPage(complete=True, checkpoint=checkpoint)
        repo_id = selection.resource_ids[index]
        repo = await self.repository(repo_id)
        name = string(repo["full_name"])
        branch = selection.branches.get(repo_id, string(repo.get("default_branch") or "main"))
        if repo_id in heads:
            head = string(heads[repo_id])
        else:
            try:
                branch_result = await self.get(f"/repos/{name}/branches/{quote(branch, safe='')}")
                head = string(record(branch_result["commit"])["sha"])
            except ConnectorError as error:
                if error.code != "not_found" or repo_id in selection.branches:
                    raise
                if await self.array(f"/repos/{name}/branches", {"per_page": 1}):
                    raise
                head = ""  # Empty repositories still have metadata, issues and releases.
        categories = ["repository", *selection.categories]
        stage = number(state.get("stage", 0))
        category = categories[stage]
        page = number(state.get("page", 1))
        metadata: dict[str, object] = {
            "repository_id": repo_id,
            "repository": name,
            "branch": branch,
            "commit_sha": head,
            "provider_permissions": self.repository_access(repo),
        }
        refs: list[Resource] = []
        deleted: list[str] = []
        code_state: dict[str, object] = {}
        more = False
        compared = False
        if category == "repository":
            refs = [
                Resource(
                    id=f"{repo_id}:repository",
                    name=name,
                    kind="repository_metadata",
                    parent_id=repo_id,
                    version=digest([repo.get("description"), repo.get("updated_at"), branch, head]),
                    metadata={
                        **metadata,
                        "object": {
                            key: repo.get(key)
                            for key in (
                                "full_name",
                                "description",
                                "html_url",
                                "default_branch",
                                "private",
                                "updated_at",
                            )
                        },
                    },
                )
            ]
        elif category == "code":
            previous_heads = record(state.get("previous_heads", {}))
            previous = previous_heads.get(repo_id)
            if head and (not since or previous != head):
                resuming = any(state.get(key) for key in ("tree_cache", "tree_queue", "tree_scanned"))
                changes = (
                    await self.code_changes(name, string(previous), head)
                    if since and previous and not resuming
                    else None
                )
                if changes is not None:
                    # Fast-forward push: fetch only the changed files and drop deleted/renamed paths.
                    compared = True
                    for item in changes:
                        path, status = string(item["filename"]), item.get("status")
                        if status == "renamed" and item.get("previous_filename"):
                            deleted.append(f"{repo_id}:file:{branch}:{string(item['previous_filename'])}")
                        if status == "removed":
                            deleted.append(f"{repo_id}:file:{branch}:{path}")
                        elif item.get("sha"):
                            refs.append(self.code_ref(repo_id, branch, path, string(item["sha"]), metadata))
                else:
                    items, code_state, more = await self.code_inventory(name, head, state)
                    refs.extend(
                        self.code_ref(repo_id, branch, string(item["path"]), string(item["sha"]), metadata)
                        for item in items
                    )
        elif category == "commits" and not head:
            refs = []
        else:
            endpoint = {"issues": "issues", "pull_requests": "pulls", "commits": "commits", "releases": "releases"}[
                category
            ]
            params: dict[str, str | int] = {"per_page": self.config.page_size, "page": page}
            if category in {"issues", "pull_requests"}:
                params.update(state="all", sort="updated", direction="desc")
            if category == "commits":
                params["sha"] = head
            if since and category in {"issues", "commits"}:
                params["since"] = string(since)
            items = await self.array(f"/repos/{name}/{endpoint}", params)
            more = len(items) == self.config.page_size
            for item in items:
                if category == "issues" and "pull_request" in item:
                    continue
                updated = item.get("updated_at")
                if since and category == "pull_requests" and updated and string(updated) <= string(since):
                    more = False
                    break
                identifier = (
                    string(item["sha"])
                    if category == "commits"
                    else str(number(item["number"] if category in {"issues", "pull_requests"} else item["id"]))
                )
                allowed = {
                    key: item.get(key)
                    for key in (
                        "id",
                        "number",
                        "title",
                        "name",
                        "body",
                        "state",
                        "html_url",
                        "created_at",
                        "updated_at",
                        "tag_name",
                        "published_at",
                        "sha",
                        "commit",
                    )
                    if key in item
                }
                kind = {"issues": "issue", "pull_requests": "pull_request", "commits": "commit", "releases": "release"}[
                    category
                ]
                refs.append(
                    Resource(
                        id=f"{repo_id}:{kind}:{identifier}",
                        name=str(item.get("title") or item.get("name") or identifier),
                        kind=kind,
                        parent_id=repo_id,
                        version=string(updated) if updated else digest(allowed),
                        metadata={**metadata, "object": allowed, "number": identifier},
                    )
                )
        heads = {**heads, repo_id: head}
        next_stage = stage if more else stage + 1
        next_index = index + int(next_stage >= len(categories))
        next_state = {
            "index": next_index,
            "stage": 0 if next_stage >= len(categories) else next_stage,
            "page": page + 1 if more else 1,
            "started": started,
            "since": since,
            "heads": heads,
            "previous_heads": state.get("previous_heads", {}),
            **(code_state if more and category == "code" else {}),
        }
        return SyncPage(
            resources=refs,
            deleted_ids=deleted,
            next_state=next_state,
            checkpoint={"since": started, "heads": heads},
            complete=next_index >= len(selection.resource_ids),
            # A compared (partial) listing must not mark the full code inventory as seen.
            completed_inventory_groups=[f"repository:{repo_id}:code:{branch}"]
            if category == "code"
            and not compared
            and not more
            and (not since or record(state.get("previous_heads", {})).get(repo_id) != head)
            else [],
        )

    async def incremental_sync(self, selection: Selection, state: dict[str, object]) -> SyncPage:
        if "previous_heads" not in state:
            state = {**state, "previous_heads": state.get("heads", {}), "heads": {}}
        return await self.initial_sync(selection, state)

    async def fetch_resource(self, resource: Resource, selection: Selection) -> FetchResult:
        repository_id = string(resource.metadata["repository_id"])
        if repository_id not in selection.resource_ids:
            raise ConnectorError("inaccessible", "Repository was not selected")
        repo = await self.repository(repository_id)
        name = string(repo["full_name"])
        permissions = self.repository_access(repo)
        if resource.kind.startswith("event_"):
            kind = resource.kind.removeprefix("event_")
            identifier = string(resource.metadata["number"])
            endpoints = {"issue": "issues", "pull_request": "pulls", "release": "releases"}
            if kind not in endpoints or not identifier.isdigit():
                raise ConnectorError("invalid_resource", "Invalid GitHub event resource")
            try:
                item = await self.get(f"/repos/{name}/{endpoints[kind]}/{identifier}")
            except ConnectorError as error:
                if error.code == "not_found":
                    return FetchResult(removed_ids=[f"{repository_id}:{kind}:{identifier}"])
                raise
            allowed = {
                key: item.get(key)
                for key in (
                    "id",
                    "number",
                    "title",
                    "name",
                    "body",
                    "state",
                    "html_url",
                    "created_at",
                    "updated_at",
                    "tag_name",
                    "published_at",
                )
                if key in item
            }
            authoritative = resource.model_copy(
                update={
                    "id": f"{repository_id}:{kind}:{identifier}",
                    "kind": kind,
                    "name": str(item.get("title") or item.get("name") or identifier),
                    "version": str(item.get("updated_at") or digest(allowed)),
                    "metadata": {**resource.metadata, "object": allowed},
                }
            )
            return await self.fetch_resource(authoritative, selection)
        if resource.kind == "source_file":
            token = await self.installation_token(repo, selection)
            blob = await self.get(
                f"/repos/{name}/git/blobs/{quote(string(resource.metadata['blob_sha']), safe='')}", token=token
            )
            data = unbase64(string(blob["content"]).replace("\n", ""))
            path = PurePosixPath(string(resource.metadata["file_path"]))
            filename = path.name
            if path.suffix.lower() not in EXTENSIONS:
                try:
                    content = data.decode("utf-8")
                except UnicodeError as error:
                    raise ConnectorError(
                        "unsupported", "Repository file is not a supported document or UTF-8 source"
                    ) from error
                return FetchResult(
                    envelopes=[
                        self.factory.text(
                            resource, content, filename[:245] + ".txt", "text/plain", permissions=permissions
                        )
                    ]
                )
            return FetchResult(
                envelopes=[
                    await self.binary(
                        resource,
                        data,
                        filename,
                        mimetypes.guess_type(filename)[0] or "text/plain",
                        permissions=permissions,
                    )
                ]
            )
        if resource.kind.startswith("page_"):
            return await self.fetch_page(resource, name, selection, permissions)
        item = record(resource.metadata.get("object", {}))
        body = string(item.get("body", "")) if item.get("body") is not None else ""
        facts = {key: value for key, value in item.items() if key not in {"body", "commit"} and value is not None}
        if "commit" in item:
            commit = record(item["commit"])
            body = string(commit.get("message", ""))
            facts["parents"] = item.get("parents", [])
        raw = (
            "# "
            + resource.name
            + "\n\n"
            + "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in facts.items())
            + "\n\n"
            + body
        )
        envelope = self.factory.text(resource, raw, resource.kind + ".md", "text/markdown", permissions=permissions)
        followups: list[Resource] = []
        number_id = string(resource.metadata.get("number", ""))
        if resource.kind == "issue":
            followups.append(self.page_ref(resource, "issue_comments", number_id))
        elif resource.kind == "pull_request":
            followups.extend(
                self.page_ref(resource, category, number_id)
                for category in ("issue_comments", "reviews", "review_comments", "changed_files")
            )
        elif resource.kind == "commit":
            followups.append(self.page_ref(resource, "commit_files", number_id))
            envelope.metadata["file_inventory_limit"] = 3000
        return FetchResult(envelopes=[envelope], followups=followups)

    @staticmethod
    def page_ref(parent: Resource, category: str, number_id: str, page: int = 1) -> Resource:
        return Resource(
            id=f"{parent.id}:page:{category}:{page}",
            name=category,
            kind="page_" + category,
            parent_id=parent.id,
            metadata={**parent.metadata, "number": number_id, "page": page, "parent_resource": parent.id},
        )

    async def fetch_page(
        self, resource: Resource, name: str, selection: Selection, permissions: list[dict[str, object]]
    ) -> FetchResult:
        category = resource.kind.removeprefix("page_")
        identifier = string(resource.metadata["number"])
        page = number(resource.metadata["page"])
        routes = {
            "issue_comments": f"issues/{identifier}/comments",
            "reviews": f"pulls/{identifier}/reviews",
            "review_comments": f"pulls/{identifier}/comments",
            "changed_files": f"pulls/{identifier}/files",
            "commit_files": f"commits/{quote(identifier, safe='')}",
        }
        valid_id = (
            bool(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identifier))
            if category == "commit_files"
            else identifier.isdigit()
        )
        if category not in routes or not valid_id:
            raise ConnectorError("invalid_resource", "Invalid GitHub relationship resource")
        params: dict[str, str | int] = {"per_page": self.config.page_size, "page": page}
        if category == "commit_files":
            result = await self.get(f"/repos/{name}/{routes[category]}", params)
            items = records(result.get("files", []))
        else:
            items = await self.array(f"/repos/{name}/{routes[category]}", params)
        envelopes = []
        for item in items:
            item_id = str(item.get("id") or item.get("filename"))
            allowed: dict[str, object] = {
                key: item.get(key)
                for key in (
                    "body",
                    "state",
                    "path",
                    "filename",
                    "status",
                    "html_url",
                    "created_at",
                    "updated_at",
                    "submitted_at",
                    "commit_id",
                    "pull_request_review_id",
                    "in_reply_to_id",
                    "sha",
                    "patch",
                    "additions",
                    "deletions",
                    "changes",
                    "previous_filename",
                )
                if key in item
            }
            if "user" in item:
                allowed["author_id"] = record(item["user"]).get("id")
            kind = {
                "issue_comments": "issue_comment",
                "reviews": "review",
                "review_comments": "review_comment",
                "changed_files": "changed_file",
                "commit_files": "changed_file",
            }[category]
            ref = Resource(
                id=f"{resource.metadata['repository_id']}:{kind}:{resource.metadata['number']}:{item_id}",
                name=kind + " " + item_id,
                kind=kind,
                parent_id=string(resource.metadata["parent_resource"]),
                version=str(item.get("updated_at") or item.get("submitted_at") or digest(allowed)),
                metadata={
                    "repository_id": resource.metadata["repository_id"],
                    "repository": name,
                    "object": allowed,
                    "related_resource": resource.metadata["parent_resource"],
                    "sync_group": "relationships:" + string(resource.metadata["parent_resource"]) + ":" + category,
                },
            )
            body = str(allowed.get("body") or "")
            raw = (
                "# "
                + ref.name
                + "\n\n"
                + "\n".join(
                    f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in allowed.items() if key != "body"
                )
                + "\n\n"
                + body
            )
            envelopes.append(self.factory.text(ref, raw, kind + ".md", "text/markdown", permissions=permissions))
        more = len(items) == self.config.page_size and (
            category not in {"commit_files", "changed_files"} or page * self.config.page_size < 3000
        )
        followups = (
            [
                resource.model_copy(
                    update={
                        "id": resource.id.rsplit(":", 1)[0] + f":{page + 1}",
                        "metadata": {**resource.metadata, "page": page + 1},
                    }
                )
            ]
            if more
            else []
        )
        return FetchResult(
            envelopes=envelopes,
            followups=followups,
            completed_inventory_groups=[]
            if followups
            else ["relationships:" + string(resource.metadata["parent_resource"]) + ":" + category],
        )

    async def handle_event(self, event: dict[str, object]) -> list[Resource]:
        repository_id = str(record(event.get("repository", {})).get("id", ""))
        selection = Selection.model_validate(self.account.configuration) if self.account else Selection()
        if not self.account or repository_id not in selection.resource_ids:
            return []
        for key, kind in (("pull_request", "pull_request"), ("issue", "issue"), ("release", "release")):
            category = {"pull_request": "pull_requests", "issue": "issues", "release": "releases"}[kind]
            if category not in selection.categories:
                continue
            item = event.get(key)
            if isinstance(item, dict):
                identifier = str(item.get("id") if kind == "release" else item.get("number"))
                if identifier.isdigit():
                    return [
                        Resource(
                            id=f"{repository_id}:event:{kind}:{identifier}",
                            name="Changed " + kind,
                            kind="event_" + kind,
                            parent_id=repository_id,
                            metadata={"repository_id": repository_id, "number": identifier},
                        )
                    ]
        return []

    async def structured_query(self, query: QuerySpec, selection: Selection) -> QueryResult:
        if query.sender or query.recipient or query.start_date or query.end_date:
            raise ConnectorError("invalid_query", "GitHub structured queries support selected repository metadata only")
        if query.cursor and (not query.cursor.isdigit() or int(query.cursor) > len(selection.resource_ids)):
            raise ConnectorError("invalid_query", "Invalid repository query cursor")
        offset = int(query.cursor or "0")
        identifiers = (
            [query.resource_id] if query.resource_id else selection.resource_ids[offset : offset + query.limit]
        )
        if any(identifier not in selection.resource_ids for identifier in identifiers):
            raise ConnectorError("inaccessible", "Query references an unselected repository")
        refs = [
            Resource(id=identifier, name=string((await self.repository(identifier))["full_name"]), kind="repository")
            for identifier in identifiers
        ]
        complete = query.resource_id is not None or offset + query.limit >= len(selection.resource_ids)
        return QueryResult(
            resources=refs if query.operation == "list" else [],
            count=len(refs),
            exact=complete,
            next_cursor=None if complete else str(offset + query.limit),
        )

    async def health_check(self) -> bool:
        await self.get("/user")
        return True
