from datetime import datetime
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Timestamped:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Owned:
    owner_id: Mapped[str] = mapped_column(String(200), default="__legacy__", server_default="__legacy__", index=True)


class KnowledgeSource(Owned, Timestamped, Base):
    __tablename__ = "knowledge_sources"
    __table_args__ = (
        Index(
            "uq_source_owner_hash",
            "owner_id",
            "file_hash",
            unique=True,
            postgresql_where=text("external_identity IS NULL"),
        ),
        Index(
            "uq_source_external_identity",
            "owner_id",
            "external_identity",
            unique=True,
            postgresql_where=text("external_identity IS NOT NULL"),
        ),
        CheckConstraint("ingestion_format IN ('document','okf')", name="ck_ingestion_format"),
        CheckConstraint(
            "embedding_status IN ('not_configured','pending','processing','complete','failed')",
            name="ck_embedding_status",
        ),
        CheckConstraint(
            "status IN ('parsed','uploaded','processing','chunked',"
            "'ready_for_embedding','embedding','indexed','failed')",
            name="ck_source_status",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(255))
    source_type: Mapped[str] = mapped_column(String(30))
    technology: Mapped[str | None] = mapped_column(String(200))
    version: Mapped[str | None] = mapped_column(String(200))
    path: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    file_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(30), default="uploaded", index=True)
    error_message: Mapped[str | None] = mapped_column(String(500))
    ingestion_format: Mapped[str] = mapped_column(String(20), default="document", server_default="document")
    embedding_status: Mapped[str] = mapped_column(String(20), default="not_configured", server_default="not_configured")
    embedding_error: Mapped[str | None] = mapped_column(String(500))
    ingestion_metadata: Mapped[dict[str, object]] = mapped_column(JSONB, default=dict, server_default="{}")
    external_identity: Mapped[str | None] = mapped_column(String(64))
    connector_account_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("connector_accounts.id", name="fk_source_connector"), index=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    access_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class IngestionArtifact(Timestamped, Base):
    __tablename__ = "ingestion_artifacts"
    source_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="CASCADE"), primary_key=True)
    result: Mapped[dict[str, object]] = mapped_column(JSONB)


class PassageIndex(Timestamped, Base):
    """Explicit project assignment and versioned derived index, separate from parsing."""

    __tablename__ = "passage_indexes"
    source_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="CASCADE"), primary_key=True)
    project: Mapped[str] = mapped_column(String(100), index=True)
    specification: Mapped[dict[str, object]] = mapped_column(JSONB)
    fingerprint: Mapped[str] = mapped_column(String(64))
    vector_fingerprint: Mapped[str | None] = mapped_column(String(64))
    vector_profile: Mapped[str | None] = mapped_column(String(200))


class EvidencePassage(Base):
    __tablename__ = "evidence_passages"
    __table_args__ = (
        UniqueConstraint("source_id", "ordinal", name="uq_evidence_source_ordinal"),
        UniqueConstraint("source_id", "id", name="uq_evidence_source_id"),
        Index("ix_evidence_search", "search_text", postgresql_using="gin"),
        Index("ix_evidence_document_date", "document_date"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("passage_indexes.source_id", ondelete="CASCADE"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    source_hash: Mapped[str] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(Text)
    prefix: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)
    embedding_input_hash: Mapped[str | None] = mapped_column(String(64))
    # Provider date of the source (sent/posted/modified), copied from the payload for date-filtered search.
    document_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    search_text: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed(
            "setweight(to_tsvector('english', content), 'A') || "
            "setweight(to_tsvector('simple', content), 'A') || "
            "setweight(to_tsvector('english', prefix), 'B')",
            persisted=True,
        ),
    )


class EvidenceEmbedding(Base):
    """Source-scoped exact-input reuse; never shared across owners or resources."""

    __tablename__ = "evidence_embeddings"
    __table_args__ = (
        CheckConstraint("dimensions = 768 AND vector_dims(embedding) = dimensions", name="ck_evidence_vector_dims"),
        CheckConstraint("vector_norm(embedding) > 0", name="ck_evidence_vector_norm"),
    )
    source_id: Mapped[UUID] = mapped_column(
        ForeignKey("passage_indexes.source_id", ondelete="CASCADE"), primary_key=True
    )
    profile: Mapped[str] = mapped_column(String(200), primary_key=True)
    input_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    embedding: Mapped[list[float]] = mapped_column(Vector(768))
    model: Mapped[str] = mapped_column(String(100), default="nomic-embed-text", server_default="nomic-embed-text")
    # Trusted only when the worker records the served Ollama weights digest; never defaulted to a real digest.
    revision: Mapped[str] = mapped_column(String(80), default="legacy-unverified", server_default="legacy-unverified")
    dimensions: Mapped[int] = mapped_column(Integer, default=768, server_default="768")
    input_format_version: Mapped[str] = mapped_column(
        String(40), default="nomic-search-v1", server_default="nomic-search-v1"
    )


class PassageEmbedding(Base):
    """Versioned passage membership; vectors and passage text each remain stored once."""

    __tablename__ = "passage_embeddings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["source_id", "passage_id"], ["evidence_passages.source_id", "evidence_passages.id"], ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["source_id", "profile", "input_hash"],
            ["evidence_embeddings.source_id", "evidence_embeddings.profile", "evidence_embeddings.input_hash"],
            ondelete="CASCADE",
        ),
        Index("ix_passage_embeddings_source_id", "source_id"),
    )
    passage_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    profile: Mapped[str] = mapped_column(String(200), primary_key=True)
    source_id: Mapped[UUID] = mapped_column()
    source_version: Mapped[str] = mapped_column(String(64))
    input_hash: Mapped[str] = mapped_column(String(64))


