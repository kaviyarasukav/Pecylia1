import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

TICKER_URL = "https://cdn-ind.testnet.deltaex.org/v2/tickers/BTCUSD"
REQUEST_TIMEOUT_SECONDS = 20
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 2

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def clean_env_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1].strip()
    return value


def normalize_telegram_token(raw_token: str) -> str:
    token = clean_env_value(raw_token)
    if token.startswith("bot") and ":" in token:
        bot_id = token[3:].split(":", 1)[0]
        if bot_id.isdigit():
            token = token[3:]
    return token


def fetch_btcusd_mark_price() -> tuple[float, dict]:
    last_error: Exception | None = None

    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(
            TICKER_URL,
            headers={
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "User-Agent": BROWSER_USER_AGENT,
            },
            method="GET",
        )
        try:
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

        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
            last_error = RuntimeError(f"HTTP {exc.code} from Delta Exchange API: {err_body}")
            if exc.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise last_error from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise

    assert last_error is not None
    raise last_error


def send_telegram_message(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
        }
    ).encode("utf-8")

    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": BROWSER_USER_AGENT,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                resp_data = json.loads(response.read().decode("utf-8"))

            if not resp_data.get("ok"):
                raise RuntimeError(f"Telegram API error: {resp_data}")
            return

        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue

            hint = ""
            if exc.code == 400 and "chat not found" in err_body.lower():
                hint = (
                    " (Hint: open your bot in Telegram and send /start first, or verify "
                    "TELEGRAM_CHAT_ID includes '-' / '-100' for groups/channels.)"
                )
            elif exc.code in (401, 404):
                hint = " (Hint: verify TELEGRAM_TOKEN from @BotFather is valid and not revoked.)"
            elif exc.code == 403:
                hint = (
                    " (Hint: the bot was blocked or does not have permission to post in this chat.)"
                )
            raise RuntimeError(f"Telegram HTTP {exc.code} error: {err_body}{hint}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise RuntimeError(f"Telegram network error: {exc}") from exc


def main() -> int:
    telegram_token = normalize_telegram_token(os.environ.get("TELEGRAM_TOKEN", ""))
    telegram_chat_id = clean_env_value(os.environ.get("TELEGRAM_CHAT_ID", ""))

    if not telegram_token:
        print(
            "Error: TELEGRAM_TOKEN environment variable is not set or empty. "
            "Add it under GitHub Settings -> Secrets and variables -> Actions -> Repository secrets.",
            file=sys.stderr,
        )
        return 1
    if not telegram_chat_id:
        print(
            "Error: TELEGRAM_CHAT_ID environment variable is not set or empty. "
            "Add it under GitHub Settings -> Secrets and variables -> Actions -> Repository secrets.",
            file=sys.stderr,
        )
        return 1

    try:
        mark_price, ticker = fetch_btcusd_mark_price()
    except Exception as exc:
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
    except Exception as exc:
        print(f"Failed to send Telegram message: {exc}", file=sys.stderr)
        return 1

    print(f"Sent BTCUSD mark price (${mark_price:,.2f}) to Telegram chat {telegram_chat_id}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
