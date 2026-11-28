"""店舗のAPIを呼ぶための、小さな通信の部品。"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

USER_AGENT = "ec-stock-sync/1.0"


@dataclass(frozen=True)
class Response:
    status: int
    data: dict


def request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
    form: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> Response:
    """APIを1回呼ぶ。4xx の応答も例外にせず、内容(エラーの理由)を返す。5xx と 429 は例外にしてやり直す。"""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    body = None
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None:
        body = urllib.parse.urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return Response(response.status, _parse(response.read()))
    except urllib.error.HTTPError as error:
        if error.code == 429 or error.code >= 500:
            raise
        return Response(error.code, _parse(error.read()))


def _parse(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {"data": data}
