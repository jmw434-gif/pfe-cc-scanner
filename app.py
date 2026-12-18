import datetime
import math
import pytz
import requests
import pandas as pd
import yfinance as yf
import streamlit as st

ET = pytz.timezone("US/Eastern")

st.set_page_config(page_title="PFE Covered Call Scanner", page_icon="📈", layout="wide")


# --- Black-Scholes Greeks Helpers (No scipy needed) ---
def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def calc_call_greeks(S, K, T_days, sigma, r=0.04):
    """Returns Delta, Gamma, Theta (per day), and Vega (per 1% IV move) for a call option."""
    if T_days <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return 0.0, 0.0, 0.0, 0.0

    T = T_days / 365.0
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)

    delta = norm_cdf(d1)
    gamma = norm_pdf(d1) / (S * sigma * math.sqrt(T))
    theta_annual = (
        -(S * norm_pdf(d1) * sigma) / (2.0 * math.sqrt(T))
        - r * K * math.exp(-r * T) * norm_cdf(d2)
    )
    theta_daily = theta_annual / 365.0
    vega_per_1pct = (S * norm_pdf(d1) * math.sqrt(T)) / 100.0

    return round(delta, 4), round(gamma, 4), round(theta_daily, 4), round(vega_per_1pct, 4)


# --- Trading Window Check ---
def get_window_status(now_et):
    is_tue_thu = now_et.weekday() in (1, 2, 3)  # Tue=1, Wed=2, Thu=3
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


# --- Catalysts, Earnings, Ex-Dividend & Guidance News Scanner ---
def get_pfe_catalysts_and_news(stock_obj, dte_max=45):
    today = datetime.date.today()
    alerts = []
    next_earnings = None
    next_ex_div = None

    try:
        cal = stock_obj.calendar or {}
        earnings_list = cal.get("Earnings Date", [])
        if earnings_list:
            next_earnings = earnings_list[0]
            if hasattr(next_earnings, "date"):
                next_earnings = next_earnings.date()
            days_to_earn = (next_earnings - today).days
            if 0 <= days_to_earn <= dte_max:
                alerts.append(
                    f"⚠️ **Earnings Alert:** Next earnings in **{days_to_earn} days** ({next_earnings}). "
                    f"A {dte_max}-DTE call will carry earnings gap risk."
                )

        ex_div = cal.get("Ex-Dividend Date")
        if ex_div:
            if hasattr(ex_div, "date"):
                ex_div = ex_div.date()
            next_ex_div = ex_div
            days_to_div = (next_ex_div - today).days
            if 0 <= days_to_div <= dte_max:
                alerts.append(
                    f"💰 **Ex-Dividend Alert:** Goes ex-dividend in **{days_to_div} days** ({next_ex_div}). "
                    f"Watch short calls that go in-the-money near this date for early assignment."
                )
    except Exception:
        pass

    catalyst_keywords = {
        "Guidance / Outlook": ["guidance", "outlook", "forecast", "full-year", "2027", "cuts view", "raises view"],
        "Earnings": ["earnings", "q1", "q2", "q3", "q4", "eps", "revenue", "beat", "miss"],
        "FDA / Clinical": ["fda", "approval", "trial", "phase 3", "phase 2", "study", "vaccine", "oncology", "glp-1"],
        "Dividend": ["dividend", "payout", "yield"],
        "M&A / Legal": ["acquisition", "acquire", "deal", "merger", "lawsuit", "recall", "patent"],
        "Analyst Move": ["upgrade", "downgrade", "price target", "outperform", "underperform"],
    }

    flagged_news = []
    try:
        raw_news = stock_obj.news or []
        for item in raw_news[:12]:
            content = item.get("content", item)
            title = content.get("title", "")
            publisher = (content.get("provider") or {}).get("displayName") or item.get("publisher", "")
            link = (content.get("canonicalUrl") or {}).get("url") or item.get("link", "")

            t_low = title.lower()
            matched_tags = [tag for tag, kws in catalyst_keywords.items() if any(k in t_low for k in kws)]
            if matched_tags:
                flagged_news.append({
                    "Tags": ", ".join(matched_tags),
                    "Headline": title,
                    "Source": publisher,
                    "Link": link,
                })
    except Exception:
        pass

    return next_earnings, next_ex_div, alerts, flagged_news


