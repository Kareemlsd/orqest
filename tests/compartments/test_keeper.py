"""The compartments keeper: grants, audit, single-use release tickets, no leaks."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
import json
import secrets
import sqlite3
import tempfile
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

SECRET = "UNIQUE-SECRET-123"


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
        await keeper.read("a", "c", record_id="nope")
    event = (await keeper.audit())[0]
    assert (event.action, event.record_id, event.allowed) == ("read", "nope", False)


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
        envelope = {"record_id": pointer.record_id, "compartment": "c", "value": [SECRET]}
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
        await keeper.prepare_release("a", "c", "nope", owner_turn_id="owner-1")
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
            await keeper.read("a", "c", record_id="nope")
    finally:
        logger.remove(sink)
    assert len(warnings) == 2 and pointer.record_id not in warnings[0]
    assert "stranger" in warnings[0] and "nope" in warnings[1]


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


def test_a_records_validation_error_does_not_echo_the_value() -> None:
    with pytest.raises(ValidationError) as caught:
        Record(pointer="nope", value=SECRET)  # type: ignore[arg-type]
    assert SECRET not in str(caught.value)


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
