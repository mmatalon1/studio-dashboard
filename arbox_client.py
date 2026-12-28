"""Minimal client for the Arbox public API (v3).

Auth: the business API key (Arbox -> Settings -> Business Information), sent in the `apiKey` header.
The key is read from ARBOX_API_KEY in the project's .env file.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from typing import Any, Iterator

import requests
from dotenv import load_dotenv

BASE_URL = "https://arboxserver.arboxapp.com/api/public/v3"


class ArboxError(RuntimeError):
    pass


class ArboxClient:
    def __init__(self, api_key: str | None = None, timeout: float = 60):
        load_dotenv()
        self.api_key = api_key or os.environ.get("ARBOX_API_KEY")
        if not self.api_key:
            raise ArboxError("ARBOX_API_KEY is missing (put it in .env)")
        self.timeout = timeout
        self.requests_made = 0  # Arbox limits the number of requests, so runs report how many they used
        self.session = requests.Session()
        self.session.headers.update({"apiKey": self.api_key, "Accept": "application/json"})

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        return self._request("GET", path, params=params)

    def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        self.requests_made += 1
        r = self.session.request(method, f"{BASE_URL}/{path.lstrip('/')}", timeout=self.timeout, **kwargs)
        try:
            body = r.json()
        except ValueError:
            raise ArboxError(f"{r.status_code} non-JSON response from {path}: {r.text[:200]}")
        if r.status_code != 200:
            raise ArboxError(f"{r.status_code} from {path}: {body.get('error') or body.get('message')}")
        return body

    def get_all(self, path: str, params: dict[str, Any] | None = None) -> list[dict]:
        """Fetch every page (Arbox returns 200 rows per page)."""
        return list(self.iter_pages(path, params))

    def iter_pages(self, path: str, params: dict[str, Any] | None = None) -> Iterator[dict]:
        page = 1
        while True:
            body = self._get(path, {**(params or {}), "page": page})
            yield from body.get("data") or []
            pagination = (body.get("extra") or {}).get("pagination") or {}
            if not pagination.get("next_page_url"):
                return
            page += 1

    # --- convenience wrappers -------------------------------------------------

    def users(self) -> list[dict]:
        return self.get_all("users")

    def leads(self) -> list[dict]:
        return self.get_all("leads")

    def locations(self) -> list[dict]:
        return self.get_all("locations")

    def membership_types(self) -> list[dict]:
        return self.get_all("membershipTypes")

    def user_memberships(self) -> list[dict]:
        return self.get_all("users/memberships")

    def schedule(self, from_date: date, to_date: date) -> list[dict]:
        # Arbox limits the schedule to a 31-day range per request.
        return self._by_chunks("schedule", from_date, to_date, "from_date", "to_date", days=31)

    def tasks(self, from_date: date, to_date: date) -> list[dict]:
        """Tasks whose reminder falls in the range (open and done). Arbox allows 7 days per request."""
        return self._by_chunks("tasks", from_date, to_date, "from_date", "to_date", days=7)

    def task_types(self) -> list[dict]:
        return self.get_all("tasks/types")

    def create_task(self, *, location_id: int, task_type_id: int, reminder: datetime,
                    user_id: int | None = None, assigned_to: int | None = None,
                    description: str | None = None) -> int:
        """Creates a task and returns its id. Tasks can't be edited or marked done through the API."""
        body: dict[str, Any] = {
            "location_id": location_id,
            "task_type_id": task_type_id,
            "reminder": {"date": reminder.strftime("%Y-%m-%d"), "time": reminder.strftime("%H:%M")},
        }
        if user_id is not None:
            body["user_id"] = user_id
        if assigned_to is not None:
            body["assigned_to"] = assigned_to
        if description:
            body["description"] = description
        return self._request("POST", "tasks", json=body)["data"]["task_id"]

    def delete_task(self, task_id: int) -> None:
        self._request("DELETE", f"tasks/{task_id}")

    def report(self, name: str, from_date: date | None = None, to_date: date | None = None) -> list[dict]:
        """e.g. salesReport, bookingsReport, activeMembersReport, debtReport, entranceReport."""
        params = {}
        if from_date and to_date:
            params = {"fromDate": from_date.isoformat(), "toDate": to_date.isoformat()}
        return self.get_all(f"reports/{name}", params)

    def _by_chunks(self, path: str, start: date, end: date, from_key: str, to_key: str, days: int) -> list[dict]:
        rows: list[dict] = []
        cur = start
        while cur <= end:
            chunk_end = min(cur + timedelta(days=days - 1), end)
            rows += self.get_all(path, {from_key: cur.isoformat(), to_key: chunk_end.isoformat()})
            cur = chunk_end + timedelta(days=1)
        return rows