class EmbeddingJob(Timestamped, Base):
    __tablename__ = "embedding_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','complete','failed','cancelled')", name="ck_embedding_job_status"
        ),
        Index("ix_embedding_jobs_pending", "status", "next_attempt_at"),
    )
    source_id: Mapped[UUID] = mapped_column(
        ForeignKey("passage_indexes.source_id", ondelete="CASCADE"), primary_key=True
    )
    source_version: Mapped[str] = mapped_column(String(64))
    profile: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="queued", server_default="queued")
    run_token: Mapped[UUID | None] = mapped_column()
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    embedding_calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    input_tokens: Mapped[int | None] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(String(200))


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("source_id", "content_hash", name="uq_document_source_content"),
        UniqueConstraint("id", "source_id", name="uq_document_id_source"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="CASCADE"), index=True)
    document_index: Mapped[int] = mapped_column(Integer)
    page_content: Mapped[str] = mapped_column(Text)
    page_number: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str | None] = mapped_column(Text)
    section: Mapped[str | None] = mapped_column(Text)
    meta: Mapped[dict[str, object]] = mapped_column("metadata", JSONB, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DocumentChunk(Timestamped, Base):
    """Legacy storage mapping retained to preserve existing records; no runtime generation/search."""

    __tablename__ = "document_chunks"
    __table_args__ = (
        ForeignKeyConstraint(["document_id", "source_id"], ["documents.id", "documents.source_id"], ondelete="CASCADE"),
        UniqueConstraint("source_id", "content_hash", name="uq_chunk_source_content"),
        Index("ix_chunk_search", "search_text", postgresql_using="gin"),
        CheckConstraint(
            "(embedding IS NULL AND embedding_model IS NULL AND embedding_dimension IS NULL) OR "
            "(embedding IS NOT NULL AND embedding_model IS NOT NULL AND embedding_dimension IS NOT NULL "
            "AND embedding_dimension > 0 AND vector_dims(embedding) = embedding_dimension)",
            name="ck_embedding_metadata",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(index=True)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="CASCADE"), index=True)
    chunk_id: Mapped[str] = mapped_column(String(128), unique=True)
    chunk_index: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    meta: Mapped[dict[str, object]] = mapped_column("metadata", JSONB, default=dict)
    # Dimension is intentionally unconstrained until the real embedding model is selected.
    embedding: Mapped[list[float] | None] = mapped_column(Vector())
    embedding_model: Mapped[str | None] = mapped_column(String(200))
    embedding_dimension: Mapped[int | None] = mapped_column(Integer)
    search_text: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed(
            "to_tsvector('simple', CASE WHEN right(metadata->>'retrieval_content', length(content)) = content "
            "THEN metadata->>'retrieval_content' ELSE content END)",
            persisted=True,
        ),
    )


class DebugSession(Owned, Timestamped, Base):
    __tablename__ = "debug_sessions"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    diagnosis: Mapped[dict[str, object]] = mapped_column(JSONB)


class ChatEntry(Base):
    __tablename__ = "chat_messages"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(ForeignKey("debug_sessions.id", ondelete="CASCADE"), index=True)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SavedSolution(Owned, Timestamped, Base):
    __tablename__ = "saved_solutions"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)


