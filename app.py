# pipeline_app.py — CAFN agency ingest
# upload new/updated agencies -> geocode (Mapbox) -> parse hours (lora /predict)
#   -> fbcenc_hourly format -> download geocoded_agencies.csv + fbcenc_hourly.csv
# Reprocesses only new/changed rows (cache: pipeline_cache.json).

import os, re, json, hashlib
from pathlib import Path
import pandas as pd
import requests
import streamlit as st

st.set_page_config(page_title="CAFN Ingest Pipeline", page_icon="🛠️", layout="wide")
st.title("CAFN Agency Ingest Pipeline")

MAPBOX_URL    = "https://api.mapbox.com/search/geocode/v6/forward"
MAPBOX_TOKEN  = st.secrets.get("MAPBOX_API_KEY", os.getenv("MAPBOX_API_KEY", ""))
HOURS_API_URL = st.secrets.get("HOURS_API_URL", os.getenv("HOURS_API_URL", "http://127.0.0.1:8000/predict"))
HOURS_API_KEY = st.secrets.get("LORA_API_KEY", os.getenv("LORA_API_KEY", ""))
CACHE_PATH    = "pipeline_cache.json"


def _clean(s):
    return "" if pd.isna(s) else " ".join(str(s).strip().split())

def _hash(*parts):
    return hashlib.sha1("||".join(_clean(p) for p in parts).encode()).hexdigest()[:12]

def load_cache(p): return json.loads(Path(p).read_text()) if Path(p).exists() else {}
def save_cache(c, p): Path(p).write_text(json.dumps(c, indent=2))


def geocode_address(address, token, country="US"):
    address = _clean(address)
    if not address:
        return {"Latitude": None, "Longitude": None, "Matched Address": None, "Status": "MISSING"}
    params = {"q": address, "access_token": token, "limit": 1, "autocomplete": "false"}
    if country.strip():
        params["country"] = country.strip().upper()
    try:
        r = requests.get(MAPBOX_URL, params=params, timeout=30)
        data = r.json()
        if r.status_code != 200:
            return {"Latitude": None, "Longitude": None, "Matched Address": None, "Status": f"HTTP_{r.status_code}"}
        feats = data.get("features", [])
        if not feats:
            return {"Latitude": None, "Longitude": None, "Matched Address": None, "Status": "ZERO_RESULTS"}
        coords = feats[0].get("geometry", {}).get("coordinates", [])
        if len(coords) < 2:
            return {"Latitude": None, "Longitude": None, "Matched Address": None, "Status": "BAD_COORDS"}
        props = feats[0].get("properties", {})
        matched = props.get("full_address") or props.get("name") or feats[0].get("place_name")
        return {"Latitude": coords[1], "Longitude": coords[0], "Matched Address": matched, "Status": "OK"}
    except Exception as e:
        return {"Latitude": None, "Longitude": None, "Matched Address": None, "Status": f"ERR:{e}"}


def fetch_page_text(url, timeout=30, max_chars=6000):
    url = _clean(url)
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    r = requests.get(url, timeout=timeout, headers={"User-Agent": "CAFN-Pipeline/1.0"})
    r.raise_for_status()
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", r.text)
    return re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", html)).strip()[:max_chars]


def parse_hours_text(text, api_url, api_key, timeout=60):
    text = _clean(text)
    if not text:
        return []
    r = requests.post(api_url, headers={"Authorization": f"Bearer {api_key}",
                                        "Content-Type": "application/json"},
                      json={"text": text}, timeout=timeout)
    r.raise_for_status()
    return r.json().get("pred_json") or []


