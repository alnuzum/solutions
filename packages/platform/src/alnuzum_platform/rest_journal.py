"""The journal of requests to the REST of Bitrix24 portals (table ``bitrix24_requests``).

The Bitrix24 Market asks a solution that calls the REST from a server to keep the log of its requests and
answers for at least 3 days; a container's log goes with every deploy, so this one is in the database. It
holds the outline of a request (when, which portal, which method, how it ended, how long it took) and never
what was in it: parameters and answers are the customer's data, and the token travels among the parameters.

A call to a CRM does not wait for the journal: ``record`` puts a row in memory, ``run`` writes the rows once a
second. While the database does not take them they wait, ``KEPT`` at most.

A removal of the application from a portal leaves its rows here: they go by their age (``KEEP``), and the
privacy policy says so. That is why the table names no connection: ``ConnectionStore`` empties every table
that does.
"""

import asyncio
import logging
from collections import deque
from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import Any

from sqlalchemy import delete, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alnuzum_crm.bitrix24 import RestRequest
from alnuzum_platform.models import Bitrix24Request

log = logging.getLogger("alnuzum_platform.rest_journal")

KEEP = timedelta(days=7)
KEPT = 5000  # rows waiting in memory
CHUNK = 500  # rows of one insert
EVERY = 1.0  # seconds between two writes
WRITE_TIMEOUT = 10.0


class RestJournal:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions
        self._rows: deque[dict[str, Any]] = deque()
        self._lock = asyncio.Lock()
        self.lost = 0

    def record(self, r: RestRequest) -> None:
        if len(self._rows) >= KEPT:
            self.lost += 1
            return
        # cut to the columns: one row that does not fit would hold up all the rest
        self._rows.append(
            {
                "at": r.at,
                "portal": r.portal[:255],
                "method": r.method[:120],
                "status": r.status,
                "error": r.error[:60] if r.error else None,
                "ms": r.ms,
                "nested": r.nested or None,
            }
        )

    async def flush(self) -> None:
        """Write what waits. A write that failed leaves its rows waiting."""
        async with self._lock:
            while self._rows:
                chunk = list(islice(self._rows, CHUNK))
                async with asyncio.timeout(WRITE_TIMEOUT), self._sessions.begin() as session:
                    await session.execute(insert(Bitrix24Request), chunk)
                for _ in chunk:
                    self._rows.popleft()

    async def run(self) -> None:
        failing = False
        while True:
            await asyncio.sleep(EVERY)
            try:
                await self.flush()
            except Exception as exc:  # the class alone: the text of a database error quotes the rows
                if not failing:
                    log.warning("bitrix24 journal: not written, rows wait (%s)", type(exc).__name__)
                failing = True
                continue
            if self.lost:
                log.warning("bitrix24 journal: %d row(s) lost while the database was away", self.lost)
                self.lost = 0
            failing = False

    async def close(self) -> None:
        """The last rows of a process that stops."""
        try:
            await self.flush()
        except Exception as exc:
            log.warning("bitrix24 journal: %d row(s) lost (%s)", len(self._rows), type(exc).__name__)

    async def purge(self) -> int:
        """Delete the rows older than ``KEEP``."""
        async with self._sessions.begin() as session:
            done = await session.execute(
                delete(Bitrix24Request).where(Bitrix24Request.at < datetime.now(UTC) - KEEP)
            )
            return int(getattr(done, "rowcount", 0) or 0)
