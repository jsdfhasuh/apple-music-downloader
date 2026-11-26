import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from webapp.app import createApp


ALBUM_URL = "https://music.apple.com/cn/album/cn-release/100"
API_PATH = "/api/discovery/albums/100"
AUTH = {"Authorization": "Bearer development-access"}


class AlbumDiscoveryControlTest(unittest.TestCase):
  def setUp(self) -> None:
    directory = tempfile.TemporaryDirectory()
    self.addCleanup(directory.cleanup)
    root = Path(directory.name)
    self.database = str(root / "discovery.db")
    self.config = root / "test-config.yaml"
    self.config.write_text('web-access-key: "development-access"\n', encoding="utf-8")
    self.calls = []
    self.app = self.createApp()

  def createApp(self):
    def runner(task, url: str, codec: str) -> None:
      self.calls.append((task.id, url))
      task.setResult([{"path": "/unused/fake.flac"}])
      task.setStatus("completed")

    with patch.dict(os.environ, {"WEBAPP_CONFIG_PATH": str(self.config)}):
      app = createApp(runnerFactory=lambda: runner, dbPath=self.database, recoverPending=False)
    app.config["TESTING"] = True
    return app

  def submit(self, orderId="discovery-original", url=ALBUM_URL, app=None):
    with (app or self.app).test_client() as client:
      return client.post(API_PATH, headers=AUTH, json={"url": url, "orderId": orderId})

  def inspect(self, orderId=None, app=None):
    with (app or self.app).test_client() as client:
      query = {"orderId": orderId} if orderId else {}
      return client.get(API_PATH, headers=AUTH, query_string=query).get_json()

  def closeOrder(self, orderId="discovery-original", headers=AUTH):
    with self.app.test_client() as client:
      return client.post(API_PATH + "/close-if-unaccepted", headers=headers,
                         json={"url": ALBUM_URL, "orderId": orderId})

  def test_closed_unaccepted_order_cannot_launch_after_restart(self) -> None:
    self.assertEqual(self.closeOrder(headers={}).status_code, 401)
    self.assertEqual(self.inspect("discovery-original")["status"], "absent")
    result = self.closeOrder().get_json()
    self.assertEqual((result["status"], result["decision"]), ("rejected", "closed_without_acceptance"))
    restarted = self.createApp()
    self.assertEqual(self.inspect("discovery-original", restarted), result)
    self.assertEqual(self.submit(app=restarted).get_json(), result)
    self.assertEqual(self.calls, [])
    charged = self.submit(orderId="new-order").get_json()
    self.assertEqual(self.closeOrder("new-order").get_json(), charged)
    self.assertEqual(len(self.calls), 1)

  def test_racing_close_and_submit_returns_one_durable_outcome(self) -> None:
    start = Barrier(2, timeout=5)
    def run(operation):
      start.wait()
      return operation().get_json()
    with ThreadPoolExecutor(max_workers=2) as pool:
      submitted, closed = list(pool.map(run, (self.submit, self.closeOrder)))
    self.assertEqual(submitted, closed)
    self.assertIn(closed["status"], {"submitted", "rejected"})
    self.assertEqual(self.inspect("discovery-original"), closed)
    self.assertEqual(len(self.calls), int(closed["status"] == "submitted"))

  def test_exact_storefront_and_machine_authentication(self) -> None:
    with self.app.test_client() as client:
      self.assertEqual(client.get(API_PATH).status_code, 401)
      self.assertEqual(client.post(API_PATH, json={"url": ALBUM_URL}).status_code, 401)
    for invalid in (
      ALBUM_URL.replace("/cn/", "/hk/"), ALBUM_URL + "?i=101",
      ALBUM_URL.replace("music.apple.com", "music.apple.com.other.test"),
      ALBUM_URL.replace("/100", "/101"),
    ):
      with self.subTest(url=invalid):
        self.assertEqual(self.submit(url=invalid).status_code, 400)
    self.assertEqual(self.inspect()["status"], "absent")
    self.assertEqual(self.calls, [])

  def test_same_order_survives_lost_response_and_process_restart(self) -> None:
    response = self.submit()
    original = response.get_json()
    self.assertEqual(original["status"], "submitted")
    self.assertEqual(self.calls, [(original["taskId"], ALBUM_URL)])

    restarted = self.createApp()
    self.assertEqual(self.inspect("discovery-original", restarted), original)
    self.assertEqual(self.submit(app=restarted).get_json(), original)
    self.assertEqual(len(self.calls), 1)

    retry = "replacement-task"
    history = restarted.config["HISTORY_STORE"]
    history.saveQueued(ALBUM_URL, retry, "alac", "discovery", "100")
    history.saveCompleted(ALBUM_URL, retry, "alac", [{"path": "/unused/fake.flac"}], "100")
    moved = self.inspect("discovery-original", restarted)
    self.assertEqual((moved["status"], moved["taskId"]), ("submitted", retry))

  def test_launch_can_recover_after_crash_at_durable_queue_commit(self) -> None:
    control = self.app.config["ALBUM_DISCOVERY_CONTROL"]
    with patch.object(control, "_launchTask", side_effect=RuntimeError("simulated process loss")):
      with self.assertRaisesRegex(RuntimeError, "process loss"):
        self.submit()
    accepted = self.inspect("discovery-original")
    self.assertEqual(accepted["status"], "submitted")
    self.assertEqual(accepted["taskStatus"], "queued")
    self.assertEqual(self.calls, [])

    restarted = self.createApp()
    completed = self.submit(app=restarted).get_json()
    self.assertEqual(completed["taskId"], accepted["taskId"])
    self.assertEqual(completed["taskStatus"], "completed")
    self.assertEqual(self.calls, [(accepted["taskId"], ALBUM_URL)])

  def test_concurrent_orders_for_release_share_one_task(self) -> None:
    start = Barrier(2, timeout=5)

    def submit(order: str) -> dict:
      start.wait()
      return self.submit(orderId=order).get_json()

    with ThreadPoolExecutor(max_workers=2) as pool:
      results = list(pool.map(submit, ("order-a", "order-b")))
    self.assertCountEqual([result["status"] for result in results], ("submitted", "associated"))
    self.assertEqual(results[0]["taskId"], results[1]["taskId"])
    self.assertEqual(len(self.calls), 1)

  def test_archived_cn_batches_associate_without_new_task(self) -> None:
    hk = ALBUM_URL.replace("/cn/", "/hk/")
    old_slug = ALBUM_URL.replace("cn-release", "original")
    history = self.app.config["HISTORY_STORE"]
    for url, task in ((hk, "foreign-task"), (ALBUM_URL + "?i=101", "song-task")):
      history.saveQueued(url, task, "alac", "subscription", "100")
      history.saveCompleted(url, task, "alac", [{"path": "/unused/fake.flac"}], "100")
    self.assertEqual(self.inspect()["status"], "absent")

    with closing(sqlite3.connect(self.database)) as conn, conn:
      conn.execute("CREATE TABLE delivery_batches (id, url, created_at)")
      for url, task in ((hk, "foreign-batch"), (old_slug, "cn-batch")):
        conn.execute("INSERT INTO delivery_batches VALUES (?, ?, CURRENT_TIMESTAMP)", (task, url))
    association = self.submit().get_json()
    self.assertEqual(association["status"], "associated")
    self.assertEqual(association["taskId"], "cn-batch")
    self.assertEqual(association["taskStatus"], "completed")
    self.assertEqual(association["batchIds"], ["cn-batch"])
    self.assertEqual(self.calls, [])

  def test_active_cn_subscription_is_reused(self) -> None:
    history = self.app.config["HISTORY_STORE"]
    history.saveQueued(ALBUM_URL, "subscription-task", "alac", "subscription", "100")
    reply = self.submit().get_json()
    self.assertEqual((reply["status"], reply["taskId"]), ("associated", "subscription-task"))
    self.assertEqual(self.calls, [])
