from flask import Blueprint, request, jsonify
from groq import Groq
import os
import json
import jwt
import re
import random
import traceback
import concurrent.futures
from models import db, trips_collection
from utils.image_fetcher import get_place_image, get_unsplash_image
from utils.geo_weather import get_coordinates, get_weather
from utils.transport import get_real_transport_data

ai_bp = Blueprint('ai', __name__)
client = Groq(api_key=os.getenv("GROQ_API_KEY"))
JWT_SECRET = os.getenv("JWT_SECRET", "fallback-secret")


# ── helpers ────────────────────────────────────────────────────────────────────

def safe_str(val):
    if val is None:
        return ""
    return str(val).encode('ascii', errors='replace').decode('ascii')

def get_optional_user_id(req):
    token = req.headers.get('Authorization', '')
    if not token:
        return None
    try:
        if token.startswith("Bearer "):
            token = token[7:]
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        return payload.get("user_id")
    except Exception:
        return None


def parse_cost(val):
    if not val:
        return 0
    digits = re.findall(r'\d+', str(val).replace(',', ''))
    return int(digits[0]) if digits else 0


def _source_unsplash(query: str) -> str:
    """
    Build a free source.unsplash.com featured URL — works in <img> tags
    without any API key or rate limit.
    Format: https://source.unsplash.com/featured/?Place+Name+India
    """
    safe = requests_quote(query.strip().replace(" ", "+"))
    return f"https://source.unsplash.com/featured/?{safe}"


def requests_quote(s: str) -> str:
    """URL-encode a string (no full requests import needed here)."""
    import urllib.parse
    return urllib.parse.quote_plus(s)


# ── /ai/plan ───────────────────────────────────────────────────────────────────

