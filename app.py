import datetime
import pytz
import requests
import pandas as pd
import yfinance as yf
import streamlit as st

ET = pytz.timezone("US/Eastern")

st.set_page_config(page_title="PFE Covered Call Scanner", page_icon="📈", layout="wide")

# --- Sidebar Controls ---
st.sidebar.header("Scanner Parameters")
ticker = st.sidebar.text_input("Ticker", value="PFE").upper().strip()
cost_basis = st.sidebar.number_input("Your Cost Basis / Share ($)", min_value=1.0, value=27.40, step=0.10)
dte_range = st.sidebar.slider("Target DTE Window (Days)", min_value=7, max_value=90, value=(30, 45))
min_monthly_yield = st.sidebar.slider("Min Monthly Yield (%)", min_value=0.0, max_value=5.0, value=1.0, step=0.1)
max_spread = st.sidebar.slider("Max Bid-Ask Spread ($)", min_value=0.01, max_value=0.20, value=0.05, step=0.01)
btc_target_pct = st.sidebar.slider("BTC Profit Target (%)", min_value=25, max_value=80, value=60, step=5)
min_open_interest = st.sidebar.number_input("Min Open Interest", min_value=0, value=50, step=10)

st.sidebar.divider()
st.sidebar.subheader("Optional Instant Test Alert")
discord_webhook = st.sidebar.text_input("Discord Webhook URL", type="password")

def get_window_status(now_et):
    is_tue_thu = now_et.weekday() in (1, 2, 3)
    t = now_et.time()
    morning = datetime.time(10, 0) <= t <= datetime.time(12, 0)
    afternoon = datetime.time(15, 0) <= t <= datetime.time(16, 0)

    if is_tue_thu and morning:
        return True, "ACTIVE — Morning Window (10:00 AM–12:00 PM ET)"
    elif is_tue_thu and afternoon:
        return True, "ACTIVE — Afternoon Window (3:00 PM–4:00 PM ET)"
    elif not is_tue_thu:
        return False, f"STANDBY — {now_et.strftime('%A')} (Outside Tue–Thu Window)"
    else:
        return False, "STANDBY — Outside 10:00–12:00 / 3:00–4:00 ET"

def fetch_data(symbol):
    stock = yf.Ticker(symbol)
    intraday = stock.history(period="1d", interval="5m")
    return stock, intraday

now_et = datetime.datetime.now(ET)
in_window, window_label = get_window_status(now_et)

st.title(f"📈 {ticker} Covered Call Timing Scanner")
if in_window:
    st.success(f"**{window_label}**  |  Last checked: {now_et.strftime('%a %b %d, %I:%M %p ET')}")
else:
    st.info(f"**{window_label}**  |  Last checked: {now_et.strftime('%a %b %d, %I:%M %p ET')}")

try:
    stock, intraday = fetch_data(ticker)
except Exception as e:
    st.error(f"Error fetching data for {ticker}: {e}")
    st.stop()

if intraday.empty:
    st.warning("Market is closed or no intraday 5-minute data is available yet. Showing latest close from daily history.")
    daily = stock.history(period="5d")
    current_price = float(daily["Close"].iloc[-1])
    open_price = float(daily["Open"].iloc[-1])
    day_high = float(daily["High"].iloc[-1])
    day_low = float(daily["Low"].iloc[-1])
else:
    current_price = float(intraday["Close"].iloc[-1])
    open_price = float(intraday["Open"].iloc[0])
    day_high = float(intraday["High"].max())
    day_low = float(intraday["Low"].min())

pct_from_open = ((current_price - open_price) / open_price) * 100
range_pos = (current_price - day_low) / max(0.01, (day_high - day_low))
strength_ok = (pct_from_open >= 0.40) and (range_pos >= 0.65)

# --- Top Metrics Row ---
c1, c2, c3, c4 = st.columns(4)
c1.metric(f"{ticker} Price", f"${current_price:.2f}", f"{pct_from_open:+.2f}% vs Open")
c2.metric("Intraday Range Pos.", f"{range_pos:.0%}", f"L ${day_low:.2f} – H ${day_high:.2f}")
c3.metric("Your Lot Cost (100 sh)", f"${cost_basis * 100:,.0f}", f"${current_price - cost_basis:+.2f}/sh P/L")
c4.metric("Sell-Into-Strength", "GO ✅" if (in_window and strength_ok) else "WAIT ⏳",
          "Green & Upper 35%" if strength_ok else "Waiting for pop")

