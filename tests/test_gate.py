"""查询并发闸门的端到端测试：共用上限、排队、快照隔离、补报不受阻塞。

用可阻塞的求解器桩把“正在求解”的窗口拉长，从而稳定观察到排队状态，
而不是依赖真实求解耗时去碰运气。
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import solver

CSV_12 = """from_major,to_major,count
计算机,计算机,52
计算机,数学,8
数学,数学,45
数学,计算机,5
物理,物理,40
物理,数学,10
"""

CSV_23 = """from_major,to_major,count
计算机,计算机,50
计算机,物理,7
数学,数学,55
数学,计算机,8
物理,物理,38
物理,数学,2
"""


@pytest.fixture()
def make_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    from app.main import app

    def _make(limit: int = 2, **kwargs):
        monkeypatch.setenv("QUERY_CONCURRENCY", str(limit))
        return TestClient(app, **kwargs)

    return _make


def upload_flows(client):
    return client.post(
        "/api/cohorts/2023/flows",
        files={"file_1_2": ("f12.csv", CSV_12.encode(), "text/csv"),
               "file_2_3": ("f23.csv", CSV_23.encode(), "text/csv")})


def post_supps(client, items):
    return client.post("/api/cohorts/2023/supplements", json={"items": items})


def bounds(client, frm="数学", to="数学"):
    return client.get("/api/cohorts/2023/bounds",
                      params={"from_major": frm, "to_major": to})


def gate_stats(client):
    return client.get("/api/health").json()["query_gate"]


def wait_until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_bounds_and_table_share_limit_and_queue(make_client, monkeypatch):
    """limit=1：一个上下界查询阻塞求解，另两个查询（上下界 + 见证表）
    共用同一个名额并排队；此时合法补报仍能入库；轮到排队查询时才读到
    新数据，而先取得数据的查询用原快照完成整份答复。"""
    with make_client(limit=1) as client:
        assert upload_flows(client).status_code == 201
        assert post_supps(client, [
            {"from_major": "计算机", "to_major": "计算机", "count": 50}
        ]).status_code == 201

        started = threading.Event()
        release = threading.Event()
        real_bounds = solver.bounds_for_pair
        calls = []

        def blocked_bounds(*args, **kwargs):
            calls.append(args[-1])
            started.set()
            assert release.wait(timeout=15)
            return real_bounds(*args, **kwargs)

        monkeypatch.setattr(solver, "bounds_for_pair", blocked_bounds)

        with ThreadPoolExecutor(max_workers=3) as ex:
            first = ex.submit(bounds, client)
            assert started.wait(timeout=10), "求解未开始"

            # 另外两种查询都应共用同一个名额并排队
            second = ex.submit(bounds, client)
            third = ex.submit(
                lambda: client.get("/api/cohorts/2023/table"))
            assert wait_until(lambda: gate_stats(client)["waiting"] >= 2), \
                "排队查询数不足"

            # 满额且仍有查询排队时，合法补报必须能入库
            w = post_supps(client, [
                {"from_major": "数学", "to_major": "数学", "count": 40}])
            assert w.status_code == 201, w.text

            release.set()
            r1, r2, r3 = first.result(), second.result(), third.result()

        stats = gate_stats(client)
        assert stats["limit"] == 1
        assert stats["max_active"] == 1
        assert stats["served"] == 3
        assert stats["active"] == 0 and stats["waiting"] == 0
        assert len(calls) == 2  # 两个上下界查询都真的等到了名额

        # 先取得数据的查询用原快照：当时还没有 数学->数学 的核定数
        assert r1.status_code == 200, r1.text
        assert r1.json()["verified_value"] is None
        # 轮到排队查询时才读取生效数据：都已看到刚入库的补报
        assert r2.status_code == 200, r2.text
        assert r2.json()["verified_value"] == 40
        assert r3.status_code == 200, r3.text
        assert r3.json()["table"]["margins"]["s1_s3"]["数学 -> 数学"] == 40


def test_solver_failure_releases_slot(make_client, monkeypatch):
    """求解抛异常（500）也要腾出名额，后续查询可正常获得名额。"""
    with make_client(limit=1, raise_server_exceptions=False) as client:
        upload_flows(client)
        real = solver.bounds_for_pair
        state = {"fail": True}

        def maybe_fail(*args, **kwargs):
            if state["fail"]:
                state["fail"] = False
                raise RuntimeError("模拟求解器崩溃")
            return real(*args, **kwargs)

        monkeypatch.setattr(solver, "bounds_for_pair", maybe_fail)

        r = bounds(client)
        assert r.status_code == 500
        stats = gate_stats(client)
        assert stats["active"] == 0 and stats["waiting"] == 0
        assert stats["served"] == 0

        r2 = bounds(client)
        assert r2.status_code == 200, r2.text
        stats = gate_stats(client)
        assert stats["served"] == 1
        assert stats["active"] == 0


def test_infeasible_releases_slot(make_client, monkeypatch):
    """业务性求解失败（Infeasible -> 409）同样释放名额。"""
    with make_client(limit=1) as client:
        upload_flows(client)
        real = solver.bounds_for_pair
        state = {"fail": True}

        def maybe_fail(*args, **kwargs):
            if state["fail"]:
                state["fail"] = False
                raise solver.Infeasible("模拟不可行")
            return real(*args, **kwargs)

        monkeypatch.setattr(solver, "bounds_for_pair", maybe_fail)
        assert bounds(client).status_code == 409
        assert gate_stats(client)["active"] == 0
        assert bounds(client).status_code == 200


def test_never_exceeds_limit_under_burst(make_client):
    """limit=2 时一批混合查询的并发峰值不超过 2，且全部成功。"""
    with make_client(limit=2) as client:
        upload_flows(client)
        pairs = [("计算机", "计算机"), ("数学", "数学"), ("物理", "数学")]

        def one(n):
            if n % 3 == 0:
                r = client.get("/api/cohorts/2023/table")
            else:
                p = pairs[n % len(pairs)]
                r = bounds(client, *p)
            assert r.status_code == 200, r.text

        with ThreadPoolExecutor(max_workers=10) as ex:
            list(ex.map(one, range(10)))

        stats = gate_stats(client)
        assert stats["limit"] == 2
        assert stats["max_active"] <= 2
        assert stats["served"] == 10
        assert stats["active"] == 0 and stats["waiting"] == 0


@pytest.mark.parametrize("bad", ["abc", "0", "-1"])
def test_invalid_concurrency_config_fails_fast(make_client, bad):
    with pytest.raises(RuntimeError):
        with make_client(limit=bad):
            pass


# ---------- 闸门单元测试：取消与名额归还 ----------

def test_cancelled_request_keeps_slot_until_solver_finishes():
    """请求被取消时不能立刻放行新查询；要等真实求解线程结束再归还名额。"""
    import asyncio

    from app.limits import QueryGate

    async def main():
        gate = QueryGate(1)
        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            assert release.wait(timeout=10)
            return "ok"

        t = asyncio.create_task(gate.run(slow))
        while not started.is_set():
            await asyncio.sleep(0.005)
        assert gate.stats()["active"] == 1

        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        # 求解线程还在跑：名额不能已经归还
        assert gate.stats()["active"] == 1

        release.set()
        for _ in range(200):
            if gate.stats()["active"] == 0:
                break
            await asyncio.sleep(0.01)
        assert gate.stats()["active"] == 0

        # 名额已归还，可再次执行
        assert await gate.run(lambda: "next") == "next"
        gate.shutdown()

    asyncio.run(main())


def test_gate_waiter_drains_after_cancel():
    """排队中被取消的查询会从 waiting 计数中移除，不阻塞后续查询。"""
    import asyncio

    from app.limits import QueryGate

    async def main():
        gate = QueryGate(1)
        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            assert release.wait(timeout=10)
            return 1

        first = asyncio.create_task(gate.run(slow))
        while not started.is_set():
            await asyncio.sleep(0.005)
        waiter = asyncio.create_task(gate.run(lambda: 2))
        for _ in range(200):
            if gate.stats()["waiting"] == 1:
                break
            await asyncio.sleep(0.005)
        assert gate.stats()["waiting"] == 1

        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert gate.stats()["waiting"] == 0

        release.set()
        assert await first == 1
        assert await gate.run(lambda: 3) == 3
        gate.shutdown()

    asyncio.run(main())
