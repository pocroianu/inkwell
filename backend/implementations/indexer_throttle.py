# -*- coding: utf-8 -*-

"""
Keeping the amount of requests to indexers low, across all searches
"""

from asyncio import sleep
from threading import Lock
from time import monotonic
from typing import Dict, Tuple, Union

from backend.base.logging import LOGGER

QUERY_CACHE_TIME = 120.0 # seconds
"How long the response to a query is reused for identical queries"

QUERY_CACHE_SIZE = 64
"The maximum amount of responses to remember"


class _IndexerThrottle:
    """
    Every search runs in its own thread and event loop, so everything in here
    is shared process-wide and thread-safe.
    """

    def __init__(self) -> None:
        self.__lock = Lock()
        self.__next_slot: Dict[int, float] = {}
        self.__paused_until: Dict[int, float] = {}
        self.__cache: Dict[Tuple[str, ...], Tuple[float, str]] = {}
        return

    # region Pausing
    def pause(self, indexer_id: int, seconds: float) -> None:
        """Don't make any requests to the indexer for a while.

        Args:
            indexer_id (int): The ID of the indexer.
            seconds (float): For how long.
        """
        LOGGER.warning(
            "Indexer %d wants less requests, so pausing it for %d seconds",
            indexer_id, seconds
        )
        with self.__lock:
            self.__paused_until[indexer_id] = max(
                self.__paused_until.get(indexer_id, 0.0),
                monotonic() + seconds
            )
        return

    def is_paused(self, indexer_id: int) -> bool:
        """Check whether no requests should be made to the indexer.

        Args:
            indexer_id (int): The ID of the indexer.

        Returns:
            bool: Whether it's paused.
        """
        with self.__lock:
            return self.__paused_until.get(indexer_id, 0.0) > monotonic()

    # region Interval
    def _reserve(self, indexer_id: int, interval: float) -> float:
        """Reserve the first available moment to make a request.

        Args:
            indexer_id (int): The ID of the indexer.
            interval (float): The minimum seconds between two requests.

        Returns:
            float: The amount of seconds until that moment.
        """
        with self.__lock:
            now = monotonic()
            slot = max(now, self.__next_slot.get(indexer_id, 0.0))
            self.__next_slot[indexer_id] = slot + interval
            return slot - now

    async def wait_for_turn(self, indexer_id: int, interval: float) -> bool:
        """Wait until it's allowed to make a request to the indexer.

        Args:
            indexer_id (int): The ID of the indexer.
            interval (float): The minimum seconds between two requests.

        Returns:
            bool: Whether the request can be made. `False` means that the
                indexer is paused.
        """
        if self.is_paused(indexer_id):
            return False

        wait_time = self._reserve(indexer_id, interval)
        if wait_time > 0:
            await sleep(wait_time)

        # Could've been paused by another search while waiting
        return not self.is_paused(indexer_id)

    # region Cache
    def get_cached(self, key: Tuple[str, ...]) -> Union[str, None]:
        """Get the response to an identical query that was just made.

        Args:
            key (Tuple[str, ...]): Everything that identifies the query.

        Returns:
            Union[str, None]: The response, if there is one.
        """
        with self.__lock:
            entry = self.__cache.get(key)
        if entry is None or entry[0] <= monotonic():
            return None
        return entry[1]

    def cache(self, key: Tuple[str, ...], response: str) -> None:
        """Remember the response to a query for a short time.

        Args:
            key (Tuple[str, ...]): Everything that identifies the query.
            response (str): The response.
        """
        now = monotonic()
        with self.__lock:
            self.__cache.pop(key, None)
            self.__cache = {
                k: v
                for k, v in self.__cache.items()
                if v[0] > now
            }
            while len(self.__cache) >= QUERY_CACHE_SIZE:
                del self.__cache[next(iter(self.__cache))]
            self.__cache[key] = (now + QUERY_CACHE_TIME, response)
        return

    def reset(self) -> None:
        "Forget everything"
        with self.__lock:
            self.__next_slot.clear()
            self.__paused_until.clear()
            self.__cache.clear()
        return


indexer_throttle = _IndexerThrottle()
