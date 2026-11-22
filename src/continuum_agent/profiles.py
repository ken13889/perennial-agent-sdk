"""Explicit operator adoption after an upgrade and idle profile reassignment."""
from __future__ import annotations

from sqlalchemy import select, update

from . import isolation
from . import schema as s
from .errors import ConfigurationError, PendingRun, UnknownConversation


async def reconfigure(sdk, cid, *, expected_partition, expected_fingerprint, adopt=False):
    if sdk.operator_only:
        raise ConfigurationError("Profile adoption/reassignment requires the registered target execution SDK")
    def operation(conn):
        # Runner acquisition and reconfiguration use the same lease->conversation order.
        isolation.lock_idle_lease(sdk.store, conn, cid)
        row = conn.execute(select(s.conversations).where(s.conversations.c.id == cid).with_for_update()).mappings().first()
        if row is None:
            raise UnknownConversation(cid)
        if row["partition"] != expected_partition or row["profile_fingerprint"] != expected_fingerprint:
            raise ConfigurationError("Source profile changed before reconfiguration")
        prompt = sdk._system_prompt(bool(row["history_search"]))
        if adopt:
            if row["profile_fingerprint"] is not None:
                raise ConfigurationError("Only conversations awaiting adoption after an upgrade may be adopted")
            # The host supplies the original registration; adoption never guesses from the
            # prompt. Waiting tools and authorizations stay as they are.
            if row["status"] == "deleting":
                raise PendingRun("Conversation deletion is in progress")
        else:
            isolation.check_idle(sdk.store, conn, row)
        context = dict(row["context"] or {})
        identity = dict(context.get("identity") or {})
        if identity:
            identity["agent_profile_revision"] = sdk.profile_revision
            context["identity"] = identity
        conn.execute(update(s.conversations).where(s.conversations.c.id == cid).values(
            partition=sdk.partition, profile_fingerprint=sdk.profile_fingerprint,
            system_prompt=prompt, context=context or None))
        events = [sdk.store._event(conn, cid, "conversation.partition_changed", {
            "old_partition": row["partition"], "new_partition": sdk.partition,
            "old_fingerprint": row["profile_fingerprint"], "new_fingerprint": sdk.profile_fingerprint,
            "adopted": adopt}, None)]
        if context != (row["context"] or {}):
            events.append(sdk.store._event(conn, cid, "conversation.identity_changed", {"identity": identity}, None))
        result = dict(conn.execute(select(s.conversations).where(s.conversations.c.id == cid)).mappings().one())
        return result, events
    result, events = await sdk.store.call(operation)
    await sdk.events_bus.publish(events)
    return result
