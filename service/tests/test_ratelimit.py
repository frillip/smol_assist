"""The rate limiter by itself, with a clock of its own: what an address is
allowed, and what a flood of addresses can cost."""

import random
import time

import pytest

from smol_assist.app import RATE_BURST, RATE_PER_HOUR, RateLimiter, create_app

FULL = RATE_BURST / RATE_PER_HOUR * 3600  # s for an empty bucket to be full again


@pytest.fixture
def limiter():
    return RateLimiter()


def address(network, index):
    return f"10.{network}.{index // 256}.{index % 256}"


def test_burst_then_refill(limiter):
    assert [limiter.take("192.0.2.1", 0.0) for _ in range(4)] == [0.0] * 4
    assert limiter.take("192.0.2.1", 0.0) == pytest.approx(300.0)
    assert limiter.take("192.0.2.1", 299.0) == pytest.approx(1.0)
    assert limiter.take("192.0.2.1", 300.1) == 0.0
    assert limiter.take("192.0.2.1", 300.1) > 0.0


def test_an_address_and_its_neighbours(limiter):
    for _ in range(4):
        limiter.take("2001:db8::1", 0.0)
    assert limiter.take("2001:db8::ffff", 0.0) > 0.0  # the same /64
    assert limiter.take("2001:db8:0:1::1", 0.0) == 0.0


def test_forgetting_keeps_up(limiter):
    # Even when every request is from a new address.
    for index in range(1000):
        limiter.take(address(0, index), 0.0)
    assert len(limiter.buckets) == 1000
    for index in range(500):
        limiter.take(address(1, index), FULL + 1)
    assert list(limiter.buckets) == [address(1, index) for index in range(500)]


def test_not_forgotten_too_soon(limiter):
    for _ in range(4):
        limiter.take("192.0.2.1", 0.0)
    for index in range(100):
        limiter.take(address(0, index), 200.0)
    assert limiter.take("192.0.2.1", 200.0) > 0.0


def test_a_flood_of_addresses():
    limiter = RateLimiter(max_addresses=50)
    for index in range(5000):
        assert limiter.take(address(0, index), 0.0) == 0.0
        assert len(limiter.buckets) <= 50
    # An address that keeps asking stays, and stays refused.
    for _ in range(4):
        limiter.take("192.0.2.1", 0.0)
    for index in range(500):
        limiter.take(address(1, index), 0.0)
        if index % 40 == 0:
            assert limiter.take("192.0.2.1", 0.0) > 0.0


def test_forgetting_changes_no_answer(limiter):
    # Against one that never forgets, below the limit on addresses.
    class Keeps(RateLimiter):
        def _forget(self, now):
            pass

    chosen, keeps, now = random.Random(20261230), Keeps(), 0.0
    for _ in range(20000):
        now += chosen.expovariate(1 / 20)
        who = address(0, chosen.randrange(120))
        assert limiter.take(who, now) == pytest.approx(keeps.take(who, now))
    assert len(limiter.buckets) < len(keeps.buckets)


def test_the_hosts_clock_set_back(tmp_path, monkeypatch):
    client = create_app(str(tmp_path)).test_client()
    query = "/smol/assist/api/v1/assist?content=fields"
    assert client.get(query).status_code == 503  # no store, but not refused
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real - 3600)
    assert client.get(query).status_code == 503
