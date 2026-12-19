import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

BASE_URL = "https://api.india.delta.exchange"

# Multi-timeframe setup: 1H trend direction + 15m entry signal
TREND_RESOLUTION = "1h"
TREND_SECONDS = 60 * 60
ENTRY_RESOLUTION = "15m"
ENTRY_SECONDS = 15 * 60
CANDLE_COUNT = 120

EMA_FAST_PERIOD = 9
EMA_SLOW_PERIOD = 21
EMA_TREND_PERIOD = 50
RSI_PERIOD = 14
ATR_PERIOD = 14
VOLUME_AVG_PERIOD = 20
SL_ATR_MULTIPLIER = 1.5
TP_ATR_MULTIPLIER = 3.0  # 1:2 Risk-to-Reward
IST = timezone(timedelta(hours=5, minutes=30))
TELEGRAM_MAX_LENGTH = 3800

# Top 14 high-liquidity major perpetual futures on Delta Exchange India
ASSETS = [
    "BTCUSD",
    "ETHUSD",
    "SOLUSD",
    "XRPUSD",
    "AAVEUSD",
    "UNIUSD",
    "LTCUSD",
    "DOGEUSD",
    "LINKUSD",
    "BNBUSD",
    "DOTUSD",
    "AVAXUSD",
    "ADAUSD",
    "NEARUSD",
]

REQUEST_TIMEOUT_SECONDS = 20
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 2
RETRYABLE_STATUS_CODES = (429, 500, 502, 503, 504)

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


def is_truthy(raw: str) -> bool:
    return clean_env_value(raw).lower() in ("1", "true", "yes", "on")


def format_usd(price: float) -> str:
    if abs(price) < 0.2:
        return f"${price:,.5f}"
    if abs(price) < 10:
        return f"${price:,.4f}"
    return f"${price:,.2f}"


