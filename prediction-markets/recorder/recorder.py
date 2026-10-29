"""Live paper-trading recorder for the far-dated longshot pool on Kalshi and Polymarket.

Every cycle it (1) refreshes the universe of open markets resolving 7-180 days out whose cheaper side is quoted at
3-20 cents in the target categories, (2) snapshots each market's order book, (3) pulls new trades, (4) advances virtual
resting offers on the longshot side (one joining the best ask, one a tick inside it) using a queue-position model fed by
the printed trades, and (5) records resolutions for filled positions. No orders are sent anywhere; only public endpoints
are read. A second strategy runs alongside: favourites on Kalshi's daily BTC contracts four hours before the 5pm ET close
(btc_place / btc_advance). State lives in data/recorder.db (SQLite); run report.py for fills, capacity and P&L."""
import json, math, os, re, sqlite3, sys, time, urllib.request, urllib.error, datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "data", "recorder.db")
LOG = os.path.join(HERE, "data", "recorder.log")
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
CYCLE_S, UNIVERSE_S = 300, 1800
MIN_DAYS, MAX_DAYS = 7, 180
PRICE_LO, PRICE_HI = 0.03, 0.20
PER_PLATFORM, ORDER_SIZE, MAX_POSITIONS = 120, 100, 5
KALSHI_CATS = {"Economics", "Politics", "Elections", "Entertainment", "Companies", "World", "Science and Technology", "Mentions", "Health", "Social", "Transportation", "Climate and Weather"}
PM_EXCLUDE = re.compile(r"bitcoin|btc|ethereum|\beth\b|solana|\bsol\b|xrp|doge|crypto|up-or-down|updown|\bnba\b|\bnfl\b|\bmlb\b|\bnhl\b|\bufc\b|\bmma\b|soccer|premier-league|la-liga|serie-a|bundesliga|champions|\bvs\b|-vs-|spread|tennis|golf|pga|super-bowl|world-series|stanley|playoffs|ncaa|cricket|rugby|boxing|esports|counter-strike|dota|league-of-legends|valorant|f1-|grand-prix|win-on-|beat-")
_last = {"kalshi": 0.0, "pm": 0.0, "cb": 0.0}
# Strategy 2: favourites on Kalshi's daily BTC contracts (tested out of sample in ../kalshi-btc/)
BTC_LEAD_S, BTC_WINDOW_S, BTC_ORDER_LIFE_S = 4 * 3600, 1800, 3600
# If no cycle ran in the window (usually because the Mac was asleep), place late until 2h before the close.
# Late trades are kept as strategy 'btc_fav_late', so they never mix into the 4h results the backtest is compared with.
BTC_LATE_UNTIL_S = 2 * 3600
BTC_STRATEGIES = ("btc_fav", "btc_fav_late")
_btc_missed, _last_cycle = set(), [None]
BTC_WIDTH, BTC_FAV = 0.03, 0.80


def log(msg):
    line = f"{dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def get(url, host, gap, data=None, attempts=4):
    for attempt in range(attempts):
        w = _last[host] + gap - time.time()
        if w > 0:
            time.sleep(w)
        _last[host] = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "paper-recorder", "Content-Type": "application/json"}, data=json.dumps(data).encode() if data is not None else None)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(float(e.headers.get("Retry-After") or 0) or min(30, 2 + 3 * attempt))
        except Exception:
            time.sleep(2 + 2 * attempt)
    return None


def kget(path):
    return get(KALSHI + path, "kalshi", 0.6)


