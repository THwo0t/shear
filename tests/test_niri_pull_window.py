#!/usr/bin/env python3
"""Unit tests for niri-pull-window and portable wrappers using a mock niri IPC server."""

from __future__ import annotations

import copy
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "bin" / "niri-pull-window"
LAUNCHER = REPO_ROOT / "bin" / "niri-launch-or-focus"
WRAPPERS = REPO_ROOT / "wrappers"


def make_win(
    wid: int,
    app_id: str,
    title: str = "Doc",
    ws_id: int = 1,
    col: int | None = 1,
    tile: int | None = 1,
    is_focused: bool = False,
    is_floating: bool = False,
    is_urgent: bool = False,
    ts_secs: int = 100,
) -> dict:
    return {
        "id": wid,
        "title": title,
        "app_id": app_id,
        "pid": 1000,
        "workspace_id": ws_id,
        "is_focused": is_focused,
        "is_floating": is_floating,
        "is_urgent": is_urgent,
        "layout": {
            "pos_in_scrolling_layout": None if is_floating or col is None else [col, tile or 1],
            "tile_size": [600.0, 800.0],
            "window_size": [600, 800],
            "tile_pos_in_workspace_view": None,
            "window_offset_in_tile": [0.0, 0.0],
        },
        "focus_timestamp": {"secs": ts_secs, "nanos": 0},
    }


def make_ws(
    ws_id: int,
    idx: int,
    output: str = "eDP-1",
    name: str | None = None,
    is_focused: bool = False,
) -> dict:
    return {
        "id": ws_id,
        "idx": idx,
        "name": name,
        "output": output,
        "is_urgent": False,
        "is_active": is_focused,
        "is_focused": is_focused,
        "active_window_id": None,
    }


