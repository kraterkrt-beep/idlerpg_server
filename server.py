import json
import os
import random
import re
import threading
import time
from contextlib import closing
from typing import Optional

import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

DATABASE_URL = os.environ.get("DATABASE_URL", "")
ADMIN_NAME = os.environ.get("ADMIN_NAME", "").strip().lower()
MAX_GOLD_PER_SEC = float(os.environ.get("MAX_GOLD_PER_SEC", "1000000000"))
MAX_GPS = float(os.environ.get("MAX_GPS", "1000000000"))
OFFLINE_CAP_SECONDS = 8 * 3600
OFFLINE_MIN_SECONDS = 60
CHAT_KEEP = 200
CHAT_LIMIT = 50
CHAT_MAX_CHARS = 200
RANK_SIZE = 50
NAME_RE = re.compile(r"^[A-Za-z0-9_ ]{3,16}$")

UPGRADE_BASE = {"attack": 10, "health": 10, "speed": 25}
COST_GROWTH = 1.15
SKILL_TIERS = {
    "brute": 1, "quickstep": 1, "toughness": 1,
    "crit": 2, "vampiric": 2, "fortify": 2,
    "titan": 3, "blitz": 3, "midas": 3,
}
PET_TIERS = {
    "hare": 1, "slime": 1, "pup": 1,
    "falcon": 2, "turtle": 2, "wolf": 2,
    "phoenix": 3, "golem": 3, "dragonling": 3,
}
TIER_WEIGHTS = {1: 70, 2: 25, 3: 5}
MAX_EQUIPPED = 2
MAX_PETS = 2
KINDS = {
    "skill": {"valid": SKILL_TIERS, "owned": "owned", "equipped": "equipped", "max": MAX_EQUIPPED, "crates": "crates"},
    "pet": {"valid": PET_TIERS, "owned": "pet_owned", "equipped": "pet_equipped", "max": MAX_PETS, "crates": "pet_crates"},
}

LOCK = threading.Lock()
LAST_CHAT = {}

app = FastAPI(title="Idle RPG server")


