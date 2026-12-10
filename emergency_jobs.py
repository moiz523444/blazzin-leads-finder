"""
Background Website Emergency scans: re-check the websites of saved business leads and keep the ones that are
broken right now (see harvester/site_health.py). Runs separately from the map and trademark scans.
"""
import asyncio
import time
from collections import deque
from datetime import datetime
from typing import Dict, Optional

import database as db
from harvester import site_health

CONCURRENCY = 8
RECHECK_DAYS = 7          # a website checked in the last week is not checked again
MAX_SECONDS = 3 * 60 * 60


class EmergencyJob:
    def __init__(self, limit: int, country: str):
        self.id = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.limit = limit
        self.country = country
        self.total = 0
        self.checked = 0
        self.hot = 0
        self.verify = 0
        self.state = "running"  # running | done | stopped | timeout | error
        self.message = ""
        self.started = time.time()
        self.finished: Optional[float] = None
        self.stop_requested = False
        self._log = deque(maxlen=300)
        self._seq = 0

    def log(self, text: str, kind: str = "normal"):
        self._seq += 1
        self._log.append({"seq": self._seq, "text": f"[EM] {text}", "kind": kind})

    def status(self, since: int = 0) -> Dict:
        end = self.finished or time.time()
        elapsed = end - self.started
        eta = int(elapsed / self.checked * (self.total - self.checked)) if self.checked and self.state == "running" else 0
        return {"scan_id": self.id, "state": self.state, "checked": self.checked, "total": self.total,
                "hot": self.hot, "verify": self.verify, "elapsed": int(elapsed), "eta_seconds": eta,
                "message": self.message, "totals": db.emergency_counts(),
                "log": [e for e in self._log if e["seq"] > since]}


_current: Optional[EmergencyJob] = None


def current_job() -> Optional[EmergencyJob]:
    return _current


def start_job(limit: int, country: str) -> EmergencyJob:
    global _current
    if _current and _current.state == "running":
        return _current
    _current = EmergencyJob(limit, country)
    asyncio.get_running_loop().create_task(_run(_current))
    return _current


async def _run(job: EmergencyJob):
    try:
        todo = db.emergency_candidates(job.country, RECHECK_DAYS)[:job.limit]
        job.total = len(todo)
        where = "all countries" if job.country.upper() == "ALL" else job.country.upper()
        job.log(f"Started: checking {job.total} saved business websites ({where}). Every problem is re-checked "
                f"{site_health.RECHECK_DELAY}s later before it is reported.", "info")
        if not todo:
            job.message = f"Every saved website in {where} was already checked in the last {RECHECK_DAYS} days."
        sem = asyncio.Semaphore(CONCURRENCY)

        async def one(lead):
            if job.stop_requested or time.time() - job.started > MAX_SECONDS:
                return
            async with sem:
                if job.stop_requested or time.time() - job.started > MAX_SECONDS:
                    return
                try:
                    res = await site_health.check_site(lead["website"], lead["business_name"])
                except Exception as e:
                    res = {"status": "inconclusive", "issues": [], "url": lead["website"], "note": type(e).__name__}
                db.save_site_health(lead["id"], res, job.id)
                job.checked += 1
                if res["status"] == "emergency":
                    hot = res["tier"] == "hot"
                    job.hot += hot
                    job.verify += not hot
                    job.log(f"{'🔥 HOT' if hot else '⚠️ VERIFY'} {lead['business_name'][:45]} ({lead['country']}) - "
                            f"{res['issues'][0]['title']} - {lead['website'][:50]}", "success" if hot else "warn")

        await asyncio.gather(*(one(lead) for lead in todo))
        if job.stop_requested:
            job.state = "stopped"
        elif time.time() - job.started > MAX_SECONDS:
            job.state, job.message = "timeout", f"Stopped at the {MAX_SECONDS // 3600}-hour safety limit - run again to continue."
        else:
            job.state = "done"
    except Exception as e:
        job.state, job.message = "error", f"{type(e).__name__}: {e}"
        job.log(f"Error: {job.message}", "warn")
    finally:
        job.finished = time.time()
        mins, secs = divmod(int(job.finished - job.started), 60)
        job.log(f"Finished ({job.state}): {job.checked} websites checked in {mins}m {secs}s - "
                f"{job.hot} HOT, {job.verify} VERIFY. {job.message}".strip(), "success" if job.hot else "warn")