def _to_24h(s):
    s = _clean(s).lower()
    m = re.match(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if not m:
        return None
    h = int(m.group(1)); mn = int(m.group(2) or 0); ap = m.group(3)
    if ap == "am" and h == 12: h = 0
    elif ap == "pm" and h != 12: h += 12
    return (h, mn) if 0 <= h <= 23 else None


def to_fbcenc_rows(agency, city, address, lat, lon, pred_json):
    rows = []
    for rec in pred_json or []:
        day = _clean(rec.get("Day")).title()
        o, c = _to_24h(rec.get("Opening_Hour")), _to_24h(rec.get("Closing_Hour"))
        if not day or not o or not c:
            continue
        oh, _ = o; ch, cm = c
        end = ch if cm == 0 else ch + 1          # include partial closing hour
        if end <= oh:
            continue
        window = f"{oh:02d}:00\u2013{end - 1:02d}:59"   # en dash, matches fbcenc
        for w in [str(x) for x in (rec.get("Week") or ["1", "2", "3", "4"])]:
            for h in range(oh, end):
                rows.append({"Agency": agency, "city": city, "address": address,
                             "Week": w, "Day": day, "Hour": h, "window": window,
                             "Name": agency, "Latitude": lat, "Longitude": lon})
    return rows


up = st.file_uploader("Upload new / updated agency file", type=["csv", "xlsx", "xls"])
if up is None:
    st.info("Upload a CSV or Excel agency file to begin.")
    st.stop()

raw = pd.read_csv(up) if up.name.lower().endswith("csv") else pd.read_excel(up)
st.dataframe(raw.head(20), use_container_width=True)
cols = list(raw.columns)
def _auto(keywords):
    for i, c in enumerate(cols):
        name = str(c).strip().lower()
        if any(k in name for k in keywords):
            return i + 1      
    return 0
_d = lambda n: cols.index(n) if n in cols else 0

c1, c2, c3 = st.columns(3)
id_col   = c1.selectbox("Agency ID column", cols, index=_d("Agency No."))
name_col = c2.selectbox("Agency name column", cols, index=_d("Site Name"))
addr_col = c3.selectbox("Address column", cols, index=_d("Address"))

c4, c5, c6 = st.columns(3)
city_col  = c4.selectbox("City column (optional)", ["(none)"] + cols,
                         index=_auto(["city", "town"]))
hours_col = c5.selectbox("Hours-text column", ["(none)"] + cols,
                         index=_auto(["hour", "schedule", "open"]))
url_col   = c6.selectbox("Website column (scrape only if no hours text)", ["(none)"] + cols,
                         index=_auto(["website", "url", "web"]))

country  = st.text_input("Country code", value="US")

with st.expander("Paste hours for agencies without a website (optional)"):
    blob = st.text_area("One per line:  <agency id> | <hours text>",
                        help="e.g.  1024 | Monday 12 PM to 2 PM")
with st.expander("Paste hours (optional)"):
    blob = st.text_area(
        "One per line:  <agency id> | <hours text>   —  OR a single line with no | to apply to ALL agencies",
        help="e.g.  Open Monday 9 AM to 3 PM")
paste_hours = {}
paste_default = ""
for line in (blob or "").splitlines():
    line = line.strip()
    if not line:
        continue
    if "|" in line:
        k, v = line.split("|", 1); paste_hours[k.strip()] = v.strip()
    else:
        paste_default = line

if st.button("Run pipeline", type="primary"):
    if not MAPBOX_TOKEN:  st.error("Set MAPBOX_API_KEY in secrets."); st.stop()
    if not HOURS_API_KEY: st.error("Set LORA_API_KEY in secrets."); st.stop()

    cache = load_cache(CACHE_PATH)
    agencies, hourly, debug = [], [], []
    n_geo = n_sgeo = n_hr = n_shr = 0
    pb = st.progress(0)
    total = max(len(raw), 1)

    for i, (_, row) in enumerate(raw.iterrows(), 1):
        ano = _clean(row[id_col])
        if not ano:
            continue
        name = _clean(row[name_col]); addr = _clean(row[addr_col])
        city = _clean(row[city_col]) if city_col else ""
        e = cache.get(ano, {})

        ah = _hash(addr, country)
        if e.get("addr_hash") == ah and e.get("lat") is not None:
            lat, lon = e["lat"], e["lon"]; n_sgeo += 1
        else:
            g = geocode_address(addr, MAPBOX_TOKEN, country)
            lat, lon = g["Latitude"], g["Longitude"]
            e.update(addr_hash=ah, lat=lat, lon=lon, matched=g["Matched Address"]); n_geo += 1

        src = ""
        if hours_col:
            src = _clean(row.get(hours_col))
        if not src and url_col and _clean(row.get(url_col)):
            try: src = fetch_page_text(row[url_col])
            except Exception: src = ""
        if not src:
            src = _clean(paste_hours.get(ano, "")) or _clean(paste_default)

        sh = _hash(src)
        if src and e.get("hours_src_hash") == sh and "hours" in e:
            pred = e["hours"]; n_shr += 1
        elif src:
            try:
                pred = parse_hours_text(src, HOURS_API_URL, HOURS_API_KEY)
            except Exception as ex:
                pred = e.get("hours", []); debug.append(f"{ano}: API ERROR {ex}")
            e.update(hours_src_hash=sh, hours=pred); n_hr += 1
        else:
            pred = e.get("hours", [])

        debug.append(f"{ano}: src_len={len(src)}  parsed_records={len(pred)}")
        cache[ano] = e
        hourly.extend(to_fbcenc_rows(name, city, addr, lat, lon, pred))
        rec = dict(row); rec.update({"agency no.": ano, "agency name": name, "latitude": lat, "longitude": lon})
        agencies.append(rec)
        pb.progress(i / total)

    save_cache(cache, CACHE_PATH); pb.empty()
    agencies_df = pd.DataFrame(agencies)
    fbcenc_df = pd.DataFrame(hourly, columns=["Agency","city","address","Week","Day",
                                              "Hour","window","Name","Latitude","Longitude"])
    st.session_state["agencies_df"] = agencies_df
    st.session_state["fbcenc_df"] = fbcenc_df
    st.success(f"Geocoded {n_geo} (skipped {n_sgeo}) · hours parsed {n_hr} (skipped {n_shr}) · {len(fbcenc_df):,} rows.")
    with st.expander("Debug — per agency"):
        st.write(debug)

if "fbcenc_df" in st.session_state:
    ag, fb = st.session_state["agencies_df"], st.session_state["fbcenc_df"]
    st.dataframe(fb.head(50))
    st.download_button("Download fbcenc_hourly.csv", fb.to_csv(index=False).encode("utf-8-sig"),
                       "fbcenc_hourly.csv", "text/csv", type="primary")
    st.download_button("Download geocoded_agencies.csv", ag.to_csv(index=False).encode("utf-8-sig"),
                       "geocoded_agencies.csv", "text/csv")
