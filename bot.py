import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

BASE_URL = "https://api.india.delta.exchange"
USD_TO_INR_RATE = 85.0  # Delta Exchange India fixed conversion rate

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

# Top 3 most liquid major perpetuals on Delta Exchange India under Rs. 100 per contract
ASSETS = ["XRPUSD", "DOTUSD", "ADAUSD"]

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


def is_truthy(raw: str) -> bool:
    return clean_env_value(raw).lower() in ("1", "true", "yes", "on")


def format_usd(price: float) -> str:
    if abs(price) < 10:
        return f"${price:,.4f}"
    return f"${price:,.2f}"


def http_get_json(url: str, params: dict | None = None) -> dict:
    headers = {"Accept": "application/json", "User-Agent": BROWSER_USER_AGENT}
    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(
                url,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            resp.raise_for_status()
            payload = resp.json()
            if not payload.get("success"):
                raise RuntimeError(f"Delta API returned unsuccessful payload: {payload}")
            return payload
        except (requests.RequestException, ValueError, RuntimeError) as exc:
            last_error = exc
            if attempt < MAX_RETRIES and isinstance(exc, requests.RequestException):
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise
    assert last_error is not None
    raise last_error


def fetch_contract_values() -> dict[str, float]:
    target = set(ASSETS)
    try:
        payload = http_get_json(
            f"{BASE_URL}/v2/products",
            params={"contract_types": "perpetual_futures", "states": "live"},
        )
        products = payload.get("result") or []
        return {
            p["symbol"]: float(p.get("contract_value") or 1.0)
            for p in products
            if p.get("symbol") in target
        }
    except Exception:
        return {symbol: 1.0 for symbol in target}


def fetch_mark_price(symbol: str) -> float:
    payload = http_get_json(f"{BASE_URL}/v2/tickers/{symbol}")
    result = payload.get("result") or {}
    return float(result["mark_price"])


def fetch_closed_candles(
    symbol: str, resolution: str, resolution_seconds: int, now_ts: int
) -> list[dict]:
    start_ts = now_ts - ((CANDLE_COUNT + 15) * resolution_seconds)
    payload = http_get_json(
        f"{BASE_URL}/v2/history/candles",
        params={
            "resolution": resolution,
            "symbol": symbol,
            "start": start_ts,
            "end": now_ts,
        },
    )
    raw = payload.get("result") or []
    closed = [c for c in raw if int(c["time"]) + resolution_seconds <= now_ts]
    closed.sort(key=lambda c: int(c["time"]))
    if len(closed) < EMA_TREND_PERIOD + 2:
        raise RuntimeError(
            f"Not enough closed {resolution} candles for {symbol} ({len(closed)})"
        )
    return closed[-CANDLE_COUNT:]


def calculate_ema_series(closes: list[float], period: int) -> list[float]:
    multiplier = 2.0 / (period + 1)
    sma = sum(closes[:period]) / period
    values = [sma]
    for price in closes[period:]:
        values.append((price - values[-1]) * multiplier + values[-1])
    return ([sma] * (period - 1)) + values


def calculate_rsi(closes: list[float], period: int = RSI_PERIOD) -> float:
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calculate_atr(candles: list[dict], period: int = ATR_PERIOD) -> float:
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


def determine_htf_trend(symbol: str, now_ts: int) -> str:
    candles_1h = fetch_closed_candles(symbol, TREND_RESOLUTION, TREND_SECONDS, now_ts)
    closes_1h = [float(c["close"]) for c in candles_1h]
    ema21_1h = calculate_ema_series(closes_1h, EMA_SLOW_PERIOD)[-1]
    ema50_1h = calculate_ema_series(closes_1h, EMA_TREND_PERIOD)[-1]
    last_close_1h = closes_1h[-1]

    if last_close_1h > ema50_1h and ema21_1h > ema50_1h:
        return "UPTREND"
    if last_close_1h < ema50_1h and ema21_1h < ema50_1h:
        return "DOWNTREND"
    return "MIXED"


def send_telegram_message(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text}

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.post(
                url,
                json=payload,
                headers={"User-Agent": BROWSER_USER_AGENT},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue

            if not resp.ok:
                err_body = resp.text[:500]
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
                raise RuntimeError(f"Telegram API error: {resp_data}")
            return
        except requests.RequestException as exc:
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise RuntimeError(f"Telegram network error: {exc}") from exc


def analyze_asset(symbol: str, contract_value: float, now_ts: int) -> tuple[str, bool, int]:
    mark_price = fetch_mark_price(symbol)
    contract_inr = mark_price * contract_value * USD_TO_INR_RATE

    htf_trend = determine_htf_trend(symbol, now_ts)
    candles_15m = fetch_closed_candles(symbol, ENTRY_RESOLUTION, ENTRY_SECONDS, now_ts)
    last_close_ts = int(candles_15m[-1]["time"]) + ENTRY_SECONDS

    closes = [float(c["close"]) for c in candles_15m]
    volumes = [float(c.get("volume") or 0.0) for c in candles_15m]

    ema9 = calculate_ema_series(closes, EMA_FAST_PERIOD)
    ema21 = calculate_ema_series(closes, EMA_SLOW_PERIOD)
    rsi = calculate_rsi(closes, RSI_PERIOD)
    atr = calculate_atr(candles_15m, ATR_PERIOD)

    avg_vol = sum(volumes[-(VOLUME_AVG_PERIOD + 1):-1]) / VOLUME_AVG_PERIOD
    vol_ratio = (volumes[-1] / avg_vol) if avg_vol > 0 else 0.0

    crossed_above = ema9[-2] <= ema21[-2] and ema9[-1] > ema21[-1]
    crossed_below = ema9[-2] >= ema21[-2] and ema9[-1] < ema21[-1]

    lines = [
        f"{symbol} (Rs.{contract_inr:,.2f}/contract) — {format_usd(mark_price)}",
        f"  1H Trend: {htf_trend}",
        f"  15m EMA9/21: {format_usd(ema9[-1])} / {format_usd(ema21[-1])}",
        f"  15m RSI(14): {rsi:.1f} | Vol: {vol_ratio:.2f}x avg",
    ]

    is_actionable = False
    if crossed_above:
        is_actionable = True
        reasons = []
        if htf_trend != "UPTREND":
            reasons.append(f"1H {htf_trend}")
        if not (50.0 <= rsi <= 68.0):
            reasons.append(f"RSI {rsi:.1f}")
        if vol_ratio < 1.0:
            reasons.append(f"Vol {vol_ratio:.1f}x")
        sl = mark_price - (SL_ATR_MULTIPLIER * atr)
        tp = mark_price + (TP_ATR_MULTIPLIER * atr)
        label = "STRONG BUY" if not reasons else f"BUY (Weak: {', '.join(reasons)})"
        lines.append(f"  Signal: {label}")
        lines.append(f"  Entry: {format_usd(mark_price)} | SL: {format_usd(sl)} | TP: {format_usd(tp)}")
    elif crossed_below:
        is_actionable = True
        reasons = []
        if htf_trend != "DOWNTREND":
            reasons.append(f"1H {htf_trend}")
        if not (32.0 <= rsi <= 50.0):
            reasons.append(f"RSI {rsi:.1f}")
        if vol_ratio < 1.0:
            reasons.append(f"Vol {vol_ratio:.1f}x")
        sl = mark_price + (SL_ATR_MULTIPLIER * atr)
        tp = mark_price - (TP_ATR_MULTIPLIER * atr)
        label = "STRONG SELL" if not reasons else f"SELL (Weak: {', '.join(reasons)})"
        lines.append(f"  Signal: {label}")
        lines.append(f"  Entry: {format_usd(mark_price)} | SL: {format_usd(sl)} | TP: {format_usd(tp)}")
    else:
        ltf = "Bullish" if ema9[-1] > ema21[-1] else "Bearish"
        lines.append(f"  Signal: WAIT (15m {ltf})")

    return "\n".join(lines), is_actionable, last_close_ts


def main() -> int:
    telegram_token = normalize_telegram_token(os.environ.get("TELEGRAM_TOKEN", ""))
    telegram_chat_id = clean_env_value(os.environ.get("TELEGRAM_CHAT_ID", ""))
    only_alerts = is_truthy(os.environ.get("ONLY_ALERTS", "false"))

    if not telegram_token or not telegram_chat_id:
        print(
            "Error: TELEGRAM_TOKEN and TELEGRAM_CHAT_ID environment variables are required.",
            file=sys.stderr,
        )
        return 1

    now_ts = int(time.time())
    contract_values = fetch_contract_values()

    sections: list[str] = []
    any_signal = False
    candle_close_ts: int | None = None
    error_count = 0

    for symbol in ASSETS:
        try:
            block, actionable, close_ts = analyze_asset(
                symbol, contract_values.get(symbol, 1.0), now_ts
            )
            sections.append(block)
            if actionable:
                any_signal = True
            candle_close_ts = close_ts
        except Exception as exc:
            error_count += 1
            err_msg = f"{symbol}\n  Error: {exc}"
            sections.append(err_msg)
            print(err_msg, file=sys.stderr)

    run_ist = datetime.fromtimestamp(now_ts, IST).strftime("%Y-%m-%d %H:%M IST")
    candle_label = (
        datetime.fromtimestamp(candle_close_ts, IST).strftime("%Y-%m-%d %H:%M IST")
        if candle_close_ts is not None
        else "N/A"
    )

    header = "\n".join(
        [
            "Delta India MTF Signals (1H Trend + 15m Entry)",
            f"15m Candle Closed: {candle_label}",
            f"Checked At: {run_ist}",
            "",
        ]
    )
    message = header + "\n\n".join(sections)

    if only_alerts and not any_signal:
        print("No BUY/SELL signal on this candle (ONLY_ALERTS=true). Skipping Telegram.")
        print(message)
        return 1 if error_count == len(ASSETS) else 0

    try:
        send_telegram_message(telegram_token, telegram_chat_id, message)
    except Exception as exc:
        print(f"Failed to send Telegram message: {exc}", file=sys.stderr)
        return 1

    print(message)
    return 1 if error_count == len(ASSETS) else 0


if __name__ == "__main__":
    sys.exit(main())
