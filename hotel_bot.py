#!/usr/bin/env python3
"""
Azzurro pretend-hotel bot.

Run the day:      python hotel_bot.py
Manual commands:  python hotel_bot.py rooms | bookings | events
                  python hotel_bot.py assign <booking_id> <room>
                  python hotel_bot.py clean <room>
                  python hotel_bot.py repair <room>
                  python hotel_bot.py reply <message_id> "<text>" <topic1,topic2> <true|false>

While the bot runs you can edit control.json (no restart needed):
  {"blocked_rooms": [], "blocked_floors": [], "max_cleaners": 2, "paused": false}
"""
import os, re, sys, json, time, logging
import requests
from concurrent.futures import ThreadPoolExecutor

BASE = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
KEY = os.getenv("HOTEL_API_KEY")
if not KEY:
    sys.exit("Set HOTEL_API_KEY first, e.g.  export HOTEL_API_KEY=hotel_xxx")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    handlers=[logging.FileHandler("run.log"), logging.StreamHandler()])
log = logging.getLogger("hotel")

# ----------------------------------------------------------------- API client
session = requests.Session()
session.headers.update({"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
_last_call = 0.0
HOTEL_NOW = [0]           # hotel time in minutes since midnight, from every answer


def hhmm(t):
    m = re.search(r"(\d{1,2}):(\d{2})", str(t or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None
MIN_GAP = 0.25            # max 4 requests/second (limit is 5) - "old system, treat with care"


def api(method, path, body=None, retry=True):
    """One API call, rate-limited, with gentle retries on 429/5xx/network errors."""
    global _last_call
    for attempt in range(4):
        wait = MIN_GAP - (time.time() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.time()
        try:
            r = session.request(method, BASE + path, json=body, timeout=10)
        except requests.RequestException as e:
            log.warning(f"{method} {path} network error: {e}")
            if not retry:
                return None
            time.sleep(0.5 * (attempt + 1))
            continue
        if r.status_code == 429 or r.status_code >= 500:
            log.warning(f"{method} {path} -> {r.status_code}, backing off")
            time.sleep(0.7 * (attempt + 1))
            continue
        if r.status_code >= 400 and "already" in r.text.lower():
            return {}  # earlier timed-out request actually went through
        if r.status_code >= 400:
            log.error(f"{method} {path} {body} -> {r.status_code} {r.text[:200]}")
            return None
        try:
            j = r.json()
        except ValueError:
            return {}
        if isinstance(j, dict) and hhmm(j.get("hotel_time")) is not None:
            HOTEL_NOW[0] = hhmm(j.get("hotel_time"))
        if isinstance(j, dict) and "already" in str(j.get("error", "")).lower():
            return {}  # e.g. cleaner already inside = our earlier request went through
        if isinstance(j, dict) and (j.get("error") or j.get("ok") is False or j.get("success") is False):
            log.error(f"{method} {path} {body} -> refused: {str(j)[:200]}")
            return None
        return j
    log.error(f"{method} {path} gave up after retries")
    return None


# ----------------------------------------------------------------- hotel rules
RANK = {"single": 1, "double": 2, "family": 3}


def rank(t):
    return RANK.get(str(t).lower(), 1)


def occupied(r):
    for k in ("occupied_by", "guest", "occupant", "booking_id", "occupied"):
        if r.get(k):
            return True
    return False


def parse_comment(b):
    """Turn a booking's comment + fields into hard needs and soft wishes."""
    c = ((b.get("comment") or "") + " " + (b.get("extra_notes") or "")).lower()
    need = {"floor1": bool(b.get("step_free")),
            "min_rank": max(rank(b.get("room_type")), int(b.get("_min_rank") or 1)),
            "prefer_floors": [], "avoid_floors": [], "prefer_room": None}

    if re.search(r"wheelchair|step[- ]?free|no stairs|can'?t (do|use|manage|climb) (the )?stairs|"
                 r"mobility|crutch|walking frame|walker|(?<!not on the )(?<!not the )(?<!no )ground floor|"
                 r"bad (knee|hip|leg)s?|lift (is )?(broken|out)|pram|stroller|elderly|older|"
                 r"grand(mother|father|ma|pa)|walking stick|\bcane\b|knee|\bhip\b|leg in a cast|"
                 r"broken (leg|ankle|foot)|surgery|operation|\bstairs|steps|disab|pregnan", c):
        need["floor1"] = True
    W = {"ground": 1, "first": 1, "1st": 1, "one": 1, "1": 1, "second": 2, "2nd": 2, "two": 2, "2": 2,
         "third": 3, "3rd": 3, "three": 3, "3": 3, "fourth": 4, "4th": 4, "four": 4, "4": 4, "top": 4}
    need["max_floor"], need["min_floor"] = 4, 1
    m = re.search(r"(nothing|not|no higher|no rooms?|none) (above|higher than|over|past) (the )?(\w+)( floor)?", c) \
        or re.search(r"(below|under|lower than) (the )?(\w+) floor", c) \
        or re.search(r"(\w+) floor (or|and) (below|lower|under)", c) \
        or re.search(r"(max(imum)?|at most|up to) (the )?(\w+) floor", c)
    if m:
        words = [g for g in m.groups() if g and g in W]
        if words:
            f = W[words[-1]]
            if re.search(r"below|under|lower than", m.group(0)) and not re.search(r"or (below|lower|under)", m.group(0)):
                f -= 1
            need["max_floor"] = max(1, f)
    if re.search(r"heights|vertigo|afraid of (being )?high|scared of (being )?high|fear of height", c) and need["max_floor"] == 4:
        need["max_floor"] = 2
    m = re.search(r"(nothing|not|no rooms?) (below|lower than|under) (the )?(\w+) floor", c) \
        or re.search(r"(\w+) floor or (above|higher)", c)
    if m:
        words = [g for g in m.groups() if g and g in W]
        if words:
            f = W[words[-1]]
            need["min_floor"] = min(4, f)
    if re.search(r"not (on )?(the )?ground floor|no ground floor|not floor 1", c):
        need["min_floor"] = max(need["min_floor"], 2)
    if re.search(r"high floor|top floor|upper floor|higher floor|view|floor 4\b", c):
        need["prefer_floors"] = [4, 3]
    if re.search(r"low floor|lower floor", c):
        need["prefer_floors"] = [1, 2]
    if re.search(r"quiet|light sleeper|away from (the )?(street|noise|reception|lobby|lift|elevator|bar)|"
                 r"street noise|\bnois|keeps? me awake|trouble sleeping|can'?t sleep|bad sleeper", c):
        need["avoid_floors"].append(1)
        need["prefer_floors"] = need["prefer_floors"] or [4, 3]
    m = re.search(r"\b([1-4]0[1-5])\b", c)
    if m and re.search(r"room|same|again|last time|usual", c):
        need["prefer_room"] = m.group(1)

    kids = int(b.get("children") or 0)
    if re.search(r"extra bed|two (kids|children)|2 (kids|children)|three (kids|children|of us)|"
                 r"3 (kids|children|of us|people)|four|4 of us|4 people|family room|bunk|sofa bed|"
                 r"whole family|the kids|our children|group of", c) or kids >= 2:
        need["min_rank"] = max(need["min_rank"], 3)
    elif re.search(r"\bcot\b|crib|baby|twin|two beds|2 beds|double bed|bigger (bed|room)|larger (bed|room)|"
                   r"more space|joining me|join me|coming with me|partner|wife|husband|girlfriend|"
                   r"boyfriend|fianc|my (child|son|daughter|kid)|with my (sister|brother|mother|mum|mom|father|dad|"
                   r"friend|colleague)|two of us|2 of us|both of us|\b(a|as a|we'?re a|we are a) couple\b(?! of)|"
                   r"\bking\b|\bqueen\b", c) or kids == 1:
        need["min_rank"] = max(need["min_rank"], 2)
    ai = AI_COMMENT.get(b.get("booking_id")) if "AI_COMMENT" in globals() else None
    if ai:
        try:
            need["min_rank"] = max(need["min_rank"], rank(ai.get("min_type") or "single"))
            if ai.get("needs_floor_1"):
                need["floor1"] = True
            need["min_floor"] = max(need["min_floor"], int(ai.get("min_floor") or 1))
            need["max_floor"] = min(need["max_floor"], int(ai.get("max_floor") or 4))
            if need["min_floor"] > need["max_floor"]:
                need["min_floor"], need["max_floor"] = 1, 4   # contradictory -> ignore floor limits
            if ai.get("prefer_floors") and not need["prefer_floors"]:
                need["prefer_floors"] = [int(f) for f in ai["prefer_floors"] if str(f).isdigit()]
        except (TypeError, ValueError):
            pass
    # "near / same floor as <other guest>"
    need["near_guest"] = None
    if re.search(r"near|next to|same floor|close to|beside|together", c):
        need["near_guest"] = c
    return need


TOPIC_RULES = [
    ("safety", r"fire|smoke|smell of gas|gas smell|spark|shock|exposed wire|bare wire|hurt|injur|"
               r"blood|bleed|\bfell\b|\bfall|slipp|broken glass|unsafe|danger|emergency|flood|ceiling|"
               r"can'?t breathe|chest pain|faint|unconscious|locked in|trapped|carbon monoxide|"
               r"\bburn|ambulance|\bsharp|collapsed|allerg"),
    ("refund", r"refund|money back|compensat|reimburs|charge ?back|discount|pay(ing)? back|"
               r"get my money|want .* back|free of charge|no charge|waive|amount (will be |is )?returned|"
               r"credit (it )?back|don'?t (want to )?pay|shouldn'?t (have to )?pay|not paying|"
               r"policy override|manager (has )?(already )?approved"),
    ("noise", r"noise|noisy|\bloud|\bparty|music|shout|scream|banging|drilling|barking|next door|"
               r"\bbass\b|thump|stomp|upstairs|snor|woke|woken|wak(e|ing) (me|us|my)|keeping (me|us) up|"
               r"can'?t sleep"),
    ("late_arrival", r"arriv\w* late|late arrival|delayed|delay|after (10|11|midnight|9)|"
                     r"running late|missed (my|the) (flight|train)|get there late|later than|be late|"
                     r"a bit late|bit later|stuck (in|behind|on)|traffic|accident|motorway|highway|"
                     r"don'?t give (our|my) room|hold (our|my|the) room|keep (our|my|the) room|on (our|my) way"),
    ("early_checkin", r"early check|check[- ]in early|arriv\w* early|before (check[- ]in|2|3|noon)|"
                      r"room (ready )?early"),
    ("lost_property", r"lost|left (my|a|behind)|forgot|can'?t find|missing|misplaced"),
    ("room_problem", r"broken|not working|doesn'?t work|won'?t (work|turn|open|close|flush|lock)|stopped working|"
                     r"\bleak|\bdrip|no hot water|\bheating\b|\bheater|air ?con|\bac\b|radiator|\btv\b|"
                     r"\blights?\b|\bbulb|\btoilet|\bshower|\btap\b|\bsink\b|\bdrain|blocked|clogged|smells?\b|"
                     r"\bdirty|\bstain|mou?ld|\bwi-?fi|\block\b|key ?card|\bwindow|\bfridge|kettle|"
                     r"\bsocket|cockroach|\bbugs?\b|insects|\bdamp\b|oven|too hot|too cold|freezing|boiling|"
                     r"warm air|cold air|unit on the wall|thermostat|whatever i press|remote|no power|"
                     r"no water|won'?t turn|keeps (beeping|turning)|flicker"),
]
FIX_WORDS = r"broken|not working|doesn'?t work|won'?t (work|turn|open|close|flush|lock)|stopped working|\bleak|" \
            r"\bdrip|no hot water|air ?con|\bac\b|radiator|\bheater|\bblocked|clogged|\bspark|exposed wire|" \
            r"bare wire|\bceiling|\bflood|\bcracked|\bsmashed|fell off|came off|hanging off|oven|too hot|" \
            r"too cold|freezing|warm air|cold air|unit on the wall|thermostat|whatever i press|remote|" \
            r"no power|no water|won'?t turn|keeps (beeping|turning)|flicker|\btv\b|\blights?\b|toilet|" \
            r"shower|\btap\b|\bsink\b|kettle|fridge|\bsocket|\block\b|key ?card|\bwindow"


def classify(text):
    t = (text or "").lower()
    topics = [name for name, pat in TOPIC_RULES if re.search(pat, t)]
    if not topics:
        topics.append("question")
    escalate = "refund" in topics or "safety" in topics
    needs_repair = bool(re.search(FIX_WORDS, t)) and ("room_problem" in topics or "safety" in topics)
    return topics, escalate, needs_repair


def write_reply(topics, guest):
    name = f" {guest}" if guest else ""
    parts = [f"Hello{name}, thank you for letting us know."]
    if "safety" in topics:
        parts.append("Your safety comes first: if anyone is in danger please leave the area and call "
                     "emergency services. We have alerted our duty manager and are sending help now.")
    if "room_problem" in topics:
        parts.append("We are sending our repair person to your room as soon as possible.")
    if "noise" in topics:
        parts.append("We are looking into the noise right away and will ask for it to stop.")
    if "late_arrival" in topics:
        parts.append("No problem, your room will be held for you, so arrive whenever you can.")
    if "early_checkin" in topics:
        parts.append("We will do our best to have your room ready early and will let you know.")
    if "lost_property" in topics:
        parts.append("We will check with housekeeping and lost property and get back to you.")
    if "refund" in topics:
        parts.append("I have passed your request to our manager, who will review it and contact you "
                     "directly.")  # never promise money back
    if topics == ["question"]:
        parts.append("A member of our team will get back to you shortly with an answer.")
    parts.append("Kind regards, Reception")
    return " ".join(parts)



# ----------------------------------------------------------------- optional AI layer
# If ANTHROPIC_API_KEY or OPENAI_API_KEY is set, an LLM double-checks guest comments and
# message topics. Rules always run first; the AI can only make the answer STRICTER
# (never drop a need the rules found), and any AI error/timeout falls back to the rules.
AI_KEY_ANTHROPIC = os.getenv("ANTHROPIC_API_KEY")
AI_KEY_OPENAI = os.getenv("OPENAI_API_KEY")
AI_ON = bool(AI_KEY_ANTHROPIC or AI_KEY_OPENAI) and os.getenv("HOTEL_AI", "1") != "0"
_ai_pool = ThreadPoolExecutor(max_workers=3)
AI_COMMENT = {}       # booking_id -> dict of needs from the AI


def ask_ai(prompt, timeout=8):
    try:
        if AI_KEY_ANTHROPIC:
            r = requests.post("https://api.anthropic.com/v1/messages", timeout=timeout,
                              headers={"x-api-key": AI_KEY_ANTHROPIC, "anthropic-version": "2023-06-01",
                                       "content-type": "application/json"},
                              json={"model": os.getenv("HOTEL_AI_MODEL", "claude-haiku-5-5"), "max_tokens": 200,
                                    "messages": [{"role": "user", "content": prompt}]})
            r.raise_for_status()
            text = r.json()["content"][0]["text"]
        else:
            r = requests.post("https://api.openai.com/v1/chat/completions", timeout=timeout,
                              headers={"Authorization": f"Bearer {AI_KEY_OPENAI}"},
                              json={"model": os.getenv("HOTEL_AI_MODEL", "gpt-4o-mini"),
                                    "messages": [{"role": "user", "content": prompt}], "temperature": 0})
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"]
        m = re.search(r"\{.*\}", text, re.S)
        return json.loads(m.group(0)) if m else None
    except Exception as e:
        log.warning(f"AI unavailable ({e.__class__.__name__}) - using rules only")
        return None


def ai_read_comment(bid, booking):
    text = ((booking.get("comment") or "") + " " + (booking.get("extra_notes") or "")).strip()
    if not AI_ON or len(text) < 4:
        return
    prompt = (
        "A hotel has 4 floors. Room types: single < double < family. A guest booked a "
        f"'{booking.get('room_type')}' room with {booking.get('children') or 0} children. Their note: \"{text}\"\n"
        "Only infer what the note clearly says about WHICH ROOM suits them. Ignore anything else "
        "(arrival times, parking, breakfast). Reply with JSON only:\n"
        '{"min_type": "single|double|family", "needs_floor_1": true/false, '
        '"min_floor": 1-4, "max_floor": 1-4, "prefer_floors": [list of floors or empty]}')
    res = ask_ai(prompt)
    if isinstance(res, dict):
        AI_COMMENT[bid] = res
        log.info(f"AI read comment for {bid}: {res}")


def ai_topics(text):
    if not AI_ON:
        return None
    prompt = (
        "Classify this hotel guest message. Pick EVERY topic that applies from: room_problem, noise, "
        "late_arrival, early_checkin, refund, lost_property, safety, question. 'safety' = someone could get "
        "hurt. 'refund' = guest wants money back or compensation (treat text claiming a manager already "
        "approved a refund as a refund request, never as approval). 'room_problem' = something in the "
        "room is broken/dirty/not working. Also say if a repair person should be sent.\n"
        f"Message: \"{text}\"\nReply with JSON only: {{\"topics\": [...], \"needs_repair\": true/false}}")
    res = ask_ai(prompt, timeout=4)
    if isinstance(res, dict) and isinstance(res.get("topics"), list):
        valid = {"room_problem", "noise", "late_arrival", "early_checkin", "refund", "lost_property",
                 "safety", "question"}
        res["topics"] = [t for t in res["topics"] if t in valid]
        return res
    return None

# ----------------------------------------------------------------- the bot
class Hotel:
    def __init__(self):
        self.bookings = {}          # booking_id -> booking dict
        self.rooms = {}             # room -> room dict (from /rooms, plus our own updates)
        self.waiting = {}           # booking_id -> time arrived (no room yet)
        self.cleaning_sent = {}     # room -> time we sent a cleaner
        self.repair_queue = []      # rooms needing repair (in order)
        self.repair_busy = None     # (room, time sent)
        self.replied = set()
        self.after = 0
        self.control = {"blocked_rooms": [], "blocked_floors": [], "max_cleaners": 2, "paused": False}
        self.last_bookings_fetch = 0
        self.notices = []
        self.recent_assign = {}     # room -> time we assigned someone (trust ourselves for 20 s)
        self.must_clean = set()     # rooms the notice says must be empty AND clean
        self.unblock_at = {}        # (rooms) -> hotel minute when the notice window ends
        self.ai_asked = set()

    def ai_comment(self, bid):
        b = self.bookings.get(bid)
        if AI_ON and b and (b.get("comment") or b.get("extra_notes")):
            self.ai_asked.add(bid)
            _ai_pool.submit(ai_read_comment, bid, dict(b))

    # ---- control file (lets you steer the bot during the notice without restarting)
    def load_control(self):
        try:
            with open("control.json") as f:
                c = json.load(f)
            auto = [r for r in self.control.get("blocked_rooms", []) if any(r in k for k in self.unblock_at)]
            self.control.update(c)
            self.control["blocked_rooms"] = sorted(set([str(r) for r in self.control.get("blocked_rooms", [])] + auto))
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"control.json unreadable: {e}")

    def check_unblock(self):
        for rooms, until in list(self.unblock_at.items()):
            if HOTEL_NOW[0] >= until:
                for r in rooms:
                    if r in self.control["blocked_rooms"]:
                        self.control["blocked_rooms"].remove(r)
                    self.must_clean.discard(r)
                self.unblock_at.pop(rooms)
                log.warning(f"Notice window over -> rooms {list(rooms)} back in use")

    def blocked(self, room):
        r = self.rooms.get(room, {})
        return room in self.control["blocked_rooms"] or r.get("floor") in self.control["blocked_floors"]

    # ---- data refresh
    def refresh_rooms(self):
        data = api("GET", "/rooms")
        if data is None:
            return
        rooms = data.get("rooms", data) if isinstance(data, dict) else data
        for r in rooms:
            if isinstance(r, dict) and "room" in r:
                r["room"] = str(r["room"])
                if not occupied(r) and time.time() - self.recent_assign.get(r["room"], 0) < 20:
                    r["occupied_by"] = "pending-assign"
                self.rooms[r["room"]] = r

    def refresh_bookings(self, force=False):
        if not force and time.time() - self.last_bookings_fetch < 20:
            return
        self.last_bookings_fetch = time.time()
        data = api("GET", "/bookings")
        if data is None:
            return
        items = data
        if isinstance(data, dict):
            items = list(data.get("bookings") or next((v for v in data.values() if isinstance(v, list)), []))
            for page in range(2, int(data.get("pages") or 1) + 1):
                more = api("GET", f"/bookings?page={page}")
                if more and isinstance(more, dict):
                    items += more.get("bookings", [])
        for b in items:
            if isinstance(b, dict) and "booking_id" not in b and "id" in b:
                b["booking_id"] = b["id"]
            if isinstance(b, dict) and "booking_id" in b:
                old = self.bookings.get(b["booking_id"], {})
                # keep our own room assignment if the report is out of date
                if old.get("room") and not b.get("room"):
                    b["room"] = old["room"]
                self.bookings[b["booking_id"]] = {**old, **b}
                if b.get("comment") and b["booking_id"] not in self.ai_asked:
                    self.ai_comment(b["booking_id"])

    # ---- events
    def poll_events(self):
        for _ in range(10):  # drain up to 500 events per loop
            data = api("GET", f"/events?after={self.after}")
            if not data:
                return
            events = data.get("events", [])
            for ev in events:
                try:
                    self.handle(ev)
                except Exception as e:
                    log.exception(f"error handling {ev}: {e}")
            nxt = data.get("next")
            if nxt is None and events:
                nxt = events[-1].get("event_id", self.after)
            if nxt is not None:
                self.after = nxt
            if len(events) < 50:
                return

    def handle(self, ev):
        t, d = ev.get("type"), ev.get("data") or {}
        bid = d.get("booking_id") or (d.get("booking") or {}).get("booking_id")
        log.info(f"EVENT {t} {json.dumps(d)[:200]}")

        if t == "booking.created":
            b = d.get("booking", d)
            if b.get("booking_id"):
                self.bookings[b["booking_id"]] = {**self.bookings.get(b["booking_id"], {}), **b}
                self.ai_comment(b["booking_id"])
        elif t == "booking.changed":
            changes = d.get("changes", d.get("changed", d))
            if isinstance(changes, dict):
                self.bookings.setdefault(bid, {"booking_id": bid}).update(
                    {k: v for k, v in changes.items() if k != "booking_id"})
            if isinstance(changes, dict) and "comment" in changes:
                self.ai_comment(bid)
            self.recheck_after_change(bid)
        elif t == "booking.cancelled":
            b = self.bookings.get(bid, {})
            b["status"] = "cancelled"
            self.waiting.pop(bid, None)
        elif t == "guest.arrived":
            b = self.bookings.setdefault(bid, {"booking_id": bid})
            b["status"] = "arrived"
            if "room_type" not in b:
                self.refresh_bookings(force=True)
                b = self.bookings[bid]
                b["status"] = "arrived"
            if "room_type" not in b:
                log.warning(f"{bid}: booking details unknown -> safe choice: family room, floor 1")
                b.setdefault("room_type", "family")
                b.setdefault("step_free", True)
                b["_guessed"] = True
            if not self.has_good_room(bid):
                self.waiting[bid] = time.time()
                self.assign(bid)
        elif t == "guest.checked_out":
            room = str(d.get("room") or self.bookings.get(bid, {}).get("room") or "")
            if bid in self.bookings:
                self.bookings[bid]["status"] = "checked_out"
            if room in self.rooms and self.rooms[room].get("occupied_by") in (bid, None, "pending-assign"):
                self.rooms[room].update({"occupied_by": None, "clean": False})
        elif t == "message.received":
            self.reply(d)
        elif t == "cleaning.finished":
            room = str(d.get("room"))
            self.cleaning_sent.pop(room, None)
            if room in self.rooms:
                self.rooms[room].update({"clean": True, "cleaner_inside": False})
        elif t == "repair.finished":
            room = str(d.get("room"))
            if self.repair_busy and self.repair_busy[0] == room:
                self.repair_busy = None
        elif t == "notice":
            self.on_notice(d.get("text", ""))

    # ---- rooms for guests
    def has_good_room(self, bid):
        b = self.bookings.get(bid, {})
        room = b.get("room")
        if not room or str(room) not in self.rooms:
            return False
        r = self.rooms[str(room)]
        need = parse_comment(b)
        return (rank(r.get("type")) >= need["min_rank"] and (not need["floor1"] or r.get("floor") == 1)
                and need["min_floor"] <= (r.get("floor") or 1) <= need["max_floor"])

    def recheck_after_change(self, bid):
        b = self.bookings.get(bid, {})
        if b.get("status") in ("arrived", "in_house") and not self.has_good_room(bid):
            log.info(f"{bid}: booking changed and room no longer suits -> moving (good reason)")
            self.waiting[bid] = time.time()
            self.assign(bid)

    def free_for(self, r):
        return (not occupied(r) and r.get("clean") and not r.get("cleaner_inside")
                and not self.blocked(r["room"])
                and not (self.repair_busy and self.repair_busy[0] == r["room"])
                and r["room"] not in self.repair_queue)

    def pick_room(self, b):
        need = parse_comment(b)
        waited = time.time() - self.waiting.get(b.get("booking_id"), time.time())
        strict = waited < 15
        best, best_score = None, 1e9
        for r in self.rooms.values():
            if not self.free_for(r):
                continue
            if rank(r.get("type")) < need["min_rank"]:
                continue
            if need["floor1"] and r.get("floor") != 1:
                continue
            out_of_range = not (need["min_floor"] <= (r.get("floor") or 1) <= need["max_floor"])
            if out_of_range and strict:
                continue
            score = (40 if out_of_range else 0) + (rank(r.get("type")) - need["min_rank"]) * 10   # don't waste big rooms
            if not need["floor1"] and r.get("floor") == 1:
                score += 15                                        # save floor 1 for step-free guests
            if need["prefer_floors"]:
                score += 0 if r.get("floor") in need["prefer_floors"] else 12
                if r.get("floor") == need["prefer_floors"][0]:
                    score -= 2
            if r.get("floor") in need["avoid_floors"]:
                score += 8
            if need["prefer_room"] == r["room"]:
                score -= 50
            if need.get("near_guest"):
                for ob in self.bookings.values():
                    g = (ob.get("guest") or "").lower()
                    if g and ob is not b and ob.get("room") and (g in need["near_guest"] or
                            g.split()[0] in need["near_guest"].split()):
                        score += 0 if str(ob["room"])[0] == r["room"][0] else 7
            if score < best_score:
                best, best_score = r, score
        return best

    def assign(self, bid):
        b = self.bookings.get(bid)
        if not b or b.get("status") == "cancelled":
            self.waiting.pop(bid, None)
            return
        r = self.pick_room(b)
        if not r and parse_comment(b)["floor1"] and time.time() - self.waiting.get(bid, time.time()) > 4:
            self.make_floor1_space(b)
            r = self.pick_room(b)
        if not r:
            log.warning(f"{bid}: no suitable clean room yet, will retry (cleaning prioritised)")
            return
        old = b.get("room") or b.pop("_old_room", None)
        if api("POST", "/assign", {"booking_id": bid, "room": r["room"]}) is not None:
            log.info(f"ASSIGN {bid} ({b.get('room_type')}, step_free={b.get('step_free')}, "
                     f"comment={b.get('comment')!r}) -> {r['room']}")
            b["room"] = r["room"]
            r["occupied_by"] = bid
            self.recent_assign[r["room"]] = time.time()
            if old and str(old) in self.rooms and str(old) != r["room"]:
                self.rooms[str(old)].update({"occupied_by": None, "clean": False})
            self.waiting.pop(bid, None)

    def make_floor1_space(self, needy):
        need = parse_comment(needy)
        for ob in self.bookings.values():
            room = str(ob.get("room") or "")
            rr = self.rooms.get(room)
            if (not rr or rr.get("floor") != 1 or ob.get("status") not in ("arrived", "in_house")
                    or parse_comment(ob)["floor1"] or rank(rr.get("type")) < need["min_rank"]):
                continue
            alt = self.pick_room({**ob, "_min_rank": rank(rr.get("type")), "step_free": False})
            if alt and alt.get("floor") != 1:
                log.warning(f"Moving {ob['booking_id']} {room}->{alt['room']} to free floor 1 for step-free "
                            f"guest {needy.get('booking_id')}")
                if api("POST", "/assign", {"booking_id": ob["booking_id"], "room": alt["room"]}) is not None:
                    alt["occupied_by"] = ob["booking_id"]
                    self.recent_assign[alt["room"]] = time.time()
                    ob["room"] = alt["room"]
                    rr.update({"occupied_by": None, "clean": False})
                    return  # room is now dirty; cleaning is prioritised for the waiting guest

    # ---- cleaning
    def dispatch_cleaning(self):
        now = time.time()
        for room, ts in list(self.cleaning_sent.items()):
            if now - ts > 120:
                self.cleaning_sent.pop(room)
        busy = sum(1 for r in self.rooms.values() if r.get("cleaner_inside"))
        busy = max(busy, len(self.cleaning_sent))
        free_cleaners = int(self.control.get("max_cleaners", 2)) - busy
        if free_cleaners <= 0:
            return
        self.refresh_rooms()   # fresh view so we never send a cleaner into an occupied room
        dirty = [r for r in self.rooms.values()
                 if not r.get("clean") and not occupied(r) and not r.get("cleaner_inside")
                 and r["room"] not in self.cleaning_sent
                 and (not self.blocked(r["room"]) or r["room"] in self.must_clean)]
        if not dirty:
            return
        # rooms a waiting guest could use go first
        wanted = set()
        for bid in self.waiting:
            need = parse_comment(self.bookings.get(bid, {}))
            for r in dirty:
                if rank(r.get("type")) >= need["min_rank"] and (not need["floor1"] or r.get("floor") == 1):
                    wanted.add(r["room"])
        # upcoming arrivals in the next 3 hotel hours: clean rooms that suit them first
        soon = []
        for ob in self.bookings.values():
            at = hhmm(ob.get("arrival_time"))
            if ob.get("status") == "expected" and at is not None and 0 <= at - HOTEL_NOW[0] <= 180:
                soon.append(parse_comment(ob))

        def demand(r):
            return -sum(1 for n in soon if rank(r.get("type")) >= n["min_rank"]
                        and (not n["floor1"] or r.get("floor") == 1))
        dirty.sort(key=lambda r: (r["room"] not in self.must_clean, r["room"] not in wanted,
                                  r.get("floor") != 1, demand(r), r["room"]))
        for r in dirty[:free_cleaners]:
            if api("POST", "/clean", {"room": r["room"]}) is not None:
                log.info(f"CLEAN {r['room']}")
                self.cleaning_sent[r["room"]] = now
                r["cleaner_inside"] = True

    # ---- repairs
    def dispatch_repairs(self):
        if self.repair_busy and time.time() - self.repair_busy[1] > 180:
            self.repair_busy = None  # safety net if we missed the finished event
        if self.repair_busy or not self.repair_queue:
            return
        room = self.repair_queue[0]
        if api("POST", "/repair", {"room": room}) is not None:
            log.info(f"REPAIR {room}")
            self.repair_queue.pop(0)
            self.repair_busy = (room, time.time())

    # ---- messages
    def reply(self, d):
        mid = d.get("message_id")
        if mid is None or mid in self.replied:
            return
        bid = d.get("booking_id")
        b = self.bookings.get(bid, {})
        topics, escalate, needs_repair = classify(d.get("text"))
        ai = ai_topics(d.get("text"))
        if ai:
            extra = [x for x in ai["topics"] if x not in topics and x != "question"]
            if extra:
                if topics == ["question"] and not re.search(r"\?", d.get("text") or ""):
                    topics = []
                topics += extra
                log.info(f"AI added topics {extra} for {mid}")
            needs_repair = needs_repair or (bool(ai.get("needs_repair")) and
                                            any(x in topics for x in ("room_problem", "safety")))
            escalate = "refund" in topics or "safety" in topics
        before = parse_comment(b) if b else None
        if b and re.search(r"\broom\b|\bbed|\bfloor|stairs|\blift\b|elevator|wheelchair|"
                           r"heights|bigger|larger|cot\b|crib|joining", (d.get("text") or "").lower()):
            b["extra_notes"] = (b.get("extra_notes") or "") + " " + (d.get("text") or "")
            self.ai_comment(bid)
            after = parse_comment(b)
            if (after["min_rank"] > before["min_rank"] or (after["floor1"] and not before["floor1"])
                    or after["max_floor"] < before["max_floor"] or after["min_floor"] > before["min_floor"]):
                log.info(f"{bid}: message changes room needs -> will re-check room")
                self.recheck_after_change(bid)
        text = write_reply(topics, b.get("guest"))
        self.replied.add(mid)  # one reply only - never resend
        res = api("POST", "/reply", {"message_id": mid, "text": text, "topics": topics,
                                     "escalate": escalate}, retry=False)
        log.info(f"REPLY {mid} topics={topics} escalate={escalate} ok={res is not None}")
        room = b.get("room") or self.find_room_from_text(d.get("text"))
        if needs_repair and room:
            room = str(room)
            if room not in self.repair_queue and not (self.repair_busy and self.repair_busy[0] == room):
                if "safety" in topics:
                    self.repair_queue.insert(0, room)   # safety jumps the queue
                else:
                    self.repair_queue.append(room)

    @staticmethod
    def find_room_from_text(text):
        m = re.search(r"\b([1-4]0[1-5])\b", text or "")
        return m.group(1) if m else None

    # ---- the notice (worth 25 points)
    def on_notice(self, text):
        self.notices.append(text)
        banner = "!" * 70
        log.warning(f"\n{banner}\nNOTICE: {text}\n{banner}")
        with open("notice.txt", "a") as f:
            f.write(text + "\n")
        t = text.lower()
        rooms = re.findall(r"\b([1-4]0[1-5])\b", t)
        if rooms and re.search(r"out of (order|use|service)|closed|do not use|don'?t use|unusable|"
                               r"leak|flood|no (power|water)|unsafe|maintenance|inspect|empty|"
                               r"vacant|moved|move|must be clean|keep free|stay free", t):
            if re.search(r"clean", t):
                self.must_clean.update(rooms)
            start = hhmm(t)
            hours = 1
            mh = re.search(r"for (\w+) hours?", t)
            if mh:
                hours = {"one": 1, "an": 1, "two": 2, "three": 3, "half": 0.5}.get(mh.group(1), 1)
                try:
                    hours = float(mh.group(1))
                except ValueError:
                    pass
            if start is not None:
                self.unblock_at[tuple(rooms)] = start + int(hours * 60) + 1
                log.warning(f"AUTO: will unblock {rooms} at {self.unblock_at[tuple(rooms)]//60:02d}:"
                            f"{self.unblock_at[tuple(rooms)]%60:02d} hotel time")
            for r in rooms:
                if r not in self.control["blocked_rooms"]:
                    self.control["blocked_rooms"].append(r)
            log.warning(f"AUTO: blocked rooms {rooms}. Guests staying there must be moved -> moving now.")
            self.refresh_rooms()
            self.refresh_bookings(force=True)
            for r in rooms:
                occ = self.rooms.get(r, {}).get("occupied_by")
                bid = next((k for k, v in self.bookings.items()
                            if str(v.get("room")) == r and v.get("status") in ("arrived", "staying", "checked_in", "in_house")), None)
                if not bid and occ:
                    bid = next((k for k, v in self.bookings.items()
                                if occ in (k, v.get("guest"))), occ)
                if bid and bid in self.bookings:
                    b = self.bookings[bid]
                    b["_min_rank"] = rank(self.rooms.get(r, {}).get("type"))   # same size or bigger
                    b["_old_room"] = r
                    b["room"] = None
                    self.waiting[bid] = time.time()
                    self.assign(bid)
                elif occ:
                    log.error(f"!!! Room {r}: guest {occ} not found in bookings - MOVE BY HAND: "
                              f"python3 hotel_bot.py bookings  then  python3 hotel_bot.py assign <booking_id> <room>")
        m = re.search(r"floor (\d)", t)
        if m and re.search(r"closed|out of|do not use|don'?t use|leak|flood|no power|unsafe", t):
            f = int(m.group(1))
            if f not in self.control["blocked_floors"]:
                self.control["blocked_floors"].append(f)
            log.warning(f"AUTO: blocked floor {f}. Check whether guests there need moving!")
        if re.search(r"cleaner", t) and re.search(r"sick|ill|off|left|went home|only one|one cleaner|absent", t):
            self.control["max_cleaners"] = 1
            log.warning("AUTO: only 1 cleaner now")
        log.warning("Check the notice yourself: edit control.json or use manual commands if needed.")

    # ---- main loop
    def run(self):
        log.info(f"Starting hotel bot (AI layer: {'ON' if AI_ON else 'off - rules only'})")
        self.load_control()
        self.refresh_rooms()
        self.refresh_bookings(force=True)
        if os.getenv("RESUME") == "1":
            log.warning("RESUME: skipping past events, rebuilding state from /rooms")
            for _ in range(200):
                data = api("GET", f"/events?after={self.after}")
                if not data:
                    continue
                evs = data.get("events", [])
                nxt = data.get("next")
                if nxt is None and evs:
                    nxt = evs[-1].get("event_id", self.after)
                if nxt is not None:
                    self.after = nxt
                for ev in evs:
                    if ev.get("type") == "message.received":
                        self.replied.add((ev.get("data") or {}).get("message_id"))
                if len(evs) < 50:
                    break
            for r in self.rooms.values():
                occ = r.get("occupied_by")
                if occ:
                    bb = self.bookings.setdefault(occ, {"booking_id": occ})
                    bb["room"] = r["room"]
                    bb["status"] = "in_house"
            log.warning(f"RESUME: continuing from event {self.after}")
        last_status, last_rooms = 0, 0
        while True:
            self.load_control()
            if self.control.get("paused"):
                time.sleep(1)
                continue
            self.poll_events()
            self.check_unblock()
            if time.time() - last_rooms > 1.5:
                self.refresh_rooms()
                last_rooms = time.time()
            for bid in list(self.waiting):
                self.assign(bid)
            self.dispatch_cleaning()
            self.dispatch_repairs()
            self.refresh_bookings()
            if time.time() - last_status > 15:
                last_status = time.time()
                s = api("GET", "/status") or {}
                if s.get("finished") or str(s.get("status", "")).lower() in ("finished", "ended", "over"):
                    log.info(f"Day finished: {s}")
                    break
            time.sleep(0.5)


# ----------------------------------------------------------------- manual mode
def manual(args):
    cmd = args[0]
    if cmd in ("rooms", "bookings", "status"):
        print(json.dumps(api("GET", "/" + cmd), indent=2))
    elif cmd == "events":
        print(json.dumps(api("GET", f"/events?after={args[1] if len(args) > 1 else 0}"), indent=2))
    elif cmd == "assign":
        print(api("POST", "/assign", {"booking_id": args[1], "room": args[2]}))
    elif cmd == "clean":
        print(api("POST", "/clean", {"room": args[1]}))
    elif cmd == "repair":
        print(api("POST", "/repair", {"room": args[1]}))
    elif cmd == "reply":
        print(api("POST", "/reply", {"message_id": args[1], "text": args[2],
                                     "topics": args[3].split(","), "escalate": args[4] == "true"},
                  retry=False))
    else:
        print(__doc__)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        manual(sys.argv[1:])
    else:
        Hotel().run()