def http_get_json(
    session: requests.Session, url: str, params: dict | None = None
) -> dict:
    headers = {"Accept": "application/json", "User-Agent": BROWSER_USER_AGENT}
    last_error: Exception | None = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(
                url,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if resp.status_code in RETRYABLE_STATUS_CODES:
                last_error = RuntimeError(f"HTTP {resp.status_code} from {url}")
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                    continue
                resp.raise_for_status()

            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or not payload.get("success"):
                raise RuntimeError(f"Delta API returned unsuccessful payload: {payload}")
            return payload

        except requests.HTTPError as exc:
            # Non-retryable 4xx HTTP errors should fail immediately
            last_error = exc
            raise
        except (requests.ConnectionError, requests.Timeout, ValueError) as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise

    assert last_error is not None
    raise last_error


def fetch_mark_price(session: requests.Session, symbol: str) -> float:
    payload = http_get_json(session, f"{BASE_URL}/v2/tickers/{symbol}")
    result = payload.get("result") or {}
    mark = float(result["mark_price"])
    if mark <= 0:
        raise ValueError(f"Invalid mark_price ({mark}) for {symbol}")
    return mark


def fetch_closed_candles(
    session: requests.Session,
    symbol: str,
    resolution: str,
    resolution_seconds: int,
    now_ts: int,
) -> list[dict]:
    start_ts = now_ts - ((CANDLE_COUNT + 15) * resolution_seconds)
    payload = http_get_json(
        session,
        f"{BASE_URL}/v2/history/candles",
        params={
            "resolution": resolution,
            "symbol": symbol,
            "start": start_ts,
            "end": now_ts,
        },
    )
    raw = payload.get("result") or []

    # Deduplicate by candle timestamp and keep only fully closed candles
    by_time: dict[int, dict] = {}
    for candle in raw:
        ts = int(candle["time"])
        if ts + resolution_seconds <= now_ts:
            by_time[ts] = candle

    closed = [by_time[ts] for ts in sorted(by_time)]
    min_needed = max(EMA_TREND_PERIOD + 2, RSI_PERIOD + 2, ATR_PERIOD + 2, VOLUME_AVG_PERIOD + 2)
    if len(closed) < min_needed:
        raise RuntimeError(
            f"Not enough closed {resolution} candles for {symbol} ({len(closed)} < {min_needed})"
        )
    return closed[-CANDLE_COUNT:]


def calculate_ema_series(closes: list[float], period: int) -> list[float]:
    if len(closes) < period:
        raise ValueError(f"Need at least {period} closes for EMA({period}), got {len(closes)}")
    multiplier = 2.0 / (period + 1)
    sma = sum(closes[:period]) / period
    values = [sma]
    for price in closes[period:]:
        values.append((price - values[-1]) * multiplier + values[-1])
    return ([sma] * (period - 1)) + values


def calculate_rsi(closes: list[float], period: int = RSI_PERIOD) -> float:
    if len(closes) <= period:
        raise ValueError(f"Need more than {period} closes for RSI({period}), got {len(closes)}")

    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_gain == 0.0 and avg_loss == 0.0:
        return 50.0
    if avg_loss == 0.0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calculate_atr(candles: list[dict], period: int = ATR_PERIOD) -> float:
    if len(candles) <= period:
        raise ValueError(f"Need more than {period} candles for ATR({period}), got {len(candles)}")

    true_ranges: list[float] = []
    for i in range(1, len(candles)):
        high = float(candles[i]["high"])
        low = float(candles[i]["low"])
        prev_close = float(candles[i - 1]["close"])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        true_ranges.append(tr)

    atr = sum(true_ranges[:period]) / period
    for tr in true_ranges[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def determine_htf_trend(session: requests.Session, symbol: str, now_ts: int) -> str:
    candles_1h = fetch_closed_candles(session, symbol, TREND_RESOLUTION, TREND_SECONDS, now_ts)
    closes_1h = [float(c["close"]) for c in candles_1h]
    ema21_1h = calculate_ema_series(closes_1h, EMA_SLOW_PERIOD)[-1]
    ema50_1h = calculate_ema_series(closes_1h, EMA_TREND_PERIOD)[-1]
    last_close_1h = closes_1h[-1]

    if last_close_1h > ema50_1h and ema21_1h > ema50_1h:
        return "UPTREND"
    if last_close_1h < ema50_1h and ema21_1h < ema50_1h:
        return "DOWNTREND"
    return "MIXED"


def split_message(text: str, max_length: int = TELEGRAM_MAX_LENGTH) -> list[str]:
    if len(text) <= max_length:
        return [text]

    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= max_length:
            current = candidate
        else:
            if current:
                chunks.append(current)
            if len(block) <= max_length:
                current = block
            else:
                # Fallback hard split if a single block exceeds max_length
                for i in range(0, len(block), max_length):
                    chunks.append(block[i : i + max_length])
                current = ""
    if current:
        chunks.append(current)
    return chunks


def _send_telegram_chunk(
    session: requests.Session, token: str, chat_id: str, text: str
) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text}

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.post(
                url,
                json=payload,
                headers={"User-Agent": BROWSER_USER_AGENT},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if resp.status_code in RETRYABLE_STATUS_CODES and attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue

            if not resp.ok:
                err_body = resp.text[:500].replace(token, "***")
                hint = ""
                if resp.status_code == 400 and "chat not found" in err_body.lower():
                    hint = (
                        " (Hint: open your bot in Telegram and send /start first, or verify "
                        "TELEGRAM_CHAT_ID includes '-' / '-100' for groups/channels.)"
                    )
                elif resp.status_code in (401, 404):
                    hint = " (Hint: verify TELEGRAM_TOKEN from @BotFather is valid.)"
                elif resp.status_code == 403:
                    hint = " (Hint: bot was blocked or lacks permission to post.)"
                raise RuntimeError(f"Telegram HTTP {resp.status_code} error: {err_body}{hint}")

            resp_data = resp.json()
            if not resp_data.get("ok"):
                raise RuntimeError(f"Telegram API error: {str(resp_data).replace(token, '***')}")
            return
        except (requests.ConnectionError, requests.Timeout, ValueError) as exc:
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            safe_err = str(exc).replace(token, "***")
            raise RuntimeError(f"Telegram network error: {safe_err}") from None


def send_telegram_message(
    session: requests.Session, token: str, chat_id: str, text: str
) -> None:
    for chunk in split_message(text):
        _send_telegram_chunk(session, token, chat_id, chunk)


def analyze_asset(
    session: requests.Session, symbol: str, now_ts: int
) -> tuple[str | None, str, int]:
    mark_price = fetch_mark_price(session, symbol)
    htf_trend = determine_htf_trend(session, symbol, now_ts)
    candles_15m = fetch_closed_candles(session, symbol, ENTRY_RESOLUTION, ENTRY_SECONDS, now_ts)
    last_close_ts = int(candles_15m[-1]["time"]) + ENTRY_SECONDS

    closes = [float(c["close"]) for c in candles_15m]
    volumes = [float(c.get("volume") or 0.0) for c in candles_15m]

    ema9 = calculate_ema_series(closes, EMA_FAST_PERIOD)
    ema21 = calculate_ema_series(closes, EMA_SLOW_PERIOD)
    rsi = calculate_rsi(closes, RSI_PERIOD)
    atr = calculate_atr(candles_15m, ATR_PERIOD)

    avg_vol = sum(volumes[-(VOLUME_AVG_PERIOD + 1) : -1]) / VOLUME_AVG_PERIOD
    vol_ratio = (volumes[-1] / avg_vol) if avg_vol > 0 else 0.0

    crossed_above = ema9[-2] <= ema21[-2] and ema9[-1] > ema21[-1]
    crossed_below = ema9[-2] >= ema21[-2] and ema9[-1] < ema21[-1]

    summary_line = f"{symbol}: {format_usd(mark_price)} | 1H {htf_trend} | RSI {rsi:.0f}"

    if crossed_above and atr > 0:
        reasons = []
        if htf_trend != "UPTREND":
            reasons.append(f"1H {htf_trend}")
        if not (50.0 <= rsi <= 68.0):
            reasons.append(f"RSI {rsi:.1f}")
        if vol_ratio < 1.0:
            reasons.append(f"Vol {vol_ratio:.1f}x")
        strength = "STRONG" if not reasons else f"WEAK: {', '.join(reasons)}"
        sl = max(mark_price - (SL_ATR_MULTIPLIER * atr), 0.0)
        tp = mark_price + (TP_ATR_MULTIPLIER * atr)
        signal_block = "\n".join(
            [
                f"BUY — {symbol} [{strength}]",
                f"Entry: {format_usd(mark_price)}",
                f"SL: {format_usd(sl)} | TP: {format_usd(tp)} (1:2)",
                f"1H: {htf_trend} | RSI: {rsi:.1f} | Vol: {vol_ratio:.1f}x",
            ]
        )
        return signal_block, summary_line, last_close_ts

    if crossed_below and atr > 0:
        reasons = []
        if htf_trend != "DOWNTREND":
            reasons.append(f"1H {htf_trend}")
        if not (32.0 <= rsi <= 50.0):
            reasons.append(f"RSI {rsi:.1f}")
        if vol_ratio < 1.0:
            reasons.append(f"Vol {vol_ratio:.1f}x")
        strength = "STRONG" if not reasons else f"WEAK: {', '.join(reasons)}"
        sl = mark_price + (SL_ATR_MULTIPLIER * atr)
        tp = max(mark_price - (TP_ATR_MULTIPLIER * atr), 0.0)
        signal_block = "\n".join(
            [
                f"SELL — {symbol} [{strength}]",
                f"Entry: {format_usd(mark_price)}",
                f"SL: {format_usd(sl)} | TP: {format_usd(tp)} (1:2)",
                f"1H: {htf_trend} | RSI: {rsi:.1f} | Vol: {vol_ratio:.1f}x",
            ]
        )
        return signal_block, summary_line, last_close_ts

    return None, summary_line, last_close_ts


def main() -> int:
    telegram_token = normalize_telegram_token(os.environ.get("TELEGRAM_TOKEN", ""))
    telegram_chat_id = clean_env_value(os.environ.get("TELEGRAM_CHAT_ID", ""))
    only_alerts = is_truthy(os.environ.get("ONLY_ALERTS", "true"))

    if not telegram_token or not telegram_chat_id:
        print(
            "Error: TELEGRAM_TOKEN and TELEGRAM_CHAT_ID environment variables are required.",
            file=sys.stderr,
        )
        return 1

    now_ts = int(time.time())
    signal_blocks: list[str] = []
    summary_lines: list[str] = []
    candle_close_ts: int | None = None
    error_count = 0

    with requests.Session() as session:
        for symbol in ASSETS:
            try:
                signal_block, summary_line, close_ts = analyze_asset(session, symbol, now_ts)
                if signal_block:
                    signal_blocks.append(signal_block)
                summary_lines.append(summary_line)
                if candle_close_ts is None or close_ts > candle_close_ts:
                    candle_close_ts = close_ts
            except Exception as exc:
                error_count += 1
                err_line = f"{symbol}: Error ({exc})"
                summary_lines.append(err_line)
                print(err_line, file=sys.stderr)

        if error_count > 0:
            print(
                f"Warning: {error_count}/{len(ASSETS)} asset(s) failed during scan.",
                file=sys.stderr,
            )

        run_ist = datetime.fromtimestamp(now_ts, IST).strftime("%Y-%m-%d %H:%M IST")
        candle_label = (
            datetime.fromtimestamp(candle_close_ts, IST).strftime("%Y-%m-%d %H:%M IST")
            if candle_close_ts is not None
            else "N/A"
        )

        if signal_blocks:
            message = "\n".join(
                [
                    "DIRECT FUTURES SIGNALS (1H + 15m)",
                    f"Candle Closed: {candle_label} | Checked: {run_ist}",
                    "",
                    "\n\n".join(signal_blocks),
                ]
            )
        else:
            if only_alerts:
                print("No BUY/SELL signal on this candle (ONLY_ALERTS=true). Skipping Telegram.")
                print("\n".join(summary_lines))
                return 1 if error_count == len(ASSETS) else 0

            message = "\n".join(
                [
                    "No BUY/SELL Signal (1H + 15m Scan)",
                    f"Candle Closed: {candle_label} | Checked: {run_ist}",
                    "",
                    "\n".join(summary_lines),
                ]
            )

        try:
            send_telegram_message(session, telegram_token, telegram_chat_id, message)
        except Exception as exc:
            safe_err = str(exc).replace(telegram_token, "***")
            print(f"Failed to send Telegram message: {safe_err}", file=sys.stderr)
            return 1

    print(message)
    return 1 if error_count == len(ASSETS) else 0


if __name__ == "__main__":
    sys.exit(main())
