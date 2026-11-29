import hashlib

import pytest
from fastapi.testclient import TestClient

from hostelswap import auth, db
from hostelswap.api import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def fresh_limiter(monkeypatch):
    monkeypatch.setattr(auth, "login_limiter", auth.LoginLimiter())
    auth.clear_session_cache()


def configured(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")


def sign_in_as(monkeypatch, role, must_change=False):
    configured(monkeypatch)
    monkeypatch.setattr(db, "fetch_session_user", lambda *_: {
        "id": "u1", "roll_no": "1", "name": "T", "role": role,
        "must_change_password": must_change, "profile_completed": True,
    })
    client.cookies.set(auth.COOKIE_NAME, "tok")


def test_demo_and_schema_are_closed_to_the_public_when_a_database_is_configured(monkeypatch):
    configured(monkeypatch)
    client.cookies.clear()
    assert client.get("/api/demo").status_code == 401
    assert client.get("/api/schema").status_code == 401


def test_demo_and_schema_refuse_students(monkeypatch):
    sign_in_as(monkeypatch, "student")
    assert client.get("/api/demo").status_code == 403
    assert client.get("/api/schema").status_code == 403


def test_demo_k_is_bounded():
    assert client.get("/api/demo?k=100000").status_code == 422
    assert client.get("/api/demo?k=0").status_code == 422


def test_local_demo_without_a_database_still_works():
    assert client.get("/api/demo").status_code == 200


def test_login_locks_out_after_repeated_failures(monkeypatch):
    configured(monkeypatch)
    monkeypatch.setattr(db, "fetch_student_credentials", lambda *_: None)
    body = {"identifier": "1024030010", "password": "nope"}
    codes = [client.post("/api/auth/login", json=body).status_code for _ in range(7)]
    assert codes[:5] == [401] * 5
    assert codes[5:] == [429, 429]
    blocked = client.post("/api/auth/login", json=body)
    assert int(blocked.headers["retry-after"]) > 0


def test_lockout_is_per_account(monkeypatch):
    configured(monkeypatch)
    monkeypatch.setattr(db, "fetch_student_credentials", lambda *_: None)
    for _ in range(5):
        client.post("/api/auth/login", json={"identifier": "a", "password": "x"})
    other = client.post("/api/auth/login", json={"identifier": "b", "password": "x"})
    assert other.status_code == 401


def test_new_hashes_carry_their_cost_and_verify():
    stored = auth.hash_password("correct horse")
    assert stored.startswith("pbkdf2$600000$")
    assert auth.verify_password("correct horse", stored)
    assert not auth.verify_password("wrong", stored)
    assert not auth.needs_rehash(stored)


def test_legacy_hashes_still_verify_and_are_flagged_for_upgrade():
    salt = "00" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"old", bytes.fromhex(salt), 200_000).hex()
    legacy = f"{salt}${digest}"
    assert auth.verify_password("old", legacy)
    assert auth.needs_rehash(legacy)


def test_garbage_hash_is_rejected_not_a_crash():
    assert not auth.verify_password("x", "pbkdf2$abc")
    assert not auth.verify_password("x", "zz$yy")


def test_password_rules():
    with pytest.raises(ValueError):
        auth.check_new_password("short")
    auth.check_new_password("long enough")


def test_change_password_rejects_a_wrong_current_password(monkeypatch):
    sign_in_as(monkeypatch, "student")
    monkeypatch.setattr(db, "fetch_student_credentials", lambda *_: {
        "id": "u1", "role": "student", "name": "T", "roll_no": "1",
        "password_hash": auth.hash_password("right-password"),
    })
    response = client.post(
        "/api/auth/password",
        json={"currentPassword": "wrong", "newPassword": "brand new pass"},
    )
    assert response.status_code == 403


def test_change_password_enforces_length_and_novelty(monkeypatch):
    sign_in_as(monkeypatch, "student")
    monkeypatch.setattr(db, "fetch_student_credentials", lambda *_: {
        "id": "u1", "role": "student", "name": "T", "roll_no": "1",
        "password_hash": auth.hash_password("right-password"),
    })
    short = client.post("/api/auth/password",
                        json={"currentPassword": "right-password", "newPassword": "abc"})
    same = client.post("/api/auth/password",
                       json={"currentPassword": "right-password", "newPassword": "right-password"})
    assert short.status_code == 400 and same.status_code == 400


