
import importlib.util
import json
import os
import sys
import uuid


def load_module():
    script = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), os.pardir,
        "merge-coordinator.py")
    spec = importlib.util.spec_from_file_location("merge_probe_coordinator",
                                                  script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    module = load_module()
    url = os.environ.get("POLYTOKEN_MERGE_QUEUE_PROBE_URL",
                         "redis://broker:6379")




    ns = "osprey-atproto:merge-queue:probe:" + uuid.uuid4().hex + ":"
    lease_ns = "osprey-atproto:merge-coordinator:probe:" + uuid.uuid4().hex
    owner = module.RedisLease(url, lease_ns, uuid.uuid4().hex, 30000)
    other = module.RedisLease(url, lease_ns, uuid.uuid4().hex, 30000)
    q = module.QueueClient(url, prefix=ns, lease_key=lease_ns)
    executed = []

    def script_executed(name):
        executed.append(name)
        print(f"SCRIPT-EXECUTED: {name}")

    try:

        if not owner.acquire():
            raise RuntimeError("unique probe key unexpectedly occupied")
        if other.acquire():
            raise RuntimeError("competing acquisition incorrectly succeeded")
        if other.renew() != 0 or other.release() != 0:
            raise RuntimeError("non-owner changed the probe lease")
        if owner.renew() != 1 or owner.release() != 1:
            raise RuntimeError("owner renewal/release failed")
        if not other.acquire():
            raise RuntimeError("handoff acquisition failed")
        if owner.release() != 0:
            raise RuntimeError("old owner deleted successor lease")
        if other.release() != 1:
            raise RuntimeError("successor release failed")
        print("PASS: real Redis acquire/exclusion/renew/owner-checked release/handoff")


        regular = ns + "regular"
        priority = ns + "priority"
        events = ns + "events"
        holder = ns + "holder"
        waiter = ns + "waiter"
        jump = ns + "jump"


        result = q.enqueue(holder, json.dumps({"token": holder}), "regular")
        assert result == {"status": 0, "position": 1}, result
        result = q.enqueue(holder, json.dumps({"token": holder}), "regular")
        assert result == {"status": 1, "position": 1}, result
        result = q.enqueue(waiter, json.dumps({"token": waiter}), "regular")
        assert result == {"status": 0, "position": 2}, result


        for probe_list in (regular, priority, events):
            q.conn.command("EXPIRE", probe_list, "3600")
        script_executed("enqueue")


        result = q.promote(waiter)
        assert result["status"] == 0, result
        meta = json.loads(q.conn.command(
            "GET", q.entry_prefix + waiter))
        assert meta["queue_class"] == "priority", meta
        result = q.promote(waiter)
        assert result["status"] == 1, result
        assert q.conn.command("LRANGE", priority, "0", "-1") == [waiter]
        script_executed("promote")


        assert q.peek() == {"status": "head", "queue_class": "priority",
                            "token": waiter}
        script_executed("peek")


        assert q.admit(holder, 30000)["status"] == -1

        owner.acquire()
        try:
            assert q.admit(waiter, 30000)["status"] == -3
        finally:
            owner.release()

        assert q.admit(waiter, 30000)["status"] == 1
        assert q.conn.command("GET", lease_ns) == waiter
        assert q.conn.command("EXISTS",
                              q.entry_prefix + waiter) == 0
        assert q.conn.command("EXISTS",
                              q.active_prefix + waiter) == 1
        assert q.conn.command("LRANGE", priority, "0", "-1") == []
        script_executed("admit")






        stale = ns + "stale"
        q.enqueue(stale, json.dumps({"token": stale}), "regular")
        q.conn.command("DEL", q.entry_prefix + holder)
        assert q.peek()["token"] == stale
        q.conn.command("DEL", q.entry_prefix + stale)
        assert q.peek()["status"] == "empty"
        pruned = [e for e in q.events(20) if e.get("event") ==
                  "stale-head-pruned"]
        assert {e["token"] for e in pruned} >= {holder, stale}, pruned
        assert q.list_class("regular") == []
        print("SCRIPT-EXECUTED: peek-prune (stale-head LPOP path)")


        assert q.renew(waiter) == (1, 2)
        q.enqueue(jump, json.dumps({"token": jump}), "regular")
        assert q.renew(jump) == (1, 1)
        q.cancel(jump)
        assert q.renew(jump) == (0, 0)
        script_executed("renew")


        status = q.request_yield(waiter, jump, "probe-1", "probe reason",
                                 "2026-11-01T00:00:00Z")
        assert status == "no-priority-presence", status


        q.enqueue(jump, json.dumps({"token": jump}), "regular")
        result = q.promote(jump)
        assert result["status"] == 0, result
        status = q.request_yield(waiter, jump, "probe-1", "probe reason",
                                 "2026-11-01T00:00:01Z")
        assert status == "requested", status
        status = q.request_yield(waiter, jump, "probe-2", "again",
                                 "2026-11-01T00:00:02Z")
        assert status == "coalesced", status
        status = q.request_yield("not-the-holder", jump, "probe-3", "x",
                                 "2026-11-01T00:00:03Z")
        assert status == "target-changed", status

        q.conn.command(
            "SET", q.active_prefix + waiter,
            json.dumps({"token": waiter, "holder_class": "release"}))
        status = q.request_yield(waiter, jump, "probe-4", "x",
                                 "2026-11-01T00:00:04Z")
        assert status == "refused-nonpreemptible", status
        q.conn.command(
            "SET", q.active_prefix + waiter,
            json.dumps({"token": waiter, "holder_class": "merge"}))
        script_executed("request-yield")


        status, request = q.check_yield(waiter)
        assert status == "valid" and request["request_id"] == "probe-1", status
        q.cancel(jump)
        status, request = q.check_yield(waiter)
        assert status == "preemptor-gone" and request is None, status
        assert q.pending_request(waiter) is None
        status, request = q.check_yield(waiter)
        assert status == "absent", status
        q.conn.command("SET", lease_ns, "successor", "PX", 30000)
        status, request = q.check_yield(waiter)
        assert status == "lease-lost", status
        q.conn.command("DEL", lease_ns)

        q.conn.command("SET", lease_ns, waiter, "PX", 30000)
        script_executed("check-yield")


        q.enqueue(jump, json.dumps({"token": jump}), "regular")
        q.promote(jump)
        assert q.request_yield(waiter, jump, "probe-5", "x",
                               "2026-11-01T00:00:05Z") == "requested"
        assert q.resolve_request(waiter, "yielding", terminal=False) == 1
        assert q.pending_request(waiter)["status"] == "yielding"
        assert q.resolve_request(waiter, "yielded", terminal=True) == 1
        assert q.resolve_request(waiter, "yielded", terminal=True) == 0
        script_executed("resolve-request")


        nonce = uuid.uuid4().hex + uuid.uuid4().hex
        lineage = {"token": waiter, "branch": "probe-branch", "scope": "main"}
        assert q.mint_redemption(nonce, json.dumps(lineage)) is True
        assert q.mint_redemption(nonce, json.dumps(lineage)) is False



        q.cancel(holder)
        q.enqueue(jump, json.dumps({"token": jump}), "regular")
        result = q.redeem(nonce, holder, json.dumps({"token": holder}),
                          lineage)
        assert result["status"] == "queued" and result["restored"] == 1, result
        assert q.list_class("regular")[0] == holder
        meta = json.loads(q.conn.command(
            "GET", q.entry_prefix + holder))
        assert meta["redeemed_from"] == waiter, meta

        result = q.redeem(nonce, jump + "2", json.dumps({"token": "x2"}),
                          lineage)
        assert result["restored"] == 0, result

        other_nonce = uuid.uuid4().hex + uuid.uuid4().hex
        assert q.mint_redemption(
            other_nonce,
            json.dumps({**lineage, "branch": "other"})) is True
        assert q.redeem(other_nonce, "x3", json.dumps({"token": "x3"}),
                        lineage)["status"] == "lineage"

        again = q.redeem(nonce, holder, json.dumps({"token": holder}),
                         lineage)
        assert again["status"] == "already", again
        script_executed("mint-redeem")
        script_executed("redeem")


        assert q.cancel(holder)["removed"] == 1
        assert q.cancel(holder) == {"removed": 0, "presence": 0}
        script_executed("cancel")


        blob = json.dumps(q.events(100))
        assert nonce not in blob and other_nonce not in blob
        print("PASS: merge-queue scripts behave identically on real Redis")
        print(f"executed scripts: {', '.join(executed)}")
        print(f"probe namespace {ns} expires via entry TTLs; redemption keys "
              "use 24h TTL; production keys untouched")
    finally:
        for key in (
            q.entry_prefix + holder,
            q.entry_prefix + waiter,
            q.entry_prefix + jump,
            q.active_prefix + waiter,
            lease_ns,
        ):
            try:
                q.conn.command("DEL", key)
            except module.RedisError:


                print(f"WARNING: probe cleanup uncertain for {key}",
                      file=sys.stderr)
        try:
            q.conn.command("DEL", regular)
            q.conn.command("DEL", priority)
            q.conn.command("DEL", events)
        except module.RedisError:
            print(f"WARNING: probe list cleanup uncertain for {ns}",
                  file=sys.stderr)
        for lease in (owner, other):
            try:
                lease.release()
            except module.RedisError:
                print("WARNING: probe cleanup uncertain; 30-second TTL "
                      "applies", file=sys.stderr)


if __name__ == "__main__":
    main()
