"""Idempotent, storefront-scoped control for Supysonic album discovery."""

import hmac
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from typing import Callable
from urllib.parse import unquote, urlsplit

from flask import Flask, jsonify, request


ALBUM_ID = re.compile(r"[1-9][0-9]{0,63}")
TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
ACTIVE = {"queued", "running", "pending"}
SOURCE = "discovery"


def cnAlbumId(url: object) -> str | None:
  if not isinstance(url, str) or url != url.strip() or any(ord(c) < 32 for c in url):
    return None
  try:
    parsed = urlsplit(url)
  except ValueError:
    return None
  if parsed.scheme != "https" or parsed.netloc.lower() != "music.apple.com":
    return None
  if "?" in url or "#" in url:
    return None
  parts = parsed.path.strip("/").split("/")
  if len(parts) not in (3, 4) or parts[:2] != ["cn", "album"]:
    return None
  if len(parts) == 4:
    slug = unquote(parts[2])
    if slug in ("", ".", "..") or "/" in slug or "\\" in slug:
      return None
  return parts[-1] if ALBUM_ID.fullmatch(parts[-1]) else None


def taskStatus(status: str) -> str:
  return "queued" if status == "pending" else status


class AlbumDiscoveryControl:
  def __init__(
    self,
    dbPath: str,
    listTasks: Callable[[], list],
    launchTask: Callable[[str, str], dict],
  ) -> None:
    self.lock = threading.RLock()
    self._dbPath = dbPath
    self._listTasks = listTasks
    self._launchTask = launchTask
    with closing(self._connect()) as db, db:
      db.execute("""
        CREATE TABLE IF NOT EXISTS discovery_album_requests (
          order_id TEXT PRIMARY KEY,
          album_id TEXT NOT NULL,
          url TEXT NOT NULL,
          task_id TEXT NOT NULL,
          disposition TEXT NOT NULL CHECK (disposition IN ('submitted','associated'))
        )
      """)
      db.execute("""
        CREATE INDEX IF NOT EXISTS idx_discovery_album_requests_album
        ON discovery_album_requests(album_id)
      """)
      db.execute("""
        CREATE TABLE IF NOT EXISTS discovery_unaccepted_orders (
          order_id TEXT PRIMARY KEY, album_id TEXT NOT NULL
        )
      """)

  def _connect(self) -> sqlite3.Connection:
    db = sqlite3.connect(self._dbPath, timeout=10)
    db.row_factory = sqlite3.Row
    return db

  def active(self, url: str):
    albumId = cnAlbumId(url)
    if albumId is None:
      return None
    return next((
      task for task in self._listTasks()
      if task.source == SOURCE and task.status in ACTIVE and cnAlbumId(task.url) == albumId
    ), None)

  def _evidence(self, db: sqlite3.Connection, albumId: str) -> tuple[list, list, list]:
    tasks = [task for task in self._listTasks() if cnAlbumId(task.url) == albumId]
    history = [
      row for row in db.execute("""
        SELECT url, task_id, status FROM downloads
        WHERE album_id = ? ORDER BY updated_at DESC, rowid DESC
      """, (albumId,))
      if cnAlbumId(row["url"]) == albumId
    ]
    if db.execute(
      "SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_batches'"
    ).fetchone():
      batches = [
        row["id"] for row in db.execute("""
          SELECT id, url FROM delivery_batches
          WHERE url LIKE ? OR url LIKE ? ORDER BY created_at, id
        """, ("%/" + albumId, "%/" + albumId + "/"))
        if cnAlbumId(row["url"]) == albumId
      ]
    else:
      batches = []
    return tasks, history, batches

  def _state(
    self,
    db: sqlite3.Connection,
    albumId: str,
    orderId: str | None,
    knownTaskId: str | None = None,
  ) -> tuple[dict, sqlite3.Row | None]:
    tasks, history, batches = self._evidence(db, albumId)
    match = (
      db.execute("SELECT * FROM discovery_album_requests WHERE order_id = ?", (orderId,)).fetchone()
      if orderId is not None else None
    )
    state = {
      "albumId": albumId, "orderId": orderId, "status": "absent",
      "taskId": None, "taskStatus": None, "batchIds": batches,
    }
    closed = db.execute(
      "SELECT album_id FROM discovery_unaccepted_orders WHERE order_id = ?", (orderId,)
    ).fetchone() if orderId is not None else None
    if closed is not None:
      if closed["album_id"] == albumId:
        state.update(status="rejected", decision="closed_without_acceptance", batchIds=[])
      else:
        state.update(status="unknown")
      return state, closed
    if match is not None and match["album_id"] != albumId:
      state.update(status="unknown")
      return state, match

    active = next((task for task in tasks if task.status in ACTIVE), None)
    accepted = next((row for row in history if row["status"] in ACTIVE | {"completed"}), None)
    task = next((task for task in tasks if task.id == knownTaskId), None)
    stored = next((row for row in history if row["task_id"] == knownTaskId), None)
    if match is not None:
      # Native retries update the history record. Keep ownership even if its task id changes.
      latest = next((row for row in history if row["url"] == match["url"]), None)
      if latest is None:
        latest = next((row for row in history if row["task_id"] == match["task_id"]), None)
      if active is not None and (latest is None or latest["status"] in {"failed", "cancelled"}):
        state.update(taskId=active.id, taskStatus=taskStatus(active.status))
      elif latest is not None:
        state.update(taskId=latest["task_id"], taskStatus=latest["status"])
      elif match["task_id"] in batches:
        state.update(taskId=match["task_id"], taskStatus="completed")
      else:
        state.update(taskId=match["task_id"], taskStatus="unknown")
      state.update(status=match["disposition"])
      return state, match

    if active is not None:
      state.update(status="associated", taskId=active.id, taskStatus=taskStatus(active.status))
    elif accepted is not None:
      state.update(status="associated", taskId=accepted["task_id"], taskStatus=accepted["status"])
    elif batches:
      state.update(status="associated", taskId=batches[-1], taskStatus="completed")
    elif task is not None:
      state.update(status="associated", taskId=task.id, taskStatus=taskStatus(task.status))
    elif stored is not None:
      state.update(status="associated", taskId=stored["task_id"], taskStatus=stored["status"])
    else:
      subscribed = next((
        row for row in db.execute("""
          SELECT a.album_url, a.task_id, a.status
          FROM subscription_seen_albums a
          JOIN artist_subscriptions s ON s.id = a.subscription_id
          WHERE a.album_id = ? AND s.storefront = 'cn'
            AND a.task_id != '' AND a.status IN ('queued','running','completed')
          ORDER BY a.updated_at DESC
        """, (albumId,))
        if cnAlbumId(row["album_url"]) == albumId
      ), None)
      if subscribed is not None:
        state.update(status="associated", taskId=subscribed["task_id"], taskStatus=subscribed["status"])
    return state, None

  def inspect(self, albumId: str, orderId: str | None, taskId: str | None) -> dict:
    with self.lock, closing(self._connect()) as db:
      return self._state(db, albumId, orderId, taskId)[0]

  def submit(self, albumId: str, orderId: str, url: str) -> dict:
    with self.lock:
      self._accept(albumId, orderId, url)
      state = self.inspect(albumId, orderId, None)
      if state["status"] == "submitted" and state["taskStatus"] == "queued":
        taskId = state["taskId"]
        if not any(task.id == taskId for task in self._listTasks()):
          self._launchTask(self._orderUrl(orderId), taskId)
          return self.inspect(albumId, orderId, taskId)
      return state

  def _orderUrl(self, orderId: str) -> str:
    with closing(self._connect()) as db:
      return db.execute(
        "SELECT url FROM discovery_album_requests WHERE order_id = ?", (orderId,)
      ).fetchone()["url"]

  def closeIfUnaccepted(self, albumId: str, orderId: str, url: str) -> dict:
    with self.lock:
      self._accept(albumId, orderId, url, closeIfAbsent=True)
      return self.inspect(albumId, orderId, None)

  def _accept(self, albumId: str, orderId: str, url: str, *, closeIfAbsent: bool = False) -> None:
    with closing(self._connect()) as db, db:
      db.execute("BEGIN IMMEDIATE")
      state, match = self._state(db, albumId, orderId)
      if match is not None:
        return
      status, taskId = state["status"], state["taskId"]
      if status == "absent":
        if closeIfAbsent:
          # Fence any delayed POST for this order before acknowledging non-acceptance.
          db.execute(
            "INSERT INTO discovery_unaccepted_orders (order_id,album_id) VALUES (?,?)",
            (orderId, albumId),
          )
          return
        status, taskId = "submitted", uuid.uuid4().hex
        # Commit the queue record and the remote order in the same transaction.
        # Existing downloader startup recovery can launch it after an interruption.
        db.execute("""
          INSERT INTO downloads (url, album_id, task_id, status, codec, source)
          VALUES (?, ?, ?, 'queued', 'alac', ?)
          ON CONFLICT(url) DO UPDATE SET
            album_id=excluded.album_id, task_id=excluded.task_id, status='queued',
            codec='alac', source=excluded.source, result_json='[]', error='',
            updated_at=CURRENT_TIMESTAMP
        """, (url, albumId, taskId, SOURCE))
      else:
        associatedUrl = db.execute(
          "SELECT url FROM downloads WHERE task_id = ? AND album_id = ?", (taskId, albumId)
        ).fetchone()
        if associatedUrl is not None and cnAlbumId(associatedUrl["url"]) == albumId:
          url = associatedUrl["url"]
      db.execute("""
        INSERT INTO discovery_album_requests (order_id,album_id,url,task_id,disposition)
        VALUES (?,?,?,?,?)
      """, (orderId, albumId, url, taskId, status))


