import pytest
from fastapi.testclient import TestClient

from beehive.db.connection import connect, init_schema
from beehive.web.app import create_app
from beehive.web.deps import SESSION_COOKIE_NAME
from scripts.set_admin_password import set_admin_password


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "test.db")
    conn = connect(path)
    init_schema(conn)
    conn.close()
    set_admin_password(path, "correct-password")
    return path


@pytest.fixture
def client(db_path):
    return TestClient(create_app(db_path, session_secret="test-secret-at-least-32-characters-long"),
                       follow_redirects=False)


def test_login_form_renders(client):
    resp = client.get("/admin/login")
    assert resp.status_code == 200
    assert "Password" in resp.text
    assert "autofocus" not in resp.text


def test_login_form_redirects_to_admin_home_when_already_authenticated(client):
    # Clicking the public header's "⚙ 管理后台" link (added in Slice 2 Task 10) always points
    # at /admin/login -- an already-logged-in owner following that link must not be shown the
    # password form again just because they navigated back to it while their session is still
    # valid; that reads as "I got logged out" even though the 90-day session cookie is fine.
    login_resp = client.post("/admin/login", data={"password": "correct-password"})
    client.cookies.set(SESSION_COOKIE_NAME, login_resp.cookies[SESSION_COOKIE_NAME])

    resp = client.get("/admin/login")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/"


def test_login_form_still_renders_with_an_expired_or_invalid_session_cookie(client):
    client.cookies.set(SESSION_COOKIE_NAME, "not-a-real-session-value")
    resp = client.get("/admin/login")
    assert resp.status_code == 200
    assert "Password" in resp.text


def test_the_last_sign_in_attempt_is_shown_only_after_signing_in(client, db_path):
    """The sign-in form is public; it used to print the Owner's address, country and sign-in time
    to anyone who opened it."""
    conn = connect(db_path)
    conn.execute(
        "INSERT INTO admin_login_attempts (attempted_at, ip, country, success) "
        "VALUES ('2099-07-09T00:00:00+00:00', '1.2.3.4', 'NZ', 1)")
    conn.commit()
    conn.close()

    for page in (client.get("/admin/login"), client.post("/admin/login", data={"password": "no"})):
        assert "1.2.3.4" not in page.text
        assert "2099-07-09" not in page.text

    login = client.post("/admin/login", data={"password": "correct-password"})
    client.cookies.set(SESSION_COOKIE_NAME, login.cookies[SESSION_COOKIE_NAME])
    system = client.get("/admin/?tab=system")
    assert "Last login" in system.text
    assert "2099-07-09 12:00" in system.text
    assert "1.2.3.4" in system.text


def test_correct_password_sets_cookie_and_redirects(client, db_path):
    resp = client.post("/admin/login", data={"password": "correct-password"})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/"
    assert SESSION_COOKIE_NAME in resp.cookies

    conn = connect(db_path)
    row = conn.execute("SELECT success FROM admin_login_attempts").fetchone()
    assert row["success"] == 1


def test_wrong_password_shows_error_and_sets_no_cookie(client, db_path):
    resp = client.post("/admin/login", data={"password": "wrong-password"})
    assert resp.status_code == 401
    assert "Incorrect password" in resp.text
    assert SESSION_COOKIE_NAME not in resp.cookies

    conn = connect(db_path)
    row = conn.execute("SELECT success FROM admin_login_attempts").fetchone()
    assert row["success"] == 0


def test_lockout_after_max_failed_attempts(client):
    from beehive.auth.rate_limit import MAX_FAILED_ATTEMPTS
    for _ in range(MAX_FAILED_ATTEMPTS):
        client.post("/admin/login", data={"password": "wrong-password"})
    resp = client.post("/admin/login", data={"password": "correct-password"})
    assert resp.status_code == 429
    assert "Too many login attempts" in resp.text