@ai_bp.route('/plan', methods=['POST'])
def plan_trip():
    data = request.json or {}
    destination = data.get('destination', '').strip()
    if not destination:
        return jsonify({"error": "destination is required"}), 400

    # Resolve days (cap 1–10)
    try:
        target_days = max(1, min(int(data.get('days', 3) or 3), 10))
    except Exception:
        target_days = 3

    # Budget tier
    budget_pref = "Mid-range"
    raw_budget  = data.get('budget', '')
    if isinstance(raw_budget, str):
        b = raw_budget.strip().lower()
        if b == 'budget':
            budget_pref = 'Budget'
        elif b == 'luxury':
            budget_pref = 'Luxury'
        else:
            budget_pref = 'Mid-range'
    elif isinstance(raw_budget, (int, float)):
        budget_pref = "Budget" if raw_budget < 20000 else ("Luxury" if raw_budget >= 80000 else "Mid-range")

    coords         = get_coordinates(destination)
    weather_info   = get_weather(coords["lat"], coords["lng"]) if coords else None
    image_url      = get_place_image(destination)
    transport_data = get_real_transport_data(
        data.get('fromLocation'), destination, data.get('startDate')
    )

    wx_text = ""
    if weather_info:
        wx_text = (
            f"Current Weather: {weather_info.get('temperature', '?')}°C, "
            f"wind {weather_info.get('windspeed', '?')} km/h. "
            "Adjust outdoor activities accordingly."
        )

    # Language preference (default English)
    language = data.get('language', 'English').strip() or 'English'

    prompt = f"""You are an intelligent AI Travel Agent and Real-Time Trip Planner.
Generate a realistic, day-wise travel itinerary for: {destination}

TRIP CONTEXT:
- Source Location: {data.get('fromLocation', 'N/A')}
- Duration: {target_days} day(s)
- Budget: {budget_pref}
- Traveler Type: {data.get('travelType', 'Solo')}
- Interests: {data.get('interests', 'General')}
- Output Language: {language}
{wx_text}

━━━━━━━━━━━━━━━
🎯 CORE RULES (CRITICAL)
━━━━━━━━━━━━━━━
1. Itinerary runs 08:00 AM to 09:00 PM ONLY.
2. Each day has exactly 8 slots in order (see structure below).
3. NO REPETITION RULE: Every place (attraction, restaurant, market) must be UNIQUE across the ENTIRE trip — zero repeats. If a place appears once, it must never appear again anywhere else in the trip.
4. REAL PLACE ACCURACY: Use ONLY real-world, specific, well-known locations with accurate lat/lng. Fictional, duplicate, or generic names like "Local Park", "City Center", "Local Restaurant", "Cafeteria", "Shopping Center", or "Marketplace" are strictly prohibited.
5. Group nearby places to minimize travel time.
6. No restaurant or dining place repeated across days.
7. CONCISENESS RULE (CRITICAL): All text fields (including `description`, `highlights`, `why_recommended`, `destination_info`, `best_recommendation`, `booking_hint`, `travel_tips`, `emergency_tips`) MUST be extremely short (under 8 words per field) using fragments rather than full sentences. This is mandatory to prevent JSON truncation and server errors.
8. Budget preference: {budget_pref} — adjust costs accordingly.
9. REAL TRANSPORT DETAILS: In the `travel_plan` section, act as a real transporter. Analyze the exact distance and route between the 'Source Location' and 'destination'. Provide real-world, operational details for flights (with actual airline names and departure timings), trains (with real station codes like SBC, NDLS and direct/indirect route details), and buses (using KSRTC/RedBus/actual operator details). If any transport mode is physically impossible or highly impractical (e.g. flying between very close cities), set `"available": false` and explain why in the details/why_recommended fields.
10. LANGUAGE RULE (CRITICAL): All descriptive text fields — including `description`, `destination_info`, `title`, `highlights`, `why_recommended`, `best_recommendation`, `booking_hint`, `travel_tips`, `emergency_tips`, `packing_list`, `popular_dish`, `cuisine`, and any human-readable string values — MUST be written entirely in **{language}**. JSON keys and place/restaurant names must remain in English (Latin script). If the language is Kannada, use Kannada script (ಕನ್ನಡ) for all descriptions. If Hindi, use Devanagari. If Tamil, use Tamil script, etc.

━━━━━━━━━━━━━━━
⏰ STRICT DAILY TIME STRUCTURE
━━━━━━━━━━━━━━━
- 08:00 AM – 09:00 AM → Breakfast (activity_type: "meal")
- 09:00 AM – 11:30 AM → Place 1 Main Attraction (activity_type: "attraction")
- 11:30 AM – 01:00 PM → Place 2 Landmark/Viewpoint (activity_type: "attraction")
- 01:00 PM – 02:00 PM → Lunch (activity_type: "meal")
- 02:00 PM – 04:30 PM → Place 3 Activity/Experience (activity_type: "activity")
- 04:30 PM – 05:00 PM → Snacks break (activity_type: "meal")
- 05:00 PM – 07:30 PM → Place 4 Evening/Sunset/Market (activity_type: "evening")
- 07:30 PM – 09:00 PM → Dinner + Return (activity_type: "meal")

━━━━━━━━━━━━━━━
🖼 IMAGE RULES
━━━━━━━━━━━━━━━
For EVERY activity set image_url using this exact format:
  https://source.unsplash.com/featured/?Place+Name+{destination}

Examples:
  Mysore Palace → https://source.unsplash.com/featured/?Mysore+Palace+Mysore
  Breakfast Mylari Hotel → https://source.unsplash.com/featured/?South+Indian+Breakfast+Mysore
  Chamundi Hills → https://source.unsplash.com/featured/?Chamundi+Hills+Mysore

Rules:
✓ Use real destination/place keywords
✓ Use + between words (no spaces)
✓ Unique image URL for EVERY place
✓ Meal images: use food keyword (e.g., South+Indian+Food+{destination})
✓ Activity images: use activity keyword

Return ONLY valid JSON, no markdown, no explanation, no extra text:
{{
  "destination_info": "2-sentence overview of {destination}",
  "stay_plan": {{
    "best_area_to_stay": "string",
    "budget_hostel": {{"name": "string", "price_range": "string", "booking_hint": "string"}},
    "mid_range_hotel": {{"name": "string", "price_range": "string", "booking_hint": "string"}},
    "luxury_hotel": {{"name": "string", "price_range": "string", "booking_hint": "string"}}
  }},
  "travel_plan": {{
    "flight": {{
      "available": true,
      "cost": "₹3,500",
      "duration": "1h 15m",
      "route": "BLR -> MYQ",
      "airline": "IndiGo / Air India",
      "departure_arrival": "06:15 AM - 07:30 AM",
      "why_recommended": "Fastest option, ideal for saving time."
    }},
    "train": {{
      "available": true,
      "cost": "₹350",
      "duration": "2h 30m",
      "route": "SBC -> MYS",
      "is_direct": true,
      "stops": "3 stops",
      "why_recommended": "Scenic, highly affordable, and comfortable journey."
    }},
    "bus": {{
      "available": true,
      "cost": "₹450",
      "duration": "3h 15m",
      "route": "Bangalore Majestic -> Mysore KSRTC Bus Stand",
      "comfort_level": "AC Sleeper / Multi-Axle",
      "why_recommended": "Frequent departures and convenient boarding points."
    }},
    "private_transport": {{
      "available": true,
      "cost": "₹2,500",
      "duration": "2h 45m",
      "route": "Bangalore -> Mysore via Expressway",
      "type": "Cabs / Self-drive",
      "why_recommended": "Best for door-to-door convenience and flexible stops."
    }}
  }},
  "best_recommendation": "Overall best recommended transport option with short justification based on cost, distance, and time.",
  "food_plan": {{
    "must_try_dishes": ["dish1", "dish2", "dish3"],
    "famous_restaurants": ["rest1", "rest2", "rest3"]
  }},
  "itinerary": [
    {{
      "day": 1,
      "title": "Historical Exploration",
      "activities": [
        {{
          "time_slot": "08:00 AM – 09:00 AM",
          "activity_type": "meal",
          "place": "Breakfast at [Real Restaurant Name]",
          "description": "Famous for [dish]. Authentic local flavors.",
          "estimated_cost": "₹150",
          "travel_time": "N/A",
          "lat": 12.34,
          "lng": 76.56,
          "image_url": "https://source.unsplash.com/featured/?South+Indian+Breakfast+{destination}",
          "travel_to_next": {{"duration": "15 mins", "distance": "2 km", "transport": "Auto", "approx_cost": "₹50"}},
          "restaurant_details": {{"name": "string", "cuisine": "string", "popular_dish": "string", "approx_cost": "₹150", "rating": "4.3 / 5", "image_url": ""}},
          "place_details": null
        }},
        {{
          "time_slot": "09:00 AM – 11:30 AM",
          "activity_type": "attraction",
          "place": "[Real Place Name]",
          "description": "Iconic landmark known for [highlight]. Entry ₹X.",
          "estimated_cost": "₹100",
          "travel_time": "15 mins",
          "lat": 12.30,
          "lng": 76.65,
          "image_url": "https://source.unsplash.com/featured/?[Place+Name]+{destination}",
          "travel_to_next": {{"duration": "20 mins", "distance": "3 km", "transport": "Walk", "approx_cost": "₹0"}},
          "restaurant_details": null,
          "place_details": {{"name": "string", "highlights": "string", "estimated_cost": "₹100", "image_url": ""}}
        }}
      ],
      "daily_budget": {{
        "food": "₹500",
        "transport": "₹200",
        "tickets": "₹300",
        "activities": "₹150",
        "hotel": "₹1500",
        "total": "₹2650"
      }}
    }}
  ],
  "travel_tips": ["tip1", "tip2", "tip3"],
  "emergency_tips": ["tip1", "tip2"],
  "packing_list": ["item1", "item2", "item3", "item4", "item5"]
}}

Generate ALL {target_days} days with exactly 8 activities per day. Every place must be unique across all days."""

    # ── Model fallback chain ────────────────────────────────────────────────────
    # Models that support json_object mode on Groq (guaranteed valid JSON output)
    JSON_MODE_MODELS = {"llama-3.1-8b-instant", "llama-3.3-70b-versatile"}

    models_to_try = [
        "llama-3.1-8b-instant",          # PRIMARY: fast + json_object mode
        "llama-3.3-70b-versatile",        # FALLBACK 1: high quality
        "meta-llama/llama-4-scout-17b-16e-instruct",  # FALLBACK 2
        "qwen/qwen3-32b",                 # FALLBACK 3
    ]

    response  = None
    last_err  = None
    used_model = "unknown"

    for model_name in models_to_try:
        try:
            call_kwargs = dict(
                model=model_name,
                messages=[
                    {"role": "system", "content": f"You are a travel planner. You MUST write all descriptive fields (descriptions, titles, highlights, why_recommended, tips) entirely in {language} (use script if non-English). Keep all descriptions and tips under 8 words. Return ONLY valid JSON. No markdown, no thinking tags."},
                    {"role": "user",   "content": prompt},
                ],
                # Use fewer tokens for smaller models to avoid 413 Request Too Large
                max_tokens=5500 if "8b" in model_name else 8000,
                temperature=0.3,
            )
            if model_name in JSON_MODE_MODELS:
                call_kwargs["response_format"] = {"type": "json_object"}
            response   = client.chat.completions.create(**call_kwargs)
            used_model = model_name
            print(f"[TripGenie] Plan generated with model: {model_name}")
            break
        except Exception as e:
            print(f"[TripGenie] Model {model_name} failed: {type(e).__name__} - {safe_str(e)[:200]}")
            last_err = e

    if response is None:
        print(f"[TripGenie] All models failed. Last error: {safe_str(last_err)}")
        return jsonify({"error": "All AI models are busy. Please try again in a moment."}), 503

    # ── JSON Extraction ────────────────────────────────────────────────────────

    def _strip_think_tags(text: str) -> str:
        """Remove <think>...</think> blocks emitted by qwen3, deepseek, etc."""
        text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
        return text.strip()

    def _clean_raw(raw: str) -> str:
        """Strip think-tags, markdown fences, and extract the outermost JSON object."""
        # 1. Remove <think>...</think> blocks (qwen3, deepseek)
        raw = re.sub(r'<think>.*?</think>', '', raw, flags=re.DOTALL | re.IGNORECASE)
        # 2. Strip markdown code fences (```json ... ``` or ``` ... ```)
        raw = re.sub(r'^\s*```(?:json)?\s*', '', raw, flags=re.IGNORECASE)
        raw = re.sub(r'\s*```\s*$', '', raw)
        raw = raw.strip()
        # 3. Extract outermost JSON object: first '{' to last '}'
        first = raw.find('{')
        last  = raw.rfind('}')
        if first != -1 and last > first:
            raw = raw[first:last + 1]
        # 4. Fix trailing commas
        raw = re.sub(r',\s*([}\]])', r'\1', raw)
        return raw.strip()

    raw_content = response.choices[0].message.content or ""
    raw_json    = _clean_raw(raw_content)

    try:
        plan_json = json.loads(raw_json)
    except json.JSONDecodeError as je:
        print(f"[TripGenie] JSON parse failed after repair: {safe_str(je)}")
        print(f"[TripGenie] Raw (first 600): {safe_str(raw_content[:600])}")
        try:
            os.makedirs("scratch", exist_ok=True)
            with open("scratch/failed_json.json", "w", encoding="utf-8") as f:
                f.write(raw_content)
            print("[TripGenie] Wrote failed raw JSON to scratch/failed_json.json")
        except Exception as fe:
            print(f"[TripGenie] Failed to write debug log: {fe}")
        return jsonify({"error": "AI returned malformed JSON. Please try again."}), 500

    # ── Enrich each activity with real images ─────────────────────────────────

    activities_list = [
        act
        for day in plan_json.get("itinerary", [])
        for act in day.get("activities", [])
    ]

    def fetch_image(activity):
        """
        Smart image resolver — Wikipedia/Wikimedia FIRST (free, unlimited),
        Unsplash LAST (quota-protected), curated fallback always available.

        Candidate cascade:
          Attractions → place name, place+destination, place+India (→ Wikipedia/Wikimedia/Unsplash)
          Meals       → popular dish, cuisine type, generic food (→ Unsplash/Wikimedia)
        """
        try:
            atype = activity.get("activity_type", "")
            place = activity.get("place", destination)

            # Strip common prefixes to isolate the real place/restaurant name
            for prefix in [
                "Breakfast at ", "Lunch at ", "Dinner at ", "Snacks at ",
                "Evening at ", "Visit ", "Explore ", "Snacks - ", "Trek at ",
                "Tour of ", "Stroll through ", "Walk to ",
            ]:
                place = place.replace(prefix, "")
            place_clean = place.strip()

            candidates = []

            if atype == "meal":
                # Max 2 specific query candidates for meals
                r_details = activity.get("restaurant_details") or {}
                pop_dish = r_details.get("popular_dish", "")
                cuisine  = r_details.get("cuisine", "")
                rest_name = r_details.get("name", place_clean)

                if pop_dish:
                    candidates.append(pop_dish)
                    candidates.append(f"{pop_dish} food")
                elif cuisine:
                    candidates.append(f"{cuisine} food")
                    candidates.append(f"{cuisine} restaurant")
                else:
                    candidates.append(rest_name)
                    candidates.append(f"Indian food {destination}")
            else:
                # Max 2 specific query candidates for attractions
                candidates.append(place_clean)
                candidates.append(f"{place_clean} {destination}")

            # Try each candidate until we get a real image
            img = None
            for q in candidates:
                img = get_place_image(q.strip(), atype, fallback=False)
                if img:
                    print(f"[Image] OK '{safe_str(place_clean)}' -> query='{safe_str(q[:50])}'")
                    break

            # Hard fallback -- always returns something
            if not img:
                img = get_place_image(place_clean or destination, atype, fallback=True)
                print(f"[Image] FALLBACK '{safe_str(place_clean)}' -> curated category")

            if img:
                activity["image_url"] = img
                if isinstance(activity.get("restaurant_details"), dict):
                    activity["restaurant_details"]["image_url"] = img
                if isinstance(activity.get("place_details"), dict):
                    activity["place_details"]["image_url"] = img

        except Exception as e:
            print(f"[TripGenie] Image fetch error for '{safe_str(activity.get('place'))}': {safe_str(e)}")

    if activities_list:
        with concurrent.futures.ThreadPoolExecutor(max_workers=35) as executor:
            list(executor.map(fetch_image, activities_list))

    # ── Coordinate resolution for zero-coord activities (parallel) ─────────────
    base_lat = (coords or {}).get("lat", 20.0)
    base_lng = (coords or {}).get("lng", 78.0)

    def resolve_coords(activity):
        try:
            lat_v = float(activity.get("lat") or 0.0)
            lng_v = float(activity.get("lng") or 0.0)
        except Exception:
            lat_v = lng_v = 0.0

        if lat_v == 0.0 or lng_v == 0.0:
            # Use jittered base coords — fast and accurate enough for map pins
            activity["lat"] = round(base_lat + random.uniform(-0.025, 0.025), 6)
            activity["lng"] = round(base_lng + random.uniform(-0.025, 0.025), 6)

    if activities_list:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            list(executor.map(resolve_coords, activities_list))

    # ── Overall budget breakdown ───────────────────────────────────────────────
    days_data   = plan_json.get("itinerary", [])
    total_food  = sum(parse_cost(d.get("daily_budget", {}).get("food",      "0")) for d in days_data)
    total_trans = sum(parse_cost(d.get("daily_budget", {}).get("transport", "0")) for d in days_data)
    hotel_rate  = {"Budget": 800, "Mid-range": 2500, "Luxury": 8000}.get(budget_pref, 2500)
    total_hotel = hotel_rate * target_days

    plan_json["budget_breakdown"] = {
        "class":               budget_pref,
        "food_and_activities": f"₹{total_food}",
        "transportation":      f"₹{total_trans}",
        "accommodation":       f"₹{total_hotel}",
        "total_estimated":     f"₹{total_food + total_trans + total_hotel}",
    }

    # ── Attach meta ────────────────────────────────────────────────────────────
    plan_json["weather"]             = weather_info
    plan_json["image_url"]           = image_url
    plan_json["destination_coords"]  = coords
    plan_json["real_time_transport"] = transport_data
    plan_json["_model_used"]         = used_model

    return jsonify(plan_json)


