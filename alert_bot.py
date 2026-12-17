import os
import datetime
import smtplib
from email.message import EmailMessage
import pytz
import requests
import yfinance as yf

TICKER = os.getenv("TICKER", "PFE")
COST_BASIS = float(os.getenv("COST_BASIS", "27.40"))
BTC_TARGET_PCT = float(os.getenv("BTC_TARGET_PCT", "60"))
MIN_MONTHLY_YIELD = float(os.getenv("MIN_MONTHLY_YIELD", "1.0"))
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "0.05"))
MIN_OI = int(os.getenv("MIN_OI", "50"))

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "")
ALERT_EMAIL_TO = os.getenv("ALERT_EMAIL_TO", "")

ET = pytz.timezone("US/Eastern")

def in_window(now_et):
    if now_et.weekday() not in (1, 2, 3):  # Tue=1, Wed=2, Thu=3
        return False, ""
    t = now_et.time()
    if datetime.time(10, 0) <= t <= datetime.time(12, 0):
        return True, "Morning (10:00–12:00 ET)"
    if datetime.time(15, 0) <= t <= datetime.time(16, 0):
        return True, "Afternoon (3:00–4:00 ET)"
    return False, ""

def send_discord(message):
    if not DISCORD_WEBHOOK_URL:
        return
    requests.post(DISCORD_WEBHOOK_URL, json={"content": message}, timeout=10)

def send_email(subject, body):
    if not (SMTP_USER and SMTP_APP_PASSWORD and ALERT_EMAIL_TO):
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = ALERT_EMAIL_TO
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(SMTP_USER, SMTP_APP_PASSWORD)
        smtp.send_message(msg)

def main():
    now_et = datetime.datetime.now(ET)
    active, label = in_window(now_et)
    if not active:
        print(f"Skipping — outside Tue–Thu window ({now_et.strftime('%a %H:%M ET')}).")
        return

    stock = yf.Ticker(TICKER)
    intraday = stock.history(period="1d", interval="5m")
    if intraday.empty:
        print("Market closed or no intraday data.")
        return

    current_price = float(intraday["Close"].iloc[-1])
    open_price = float(intraday["Open"].iloc[0])
    day_high = float(intraday["High"].max())
    day_low = float(intraday["Low"].min())

    pct_from_open = ((current_price - open_price) / open_price) * 100
    range_pos = (current_price - day_low) / max(0.01, (day_high - day_low))

    if not (pct_from_open >= 0.40 and range_pos >= 0.65):
        print(f"No strength signal yet: {pct_from_open:+.2f}%, range pos {range_pos:.0%}.")
        return

    today = now_et.date()
    candidates = []
    for exp_str in stock.options:
        exp_date = datetime.datetime.strptime(exp_str, "%Y-%m-%d").date()
        dte = (exp_date - today).days
        if not (30 <= dte <= 45):
            continue
        calls = stock.option_chain(exp_str).calls.copy()
        calls["mid"] = (calls["bid"] + calls["ask"]) / 2
        calls["spread"] = calls["ask"] - calls["bid"]
        calls["monthly_yield_pct"] = (calls["mid"] / COST_BASIS) * (30 / max(1, dte)) * 100
        calls["btc_limit"] = (calls["mid"] * (1 - BTC_TARGET_PCT / 100)).round(2)

        filt = calls[
            (calls["strike"] > max(current_price, COST_BASIS)) &
            (calls["spread"] <= MAX_SPREAD) &
            (calls["openInterest"] >= MIN_OI) &
            (calls["monthly_yield_pct"] >= MIN_MONTHLY_YIELD)
        ]
        for _, row in filt.iterrows():
            candidates.append((row["monthly_yield_pct"], exp_str, dte, row))

    if not candidates:
        print("Strength OK, but no calls matched yield/spread filters.")
        return

    candidates.sort(key=lambda x: x[0], reverse=True)
    _, exp_str, dte, top = candidates[0]

    text = (
        f"🚨 {TICKER} Covered Call Entry Signal — {label}\n"
        f"Time: {now_et.strftime('%a %b %d, %I:%M %p ET')}\n"
        f"Price: ${current_price:.2f} ({pct_from_open:+.2f}% vs Open | {range_pos:.0%} of day range)\n"
        f"Top Contract: {exp_str} ${top['strike']:.2f} Call ({dte} DTE)\n"
        f"Bid/Ask/Mark: ${top['bid']:.2f} / ${top['ask']:.2f} / ${top['mid']:.2f}\n"
        f"Est. Monthly Yield: {top['monthly_yield_pct']:.2f}% | Open Int: {int(top['openInterest'])}\n"
        f"GTC Buy-to-Close ({int(BTC_TARGET_PCT)}% profit): ${top['btc_limit']:.2f}"
    )
    send_discord(text)
    send_email(f"{TICKER} Covered Call Alert: ${top['strike']:.2f} ({exp_str})", text)
    print("Alert sent:\n" + text)

if __name__ == "__main__":
    main()