if not intraday.empty:
    st.subheader("Today's Intraday Price Action (5-Min Bars)")
    st.line_chart(intraday["Close"])

# --- Options Chain Filtering ---
st.subheader(f"Top OTM Covered Calls ({dte_range[0]}–{dte_range[1]} DTE, Above ${cost_basis:.2f} Cost Basis)")

today = now_et.date()
valid_exps = []
for exp_str in stock.options:
    exp_date = datetime.datetime.strptime(exp_str, "%Y-%m-%d").date()
    dte = (exp_date - today).days
    if dte_range[0] <= dte <= dte_range[1]:
        valid_exps.append((dte, exp_str))

if not valid_exps:
    st.warning(f"No expirations found inside {dte_range[0]}–{dte_range[1]} DTE.")
    st.stop()

rows = []
for dte, exp_str in valid_exps:
    chain = stock.option_chain(exp_str).calls.copy()
    chain["mid"] = (chain["bid"] + chain["ask"]) / 2
    chain["spread"] = chain["ask"] - chain["bid"]
    chain["monthly_yield_pct"] = (chain["mid"] / cost_basis) * (30 / max(1, dte)) * 100
    chain["btc_limit"] = (chain["mid"] * (1 - btc_target_pct / 100)).round(2)
    chain["max_profit_lot"] = ((chain["strike"] - cost_basis) + chain["mid"]) * 100
    chain["exp"] = exp_str
    chain["dte"] = dte

    filtered = chain[
        (chain["strike"] > max(current_price, cost_basis)) &
        (chain["spread"] <= max_spread) &
        (chain["openInterest"] >= min_open_interest) &
        (chain["monthly_yield_pct"] >= min_monthly_yield)
    ]
    rows.append(filtered)

if rows:
    results = pd.concat(rows, ignore_index=True)
    if results.empty:
        st.warning("No strikes matched your strict filters. Try lowering Min Monthly Yield or raising Max Spread in the sidebar.")
    else:
        display_df = results[[
            "exp", "dte", "strike", "bid", "ask", "mid", "spread",
            "impliedVolatility", "monthly_yield_pct", "btc_limit", "max_profit_lot", "openInterest"
        ]].copy()
        display_df = display_df.sort_values(by=["monthly_yield_pct", "openInterest"], ascending=[False, False]).head(12)
        display_df["impliedVolatility"] = (display_df["impliedVolatility"] * 100).round(1).astype(str) + "%"
        display_df["monthly_yield_pct"] = display_df["monthly_yield_pct"].round(2).astype(str) + "%"
        display_df["max_profit_lot"] = "$" + display_df["max_profit_lot"].round(0).astype(int).astype(str)

        st.dataframe(display_df.rename(columns={
            "exp": "Expiration", "dte": "DTE", "strike": "Strike ($)",
            "bid": "Bid", "ask": "Ask", "mid": "Mark (Mid)",
            "spread": "Spread", "impliedVolatility": "IV",
            "monthly_yield_pct": "Monthly Yield",
            "btc_limit": f"GTC BTC ({btc_target_pct}% Profit)",
            "max_profit_lot": "Max Profit / Lot", "openInterest": "Open Int."
        }), use_container_width=True, hide_index=True)

        # Optional Discord button
        if discord_webhook and st.button("Send Top Match to Discord"):
            top = results.sort_values(by="monthly_yield_pct", ascending=False).iloc[0]
            msg = (
                f"🚀 **{ticker} Covered Call Alert**\n"
                f"Price: **${current_price:.2f}** ({pct_from_open:+.2f}% vs Open) | Range Pos: **{range_pos:.0%}**\n"
                f"Best Strike: **{top['exp']} ${top['strike']:.2f} Call** ({int(top['dte'])} DTE)\n"
                f"Mark: **${top['mid']:.2f}** (Bid ${top['bid']:.2f} / Ask ${top['ask']:.2f}) | "
                f"Monthly Yield: **{top['monthly_yield_pct']:.2f}%**\n"
                f"Suggested GTC BTC ({btc_target_pct}% profit): **${top['btc_limit']:.2f}**"
            )
            r = requests.post(discord_webhook, json={"content": msg}, timeout=10)
            st.success("Sent to Discord!") if r.status_code in (200, 204) else st.error(f"Failed ({r.status_code})")