class ConnectorCredential(Owned, Timestamped, Base):
    __tablename__ = "connector_credentials"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    ciphertext: Mapped[str] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConnectorAccount(Owned, Timestamped, Base):
    __tablename__ = "connector_accounts"
    __table_args__ = (
        UniqueConstraint("owner_id", "provider", "external_account_id", name="uq_connector_account_identity"),
        CheckConstraint("provider IN ('gmail','google_drive','github','slack')", name="ck_connector_provider"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    provider: Mapped[str] = mapped_column(String(30))
    transport_type: Mapped[str] = mapped_column(String(30), default="direct", server_default="direct")
    external_account_id: Mapped[str] = mapped_column(String(300))
    display_name: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(40), default="connected", server_default="connected")
    scopes: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    credential_reference: Mapped[UUID | None] = mapped_column(ForeignKey("connector_credentials.id"))
    configuration: Mapped[dict[str, object]] = mapped_column(JSONB, default=dict, server_default="{}")
    meta: Mapped[dict[str, object]] = mapped_column("metadata", JSONB, default=dict, server_default="{}")
    sync_cursor: Mapped[dict[str, object]] = mapped_column(JSONB, default=dict, server_default="{}")
    sync_status: Mapped[str] = mapped_column(String(40), default="idle", server_default="idle")
    authentication_status: Mapped[str] = mapped_column(String(30), default="valid", server_default="valid")
    provider_health: Mapped[str] = mapped_column(String(30), default="unknown", server_default="unknown")
    last_successful_request: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reconcile_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    error_message: Mapped[str | None] = mapped_column(String(500))


class ConnectorOAuthState(Owned, Base):
    __tablename__ = "connector_oauth_states"
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider: Mapped[str] = mapped_column(String(30))
    verifier_encrypted: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ConnectorSyncJob(Timestamped, Base):
    __tablename__ = "connector_sync_jobs"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("connector_accounts.id", ondelete="CASCADE"), index=True)
    mode: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(40), default="pending", server_default="pending", index=True)
    cursor: Mapped[dict[str, object]] = mapped_column(JSONB, default=dict, server_default="{}")
    progress: Mapped[dict[str, int]] = mapped_column(JSONB, default=dict, server_default="{}")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str | None] = mapped_column(String(500))