def test_change_password_succeeds_and_signs_out_other_sessions(monkeypatch):
    sign_in_as(monkeypatch, "student", must_change=True)
    saved = {}
    monkeypatch.setattr(db, "fetch_student_credentials", lambda *_: {
        "id": "u1", "role": "student", "name": "T", "roll_no": "1",
        "password_hash": auth.hash_password("temp-pass-1"),
    })
    monkeypatch.setattr(db, "set_password", lambda *a, **k: saved.update(args=a, kw=k))
    monkeypatch.setattr(db, "record_audit", lambda *a, **k: None)
    response = client.post("/api/auth/password",
                           json={"currentPassword": "temp-pass-1", "newPassword": "my own secret"})
    assert response.status_code == 200
    assert saved["args"][3] is False          # no longer forced to change
    assert saved["kw"]["keep_token"] == "tok"  # this session survives


def test_student_blocked_until_password_changed(monkeypatch):
    sign_in_as(monkeypatch, "student", must_change=True)
    assert client.get("/api/student/room").status_code == 403


def test_admin_endpoints_reject_bad_input(monkeypatch):
    sign_in_as(monkeypatch, "admin")
    monkeypatch.setattr(db, "hostel_exists", lambda *_: True)
    monkeypatch.setattr(db, "record_audit", lambda *a, **k: None)
    bad = client.put("/api/admin/hostels/h1/room-types", json={"roomType": "2SAC", "quantity": -3})
    assert bad.status_code == 422
    monkeypatch.setattr(db, "hostel_exists", lambda *_: False)
    missing = client.post("/api/admin/rounds", json={"hostelId": "nope"})
    assert missing.status_code == 404


def test_admin_can_reset_a_password(monkeypatch):
    sign_in_as(monkeypatch, "admin")
    saved = {}
    monkeypatch.setattr(db, "fetch_student_id_by_roll",
                        lambda *_: {"id": "s9", "roll_no": "9", "name": "Nine"})
    monkeypatch.setattr(db, "set_password", lambda *a, **k: saved.update(args=a))
    monkeypatch.setattr(db, "record_audit", lambda *a, **k: None)
    response = client.post("/api/admin/students/reset-password", json={"rollNo": "9"})
    assert response.status_code == 200
    temp = response.json()["temporaryPassword"]
    assert len(temp) >= 12
    assert auth.verify_password(temp, saved["args"][2])
    assert saved["args"][3] is True


def test_default_password_does_not_force_a_change(monkeypatch):
    configured(monkeypatch)
    monkeypatch.setattr(db, "fetch_student_credentials", lambda *_: {
        "id": "s1", "role": "student", "name": "T", "roll_no": "1",
        "password_hash": auth.hash_password(auth.DEFAULT_PASSWORD),
        "must_change_password": False, "profile_completed": False,
    })
    monkeypatch.setattr(db, "create_session", lambda *_: None)
    body = client.post(
        "/api/auth/login", json={"identifier": "1", "password": auth.DEFAULT_PASSWORD}
    ).json()
    assert body["mustChangePassword"] is False
    assert body["profileCompleted"] is False


def test_student_blocked_until_profile_is_filled(monkeypatch):
    sign_in_as(monkeypatch, "student")
    monkeypatch.setattr(db, "fetch_session_user", lambda *_: {
        "id": "u1", "roll_no": "1", "name": "T", "role": "student",
        "must_change_password": False, "profile_completed": False,
    })
    auth.clear_session_cache()
    assert client.get("/api/student/room").status_code == 403
    assert client.get("/api/auth/me").json()["profileCompleted"] is False


def test_profile_can_be_saved_and_normalises_input(monkeypatch):
    sign_in_as(monkeypatch, "student")
    saved = {}
    monkeypatch.setattr(db, "update_profile", lambda *a: saved.update(args=a))
    monkeypatch.setattr(db, "record_audit", lambda *a, **k: None)
    response = client.put("/api/auth/profile", json={
        "name": "  Asha   Rao ", "rollNo": "1024031234", "email": " Asha@Thapar.EDU "})
    assert response.status_code == 200
    assert saved["args"][2:] == ("Asha Rao", "1024031234", "asha@thapar.edu")


def test_profile_rejects_bad_email_and_duplicates(monkeypatch):
    sign_in_as(monkeypatch, "student")
    monkeypatch.setattr(db, "record_audit", lambda *a, **k: None)
    bad = client.put("/api/auth/profile", json={
        "name": "Asha Rao", "rollNo": "1024031234", "email": "not-an-email"})
    assert bad.status_code == 400

    def clash(*_):
        raise db.ProfileConflict("That roll number is already registered to another account.")

    monkeypatch.setattr(db, "update_profile", clash)
    dup = client.put("/api/auth/profile", json={
        "name": "Asha Rao", "rollNo": "1024031234", "email": "a@b.co"})
    assert dup.status_code == 409