# --- Sidebar Controls ---
st.sidebar.header("Scanner Parameters")
ticker = st.sidebar.text_input("Ticker", value="PFE").upper().strip()
cost_basis = st.sidebar.number_input("Your Cost Basis / Share ($)", min_value=1.0, value=27.40, step=0.10)
dte_range = st.sidebar.slider("Target DTE Window (Days)", min_value=7, max_value=90, value=(30, 45))
min_pct_open = st.sidebar.slider("Min % vs. Open", min_value=0.0, max_value=2.0, value=0.40, step=0.05)
min_range_pos = st.sidebar.slider("Min Intraday Range Pos. (%)", min_value=0, max_value=100, value=65, step=5)
min_monthly_yield = st.sidebar.slider("Min Monthly Yield (%)", min_value=0.0, max_value=5.0, value=0.5, step=0.1)
max_spread = st.sidebar.slider("Max Bid-Ask Spread ($)", min_value=0.01, max_value=0.25, value=0.05, step=0.01)
btc_target_pct = st.sidebar.slider("BTC Profit Target (%)", min_value=25, max_value=80, value=60, step=5)
min_open_interest = st.sidebar.number_input("Min Open Interest", min_value=0, value=50, step=10)

st.sidebar.divider()
st.sidebar.subheader("Optional Instant Test Alert")
discord_webhook = st.sidebar.text_input("Discord Webhook URL", type="password")


# --- Header & Market Data ---
now_et = datetime.datetime.now(ET)
in_window, window_label = get_window_status(now_et)

st.title(f"📈 {ticker} Covered Call Timing Scanner")
if in_window:
    st.success(f"**{window_label}**  |  Last checked: {now_et.strftime('%a %b %d, %I:%M %p ET')}")
else:
    st.info(f"**{window_label}**  |  Last checked: {now_et.strftime('%a %b %d, %I:%M %p ET')}")

try:
    stock = yf.Ticker(ticker)
    intraday = stock.history(period="1d", interval="5m")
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
strength_ok = (pct_from_open >= min_pct_open) and (range_pos >= (min_range_pos / 100.0))

# --- Top Metrics Row ---
c1, c2, c3, c4 = st.columns(4)
c1.metric(f"{ticker} Price", f"${current_price:.2f}", f"{pct_from_open:+.2f}% vs Open")
c2.metric("Intraday Range Pos.", f"{range_pos:.0%}", f"L ${day_low:.2f} – H ${day_high:.2f}")
c3.metric("Your Lot Cost (100 sh)", f"${cost_basis * 100:,.0f}", f"${current_price - cost_basis:+.2f}/sh P/L")
c4.metric(
    "Sell-Into-Strength",
    "GO ✅" if (in_window and strength_ok) else "WAIT ⏳",
    f"Green & Top {100 - min_range_pos}%" if strength_ok else "Waiting for pop"
)

if not intraday.empty:
    st.subheader("Today's Intraday Price Action (5-Min Bars)")
    st.line_chart(intraday["Close"])

# --- Events, Earnings & Guidance News Scanner ---
st.subheader("Events, Earnings & Guidance News Scanner")
next_earn, next_ex_div, event_alerts, catalyst_news = get_pfe_catalysts_and_news(stock, dte_max=dte_range[1])

m1, m2 = st.columns(2)
m1.metric("Next Earnings Date", str(next_earn) if next_earn else "Check IR")
m2.metric("Next Ex-Dividend Date", str(next_ex_div) if next_ex_div else "Check IR")

for a in event_alerts:
    st.warning(a)