def db():
    con = sqlite3.connect(DB)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS universe(ts INT, platform TEXT, market TEXT, title TEXT, category TEXT, side TEXT, token TEXT, other_token TEXT, condition TEXT, close_ts INT, vol24 REAL, price REAL);
    CREATE TABLE IF NOT EXISTS snapshots(ts INT, platform TEXT, market TEXT, side TEXT, best_bid REAL, best_ask REAL, bid_size REAL, ask_size REAL, ask_depth_to_20c REAL, bid_depth REAL);
    CREATE TABLE IF NOT EXISTS trades(platform TEXT, market TEXT, trade_id TEXT PRIMARY KEY, ts INT, taker_buys_longshot INT, price REAL, size REAL);
    CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, platform TEXT, market TEXT, side TEXT, kind TEXT, price REAL, size REAL, remaining REAL, queue_ahead REAL, placed_ts INT, status TEXT, filled_ts INT);
    CREATE TABLE IF NOT EXISTS fills(order_id INT, ts INT, price REAL, size REAL);
    CREATE TABLE IF NOT EXISTS positions(id INTEGER PRIMARY KEY, platform TEXT, market TEXT, side TEXT, price REAL, size REAL, opened_ts INT, result TEXT, pnl REAL, resolved_ts INT);
    CREATE TABLE IF NOT EXISTS cursors(platform TEXT, market TEXT, last_ts INT, PRIMARY KEY(platform, market));
    CREATE TABLE IF NOT EXISTS btc_events(event TEXT PRIMARY KEY, placed_ts INT, close_ts INT, spot REAL, markets INT);
    """)
    for table, col, decl in (("orders", "strategy", "TEXT DEFAULT 'longshot'"), ("positions", "strategy", "TEXT DEFAULT 'longshot'"),
                             ("positions", "kind", "TEXT"), ("positions", "fee", "REAL DEFAULT 0"),
                             ("fills", "trade_id", "TEXT"), ("fills", "trade_size", "REAL")):
        try:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError:
            pass                                          # column already exists
    return con


# ---------- universe ----------
def kalshi_categories():
    path = os.path.join(HERE, "..", "retail-survey", "data", "kalshi_series.json")
    return json.load(open(path)) if os.path.exists(path) else {}


def kalshi_universe(now):
    cats, out, cursor, pages = kalshi_categories(), [], "", 0
    lo, hi = now + MIN_DAYS * 86400, now + MAX_DAYS * 86400
    while pages < 25:
        r = kget(f"/markets?status=open&limit=1000&min_close_ts={lo}&max_close_ts={hi}" + (f"&cursor={cursor}" if cursor else ""))
        if not r or not r.get("markets"):
            break
        for m in r["markets"]:
            try:
                ya, na, v = float(m["yes_ask_dollars"]), float(m["no_ask_dollars"]), float(m.get("volume_24h_fp") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            cat = (cats.get(m["ticker"].split("-")[0]) or {}).get("category")
            if v <= 0 or cat not in KALSHI_CATS:
                continue
            side, price = ("yes", ya) if ya <= na else ("no", na)
            if PRICE_LO <= price <= PRICE_HI:
                close = int(dt.datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")).timestamp())
                out.append(dict(platform="kalshi", market=m["ticker"], title=m.get("title", "")[:120], category=cat, side=side, token=None, other_token=None, condition=None, close_ts=close, vol24=v, price=price))
        cursor, pages = r.get("cursor"), pages + 1
        if not cursor:
            break
    out.sort(key=lambda x: -x["vol24"])
    return out[:PER_PLATFORM]


def pm_universe(now):
    out = []
    dmin = dt.datetime.fromtimestamp(now + MIN_DAYS * 86400, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    dmax = dt.datetime.fromtimestamp(now + MAX_DAYS * 86400, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for offset in range(0, 5000, 500):
        r = get(f"https://gamma-api.polymarket.com/markets?closed=false&active=true&limit=500&offset={offset}&order=volume24hr&ascending=false&end_date_min={dmin}&end_date_max={dmax}", "pm", 0.2)
        if not r:
            break
        for m in r:
            try:
                toks = json.loads(m.get("clobTokenIds") or "[]"); bb, ba = float(m.get("bestBid") or 0), float(m.get("bestAsk") or 0); v = float(m.get("volume24hr") or 0)
            except (TypeError, ValueError):
                continue
            text = ((m.get("slug") or "") + " " + (m.get("question") or "")).lower()
            if len(toks) != 2 or v <= 0 or not (0 < bb < ba < 1) or PM_EXCLUDE.search(text):
                continue
            yes_ask, no_ask = ba, 1 - bb
            side, price, tok, other = ("yes", yes_ask, toks[0], toks[1]) if yes_ask <= no_ask else ("no", no_ask, toks[1], toks[0])
            if PRICE_LO <= price <= PRICE_HI and m.get("endDate"):
                close = int(dt.datetime.fromisoformat(m["endDate"].replace("Z", "+00:00")).timestamp())
                cat = "finance" if re.search(r"\bfed\b|rate|cpi|inflation|gdp|recession|treasury|tariff", text) else "politics" if re.search(r"election|president|senate|governor|trump|mayor|parliament|minister|congress|vote|ceasefire|ukraine|israel|iran|nato|war|resign", text) else "entertainment" if re.search(r"oscar|grammy|emmy|box-office|album|song|movie|netflix|swift|kanye|eurovision", text) else "other"
                out.append(dict(platform="pm", market=m["conditionId"], title=(m.get("question") or "")[:120], category=cat, side=side, token=tok, other_token=other, condition=m["conditionId"], close_ts=close, vol24=v, price=price))
        if len(r) < 500:
            break
    out.sort(key=lambda x: -x["vol24"])
    return out[:PER_PLATFORM]


# ---------- books and trades ----------
def kalshi_book(u):
    r = kget(f"/markets/{u['market']}/orderbook?depth=50")
    if not r or "orderbook_fp" not in r:
        return None
    ob = r["orderbook_fp"] or {}
    yes_bids = [(float(p), float(s)) for p, s in (ob.get("yes_dollars") or [])]
    no_bids = [(float(p), float(s)) for p, s in (ob.get("no_dollars") or [])]
    if u["side"] == "yes":                      # selling YES: our competition is NO bids (YES asks at 1 - p)
        bids, asks = yes_bids, [(round(1 - p, 4), s) for p, s in no_bids]
    else:
        bids, asks = no_bids, [(round(1 - p, 4), s) for p, s in yes_bids]
    return book_stats(bids, asks)


def pm_books(us):
    out = {}
    for i in range(0, len(us), 40):
        chunk = us[i:i + 40]
        r = get("https://clob.polymarket.com/books", "pm", 0.2, data=[{"token_id": u["token"]} for u in chunk])
        if not r:
            continue
        by = {b.get("asset_id"): b for b in r}
        for u in chunk:
            b = by.get(u["token"])
            if not b:
                continue
            bids = [(float(x["price"]), float(x["size"])) for x in b.get("bids", [])]
            asks = [(float(x["price"]), float(x["size"])) for x in b.get("asks", [])]
            out[u["market"]] = book_stats(bids, asks)
    return out


def book_stats(bids, asks):
    bids = sorted(bids, key=lambda x: -x[0]); asks = sorted(asks, key=lambda x: x[0])
    if not bids or not asks:
        return None
    return dict(best_bid=bids[0][0], best_ask=asks[0][0], bid_size=bids[0][1], ask_size=asks[0][1],
                ask_depth_to_20c=sum(s for p, s in asks if p <= PRICE_HI), bid_depth=sum(s for p, s in bids), asks=asks, bids=bids)


def kalshi_trades(u, since_ts):
    r = kget(f"/markets/trades?ticker={u['market']}&limit=1000" + (f"&min_ts={since_ts}" if since_ts else ""))
    out = []
    for t in (r or {}).get("trades", []):
        ts = int(dt.datetime.fromisoformat(t["created_time"].replace("Z", "+00:00")).timestamp())
        taker_side = t.get("taker_side")
        price = float(t["yes_price_dollars"]) if taker_side == "yes" else float(t["no_price_dollars"])
        out.append(dict(trade_id=t["trade_id"], ts=ts, taker_buys_longshot=int(taker_side == u["side"]), price=price, size=float(t.get("count_fp") or 0)))
    return out


def pm_trades(u, since_ts):
    r = get(f"https://data-api.polymarket.com/trades?market={u['condition']}&limit=500", "pm", 0.2) or []
    out = []
    for t in r:
        ts = int(t.get("timestamp") or 0)
        if ts <= since_ts:
            continue
        buys_longshot = (t.get("asset") == u["token"] and t.get("side") == "BUY") or (t.get("asset") == u["other_token"] and t.get("side") == "SELL")
        price = float(t["price"]) if t.get("asset") == u["token"] else 1 - float(t["price"])
        out.append(dict(trade_id=t.get("transactionHash", "") + ":" + str(t.get("asset"))[:8] + ":" + str(ts) + ":" + str(t.get("size")), ts=ts, taker_buys_longshot=int(bool(buys_longshot)), price=price, size=float(t.get("size") or 0)))
    return out


# ---------- paper orders ----------
def place_orders(con, u, book, now):
    live = con.execute("SELECT kind FROM orders WHERE platform=? AND market=? AND status='live' AND strategy='longshot'", (u["platform"], u["market"])).fetchall()
    have = {k for (k,) in live}
    npos = con.execute("SELECT COUNT(*) FROM positions WHERE platform=? AND market=?", (u["platform"], u["market"])).fetchone()[0]
    if npos >= MAX_POSITIONS:
        return
    tick = 0.01
    if "join" not in have:
        con.execute("INSERT INTO orders(platform,market,side,kind,price,size,remaining,queue_ahead,placed_ts,status) VALUES(?,?,?,?,?,?,?,?,?,'live')",
                    (u["platform"], u["market"], u["side"], "join", book["best_ask"], ORDER_SIZE, ORDER_SIZE, book["ask_size"], now))
    if "improve" not in have and book["best_ask"] - book["best_bid"] > tick + 1e-9:
        con.execute("INSERT INTO orders(platform,market,side,kind,price,size,remaining,queue_ahead,placed_ts,status) VALUES(?,?,?,?,?,?,?,?,?,'live')",
                    (u["platform"], u["market"], u["side"], "improve", round(book["best_ask"] - tick, 4), ORDER_SIZE, ORDER_SIZE, 0.0, now))


def advance_orders(con, u, new_trades):
    orders = con.execute("SELECT id, price, remaining, queue_ahead, placed_ts FROM orders WHERE platform=? AND market=? AND status='live' AND strategy='longshot'", (u["platform"], u["market"])).fetchall()
    for oid, price, remaining, queue, placed in orders:
        for t in sorted(new_trades, key=lambda x: x["ts"]):
            if t["ts"] < placed or not t["taker_buys_longshot"] or t["price"] < price - 1e-9:
                continue
            qty = t["size"]
            take = min(qty, queue); queue -= take; qty -= take
            if qty > 0 and remaining > 0:
                f = min(qty, remaining); remaining -= f
                con.execute("INSERT INTO fills(order_id, ts, price, size) VALUES(?,?,?,?)", (oid, t["ts"], price, f))
                if remaining <= 1e-9:
                    con.execute("UPDATE orders SET status='filled', filled_ts=?, remaining=0, queue_ahead=? WHERE id=?", (t["ts"], queue, oid))
                    con.execute("INSERT INTO positions(platform,market,side,price,size,opened_ts) VALUES(?,?,?,?,?,?)", (u["platform"], u["market"], u["side"], price, ORDER_SIZE, t["ts"]))
                    break
        else:
            con.execute("UPDATE orders SET remaining=?, queue_ahead=? WHERE id=?", (remaining, queue, oid))


def resolve_positions(con, now):
    rows = con.execute("SELECT DISTINCT platform, market FROM positions WHERE result IS NULL").fetchall()
    for platform, market in rows:
        if platform == "kalshi":
            r = kget(f"/markets/{market}")
            m = (r or {}).get("market") or {}
            if m.get("status") in ("settled", "finalized") and m.get("result") in ("yes", "no"):
                settle(con, platform, market, m["result"], now)
        else:
            r = get(f"https://gamma-api.polymarket.com/markets?condition_ids={market}", "pm", 0.2)
            m = r[0] if r else {}
            try:
                prices = json.loads(m.get("outcomePrices") or "[]")
            except Exception:
                prices = []
            if m.get("closed") and set(prices) == {"0", "1"}:
                settle(con, platform, market, "yes" if prices[0] == "1" else "no", now)


def settle(con, platform, market, result, now):
    for pid, side, price, size, strategy, fee in con.execute("SELECT id, side, price, size, strategy, COALESCE(fee, 0) FROM positions WHERE platform=? AND market=? AND result IS NULL", (platform, market)).fetchall():
        if strategy in BTC_STRATEGIES:                                # long the favourite: collect 1 - p if it wins
            pnl = size * ((1 - price) if result == side else -price) - fee
        else:                                                         # short the longshot: keep the premium if it loses
            pnl = size * (price if result != side else -(1 - price))
        con.execute("UPDATE positions SET result=?, pnl=?, resolved_ts=? WHERE id=?", (result, pnl, now, pid))
    con.execute("UPDATE orders SET status='closed' WHERE platform=? AND market=? AND status='live'", (platform, market))


# ---------- strategy 2: BTC daily favourites ----------
def btc_spot():
    r = get("https://api.exchange.coinbase.com/products/BTC-USD/ticker", "cb", 0.3)
    try:
        return float(r["price"])
    except (TypeError, KeyError, ValueError):
        return None


def btc_event(now):
    """Today's 5pm ET KXBTCD event (or tomorrow's once today's has closed)."""
    from zoneinfo import ZoneInfo
    et = dt.datetime.fromtimestamp(now, ZoneInfo("America/New_York"))
    day = et.date() if et.hour < 17 else et.date() + dt.timedelta(days=1)
    return f"KXBTCD-{day.strftime('%y%b%d').upper()}17"