def test_forgot_password_answers_the_same_for_known_and_unknown_emails(monkeypatch):
    configured(monkeypatch)
    sent = []
    monkeypatch.setattr(db, "create_password_reset", lambda *a: sent.append(a))
    monkeypatch.setattr(db, "fetch_student_by_email", lambda _c, e: (
        {"id": "s1", "name": "Asha", "email": e} if e == "known@x.co" else None))
    monkeypatch.setattr("hostelswap.mailer.send", lambda *a: True)
    monkeypatch.setattr(auth, "reset_limiter", auth.LoginLimiter(100))
    known = client.post("/api/auth/forgot-password", json={"email": "Known@x.co"})
    unknown = client.post("/api/auth/forgot-password", json={"email": "nobody@x.co"})
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()
    assert len(sent) == 1


def test_forgot_password_is_rate_limited(monkeypatch):
    configured(monkeypatch)
    monkeypatch.setattr(db, "fetch_student_by_email", lambda *_: None)
    codes = [client.post("/api/auth/forgot-password", json={"email": "a@b.co"}).status_code
             for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]


def test_reset_link_sets_a_new_password_once(monkeypatch):
    configured(monkeypatch)
    saved = {}
    spent = {"n": 0}

    def consume(_c, token_hash):
        spent["n"] += 1
        return "s1" if spent["n"] == 1 else None

    monkeypatch.setattr(db, "consume_password_reset", consume)
    monkeypatch.setattr(db, "set_password", lambda *a, **k: saved.update(args=a))
    monkeypatch.setattr(db, "record_audit", lambda *a, **k: None)
    body = {"token": "x" * 40, "newPassword": "a fresh password"}
    assert client.post("/api/auth/reset-password", json=body).status_code == 200
    assert auth.verify_password("a fresh password", saved["args"][2])
    assert client.post("/api/auth/reset-password", json=body).status_code == 400


def test_reset_rejects_a_weak_password_without_spending_the_link(monkeypatch):
    configured(monkeypatch)
    monkeypatch.setattr(db, "consume_password_reset", lambda *_: pytest.fail("spent"))
    response = client.post("/api/auth/reset-password",
                           json={"token": "x" * 40, "newPassword": "short"})
    assert response.status_code == 400


def test_reset_tokens_are_stored_hashed():
    token, stored = auth.new_reset_token()
    assert stored != token and stored == auth.hash_reset_token(token)


# ---- speed: pools and caches -------------------------------------------

def test_reads_use_an_autocommit_pool_and_writes_do_not(monkeypatch):
    made = {}

    class FakePool:
        def __init__(self, dsn, **kw):
            made[kw["kwargs"]["autocommit"]] = kw

    monkeypatch.setattr(db, "ConnectionPool", FakePool)
    monkeypatch.setattr(db, "_pools", {})
    db._read_pool("postgresql://x")
    db._pool("postgresql://x")
    assert set(made) == {True, False}
    assert made[True]["kwargs"]["keepalives"] == 1
    assert "check" not in made[True]          # no extra round trip per checkout


def test_every_read_function_uses_the_read_pool():
    import inspect
    for name in ("fetch_student_room", "fetch_student_round_status", "fetch_session_user",
                 "fetch_student_proposals", "fetch_preferences", "fetch_round_results"):
        assert "_read_pool(" in inspect.getsource(getattr(db, name)), name


def test_functions_that_write_keep_real_transactions():
    import inspect
    for name in ("set_password", "replace_preferences", "insert_proposal", "set_enrollment"):
        source = inspect.getsource(getattr(db, name))
        assert "_read_pool(" not in source and "commit()" in source, name


def test_slow_reads_are_cached_and_a_write_clears_them(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "_load_fetch_hostels", lambda cs: calls.append(cs) or [{"id": "1"}])
    db.clear_cache()
    db.fetch_hostels("dsn")
    db.fetch_hostels("dsn")
    assert len(calls) == 1
    db.clear_cache()
    db.fetch_hostels("dsn")
    assert len(calls) == 2


def test_missing_results_are_not_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "_load_fetch_round_room_types", lambda cs, r: calls.append(r))
    db.clear_cache()
    db.fetch_round_room_types("dsn", "r1")
    db.fetch_round_room_types("dsn", "r1")
    assert len(calls) == 2


def test_a_session_still_owing_a_profile_is_not_cached(monkeypatch):
    configured(monkeypatch)
    rows = iter([
        {"id": "u", "roll_no": "1", "name": "T", "role": "student",
         "must_change_password": False, "profile_completed": False},
        {"id": "u", "roll_no": "1", "name": "T", "role": "student",
         "must_change_password": False, "profile_completed": True},
    ])
    monkeypatch.setattr(db, "fetch_session_user", lambda *_: next(rows))
    auth.clear_session_cache()
    client.cookies.set(auth.COOKIE_NAME, "tok2")
    assert client.get("/api/auth/me").json()["profileCompleted"] is False
    assert client.get("/api/auth/me").json()["profileCompleted"] is True