class ConnectorResource(Timestamped, Base):
    __tablename__ = "connector_resources"
    __table_args__ = (UniqueConstraint("account_id", "external_id", name="uq_connector_resource"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("connector_accounts.id", ondelete="CASCADE"), index=True)
    external_id: Mapped[str] = mapped_column(Text)
    external_parent_id: Mapped[str | None] = mapped_column(Text)
    external_version: Mapped[str] = mapped_column(String(300))
    source_id: Mapped[UUID | None] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="SET NULL"), unique=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    permissions: Mapped[dict[str, object]] = mapped_column(JSONB)
    meta: Mapped[dict[str, object]] = mapped_column("metadata", JSONB, default=dict, server_default="{}")
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ConnectorSubscription(Base):
    __tablename__ = "connector_subscriptions"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("connector_accounts.id", ondelete="CASCADE"), index=True)
    resource_id: Mapped[str] = mapped_column(String(500))
    token_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ConnectorEvent(Base):
    __tablename__ = "connector_events"
    __table_args__ = (UniqueConstraint("provider", "external_event_id", name="uq_connector_event"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    provider: Mapped[str] = mapped_column(String(30))
    external_event_id: Mapped[str] = mapped_column(String(300))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ConnectorAudit(Owned, Base):
    __tablename__ = "connector_audit"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account_id: Mapped[UUID | None] = mapped_column(ForeignKey("connector_accounts.id", ondelete="SET NULL"))
    event: Mapped[str] = mapped_column(String(100))
    details: Mapped[dict[str, object]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ConnectorRateLimit(Base):
    __tablename__ = "connector_rate_limits"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    next_allowed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class AgentRun(Owned, Timestamped, Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','completed','failed','cancelled')", name="ck_agent_run_status"),
        CheckConstraint(
            "role IN ('assistant','pm','researcher','communicator','developer','tester','reviewer','qa','release')",
            name="ck_agent_run_role",
        ),
        Index("ix_agent_runs_pending", "status", "next_attempt_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    request: Mapped[dict[str, object]] = mapped_column(JSONB)
    scope: Mapped[dict[str, object]] = mapped_column(JSONB)
    model: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="queued", server_default="queued")
    messages: Mapped[list[dict[str, object]]] = mapped_column(JSONB, default=list, server_default="[]")
    pending_calls: Mapped[list[dict[str, object]]] = mapped_column(JSONB, default=list, server_default="[]")
    materials: Mapped[list[dict[str, object]]] = mapped_column(JSONB, default=list, server_default="[]")
    answer: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    steps: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    usage: Mapped[dict[str, int | None]] = mapped_column(JSONB, default=dict, server_default="{}")
    run_token: Mapped[UUID | None] = mapped_column()
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    error: Mapped[str | None] = mapped_column(String(300))
    # "assistant" is the owner's chat; other roles are agents working the board (backend/services/agent_roles.py).
    role: Mapped[str] = mapped_column(String(20), default="assistant", server_default="assistant")
    # use_alter breaks the agent_runs <-> work_items reference cycle when SQLAlchemy sorts tables.
    work_item_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("work_items.id", ondelete="SET NULL", use_alter=True, name="agent_runs_work_item_id_fkey"),
        index=True,
    )


class AgentAction(Owned, Timestamped, Base):
    __tablename__ = "agent_actions"
    __table_args__ = (
        UniqueConstraint("run_id", "payload_hash", name="uq_agent_action_payload"),
        UniqueConstraint("run_id", "intent_hash", name="uq_agent_action_intent"),
        CheckConstraint("status IN ('draft','dispatching','sent','blocked','unknown')", name="ck_agent_action_status"),
        CheckConstraint(
            "kind IN ('email','slack_message','github_comment','github_pull_request','github_release',"
            "'drive_document')",
            name="ck_agent_action_kind",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("connector_accounts.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(30), default="email", server_default="email")
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)
    payload_hash: Mapped[str] = mapped_column(String(64))
    intent_hash: Mapped[str] = mapped_column(String(64))
    provider_message_id: Mapped[str | None] = mapped_column(String(200))
    error: Mapped[str | None] = mapped_column(String(300))


class AgentFile(Owned, Timestamped, Base):
    __tablename__ = "agent_files"
    __table_args__ = (UniqueConstraint("run_id", "request_hash", name="uq_agent_file_request"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("connector_accounts.id", ondelete="CASCADE"), index=True)
    request: Mapped[dict[str, object]] = mapped_column(JSONB)
    request_hash: Mapped[str] = mapped_column(String(64))
    reference: Mapped[dict[str, object]] = mapped_column(JSONB)
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(100))


class WorkItem(Owned, Timestamped, Base):
    """A unit of work on the agent board. Agents propose; only the owner makes proposed work real."""

    __tablename__ = "work_items"
    __table_args__ = (
        CheckConstraint(
            "status IN ('proposed','ready','in_progress','in_review','blocked','done','rejected')",
            name="ck_work_item_status",
        ),
        CheckConstraint("kind IN ('bug','feature','question','followup')", name="ck_work_item_kind"),
        CheckConstraint("created_by IN ('user','pm')", name="ck_work_item_created_by"),
        CheckConstraint("priority BETWEEN 1 AND 4", name="ck_work_item_priority"),
        # One open item per normalized title and owner; agents cannot flood the board with duplicates.
        Index(
            "uq_work_items_open_title",
            "owner_id",
            "title_key",
            unique=True,
            postgresql_where=text("status NOT IN ('done','rejected')"),
        ),
        Index("ix_work_items_owner_status", "owner_id", "status"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    title: Mapped[str] = mapped_column(String(160))
    title_key: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="proposed", server_default="proposed")
    priority: Mapped[int] = mapped_column(Integer, default=3, server_default="3")
    summary: Mapped[str] = mapped_column(Text, default="", server_default="")
    acceptance_criteria: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    source_refs: Mapped[list[dict[str, object]]] = mapped_column(JSONB, default=list, server_default="[]")
    created_by: Mapped[str] = mapped_column(String(20))
    created_by_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="SET NULL"))


class WorkItemEvent(Owned, Base):
    """Append-only history of a work item: creation, transitions, agent results and owner notes."""

    __tablename__ = "work_item_events"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    work_item_id: Mapped[UUID] = mapped_column(ForeignKey("work_items.id", ondelete="CASCADE"), index=True)
    actor: Mapped[str] = mapped_column(String(20))
    event: Mapped[str] = mapped_column(String(30))
    run_id: Mapped[UUID | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="SET NULL"))
    details: Mapped[dict[str, object]] = mapped_column(JSONB, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkEvent(Owned, Base):
    """New activity from an incremental sync (new mail, Slack message, issue, pull request) awaiting triage."""

    __tablename__ = "work_events"
    __table_args__ = (
        UniqueConstraint("account_id", "external_id", "external_version", name="uq_work_event_version"),
        Index("ix_work_events_pending", "owner_id", "triaged_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("connector_accounts.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(30))
    kind: Mapped[str] = mapped_column(String(30))
    external_id: Mapped[str] = mapped_column(String(2048))
    external_version: Mapped[str] = mapped_column(String(300))
    title: Mapped[str] = mapped_column(String(255))
    source_id: Mapped[UUID | None] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="SET NULL"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    triaged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    triage_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="SET NULL"))


class SandboxRepo(Owned, Timestamped, Base):
    """Owner-set commands for testing one selected repository in the sandbox. Agents cannot change them."""

    __tablename__ = "sandbox_repos"
    __table_args__ = (UniqueConstraint("account_id", "resource_id", name="uq_sandbox_repo"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("connector_accounts.id", ondelete="CASCADE"), index=True)
    resource_id: Mapped[str] = mapped_column(String(100))
    setup_command: Mapped[str] = mapped_column(String(500), default="", server_default="")
    test_command: Mapped[str] = mapped_column(String(500))
    # Optional end-to-end check for the QA engineer, for example a Playwright suite against a preview server.
    qa_command: Mapped[str] = mapped_column(String(500), default="", server_default="")


class CodeChange(Owned, Timestamped, Base):
    """The proposed file contents for one work item and repository; built by developer and tester agents."""

    __tablename__ = "code_changes"
    __table_args__ = (
        CheckConstraint("status IN ('draft','testing','passed','failed','opened')", name="ck_code_change_status"),
        UniqueConstraint("work_item_id", name="uq_code_change_item"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    work_item_id: Mapped[UUID] = mapped_column(ForeignKey("work_items.id", ondelete="CASCADE"))
    account_id: Mapped[UUID] = mapped_column(ForeignKey("connector_accounts.id", ondelete="CASCADE"), index=True)
    resource_id: Mapped[str] = mapped_column(String(100))
    repository: Mapped[str] = mapped_column(String(200))
    base_branch: Mapped[str] = mapped_column(String(255))
    base_sha: Mapped[str] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(Text, default="", server_default="")
    files: Mapped[list[dict[str, object]]] = mapped_column(JSONB, default=list, server_default="[]")
    files_hash: Mapped[str] = mapped_column(String(64), default="", server_default="")
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")
    last_test: Mapped[dict[str, object] | None] = mapped_column(JSONB)


class SandboxJob(Owned, Timestamped, Base):
    """One test run of a code change snapshot, claimed and executed by the sandbox runner."""

    __tablename__ = "sandbox_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','passed','failed','error','timeout')", name="ck_sandbox_job_status"
        ),
        CheckConstraint("kind IN ('test','qa')", name="ck_sandbox_job_kind"),
        Index("ix_sandbox_jobs_queue", "status", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    change_id: Mapped[UUID] = mapped_column(ForeignKey("code_changes.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[UUID | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(10), default="test", server_default="test")
    files_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="queued", server_default="queued")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    exit_code: Mapped[int | None] = mapped_column(Integer)
    output: Mapped[str] = mapped_column(Text, default="", server_default="")
    diff: Mapped[str] = mapped_column(Text, default="", server_default="")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChangeCheck(Owned, Timestamped, Base):
    """A reviewer's review or a QA engineer's acceptance report on one exact version of a code change."""

    __tablename__ = "change_checks"
    __table_args__ = (
        CheckConstraint("kind IN ('review','qa')", name="ck_change_check_kind"),
        CheckConstraint("verdict IN ('approve','request_changes','pass','fail')", name="ck_change_check_verdict"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    change_id: Mapped[UUID] = mapped_column(ForeignKey("code_changes.id", ondelete="CASCADE"), index=True)
    run_id: Mapped[UUID | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(10))
    verdict: Mapped[str] = mapped_column(String(20))
    summary: Mapped[str] = mapped_column(Text)
    findings: Mapped[list[dict[str, object]]] = mapped_column(JSONB, default=list, server_default="[]")
    files_hash: Mapped[str] = mapped_column(String(64))


class AgentStep(Owned, Base):
    """One model call or tool call of an agent run: what ran, how it ended, how long it took and what it cost.

    Rows hold names and outcomes only, never prompts, tool arguments or results, so a trace can be shown and
    exported without carrying workspace content."""

    __tablename__ = "agent_steps"
    __table_args__ = (
        CheckConstraint("kind IN ('model','tool')", name="ck_agent_step_kind"),
        Index("ix_agent_steps_item", "owner_id", "work_item_id", "created_at"),
        Index("ix_agent_steps_owner_day", "owner_id", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    run_id: Mapped[UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    work_item_id: Mapped[UUID | None] = mapped_column(ForeignKey("work_items.id", ondelete="SET NULL"))
    role: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(10))
    name: Mapped[str] = mapped_column(String(80))
    outcome: Mapped[str] = mapped_column(String(40))
    latency_ms: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