def taker_fee(p):
    return math.ceil(round(0.07 * ORDER_SIZE * p * (1 - p) * 100, 6)) / 100   # dollars for the whole order


def btc_place(con, now, force_event=None):
    """At close - 4h, rest a buy of the favourite side at its best bid on every quoted strike within 3% of spot
    whose mid is beyond 80/20, and record the taker alternative (buy at the ask now) for comparison."""
    ev = force_event or btc_event(now)
    if con.execute("SELECT 1 FROM btc_events WHERE event=?", (ev,)).fetchone():
        return
    r = kget(f"/markets?event_ticker={ev}&limit=300")
    ms = [m for m in (r or {}).get("markets", []) if m.get("strike_type") == "greater" and m.get("status") in ("active", "open")]
    if not ms:
        return
    close = int(dt.datetime.fromisoformat(ms[0]["close_time"].replace("Z", "+00:00")).timestamp())
    start, end = close - BTC_LEAD_S, close - BTC_LEAD_S + BTC_WINDOW_S
    strategy = "btc_fav"
    if not force_event:
        if now < start:
            return
        if now >= end:
            if now < close - BTC_LATE_UNTIL_S:
                strategy = "btc_fav_late"
            else:
                if ev not in _btc_missed:
                    _btc_missed.add(ev)
                    last = _last_cycle[0]
                    since = f"; the previous cycle ran at {dt.datetime.fromtimestamp(last, dt.timezone.utc):%H:%M} UTC" if last else ""
                    log(f"btc favourites: missed {ev}: no cycle ran from 4h to 2h before the close (the Mac was probably asleep{since})")
                return
    spot = btc_spot()
    if not spot:
        return
    n = 0
    for m in ms:
        try:
            k, yb, ya = float(m["floor_strike"]), float(m["yes_bid_dollars"]), float(m["yes_ask_dollars"])
            ybs, yas = float(m.get("yes_bid_size_fp") or 0), float(m.get("yes_ask_size_fp") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if abs(math.log(k / spot)) > BTC_WIDTH or not (0.01 <= yb < ya <= 0.99):
            continue
        mid = (yb + ya) / 2
        if mid >= BTC_FAV:
            side, bid, ask, queue = "yes", yb, ya, ybs
        elif mid <= 1 - BTC_FAV:
            side, bid, ask, queue = "no", round(1 - ya, 4), round(1 - yb, 4), yas
        else:
            continue
        con.execute("INSERT INTO orders(platform,market,side,kind,price,size,remaining,queue_ahead,placed_ts,status,strategy) VALUES('kalshi',?,?,'join',?,?,?,?,?,'live',?)",
                    (m["ticker"], side, bid, ORDER_SIZE, ORDER_SIZE, queue, now, strategy))
        con.execute("INSERT INTO positions(platform,market,side,price,size,opened_ts,strategy,kind,fee) VALUES('kalshi',?,?,?,?,?,?,'taker',?)",
                    (m["ticker"], side, ask, ORDER_SIZE, now, strategy, taker_fee(ask)))
        n += 1
    con.execute("INSERT INTO btc_events VALUES(?,?,?,?,?)", (ev, now, close, spot, n))
    con.commit()
    log(f"btc favourites: {ev} spot {spot:,.0f}, {n} strikes beyond 80/20, {(close - now) / 3600:.2f}h before close"
        + (" (late: no cycle ran in the normal window, so these are kept as btc_fav_late)" if strategy == "btc_fav_late" else ""))


def btc_advance(con, now):
    """Fill resting favourite bids from printed trades (sellers of the favourite hitting bids at or below our price,
    after the size that was ahead of us); cancel what is left an hour after placement. The queue rule lives in
    btc_maker.replay_fills (through=False keeps the original behaviour). Fill timestamps keep sub-second precision,
    each fill portion is recorded with the trade that caused it, and an order that expires partly filled books a
    'join_partial' position for the filled quantity."""
    from btc_maker import favourite_sell_trades, replay_fills
    rows = con.execute("SELECT id, market, side, price, remaining, queue_ahead, placed_ts, strategy FROM orders WHERE strategy IN (?,?) AND status='live'", BTC_STRATEGIES).fetchall()
    for oid, market, side, price, remaining, queue, placed, strategy in rows:
        r = kget(f"/markets/trades?ticker={market}&limit=1000&min_ts={int(placed)}")
        trades = [dict(ts=dt.datetime.fromisoformat(t["created_time"].replace("Z", "+00:00")).timestamp(), taker_side=t.get("taker_side"),
                       yes_price=float(t["yes_price_dollars"]), no_price=float(t["no_price_dollars"]), count=float(t.get("count_fp") or 0),
                       trade_id=t["trade_id"]) for t in (r or {}).get("trades", [])]
        hits = favourite_sell_trades(trades, side, price, placed, BTC_ORDER_LIFE_S)
        portions, rem, q = replay_fills(hits, price, queue, remaining, through=False)
        done = rem <= 1e-9
        if not done and now <= placed + BTC_ORDER_LIFE_S:
            continue                                                  # still resting: nothing is written until it fills or expires
        for f in portions:
            con.execute("INSERT INTO fills(order_id, ts, price, size, trade_id, trade_size) VALUES(?,?,?,?,?,?)", (oid, f["ts"], price, f["qty"], f["trade_id"], f["trade_size"]))
        if done:
            filled_ts = portions[-1]["ts"]
            con.execute("UPDATE orders SET status='filled', filled_ts=?, remaining=0, queue_ahead=0 WHERE id=?", (filled_ts, oid))
            con.execute("INSERT INTO positions(platform,market,side,price,size,opened_ts,strategy,kind,fee) VALUES('kalshi',?,?,?,?,?,?,'join',0)",
                        (market, side, price, ORDER_SIZE, filled_ts, strategy))
        else:
            con.execute("UPDATE orders SET status='expired', remaining=?, queue_ahead=? WHERE id=?", (rem, q, oid))
            filled = remaining - rem
            if filled > 1e-9:
                con.execute("INSERT INTO positions(platform,market,side,price,size,opened_ts,strategy,kind,fee) VALUES('kalshi',?,?,?,?,?,?,'join_partial',0)",
                            (market, side, price, filled, portions[-1]["ts"], strategy))
    con.commit()


# ---------- main loop ----------
def cycle(con, universe, now):
    kal = [u for u in universe if u["platform"] == "kalshi"]; pm = [u for u in universe if u["platform"] == "pm"]
    books = pm_books(pm)
    for u in universe:
        book = kalshi_book(u) if u["platform"] == "kalshi" else books.get(u["market"])
        if not book:
            continue
        con.execute("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?,?,?)", (now, u["platform"], u["market"], u["side"], book["best_bid"], book["best_ask"], book["bid_size"], book["ask_size"], book["ask_depth_to_20c"], book["bid_depth"]))
        row = con.execute("SELECT last_ts FROM cursors WHERE platform=? AND market=?", (u["platform"], u["market"])).fetchone()
        since = row[0] if row else now - 3600
        trades = kalshi_trades(u, since) if u["platform"] == "kalshi" else pm_trades(u, since)
        new = []
        for t in trades:
            try:
                con.execute("INSERT INTO trades VALUES(?,?,?,?,?,?,?)", (u["platform"], u["market"], t["trade_id"], t["ts"], t["taker_buys_longshot"], t["price"], t["size"]))
                new.append(t)
            except sqlite3.IntegrityError:
                pass
        if trades:
            con.execute("INSERT OR REPLACE INTO cursors VALUES(?,?,?)", (u["platform"], u["market"], max(t["ts"] for t in trades)))
        advance_orders(con, u, new)
        if now < u["close_ts"] and PRICE_LO <= book["best_ask"] <= PRICE_HI + 0.05:
            place_orders(con, u, book, now)
        con.commit()


def main():
    os.makedirs(os.path.join(HERE, "data"), exist_ok=True)
    con = db()
    universe, last_universe = [], 0
    log("recorder started")
    while True:
        now = int(time.time())
        try:
            if now - last_universe >= UNIVERSE_S or not universe:
                universe = kalshi_universe(now) + pm_universe(now)
                last_universe = now
                con.executemany("INSERT INTO universe VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", [(now, u["platform"], u["market"], u["title"], u["category"], u["side"], u["token"], u["other_token"], u["condition"], u["close_ts"], u["vol24"], u["price"]) for u in universe])
                con.commit()
                log(f"universe: {sum(u['platform']=='kalshi' for u in universe)} kalshi + {sum(u['platform']=='pm' for u in universe)} polymarket markets")
            t0 = time.time()
            btc_place(con, now)
            btc_advance(con, now)
            cycle(con, universe, now)
            resolve_positions(con, now)
            live = con.execute("SELECT COUNT(*) FROM orders WHERE status='live'").fetchone()[0]
            filled = con.execute("SELECT COUNT(*) FROM orders WHERE status='filled'").fetchone()[0]
            log(f"cycle done in {time.time() - t0:.0f}s: {live} live paper orders, {filled} filled so far")
            _last_cycle[0] = now
        except Exception as e:
            log(f"error: {type(e).__name__}: {e}")
        if "--once" in sys.argv:
            break
        time.sleep(max(10, CYCLE_S - (time.time() - now)))


if __name__ == "__main__":
    main()