class MockNiriServer:
    """In-memory mock niri compositor simulating IPC queries, actions, and EventStream."""

    def __init__(
        self,
        sock_path: str,
        windows: list[dict],
        workspaces: list[dict],
        reject_ws_id_move: bool = False,
    ) -> None:
        self.sock_path = sock_path
        self.windows = copy.deepcopy(windows)
        self.workspaces = copy.deepcopy(workspaces)
        self.reject_ws_id_move = reject_ws_id_move
        self.actions: list[dict] = []
        self.requests: list[object] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._stream_ready = threading.Event()
        self._event_clients: list[socket.socket] = []
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(sock_path)
        self._srv.listen(32)
        self._srv.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        with self._lock:
            for c in self._event_clients:
                try:
                    c.close()
                except OSError:
                    pass
            self._event_clients.clear()
        self._srv.close()

    def push_after_stream_ready(self, delay: float, event: dict) -> None:
        def worker() -> None:
            if self._stream_ready.wait(timeout=3.0) and not self._stop.is_set():
                threading.Event().wait(delay)
                if not self._stop.is_set():
                    self.push_event(event)

        threading.Thread(target=worker, daemon=True).start()

    def push_event(self, event: dict) -> None:
        data = (json.dumps(event) + "\n").encode("utf-8")
        with self._lock:
            alive: list[socket.socket] = []
            for c in self._event_clients:
                try:
                    c.sendall(data)
                    alive.append(c)
                except OSError:
                    try:
                        c.close()
                    except OSError:
                        pass
            self._event_clients = alive

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
            t.start()

    def _handle_conn(self, conn: socket.socket) -> None:
        buf = b""
        try:
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            line, _ = buf.split(b"\n", 1)
            req = json.loads(line.decode("utf-8"))
            with self._lock:
                self.requests.append(req)
                if req == "EventStream":
                    conn.sendall(b'{"Ok":"Handled"}\n')
                    conn.sendall(
                        (json.dumps({"WorkspacesChanged": {"workspaces": self.workspaces}}) + "\n").encode()
                    )
                    conn.sendall(
                        (json.dumps({"WindowsChanged": {"windows": self.windows}}) + "\n").encode()
                    )
                    self._event_clients.append(conn)
                    self._stream_ready.set()
                    return

                reply = self._process_sync_request(req)
                conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
        except OSError:
            pass
        finally:
            with self._lock:
                is_stream = conn in self._event_clients
            if not is_stream:
                try:
                    conn.close()
                except OSError:
                    pass

    def _find_win(self, wid: int) -> dict | None:
        return next((w for w in self.windows if w["id"] == wid), None)

    def _find_focused(self) -> dict | None:
        return next((w for w in self.windows if w.get("is_focused")), None)

    def _ws_tiled_columns(self, ws_id: int) -> list[list[dict]]:
        cols: dict[int, list[dict]] = {}
        for w in self.windows:
            if w["workspace_id"] == ws_id and not w["is_floating"]:
                pos = w["layout"]["pos_in_scrolling_layout"]
                cols.setdefault(pos[0], []).append(w)
        result = []
        for k in sorted(cols):
            result.append(sorted(cols[k], key=lambda x: x["layout"]["pos_in_scrolling_layout"][1]))
        return result

    def _write_ws_columns(self, ws_id: int, cols: list[list[dict]]) -> None:
        for c_idx, col_wins in enumerate(cols, start=1):
            for t_idx, w in enumerate(col_wins, start=1):
                w["workspace_id"] = ws_id
                w["layout"]["pos_in_scrolling_layout"] = [c_idx, t_idx]

    def _focus_win(self, wid: int) -> None:
        target = self._find_win(wid)
        if not target:
            return
        for w in self.windows:
            w["is_focused"] = w["id"] == wid
        for ws in self.workspaces:
            ws["is_focused"] = ws["id"] == target["workspace_id"]
            ws["is_active"] = ws["id"] == target["workspace_id"]

    def _process_sync_request(self, req: object) -> dict:
        if req == "Windows":
            return {"Ok": {"Windows": copy.deepcopy(self.windows)}}
        if req == "Workspaces":
            return {"Ok": {"Workspaces": copy.deepcopy(self.workspaces)}}
        if req == "FocusedWindow":
            return {"Ok": {"FocusedWindow": copy.deepcopy(self._find_focused())}}
        if isinstance(req, dict) and "Action" in req:
            action = req["Action"]
            self.actions.append(action)
            if "FocusWindow" in action:
                self._focus_win(action["FocusWindow"]["id"])
            elif "MoveWindowToMonitor" in action:
                wid = action["MoveWindowToMonitor"]["id"]
                out = action["MoveWindowToMonitor"]["output"]
                dest_ws = next((ws for ws in self.workspaces if ws["output"] == out), None)
                win = self._find_win(wid)
                if win and dest_ws:
                    old_ws_id = win["workspace_id"]
                    old_cols = self._ws_tiled_columns(old_ws_id)
                    new_old_cols = [[x for x in c if x["id"] != wid] for c in old_cols]
                    new_old_cols = [c for c in new_old_cols if c]
                    self._write_ws_columns(old_ws_id, new_old_cols)
                    dest_cols = self._ws_tiled_columns(dest_ws["id"])
                    dest_cols.append([win])
                    self._write_ws_columns(dest_ws["id"], dest_cols)
            elif "MoveWindowToWorkspace" in action:
                args = action["MoveWindowToWorkspace"]
                wid = args["window_id"]
                ref = args["reference"]
                focus = args.get("focus", True)
                win = self._find_win(wid)
                if win:
                    dest_ws = None
                    if "Id" in ref:
                        if not self.reject_ws_id_move:
                            dest_ws = next((ws for ws in self.workspaces if ws["id"] == ref["Id"]), None)
                        else:
                            # Simulate Id being ignored/noop on cross-monitor so fallback triggers
                            cur_ws = next((ws for ws in self.workspaces if ws["id"] == win["workspace_id"]), None)
                            cand_ws = next((ws for ws in self.workspaces if ws["id"] == ref["Id"]), None)
                            if cur_ws and cand_ws and cur_ws["output"] == cand_ws["output"]:
                                dest_ws = cand_ws
                    elif "Index" in ref:
                        cur_ws = next((ws for ws in self.workspaces if ws["id"] == win["workspace_id"]), None)
                        cur_out = cur_ws["output"] if cur_ws else "eDP-1"
                        dest_ws = next(
                            (ws for ws in self.workspaces if ws["idx"] == ref["Index"] and ws["output"] == cur_out),
                            None,
                        )
                    elif "Name" in ref:
                        dest_ws = next((ws for ws in self.workspaces if ws.get("name") == ref["Name"]), None)
                    if dest_ws:
                        old_ws_id = win["workspace_id"]
                        if not win["is_floating"]:
                            old_cols = self._ws_tiled_columns(old_ws_id)
                            new_old_cols = [[x for x in c if x["id"] != wid] for c in old_cols]
                            new_old_cols = [c for c in new_old_cols if c]
                            self._write_ws_columns(old_ws_id, new_old_cols)
                            dest_cols = self._ws_tiled_columns(dest_ws["id"])
                            dest_cols.append([win])
                            self._write_ws_columns(dest_ws["id"], dest_cols)
                        else:
                            win["workspace_id"] = dest_ws["id"]
                        if focus:
                            self._focus_win(wid)
            elif "ConsumeOrExpelWindowRight" in action:
                wid = action["ConsumeOrExpelWindowRight"]["id"]
                win = self._find_win(wid)
                if win and not win["is_floating"]:
                    ws_id = win["workspace_id"]
                    cols = self._ws_tiled_columns(ws_id)
                    for idx, col in enumerate(cols):
                        if any(x["id"] == wid for x in col):
                            if len(col) > 1:
                                col[:] = [x for x in col if x["id"] != wid]
                                cols.insert(idx + 1, [win])
                            elif idx + 1 < len(cols):
                                cols.pop(idx)
                                cols[idx].append(win)
                            break
                    self._write_ws_columns(ws_id, cols)
            elif "MoveColumnToIndex" in action:
                new_idx = action["MoveColumnToIndex"]["index"]
                focused = self._find_focused()
                if focused and not focused["is_floating"]:
                    ws_id = focused["workspace_id"]
                    cols = self._ws_tiled_columns(ws_id)
                    old_idx = next(
                        i for i, col in enumerate(cols) if any(x["id"] == focused["id"] for x in col)
                    )
                    moving = cols.pop(old_idx)
                    insert_at = max(0, min(len(cols), new_idx - 1))
                    cols.insert(insert_at, moving)
                    self._write_ws_columns(ws_id, cols)
            elif "MoveColumnLeft" in action:
                focused = self._find_focused()
                if focused and not focused["is_floating"]:
                    ws_id = focused["workspace_id"]
                    cols = self._ws_tiled_columns(ws_id)
                    old_idx = next(
                        i for i, col in enumerate(cols) if any(x["id"] == focused["id"] for x in col)
                    )
                    if old_idx > 0:
                        cols[old_idx - 1], cols[old_idx] = cols[old_idx], cols[old_idx - 1]
                        self._write_ws_columns(ws_id, cols)
            elif "MoveColumnRight" in action:
                focused = self._find_focused()
                if focused and not focused["is_floating"]:
                    ws_id = focused["workspace_id"]
                    cols = self._ws_tiled_columns(ws_id)
                    old_idx = next(
                        i for i, col in enumerate(cols) if any(x["id"] == focused["id"] for x in col)
                    )
                    if old_idx + 1 < len(cols):
                        cols[old_idx + 1], cols[old_idx] = cols[old_idx], cols[old_idx + 1]
                        self._write_ws_columns(ws_id, cols)
            return {"Ok": "Handled"}
        return {"Err": f"Unknown request: {req}"}


