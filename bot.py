import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

TICKER_URL = "https://cdn-ind.testnet.deltaex.org/v2/tickers/BTCUSD"
REQUEST_TIMEOUT_SECONDS = 15


def fetch_btcusd_mark_price() -> tuple[float, dict]:
    req = urllib.request.Request(
        TICKER_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": "btcusd-telegram-bot/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        if response.status != 200:
            raise RuntimeError(f"Delta Exchange API returned HTTP {response.status}")
        payload = json.loads(response.read().decode("utf-8"))

    if not payload.get("success"):
        raise RuntimeError(f"Delta Exchange API returned unsuccessful payload: {payload}")

    result = payload.get("result") or {}
    raw_mark_price = result.get("mark_price")
    if raw_mark_price is None:
        raise KeyError("Missing 'mark_price' in Delta Exchange ticker response")

    return float(raw_mark_price), result


def send_telegram_message(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        resp_data = json.loads(response.read().decode("utf-8"))

    if not resp_data.get("ok"):
        raise RuntimeError(f"Telegram API error: {resp_data}")


def main() -> int:
    telegram_token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if not telegram_token:
        print("Error: TELEGRAM_TOKEN environment variable is not set.", file=sys.stderr)
        return 1
    if not telegram_chat_id:
        print("Error: TELEGRAM_CHAT_ID environment variable is not set.", file=sys.stderr)
        return 1

    try:
        mark_price, ticker = fetch_btcusd_mark_price()
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, RuntimeError) as exc:
        print(f"Failed to fetch BTCUSD mark price: {exc}", file=sys.stderr)
        return 1

    timestamp_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    spot_price = ticker.get("spot_price")
    change_24h = ticker.get("mark_change_24h")

    lines = [
        "BTCUSD Mark Price Update (Delta Testnet)",
        f"Mark Price: ${mark_price:,.2f}",
    ]
    if spot_price is not None:
        try:
            lines.append(f"Spot Price: ${float(spot_price):,.2f}")
        except (TypeError, ValueError):
            pass
    if change_24h is not None:
        try:
            lines.append(f"24h Change: {float(change_24h):+.2f}%")
        except (TypeError, ValueError):
            pass
    lines.append(f"Time: {timestamp_utc}")

    message = "\n".join(lines)

    try:
        send_telegram_message(telegram_token, telegram_chat_id, message)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        print(f"Telegram HTTP {exc.code} error: {err_body}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError) as exc:
        print(f"Failed to send Telegram message: {exc}", file=sys.stderr)
        return 1

    print(f"Sent BTCUSD mark price (${mark_price:,.2f}) to Telegram chat {telegram_chat_id}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
