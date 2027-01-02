"""原会话绑定变更和 POST 的顺序，使用隔离登记表、真实账本和内存中的 OpenCode。"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from unittest.mock import patch

from synapse import bound_session as bound


class InMemoryOpenCode:
    """模拟已绑定的会话，仅在传入的隔离目录里登记。"""

    def init_session(self, home: Path, session: str):
        self.home = home
        self.session = session
        self.agent = "opencode"
        self.posts = []
        self.identity_reads = 0

    def bind(self, session=None):
        return bound.bind_session(
            agent=self.agent, session=session or self.session, server_url="http://127.0.0.1:41999",
            project_id="project", directory=str(self.home), verify_live=False,
        )

    def revoke(self):
        return bound.unbind_session(self.agent, self.session)

    def api(self, route, body=None):
        if body is not None:
            self.posts.append({"id": body["id"], "type": "user", "text": body["text"]})
            return dict(self.posts[-1], sessionID=self.session, payload={"text": body["text"]})
        if route == "session/" + self.session:
            self.identity_reads += 1
            return {"id": self.session, "projectID": "project", "location": {"directory": str(self.home)}}
        if route.endswith("/inbox"):
            return []
        if route.endswith("/message"):
            return list(self.posts)
        return next((record for record in self.posts if route.endswith("/" + record["id"])), {})


class BoundLifecycleTest(InMemoryOpenCode, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, SYNAPSE_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.init_session(self.home, "ses_original")
        self.task = {"callerAgent": self.agent, "callerSession": self.session, "task": "request-a"}
        self.binding = self.bind()

    def send(self, api=None, **options):
        return bound.deliver_to_bound_session(dict(self.task, **options), "probe", api_override=api or self.api)

    def recheck(self):
        return bound.recheck_bound_delivery(
            agent=self.agent, session=self.session, request_id=self.task["task"], message="probe",
            api_override=self.api,
        )

    def _change_during_get(self, change, read):
        reached, resume = threading.Event(), threading.Event()

        def paused(route, body=None):
            result = self.api(route, body)
            if route == "session/" + self.session and self.identity_reads == read:
                reached.set()
                if not resume.wait(5):
                    raise TimeoutError
            return result

        with ThreadPoolExecutor(2) as pool:
            sending = pool.submit(self.send, paused)
            try:
                self.assertTrue(reached.wait(3))
                pool.submit(change).result(timeout=3)
            finally:
                resume.set()
            result = sending.result(timeout=3)
        self.assertEqual(self.posts, [])
        self.assertEqual(result["bindingId"], self.binding["bindingId"])
        self.assertEqual(result["deliveryState"], "binding_revoked")
        self.assertFalse(result["receiptVerified"])
        self.assertFalse(result["autoResendAllowed"])

    def test_unbind_after_first_identity_read(self):
        self._change_during_get(self.revoke, 1)

    def test_unbind_after_final_identity_read(self):
        self._change_during_get(self.revoke, 2)

    def test_same_endpoint_rebind_invalidates_old_request(self):
        self._change_during_get(self.bind, 2)
        current = bound.get_binding(self.agent, self.session)
        self.assertNotEqual(current["bindingId"], self.binding["bindingId"])
        self.assertFalse(self.send()["receiptVerified"])
        self.assertEqual(self.posts, [])
        fresh = self.send(task="request-b")
        self.assertEqual(fresh["bindingId"], current["bindingId"])
        self.assertTrue(fresh["receiptVerified"])
        self.assertEqual(len(self.posts), 1)

    def test_unbind_and_rebind_during_preflight(self):
        def replace():
            self.revoke()
            self.bind()

        self._change_during_get(replace, 1)

    def test_unbind_waits_only_for_post_on_same_session(self):
        other = self.bind("ses_other")
        writing, changing, resume = threading.Event(), threading.Event(), threading.Event()
        order = []

        def paused(route, body=None):
            if body is None:
                return self.api(route)
            writing.set()
            if not resume.wait(5):
                raise TimeoutError
            result = self.api(route, body)
            order.append("posted")
            return result

        def revoke():
            changing.set()
            self.revoke()
            order.append("revoked")

        with ThreadPoolExecutor(3) as pool:
            sending = pool.submit(self.send, paused)
            try:
                self.assertTrue(writing.wait(3))
                revoking = pool.submit(revoke)
                self.assertTrue(changing.wait(3))
                sibling = pool.submit(bound.unbind_session, self.agent, other["session"])
                self.assertIsNotNone(sibling.result(timeout=3)["revokedAt"])
                with self.assertRaises(TimeoutError):
                    revoking.result(timeout=0.1)
            finally:
                resume.set()
            revoking.result(timeout=3)
            self.assertTrue(sending.result(timeout=3)["receiptVerified"])
        self.assertEqual(order, ["posted", "revoked"])
        self.assertEqual(self.send(task="request-b")["deliveryState"], "binding_revoked")
        self.assertEqual(len(self.posts), 1)

    def test_lost_reply_then_read_only_recheck_after_revoke(self):
        def lost(route, body=None):
            result = self.api(route, body)
            if body is not None:
                raise TimeoutError
            return result

        ledger = bound._ledger_path()
        self.assertEqual(self.recheck()["deliveryState"], "unknown")
        self.assertFalse(ledger.exists())
        self.assertEqual(self.send(lost)["deliveryState"], "unknown")
        self.revoke()
        before = ledger.read_bytes()
        result = self.recheck()
        self.assertTrue(result["revoked"])
        self.assertTrue(result["receiptVerified"])
        self.assertEqual(ledger.read_bytes(), before)
        self.assertEqual(len(self.posts), 1)

    def test_unregistered_tab_stays_rejected(self):
        result = self.send(callerTab="other")
        self.assertEqual(result["receiptDetail"], "bound_locator_mismatch")
        self.assertEqual(self.identity_reads, 0)
        self.assertEqual(self.posts, [])
