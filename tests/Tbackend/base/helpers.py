# -*- coding: utf-8 -*-

import unittest
from typing import Dict, List
from unittest.mock import patch

from backend.base.helpers import PortablePool, get_max_processes

MB = 1024 ** 2


class amount_of_processes(unittest.TestCase):
    def get(self, cpus: int, limits: Dict[str, str]) -> int:
        def read(*path: str) -> List[str]:
            return limits.get('/'.join(path), '').split()

        with patch('backend.base.helpers.cpu_count', return_value=cpus), \
                patch('backend.base.helpers._read_cgroup_values', read):
            return get_max_processes()

    def test_limits(self):
        for cpus, limits, expected in (
            (64, {}, 3),
            (2, {}, 2),
            (64, {'cpu.max': 'max 100000', 'memory.max': 'max'}, 3),
            # The one in the compose file
            (64, {'memory.max': str(512 * MB)}, 3),
            (64, {'memory.max': str(384 * MB)}, 2),
            (64, {'memory.max': str(64 * MB)}, 1),
            (64, {'memory/memory.limit_in_bytes': str(384 * MB)}, 2),
            (64, {'cpu.max': '150000 100000'}, 2),
            (64, {'cpu.max': '50000 100000'}, 1)
        ):
            with self.subTest(cpus=cpus, limits=limits):
                self.assertEqual(self.get(cpus, limits), expected)

    def test_pool(self):
        with patch(
            'backend.base.helpers.get_max_processes', return_value=3
        ), patch(
            'backend.base.helpers.Pool.__init__', return_value=None
        ) as init, patch('backend.internals.server.WebSocket'):
            for requested, expected in ((None, 3), (100, 3), (2, 2)):
                PortablePool.__init__(
                    PortablePool.__new__(PortablePool), requested
                )
                self.assertEqual(init.call_args.kwargs['processes'], expected)


if __name__ == '__main__':
    unittest.main()
