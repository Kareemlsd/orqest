"""The compartments keeper: grants, audit, single-use release tickets, no leaks."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
import json
import secrets
import sqlite3
import stat
import tempfile
import unicodedata
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from hypothesis import given, settings
from hypothesis import strategies as st
from loguru import logger
from pydantic import ValidationError

from orqest.compartments import (
    AccessEvent,
    CompartmentCorrupt,
    CompartmentDenied,
    Keeper,
    Pointer,
    Record,
    TicketInvalid,
)
from orqest.compartments import keeper as keeper_module

SECRET = "UNIQUE-SECRET-123"
MISSING_ID = "f" * 32
MALFORMED = "malformed name"


class AuthenticatedCipher:
    """A stream cipher with an HMAC tag: wrong keys and truncation raise. Test only."""

    def __init__(self, key: bytes) -> None:
        self._key = key

    def _stream(self, nonce: bytes, n: int) -> bytes:
        out = b""
        for i in itertools.count():
            if len(out) >= n:
                return out[:n]
            out += hashlib.sha256(self._key + nonce + i.to_bytes(8, "big")).digest()
        raise AssertionError("unreachable")

    def encrypt(self, data: bytes) -> bytes:
        nonce = secrets.token_bytes(16)
        body = bytes(a ^ b for a, b in zip(data, self._stream(nonce, len(data)), strict=True))
        return nonce + body + hmac.digest(self._key, nonce + body, "sha256")

    def decrypt(self, data: bytes) -> bytes:
        nonce, body, tag = data[:16], data[16:-32], data[-32:]
        if not hmac.compare_digest(tag, hmac.digest(self._key, nonce + body, "sha256")):
            raise ValueError("bad tag")
        return bytes(a ^ b for a, b in zip(body, self._stream(nonce, len(body)), strict=True))


class XorCipher:
    """No authentication at all: a wrong key produces garbage instead of raising."""

    def __init__(self, key: int) -> None:
        self._key = key

    def encrypt(self, data: bytes) -> bytes:
        return bytes(b ^ self._key for b in data)

    decrypt = encrypt


class NoOpCipher:
    def encrypt(self, data: bytes) -> bytes:
        return data

    def decrypt(self, data: bytes) -> bytes:
        return data


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def cipher_for(compartment: str) -> AuthenticatedCipher:
    return AuthenticatedCipher(f"key-{compartment}".encode())


async def owner_turn(turn_id: str) -> bool:
    return turn_id.startswith("owner-")


def make_keeper(db_path: Path, clock: Clock | None = None, **kw: Any) -> Keeper:
    kw.setdefault("cipher_for", cipher_for)
    kw.setdefault("is_owner_turn", owner_turn)
    return Keeper(db_path, clock=clock or Clock(), **kw)


def sql(db_path: Path, statement: str, *args: Any) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(statement, args)
    conn.close()


def disk_bytes(db_path: Path) -> bytes:
    return b"".join(p.read_bytes() for p in db_path.parent.glob(f"{db_path.name}*"))


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "compartments.db"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest_asyncio.fixture
async def keeper(db_path: Path, clock: Clock) -> AsyncIterator[Keeper]:
    async with make_keeper(db_path, clock) as k:
        yield k


@pytest.fixture
def caplog_loguru() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="TRACE", format="{message} {extra}")
    yield lines
    logger.remove(sink)


async def stored(keeper: Keeper, compartment: str = "c", assistant: str = "a") -> Pointer:
    """Grant read and write, and store one record holding the secret."""
    await keeper.grant(assistant, compartment, "read_write", approved_by="owner")
    return await keeper.write(assistant, compartment, "note", {"text": SECRET})


# Grants


@pytest.mark.asyncio
async def test_read_without_grant_is_denied_and_audited(keeper: Keeper) -> None:
    await keeper.grant("b", "c", "read", approved_by="owner")
    with pytest.raises(CompartmentDenied):
        await keeper.read("a", "c")
    event = (await keeper.audit())[0]
    assert (event.actor, event.action, event.compartment) == ("a", "read", "c")
    assert event.allowed is False
    assert event.reason


@pytest.mark.asyncio
async def test_write_then_read_with_grant(keeper: Keeper) -> None:
    grant = await keeper.grant("a", "c", "read_write", approved_by="owner")
    assert (grant.access, grant.approved_by) == ("read_write", "owner")
    pointer = await keeper.write("a", "c", "note", {"text": SECRET, "n": 1})
    records = await keeper.read("a", "c")
    assert [r.value for r in records] == [{"text": SECRET, "n": 1}]
    assert records[0].pointer == pointer
    assert pointer.created_by == "a"
    actions = {(e.action, e.record_id, e.allowed) for e in await keeper.audit()}
    assert ("write", pointer.record_id, True) in actions
    assert ("read", pointer.record_id, True) in actions


@pytest.mark.asyncio
async def test_read_only_grant_cannot_write(keeper: Keeper, db_path: Path) -> None:
    await keeper.grant("a", "c", "read", approved_by="owner")
    with pytest.raises(CompartmentDenied):
        await keeper.write("a", "c", "note", {"text": SECRET})
    assert await keeper.pointers("c") == []
    event = (await keeper.audit())[0]
    assert (event.action, event.allowed) == ("write", False)


@pytest.mark.asyncio
async def test_write_only_grant_cannot_read(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "write", approved_by="owner")
    await keeper.write("a", "c", "note", {"text": SECRET})
    with pytest.raises(CompartmentDenied):
        await keeper.read("a", "c")


@pytest.mark.asyncio
async def test_a_grant_covers_only_its_own_assistant_and_compartment(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    with pytest.raises(CompartmentDenied):
        await keeper.read("b", "c")
    with pytest.raises(CompartmentDenied):
        await keeper.read("a", "other")


@pytest.mark.asyncio
async def test_revoke_takes_effect_immediately(keeper: Keeper) -> None:
    await stored(keeper)
    await keeper.revoke("a", "c")
    assert await keeper.grants_for("a") == []
    with pytest.raises(CompartmentDenied):
        await keeper.read("a", "c")


@pytest.mark.asyncio
async def test_a_second_grant_replaces_the_first(keeper: Keeper, clock: Clock) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    clock.advance(1)
    await keeper.grant("a", "c", "read", approved_by="owner2")
    [grant] = await keeper.grants_for("a")
    assert (grant.access, grant.approved_by, grant.at) == ("read", "owner2", clock.now)
    with pytest.raises(CompartmentDenied):
        await keeper.write("a", "c", "note", {"text": SECRET})


@pytest.mark.asyncio
async def test_grant_needs_an_approver_and_a_known_access(keeper: Keeper) -> None:
    with pytest.raises(ValueError):
        await keeper.grant("a", "c", "read", approved_by="  ")
    with pytest.raises(ValueError):
        await keeper.grant("a", "c", "admin", approved_by="owner")  # type: ignore[arg-type]
    assert await keeper.grants_for("a") == []


@pytest.mark.asyncio
async def test_grants_and_revokes_are_audited(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "read", approved_by="owner")
    await keeper.revoke("a", "c")
    actions = [(e.action, e.actor) for e in await keeper.audit()]
    assert actions == [("revoke", "a"), ("grant", "owner")]


@given(ops=st.lists(st.sampled_from(["read", "write", "read_write", "revoke"]), max_size=8))
@settings(max_examples=30, deadline=None)
def test_access_follows_the_last_grant_and_every_attempt_is_audited(ops: list[str]) -> None:
    async def scenario(path: Path) -> None:
        async with make_keeper(path) as k:
            for op in ops:
                if op == "revoke":
                    await k.revoke("a", "c")
                else:
                    await k.grant("a", "c", op, approved_by="owner")  # type: ignore[arg-type]
            access = next((op for op in reversed(ops)), "revoke")
            attempts = {
                "read": (k.read("a", "c"), access in ("read", "read_write")),
                "write": (k.write("a", "c", "l", {"x": 1}), access in ("write", "read_write")),
            }
            for action, (attempt, allowed) in attempts.items():
                before = len(await k.audit(limit=1000))
                if allowed:
                    await attempt
                else:
                    with pytest.raises(CompartmentDenied):
                        await attempt
                events = await k.audit(limit=1000)
                assert len(events) > before
                assert (events[0].action, events[0].allowed) == (action, allowed)

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(scenario(Path(d) / "k.db"))


# Reading and storage


@pytest.mark.asyncio
async def test_value_is_not_plaintext_on_disk(keeper: Keeper, db_path: Path) -> None:
    await stored(keeper)
    assert SECRET.encode() not in disk_bytes(db_path)


@pytest.mark.asyncio
async def test_pointers_show_no_values(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    assert await keeper.pointers("c") == [pointer]
    assert SECRET not in repr(await keeper.pointers("c"))
    assert await keeper.pointers("other") == []


@pytest.mark.asyncio
async def test_read_is_newest_first_and_honours_limit_and_record_id(
    keeper: Keeper,
) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    first = await keeper.write("a", "c", "one", {"n": 1})
    await keeper.write("a", "c", "two", {"n": 2})
    assert [r.value["n"] for r in await keeper.read("a", "c")] == [2, 1]
    assert [r.value["n"] for r in await keeper.read("a", "c", limit=1)] == [2]
    assert [r.value["n"] for r in await keeper.read("a", "c", record_id=first.record_id)] == [1]


@pytest.mark.asyncio
async def test_read_with_a_bad_limit_raises(keeper: Keeper) -> None:
    await stored(keeper)
    with pytest.raises(ValueError):
        await keeper.read("a", "c", limit=-1)


@pytest.mark.asyncio
async def test_read_of_a_missing_record_raises_and_is_audited(keeper: Keeper) -> None:
    await stored(keeper)
    with pytest.raises(KeyError):
        await keeper.read("a", "c", record_id=MISSING_ID)
    event = (await keeper.audit())[0]
    assert (event.action, event.record_id, event.allowed) == ("read", None, False)
    assert event.reason == "no such record"


@pytest.mark.asyncio
async def test_a_grant_cannot_reach_a_record_in_another_compartment(keeper: Keeper) -> None:
    other = await stored(keeper, "other", "b")
    await keeper.grant("a", "c", "read", approved_by="owner")
    with pytest.raises(KeyError):
        await keeper.read("a", "c", record_id=other.record_id)
    with pytest.raises(KeyError):
        await keeper.prepare_release("a", "c", other.record_id, owner_turn_id="owner-1")


@pytest.mark.asyncio
async def test_a_value_must_be_json_and_the_error_does_not_echo_it(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "write", approved_by="owner")
    bad = {"text": SECRET, "bad": {SECRET}}
    with pytest.raises(ValueError) as caught:
        await keeper.write("a", "c", "note", bad)
    assert SECRET not in str(caught.value)
    assert caught.value.__context__ is None
    with pytest.raises(ValueError):
        await keeper.write("a", "c", "note", {"n": float("nan")})
    with pytest.raises(ValueError):
        await keeper.write("a", "c", "note", {"n": float("inf")})
    with pytest.raises(TypeError):
        await keeper.write("a", "c", "note", SECRET)  # type: ignore[arg-type]
    assert await keeper.pointers("c") == []


@pytest.mark.asyncio
async def test_a_cipher_that_does_not_encrypt_is_refused(db_path: Path) -> None:
    async with make_keeper(db_path, cipher_for=lambda _: NoOpCipher()) as k:
        await k.grant("a", "c", "write", approved_by="owner")
        with pytest.raises(RuntimeError):
            await k.write("a", "c", "note", {"text": SECRET})
    assert SECRET.encode() not in disk_bytes(db_path)


@pytest.mark.asyncio
async def test_a_failing_cipher_does_not_leak_through_the_error(db_path: Path) -> None:
    class Loud:
        def encrypt(self, data: bytes) -> bytes:
            raise ValueError(f"cannot encrypt {data!r}")

        def decrypt(self, data: bytes) -> bytes:
            raise AssertionError("unused")

    async with make_keeper(db_path, cipher_for=lambda _: Loud()) as k:
        await k.grant("a", "c", "write", approved_by="owner")
        with pytest.raises(RuntimeError) as caught:
            await k.write("a", "c", "note", {"text": SECRET})
    assert SECRET not in str(caught.value)
    assert caught.value.__context__ is None and caught.value.__cause__ is None


@pytest.mark.asyncio
async def test_using_a_closed_keeper_raises(db_path: Path) -> None:
    with pytest.raises(RuntimeError):
        await make_keeper(db_path).grants_for("a")


# Corruption (Review Focus 3)


def assert_corrupt_error_is_clean(error: CompartmentCorrupt, record_id: str) -> None:
    assert record_id in str(error)
    assert SECRET not in str(error)
    assert error.__context__ is None and error.__cause__ is None


@pytest.mark.asyncio
async def test_wrong_key_raises_corrupt_naming_the_record(keeper: Keeper, db_path: Path) -> None:
    pointer = await stored(keeper)
    async with make_keeper(db_path, cipher_for=lambda _: AuthenticatedCipher(b"wrong")) as k:
        with pytest.raises(CompartmentCorrupt) as caught:
            await k.read("a", "c")
        assert_corrupt_error_is_clean(caught.value, pointer.record_id)
        event = (await k.audit())[0]
        assert (event.action, event.record_id, event.allowed) == ("read", pointer.record_id, False)


@pytest.mark.asyncio
async def test_truncated_ciphertext_raises_corrupt(keeper: Keeper, db_path: Path) -> None:
    pointer = await stored(keeper)
    sql(db_path, "UPDATE records SET sealed = substr(sealed, 1, 10)")
    with pytest.raises(CompartmentCorrupt) as caught:
        await keeper.read("a", "c")
    assert_corrupt_error_is_clean(caught.value, pointer.record_id)


@pytest.mark.asyncio
async def test_an_unauthenticated_cipher_with_the_wrong_key_is_corrupt_not_garbage(
    db_path: Path,
) -> None:
    async with make_keeper(db_path, cipher_for=lambda _: XorCipher(1)) as k:
        pointer = await stored(k)
    async with make_keeper(db_path, cipher_for=lambda _: XorCipher(2)) as k:
        with pytest.raises(CompartmentCorrupt) as caught:
            await k.read("a", "c")
    assert_corrupt_error_is_clean(caught.value, pointer.record_id)


@pytest.mark.asyncio
async def test_valid_json_that_is_not_a_stored_record_is_corrupt(db_path: Path) -> None:
    cipher = XorCipher(1)
    async with make_keeper(db_path, cipher_for=lambda _: cipher) as k:
        pointer = await stored(k)
        with sqlite3.connect(db_path) as conn:
            [created_at] = conn.execute("SELECT created_at FROM records").fetchone()
        conn.close()
        envelope = {
            "record_id": pointer.record_id,
            "compartment": "c",
            "label": "note",
            "created_at": created_at,
            "created_by": "a",
            "value": [SECRET],
        }
        for payload in ([SECRET], {"text": SECRET}, SECRET, envelope):
            sealed = cipher.encrypt(json.dumps(payload).encode())
            sql(db_path, "UPDATE records SET sealed = ?", sealed)
            with pytest.raises(CompartmentCorrupt) as caught:
                await k.read("a", "c")
            assert_corrupt_error_is_clean(caught.value, pointer.record_id)


@pytest.mark.asyncio
async def test_swapped_ciphertexts_are_corrupt(keeper: Keeper, db_path: Path) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    first = await keeper.write("a", "c", "first", {"text": "first-value"})
    second = await keeper.write("a", "c", "second", {"text": "second-value"})
    with sqlite3.connect(db_path) as conn:
        [sealed] = conn.execute(
            "SELECT sealed FROM records WHERE record_id = ?", (second.record_id,)
        ).fetchone()
        conn.execute("UPDATE records SET sealed = ? WHERE record_id = ?", (sealed, first.record_id))
    conn.close()
    with pytest.raises(CompartmentCorrupt):
        await keeper.read("a", "c", record_id=first.record_id)


@pytest.mark.asyncio
async def test_one_corrupt_record_fails_the_whole_read(keeper: Keeper, db_path: Path) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    bad = await keeper.write("a", "c", "bad", {"text": "bad-value"})
    await keeper.write("a", "c", "good", {"text": "good-value"})
    sql(db_path, "UPDATE records SET sealed = x'00' WHERE record_id = ?", bad.record_id)
    with pytest.raises(CompartmentCorrupt) as caught:
        await keeper.read("a", "c")
    assert bad.record_id in str(caught.value)


@pytest.mark.asyncio
async def test_a_cipher_for_that_raises_is_corrupt(db_path: Path) -> None:
    keys = {"c": AuthenticatedCipher(b"k")}
    async with make_keeper(db_path, cipher_for=lambda name: keys[name]) as k:
        pointer = await stored(k)
        keys.clear()
        with pytest.raises(CompartmentCorrupt) as caught:
            await k.read("a", "c")
    assert_corrupt_error_is_clean(caught.value, pointer.record_id)


# Release tickets


@pytest.mark.asyncio
async def test_prepare_release_refuses_a_non_owner_turn(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    with pytest.raises(CompartmentDenied):
        await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="web-1")
    event = (await keeper.audit())[0]
    assert (event.action, event.record_id, event.allowed) == (
        "prepare_release",
        pointer.record_id,
        False,
    )


@pytest.mark.asyncio
async def test_prepare_release_needs_a_read_grant(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    await keeper.grant("a", "c", "write", approved_by="owner")
    with pytest.raises(CompartmentDenied):
        await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    assert (await keeper.audit())[0].allowed is False


@pytest.mark.parametrize("verdict", [False, None, 1, "yes"])
@pytest.mark.asyncio
async def test_prepare_release_accepts_only_a_literal_true(db_path: Path, verdict: Any) -> None:
    async def check(_: str) -> Any:
        return verdict

    async with make_keeper(db_path, is_owner_turn=check) as k:
        pointer = await stored(k)
        with pytest.raises(CompartmentDenied):
            await k.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")


@pytest.mark.asyncio
async def test_an_owner_check_that_fails_is_a_denial_and_audited(db_path: Path) -> None:
    async def check(_: str) -> bool:
        raise OSError(f"lookup failed for {SECRET}")

    async with make_keeper(db_path, is_owner_turn=check) as k:
        pointer = await stored(k)
        with pytest.raises(CompartmentDenied) as caught:
            await k.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
        assert SECRET not in str(caught.value)
        assert (await k.audit())[0].allowed is False


@pytest.mark.asyncio
async def test_prepare_release_of_a_missing_record_raises(keeper: Keeper) -> None:
    await stored(keeper)
    with pytest.raises(KeyError):
        await keeper.prepare_release("a", "c", MISSING_ID, owner_turn_id="owner-1")
    assert (await keeper.audit())[0].allowed is False


@pytest.mark.asyncio
async def test_prepare_release_carries_its_facts(keeper: Keeper, clock: Clock) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    assert (ticket.compartment, ticket.record_id) == ("c", pointer.record_id)
    assert (ticket.requester, ticket.owner_turn_id) == ("a", "owner-1")
    assert ticket.expires_at == clock.now + timedelta(seconds=300)


@pytest.mark.asyncio
async def test_redeem_returns_the_record_and_audits_who_confirmed(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    record = await keeper.redeem(ticket.ticket_id, confirmed_by="passkey:device-1")
    assert record.value == {"text": SECRET}
    assert record.pointer == pointer
    event = (await keeper.audit())[0]
    assert (event.action, event.actor, event.allowed) == ("redeem", "passkey:device-1", True)


@pytest.mark.asyncio
async def test_redeem_is_single_use(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    with pytest.raises(TicketInvalid):
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    event = (await keeper.audit())[0]
    assert (event.action, event.record_id, event.allowed) == ("redeem", pointer.record_id, False)


@pytest.mark.asyncio
async def test_concurrent_redeems_release_exactly_once(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    results = await asyncio.gather(
        *(keeper.redeem(ticket.ticket_id, confirmed_by="me") for _ in range(5)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, Record) for r in results) == 1
    assert sum(isinstance(r, TicketInvalid) for r in results) == 4


@pytest.mark.asyncio
async def test_two_keepers_on_one_file_release_exactly_once(db_path: Path) -> None:
    async with make_keeper(db_path) as a, make_keeper(db_path) as b:
        pointer = await stored(a)
        ticket = await a.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
        results = await asyncio.gather(
            a.redeem(ticket.ticket_id, confirmed_by="me"),
            b.redeem(ticket.ticket_id, confirmed_by="me"),
            return_exceptions=True,
        )
    assert sorted(type(r).__name__ for r in results) == ["Record", "TicketInvalid"]


@pytest.mark.asyncio
async def test_redeem_after_expiry_fails(keeper: Keeper, clock: Clock) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    clock.advance(300)
    with pytest.raises(TicketInvalid):
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    assert (await keeper.audit())[0].allowed is False


@pytest.mark.asyncio
async def test_redeem_just_before_expiry_succeeds(keeper: Keeper, clock: Clock) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    clock.advance(299.5)
    assert (await keeper.redeem(ticket.ticket_id, confirmed_by="me")).value == {"text": SECRET}


@pytest.mark.asyncio
async def test_ticket_stays_single_use_across_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "k.db"
    async with make_keeper(path) as k:
        pointer = await stored(k)
        ticket = await k.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    async with make_keeper(path) as k:
        assert (await k.redeem(ticket.ticket_id, confirmed_by="me")).value == {"text": SECRET}
    async with make_keeper(path) as k:
        with pytest.raises(TicketInvalid):
            await k.redeem(ticket.ticket_id, confirmed_by="me")


@pytest.mark.asyncio
async def test_ticket_stays_time_limited_across_a_restart(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "k.db"
    async with make_keeper(path, clock) as k:
        pointer = await stored(k)
        ticket = await k.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    clock.advance(301)
    async with make_keeper(path, clock) as k:
        with pytest.raises(TicketInvalid):
            await k.redeem(ticket.ticket_id, confirmed_by="me")


@pytest.mark.parametrize("confirmed_by", ["", "   "])
@pytest.mark.asyncio
async def test_redeem_without_confirmation_fails(keeper: Keeper, confirmed_by: str) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    with pytest.raises(TicketInvalid):
        await keeper.redeem(ticket.ticket_id, confirmed_by=confirmed_by)
    event = (await keeper.audit())[0]
    assert (event.action, event.actor, event.allowed) == ("redeem", "a", False)
    # A refused confirmation does not burn the ticket.
    assert (await keeper.redeem(ticket.ticket_id, confirmed_by="me")).value == {"text": SECRET}


@pytest.mark.asyncio
async def test_redeem_of_an_unknown_ticket_fails_and_is_audited(keeper: Keeper) -> None:
    with pytest.raises(TicketInvalid) as caught:
        await keeper.redeem("made-up-ticket", confirmed_by="me")
    assert "made-up-ticket" not in str(caught.value)
    event = (await keeper.audit())[0]
    assert (event.action, event.actor, event.compartment) == ("redeem", "me", None)
    assert event.allowed is False


@pytest.mark.asyncio
async def test_redeem_of_an_unencodable_ticket_is_an_audited_refusal(keeper: Keeper) -> None:
    with pytest.raises(TicketInvalid):
        await keeper.redeem("\ud800", confirmed_by="me")
    assert (await keeper.audit())[0].allowed is False


@pytest.mark.asyncio
async def test_redeem_after_the_grant_is_revoked_fails(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    await keeper.revoke("a", "c")
    with pytest.raises(TicketInvalid):
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    assert (await keeper.audit())[0].allowed is False


@pytest.mark.asyncio
async def test_redeem_of_a_corrupt_record_raises_and_keeps_the_ticket(
    keeper: Keeper, db_path: Path
) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    with sqlite3.connect(db_path) as conn:
        [good] = conn.execute("SELECT sealed FROM records").fetchone()
        conn.execute("UPDATE records SET sealed = x'00'")
    conn.close()
    with pytest.raises(CompartmentCorrupt):
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    assert (await keeper.audit())[0].allowed is False
    sql(db_path, "UPDATE records SET sealed = ?", good)
    assert (await keeper.redeem(ticket.ticket_id, confirmed_by="me")).value == {"text": SECRET}


@pytest.mark.asyncio
async def test_the_ticket_id_is_not_stored_or_audited(keeper: Keeper, db_path: Path) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    assert ticket.ticket_id.encode() not in disk_bytes(db_path)
    assert ticket.ticket_id not in repr(ticket)
    assert ticket.ticket_id not in repr(await keeper.audit())


def test_ticket_ttl_must_be_positive(db_path: Path) -> None:
    with pytest.raises(ValueError):
        make_keeper(db_path, ticket_ttl_s=0)


@pytest.mark.asyncio
async def test_ticket_ttl_is_configurable(db_path: Path, clock: Clock) -> None:
    async with make_keeper(db_path, clock, ticket_ttl_s=10) as k:
        pointer = await stored(k)
        ticket = await k.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
        other = await k.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
        assert ticket.ticket_id != other.ticket_id
        assert len(ticket.ticket_id) >= 32
        clock.advance(11)
        with pytest.raises(TicketInvalid):
            await k.redeem(ticket.ticket_id, confirmed_by="me")


# Leak check


@pytest.mark.asyncio
async def test_leak_check_finds_a_literal_value_only_for_readable_compartments(
    keeper: Keeper,
) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    await keeper.grant("b", "c", "write", approved_by="owner")
    await keeper.write("a", "c", "note", {"text": SECRET})
    text = f"by the way, {SECRET.lower()} is what you said"
    assert await keeper.leak_check("a", text) == ["note"]
    assert await keeper.leak_check("a", "nothing to see here") == []
    assert await keeper.leak_check("b", text) == []
    assert await keeper.leak_check("stranger", text) == []


@pytest.mark.asyncio
async def test_leak_check_sees_nested_strings_and_skips_short_or_other_values(
    keeper: Keeper,
) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    value = {"list": [{"deep": "nested-value"}], "short": "abcde", "n": 1234567, "blank": " " * 9}
    assert not [k for k in value if len(k) >= 6]  # keys are checked too
    await keeper.write("a", "c", "first", value)
    await keeper.write("a", "c", "second", {"text": "nested-value"})
    assert await keeper.leak_check("a", "NESTED-VALUE") == ["first", "second"]
    assert await keeper.leak_check("a", "abcde 1234567") == []
    assert await keeper.leak_check("a", " " * 20) == []


@pytest.mark.asyncio
async def test_leak_check_treats_exactly_six_characters_as_a_value(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    await keeper.write("a", "c", "note", {"text": "abcdef"})
    assert await keeper.leak_check("a", "xABCDEFx") == ["note"]


@pytest.mark.asyncio
async def test_leak_check_audits_a_hit_and_does_not_log_the_text(
    keeper: Keeper, caplog_loguru: list[str]
) -> None:
    pointer = await stored(keeper)
    await keeper.leak_check("a", f"has {SECRET}")
    event = (await keeper.audit())[0]
    assert (event.action, event.actor, event.record_id) == ("leak_check", "a", pointer.record_id)
    assert SECRET not in "".join(caplog_loguru)
    assert SECRET not in repr(event)


@pytest.mark.asyncio
async def test_leak_check_fails_closed_on_a_corrupt_record(keeper: Keeper, db_path: Path) -> None:
    pointer = await stored(keeper)
    sql(db_path, "UPDATE records SET sealed = x'00'")
    with pytest.raises(CompartmentCorrupt) as caught:
        await keeper.leak_check("a", "any text")
    assert pointer.record_id in str(caught.value)


@pytest.mark.asyncio
async def test_leak_check_can_leave_record_keys_out(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    await keeper.write("a", "c", "note", {"status": "active", "nested": {"children": ["Annabel"]}})
    assert await keeper.leak_check("a", "status children") == ["note"]
    assert await keeper.leak_check("a", "status children", match_keys=False) == []
    assert await keeper.leak_check("a", "with annabel", match_keys=False) == ["note"]
    assert await keeper.leak_check("a", "is active", match_keys=False) == ["note"]


# Audit


@pytest.mark.asyncio
async def test_audit_filters_by_compartment_and_limit(keeper: Keeper, clock: Clock) -> None:
    await stored(keeper, "c")
    await stored(keeper, "other")
    clock.advance(1)
    with pytest.raises(CompartmentDenied):
        await keeper.read("b", "c")
    events = await keeper.audit(compartment="c")
    assert all(isinstance(e, AccessEvent) for e in events)
    assert {e.compartment for e in events} == {"c"}
    assert events[0].at == clock.now
    assert len(await keeper.audit(limit=2)) == 2


@pytest.mark.asyncio
async def test_audit_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "k.db"
    async with make_keeper(path) as k:
        with pytest.raises(CompartmentDenied):
            await k.read("a", "c")
    async with make_keeper(path) as k:
        assert [e.allowed for e in await k.audit()] == [False]


# No leaks


@pytest.mark.asyncio
async def test_logs_never_contain_values(
    keeper: Keeper, db_path: Path, caplog_loguru: list[str]
) -> None:
    pointer = await stored(keeper)
    await keeper.read("a", "c")
    await keeper.leak_check("a", f"has {SECRET}")
    with pytest.raises(CompartmentDenied):
        await keeper.read("stranger", "c")
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    with pytest.raises(TicketInvalid):
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    sql(db_path, "UPDATE records SET sealed = x'00'")
    with pytest.raises(CompartmentCorrupt):
        await keeper.read("a", "c")
    logs = "".join(caplog_loguru)
    assert pointer.record_id in logs and "stranger" in logs  # names records and actors
    assert SECRET.lower() not in logs.lower()
    assert ticket.ticket_id not in logs


@pytest.mark.asyncio
async def test_only_refusals_log_at_warning(keeper: Keeper) -> None:
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING", format="{message}")
    try:
        pointer = await stored(keeper)
        await keeper.read("a", "c")
        assert warnings == []
        with pytest.raises(CompartmentDenied):
            await keeper.read("stranger", "c")
        with pytest.raises(KeyError):
            await keeper.read("a", "c", record_id=MISSING_ID)
    finally:
        logger.remove(sink)
    assert len(warnings) == 2 and pointer.record_id not in warnings[0]
    assert "stranger" in warnings[0] and "no such record" in warnings[1]


@given(value=st.text(min_size=1), key=st.text(min_size=1, max_size=5))
@settings(max_examples=50, deadline=None)
def test_a_records_repr_never_shows_its_value(value: str, key: str) -> None:
    marker = f"MARK{value}"
    pointer = Pointer(
        record_id="r",
        compartment="c",
        label="l",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        created_by="a",
    )
    record = Record(pointer=pointer, value={key: marker})
    for shown in (repr(record), str(record), f"{record}", f"{record!r}"):
        assert "MARK" not in shown
        assert "'r'" in shown


def test_a_records_validation_error_hides_the_value_only_from_its_text() -> None:
    with pytest.raises(ValidationError) as caught:
        Record(pointer="nope", value=SECRET)  # type: ignore[arg-type]
    assert SECRET not in str(caught.value)
    # Documented limit: the structured forms still carry the input.
    assert SECRET in repr(caught.value.errors())
    assert SECRET in caught.value.json()


def test_keeper_requires_a_cipher(db_path: Path) -> None:
    with pytest.raises(TypeError):
        Keeper(db_path, is_owner_turn=owner_turn)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        Keeper(db_path, cipher_for=None, is_owner_turn=owner_turn)  # type: ignore[arg-type]


def test_keeper_requires_an_owner_check(db_path: Path) -> None:
    with pytest.raises(TypeError):
        Keeper(db_path, cipher_for=cipher_for)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        Keeper(db_path, cipher_for=cipher_for, is_owner_turn=None)  # type: ignore[arg-type]


# Delete (I1)


@pytest.mark.asyncio
async def test_delete_removes_the_record_and_is_audited(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    await keeper.delete("a", pointer.record_id)
    assert await keeper.pointers("c") == []
    assert await keeper.read("a", "c") == []
    with pytest.raises(KeyError):
        await keeper.read("a", "c", record_id=pointer.record_id)
    deleted = [e for e in await keeper.audit() if e.action == "delete"]
    assert [(e.actor, e.record_id, e.allowed) for e in deleted] == [("a", pointer.record_id, True)]
    assert await keeper.leak_check("a", SECRET) == []


@pytest.mark.parametrize("access", ["read", None])
@pytest.mark.asyncio
async def test_delete_needs_a_write_grant(keeper: Keeper, access: str | None) -> None:
    pointer = await stored(keeper)
    if access:
        await keeper.grant("b", "c", access, approved_by="owner")  # type: ignore[arg-type]
    with pytest.raises(CompartmentDenied):
        await keeper.delete("b", pointer.record_id)
    event = (await keeper.audit())[0]
    assert (event.action, event.actor, event.compartment, event.record_id, event.allowed) == (
        "delete",
        "b",
        "c",
        pointer.record_id,
        False,
    )
    assert await keeper.pointers("c") == [pointer]


@pytest.mark.asyncio
async def test_a_write_grant_elsewhere_does_not_allow_delete(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    await keeper.grant("b", "other", "read_write", approved_by="owner")
    with pytest.raises(CompartmentDenied):
        await keeper.delete("b", pointer.record_id)


@pytest.mark.asyncio
async def test_delete_of_an_unknown_record_raises_and_is_audited(keeper: Keeper) -> None:
    with pytest.raises(KeyError):
        await keeper.delete("a", MISSING_ID)
    event = (await keeper.audit())[0]
    assert (event.action, event.record_id, event.allowed) == ("delete", None, False)


@pytest.mark.asyncio
async def test_delete_spends_open_tickets_on_the_record(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    other = await keeper.write("a", "c", "other", {"t": "other-value"})
    gone = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    kept = await keeper.prepare_release("a", "c", other.record_id, owner_turn_id="owner-1")
    await keeper.delete("a", pointer.record_id)
    with pytest.raises(TicketInvalid):
        await keeper.redeem(gone.ticket_id, confirmed_by="me")
    assert (await keeper.audit())[0].reason == "ticket spent"
    assert (await keeper.redeem(kept.ticket_id, confirmed_by="me")).value == {"t": "other-value"}


@pytest.mark.parametrize("checkpoint_first", [False, True])
@pytest.mark.asyncio
async def test_delete_leaves_no_bytes_in_the_file_or_wal(
    keeper: Keeper, db_path: Path, checkpoint_first: bool
) -> None:
    label = "LABEL-TO-DISAPPEAR"
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    pointer = await keeper.write("a", "c", label, {"t": SECRET})
    kept = await keeper.write("a", "c", "KEPT-LABEL", {"t": "kept-value"})
    with sqlite3.connect(db_path) as conn:
        [sealed] = conn.execute(
            "SELECT sealed FROM records WHERE record_id = ?", (pointer.record_id,)
        ).fetchone()
        if checkpoint_first:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    assert label.encode() in disk_bytes(db_path) and sealed in disk_bytes(db_path)

    await keeper.delete("a", pointer.record_id)

    on_disk = disk_bytes(db_path)
    assert label.encode() not in on_disk
    assert sealed not in on_disk
    assert sealed[:32] not in on_disk
    wal = db_path.with_name(db_path.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    assert b"KEPT-LABEL" in on_disk
    assert [r.pointer for r in await keeper.read("a", "c")] == [kept]


@pytest.mark.asyncio
async def test_the_connection_overwrites_freed_space(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The keeper asks for it itself: some SQLite builds, Debian's included, default to on.
    statements: list[str] = []
    real_execute = keeper_module.aiosqlite.Connection.execute

    def spying_execute(self: Any, sql: str, *args: Any, **kw: Any) -> Any:
        statements.append(sql)
        return real_execute(self, sql, *args, **kw)

    monkeypatch.setattr(keeper_module.aiosqlite.Connection, "execute", spying_execute)
    async with make_keeper(db_path) as k:
        assert "PRAGMA secure_delete=ON" in statements
        cur = await k._db.execute("PRAGMA secure_delete")  # type: ignore[union-attr]
        assert tuple(await cur.fetchone()) == (1,)


def hold_a_reader(db_path: Path) -> sqlite3.Connection:
    """A connection on an old snapshot, which keeps the log from being truncated."""
    reader = sqlite3.connect(db_path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM records").fetchall()
    return reader


def wal_size(db_path: Path) -> int:
    wal = db_path.with_name(db_path.name + "-wal")
    return wal.stat().st_size if wal.exists() else 0


@pytest.mark.asyncio
async def test_a_delete_with_a_busy_log_succeeds_and_says_the_purge_is_pending(
    keeper: Keeper, db_path: Path
) -> None:
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING", format="{message}")
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    pointer = await keeper.write("a", "c", "LABEL-TO-DISAPPEAR", {"t": SECRET})
    reader = hold_a_reader(db_path)
    try:
        await keeper.delete("a", pointer.record_id)  # the row is gone: this must not raise
        assert await keeper.pointers("c") == []
        event = (await keeper.audit())[0]
        assert (event.action, event.record_id, event.allowed) == (
            "delete",
            pointer.record_id,
            True,
        )
        assert "purge pending" in event.reason
        pending = [w for w in warnings if "purge pending" in w]
        assert len(pending) == 1 and pointer.record_id in pending[0]
        assert b"LABEL-TO-DISAPPEAR" in disk_bytes(db_path)  # honest: still there
    finally:
        reader.execute("ROLLBACK")
        reader.close()
        logger.remove(sink)
    await keeper.write("a", "c", "later", {"t": "later-value"})
    assert b"LABEL-TO-DISAPPEAR" not in disk_bytes(db_path)
    assert wal_size(db_path) == 0


@pytest.mark.asyncio
async def test_a_delete_never_raises_after_its_commit(
    keeper: Keeper, db_path: Path, monkeypatch: pytest.MonkeyPatch, caplog_loguru: list[str]
) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    pointer = await keeper.write("a", "c", "note", {"t": SECRET})
    real_audit = keeper._audit

    async def failing_audit(db: Any, attempt: Any, *, allowed: bool, reason: str) -> None:
        if "purge pending" in reason:
            raise sqlite3.OperationalError("database is locked")
        await real_audit(db, attempt, allowed=allowed, reason=reason)

    monkeypatch.setattr(keeper, "_audit", failing_audit)
    reader = hold_a_reader(db_path)
    try:
        await keeper.delete("a", pointer.record_id)
    finally:
        reader.execute("ROLLBACK")
        reader.close()
    assert await keeper.pointers("c") == []
    assert any(pointer.record_id in line and "OperationalError" in line for line in caplog_loguru)


@pytest.mark.asyncio
async def test_a_write_still_succeeds_and_stays_pending_while_the_reader_holds(
    keeper: Keeper, db_path: Path
) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    pointer = await keeper.write("a", "c", "LABEL-TO-DISAPPEAR", {"t": SECRET})
    reader = hold_a_reader(db_path)
    try:
        await keeper.delete("a", pointer.record_id)
        await keeper.write("a", "c", "later", {"t": "later-value"})
        assert b"LABEL-TO-DISAPPEAR" in disk_bytes(db_path)
    finally:
        reader.execute("ROLLBACK")
        reader.close()
    await keeper.write("a", "c", "later still", {"t": "still-later-value"})
    assert b"LABEL-TO-DISAPPEAR" not in disk_bytes(db_path)


@pytest.mark.asyncio
async def test_a_second_delete_of_a_gone_record_retries_the_purge(
    keeper: Keeper, db_path: Path
) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    pointer = await keeper.write("a", "c", "LABEL-TO-DISAPPEAR", {"t": SECRET})
    reader = hold_a_reader(db_path)
    await keeper.delete("a", pointer.record_id)
    reader.execute("ROLLBACK")
    reader.close()
    with pytest.raises(KeyError):
        await keeper.delete("a", pointer.record_id)
    assert b"LABEL-TO-DISAPPEAR" not in disk_bytes(db_path)


@pytest.mark.asyncio
async def test_a_later_delete_purges_an_earlier_pending_one(keeper: Keeper, db_path: Path) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    first = await keeper.write("a", "c", "LABEL-TO-DISAPPEAR", {"t": SECRET})
    second = await keeper.write("a", "c", "another", {"t": "another-value"})
    reader = hold_a_reader(db_path)
    await keeper.delete("a", first.record_id)
    reader.execute("ROLLBACK")
    reader.close()
    await keeper.delete("a", second.record_id)
    assert b"LABEL-TO-DISAPPEAR" not in disk_bytes(db_path)
    assert "purge pending" not in (await keeper.audit())[0].reason


@pytest.mark.asyncio
async def test_opening_purges_what_an_earlier_keeper_left_pending(db_path: Path) -> None:
    """The pending state lives in memory, so a crash must not strand the bytes."""
    async with make_keeper(db_path) as first:
        await first.grant("a", "c", "read_write", approved_by="owner")
        pointer = await first.write("a", "c", "LABEL-TO-DISAPPEAR", {"t": SECRET})
        reader = hold_a_reader(db_path)
        await first.delete("a", pointer.record_id)
        async with make_keeper(db_path):
            # Still held: opening neither fails nor waits on the reader for long.
            assert b"LABEL-TO-DISAPPEAR" in disk_bytes(db_path)
        reader.execute("ROLLBACK")
        reader.close()
        async with make_keeper(db_path):
            assert b"LABEL-TO-DISAPPEAR" not in disk_bytes(db_path)


@pytest.mark.asyncio
async def test_an_ordinary_write_does_not_truncate_the_log(keeper: Keeper, db_path: Path) -> None:
    await stored(keeper)
    assert wal_size(db_path) > 0


@pytest.mark.asyncio
async def test_a_busy_log_does_not_hold_up_the_keeper_for_long(
    keeper: Keeper, db_path: Path
) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    pointer = await keeper.write("a", "c", "note", {"t": SECRET})
    reader = hold_a_reader(db_path)
    try:
        loop = asyncio.get_running_loop()
        started = loop.time()
        await keeper.delete("a", pointer.record_id)
        await keeper.write("a", "c", "later", {"t": "later-value"})
        assert loop.time() - started < keeper_module._BUSY_TIMEOUT_S / 2
    finally:
        reader.execute("ROLLBACK")
        reader.close()


# Malformed names (I2)

MARK = "zqzqzq"
BAD_NAMES = [
    f"{MARK} with spaces",
    f"../../{MARK}/passwd",
    f"{MARK}\x00b",
    f"{MARK} ",
    f" {MARK}",
    f"{MARK}\n",
    MARK * 11,  # 66 characters
    f"{MARK}\u00e9",
    "",
]


def assert_refused_without_echo(
    mark: str, error: BaseException, logs: list[str], events: list[AccessEvent], db_path: Path
) -> None:
    assert mark not in str(error)
    assert mark not in "".join(logs)
    assert mark not in repr(events)
    assert mark.encode() not in disk_bytes(db_path)
    assert events[0].reason == MALFORMED
    assert events[0].allowed is False


@pytest.mark.parametrize("bad", BAD_NAMES)
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda k, bad: k.read(bad, "c"), id="read-assistant"),
        pytest.param(lambda k, bad: k.read("a", bad), id="read-compartment"),
        pytest.param(lambda k, bad: k.write(bad, "c", "l", {"t": 1}), id="write-assistant"),
        pytest.param(lambda k, bad: k.write("a", bad, "l", {"t": 1}), id="write-compartment"),
        pytest.param(
            lambda k, bad: k.prepare_release(bad, "c", MISSING_ID, owner_turn_id="owner-1"),
            id="release-requester",
        ),
        pytest.param(
            lambda k, bad: k.prepare_release("a", bad, MISSING_ID, owner_turn_id="owner-1"),
            id="release-compartment",
        ),
        pytest.param(lambda k, bad: k.delete(bad, MISSING_ID), id="delete-actor"),
        pytest.param(
            lambda k, bad: k.grant(bad, "c", "read", approved_by="owner"), id="grant-assistant"
        ),
        pytest.param(
            lambda k, bad: k.grant("a", bad, "read", approved_by="owner"), id="grant-compartment"
        ),
        pytest.param(lambda k, bad: k.revoke(bad, "c"), id="revoke-assistant"),
        pytest.param(lambda k, bad: k.revoke("a", bad), id="revoke-compartment"),
    ],
)
@pytest.mark.asyncio
async def test_a_malformed_name_is_refused_without_echo(
    keeper: Keeper, db_path: Path, caplog_loguru: list[str], call: Any, bad: str
) -> None:
    with pytest.raises(CompartmentDenied) as caught:
        await call(keeper, bad)
    events = await keeper.audit()
    assert_refused_without_echo(MARK, caught.value, caplog_loguru, events, db_path)


@pytest.mark.parametrize(
    "bad",
    [SECRET, "secret with spaces 123", "ABCDEF" + "0" * 26, "f" * 31, "f" * 33, "f" * 32 + "\n"],
)
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda k, bad: k.read("a", "c", record_id=bad), id="read"),
        pytest.param(
            lambda k, bad: k.prepare_release("a", "c", bad, owner_turn_id="owner-1"), id="release"
        ),
        pytest.param(lambda k, bad: k.delete("a", bad), id="delete"),
    ],
)
@pytest.mark.asyncio
async def test_a_record_id_must_have_its_issued_shape(
    keeper: Keeper, db_path: Path, caplog_loguru: list[str], call: Any, bad: str
) -> None:
    await stored(keeper)
    with pytest.raises(CompartmentDenied) as caught:
        await call(keeper, bad)
    events = await keeper.audit()
    # SECRET is stored encrypted, so it is not on disk either.
    assert_refused_without_echo(bad.strip(), caught.value, caplog_loguru, events, db_path)
    assert events[0].record_id is None


@pytest.mark.asyncio
async def test_a_malformed_name_nulls_only_the_malformed_fields(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "read", approved_by="owner")
    with pytest.raises(CompartmentDenied):
        await keeper.read("a", "not a name")
    event = (await keeper.audit())[0]
    assert (event.actor, event.action, event.compartment, event.record_id) == (
        "a",
        "read",
        None,
        None,
    )
    with pytest.raises(CompartmentDenied):
        await keeper.read("not a name", "c")
    event = (await keeper.audit())[0]
    assert (event.actor, event.compartment) == (None, "c")


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda k, s: k.read("a", s), id="read-compartment"),
        pytest.param(lambda k, s: k.write("a", s, "l", {"t": 1}), id="write-compartment"),
        pytest.param(
            lambda k, s: k.prepare_release("a", s, MISSING_ID, owner_turn_id="owner-1"),
            id="release-compartment",
        ),
        pytest.param(lambda k, s: k.revoke("a", s), id="revoke-compartment"),
        pytest.param(lambda k, s: k.revoke(s, "c"), id="revoke-assistant"),
    ],
)
@pytest.mark.asyncio
async def test_a_secret_shaped_like_a_name_is_not_recorded(
    keeper: Keeper, db_path: Path, caplog_loguru: list[str], call: Any
) -> None:
    """SECRET passes the identifier grammar, so an unknown name must not be echoed either."""
    await keeper.grant("a", "c", "read", approved_by="owner")
    try:
        await call(keeper, SECRET)
    except CompartmentDenied as e:
        assert SECRET not in str(e)
    assert SECRET not in "".join(caplog_loguru)
    assert SECRET not in repr(await keeper.audit())
    assert SECRET.encode() not in disk_bytes(db_path)


@pytest.mark.asyncio
async def test_an_unknown_record_id_is_not_echoed(keeper: Keeper, caplog_loguru: list[str]) -> None:
    await stored(keeper)
    secret_hex = "0123456789abcdef" * 2
    for call in (
        keeper.read("a", "c", record_id=secret_hex),
        keeper.prepare_release("a", "c", secret_hex, owner_turn_id="owner-1"),
        keeper.delete("a", secret_hex),
    ):
        with pytest.raises(KeyError) as caught:
            await call
        assert secret_hex not in str(caught.value)
    with pytest.raises(CompartmentDenied):
        await keeper.read("stranger", "c", record_id=secret_hex)
    assert secret_hex not in "".join(caplog_loguru)
    assert secret_hex not in repr(await keeper.audit())


# Labels holding the secret (I3)


@pytest.mark.parametrize(
    "label",
    [
        f"door {SECRET}",
        SECRET,
        SECRET.lower(),
        "door  UNIQUE-SECRET-123 ",
        "UNIQUE-SECRET-123".replace("-", "\uff0d"),
    ],
)
@pytest.mark.asyncio
async def test_a_label_holding_the_secret_is_refused_without_echo(
    keeper: Keeper, db_path: Path, caplog_loguru: list[str], label: str
) -> None:
    await keeper.grant("a", "c", "write", approved_by="owner")
    with pytest.raises(CompartmentDenied) as caught:
        await keeper.write("a", "c", label, {"t": SECRET})
    assert SECRET not in str(caught.value) and label not in str(caught.value)
    assert await keeper.pointers("c") == []
    event = (await keeper.audit())[0]
    assert (event.action, event.allowed) == ("write", False)
    assert SECRET not in repr(event) and SECRET not in "".join(caplog_loguru)
    assert SECRET.encode() not in disk_bytes(db_path)


@pytest.mark.asyncio
async def test_a_label_may_hold_a_short_value(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "write", approved_by="owner")
    await keeper.write("a", "c", "abc note", {"t": "abc"})
    assert [p.label for p in await keeper.pointers("c")] == ["abc note"]


# A release refused before it reached the keeper


@pytest.mark.asyncio
async def test_refuse_release_is_audited_and_does_nothing_else(
    keeper: Keeper, db_path: Path
) -> None:
    pointer = await stored(keeper)
    assert await keeper.refuse_release("a", "c", pointer.record_id) is None
    event = (await keeper.audit(compartment="c"))[0]
    assert (event.actor, event.action, event.record_id, event.allowed, event.reason) == (
        "a",
        "prepare_release",
        pointer.record_id,
        False,
        "no owner message",
    )
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone() == (0,)
    conn.close()


@pytest.mark.parametrize(
    ("compartment", "record_id"),
    [
        (f"../{SECRET}", MISSING_ID),  # malformed
        (SECRET, MISSING_ID),  # well formed, unknown
        ("c", f"not an id {SECRET}"),  # malformed
        ("c", SECRET),  # malformed
    ],
)
@pytest.mark.asyncio
async def test_refuse_release_keeps_what_a_model_typed_out_of_the_trail(
    keeper: Keeper, db_path: Path, caplog_loguru: list[str], compartment: str, record_id: str
) -> None:
    await stored(keeper)
    await keeper.refuse_release("a", compartment, record_id)
    event = (await keeper.audit())[0]
    assert (event.action, event.allowed, event.record_id) == ("prepare_release", False, None)
    assert SECRET not in str(event.compartment)
    assert SECRET not in "".join(caplog_loguru)


@pytest.mark.asyncio
async def test_refuse_release_blanks_a_malformed_actor(keeper: Keeper) -> None:
    await keeper.refuse_release(f"../{SECRET}", "c", MISSING_ID)
    assert (await keeper.audit())[0].actor is None


@pytest.mark.asyncio
async def test_refuse_release_of_a_record_in_another_compartment_drops_the_record(
    keeper: Keeper,
) -> None:
    pointer = await stored(keeper)
    await keeper.grant("a", "d", "read", approved_by="owner")
    await keeper.refuse_release("a", "d", pointer.record_id)
    event = (await keeper.audit(compartment="d"))[0]
    assert (event.compartment, event.record_id) == ("d", None)


# Owner turn in the audit (I4)


@pytest.mark.asyncio
async def test_a_refused_release_audits_a_well_formed_turn_id(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    with pytest.raises(CompartmentDenied):
        await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="web-1")
    assert "web-1" in (await keeper.audit())[0].reason
    with pytest.raises(CompartmentDenied):
        await keeper.prepare_release("b", "c", pointer.record_id, owner_turn_id="owner-1")
    assert "owner-1" in (await keeper.audit())[0].reason
    with pytest.raises(KeyError):
        await keeper.prepare_release("a", "c", MISSING_ID, owner_turn_id="owner-1")
    assert "owner-1" in (await keeper.audit())[0].reason


@pytest.mark.asyncio
async def test_a_refused_release_does_not_audit_a_malformed_turn_id(
    keeper: Keeper, caplog_loguru: list[str]
) -> None:
    pointer = await stored(keeper)
    turn = "turn id with a secret in it"
    with pytest.raises(CompartmentDenied) as caught:
        await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id=turn)
    assert turn not in str(caught.value)
    assert turn not in repr(await keeper.audit())
    assert turn not in "".join(caplog_loguru)


# Leak check normalization (I6)


@pytest.mark.parametrize(
    ("stored_text", "outgoing"),
    [
        pytest.param("meet at  the   old pier", "Meet at the old pier", id="stored-spacing"),
        pytest.param("meet at the old pier", "meet  at\tthe old pier", id="outgoing-spacing"),
        pytest.param("meet at the old pier", "meet at\n    the old\npier today", id="line-wrap"),
        pytest.param(
            unicodedata.normalize("NFC", "cr\u00e8me br\u00fbl\u00e9e"),
            unicodedata.normalize("NFD", "cr\u00e8me br\u00fbl\u00e9e"),
            id="nfc-stored-nfd-outgoing",
        ),
        pytest.param(
            unicodedata.normalize("NFD", "cr\u00e8me br\u00fbl\u00e9e"),
            unicodedata.normalize("NFC", "cr\u00e8me br\u00fbl\u00e9e"),
            id="nfd-stored-nfc-outgoing",
        ),
        pytest.param("code 4417xk", "CODE \uff14\uff14\uff11\uff17XK", id="nfkc-fullwidth"),
        pytest.param("stra\u00dfe zehn", "STRASSE ZEHN", id="casefold"),
    ],
)
@pytest.mark.asyncio
async def test_leak_check_normalizes_both_sides(
    keeper: Keeper, stored_text: str, outgoing: str
) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    await keeper.write("a", "c", "note", {"t": stored_text})
    assert await keeper.leak_check("a", outgoing) == ["note"]


@pytest.mark.asyncio
async def test_leak_check_also_checks_dict_keys(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    await keeper.write("a", "c", "note", {"nested": [{"4417-XK": True}], "ab": 1})
    assert await keeper.leak_check("a", "the 4417-xk one") == ["note"]
    # A long ordinary key counts as well: part of the documented trade-off.
    assert await keeper.leak_check("a", "this is nested") == ["note"]
    assert await keeper.leak_check("a", "ab") == []


@pytest.mark.asyncio
async def test_leak_check_length_is_measured_after_normalizing(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    await keeper.write("a", "c", "note", {"t": "a  b  c"})  # 7 raw, 5 normalized
    assert await keeper.leak_check("a", "a b c") == []


@pytest.mark.asyncio
async def test_leak_check_passes_a_fragment_of_a_longer_value(keeper: Keeper) -> None:
    """Documented limit: only the whole stored string matches."""
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    await keeper.write("a", "c", "note", {"t": "the code is 4417-XK"})
    assert await keeper.leak_check("a", "the code is 4417-XK") == ["note"]
    assert await keeper.leak_check("a", "it is 4417-XK") == []


@pytest.mark.asyncio
async def test_leak_check_refuses_on_a_short_common_value(keeper: Keeper) -> None:
    """Documented trade-off: a common word inside another word is still a hit."""
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    await keeper.write("a", "c", "state", {"s": "active"})
    assert await keeper.leak_check("a", "the plan is inactive") == ["state"]


# Risks without a test (I8)


@pytest.mark.asyncio
async def test_a_row_moved_between_compartments_under_a_shared_key_is_corrupt(
    db_path: Path,
) -> None:
    shared = AuthenticatedCipher(b"shared")
    async with make_keeper(db_path, cipher_for=lambda _: shared) as k:
        pointer = await stored(k)
        await k.grant("a", "other", "read", approved_by="owner")
        sql(db_path, "UPDATE records SET compartment = 'other'")
        with pytest.raises(CompartmentCorrupt) as caught:
            await k.read("a", "other")
        assert_corrupt_error_is_clean(caught.value, pointer.record_id)


@pytest.mark.parametrize("name", ["C", "c ", "%", "_", "*", "c%", "c_"])
@pytest.mark.asyncio
async def test_grants_match_a_compartment_exactly(keeper: Keeper, name: str) -> None:
    await stored(keeper)
    with pytest.raises(CompartmentDenied):
        await keeper.read("a", name)
    with pytest.raises(CompartmentDenied):
        await keeper.write("a", name, "note", {"t": 1})


@pytest.mark.parametrize("name", ["A", "a ", "%", "_", "*"])
@pytest.mark.asyncio
async def test_grants_match_an_assistant_exactly(keeper: Keeper, name: str) -> None:
    await stored(keeper)
    with pytest.raises(CompartmentDenied):
        await keeper.read(name, "c")


@pytest.mark.asyncio
async def test_a_failed_open_closes_the_connection(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path.write_bytes(b"this is not a database file" * 100)
    closes: list[int] = []
    real_close = keeper_module.aiosqlite.Connection.close

    async def counting_close(self: Any) -> None:
        closes.append(1)
        await real_close(self)

    monkeypatch.setattr(keeper_module.aiosqlite.Connection, "close", counting_close)
    k = make_keeper(db_path)
    with pytest.raises(sqlite3.DatabaseError):
        await k.__aenter__()
    assert closes == [1]
    with pytest.raises(RuntimeError):
        await k.grants_for("a")


# Tickets die with their grant (M1)


@pytest.mark.asyncio
async def test_revoke_spends_open_tickets_so_a_regrant_cannot_revive_them(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    await keeper.revoke("a", "c")
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    with pytest.raises(TicketInvalid):
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")


@pytest.mark.asyncio
async def test_revoke_leaves_other_assistants_tickets_alone(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    await keeper.grant("b", "c", "read", approved_by="owner")
    ticket = await keeper.prepare_release("b", "c", pointer.record_id, owner_turn_id="owner-1")
    await keeper.revoke("a", "c")
    assert (await keeper.redeem(ticket.ticket_id, confirmed_by="me")).value == {"text": SECRET}


@pytest.mark.asyncio
async def test_a_downgrade_to_write_spends_open_tickets(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    await keeper.grant("a", "c", "write", approved_by="owner")
    await keeper.grant("a", "c", "read", approved_by="owner")
    with pytest.raises(TicketInvalid):
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")


# Integrity of the row (M2) and timestamps (M4)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("label", "another label"),
        ("created_by", "somebody-else"),
        ("created_at", "2020-01-01T00:00:00+00:00"),
        ("created_at", "not a time"),
        ("record_id", MISSING_ID),
    ],
)
@pytest.mark.asyncio
async def test_a_tampered_row_is_corrupt(
    keeper: Keeper, db_path: Path, column: str, value: str
) -> None:
    await stored(keeper)
    sql(db_path, f"UPDATE records SET {column} = ?", value)  # noqa: S608
    with pytest.raises(CompartmentCorrupt) as caught:
        await keeper.read("a", "c")
    assert SECRET not in str(caught.value)
    assert caught.value.__context__ is None
    event = (await keeper.audit())[0]
    assert (event.action, event.allowed, event.reason) == ("read", False, "corrupt record")


@pytest.mark.asyncio
async def test_a_bad_timestamp_in_pointers_names_the_record(keeper: Keeper, db_path: Path) -> None:
    pointer = await stored(keeper)
    sql(db_path, "UPDATE records SET created_at = 'not a time'")
    with pytest.raises(CompartmentCorrupt) as caught:
        await keeper.pointers("c")
    assert pointer.record_id in str(caught.value)
    assert caught.value.__context__ is None


@pytest.mark.asyncio
async def test_bad_timestamps_in_grants_and_audit_are_corrupt(
    keeper: Keeper, db_path: Path
) -> None:
    await stored(keeper)
    sql(db_path, "UPDATE grants SET at = 'not a time'")
    with pytest.raises(CompartmentCorrupt):
        await keeper.grants_for("a")
    sql(db_path, "UPDATE audit SET at = 'not a time'")
    with pytest.raises(CompartmentCorrupt):
        await keeper.audit()


@pytest.mark.parametrize("bad", ["not a time", "2026-11-08T12:00:00"])
@pytest.mark.asyncio
async def test_a_bad_ticket_timestamp_is_corrupt_and_audited(
    keeper: Keeper, db_path: Path, bad: str
) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    sql(db_path, "UPDATE tickets SET expires_at = ?", bad)
    with pytest.raises(CompartmentCorrupt) as caught:
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    assert pointer.record_id in str(caught.value)
    event = (await keeper.audit())[0]
    assert (event.action, event.allowed) == ("redeem", False)


# Closing and opening (M7, M8, M10)


@pytest.mark.asyncio
async def test_close_lets_in_flight_work_finish(db_path: Path) -> None:
    k = make_keeper(db_path)
    await k.__aenter__()
    await k.grant("a", "c", "read_write", approved_by="owner")
    writes = [asyncio.create_task(k.write("a", "c", f"n{i}", {"i": i})) for i in range(5)]
    await asyncio.sleep(0)
    await k.__aexit__(None, None, None)
    results = await asyncio.gather(*writes, return_exceptions=True)
    assert all(isinstance(r, Pointer) for r in results), results
    async with make_keeper(db_path) as again:
        assert len(await again.pointers("c")) == 5


@pytest.mark.asyncio
async def test_work_queued_behind_a_close_raises_not_open(db_path: Path) -> None:
    k = make_keeper(db_path)
    await k.__aenter__()
    closing = asyncio.create_task(k.__aexit__(None, None, None))
    await asyncio.sleep(0)
    late = asyncio.create_task(k.grants_for("a"))
    await closing
    with pytest.raises(RuntimeError, match="not open"):
        await late


@pytest.mark.asyncio
async def test_first_open_retries_while_the_file_is_locked(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keeper_module, "_BUSY_TIMEOUT_S", 0.001)
    holder = sqlite3.connect(db_path, isolation_level=None)
    holder.execute("CREATE TABLE occupying (x)")
    holder.execute("BEGIN EXCLUSIVE")
    asyncio.get_running_loop().call_later(0.15, holder.execute, "COMMIT")
    try:
        async with make_keeper(db_path) as k:
            assert await k.grants_for("a") == []
    finally:
        holder.close()


@pytest.mark.asyncio
async def test_concurrent_first_opens_all_succeed(db_path: Path) -> None:
    keepers = [make_keeper(db_path) for _ in range(8)]
    await asyncio.gather(*(k.__aenter__() for k in keepers))
    try:
        for k in keepers:
            assert await k.grants_for("a") == []
    finally:
        await asyncio.gather(*(k.__aexit__(None, None, None) for k in keepers))


@pytest.mark.asyncio
async def test_a_file_from_a_newer_version_is_refused_and_left_alone(db_path: Path) -> None:
    sql(db_path, "PRAGMA user_version = 99")
    k = make_keeper(db_path)
    with pytest.raises(RuntimeError, match="99"):
        await k.__aenter__()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (99,)
        assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone() == (0,)
    conn.close()


@pytest.mark.asyncio
async def test_an_open_stamps_a_fresh_file_only(db_path: Path) -> None:
    async with make_keeper(db_path):
        pass
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (keeper_module.SCHEMA_VERSION,)
    conn.close()


@pytest.mark.asyncio
async def test_the_database_files_are_private(db_path: Path) -> None:
    db_path.touch(mode=0o644)
    db_path.chmod(0o644)
    async with make_keeper(db_path) as k:
        await stored(k)
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        wal = db_path.with_name(db_path.name + "-wal")
        assert stat.S_IMODE(wal.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "value",
    [
        {1: "x"},
        {"nested": {2: "x"}},
        {"list": [{None: "x"}]},
        {True: "x"},
        {"t": ("not", "json")},
    ],
)
@pytest.mark.asyncio
async def test_non_json_shapes_are_rejected_not_coerced(
    keeper: Keeper, value: dict[Any, Any]
) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    with pytest.raises(ValueError):
        await keeper.write("a", "c", "note", value)
    assert await keeper.pointers("c") == []


@pytest.mark.asyncio
async def test_cipher_failures_log_only_the_exception_type(
    db_path: Path, caplog_loguru: list[str]
) -> None:
    class Loud:
        def encrypt(self, data: bytes) -> bytes:
            raise OverflowError(f"cannot encrypt {data!r}")

        def decrypt(self, data: bytes) -> bytes:
            raise ZeroDivisionError(f"cannot decrypt {SECRET}")

    async with make_keeper(db_path) as k:
        pointer = await stored(k)
    async with make_keeper(db_path, cipher_for=lambda _: Loud()) as k:
        with pytest.raises(RuntimeError):
            await k.write("a", "c", "note", {"text": SECRET})
        with pytest.raises(CompartmentCorrupt):
            await k.read("a", "c")
    logs = "".join(caplog_loguru)
    assert "OverflowError" in logs and "ZeroDivisionError" in logs
    assert pointer.record_id in logs
    assert SECRET not in logs


# Private refusal type (M9)


@pytest.mark.asyncio
async def test_a_stray_key_error_rolls_back(keeper: Keeper) -> None:
    await stored(keeper)
    before = len(await keeper.audit(limit=1000))
    with pytest.raises(KeyError):
        async with keeper._transaction() as db:
            await db.execute(
                "INSERT INTO audit (at, actor, action, allowed, reason)"
                " VALUES ('x', 'x', 'x', 0, 'x')"
            )
            raise KeyError("a bug, not a refusal")
    assert len(await keeper.audit(limit=1000)) == before


@pytest.mark.asyncio
async def test_redeem_refuses_when_the_grant_is_missing_however_it_went(
    keeper: Keeper, db_path: Path
) -> None:
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    sql(db_path, "DELETE FROM grants")
    with pytest.raises(TicketInvalid):
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")


# Labels are checked against values only (round 2)


@pytest.mark.asyncio
async def test_a_label_may_name_a_key_of_its_value(keeper: Keeper) -> None:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    await keeper.write("a", "c", "reading log", {"reading": 120})
    assert [p.label for p in await keeper.pointers("c")] == ["reading log"]
    assert await keeper.leak_check("a", "the reading was fine") == [
        "reading log"
    ]  # keys count here


# Tickets are spent one at a time (round 2)


@pytest.mark.asyncio
async def test_redeeming_one_of_two_open_tickets_spends_only_that_one(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    first = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    second = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-2")
    assert (await keeper.redeem(first.ticket_id, confirmed_by="me")).value == {"text": SECRET}
    assert (await keeper.redeem(second.ticket_id, confirmed_by="me")).value == {"text": SECRET}
    with pytest.raises(TicketInvalid):
        await keeper.redeem(first.ticket_id, confirmed_by="me")


@pytest.mark.asyncio
async def test_revoke_leaves_tickets_on_another_compartment_alone(keeper: Keeper) -> None:
    await stored(keeper, "c")
    other = await stored(keeper, "other")
    ticket = await keeper.prepare_release("a", "other", other.record_id, owner_turn_id="owner-1")
    await keeper.revoke("a", "c")
    assert (await keeper.redeem(ticket.ticket_id, confirmed_by="me")).value == {"text": SECRET}


@pytest.mark.asyncio
async def test_replacing_read_with_read_write_keeps_tickets(keeper: Keeper) -> None:
    pointer = await stored(keeper)
    await keeper.grant("a", "c", "read", approved_by="owner")
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    assert (await keeper.redeem(ticket.ticket_id, confirmed_by="me")).value == {"text": SECRET}


# What the audit keeps and what it blanks (round 2)


@pytest.mark.asyncio
async def test_a_record_id_from_another_compartment_is_blanked_in_the_audit(
    keeper: Keeper,
) -> None:
    other = await stored(keeper, "other", "b")
    await keeper.grant("a", "c", "read", approved_by="owner")
    with pytest.raises(KeyError):
        await keeper.read("a", "c", record_id=other.record_id)
    event = (await keeper.audit())[0]
    assert (event.compartment, event.record_id) == ("c", None)


@pytest.mark.asyncio
async def test_a_ticket_refused_after_a_delete_keeps_its_record_in_the_audit(
    keeper: Keeper,
) -> None:
    """The keeper issued these ids itself, so they are not something a caller typed."""
    pointer = await stored(keeper)
    ticket = await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id="owner-1")
    await keeper.delete("a", pointer.record_id)
    await keeper.revoke("a", "c")
    with pytest.raises(TicketInvalid):
        await keeper.redeem(ticket.ticket_id, confirmed_by="me")
    event = (await keeper.audit())[0]
    assert (event.action, event.compartment, event.record_id, event.allowed) == (
        "redeem",
        "c",
        pointer.record_id,
        False,
    )


@pytest.mark.asyncio
async def test_a_malformed_actor_leaves_the_well_formed_fields_in_the_audit(
    keeper: Keeper,
) -> None:
    pointer = await stored(keeper)
    with pytest.raises(CompartmentDenied):
        await keeper.delete("not a name", pointer.record_id)
    event = (await keeper.audit())[0]
    assert (event.actor, event.action, event.record_id) == (None, "delete", pointer.record_id)
    with pytest.raises(CompartmentDenied):
        await keeper.read("not a name", "c", record_id=pointer.record_id)
    event = (await keeper.audit())[0]
    assert (event.actor, event.compartment, event.record_id) == (None, "c", pointer.record_id)
    with pytest.raises(CompartmentDenied):
        await keeper.read("a", "not a name", record_id=pointer.record_id)
    event = (await keeper.audit())[0]
    assert (event.actor, event.compartment, event.record_id) == ("a", None, pointer.record_id)


# Lookups refuse malformed names too (round 2)


@pytest.mark.parametrize("bad", BAD_NAMES)
@pytest.mark.parametrize(
    ("action", "call"),
    [
        pytest.param("leak_check", lambda k, bad: k.leak_check(bad, "text"), id="leak_check"),
        pytest.param("grants_for", lambda k, bad: k.grants_for(bad), id="grants_for"),
        pytest.param("pointers", lambda k, bad: k.pointers(bad), id="pointers"),
    ],
)
@pytest.mark.asyncio
async def test_a_lookup_refuses_a_malformed_name_rather_than_reading_as_clean(
    keeper: Keeper, db_path: Path, caplog_loguru: list[str], action: str, call: Any, bad: str
) -> None:
    with pytest.raises(CompartmentDenied) as caught:
        await call(keeper, bad)
    events = await keeper.audit()
    assert_refused_without_echo(MARK, caught.value, caplog_loguru, events, db_path)
    assert events[0].action == action


@pytest.mark.asyncio
async def test_a_lookup_with_a_well_formed_name_still_reads_as_empty(keeper: Keeper) -> None:
    assert await keeper.leak_check("stranger", "text") == []
    assert await keeper.grants_for("stranger") == []
    assert await keeper.pointers("nothing-here") == []
    assert await keeper.audit() == []
