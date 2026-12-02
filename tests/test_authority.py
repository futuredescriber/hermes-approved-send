import threading

from approved_send.authority import GrantAuthority


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_grant_is_random_256_bit_hex_and_consumes_once():
    auth = GrantAuthority(ttl_s=30)
    g = auth.mint("d1", "digest")
    assert len(g) == 64 and int(g, 16) >= 0
    assert auth.mint("d1", "digest") != g
    assert auth.consume(g, "d1", "digest") is True
    assert auth.consume(g, "d1", "digest") is False  # replay


def test_forged_and_mismatched_grants_are_refused_and_burned():
    auth = GrantAuthority(ttl_s=30)
    g = auth.mint("d1", "digest")
    assert auth.consume("0" * 64, "d1", "digest") is False  # forged
    assert auth.consume(g, "d2", "digest") is False  # wrong draft burns the grant
    assert auth.consume(g, "d1", "digest") is False
    g2 = auth.mint("d1", "digest")
    assert auth.consume(g2, "d1", "other") is False
    for junk in ("not hex", None, 12, "A" * 64):
        assert auth.consume(junk, "d1", "digest") is False


def test_grant_expires_after_ttl():
    clock = Clock()
    auth = GrantAuthority(ttl_s=30, clock=clock)
    g = auth.mint("d1", "x")
    clock.t += 29.9
    g_live = auth.mint("d1", "x")
    clock.t += 0.1
    assert auth.consume(g, "d1", "x") is False
    assert auth.consume(g_live, "d1", "x") is True


def test_revoke_reports_whether_grant_was_still_unconsumed():
    auth = GrantAuthority(ttl_s=30)
    g = auth.mint("d1", "x")
    assert auth.revoke(g) is True
    assert auth.consume(g, "d1", "x") is False
    g = auth.mint("d1", "x")
    assert auth.consume(g, "d1", "x")
    assert auth.revoke(g) is False


def test_clear_revokes_everything():
    auth = GrantAuthority(ttl_s=30)
    grants = [auth.mint(f"d{i}", "x") for i in range(3)]
    auth.clear()
    assert not any(auth.consume(g, f"d{i}", "x") for i, g in enumerate(grants))


def test_concurrent_consumers_only_one_wins():
    auth = GrantAuthority(ttl_s=30)
    g = auth.mint("d1", "dig")
    results = []
    barrier = threading.Barrier(8)

    def go():
        barrier.wait()
        results.append(auth.consume(g, "d1", "dig"))
    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False] * 7 + [True]