if catalyst_news:
    st.write("**Flagged High-Impact Headlines (Guidance / FDA / Earnings / Analysts):**")
    for n in catalyst_news[:6]:
        if n["Link"]:
            st.markdown(f"- **[{n['Tags']}]** [{n['Headline']}]({n['Link']}) *({n['Source']})*")
        else:
            st.markdown(f"- **[{n['Tags']}]** {n['Headline']} *({n['Source']})*")
else:
    st.success("No major guidance, FDA, or earnings headlines flagged in the latest feed.")

# --- Options Chain Filtering + Greeks + Excel Metrics ---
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

    # Black-Scholes Greeks
    greeks = chain.apply(
        lambda row: calc_call_greeks(current_price, row["strike"], dte, row["impliedVolatility"]),
        axis=1
    )
    chain["delta"] = [g[0] for g in greeks]
    chain["gamma"] = [g[1] for g in greeks]
    chain["theta"] = [g[2] for g in greeks]
    chain["vega"] = [g[3] for g in greeks]

    # Custom Excel workbook profitability metrics
    chain["theta_delta_ratio"] = (chain["theta"].abs() / chain["delta"].clip(lower=0.01)).round(4)
    chain["expected_value"] = (
        ((1 - chain["delta"]) * (chain["mid"] * 100)) +
        (chain["delta"] * chain["max_profit_lot"])
    ).round(2)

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
            "exp", "dte", "strike", "bid", "ask", "mid",
            "delta", "theta", "gamma", "vega",
            "theta_delta_ratio", "expected_value",
            "btc_limit", "monthly_yield_pct", "impliedVolatility", "openInterest"
        ]].copy()
        display_df = display_df.sort_values(by=["monthly_yield_pct", "openInterest"], ascending=[False, False]).head(12)
        display_df["impliedVolatility"] = (display_df["impliedVolatility"] * 100).round(1).astype(str) + "%"
        display_df["monthly_yield_pct"] = display_df["monthly_yield_pct"].round(2).astype(str) + "%"

        st.dataframe(display_df.rename(columns={
            "exp": "Expiration", "dte": "DTE", "strike": "Strike ($)",
            "bid": "Bid", "ask": "Ask", "mid": "Mark (Mid)",
            "delta": "Delta", "theta": "Theta ($/d)", "gamma": "Gamma", "vega": "Vega (1% IV)",
            "theta_delta_ratio": "Theta/Delta", "expected_value": "Exp. Value ($)",
            "btc_limit": f"GTC BTC ({btc_target_pct}%)",
            "monthly_yield_pct": "Monthly Yield",
            "impliedVolatility": "IV", "openInterest": "Open Int."
        }), use_container_width=True, hide_index=True)

        # Optional Discord test alert button
        if discord_webhook and st.button("Send Top Match to Discord"):
            top = results.sort_values(by="monthly_yield_pct", ascending=False).iloc[0]
            msg = (
                f"🚀 **{ticker} Covered Call Alert**\n"
                f"Price: **${current_price:.2f}** ({pct_from_open:+.2f}% vs Open) | Range Pos: **{range_pos:.0%}**\n"
                f"Best Strike: **{top['exp']} ${top['strike']:.2f} Call** ({int(top['dte'])} DTE)\n"
                f"Bid/Ask/Mark: **${top['bid']:.2f} / ${top['ask']:.2f} / ${top['mid']:.2f}** | "
                f"Yield: **{top['monthly_yield_pct']:.2f}%/mo**\n"
                f"Greeks: Δ **{top['delta']}** | Θ **${top['theta']}/d** | Theta/Delta: **{top['theta_delta_ratio']}** | "
                f"Exp. Value: **${top['expected_value']}**\n"
                f"Suggested GTC BTC ({btc_target_pct}% profit): **${top['btc_limit']:.2f}**"
            )
            if next_ex_div:
                msg += f"\n💰 **Ex-Div Watch:** {next_ex_div}"
            if catalyst_news:
                msg += f"\n⚠️ **News Watch:** {catalyst_news[0]['Headline']}"
            r = requests.post(discord_webhook, json={"content": msg}, timeout=10)
            st.success("Sent to Discord!") if r.status_code in (200, 204) else st.error(f"Failed ({r.status_code})")