def now():
    return time.time()


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def connect():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not set")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def init_db():
    with closing(connect()) as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS players (
                token TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                data TEXT NOT NULL,
                last_seen DOUBLE PRECISION NOT NULL,
                created DOUBLE PRECISION NOT NULL)"""
        )
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS players_name_lower ON players (lower(name))")
        c.execute(
            """CREATE TABLE IF NOT EXISTS chat (
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                name TEXT NOT NULL,
                text TEXT NOT NULL,
                ts DOUBLE PRECISION NOT NULL)"""
        )
        c.commit()


init_db()


def default_data():
    return {
        "gold": 0,
        "levels": {"attack": 0, "health": 0, "speed": 0},
        "owned": [], "equipped": [], "crates": 0,
        "pet_owned": [], "pet_equipped": [], "pet_crates": 0,
        "stage": 1, "enemy_index": 1, "gps": 0.0,
    }


def fetch_player(c, token):
    if len(token) < 16 or len(token) > 64:
        raise HTTPException(401, "Missing or invalid token")
    row = c.execute("SELECT token, name, data, last_seen FROM players WHERE token = %s", (token,)).fetchone()
    if row is None:
        raise HTTPException(401, "Unknown player. Log in again.")
    return {"token": row["token"], "name": row["name"], "data": json.loads(row["data"]), "last_seen": row["last_seen"]}


def store(c, p):
    t = now()
    c.execute("UPDATE players SET data = %s, last_seen = %s WHERE token = %s",
              (json.dumps(p["data"]), t, p["token"]))
    c.commit()
    p["last_seen"] = t


def validate_name(name):
    if name is None:
        raise HTTPException(400, "Name required")
    name = name.strip()
    if not NAME_RE.match(name):
        raise HTTPException(400, "Name must be 3-16 letters, numbers, _ or spaces")
    return name


def name_taken(c, name, own_token=None):
    row = c.execute("SELECT token FROM players WHERE lower(name) = lower(%s)", (name,)).fetchone()
    return row is not None and row["token"] != own_token


def is_admin(name):
    return bool(ADMIN_NAME) and name.lower() == ADMIN_NAME


def power(d):
    items = len(d["owned"]) + len(d["pet_owned"]) + len(d["equipped"]) + len(d["pet_equipped"])
    return int(d["stage"] * 10 + sum(d["levels"].values()) * 2 + items * 5)


def public_state(p, offline_gold=0):
    return {
        "name": p["name"],
        "data": p["data"],
        "server_time": now(),
        "is_admin": is_admin(p["name"]),
        "offline_gold": offline_gold,
    }


def roll_tier():
    r = random.uniform(0, sum(TIER_WEIGHTS.values()))
    acc = 0
    for tier, w in sorted(TIER_WEIGHTS.items()):
        acc += w
        if r <= acc:
            return tier
    return 1


class LoginIn(BaseModel):
    token: str
    name: Optional[str] = None


class RenameIn(BaseModel):
    name: str


class SyncIn(BaseModel):
    elapsed: float = 0
    gold_earned: int = 0
    stage: int = 1
    enemy_index: int = 1
    gps: float = 0
    crate_gained: int = 0
    pet_crate_gained: int = 0


class KeyIn(BaseModel):
    key: str


class CrateIn(BaseModel):
    kind: str


class EquipIn(BaseModel):
    kind: str
    id: str


class ChatIn(BaseModel):
    text: str


class AdminIn(BaseModel):
    command: str


@app.get("/")
def health():
    return {"status": "ok"}


@app.post("/api/login")
def login(body: LoginIn):
    token = body.token.strip()
    if len(token) < 16 or len(token) > 64:
        raise HTTPException(400, "Bad token")
    with LOCK, closing(connect()) as c:
        row = c.execute("SELECT token, name, data, last_seen FROM players WHERE token = %s", (token,)).fetchone()
        if row is None:
            name = validate_name(body.name)
            if name_taken(c, name):
                raise HTTPException(409, "That name is taken")
            t = now()
            c.execute("INSERT INTO players (token, name, data, last_seen, created) VALUES (%s, %s, %s, %s, %s)",
                      (token, name, json.dumps(default_data()), t, t))
            c.commit()
            p = {"token": token, "name": name, "data": default_data(), "last_seen": t}
            return public_state(p)
        p = {"token": row["token"], "name": row["name"], "data": json.loads(row["data"]), "last_seen": row["last_seen"]}
        away = now() - p["last_seen"]
        gained = 0
        if away >= OFFLINE_MIN_SECONDS:
            gained = int(min(p["data"]["gps"], MAX_GPS) * min(away, OFFLINE_CAP_SECONDS))
            p["data"]["gold"] += gained
        store(c, p)
        return public_state(p, gained)


@app.get("/api/state")
def state(x_token: str = Header(default="")):
    with closing(connect()) as c:
        p = fetch_player(c, x_token)
        return public_state(p)


@app.post("/api/rename")
def rename(body: RenameIn, x_token: str = Header(default="")):
    with LOCK, closing(connect()) as c:
        p = fetch_player(c, x_token)
        name = validate_name(body.name)
        if name_taken(c, name, p["token"]):
            raise HTTPException(409, "That name is taken")
        c.execute("UPDATE players SET name = %s WHERE token = %s", (name, p["token"]))
        c.commit()
        p["name"] = name
        store(c, p)
        return public_state(p)


@app.post("/api/sync")
def sync(body: SyncIn, x_token: str = Header(default="")):
    with LOCK, closing(connect()) as c:
        p = fetch_player(c, x_token)
        d = p["data"]
        elapsed = clamp(body.elapsed, 0, 120)
        gold = clamp(body.gold_earned, 0, (elapsed + 5) * MAX_GOLD_PER_SEC)
        d["gold"] += int(gold)
        d["stage"] = max(d["stage"], int(clamp(body.stage, 1, 100000)))
        d["enemy_index"] = int(clamp(body.enemy_index, 1, 10))
        d["gps"] = clamp(body.gps, 0, MAX_GPS)
        d["crates"] += int(clamp(body.crate_gained, 0, 5))
        d["pet_crates"] += int(clamp(body.pet_crate_gained, 0, 5))
        store(c, p)
        return public_state(p)


@app.post("/api/buy")
def buy(body: KeyIn, x_token: str = Header(default="")):
    with LOCK, closing(connect()) as c:
        p = fetch_player(c, x_token)
        d = p["data"]
        if body.key not in UPGRADE_BASE:
            raise HTTPException(400, "Unknown upgrade")
        cost = int(UPGRADE_BASE[body.key] * COST_GROWTH ** d["levels"][body.key])
        if d["gold"] < cost:
            raise HTTPException(400, "Not enough gold")
        d["gold"] -= cost
        d["levels"][body.key] += 1
        store(c, p)
        return public_state(p)


@app.post("/api/crate")
def open_crate(body: CrateIn, x_token: str = Header(default="")):
    if body.kind not in KINDS:
        raise HTTPException(400, "Unknown crate type")
    kind = KINDS[body.kind]
    with LOCK, closing(connect()) as c:
        p = fetch_player(c, x_token)
        d = p["data"]
        if d[kind["crates"]] <= 0:
            raise HTTPException(400, "No crates")
        d[kind["crates"]] -= 1
        tier = roll_tier()
        pool = [k for k, v in kind["valid"].items() if v == tier]
        item = random.choice(pool)
        duplicate = item in d[kind["owned"]]
        gold = 0
        if duplicate:
            gold = 100 * d["stage"]
            d["gold"] += gold
        else:
            d[kind["owned"]].append(item)
        store(c, p)
        return {"item": item, "tier": tier, "duplicate": duplicate, "gold": gold, "state": public_state(p)}


@app.post("/api/equip")
def equip(body: EquipIn, x_token: str = Header(default="")):
    if body.kind not in KINDS:
        raise HTTPException(400, "Unknown type")
    kind = KINDS[body.kind]
    with LOCK, closing(connect()) as c:
        p = fetch_player(c, x_token)
        d = p["data"]
        if body.id not in d[kind["owned"]]:
            raise HTTPException(400, "You don't own that")
        eq = d[kind["equipped"]]
        if body.id in eq:
            eq.remove(body.id)
        elif len(eq) >= kind["max"]:
            raise HTTPException(400, "Unequip one first (max %d)" % kind["max"])
        else:
            eq.append(body.id)
        store(c, p)
        return public_state(p)


@app.post("/api/reset")
def reset(x_token: str = Header(default="")):
    with LOCK, closing(connect()) as c:
        p = fetch_player(c, x_token)
        p["data"] = default_data()
        store(c, p)
        return public_state(p)


@app.post("/api/chat")
def post_chat(body: ChatIn, x_token: str = Header(default="")):
    with LOCK, closing(connect()) as c:
        p = fetch_player(c, x_token)
        text = body.text.strip()[:CHAT_MAX_CHARS]
        if not text:
            raise HTTPException(400, "Empty message")
        t = now()
        if t - LAST_CHAT.get(p["token"], 0) < 1:
            raise HTTPException(429, "Slow down")
        LAST_CHAT[p["token"]] = t
        c.execute("INSERT INTO chat (name, text, ts) VALUES (%s, %s, %s)", (p["name"], text, t))
        c.execute("DELETE FROM chat WHERE id <= (SELECT MAX(id) FROM chat) - %s", (CHAT_KEEP,))
        c.commit()
        return {"ok": True}


@app.get("/api/chat")
def get_chat(since: int = 0, x_token: str = Header(default="")):
    with closing(connect()) as c:
        fetch_player(c, x_token)
        rows = c.execute("SELECT id, name, text, ts FROM chat WHERE id > %s ORDER BY id DESC LIMIT %s",
                         (since, CHAT_LIMIT)).fetchall()
        return {"messages": [dict(r) for r in reversed(rows)]}


@app.get("/api/ranking")
def ranking(x_token: str = Header(default="")):
    with closing(connect()) as c:
        fetch_player(c, x_token)
        rows = c.execute("SELECT name, data FROM players").fetchall()
        entries = []
        for r in rows:
            d = json.loads(r["data"])
            entries.append({"name": r["name"], "power": power(d), "stage": d["stage"]})
        entries.sort(key=lambda e: (-e["power"], e["name"].lower()))
        return {"entries": entries[:RANK_SIZE]}


def parse_amount(s):
    if not s.isdigit():
        raise ValueError("Amount must be a whole number")
    return min(int(s), 10 ** 12)


def resolve_items(kind, arg):
    valid = KINDS[kind]["valid"]
    if arg == "all":
        return list(valid)
    if arg in valid:
        return [arg]
    raise ValueError("Unknown %s: %s" % (kind, arg))


def grant(d, kind, arg):
    owned = d[KINDS[kind]["owned"]]
    ids = resolve_items(kind, arg)
    for item in ids:
        if item not in owned:
            owned.append(item)
    return "Granted %d %s(s)" % (len(ids), kind)


def revoke(d, kind, arg):
    cfg = KINDS[kind]
    owned = d[cfg["owned"]]
    eq = d[cfg["equipped"]]
    ids = resolve_items(kind, arg)
    for item in ids:
        if item in owned:
            owned.remove(item)
        if item in eq:
            eq.remove(item)
    return "Removed %d %s(s)" % (len(ids), kind)


def apply_command(d, text):
    tokens = text.lower().split()
    if not tokens:
        raise ValueError("Empty command")
    head = tokens[0]
    if head.isdigit() and len(tokens) == 1:
        d["gold"] += parse_amount(head)
        return "Added %s gold" % head
    if head == "gold" and len(tokens) == 2:
        d["gold"] += parse_amount(tokens[1])
        return "Added %s gold" % tokens[1]
    if head in KINDS and len(tokens) == 2:
        return grant(d, head, tokens[1])
    if head.endswith("crate") and head[:-5] in KINDS and len(tokens) == 2:
        key = KINDS[head[:-5]]["crates"]
        d[key] += parse_amount(tokens[1])
        return "Added %s %s crate(s)" % (tokens[1], head[:-5])
    if head == "remove" and len(tokens) == 3:
        kind, arg = tokens[1], tokens[2]
        if kind == "gold":
            d["gold"] = max(0, d["gold"] - parse_amount(arg))
            return "Removed %s gold" % arg
        if kind in KINDS:
            return revoke(d, kind, arg)
        if kind.endswith("crate") and kind[:-5] in KINDS:
            key = KINDS[kind[:-5]]["crates"]
            d[key] = max(0, d[key] - parse_amount(arg))
            return "Removed %s %s crate(s)" % (arg, kind[:-5])
    raise ValueError("Unknown command. Try: 500 | skill brute | pet all | skillcrate 3 | remove gold 100 | remove skill all")


@app.post("/api/admin")
def admin(body: AdminIn, x_token: str = Header(default="")):
    with LOCK, closing(connect()) as c:
        p = fetch_player(c, x_token)
        if not is_admin(p["name"]):
            raise HTTPException(403, "Not allowed")
        text = body.command.strip()
        target = p
        if text.startswith("@"):
            parts = text.split(None, 1)
            tname = parts[0][1:]
            text = parts[1] if len(parts) > 1 else ""
            row = c.execute("SELECT token, name, data, last_seen FROM players WHERE lower(name) = lower(%s)",
                            (tname,)).fetchone()
            if row is None:
                return {"ok": False, "message": "No player named %s" % tname}
            target = {"token": row["token"], "name": row["name"],
                      "data": json.loads(row["data"]), "last_seen": row["last_seen"]}
        try:
            msg = apply_command(target["data"], text)
        except ValueError as e:
            return {"ok": False, "message": str(e)}
        store(c, target)
        if target is not p:
            msg = "%s (%s)" % (msg, target["name"])
        return {"ok": True, "message": msg}
