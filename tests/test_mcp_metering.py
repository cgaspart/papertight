from classeur import usage
from classeur.mcp_server import RateLimiter

def mcp_rows(admin):
    return admin.execute("select count(*) as n from questions where source = 'mcp'").fetchone()["n"]

def test_calls_inside_one_window_charge_one_question(conn, admin):
    assert [usage.open_mcp_window(conn, 1) for _ in range(3)] == [None, None, None] and mcp_rows(admin) == 1

def test_a_call_after_the_window_opens_a_second_one(conn, admin):
    usage.open_mcp_window(conn, 1)
    admin.execute("update questions set window_ends_at = now() - interval '1 second'")
    usage.open_mcp_window(conn, 1)
    assert mcp_rows(admin) == 2

def test_free_windows_share_the_30_questions_and_paid_ones_do_not(conn, admin, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    for _ in range(29):
        conn.execute("insert into questions default values")
    usage.open_mcp_window(conn, 1)
    assert usage.of_team(conn, 1)["questions"]["used"] == 30
    admin.execute("update teams set plan_override = 'essential' where id = 1")
    assert usage.of_team(conn, 1)["questions"]["used"] == 29

def test_a_free_team_at_its_cap_keeps_an_open_window_and_is_refused_after(conn, admin, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    for _ in range(29):
        conn.execute("insert into questions default values")
    assert usage.open_mcp_window(conn, 1) is None          # the 30th question opens the window
    assert usage.open_mcp_window(conn, 1) is None          # still inside it
    admin.execute("update questions set window_ends_at = now() - interval '1 second' where source = 'mcp'")
    assert usage.open_mcp_window(conn, 1) == usage.of_team(conn, 1)["resets_at"]

def test_billing_off_never_refuses(conn, admin):
    for _ in range(100):
        conn.execute("insert into questions default values")
    assert usage.open_mcp_window(conn, 1) is None

def test_the_rate_limiter_counts_per_minute_and_per_tool():
    limits = RateLimiter()
    assert not any(limits.hit(1, "search_passages", "free", now=0) for _ in range(4))
    assert limits.hit(1, "search_passages", "free", now=1)
    assert not any(limits.hit(1, "get_document", "free", now=2) for _ in range(7))
    assert limits.hit(1, "get_document", "free", now=3)      # 12 calls used
    assert not limits.hit(1, "get_document", "free", now=62) and not limits.hit(2, "get_document", "free", now=3)
