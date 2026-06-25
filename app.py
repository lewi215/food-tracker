import base64
import json
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import anthropic
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "food.db"
MEAL_ORDER = ["Breakfast", "Lunch", "Dinner", "Snack"]

# Load config (copy config.example.json → config.json and fill in your values)
_CONFIG_PATH = BASE_DIR / "config.json"
_FALLBACK_CONFIG = Path("/home/lewi/flashcard-app/config.json")

def _load_config():
    for p in (_CONFIG_PATH, _FALLBACK_CONFIG):
        if p.exists():
            return json.loads(p.read_text())
    return {}

_cfg = _load_config()
WEEKLY_BUDGET = float(_cfg.get("weekly_budget", 75.00))
VAULT_DAILY = Path(_cfg.get("vault_path", "/home/lewi/Documents/Lockbox")) / "01_Capture/Daily"


# ── Config / AI ──────────────────────────────────────────────────────

def get_api_key():
    return _cfg.get("anthropic_api_key", "")


def ai_client():
    return anthropic.Anthropic(api_key=get_api_key())


# ── Database ────────────────────────────────────────────────────────

def get_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    with get_db() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                item TEXT NOT NULL,
                store TEXT,
                cost REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                meal_type TEXT NOT NULL,
                description TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pantry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                quantity REAL NOT NULL,
                unit TEXT NOT NULL,
                total_portions INTEGER NOT NULL,
                used_portions INTEGER DEFAULT 0,
                cost REAL,
                added_date TEXT NOT NULL,
                notes TEXT
            );
        """)


# ── Week helpers ─────────────────────────────────────────────────────

def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def week_range(d: date):
    start = week_start(d)
    return start, start + timedelta(days=6)


# ── Obsidian sync ────────────────────────────────────────────────────

def sync_to_obsidian(day_str: str):
    note_path = VAULT_DAILY / f"{day_str}.md"
    if not note_path.exists():
        return

    with get_db() as db:
        purchases = db.execute(
            "SELECT item, store, cost FROM purchases WHERE day=? ORDER BY id", (day_str,)
        ).fetchall()
        meals = db.execute(
            "SELECT meal_type, description FROM meals WHERE day=? ORDER BY id", (day_str,)
        ).fetchall()

    grocery_rows = "\n".join(
        f"| {p['item']} | {p['store'] or ''} | ${p['cost']:.2f} |"
        for p in purchases
    ) or "|  |  |  |"

    total_spent = sum(p["cost"] for p in purchases)

    meal_map = {}
    for m in meals:
        meal_map.setdefault(m["meal_type"], []).append(m["description"])

    meal_rows = "\n".join(
        f"| {mt} | {', '.join(meal_map.get(mt, ['']))} |"
        for mt in MEAL_ORDER
    )

    food_section = f"""---
### 🛒 Food Log

#### Groceries & Purchases
| Item | Store | Cost ($) |
|------|-------|----------|
{grocery_rows}

**Total spent today:** ${total_spent:.2f}

#### Meals
| Meal | What I ate |
|------|------------|
{meal_rows}

"""

    content = note_path.read_text()
    start_marker = "### 🛒 Food Log"
    end_marker = "### 🧾What have you been thinking about?"

    if start_marker in content and end_marker in content:
        before = content[: content.index(start_marker) - 4]
        after = content[content.index(end_marker):]
        note_path.write_text(before + food_section + after)
    elif end_marker in content:
        idx = content.index(end_marker)
        note_path.write_text(content[:idx] + food_section + content[idx:])


# ── AI analysis ──────────────────────────────────────────────────────

ANALYZE_PROMPT = """You are analyzing a food photo for a simple personal food tracker.

Determine if this photo shows:
A) A meal the person is eating right now
B) Groceries they just bought

Return ONLY valid JSON in this exact format, nothing else:
{
  "type": "meal" or "groceries",
  "description": "short natural description of what you see",
  "items": [
    {
      "name": "item name (simple, no brand needed)",
      "quantity": <number>,
      "unit": "pieces/lbs/oz/cups/bags/cans/bunch/pack/etc",
      "estimated_portions": <how many meals worth is this>,
      "notes": "short tip about using/storing this, or empty string"
    }
  ]
}

For a meal: list the main food components you can see being eaten.
For groceries: list each distinct grocery item visible.
Keep names simple (e.g. "chicken breast", "brown rice", "broccoli").
For portions, be realistic: a chicken breast = 1 portion, 1 lb ground beef = 3-4 portions."""


@app.route("/api/analyze", methods=["POST"])
def analyze_photo():
    data = request.json
    image_b64 = data.get("image")
    if not image_b64:
        return jsonify({"error": "No image provided"}), 400

    if "," in image_b64:
        image_b64 = image_b64.split(",", 1)[1]

    try:
        client = ai_client()
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=1024,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": image_b64,
                        },
                    },
                    {"type": "text", "text": ANALYZE_PROMPT},
                ],
            }],
        )
        text = response.content[0].text.strip()
        # Strip markdown code fences if present
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        result = json.loads(text)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/recipes")
def get_recipes():
    with get_db() as db:
        items = db.execute(
            "SELECT name, quantity, unit, total_portions - used_portions AS remaining FROM pantry WHERE total_portions > used_portions ORDER BY remaining ASC"
        ).fetchall()

    if not items:
        return jsonify({"recipes": [], "message": "Add items to your pantry first."})

    pantry_list = "\n".join(
        f"- {r['name']}: {r['remaining']} portions left ({r['quantity']} {r['unit']})"
        for r in items
    )

    prompt = f"""I have these ingredients in my pantry:
{pantry_list}

