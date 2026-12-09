"""The timeline tables exactly as revision 24 created them, for the 23 -> 24 step.

Upgrade steps never build tables from the packaged schema: a later revision changes it.
"""
from __future__ import annotations

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)

metadata = MetaData()

timelines = Table(
    "timelines", metadata,
    Column("id", String(128), primary_key=True),
    Column("owner_id", String(128), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("conversation_id", String(128)),
    Column("parent_id", ForeignKey("timelines.id")),
    Column("parent_seq", BigInteger),
    Column("title", String(200)),
    Column("state", String(16), nullable=False),
    Column("settings", JSON, nullable=False),
    Column("next_seq", BigInteger, nullable=False, default=1),
    Column("revision", BigInteger, nullable=False, default=0),
    Column("created_at", Float, nullable=False),
    Column("closed_at", Float),
)
Index("ix_timelines_owner_created", timelines.c.owner_id, timelines.c.created_at, timelines.c.id)
Index("ix_timelines_parent", timelines.c.parent_id)
timeline_beats = Table(
    "timeline_beats", metadata,
    Column("timeline_id", ForeignKey("timelines.id", ondelete="CASCADE"), primary_key=True),
    Column("seq", BigInteger, primary_key=True),
    Column("kind", String(16), nullable=False),
    Column("actor_type", String(16), nullable=False),
    Column("actor_id", String(128)),
    Column("parts", JSON, nullable=False),
    Column("relations", JSON, nullable=False),
    Column("text", Text, nullable=False),
    Column("client_ref", String(128)),
    Column("message_id", BigInteger),
    Column("occurred_at", Float, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("revision", BigInteger, nullable=False),
    UniqueConstraint("timeline_id", "client_ref", name="uq_timeline_beat_client_ref"),
)
Index("ix_timeline_beats_revision", timeline_beats.c.timeline_id, timeline_beats.c.revision)
timeline_derivations = Table(
    "timeline_derivations", metadata,
    Column("timeline_id", ForeignKey("timelines.id", ondelete="CASCADE"), primary_key=True),
    Column("seq", BigInteger, primary_key=True),
    Column("part", Integer, primary_key=True),
    Column("kind", String(32), primary_key=True),
    Column("state", String(16), nullable=False),
    Column("text", Text),
    Column("data", JSON),
    Column("producer", String(128)),
    Column("version", String(64)),
    Column("through_seq", BigInteger, nullable=False, default=0),
    Column("attempts", Integer, nullable=False, default=0),
    Column("lease_owner", String(36)),
    Column("lease_until", Float, nullable=False, default=0),
    Column("retry_at", Float, nullable=False, default=0),
    Column("last_error", String(200)),
    Column("revision", BigInteger, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
)
Index("ix_timeline_derivations_claim", timeline_derivations.c.state, timeline_derivations.c.retry_at,
      timeline_derivations.c.lease_until)
Index("ix_timeline_derivations_revision", timeline_derivations.c.timeline_id, timeline_derivations.c.revision)
