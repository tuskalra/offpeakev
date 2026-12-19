from __future__ import annotations

from datetime import UTC, datetime

from .. import http


class HaSensorCar:
    def __init__(self, url: str, entity: str, token_env: str = "HA_TOKEN", allow_http: bool = True):
        http.check_url(url.rstrip("/"), allow_http)
        self.url, self.entity, self.token_env, self.allow_http = url.rstrip("/"), entity, token_env, allow_http

        self.read_at: datetime | None = None  # when the car last said it

    async def battery_percent(self) -> float | None:
        self.read_at = None
        try:
            tok = http.read_token(self.token_env)
            if not tok:
                return None
            data = await http.get_json(
                f"{self.url}/api/states/{self.entity}", {"Authorization": f"Bearer {tok}"}, allow_http=self.allow_http
            )
            v = float(data["state"])
            at = data.get("last_reported") or data.get("last_updated")
            self.read_at = datetime.fromisoformat(at) if at else None
            if self.read_at and self.read_at.tzinfo is None:
                self.read_at = self.read_at.replace(tzinfo=UTC)
        except (http.HttpError, KeyError, ValueError, TypeError):
            return None
        return v if 0 <= v <= 100 else None
