"""SlackとDiscordへの通知(どちらもWebhook)。

売れるたびに通知すると数が多くなりすぎるので、人の対応が必要なことだけを知らせる。
"""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import Callable

from .retry import call_with_retry, describe_error

log = logging.getLogger(__name__)

DISCORD_LIMIT = 1900  # Discordは1通2,000文字まで
USER_AGENT = "ec-stock-sync/1.0"
ITEMS_SHOWN = 10


def _section(lines: list[str], title: str, items: list[str]) -> None:
    if not items:
        return
    lines.append(f"{title} {len(items)}件")
    lines.extend(f"・{item}" for item in items[:ITEMS_SHOWN])
    if len(items) > ITEMS_SHOWN:
        lines.append(f"…ほか {len(items) - ITEMS_SHOWN}件")


def build_message(
    now: str,
    *,
    oversold: list[str] = (),
    double_added: list[str] = (),
    unregistered: list[str] = (),
    failed: list[str] = (),
    stopped: str = "",
    site_url: str = "",
) -> str | None:
    """通知文を作る。知らせることがなければ None(通知しない)。"""
    if not (oversold or double_added or unregistered or failed or stopped):
        return None
    lines = [f"【在庫の同期】{now}"]
    if stopped:
        lines.append(f"⛔ 同期を止めました: {stopped}")
    _section(lines, "⚠ 売り越しの可能性", list(oversold))
    _section(lines, "⚠ 入荷の二重入力の可能性", list(double_added))
    _section(lines, "✕ 同期できなかった在庫", list(failed))
    _section(lines, "□ 登録されていない商品", list(unregistered))
    if site_url:
        lines.append(f"画面: {site_url}")
    return "\n".join(lines)


def http_post_json(url: str, payload: dict, timeout: float = 15.0) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout):
        pass


def send(
    text: str,
    *,
    slack_url: str = "",
    discord_url: str = "",
    post_json: Callable[[str, dict], None] = http_post_json,
    sleep: Callable[[float], None] | None = None,
) -> list[str]:
    """登録されている宛先すべてに送る。送れなかった宛先の名前を返す。"""
    targets = []
    if slack_url:
        targets.append(("Slack", slack_url, {"text": text}))
    if discord_url:
        content = text if len(text) <= DISCORD_LIMIT else text[:DISCORD_LIMIT] + "\n…(以下省略)"
        targets.append(("Discord", discord_url, {"content": content}))
    if not targets:
        log.info("通知先が未登録のため、通知は送りません")
        return []

    retry_options = {"sleep": sleep} if sleep else {}
    failed: list[str] = []
    for name, url, payload in targets:
        try:
            call_with_retry(lambda: post_json(url, payload), **retry_options)
            log.info("%s に通知しました", name)
        except Exception as error:  # noqa: BLE001 - 通知の失敗で全体を止めない
            log.error("%s への通知に失敗しました(%s)", name, describe_error(error))
            failed.append(name)
    return failed