# ── /ai/chat ───────────────────────────────────────────────────────────────────

@ai_bp.route('/chat', methods=['POST'])
def chat():
    data        = request.json or {}
    user_msg    = data.get('message', '').strip()
    destination = data.get('destination', 'the destination')
    history     = data.get('history', [])

    if not user_msg:
        return jsonify({"error": "message is required"}), 400

    messages = [
        {"role": "system", "content": (
            f"You are TripGenie, an expert AI travel assistant specialising in {destination}. "
            "Give concise, practical, friendly travel advice. "
            "When asked about places, food, hotels, or transport, give specific real recommendations."
        )}
    ]
    for h in history[-10:]:   # keep last 10 turns for context
        if isinstance(h, dict) and h.get("role") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_msg})

    try:
        resp = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=messages,
            max_tokens=512,
            temperature=0.7,
        )
        reply = resp.choices[0].message.content
        return jsonify({"reply": reply})
    except Exception as e:
        safe = str(e).encode('ascii', errors='replace').decode('ascii')
        print("[TripGenie] Chat error:", safe)
        return jsonify({"error": "Chat failed.", "details": safe}), 500


# ── /ai/save_trip ──────────────────────────────────────────────────────────────

@ai_bp.route('/save_trip', methods=['POST'])
def save_trip():
    token = request.headers.get('Authorization', '')
    if not token:
        return jsonify({"error": "Unauthorised"}), 401
    try:
        if token.startswith("Bearer "):
            token = token[7:]
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        user_id = payload.get("user_id")
    except Exception:
        return jsonify({"error": "Invalid token"}), 401

    data = request.json or {}
    import datetime
    trip_doc = {
        "user_id":     user_id,
        "destination": data.get("destination"),
        "days":        data.get("days"),
        "plan":        data.get("plan"),
        "created_at":  datetime.datetime.utcnow(),
    }
    trips_collection.insert_one(trip_doc)
    return jsonify({"message": "Trip saved successfully."})


# ── /ai/my_trips ───────────────────────────────────────────────────────────────

@ai_bp.route('/my_trips', methods=['GET'])
def my_trips():
    token = request.headers.get('Authorization', '')
    if not token:
        return jsonify({"error": "Unauthorised"}), 401
    try:
        if token.startswith("Bearer "):
            token = token[7:]
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        user_id = payload.get("user_id")
    except Exception:
        return jsonify({"error": "Invalid token"}), 401

    trips = list(trips_collection.find({"user_id": user_id}, {"_id": 0}))
    return jsonify({"trips": trips})