Suggest 3 simple, practical recipes I can make with what I have. Prioritize ingredients with fewer portions left (use those up first to avoid waste).

Keep recipes very simple — minimal steps, no fancy techniques. Return ONLY valid JSON:
{{
  "recipes": [
    {{
      "name": "recipe name",
      "uses": ["ingredient1", "ingredient2"],
      "steps": ["step 1", "step 2", "step 3"],
      "portions": 1,
      "note": "optional tip about this recipe"
    }}
  ]
}}"""

    try:
        client = ai_client()
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=1200,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        return jsonify(json.loads(text))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Pantry ───────────────────────────────────────────────────────────

@app.route("/api/pantry")
def get_pantry():
    with get_db() as db:
        items = db.execute(
            "SELECT * FROM pantry ORDER BY (total_portions - used_portions) ASC, added_date ASC"
        ).fetchall()
    return jsonify([dict(i) for i in items])


@app.route("/api/pantry", methods=["POST"])
def add_pantry():
    d = request.json
    today = str(date.today())
    with get_db() as db:
        db.execute(
            "INSERT INTO pantry (name, quantity, unit, total_portions, cost, added_date, notes) VALUES (?,?,?,?,?,?,?)",
            (d["name"], d["quantity"], d["unit"], d["total_portions"],
             d.get("cost"), today, d.get("notes", ""))
        )
    return jsonify({"ok": True})


@app.route("/api/pantry/<int:pid>/use", methods=["POST"])
def use_portion(pid):
    with get_db() as db:
        item = db.execute("SELECT * FROM pantry WHERE id=?", (pid,)).fetchone()
        if not item:
            return jsonify({"ok": False}), 404
        new_used = min(item["used_portions"] + 1, item["total_portions"])
        db.execute("UPDATE pantry SET used_portions=? WHERE id=?", (new_used, pid))
    return jsonify({"ok": True})


@app.route("/api/pantry/<int:pid>", methods=["DELETE"])
def delete_pantry(pid):
    with get_db() as db:
        db.execute("DELETE FROM pantry WHERE id=?", (pid,))
    return jsonify({"ok": True})


# ── Purchases & Meals ─────────────────────────────────────────────────

@app.route("/api/purchase", methods=["POST"])
def add_purchase():
    d = request.json
    day = d.get("day", str(date.today()))
    with get_db() as db:
        db.execute(
            "INSERT INTO purchases (day, item, store, cost) VALUES (?,?,?,?)",
            (day, d["item"].strip(), d.get("store", "").strip() or None, float(d["cost"]))
        )
    sync_to_obsidian(day)
    return jsonify({"ok": True})


@app.route("/api/purchase/<int:pid>", methods=["DELETE"])
def delete_purchase(pid):
    with get_db() as db:
        row = db.execute("SELECT day FROM purchases WHERE id=?", (pid,)).fetchone()
        if not row:
            return jsonify({"ok": False}), 404
        db.execute("DELETE FROM purchases WHERE id=?", (pid,))
    sync_to_obsidian(row["day"])
    return jsonify({"ok": True})


@app.route("/api/meal", methods=["POST"])
def add_meal():
    d = request.json
    day = d.get("day", str(date.today()))
    with get_db() as db:
        db.execute(
            "INSERT INTO meals (day, meal_type, description) VALUES (?,?,?)",
            (day, d["meal_type"], d["description"].strip())
        )
    sync_to_obsidian(day)
    return jsonify({"ok": True})


@app.route("/api/meal/<int:mid>", methods=["DELETE"])
def delete_meal(mid):
    with get_db() as db:
        row = db.execute("SELECT day FROM meals WHERE id=?", (mid,)).fetchone()
        if not row:
            return jsonify({"ok": False}), 404
        db.execute("DELETE FROM meals WHERE id=?", (mid,))
    sync_to_obsidian(row["day"])
    return jsonify({"ok": True})


@app.route("/api/week")
def get_week():
    today = date.today()
    start, end = week_range(today)
    with get_db() as db:
        purchases = db.execute(
            "SELECT * FROM purchases WHERE day BETWEEN ? AND ? ORDER BY day, id",
            (str(start), str(end))
        ).fetchall()
        meals = db.execute(
            "SELECT * FROM meals WHERE day BETWEEN ? AND ? ORDER BY day, id",
            (str(start), str(end))
        ).fetchall()
    total_spent = sum(p["cost"] for p in purchases)
    return jsonify({
        "week_start": str(start), "week_end": str(end),
        "budget": WEEKLY_BUDGET, "spent": total_spent,
        "remaining": WEEKLY_BUDGET - total_spent,
        "purchases": [dict(p) for p in purchases],
        "meals": [dict(m) for m in meals],
    })


@app.route("/api/today")
def get_today():
    today = str(date.today())
    with get_db() as db:
        purchases = db.execute("SELECT * FROM purchases WHERE day=? ORDER BY id", (today,)).fetchall()
        meals = db.execute("SELECT * FROM meals WHERE day=? ORDER BY id", (today,)).fetchall()
    return jsonify({
        "day": today,
        "purchases": [dict(p) for p in purchases],
        "meals": [dict(m) for m in meals],
    })


@app.route("/")
def index():
    return render_template("index.html", budget=WEEKLY_BUDGET)


if __name__ == "__main__":
    init_db()
    app.run(debug=True, host="0.0.0.0", port=5001)