class NiriPullWindowTests(unittest.TestCase):
    def run_cli(
        self,
        env: dict[str, str],
        extra_args: list[str],
        cmd: list[str],
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), "--app-id", r"(?i)^(ONLYOFFICE|firefox-bin)$", *extra_args, "--", *cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_cold_start_preserves_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[make_win(1, "foot", ws_id=1, col=1, is_focused=True)],
                workspaces=[make_ws(1, 1, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, [], [sys.executable, "-c", "import sys; print('cold'); sys.exit(7)"])
                self.assertEqual(res.returncode, 7)
                self.assertEqual(res.stdout.strip(), "cold")
                self.assertEqual(srv.actions, [])
            finally:
                srv.close()

    def test_skip_arg_bypasses_ipc(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(1, "foot", ws_id=1, col=1, is_focused=True),
                    make_win(2, "ONLYOFFICE", ws_id=2, col=1),
                ],
                workspaces=[make_ws(1, 1, is_focused=True), make_ws(2, 2)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                for flag in ("--new-window", "--new-window=1", "--help", "-n"):
                    res = self.run_cli(
                        env,
                        ["--skip-arg", "--new-window", "--skip-arg", "--help", "--skip-arg", "-n"],
                        [sys.executable, "-c", "import sys; print(sys.argv[1])", flag],
                    )
                    self.assertEqual(res.returncode, 0)
                    self.assertEqual(res.stdout.strip(), flag)
                self.assertEqual(srv.requests, [])
                self.assertEqual(srv.actions, [])
            finally:
                srv.close()

    def test_missing_or_invalid_socket_graceful_fallback(self) -> None:
        env1 = {k: v for k, v in os.environ.items() if k != "NIRI_SOCKET"}
        res1 = self.run_cli(env1, [], ["/bin/echo", "no-sock"])
        self.assertEqual(res1.returncode, 0)
        self.assertEqual(res1.stdout.strip(), "no-sock")

        env2 = dict(os.environ, NIRI_SOCKET="/tmp/nonexistent-niri-sock-test-12345")
        res2 = self.run_cli(env2, [], ["/bin/echo", "bad-sock"])
        self.assertEqual(res2.returncode, 0)
        self.assertEqual(res2.stdout.strip(), "bad-sock")

    def test_same_workspace_target_to_right_of_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=1, col=1, is_focused=True),
                    make_win(11, "Thunar", ws_id=1, col=2),
                    make_win(12, "Zed", ws_id=1, col=3),
                    make_win(20, "ONLYOFFICE", ws_id=1, col=4),
                ],
                workspaces=[make_ws(1, 1, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                w10 = srv._find_win(10)
                w20 = srv._find_win(20)
                self.assertEqual(w10["layout"]["pos_in_scrolling_layout"][0], 1)
                self.assertEqual(w20["layout"]["pos_in_scrolling_layout"][0], 2)
                self.assertTrue(w20["is_focused"])
            finally:
                srv.close()

    def test_same_workspace_target_to_left_of_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(20, "ONLYOFFICE", ws_id=1, col=1),
                    make_win(11, "Thunar", ws_id=1, col=2),
                    make_win(10, "foot", ws_id=1, col=3, is_focused=True),
                    make_win(12, "Zed", ws_id=1, col=4),
                ],
                workspaces=[make_ws(1, 1, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                w10 = srv._find_win(10)
                w20 = srv._find_win(20)
                self.assertEqual(w10["layout"]["pos_in_scrolling_layout"][0], 2)
                self.assertEqual(w20["layout"]["pos_in_scrolling_layout"][0], 3)
                self.assertTrue(w20["is_focused"])
            finally:
                srv.close()

    def test_same_workspace_already_adjacent_right(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=1, col=1, is_focused=True),
                    make_win(20, "ONLYOFFICE", ws_id=1, col=2),
                ],
                workspaces=[make_ws(1, 1, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                self.assertFalse(any("MoveColumnToIndex" in a for a in srv.actions))
                self.assertTrue(srv._find_win(20)["is_focused"])
            finally:
                srv.close()

    def test_stacked_target_separate_column_detaches_only_target(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(21, "Zed", ws_id=1, col=1, tile=1),
                    make_win(20, "ONLYOFFICE", ws_id=1, col=1, tile=2),
                    make_win(11, "Thunar", ws_id=1, col=2),
                    make_win(10, "foot", ws_id=1, col=3, is_focused=True),
                ],
                workspaces=[make_ws(1, 1, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                self.assertIn({"ConsumeOrExpelWindowRight": {"id": 20}}, srv.actions)
                w21 = srv._find_win(21)
                w10 = srv._find_win(10)
                w20 = srv._find_win(20)
                self.assertEqual(w21["layout"]["pos_in_scrolling_layout"][0], 1)
                self.assertEqual(w20["layout"]["pos_in_scrolling_layout"][0], w10["layout"]["pos_in_scrolling_layout"][0] + 1)
                self.assertTrue(w20["is_focused"])
            finally:
                srv.close()

    def test_stacked_target_same_column_as_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(11, "Thunar", ws_id=1, col=1),
                    make_win(10, "foot", ws_id=1, col=2, tile=1, is_focused=True),
                    make_win(20, "ONLYOFFICE", ws_id=1, col=2, tile=2),
                ],
                workspaces=[make_ws(1, 1, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                self.assertIn({"ConsumeOrExpelWindowRight": {"id": 20}}, srv.actions)
                w10 = srv._find_win(10)
                w20 = srv._find_win(20)
                self.assertEqual(w10["layout"]["pos_in_scrolling_layout"][0], 2)
                self.assertEqual(w20["layout"]["pos_in_scrolling_layout"][0], 3)
                self.assertTrue(w20["is_focused"])
            finally:
                srv.close()

    def test_cross_workspace_pulls_only_target_and_places_next_to_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(11, "Thunar", ws_id=2, col=2),
                    make_win(21, "Zed", ws_id=1, col=1, tile=1),
                    make_win(20, "ONLYOFFICE", ws_id=1, col=1, tile=2),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                self.assertIn(
                    {"MoveWindowToWorkspace": {"window_id": 20, "reference": {"Id": 2}, "focus": False}},
                    srv.actions,
                )
                w21 = srv._find_win(21)
                w10 = srv._find_win(10)
                w20 = srv._find_win(20)
                self.assertEqual(w21["workspace_id"], 1)
                self.assertEqual(w20["workspace_id"], 2)
                self.assertEqual(w20["layout"]["pos_in_scrolling_layout"][0], w10["layout"]["pos_in_scrolling_layout"][0] + 1)
                self.assertTrue(w20["is_focused"])
            finally:
                srv.close()

    def test_cross_monitor_fallback_moves_monitor_and_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(20, "ONLYOFFICE", ws_id=1, col=1),
                ],
                workspaces=[
                    make_ws(1, 1, output="HDMI-A-1"),
                    make_ws(2, 1, output="eDP-1", is_focused=True),
                ],
                reject_ws_id_move=True,
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                self.assertIn({"MoveWindowToMonitor": {"id": 20, "output": "eDP-1"}}, srv.actions)
                w20 = srv._find_win(20)
                w10 = srv._find_win(10)
                self.assertEqual(w20["workspace_id"], 2)
                self.assertEqual(w20["layout"]["pos_in_scrolling_layout"][0], w10["layout"]["pos_in_scrolling_layout"][0] + 1)
                self.assertTrue(w20["is_focused"])
            finally:
                srv.close()

    def test_target_already_focused_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[make_win(20, "ONLYOFFICE", ws_id=1, col=1, is_focused=True)],
                workspaces=[make_ws(1, 1, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                self.assertEqual(srv.actions, [])
            finally:
                srv.close()

    def test_floating_target_moves_and_focuses_without_column_actions(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(20, "ONLYOFFICE", ws_id=1, is_floating=True),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                self.assertFalse(any("MoveColumnToIndex" in a for a in srv.actions))
                w20 = srv._find_win(20)
                self.assertEqual(w20["workspace_id"], 2)
                self.assertTrue(w20["is_focused"])
            finally:
                srv.close()

    def test_exclude_title_prefers_tiled_and_reacted_window(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            pip = make_win(30, "firefox-bin", title="Picture-in-Picture", ws_id=1, is_floating=True, ts_secs=999)
            fl = make_win(31, "firefox-bin", title="Popup", ws_id=1, is_floating=True, ts_secs=500)
            w1 = make_win(32, "firefox-bin", title="Tab A", ws_id=1, col=1, ts_secs=300)
            w2 = make_win(33, "firefox-bin", title="Tab B", ws_id=3, col=1, ts_secs=100)
            anchor = make_win(10, "foot", ws_id=2, col=1, is_focused=True)
            srv = MockNiriServer(
                sock_path,
                windows=[pip, fl, w1, w2, anchor],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True), make_ws(3, 3)],
            )
            try:
                changed = copy.deepcopy(w2)
                changed["title"] = "Tab B - Opened"
                srv.push_after_stream_ready(0.05, {"WindowOpenedOrChanged": {"window": changed}})
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(
                    env,
                    ["--exclude-title", r"^Picture-in-Picture$", "--wait-new", "0.3"],
                    [sys.executable, "-c", "import time; time.sleep(0.04)"],
                )
                self.assertEqual(res.returncode, 0)
                # w2 (id=33) reacted via title change -> pulled to ws 2, focused
                self.assertEqual(srv._find_win(33)["workspace_id"], 2)
                self.assertTrue(srv._find_win(33)["is_focused"])
                self.assertEqual(srv._find_win(32)["workspace_id"], 1)
                self.assertEqual(srv._find_win(30)["workspace_id"], 1)
            finally:
                srv.close()

    def test_new_window_opened_aborts_pull(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            w_old = make_win(20, "ONLYOFFICE", title="Old", ws_id=1, col=1)
            anchor = make_win(10, "foot", ws_id=2, col=1, is_focused=True)
            srv = MockNiriServer(
                sock_path,
                windows=[w_old, anchor],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                srv.push_after_stream_ready(
                    0.05,
                    {
                        "WindowOpenedOrChanged": {
                            "window": make_win(99, "ONLYOFFICE", title="New Win", ws_id=2, col=2, is_focused=True)
                        }
                    },
                )
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(
                    env,
                    ["--wait-new", "0.4"],
                    [sys.executable, "-c", "import time; time.sleep(0.04)"],
                )
                self.assertEqual(res.returncode, 0)
                self.assertEqual(srv.actions, [])
                self.assertEqual(srv._find_win(20)["workspace_id"], 1)
            finally:
                srv.close()

    def test_nonzero_child_exit_aborts_pull(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(20, "ONLYOFFICE", ws_id=1, col=1),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.1"], [sys.executable, "-c", "import sys; sys.exit(42)"])
                self.assertEqual(res.returncode, 42)
                self.assertEqual(srv.actions, [])
                self.assertEqual(srv._find_win(20)["workspace_id"], 1)
            finally:
                srv.close()

    def test_empty_workspace_pulls_and_focuses(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[make_win(20, "ONLYOFFICE", ws_id=1, col=1)],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = self.run_cli(env, ["--wait-new", "0.05"], ["/bin/true"])
                self.assertEqual(res.returncode, 0)
                w20 = srv._find_win(20)
                self.assertEqual(w20["workspace_id"], 2)
                self.assertTrue(w20["is_focused"])
            finally:
                srv.close()

    def test_legacy_leading_inline_flag_regex_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(20, "ONLYOFFICE", ws_id=1, col=1),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = subprocess.run(
                    [str(SCRIPT), "--app-id", r"^(?i)ONLYOFFICE$", "--wait-new", "0.05", "--", "/bin/true"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(res.returncode, 0)
                w20 = srv._find_win(20)
                self.assertEqual(w20["workspace_id"], 2)
                self.assertTrue(w20["is_focused"])
            finally:
                srv.close()

    def test_focus_if_exists_pulls_without_spawning_and_cold_starts(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            marker = os.path.join(d, "spawned.txt")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(20, "nm-connection-editor", ws_id=1, col=1),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                cmd = [sys.executable, "-c", f"open({marker!r}, 'w').write('ran')"]
                res = subprocess.run(
                    [str(SCRIPT), "--focus-if-exists", "--app-id", r"(?i)^nm-connection-editor$", "--", *cmd],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(res.returncode, 0)
                self.assertFalse(os.path.exists(marker))
                self.assertEqual(srv._find_win(20)["workspace_id"], 2)
                self.assertTrue(srv._find_win(20)["is_focused"])

                # Cold start (no matching app) -> executes command
                res2 = subprocess.run(
                    [str(SCRIPT), "--focus-if-exists", "--app-id", r"(?i)^nonexistent-app$", "--", *cmd],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(res2.returncode, 0)
                self.assertTrue(os.path.exists(marker))
            finally:
                srv.close()

    def test_title_filter_selects_only_matching_window(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(21, "Thunar", title="Downloads - Thunar", ws_id=1, col=1),
                    make_win(22, "Thunar", title="File Manager Preferences", ws_id=1, col=2),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                res = subprocess.run(
                    [
                        str(SCRIPT),
                        "--focus-if-exists",
                        "--app-id", r"(?i)^thunar$",
                        "--title", r"(?i)(preferences|首选项)",
                        "--",
                        "/bin/false",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(res.returncode, 0)
                self.assertEqual(srv._find_win(21)["workspace_id"], 1)
                self.assertEqual(srv._find_win(22)["workspace_id"], 2)
                self.assertTrue(srv._find_win(22)["is_focused"])
            finally:
                srv.close()

    def test_desktop_launch_startup_wm_class_and_reverse_dns_and_future_app(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            desktop_wm = os.path.join(d, "custom.desktop")
            Path(desktop_wm).write_text("[Desktop Entry]\nName=Custom\nStartupWMClass=MyCustomWM\n")
            desktop_fut = os.path.join(d, "org.example.FutureApp.desktop")
            Path(desktop_fut).write_text("[Desktop Entry]\nName=FutureApp\nExec=futureapp\n")
            marker = os.path.join(d, "ran.txt")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(21, "MyCustomWM", ws_id=1, col=1),
                    make_win(22, "eog", ws_id=1, col=2),
                    make_win(23, "FutureApp", ws_id=1, col=3),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                # 1. StartupWMClass match
                env1 = dict(
                    os.environ,
                    NIRI_SOCKET=sock_path,
                    DESKTOP_ENTRY_ID="custom.desktop",
                    DESKTOP_ENTRY_PATH=desktop_wm,
                )
                r1 = subprocess.run(
                    [str(LAUNCHER), sys.executable, "-c", f"open({marker!r}, 'w').write('x')"],
                    env=env1,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r1.returncode, 0)
                self.assertFalse(os.path.exists(marker))
                self.assertEqual(srv._find_win(21)["workspace_id"], 2)
                self.assertTrue(srv._find_win(21)["is_focused"])

                # 2. Reverse-DNS last segment match (org.gnome.eog.desktop -> eog) with 0 args
                env2 = dict(
                    os.environ,
                    NIRI_SOCKET=sock_path,
                    DESKTOP_ENTRY_ID="org.gnome.eog.desktop",
                    DESKTOP_ENTRY_PATH="/usr/share/applications/org.gnome.eog.desktop",
                )
                r2 = subprocess.run(
                    [str(LAUNCHER), "/bin/false"],
                    env=env2,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r2.returncode, 0)
                self.assertEqual(srv._find_win(22)["workspace_id"], 2)
                self.assertTrue(srv._find_win(22)["is_focused"])

                # 3. Synthetic future reverse-DNS app
                env3 = dict(
                    os.environ,
                    NIRI_SOCKET=sock_path,
                    DESKTOP_ENTRY_ID="org.example.FutureApp.desktop",
                    DESKTOP_ENTRY_PATH=desktop_fut,
                )
                r3 = subprocess.run(
                    [str(LAUNCHER), sys.executable, "-c", f"open({marker!r}, 'w').write('x')"],
                    env=env3,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r3.returncode, 0)
                self.assertFalse(os.path.exists(marker))
                self.assertEqual(srv._find_win(23)["workspace_id"], 2)
                self.assertTrue(srv._find_win(23)["is_focused"])
            finally:
                srv.close()

    def test_desktop_launch_bypasses_foot_thunar_actions_cups(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(20, "foot", ws_id=1, col=1),
                    make_win(21, "Thunar", ws_id=1, col=2),
                    make_win(22, "firefox-bin", ws_id=1, col=3),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                cases = [
                    ("foot.desktop", "", ["foot.desktop"]),
                    ("thunar.desktop", "", ["thunar.desktop"]),
                    ("firefox-bin.desktop", "new-window", ["action-new"]),
                    ("cups.desktop", "", ["cups"]),
                ]
                for did, action, tag in cases:
                    env = dict(os.environ, NIRI_SOCKET=sock_path, DESKTOP_ENTRY_ID=did)
                    if action:
                        env["DESKTOP_ENTRY_ACTION"] = action
                    res = subprocess.run(
                        [str(LAUNCHER), sys.executable, "-c", "import sys; print(sys.argv[1])", *tag],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    self.assertEqual(res.returncode, 0)
                    self.assertEqual(res.stdout.strip(), tag[0])
                self.assertEqual(srv.actions, [])
            finally:
                srv.close()

    def test_desktop_launch_glain_and_sakura_preview_do_not_match_plain_foot(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            marker = os.path.join(d, "ran.txt")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", title="foot", ws_id=2, col=1, is_focused=True),
                    make_win(21, "glain-preview", title="glain-preview", ws_id=1, col=1),
                    make_win(22, "foot", title="btop — System Monitor", ws_id=1, col=2),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                # glain-preview.desktop matches ONLY id=21 (not id=10 plain foot!)
                env_glain = dict(os.environ, NIRI_SOCKET=sock_path, DESKTOP_ENTRY_ID="glain-preview.desktop")
                r_glain = subprocess.run(
                    [str(LAUNCHER), "foot", "--app-id=glain-preview", "--title=glain-preview", "/bin/false"],
                    env=env_glain,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r_glain.returncode, 0)
                self.assertEqual(srv._find_win(21)["workspace_id"], 2)
                self.assertTrue(srv._find_win(21)["is_focused"])

                # Different --app-id does NOT match plain foot (execs cmd instead of pulling id=10)
                env_other = dict(os.environ, NIRI_SOCKET=sock_path, DESKTOP_ENTRY_ID="other-preview.desktop")
                r_other = subprocess.run(
                    [str(LAUNCHER), sys.executable, "-c", "print('cold-preview')", "--app-id=missing-preview"],
                    env=env_other,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r_other.returncode, 0)
                self.assertEqual(r_other.stdout.strip(), "cold-preview")

                # sakura-preview btop matches id=22
                env_btop = dict(os.environ, NIRI_SOCKET=sock_path, DESKTOP_ENTRY_ID="sakura-preview-btop.desktop")
                r_btop = subprocess.run(
                    [str(LAUNCHER), "sakura-preview", "btop"],
                    env=env_btop,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r_btop.returncode, 0)
                self.assertEqual(srv._find_win(22)["workspace_id"], 2)
                self.assertTrue(srv._find_win(22)["is_focused"])

                _ = marker
            finally:
                srv.close()

    def test_terminal_true_app_matches_only_child_proc_never_plain_foot(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            term_desktop = os.path.join(d, "mytool.desktop")
            Path(term_desktop).write_text("[Desktop Entry]\nName=MyTool\nTerminal=true\nExec=sleep\n")

            # Spawn a parent process whose child process is `sleep` (mirrors `foot -e <prog>`)
            parent_proc = subprocess.Popen(
                [sys.executable, "-c", "import subprocess; subprocess.Popen(['sleep', '30']).wait()"],
                start_new_session=True,
            )
            plain_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
            )
            threading.Event().wait(0.15)

            w_plain = make_win(10, "foot", title="foot", ws_id=2, col=1, is_focused=True)
            w_plain["pid"] = plain_proc.pid
            w_tool = make_win(25, "foot", title="sleep", ws_id=1, col=1)
            w_tool["pid"] = parent_proc.pid
            srv = MockNiriServer(
                sock_path,
                windows=[w_plain, w_tool],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(
                    os.environ,
                    NIRI_SOCKET=sock_path,
                    DESKTOP_ENTRY_ID="mytool.desktop",
                    DESKTOP_ENTRY_PATH=term_desktop,
                )
                res = subprocess.run(
                    [str(LAUNCHER), "foot", "-e", "sleep", "1"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(res.returncode, 0)
                self.assertEqual(srv._find_win(25)["workspace_id"], 2)
                self.assertTrue(srv._find_win(25)["is_focused"])

                # Now ask for a DIFFERENT terminal tool "nonexistent-tui" -> must NOT match plain foot!
                other_desktop = os.path.join(d, "other.desktop")
                Path(other_desktop).write_text("[Desktop Entry]\nName=Other\nTerminal=true\nExec=other\n")
                env_other = dict(
                    os.environ,
                    NIRI_SOCKET=sock_path,
                    DESKTOP_ENTRY_ID="other.desktop",
                    DESKTOP_ENTRY_PATH=other_desktop,
                )
                res2 = subprocess.run(
                    [str(LAUNCHER), sys.executable, "-c", "print('cold-tui')", "-e", "nonexistent-tui"],
                    env=env_other,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(res2.returncode, 0)
                self.assertEqual(res2.stdout.strip(), "cold-tui")
            finally:
                for p in (parent_proc, plain_proc):
                    try:
                        os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                    except OSError:
                        pass
                    p.wait(timeout=2)
                srv.close()

    def test_eog_and_xarchiver_wrappers_zero_vs_file_args(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            stub_eog = Path(d) / "stub-eog"
            stub_xar = Path(d) / "stub-xarchiver"
            stub_eog.write_text("#!/bin/sh\necho \"mock-eog $*\"\n")
            stub_xar.write_text("#!/bin/sh\necho \"mock-xarchiver $*\"\n")
            stub_eog.chmod(0o755)
            stub_xar.chmod(0o755)

            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(21, "org.gnome.eog", ws_id=1, col=1),
                    make_win(22, "xarchiver", ws_id=1, col=2),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(
                    os.environ,
                    NIRI_SOCKET=sock_path,
                    NIRI_PULL_WINDOW=str(SCRIPT),
                    EOG_BIN=str(stub_eog),
                    XARCHIVER_BIN=str(stub_xar),
                )
                # 0 args -> pulls without launching stub_eog or stub_xar
                r_eog = subprocess.run([str(WRAPPERS / "eog")], env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(r_eog.returncode, 0)
                self.assertEqual(r_eog.stdout, "")
                self.assertEqual(srv._find_win(21)["workspace_id"], 2)
                self.assertTrue(srv._find_win(21)["is_focused"])

                r_xar = subprocess.run([str(WRAPPERS / "xarchiver")], env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(r_xar.returncode, 0)
                self.assertEqual(r_xar.stdout, "")
                self.assertEqual(srv._find_win(22)["workspace_id"], 2)
                self.assertTrue(srv._find_win(22)["is_focused"])

                # With arg -> bypasses niri-pull-window and execs target directly
                prev_actions = len(srv.actions)
                r_eog_arg = subprocess.run([str(WRAPPERS / "eog"), "--help"], env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(r_eog_arg.returncode, 0)
                self.assertIn("mock-eog --help", r_eog_arg.stdout)
                self.assertEqual(len(srv.actions), prev_actions)
            finally:
                srv.close()

    def test_firefox_wrapper_warm_new_tab_vs_cold_and_new_window(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            stub_ff = Path(d) / "stub-firefox"
            stub_ff.write_text(
                f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n"
            )
            stub_ff.chmod(0o755)

            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(30, "firefox-bin", ws_id=1, col=1),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(
                    os.environ,
                    NIRI_SOCKET=sock_path,
                    NIRI_PULL_WINDOW=str(SCRIPT),
                    FIREFOX_BIN=str(stub_ff),
                )
                # Warm start with only --name=firefox-bin -> appends --new-tab about:newtab and pulls
                r_warm = subprocess.run(
                    [str(WRAPPERS / "firefox-bin"), "--name=firefox-bin"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r_warm.returncode, 0)
                self.assertEqual(json.loads(r_warm.stdout), ["--name=firefox-bin", "--new-tab", "about:newtab"])
                self.assertEqual(srv._find_win(30)["workspace_id"], 2)
                self.assertTrue(srv._find_win(30)["is_focused"])

                # Explicit --new-window -> skips pulling
                prev_actions = len(srv.actions)
                r_new = subprocess.run(
                    [str(WRAPPERS / "firefox-bin"), "--new-window"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r_new.returncode, 0)
                self.assertEqual(json.loads(r_new.stdout), ["--new-window"])
                self.assertEqual(len(srv.actions), prev_actions)
            finally:
                srv.close()

            # Cold start (no firefox window present) -> does NOT append --new-tab
            cold_sock_path = os.path.join(d, "niri-cold.sock")
            srv_cold = MockNiriServer(
                cold_sock_path,
                windows=[make_win(10, "foot", ws_id=2, col=1, is_focused=True)],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(
                    os.environ,
                    NIRI_SOCKET=cold_sock_path,
                    NIRI_PULL_WINDOW=str(SCRIPT),
                    FIREFOX_BIN=str(stub_ff),
                )
                r_cold = subprocess.run(
                    [str(WRAPPERS / "firefox-bin"), "--name=firefox-bin"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r_cold.returncode, 0)
                self.assertEqual(json.loads(r_cold.stdout), ["--name=firefox-bin"])
            finally:
                srv_cold.close()

    def test_existing_append_arg_only_when_window_exists(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(30, "firefox-bin", ws_id=1, col=1),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(os.environ, NIRI_SOCKET=sock_path)
                printer = [sys.executable, "-c", "import sys, json; print(json.dumps(sys.argv[1:]))"]

                # Warm start (firefox-bin exists): appends --new-tab about:newtab and pulls
                r_warm = subprocess.run(
                    [
                        str(SCRIPT),
                        "--app-id", r"(?i)^(firefox|firefox-bin|org\.mozilla\.firefox)$",
                        "--existing-append-arg", "--new-tab",
                        "--existing-append-arg", "about:newtab",
                        "--wait-new", "0.05",
                        "--", *printer, "--name=firefox-bin",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r_warm.returncode, 0)
                self.assertEqual(json.loads(r_warm.stdout), ["--name=firefox-bin", "--new-tab", "about:newtab"])
                self.assertEqual(srv._find_win(30)["workspace_id"], 2)
                self.assertTrue(srv._find_win(30)["is_focused"])

                # Cold start (no matching window): does NOT append extra args
                r_cold = subprocess.run(
                    [
                        str(SCRIPT),
                        "--app-id", r"(?i)^nonexistent$",
                        "--existing-append-arg", "--new-tab",
                        "--existing-append-arg", "about:newtab",
                        "--", *printer, "--name=firefox-bin",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(r_cold.returncode, 0)
                self.assertEqual(json.loads(r_cold.stdout), ["--name=firefox-bin"])
            finally:
                srv.close()

    def test_desktop_launch_delegates_firefox_to_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            sock_path = os.path.join(d, "niri.sock")
            srv = MockNiriServer(
                sock_path,
                windows=[
                    make_win(10, "foot", ws_id=2, col=1, is_focused=True),
                    make_win(30, "firefox-bin", ws_id=1, col=1),
                ],
                workspaces=[make_ws(1, 1), make_ws(2, 2, is_focused=True)],
            )
            try:
                env = dict(
                    os.environ,
                    NIRI_SOCKET=sock_path,
                    DESKTOP_ENTRY_ID="firefox-bin.desktop",
                    DESKTOP_ENTRY_PATH="/usr/share/applications/firefox-bin.desktop",
                )
                # Should NOT short-circuit pull; must exec the command directly so firefox-bin wrapper handles --new-tab
                res = subprocess.run(
                    [str(LAUNCHER), sys.executable, "-c", "import sys; print('delegated', sys.argv[1:])", "--name=firefox-bin"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(res.returncode, 0)
                self.assertIn("delegated ['--name=firefox-bin']", res.stdout)
                self.assertEqual(srv.actions, [])
                self.assertEqual(srv._find_win(30)["workspace_id"], 1)
            finally:
                srv.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