def registerAlbumDiscovery(
  app: Flask,
  dbPath: str,
  accessKey: str,
  listTasks: Callable[[], list],
  launchTask: Callable[[str, str], dict],
) -> None:
  if not accessKey:
    return
  control = AlbumDiscoveryControl(dbPath, listTasks, launchTask)
  app.config["ALBUM_DISCOVERY_CONTROL"] = control
  expected = ("Bearer " + accessKey).encode()

  @app.route("/api/discovery/albums/<albumId>", methods=("GET", "POST"), defaults={"closeOnly": False})
  @app.post("/api/discovery/albums/<albumId>/close-if-unaccepted", defaults={"closeOnly": True})
  def controlAlbum(albumId: str, closeOnly: bool):
    if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), expected):
      return jsonify(error="authentication required"), 401
    if not ALBUM_ID.fullmatch(albumId):
      return jsonify(error="invalid CN album ID"), 400
    if request.method == "GET":
      orderId, taskId = request.args.get("orderId"), request.args.get("taskId")
      if any(value is not None and not TASK_ID.fullmatch(value) for value in (orderId, taskId)):
        return jsonify(error="invalid order or task ID"), 400
      return jsonify(control.inspect(albumId, orderId, taskId))
    if request.content_length and request.content_length > 8192:
      return jsonify(error="request too large"), 413
    payload = request.get_json(silent=True)
    orderId = payload.get("orderId") if isinstance(payload, dict) else None
    url = payload.get("url") if isinstance(payload, dict) else None
    if not isinstance(orderId, str) or not TASK_ID.fullmatch(orderId) or cnAlbumId(url) != albumId:
      return jsonify(error="verified CN album URL and order ID are required"), 400
    if closeOnly:
      return jsonify(control.closeIfUnaccepted(albumId, orderId, url))
    return jsonify(control.submit(albumId, orderId, url))