def test_guesses_sent_at_the_same_time_cannot_pass_the_limit(client, db_path, monkeypatch):
    """Attempts were counted before the slow password check and recorded after it, so a burst of
    parallel guesses all saw a count below the limit. The guess now takes its place first."""
    from beehive.auth.rate_limit import MAX_FAILED_ATTEMPTS

    checked = []
    parallel = [client.post]

    def slow_check(stored, password):
        checked.append(password)
        if len(checked) < 20:  # Another guess arrives while this one is still being checked.
            parallel[0]("/admin/login", data={"password": "wrong"})
        return False

    monkeypatch.setattr("beehive.web.admin.auth.verify_password", slow_check)
    client.post("/admin/login", data={"password": "wrong"})

    assert len(checked) == MAX_FAILED_ATTEMPTS


def test_changing_the_password_signs_every_device_out(client, db_path):
    login = client.post("/admin/login", data={"password": "correct-password"})
    client.cookies.set(SESSION_COOKIE_NAME, login.cookies[SESSION_COOKIE_NAME])
    assert client.get("/admin/").status_code == 200

    set_admin_password(db_path, "a-new-password")

    assert client.get("/admin/").status_code == 303


def test_a_spoofed_forwarded_header_cannot_reset_the_lockout(client):
    """`CF-Connecting-IP` used to be trusted unconditionally, and the lockout keys on it, so an
    attacker who simply changed the header on every request was never rate-limited at all. It is
    now honoured only when the direct peer is in TRUSTED_PROXY_IPS, which is unset here."""
    from beehive.auth.rate_limit import MAX_FAILED_ATTEMPTS

    for attempt in range(MAX_FAILED_ATTEMPTS):
        client.post(
            "/admin/login",
            data={"password": "wrong-password"},
            headers={"CF-Connecting-IP": f"203.0.113.{attempt}"},
        )

    resp = client.post(
        "/admin/login",
        data={"password": "correct-password"},
        headers={"CF-Connecting-IP": "203.0.113.250"},
    )
    assert resp.status_code == 429


def test_country_is_not_recorded_from_an_untrusted_peer(client, db_path):
    client.post(
        "/admin/login",
        data={"password": "wrong-password"},
        headers={"CF-IPCountry": "XX"},
    )

    conn = connect(db_path)
    assert conn.execute("SELECT country FROM admin_login_attempts").fetchone()["country"] is None


def test_logout_deletes_session_and_redirects(client):
    login_resp = client.post("/admin/login", data={"password": "correct-password"})
    old_cookie_value = login_resp.cookies[SESSION_COOKIE_NAME]
    client.cookies.set(SESSION_COOKIE_NAME, old_cookie_value)
    conn = connect(client.app.state.db_path)
    csrf_token = conn.execute(
        "SELECT csrf_token FROM sessions"
    ).fetchone()["csrf_token"]
    conn.close()

    logout_resp = client.post("/admin/logout", data={"csrf_token": csrf_token})
    assert logout_resp.status_code == 303
    assert logout_resp.headers["location"] == "/admin/login"

    # Re-apply the OLD (now server-side-revoked) cookie value explicitly — proves logout
    # actually deleted the session row server-side, rather than relying on the test client's
    # cookie jar having merely forgotten it after the Set-Cookie deletion response. The
    # signature still verifies fine (SESSION_SECRET is unchanged); only the DB lookup should
    # now fail.
    client.cookies.set(SESSION_COOKIE_NAME, old_cookie_value)
    resp = client.post("/admin/logout", data={"csrf_token": csrf_token})
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin/login?next=")


def test_login_form_logo_links_to_dashboard(client):
    resp = client.get("/admin/login")
    assert 'class="adm-brand"' in resp.text
    assert 'href="/"' in resp.text


def test_login_page_renders_in_chinese_when_platform_language_is_zh_cn(client, db_path):
    from beehive.localization import save_language

    conn = connect(db_path)
    save_language(conn, "zh-CN")
    conn.commit()

    resp = client.get("/admin/login")
    assert resp.status_code == 200
    assert '<html lang="zh-CN">' in resp.text
    assert "密码" in resp.text

    wrong_resp = client.post("/admin/login", data={"password": "wrong-password"})
    assert "密码错误" in wrong_resp.text
