# -*- coding: utf-8 -*-

from logging import getLogger
from multiprocessing import get_context
from threading import Event, Thread
from time import monotonic
from typing import Any, List
from unittest import TestCase
from unittest.mock import patch

from socketio.packet import Packet

from backend.internals.server import EventPipe, MPWebSocketQueue

BODY = 'x' * 1000


def _message(i: int) -> dict:
    return {
        'method': 'emit', 'event': 'test', 'namespace': '/',
        'data': {'i': i, 'body': BODY}, 'host_id': 'sub-process'
    }


def _emit_from_process(pipe: EventPipe, count: int) -> None:
    manager = MPWebSocketQueue(pipe, write_only=True)
    for i in range(count):
        manager._publish(_message(i))
    return


class EventPipeTests(TestCase):
    def _run(self, *workers: Any) -> None:
        "Fails instead of hanging if one of the workers gets stuck"
        for w in workers:
            w.start()
        for w in workers:
            w.join(60)
        stuck = [w for w in workers if w.is_alive()]
        for w in stuck:
            if hasattr(w, 'kill'):
                w.kill()
        self.assertEqual(stuck, [])
        return

    def test_no_reader_and_full_pipe_drops(self):
        # 300 KB, while a pipe generally holds 64 KiB
        pipe = EventPipe()
        results: List[bool] = []

        def emit():
            for i in range(75):
                results.append(pipe.put(_message(i), timeout=0.001))

        start = monotonic()
        self._run(*(Thread(target=emit, daemon=True) for _ in range(4)))
        self.assertLess(monotonic() - start, 30)
        self.assertEqual(len(results), 300)
        self.assertIn(True, results)
        self.assertIn(False, results)
        return

    def test_no_reader_and_spawned_process(self):
        pipe = EventPipe()
        self._run(get_context('spawn').Process(
            target=_emit_from_process, args=(pipe, 80), daemon=True
        ))
        return

    def test_no_clients_but_listener_running(self):
        "Everything arrives when emitting way more than fits in the pipe"
        pipe = EventPipe()
        manager = MPWebSocketQueue(pipe)
        received: List[int] = []
        done = Event()
        total = 4 * 200 + 2 * 200

        def handle(message):
            received.append(message['data']['i'])
            if len(received) == total:
                done.set()
            if len(received) % 100 == 0:
                raise ValueError("The listener should survive this")

        with patch.object(manager, '_handle_emit', handle):
            manager.set_server(FakeServer())
            manager.initialize()

            sub_manager = MPWebSocketQueue(pipe, write_only=True)

            def emit():
                for i in range(200):
                    sub_manager._publish(_message(i))

            self._run(
                *(Thread(target=emit, daemon=True) for _ in range(4)),
                *(
                    get_context('spawn').Process(
                        target=_emit_from_process,
                        args=(pipe, 200), daemon=True
                    )
                    for _ in range(2)
                )
            )
            self.assertTrue(done.wait(20), f"{len(received)} of {total}")
        return

    def test_main_process_does_not_use_pipe(self):
        pipe = EventPipe()
        manager = MPWebSocketQueue(pipe)
        with patch.object(pipe, 'put') as put:
            manager._publish(_message(1))
        put.assert_not_called()
        return

    def test_too_large_event_is_dropped(self):
        self.assertFalse(EventPipe().put({'data': 'x' * 100_000}))
        return

    def test_invalid_lines_are_skipped(self):
        pipe = EventPipe()
        pipe._writer._send(b'nonsense\n[1]\n') # type: ignore
        pipe.put({'a': 1})
        self.assertEqual(next(pipe.listen()), {'a': 1})
        return

    def test_app_starts_listener(self):
        from backend.internals.server import Server, WebSocket
        Server()
        thread = WebSocket().client_manager.thread
        self.assertIsNotNone(thread)
        self.assertTrue(thread.is_alive()) # type: ignore
        return


class FakeServer:
    "The part of the socketio server that the manager needs"
    logger = getLogger('test')
    packet_class = Packet

    @staticmethod
    def start_background_task(target, *args, **kwargs):
        t = Thread(target=target, args=args, kwargs=kwargs, daemon=True)
        t.start()
        return t

    @staticmethod
    def sleep(seconds):
        return
