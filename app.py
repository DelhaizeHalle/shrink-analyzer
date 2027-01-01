import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import html
import hashlib
import json
import re
import time
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus
from io import BytesIO

import numpy as np
import pandas as pd
import altair as alt
import streamlit as st
from openai import OpenAI
from supabase import create_client

# =====================
# CONFIG
# =====================

DEBUG = False
APP_VERSION = "v50 - jaarselectie tot volgend jaar"
st.set_page_config(layout="wide")

STORE_ID = "delhaize_halle"
BATCH = 1000
CACHE_TTL = 600  # seconden; data wordt sowieso gewist na eigen wijzigingen

WAARDE_PAKKET = 20
WINST_PER_PAKKET = 3.29
PAKKET_REDEN = "38 VERLIES - ANDERE"

AFDELINGEN = [
    "DIEPVRIES", "VOEDING", "PARFUMERIE", "DROGISTERIJ", "FRUIT EN GROENTEN",
    "ZUIVEL", "VERS VLEES", "GEVOGELTE", "CHARCUTERIE", "VIS EN SAURISSERIE",
    "SELF-TRAITEUR", "BAKKERIJ", "TRAITEUR", "DRANKEN", "TEXTIEL - NONFOOD",
]


def get_supabase():
    # Eén client per browsersessie: niet bij elke rerun opnieuw aanmaken, maar ook
    # niet delen tussen gebruikers (de client bewaart de login-sessie).
    if "supabase" not in st.session_state:
        st.session_state["supabase"] = create_client(
            st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_KEY"]
        )
    return st.session_state["supabase"]


@st.cache_resource
def get_openai():
    return OpenAI(api_key=st.secrets["OPENAI_API_KEY"])


# =====================
# HELPERS
# =====================

def format_euro(value):
    try:
        if value is None:
            return "€0,00"
        return f"€{float(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        return "€0,00"


def format_pct(value):
    try:
        return f"{float(value):.2f}%".replace(".", ",")
    except (TypeError, ValueError):
        return "0,00%"


def format_date_series(series):
    return pd.to_datetime(series, errors="coerce").dt.strftime("%d/%m/%Y")


def to_num(series):
    return pd.to_numeric(series, errors="coerce").fillna(0)


def safe_pct(teller, noemer):
    return (teller / noemer * 100).replace([np.inf, -np.inf], 0).fillna(0)


def normalize_hope(series):
    """'5410', 5410 en 5410.0 worden allemaal '5410'."""
    out = series.fillna("").astype(str).str.strip()
    num = pd.to_numeric(series, errors="coerce")
    mask = num.notna()
    out[mask] = num[mask].astype("int64").astype(str)
    return out


def add_winkelweek(df):
    """Winkelweek loopt van donderdag t.e.m. woensdag."""
    shift = df["datum"] - pd.Timedelta(days=3)
    iso = shift.dt.isocalendar()
    df["winkelweek"] = iso.week.astype("Int64")
    df["winkeljaar"] = iso.year.astype("Int64")
    # Donderdag waarop de winkelweek start: uniek over jaren heen, dus correct sorteerbaar
    df["week_start"] = shift.dt.normalize() - pd.to_timedelta(shift.dt.weekday, unit="D") + pd.Timedelta(days=3)
    return df


def flash(msg):
    st.session_state["flash"] = msg


def show_flash():
    msg = st.session_state.pop("flash", None)
    if msg:
        st.success(msg)


def euro_stuks_top(df, by, n=10):
    return (
        df.groupby(by)
        .agg(euro=("euro", "sum"), stuks=("stuks", "sum"))
        .reset_index()
        .sort_values("euro", ascending=False)
        .head(n)
    )


# =====================
# DATA LOAD
# =====================

def fetch_all(table, columns="*"):
    sb = get_supabase()
    rows, start = [], 0
    while True:
        data = (
            sb.table(table)
            .select(columns)
            .eq("store_id", STORE_ID)
            .range(start, start + BATCH - 1)
            .execute()
            .data
        )
        rows.extend(data or [])
        if not data or len(data) < BATCH:
            break
        start += BATCH
    return pd.DataFrame(rows)


@st.cache_data(ttl=CACHE_TTL)
def load_weeks():
    df = fetch_all("weeks")
    if df.empty:
        return df
    for col in ["shrink", "sales"]:
        df[col] = to_num(df[col])
    for col in ["jaar", "week"]:
        df[col] = to_num(df[col]).astype(int)
    return df


@st.cache_data(ttl=CACHE_TTL)
def load_shrink_data():
    df = fetch_all("shrink_data")
    if df.empty:
        return df
    df["datum"] = pd.to_datetime(df["datum"], errors="coerce")
    df["euro"] = to_num(df["euro"])
    df["stuks"] = to_num(df["stuks"])
    df["hope"] = normalize_hope(df["hope"])
    df["reden"] = df["reden"].fillna("Onbekend").astype(str)
    df["product"] = df["product"].fillna("").astype(str)
    df = add_winkelweek(df)
    # Oude rijen zonder week-kolom: val terug op de berekende winkelweek
    week = pd.to_numeric(df["week"], errors="coerce") if "week" in df else pd.Series(np.nan, index=df.index)
    df["week"] = week.fillna(df["winkelweek"].astype(float)).fillna(0).astype(int)
    return df.drop(columns=["afdeling"], errors="ignore")  # afdeling komt live uit de mapping


@st.cache_data(ttl=CACHE_TTL)
def load_mapping():
    df = fetch_all("product_afdelingen")
    if df.empty:
        return pd.DataFrame(columns=["hope", "afdeling"])
    df["hope"] = normalize_hope(df["hope"])
    return df[["hope", "afdeling"]].drop_duplicates("hope", keep="last")


@st.cache_data(ttl=CACHE_TTL)
def load_products():
    """Centrale StoreOffice-productinformatie; lege fallback vóór eerste import."""
    try:
        df = fetch_all("producten")
    except Exception:
        return pd.DataFrame(
            columns=["hope", "productnaam", "afdeling", "categorie",
                     "subcategorie", "leverancier", "laatste_update"]
        )
    if df.empty:
        return pd.DataFrame(
            columns=["hope", "productnaam", "afdeling", "categorie",
                     "subcategorie", "leverancier", "laatste_update"]
        )
    df["hope"] = normalize_hope(df["hope"])
    return df.drop_duplicates("hope", keep="last")


def with_afdeling(df):
    df = df.drop(columns=["afdeling", "leverancier"], errors="ignore").merge(
        load_mapping(), on="hope", how="left"
    )
    # StoreOffice is leidend voor productnaam en leverancier zodra een HOPE
    # in de centrale productcatalogus staat.
    producten = load_products()
    if not producten.empty:
        productvelden = producten[["hope", "productnaam", "leverancier"]].drop_duplicates("hope")
        df = df.merge(productvelden, on="hope", how="left")
        df["product"] = df["productnaam"].where(
            df["productnaam"].fillna("").astype(str).str.strip().ne(""),
            df["product"],
        )
        df = df.drop(columns=["productnaam"])
    else:
        df["leverancier"] = ""
    df["afdeling"] = df["afdeling"].fillna("ONBEKEND")
    df["leverancier"] = df["leverancier"].fillna("").astype(str).str.strip()
    return df


def product_tokens(value):
    """Maak productnamen vergelijkbaar zonder verpakkingsmaten en leestekens."""
    value = str(value or "").upper()
    tokens = re.findall(r"[A-ZÀ-ÿ]+", value)
    stopwoorden = {"VAN", "MET", "VOOR", "BIO", "DELHAIZE"}
    return {t for t in tokens if len(t) >= 3 and t not in stopwoorden}


def vertaal_delhaize_categorie(tekst):
    """Vertaal Delhaize-categorieën/zoekfragmenten naar onze winkelafdelingen."""
    t = str(tekst or "").upper()
    regels = [
        ("FRUIT EN GROENTEN", ["GROENTEN", "FRUIT", "AARDAPPEL", "APPEL", "BANAAN", "TOMAAT", "SLA"]),
        ("VIS EN SAURISSERIE", ["VIS", "ZALM", "TONIJN", "GARNALEN", "SCAMPI", "GEROOKTE VIS", "SCHAALDIER"]),
        ("GEVOGELTE", ["GEVOGELTE", "KIP", "KALKOEN", "EEND", "KIPFILET"]),
        ("VERS VLEES", ["VLEES", "RUND", "VARKEN", "LAM", "STEAK", "GEHAKT", "WORST", "KALFS"]),
        ("CHARCUTERIE", ["CHARCUTERIE", "HAM", "SALAMI", "PATÉ", "PATE", "VLEESWAREN"]),
        ("ZUIVEL", ["ZUIVEL", "MELK", "YOGHURT", "YOGURT", "KAAS", "BOTER", "ROOM", "DESSERT", "PUDDING"]),
        ("BAKKERIJ", ["BAKKERIJ", "BROOD", "PISTOLET", "KOFFIEKOEK", "TAART", "GEBAK"]),
        ("DIEPVRIES", ["DIEPVRIES", "IJS", "FROZEN"]),
        ("DRANKEN", ["DRANK", "WATER", "FRISDRANK", "SAP", "BIER", "WIJN", "KOFFIE", "THEE"]),
        ("PARFUMERIE", ["PARFUM", "MAKE-UP", "COSMETICA"]),
        ("DROGISTERIJ", ["HYGIËNE", "HYGIENE", "VERZORGING", "WASMIDDEL", "REINIGING", "ONDERHOUD"]),
        ("SELF-TRAITEUR", ["SALADES", "BELEGDE BROODJES", "SANDWICH", "WRAP", "QUICHE"]),
        ("TRAITEUR", ["TRAITEUR", "BEREIDE GERECHTEN", "MAALTIJD", "SOEP", "PIZZA", "PASTA"]),
        ("VOEDING", ["KRUiden", "KRUiden", "CONSERVEN", "PASTA", "RIJST", "KOEKJES", "CHIPS", "SNOEP", "ONTBIJT", "SAUS"]),
    ]
    for afdeling, woorden in regels:
        if any(w.upper() in t for w in woorden):
            return afdeling
    return "GEEN DUIDELIJK VOORSTEL"


@st.cache_data(ttl=86400, show_spinner=False)
def zoek_delhaize_gratis(productnaam):
    """Zoek via Bing RSS (gratis, zonder API-sleutel) naar een Delhaize-product.

    Dit is een best-effort zoekopdracht. Zoekresultaten kunnen ontbreken of veranderen;
    daarom wordt nooit automatisch een mapping opgeslagen.
    """
    query = urllib.parse.quote(f'site:delhaize.be/nl "{productnaam}"')
    url = f"https://www.bing.com/search?format=rss&q={query}"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; ShrinkAnalyzer/1.0)"},
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        xml_data = response.read()
    root = ET.fromstring(xml_data)
    items = root.findall(".//item")
    for item in items:
        titel = item.findtext("title", default="")
        link = item.findtext("link", default="")
        beschrijving = item.findtext("description", default="")
        if "delhaize.be" not in link.lower():
            continue
        categorie = vertaal_delhaize_categorie(f"{titel} {beschrijving}")
        return {
            "gevonden product": re.sub(r"<[^>]+>", " ", titel).strip(),
            "Delhaize-categorie/fragment": re.sub(r"<[^>]+>", " ", beschrijving).strip(),
            "webvoorstel": categorie,
            "Delhaize-link": link,
        }
    return {
        "gevonden product": "Geen resultaat",
        "Delhaize-categorie/fragment": "",
        "webvoorstel": "GEEN DUIDELIJK VOORSTEL",
        "Delhaize-link": "",
    }



@st.cache_data(ttl=3600, show_spinner=False)
def test_delhaize_hope_zoek(hope):
    """Zoek een HOPE via de publieke GetProductSearch-query en haal details op.

    GetProductSearch levert de productcodes. ProductDetails levert de volledige
    categorie en controleert via hopeId dat het product bij het HOPE-nummer hoort.
    Deze functie schrijft nooit iets naar Supabase.
    """
    hope = str(hope).strip()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
        "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.8",
        "Accept": "*/*",
        "Accept-Language": "nl-NL,nl;q=0.9,en-US;q=0.8,en;q=0.7",
        "Content-Type": "application/json",
        "Apollographql-Client-Name": "be-dl-web-stores",
        "Apollographql-Client-Version": "48d6088a95e6408bd16ba2bf989926565df58247",
        "Referer": "https://www.delhaize.be/",
    }

    def graphql_get(operation_name, variables, sha256_hash, timeout=8):
        extensions = {"persistedQuery": {"version": 1, "sha256Hash": sha256_hash}}
        params = urllib.parse.urlencode({
            "operationName": operation_name,
            "variables": json.dumps(variables, separators=(",", ":")),
            "extensions": json.dumps(extensions, separators=(",", ":")),
        })
        request = urllib.request.Request(
            f"https://www.delhaize.be/api/v1/?{params}", headers=headers
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read(2_000_000).decode("utf-8", errors="replace"))

    # Stap 1: zoek rechtstreeks op HOPE via de GraphQL ProductSearch-query.
    search_payload = graphql_get(
        "GetProductSearch",
        {
            "lang": "nl",
            "searchQuery": hope,
            "pageNumber": 0,
            "pageSize": 20,
            "filterFlag": True,
            "fields": "PRODUCT_TILE",
            "plainChildCategories": True,
            "useSpellingSuggestion": True,
        },
        "1aed18b70ca933de3c1352038f798f0b8375ac515e9d0f93a23556402015418a",
        timeout=25,
    )
    search_data = (search_payload.get("data") or {}).get("productSearch") or {}
    search_products = search_data.get("products") or []

    # Maximaal twee codes controleren; de uiteindelijke HOPE-controle gebeurt
    # met hopeId uit ProductDetails.
    product_codes = list(dict.fromkeys(
        str(product.get("code", "")).strip()
        for product in search_products
        if str(product.get("code", "")).strip()
    ))[:2]

    producten = []
    api_errors = []
    for product_code in product_codes:
        try:
            details_payload = graphql_get(
                "ProductDetails",
                {"productCode": product_code, "lang": "nl"},
                "4d1d1dc02eac63b65a714e226146d4c74f3a7b0a0ebd857c431407006d8022ee",
                timeout=25,
            )
            details = (details_payload.get("data") or {}).get("productDetails") or {}
            if not details:
                continue
            if str(details.get("hopeId", "")).strip() != hope:
                continue

            categories = details.get("categories") or []
            category_names = [
                str(category.get("name", "")).strip()
                for category in categories if category.get("name")
            ]
            category_text = " / ".join(category_names)
            proposal = vertaal_delhaize_categorie(category_text)
            if proposal == "GEEN DUIDELIJK VOORSTEL":
                proposal = vertaal_delhaize_categorie(
                    " ".join(category_names + [str(details.get("name", ""))])
                )

            product_path = details.get("url") or ""
            product_link = urllib.parse.urljoin("https://www.delhaize.be", product_path)
            producten.append({
                "gevonden product": details.get("name", ""),
                "merk": details.get("manufacturerName") or details.get("brand") or "",
                "Delhaize-categorie": category_text,
                "webvoorstel": proposal,
                "Delhaize-link": product_link,
            })
        except Exception as exc:
            api_errors.append(f"{product_code}: {str(exc)[:160]}")

    return {
        "status": "HTTP 200",
        "response_bytes": len(json.dumps(search_payload, ensure_ascii=False)),
        "hope_in_html": bool(search_products),
        "aantal_zoekresultaten": len(search_products),
        "producten": producten,
        "aantal_productkaarten": len(producten),
        "api_errors": api_errors,
    }



def maak_afdelingsvoorstellen(df_shrink, df_mapping, df_onbekend):
    """
    Vergelijkt onbekende productnamen met producten waarvan de afdeling bekend is.
    Dit is een voorstel-algoritme; het schrijft zelf niets naar Supabase.
    """
    bekend = df_shrink[["hope", "product"]].merge(
        df_mapping[["hope", "afdeling"]], on="hope", how="inner"
    )
    bekend = bekend.dropna(subset=["product", "afdeling"])
    bekend = bekend[bekend["product"].astype(str).str.strip() != ""]
    bekend = bekend.drop_duplicates(["hope", "product", "afdeling"])

    # Index op woorden zodat niet elk onbekend product met alle referenties
    # vergeleken hoeft te worden.
    referenties = []
    woord_index = {}
    for row in bekend.itertuples(index=False):
        tokens = product_tokens(row.product)
        if not tokens:
            continue
        idx = len(referenties)
        referenties.append((str(row.product), str(row.afdeling), tokens))
        for token in tokens:
            woord_index.setdefault(token, set()).add(idx)

    voorstellen = []
    for row in df_onbekend.drop_duplicates("hope").itertuples(index=False):
        tokens = product_tokens(row.product)
        kandidaten = set()
        for token in tokens:
            kandidaten.update(woord_index.get(token, set()))

        scores_per_afdeling = {}
        beste_match_per_afdeling = {}
        for idx in kandidaten:
            naam, afdeling, ref_tokens = referenties[idx]
            score = (2 * len(tokens & ref_tokens)) / (len(tokens) + len(ref_tokens))
            if score > scores_per_afdeling.get(afdeling, 0):
                scores_per_afdeling[afdeling] = score
                beste_match_per_afdeling[afdeling] = naam

        if scores_per_afdeling:
            gesorteerd = sorted(scores_per_afdeling.items(), key=lambda x: x[1], reverse=True)
            afdeling, score = gesorteerd[0]
            tweede_score = gesorteerd[1][1] if len(gesorteerd) > 1 else 0
            # Bij bijna gelijke afdelingsscores is het voorstel onzeker.
            if score < 0.40:
                afdeling, niveau = "GEEN DUIDELIJK VOORSTEL", "Geen"
            elif score - tweede_score < 0.08:
                niveau = "Laag"
            elif score >= 0.75:
                niveau = "Hoog"
            elif score >= 0.55:
                niveau = "Middel"
            else:
                niveau = "Laag"
            match = beste_match_per_afdeling.get(afdeling, "") if afdeling in AFDELINGEN else ""
        else:
            afdeling, score, niveau, match = "GEEN DUIDELIJK VOORSTEL", 0, "Geen", ""

        voorstellen.append({
            "hope": str(row.hope),
            "product": str(row.product),
            "voorstel": afdeling,
            "score": round(score * 100),
            "betrouwbaarheid": niveau,
            "vergelijkbaar product": match,
        })

    return pd.DataFrame(voorstellen)



# =====================
# PDF RAPPORT
# =====================

def generate_pdf(df, afdeling, total_loss, total_sales, shrink_pct):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    styles = getSampleStyleSheet()

    kpi_table = Table([
        ["Verlies", format_euro(total_loss)],
        ["Sales", format_euro(total_sales)],
        ["Shrink %", format_pct(shrink_pct)],
    ])
    kpi_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.whitesmoke),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
    ]))

    def top_table(data):
        left = euro_stuks_top(data, ["product", "hope"])
        right = euro_stuks_top(data, "reden")
        rows = [["#", "Product", "€", "Stuks", "#", "Categorie", "€", "Stuks"]]
        for i in range(max(len(left), len(right))):
            row = []
            for part, label in ((left, "product"), (right, "reden")):
                if i < len(part):
                    r = part.iloc[i]
                    row += [i + 1, str(r[label])[:25], format_euro(r["euro"]), int(r["stuks"])]
                else:
                    row += ["", "", "", ""]
            rows.append(row)
        table = Table(rows, colWidths=[20, 190, 45, 30, 20, 190, 45, 30])
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.black),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("FONTSIZE", (0, 0), (-1, -1), 7),
            ("LINEBEFORE", (4, 0), (4, -1), 0.5, colors.grey),
        ]))
        return table

    df = df.dropna(subset=["datum"])
    laatste = df["week_start"].max()
    df_week = df[df["week_start"] == laatste]

    doc.build([
        Paragraph(f"Rapport - {afdeling}", styles["Title"]), Spacer(1, 20),
        kpi_table, Spacer(1, 20),
        Paragraph(f"Week {df_week['winkelweek'].iloc[0]}", styles["Heading1"]), Spacer(1, 10),
        top_table(df_week), Spacer(1, 20),
        Paragraph("Historiek", styles["Heading1"]), Spacer(1, 10),
        top_table(df),
    ])
    buffer.seek(0)
    return buffer


# =====================
# LOGIN
# =====================

def login(email, password):
    try:
        res = get_supabase().auth.sign_in_with_password({"email": email, "password": password})
        return res.session.user if res.session else None
    except Exception:
        return None


def render_branding():
    _, col, _ = st.sidebar.columns([1, 2, 1])
    with col:
        st.image("assets/logo_300x300.png", width=180)
    st.sidebar.markdown(
        """
        <div style="text-align:center; margin-top:-10px; margin-bottom:20px;">
            <div style="font-size:18px; font-weight:700;">DELHAIZE HALLE</div>
            <div style="font-size:12px; color:#777;">MANAGEMENT</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def set_management_module(module_name):
    """Wijzig de modulekeuze via een Streamlit callback vóór de rerun."""
    st.session_state["management_module"] = module_name


st.session_state.setdefault("user", None)
render_branding()

if not st.session_state["user"]:
    st.sidebar.markdown("### 🔐 Aanmelden")
    with st.sidebar.form("login"):
        email = st.text_input("Email")
        password = st.text_input("Wachtwoord", type="password")
        submitted = st.form_submit_button("Login")
    if submitted:
        user = login(email, password)
        if user:
            st.session_state["user"] = user
            st.rerun()
        st.sidebar.error("❌ Login mislukt")
    st.stop()

# =====================
# GEBRUIKER
# =====================

st.sidebar.markdown(
    f"""<div style="background-color:#f5f6f8;border-radius:10px;padding:12px;margin-bottom:8px;border:1px solid #e1e3e6;">
<div style="font-weight:600;font-size:14px;margin-bottom:3px;">👤 Ingelogd</div>
<div style="font-size:12px;color:#666;word-break:break-word;">{html.escape(st.session_state["user"].email)}</div>
<div style="font-size:11px;color:#16803c;margin-top:6px;">● Online</div>
</div>""",
    unsafe_allow_html=True,
)

if st.sidebar.button("🚪 Uitloggen", use_container_width=True):
    try:
        get_supabase().auth.sign_out()
    except Exception:
        pass
    st.session_state["user"] = None
    st.rerun()

# =====================
# MENU
# =====================

st.markdown(
    """
    <style>
    /* Algemene, subtiele interactiestijl voor de volledige managementapp */
    :root {
        --dh-accent: #268F79;
        --dh-accent-soft: rgba(38, 143, 121, .09);
        --dh-border: rgba(128, 128, 128, .20);
    }

    /* Kaarten en afgebakende Streamlit-containers */
    div[data-testid="stVerticalBlockBorderWrapper"] {
        border-color: var(--dh-border) !important;
        transition: border-color .20s ease, box-shadow .20s ease, transform .20s ease;
    }
    div[data-testid="stVerticalBlockBorderWrapper"]:hover {
        border-color: rgba(38, 143, 121, .42) !important;
        box-shadow: 0 5px 16px rgba(25, 55, 48, .07);
    }

    /* Knoppen: lichte lift en Delhaize-groene hoveraccent */
    div[data-testid="stButton"] > button {
        transition: background-color .18s ease, border-color .18s ease,
                    color .18s ease, box-shadow .18s ease, transform .18s ease !important;
    }
    div[data-testid="stButton"] > button:hover {
        border-color: rgba(38, 143, 121, .55) !important;
        box-shadow: 0 4px 12px rgba(25, 55, 48, .10) !important;
        transform: translateY(-1px);
    }
    div[data-testid="stButton"] > button:active {
        transform: translateY(0);
        box-shadow: none !important;
    }

    /* Navigatietabs */
    div[data-testid="stTabs"] button[role="tab"] {
        transition: color .18s ease, background-color .18s ease;
        border-radius: 8px 8px 0 0;
    }
    div[data-testid="stTabs"] button[role="tab"]:hover {
        color: var(--dh-accent) !important;
        background: var(--dh-accent-soft) !important;
    }

    /* Tabellen: subtiele highlight op de rij onder de muis */
    div[data-testid="stDataFrame"] [role="row"]:hover,
    div[data-testid="stDataEditor"] [role="row"]:hover {
        background-color: var(--dh-accent-soft) !important;
    }

    /* Invoervelden: duidelijke maar rustige focusrand */
    div[data-testid="stTextInput"] input:focus,
    div[data-testid="stNumberInput"] input:focus,
    div[data-testid="stDateInput"] input:focus,
    div[data-testid="stSelectbox"] [data-baseweb="select"]:focus-within,
    div[data-testid="stMultiSelect"] [data-baseweb="select"]:focus-within {
        border-color: var(--dh-accent) !important;
        box-shadow: 0 0 0 2px rgba(38, 143, 121, .12) !important;
    }

    /* Jaarpillen en andere selectiepillen */
    div[data-testid="stPills"] button {
        transition: background-color .18s ease, border-color .18s ease,
                    color .18s ease, transform .18s ease !important;
    }
    div[data-testid="stPills"] button:hover {
        border-color: var(--dh-accent) !important;
        transform: translateY(-1px);
    }

    /* Bestaande zijbalknavigatie krijgt een zachte hover */
    [data-testid="stSidebar"] [data-testid="stRadio"] label {
        padding: 9px 10px !important;
        border-radius: 8px !important;
        margin-bottom: 3px !important;
        transition: 0.15s;
    }
    [data-testid="stSidebar"] [data-testid="stRadio"] input[type="radio"],
    [data-testid="stSidebar"] [data-testid="stRadio"] label > div:first-child,
    [data-testid="stSidebar"] [data-testid="stRadio"] label > div > div:first-child {
        display: none !important;
    }
    [data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked) {
        background-color: #ffe5e5 !important;
        font-weight: 600 !important;
    }
    [data-testid="stSidebar"] [data-testid="stRadio"] label p {
        margin: 0 !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

st.sidebar.markdown("### MODULE")
module = st.sidebar.radio(
    "Kies een module",
    ["🏠 Startpagina", "📉 Shrink Analyzer", "♻️ Leeggoedbeheer"],
    key="management_module",
    label_visibility="collapsed",
)

shrink_menu_items = [
    "📊 Dashboard",
    "📦 Product analyse (PRO)",
    "📑 Rapport",
    "➕ Data invoeren",
    "📤 Upload",
    "⚙️ Afdeling beheer",
    "🏷️ StoreOffice productbeheer",
]

if module == "🏠 Startpagina":
    menu = "🏠 Startpagina"
elif module == "♻️ Leeggoedbeheer":
    menu = "♻️ Leeggoedbeheer"
else:
    st.sidebar.markdown("### SHRINK NAVIGATIE")
    menu = st.sidebar.radio(
        "Shrink navigatie",
        shrink_menu_items,
        key="shrink_module_navigation",
        label_visibility="collapsed",
    )

if module != "🏠 Startpagina":
    st.sidebar.button(
        "↩ Terug naar startpagina",
        use_container_width=True,
        on_click=set_management_module,
        args=("🏠 Startpagina",),
    )

show_flash()
st.sidebar.caption(f"Management {APP_VERSION}")


# =====================
# =====================
# MANAGEMENT STARTPAGINA
# =====================

if menu == "🏠 Startpagina":
    st.title("Delhaize Halle Management")
    st.caption("Centraal overzicht voor het beheer en de opvolging van de winkel.")
    st.caption(f"App-versie: {APP_VERSION}")

    st.markdown(
        """
        <style>
        .module-card {
            border: 1px solid rgba(128,128,128,.22);
            transition: transform .22s ease, box-shadow .22s ease, border-color .22s ease;
            border-radius: 18px;
            padding: 22px;
            min-height: 220px;
            background: linear-gradient(145deg, rgba(255,255,255,.96), rgba(246,248,249,.96));
            box-shadow: 0 5px 18px rgba(20,35,45,.05);
        }
        .module-card:hover {
            transform: translateY(-3px);
            border-color: rgba(38,143,121,.48);
            box-shadow: 0 10px 24px rgba(20,35,45,.10);
        }
        /* Compacte, gecentreerde actieknoppen onder de modulekaarten */
        div[class*="st-key-open_shrink_module"],
        div[class*="st-key-open_leeggoed_module"] {
            width: 78% !important;
            margin: 12px auto 0 auto !important;
        }
        div[class*="st-key-open_shrink_module"] button,
        div[class*="st-key-open_leeggoed_module"] button {
            min-height: 32px !important;
            height: 32px !important;
            padding: 4px 12px !important;
            border-radius: 9px !important;
            font-size: 12px !important;
            line-height: 1.2 !important;
            box-shadow: 0 2px 7px rgba(20,35,45,.07) !important;
        }
        div[class*="st-key-open_shrink_module"] button:hover,
        div[class*="st-key-open_leeggoed_module"] button:hover {
            transform: translateY(-1px);
            box-shadow: 0 5px 12px rgba(20,35,45,.12) !important;
        }
        .module-icon { font-size: 38px; margin-bottom: 12px; }
        .module-title { font-size: 23px; font-weight: 750; margin-bottom: 8px; color: #20252b; }
        .module-description { font-size: 14px; line-height: 1.55; color: #69727c; min-height: 64px; }
        .module-tag { display:inline-block; margin-top:12px; padding:5px 10px; border-radius:20px; background:#e8f4ef; color:#18765f; font-size:12px; font-weight:650; }
        </style>
        """,
        unsafe_allow_html=True,
    )

    left, right = st.columns(2, gap="large")
    with left:
        st.markdown(
            """
            <div class="module-card">
              <div class="module-icon">📉</div>
              <div class="module-title">Shrink Analyzer</div>
              <div class="module-description">
                Volg derving, omzet, afdelingen, producten en trends.
                Analyseer waar verliezen ontstaan en waar bijsturing nodig is.
              </div>
              <span class="module-tag">DERVING & ANALYSE</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
        st.button(
            "Open Shrink Analyzer  →",
            key="open_shrink_module",
            use_container_width=True,
            type="primary",
            on_click=set_management_module,
            args=("📉 Shrink Analyzer",),
        )

    with right:
        st.markdown(
            """
            <div class="module-card">
              <div class="module-icon">♻️</div>
              <div class="module-title">Leeggoedbeheer</div>
              <div class="module-description">
                Beheer retourbonnen, ophalingen, verwerking, terugbetalingen
                en SST-tickets vanuit één duidelijk overzicht.
              </div>
              <span class="module-tag">RETOUR & CREDITERING</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
        st.button(
            "Open Leeggoedbeheer  →",
            key="open_leeggoed_module",
            use_container_width=True,
            type="primary",
            on_click=set_management_module,
            args=("♻️ Leeggoedbeheer",),
        )

    st.divider()
    st.markdown("#### Eén platform, twee afzonderlijke modules")
    st.caption(
        "Shrink en Leeggoed gebruiken hun eigen gegevens en bestaande Supabase-tabellen. "
        "Je kunt beide onderdelen onafhankelijk beheren en later uitbreiden."
    )

# STOREOFFICE PRODUCTBEHEER
# =====================

if menu == "♻️ Leeggoedbeheer":

    st.title("♻️ Leeggoedbeheer")
    st.caption("Retourbonnen, ophalingen, verwerking, SST-tickets en maandelijkse verschillen.")
    st.caption(f"App-versie: {APP_VERSION}")

    try:
        leeggoed = fetch_all("leeggoed_retourbonnen")
        categorieen = fetch_all("leeggoed_categorieen")
    except Exception as exc:
        st.error(f"De leeggoedtabellen konden niet worden geladen: {exc}")
        st.stop()

    if leeggoed.empty:
        leeggoed = pd.DataFrame(columns=["id", "datum_bon", "bonnummer", "categorie", "verwacht_totaal", "gecrediteerd_bedrag", "verschil", "status", "opgehaald", "datum_opgehaald", "datum_verwerkt", "opmerkingen", "ticketnummer", "is_sst_ticket", "ticketwaarde_verwacht"])
    for c in ["verwacht_totaal", "gecrediteerd_bedrag", "verschil", "ticketwaarde_verwacht", "aantal_stuks", "aantal_stapels"]:
        if c in leeggoed:
            leeggoed[c] = pd.to_numeric(leeggoed[c], errors="coerce")
    for c in ["datum_bon", "datum_opgehaald", "datum_verwerkt"]:
        if c in leeggoed:
            leeggoed[c] = pd.to_datetime(leeggoed[c], errors="coerce")

    # Recentste retourbonnen eerst in alle overzichten en selectielijsten.
    if "datum_bon" in leeggoed:
        leeggoed = leeggoed.sort_values(
            ["datum_bon", "id"] if "id" in leeggoed.columns else ["datum_bon"],
            ascending=False,
            na_position="last",
        ).reset_index(drop=True)

    tab_overzicht, tab_bonnen, tab_toevoegen, tab_sst, tab_maand = st.tabs(["📊 Overzicht", "🧾 Retourbonnen", "➕ Bonregel toevoegen", "🎫 SST-tickets", "📅 Maandoverzicht"])

    with tab_overzicht:
        huidig_jaar = pd.Timestamp.today().year
        beschikbare_jaren = (
            sorted(leeggoed["datum_bon"].dropna().dt.year.astype(int).unique().tolist())
            if not leeggoed.empty and "datum_bon" in leeggoed.columns
            else []
        )
        # Zelfde meerkeuze-pill selector als bij de Shrink Analyzer.
        # Huidig en volgend jaar zijn ook beschikbaar voordat er data voor bestaat.
        jaar_opties = sorted(
            {jaar for jaar in beschikbare_jaren if jaar <= huidig_jaar + 1}
            | {huidig_jaar, huidig_jaar + 1}
        )
        standaard_jaren = [huidig_jaar] if huidig_jaar in jaar_opties else jaar_opties[-1:]

        st.caption("Selecteer de jaren die je wilt bekijken")
        geselecteerde_leeggoed_jaren = st.pills(
            "Jaren",
            options=jaar_opties,
            default=standaard_jaren,
            selection_mode="multi",
            label_visibility="collapsed",
            key="leeggoed_overzicht_jaren",
        )

        if geselecteerde_leeggoed_jaren:
            overzicht_data = leeggoed[
                leeggoed["datum_bon"].notna()
                & (leeggoed["datum_bon"].dt.year.isin(geselecteerde_leeggoed_jaren))
            ].copy()
            periode_tekst = ", ".join(str(jaar) for jaar in geselecteerde_leeggoed_jaren)
        else:
            overzicht_data = leeggoed.iloc[0:0].copy()
            periode_tekst = "Geen jaar geselecteerd"

        st.caption(
            f"Jaren: {periode_tekst} · {len(overzicht_data)} retourbonregels"
        )

        totaal_verwacht = float(overzicht_data["verwacht_totaal"].fillna(0).sum()) if not overzicht_data.empty else 0
        totaal_gecrediteerd = float(overzicht_data["gecrediteerd_bedrag"].fillna(0).sum()) if not overzicht_data.empty else 0
        openstaand = totaal_verwacht - totaal_gecrediteerd
        niet_opgehaald = int((~overzicht_data["opgehaald"].fillna(False).astype(bool)).sum()) if not overzicht_data.empty else 0
        wacht_verwerking = int((overzicht_data["opgehaald"].fillna(False).astype(bool) & overzicht_data["datum_verwerkt"].isna()).sum()) if not overzicht_data.empty else 0
        te_laat = int((overzicht_data["opgehaald"].fillna(False).astype(bool) & overzicht_data["datum_verwerkt"].isna() & ((pd.Timestamp.today().normalize() - overzicht_data["datum_opgehaald"]).dt.days > 8)).sum()) if not overzicht_data.empty else 0
        ticketregels = int(overzicht_data["is_sst_ticket"].fillna(False).astype(bool).sum()) if not overzicht_data.empty else 0
        ticketwaarde = float(overzicht_data.loc[overzicht_data["is_sst_ticket"].fillna(False).astype(bool), "ticketwaarde_verwacht"].fillna(0).sum()) if not overzicht_data.empty else 0
        k1,k2,k3,k4 = st.columns(4)
        k1.metric("Verwacht totaal", format_euro(totaal_verwacht))
        k2.metric("Gecrediteerd", format_euro(totaal_gecrediteerd))
        k3.metric("Verschil verwacht - krediet", format_euro(openstaand))
        k4.metric("Retourbonregels", f"{len(overzicht_data)}")
        k5,k6,k7,k8 = st.columns(4)
        k5.metric("Nog niet opgehaald", niet_opgehaald)
        k6.metric("Wacht op verwerking", wacht_verwerking)
        k7.metric("Meer dan 8 dagen", te_laat)
        k8.metric("SST-ticketregels", ticketregels, help=f"Verwachte ticketwaarde: {format_euro(ticketwaarde)}")
        st.divider()
        st.subheader("Leeggoed in cijfers")
        st.caption("Inzicht in de hoeveelheid leeggoed en de bedragen die nog moeten worden gecrediteerd.")

        if not overzicht_data.empty:
            chart_data = overzicht_data.copy()
            chart_data["aantal_stuks"] = to_num(chart_data["aantal_stuks"])
            chart_data["verwacht_totaal"] = to_num(chart_data["verwacht_totaal"])
            chart_data["gecrediteerd_bedrag"] = to_num(chart_data["gecrediteerd_bedrag"])
            chart_data["is_verwerkt"] = chart_data.get(
                "datum_verwerkt", pd.Series(pd.NaT, index=chart_data.index)
            ).notna()
            chart_data["is_opgehaald"] = chart_data.get(
                "opgehaald", pd.Series(False, index=chart_data.index)
            ).fillna(False).astype(bool)

            bakken_cat = (
                chart_data.groupby("categorie", dropna=False)["aantal_stuks"]
                .sum().reset_index(name="Aantal bakken")
                .sort_values("Aantal bakken", ascending=False)
            )

            # Openstaand = verwacht min werkelijk gecrediteerd.
            # Bereken per categorie; negatieve verschillen worden niet als openstaand getoond.
            chart_data["openstaand_bedrag"] = (
                chart_data["verwacht_totaal"] - chart_data["gecrediteerd_bedrag"]
            ).clip(lower=0)
            open_cat = (
                chart_data.groupby("categorie", dropna=False)["openstaand_bedrag"]
                .sum().reset_index(name="bedrag_openstaand")
            )
            open_cat["categorie_label"] = open_cat["categorie"].fillna("Onbekend").astype(str)
            open_cat["bedrag_openstaand"] = pd.to_numeric(
                open_cat["bedrag_openstaand"], errors="coerce"
            ).fillna(0.0)
            open_cat = open_cat[open_cat["bedrag_openstaand"] > 0.005].sort_values(
                "bedrag_openstaand", ascending=False
            )
            totaal_openstaand = float(open_cat["bedrag_openstaand"].sum()) if not open_cat.empty else 0.0

            status_df = pd.DataFrame({
                "Status": ["Nog niet opgehaald", "Wacht op verwerking", "Verwerkt"],
                "Aantal": [
                    int((~chart_data["is_opgehaald"]).sum()),
                    int((chart_data["is_opgehaald"] & ~chart_data["is_verwerkt"]).sum()),
                    int(chart_data["is_verwerkt"].sum()),
                ],
            })
            status_df = status_df[status_df["Aantal"] > 0]
            totaal_regels = len(chart_data)

            # Twee even hoge kaarten: geen extra metric-widget die de rechterkaart uitrekt.
            chart_left, chart_right = st.columns(2, gap="large")
            with chart_left:
                with st.container(border=True):
                    st.markdown("#### 📦 Bakken per categorie")
                    if not bakken_cat.empty:
                        bars = (
                            alt.Chart(bakken_cat)
                            .mark_bar(cornerRadiusEnd=6, height=23)
                            .encode(
                                x=alt.X(
                                    "Aantal bakken:Q",
                                    title=None,
                                    scale=alt.Scale(zero=True, nice=True),
                                    axis=alt.Axis(grid=True, tickCount=4, format=",.0f"),
                                ),
                                y=alt.Y(
                                    "categorie:N",
                                    sort=alt.SortField(field="Aantal bakken", order="descending"),
                                    title=None,
                                    axis=alt.Axis(labelLimit=150, ticks=False, domain=False),
                                ),
                                color=alt.value("#268F79"),
                                tooltip=[
                                    alt.Tooltip("categorie:N", title="Categorie"),
                                    alt.Tooltip("Aantal bakken:Q", title="Aantal bakken", format=",.0f"),
                                ],
                            )
                            # Extra plotruimte zodat de linkse kaart visueel
                            # even hoog uitkomt als de categoriekaart rechts.
                            .properties(height=255)
                        )
                        st.altair_chart(
                            bars.configure_view(strokeOpacity=0)
                            .configure_axis(labelFontSize=11, titleFontSize=11, gridColor="#E9EDF2")
                            .configure(background="transparent"),
                            use_container_width=True,
                        )
                    else:
                        st.info("Nog geen aantallen beschikbaar.")

            with chart_right:
                with st.container(border=True):
                    st.markdown("##### 💶 Nog te crediteren")
                    st.markdown(
                        f'<div style="font-size:12px;color:var(--text-color);opacity:.62;margin:0 0 5px 2px;">Totaal openstaand</div>'
                        f'<div style="font-size:24px;font-weight:600;line-height:1.2;margin:0 0 6px 2px;">{format_euro(totaal_openstaand)}</div>',
                        unsafe_allow_html=True,
                    )
                    if not open_cat.empty:
                        st.caption("Categorieën met een openstaand bedrag")
                        for categorie_naam in open_cat["categorie_label"].tolist():
                            st.markdown(
                                f"""
                                <div style="
                                    display:flex;
                                    align-items:center;
                                    padding:7px 4px;
                                    border-bottom:1px solid rgba(128,128,128,.12);
                                    font-size:14px;
                                    color:var(--text-color);
                                ">
                                    {categorie_naam}
                                </div>
                                """,
                                unsafe_allow_html=True,
                            )
                    else:
                        st.success("Er staat geen bedrag meer open.")
                        st.caption("Alle retourbonnen zijn volledig gecrediteerd.")

            st.markdown("#### 📊 Verwerkingsstatus")
            status_col, status_info = st.columns([1, 1.7], gap="large")
            with status_col:
                with st.container(border=True):
                    st.markdown("##### Verdeling retourbonnen")
                    if not status_df.empty:
                        donut = (
                            alt.Chart(status_df)
                            .mark_arc(innerRadius=66, outerRadius=100, cornerRadius=4)
                            .encode(
                                theta=alt.Theta("Aantal:Q", stack=True),
                                color=alt.Color(
                                    "Status:N",
                                    scale=alt.Scale(
                                        domain=["Nog niet opgehaald", "Wacht op verwerking", "Verwerkt"],
                                        range=["#D97757", "#E3A23B", "#268F79"],
                                    ),
                                    legend=None,
                                ),
                                tooltip=[
                                    alt.Tooltip("Status:N", title="Status"),
                                    alt.Tooltip("Aantal:Q", title="Retourbonnen", format=",.0f"),
                                ],
                            )
                            .properties(height=235)
                        )
                        st.altair_chart(
                            donut.configure_view(strokeOpacity=0)
                            .configure(background="transparent"),
                            use_container_width=True,
                        )
            with status_info:
                st.markdown("##### Aantallen en percentages")
                status_totaal = status_df.set_index("Status")["Aantal"].to_dict()
                status_items = [
                    ("Nog niet opgehaald", "#D97757", "Bon staat klaar voor ophaling"),
                    ("Wacht op verwerking", "#E3A23B", "Opgehaald, maar nog niet verwerkt"),
                    ("Verwerkt", "#268F79", "Verwerking geregistreerd"),
                ]
                # Alle drie statuskaarten gebruiken exact dezelfde kolomindeling:
                # kleurstrook links, titel/omschrijving midden, aantal/% rechts.
                st.markdown(
                    """
                    <style>
                    /* Streamlit kan de widget-key op de button-wrapper zelf plaatsen
                       of op een bovenliggende div; beide DOM-structuren worden gestyled. */
                    div[class*="st-key-status_click_"] {
                        margin-bottom: -14px !important;
                    }
                    div[class*="st-key-status_click_"] button,
                    div[data-testid="stButton"][class*="st-key-status_click_"] button {
                        width: 100% !important;
                        min-height: 38px !important;
                        display: flex !important;
                        align-items: center !important;
                        justify-content: flex-start !important;
                        text-align: left !important;
                        padding: 6px 0 0 0 !important;
                        margin: 0 !important;
                        border: 0 !important;
                        outline: 0 !important;
                        background: transparent !important;
                        box-shadow: none !important;
                        color: inherit !important;
                        box-sizing: border-box !important;
                    }
                    div[class*="st-key-status_click_"] button p,
                    div[data-testid="stButton"][class*="st-key-status_click_"] button p {
                        width: auto !important;
                        text-align: left !important;
                        font-size: 16px !important;
                        font-weight: 650 !important;
                        line-height: 1.35 !important;
                        margin: 0 !important;
                        padding: 0 !important;
                    }
                    div[class*="st-key-status_click_"] button:hover,
                    div[data-testid="stButton"][class*="st-key-status_click_"] button:hover {
                        color: #268F79 !important;
                        background: transparent !important;
                    }
                    </style>
                    """,
                    unsafe_allow_html=True,
                )

                for label, kleur, omschrijving in status_items:
                    aantal = int(status_totaal.get(label, 0))
                    percentage = (aantal / totaal_regels * 100) if totaal_regels else 0

                    with st.container(border=True):
                        kaart_kleur, kaart_tekst, kaart_cijfers = st.columns(
                            [0.12, 5.2, 0.7],
                            vertical_alignment="top",
                        )

                        with kaart_kleur:
                            st.markdown(
                                f'<div style="width:8px;height:38px;border-radius:8px;background:{kleur};margin:0 auto;"></div>',
                                unsafe_allow_html=True,
                            )

                        with kaart_tekst:
                            if label in ["Nog niet opgehaald", "Wacht op verwerking"]:
                                if st.button(
                                    label,
                                    key=f"status_click_{'niet_opgehaald' if label == 'Nog niet opgehaald' else 'wacht_verwerking'}",
                                    use_container_width=False,
                                    type="tertiary",
                                ):
                                    st.session_state["leeggoed_status_detail"] = label
                            else:
                                st.markdown(
                                    f'<div style="font-weight:650;line-height:1.35;padding-top:3px;">{label}</div>',
                                    unsafe_allow_html=True,
                                )
                            st.markdown(
                                f'<div style="font-size:12px;color:gray;line-height:1.4;">{omschrijving}</div>',
                                unsafe_allow_html=True,
                            )

                        with kaart_cijfers:
                            st.markdown(
                                f"""
                                <div style="text-align:right;padding:2px 0;">
                                  <div style="font-size:22px;font-weight:700;line-height:1.2;">{aantal}</div>
                                  <div style="font-size:12px;color:gray;margin-top:3px;">{percentage:.1f}%</div>
                                </div>
                                """,
                                unsafe_allow_html=True,
                            )

            # Detailweergave verschijnt wanneer een openstaande status wordt aangeklikt.
            geselecteerde_status = st.session_state.get("leeggoed_status_detail")
            if geselecteerde_status in ["Nog niet opgehaald", "Wacht op verwerking"]:
                if geselecteerde_status == "Nog niet opgehaald":
                    detail_mask = ~chart_data["is_opgehaald"]
                else:
                    detail_mask = chart_data["is_opgehaald"] & ~chart_data["is_verwerkt"]

                detail = chart_data.loc[detail_mask].copy()
                detail = detail.sort_values("datum_bon", ascending=False, na_position="last")
                st.divider()
                detail_kop, detail_actie = st.columns([4, 1])
                with detail_kop:
                    st.markdown(f"#### Retourbonnen: {geselecteerde_status}")
                    st.caption(f"{len(detail)} retourbonnen die nog opvolging vragen.")
                with detail_actie:
                    if st.button("Sluiten", key="sluit_status_detail", use_container_width=True):
                        st.session_state.pop("leeggoed_status_detail", None)
                        st.rerun()

                if not detail.empty:
                    detail_kolommen = [
                        c for c in [
                            "datum_bon", "bonnummer", "categorie", "aantal_stuks",
                            "verwacht_totaal", "datum_opgehaald", "ticketnummer", "opmerkingen"
                        ] if c in detail.columns
                    ]
                    detail_tabel = detail[detail_kolommen].copy()
                    for datumkolom in ["datum_bon", "datum_opgehaald"]:
                        if datumkolom in detail_tabel:
                            detail_tabel[datumkolom] = pd.to_datetime(
                                detail_tabel[datumkolom], errors="coerce"
                            ).dt.strftime("%d/%m/%Y")
                    detail_tabel = detail_tabel.rename(columns={
                        "datum_bon": "Datum bon",
                        "bonnummer": "Bonnummer",
                        "categorie": "Categorie",
                        "aantal_stuks": "Aantal bakken",
                        "verwacht_totaal": "Verwacht bedrag",
                        "datum_opgehaald": "Datum opgehaald",
                        "ticketnummer": "SST-ticket",
                        "opmerkingen": "Opmerkingen",
                    })
                    st.dataframe(detail_tabel, use_container_width=True, hide_index=True)
                else:
                    st.success("Er zijn geen retourbonnen meer in deze status.")
        else:
            st.info("Zodra je retourbonnen toevoegt, verschijnen hier de grafieken.")

    with tab_sst:
        st.subheader("SST-ticketopvolging")
        st.caption("Overzicht van retourbonnen waarvoor een SST-ticket werd aangemaakt wegens een scanprobleem.")
        st.metric("Totale verwachte waarde SST-tickets", format_euro(ticketwaarde))
        tickets = leeggoed[leeggoed["is_sst_ticket"].fillna(False).astype(bool)].copy() if not leeggoed.empty else pd.DataFrame()
        if not tickets.empty:
            tickets = tickets.sort_values("datum_bon", ascending=False, na_position="last")
            ticket_display = tickets[[c for c in ["datum_bon", "bonnummer", "categorie", "ticketnummer", "ticketwaarde_verwacht", "opmerkingen"] if c in tickets]].copy()
            if "datum_bon" in ticket_display:
                ticket_display["datum_bon"] = pd.to_datetime(ticket_display["datum_bon"], errors="coerce").dt.strftime("%d/%m/%Y")
            ticket_display = ticket_display.rename(columns={"datum_bon":"Datum bon", "bonnummer":"Bonnummer", "categorie":"Categorie", "ticketnummer":"Ticketnummer", "ticketwaarde_verwacht":"Verwachte ticketwaarde", "opmerkingen":"Opmerkingen"})
            st.dataframe(ticket_display, use_container_width=True, hide_index=True)
            st.caption(f"{len(tickets)} SST-ticketregels")
        else:
            st.success("Er zijn momenteel geen SST-ticketregels.")

    with tab_bonnen:
        st.subheader("Historische en actuele retourbonregels")
        if not leeggoed.empty:
            zoek = st.text_input("Zoek op bonnummer, categorie of ticketnummer", key="leeggoed_zoek")
            view = leeggoed.copy()
            if zoek.strip():
                mask = pd.Series(False, index=view.index)
                for col in ["bonnummer", "categorie", "ticketnummer", "opmerkingen"]:
                    if col in view:
                        mask |= view[col].fillna("").astype(str).str.contains(zoek.strip(), case=False, regex=False)
                view = view[mask]
            toon = [c for c in ["datum_bon", "bonnummer", "categorie", "aantal_stuks", "verwacht_totaal", "opgehaald", "datum_opgehaald", "datum_verwerkt", "gecrediteerd_bedrag", "verschil", "status", "ticketnummer"] if c in view]
            display = view[toon].copy()
            for date_col in ["datum_bon", "datum_opgehaald", "datum_verwerkt"]:
                if date_col in display:
                    display[date_col] = pd.to_datetime(display[date_col], errors="coerce").dt.strftime("%d/%m/%Y")
            display = display.rename(columns={"datum_bon":"Datum bon", "bonnummer":"Bonnummer", "categorie":"Categorie", "aantal_stuks":"Aantal stuks", "verwacht_totaal":"Verwacht", "opgehaald":"Opgehaald", "datum_opgehaald":"Datum opgehaald", "datum_verwerkt":"Datum verwerkt", "gecrediteerd_bedrag":"Gecrediteerd", "verschil":"Verschil", "status":"Status", "ticketnummer":"SST-ticket"})
            st.dataframe(display, use_container_width=True, hide_index=True)
            st.caption(f"{len(view)} van {len(leeggoed)} retourbonregels")
            st.subheader("Retourbon verwerken / bijwerken")
            # Toon in de bewerkselectie uitsluitend regels die nog niet verwerkt zijn.
            # De volledige historiek blijft hierboven zichtbaar in de tabel.
            if "datum_verwerkt" in view.columns:
                te_bewerken = view[view["datum_verwerkt"].isna()].copy()
            else:
                te_bewerken = view[
                    ~view.get("status", pd.Series("", index=view.index))
                    .fillna("")
                    .astype(str)
                    .str.casefold()
                    .isin(["afgesloten", "verwerkt"])
                ].copy()

            opties = te_bewerken["id"].dropna().tolist() if "id" in te_bewerken else []
            if opties:
                gekozen_id = st.selectbox(
                    "Selecteer een retourbon die nog verwerkt moet worden",
                    opties,
                    format_func=lambda x: (
                        f"{pd.to_datetime(te_bewerken.loc[te_bewerken['id'] == x, 'datum_bon'].iloc[0]).strftime('%d/%m/%Y')} · "
                        f"bon {te_bewerken.loc[te_bewerken['id'] == x, 'bonnummer'].iloc[0]} · "
                        f"{te_bewerken.loc[te_bewerken['id'] == x, 'categorie'].iloc[0]}"
                    ),
                    key="leeggoed_openstaande_bon_selectie",
                )
                rij = view[view["id"] == gekozen_id].iloc[0]
                with st.form("leeggoed_update_form"):
                    opgehaald_n = st.checkbox("Opgehaald?", value=bool(rij.get("opgehaald", False)))
                    datum_op = st.date_input("Datum opgehaald", value=rij["datum_opgehaald"].date() if pd.notna(rij.get("datum_opgehaald")) else datetime.date.today())
                    verwerkt_n = st.checkbox("Verwerkt / gecrediteerd?", value=pd.notna(rij.get("datum_verwerkt")))
                    datum_ver = st.date_input("Datum verwerkt", value=rij["datum_verwerkt"].date() if pd.notna(rij.get("datum_verwerkt")) else datetime.date.today())
                    verwacht_aantal = int(rij.get("aantal_stuks") or 0)
                    verwacht_bedrag = float(rij.get("verwacht_totaal") or 0)
                    bestaand_aantal = rij.get("verwerkt_aantal_bakken")
                    bestaand_aantal = int(bestaand_aantal) if pd.notna(bestaand_aantal) else verwacht_aantal
                    bestaand_krediet = rij.get("gecrediteerd_bedrag")
                    bestaand_krediet = float(bestaand_krediet) if pd.notna(bestaand_krediet) else verwacht_bedrag
                    st.caption(
                        f"Standaard wordt {verwacht_aantal} bakken en {format_euro(verwacht_bedrag)} "
                        "ingevuld. Pas dit alleen aan als de verwerking afwijkt."
                    )
                    aantal_verwerkt = st.number_input("Verwerkt aantal bakken", min_value=0, step=1, value=bestaand_aantal)
                    krediet = st.number_input("Gecrediteerd bedrag (€)", min_value=0.0, step=0.01, value=bestaand_krediet)
                    notitie = st.text_input("Opmerkingen", value="" if pd.isna(rij.get("opmerkingen")) else str(rij.get("opmerkingen")))
                    ticket = st.checkbox("SST-ticket", value=bool(rij.get("is_sst_ticket", False)))
                    ticketnr = st.text_input("Ticketnummer", value=str(rij.get("ticketnummer") or ""))
                    bestaand_ticketbedrag = rij.get("ticketwaarde_verwacht")
                    bestaand_ticketbedrag = float(bestaand_ticketbedrag) if pd.notna(bestaand_ticketbedrag) else 0.0
                    ticketbedrag = st.number_input("Verwachte ticketwaarde (€)", min_value=0.0, step=0.01, value=bestaand_ticketbedrag)
                    save = st.form_submit_button("Wijzigingen opslaan", type="primary")
                if save:
                    if verwerkt_n:
                        status_n = "Afgesloten" if abs(float(rij.get("verwacht_totaal") or 0) - float(krediet)) < 0.01 else "Verschil controleren"
                    elif opgehaald_n:
                        status_n = "Te laat - meer dan 8 dagen" if (datetime.date.today() - datum_op).days > 8 else "Wacht op verwerking"
                    else:
                        status_n = "Nog niet opgehaald"
                    update = {"opgehaald": opgehaald_n, "datum_opgehaald": datum_op.isoformat() if opgehaald_n else None, "datum_verwerkt": datum_ver.isoformat() if verwerkt_n else None, "verwerkt_aantal_bakken": int(aantal_verwerkt), "gecrediteerd_bedrag": float(krediet) if verwerkt_n else None, "verschil": round(float(rij.get("verwacht_totaal") or 0) - float(krediet), 2) if verwerkt_n else None, "opmerkingen": notitie, "is_sst_ticket": ticket, "ticketnummer": ticketnr or None, "ticketwaarde_verwacht": float(ticketbedrag) if ticket else 0, "status": status_n}
                    try:
                        get_supabase().table("leeggoed_retourbonnen").update(update).eq("id", int(gekozen_id)).eq("store_id", STORE_ID).execute()
                        st.cache_data.clear()
                        st.success("Retourbonregel bijgewerkt.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Opslaan mislukt: {exc}")
            else:
                st.success("Alle retourbonnen zijn verwerkt. Er zijn geen openstaande regels om bij te werken.")
        else:
            st.info("Er zijn nog geen retourbonregels.")

    with tab_toevoegen:
        st.subheader("Nieuwe retourbonregel")
        if categorieen.empty:
            st.error("Geen categorieën gevonden in leeggoed_categorieen.")
        else:
            # VOEDING grijs is geen geldige leeggoedcategorie meer.
            # Historische retourbonregels blijven behouden; alleen nieuwe invoer wordt gefilterd.
            cats = categorieen[
                categorieen["actief"].fillna(True).astype(bool)
                & (categorieen["categorie"].astype(str).str.strip() != "VOEDING grijs")
            ].copy()
            cat_namen = cats["categorie"].tolist()

            # Deze twee keuzelijsten staan bewust BUITEN het formulier.
            # Streamlit-formulieren voeren geen rerun uit bij een wijziging,
            # waardoor een oude stapelgrootte-selectbox anders zichtbaar kan blijven.
            categorie = st.selectbox("Categorie", cat_namen, key="leeggoed_categorie_v18")
            cat = cats[cats["categorie"] == categorie].iloc[0]
            stapels = json.loads(cat["stapelgroottes"]) if isinstance(cat["stapelgroottes"], str) else (cat["stapelgroottes"] or [])
            categorie_key = str(categorie).strip().casefold()
            vaste_stapelgroottes = {
                "fr&gr blauw": 96,
                "beenh zwart": 80,
                "quarter box": 5,
                "dps droog": 40,
                "dolly": 12,
            }
            if categorie_key == "fr&gr groen":
                per_stapel = st.selectbox(
                    "Bakken per stapel",
                    [60, 120, 240],
                    key="leeggoed_stapelgrootte_frgr_groen_v18",
                )
            else:
                if categorie_key not in vaste_stapelgroottes:
                    st.error(f"Geen vaste stapelgrootte ingesteld voor categorie: {categorie}")
                    st.stop()
                per_stapel = vaste_stapelgroottes[categorie_key]
                st.info(f"Bakken per stapel: **{per_stapel}**")
                if categorie_key == "fr&gr blauw":
                    st.caption("Altijd 96 bakken per stapel. Eén europallet wordt automatisch toegevoegd.")

            with st.form("leeggoed_nieuwe_regel_v18"):
                datum_bon = st.date_input("Datum bon", value=datetime.date.today())
                bonnummer = st.text_input("Bonnummer")
                aantal_stapels = st.number_input("Aantal stapels", min_value=0, step=1, value=1)
                if categorie_key == "fr&gr blauw":
                    europallets = float(aantal_stapels)
                    st.caption(f"Europallets automatisch: {int(europallets)}")
                else:
                    europallets = st.number_input("Aantal europallets", min_value=0.0, step=1.0, value=0.0)
                # Dolly-regels: automatisch één dolly per stapel voor groen, zwart en DPS droog.
                # Blauw en Quarter Box krijgen geen inbegrepen dolly.
                categorie_key = str(categorie).strip().casefold()
                if categorie_key in ["fr&gr groen", "beenh zwart", "dps droog"]:
                    st.caption("Automatisch: 1 dolly van €40 per stapel wordt meegerekend.")
                elif categorie_key == "dolly":
                    st.caption("Automatisch: 12 dolly's per stapel aan €40 per stuk.")
                else:
                    st.caption("Geen inbegrepen dolly voor deze categorie (ook niet voor FR&GR blauw of Quarter Box).")
                extra_dollys = st.number_input("Extra dolly's (optioneel)", min_value=0.0, step=1.0, value=0.0)
                opgehaald_nieuw = st.checkbox("Al opgehaald?")
                datum_op_nieuw = st.date_input("Datum opgehaald", value=datetime.date.today())
                sst_nieuw = st.checkbox("SST-ticketregel")
                ticketnr_nieuw = st.text_input("SST-ticketnummer")
                opmerkingen_nieuw = st.text_input("Opmerkingen")
                toevoegen = st.form_submit_button("Retourbonregel toevoegen", type="primary")
            if toevoegen:
                if not bonnummer.strip():
                    st.error("Vul eerst een bonnummer in.")
                elif aantal_stapels <= 0:
                    st.error("Het aantal stapels moet groter zijn dan nul.")
                else:
                    stuks = int(per_stapel * aantal_stapels)
                    prijs = float(cat["waarde_per_stuk"])
                    # DOLLY als aparte categorie: 12 stuks per stapel, elk €40.
                    categorie_key = str(categorie).strip().casefold()
                    if categorie_key == "dolly":
                        stuks = int(12 * aantal_stapels)
                        prijs = 40.0
                        bedrag = round(stuks * prijs, 2)
                        inbegrepen_dolly = 0.0
                        dolly_bedrag = round(float(extra_dollys) * 40.0, 2)
                    else:
                        bedrag = round(stuks * prijs, 2)
                        inbegrepen_dolly = float(aantal_stapels) if categorie_key in ["fr&gr groen", "beenh zwart", "dps droog"] else 0.0
                        dolly_bedrag = round((inbegrepen_dolly + float(extra_dollys)) * 40.0, 2)
                    waarde_pallet = float(cat.get("waarde_europallet", 12) or 0)
                    pallet_bedrag = round(europallets * waarde_pallet, 2)
                    verwacht = round(bedrag + dolly_bedrag + pallet_bedrag, 2)
                    record = {"store_id": STORE_ID, "datum_bon": datum_bon.isoformat(), "bonnummer": bonnummer.strip(), "categorie": categorie, "bakken_per_stapel": int(per_stapel), "aantal_stapels": float(aantal_stapels), "aantal_stuks": stuks, "waarde_per_stuk": prijs, "bedrag_stuks": bedrag, "aantal_extra_dollys": float(extra_dollys), "waarde_extra_dollys": dolly_bedrag, "aantal_europallets": float(europallets), "waarde_europallets": pallet_bedrag, "verwacht_totaal": verwacht, "opgehaald": bool(opgehaald_nieuw), "datum_opgehaald": datum_op_nieuw.isoformat() if opgehaald_nieuw else None, "status": "Wacht op verwerking" if opgehaald_nieuw else "Nog niet opgehaald", "opmerkingen": opmerkingen_nieuw, "ticketnummer": ticketnr_nieuw or None, "is_sst_ticket": bool(sst_nieuw), "ticketwaarde_verwacht": verwacht if sst_nieuw else 0, "bron": "app"}
                    try:
                        get_supabase().table("leeggoed_retourbonnen").insert(record).execute()
                        st.cache_data.clear()
                        st.success(f"Retourbonregel toegevoegd. Verwacht totaal: {format_euro(verwacht)}")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Toevoegen mislukt: {exc}")

    with tab_maand:
        st.subheader("Maandoverzicht")
        if not leeggoed.empty:
            maand = leeggoed.dropna(subset=["datum_bon"]).copy()
            maand["Maand"] = maand["datum_bon"].dt.to_period("M").astype(str)
            overzicht = maand.groupby("Maand").agg(
                **{"Totaal verwacht": ("verwacht_totaal", "sum"),
                   "Totaal gecrediteerd": ("gecrediteerd_bedrag", "sum"),
                   "Aantal retourbonregels": ("id", "count")}
            ).reset_index()
            overzicht["Openstaand verschil"] = overzicht["Totaal verwacht"] - overzicht["Totaal gecrediteerd"].fillna(0)
            overzicht = overzicht.sort_values("Maand", ascending=False)
            if "is_sst_ticket" in maand:
                ticketmaand = maand[maand["is_sst_ticket"].fillna(False).astype(bool)].groupby("Maand")["ticketwaarde_verwacht"].sum()
                overzicht["Ticketwaarde verwacht"] = overzicht["Maand"].map(ticketmaand).fillna(0)
            st.dataframe(overzicht, use_container_width=True, hide_index=True, column_config={c: st.column_config.NumberColumn(format="€ %.2f") for c in ["Totaal verwacht", "Totaal gecrediteerd", "Openstaand verschil", "Ticketwaarde verwacht"] if c in overzicht})
        else:
            st.info("Er zijn nog geen gegevens om per maand te tonen.")

elif menu == "🏷️ StoreOffice productbeheer":

    st.title("🏷️ StoreOffice – Productbeheer")
    st.write(
        "Importeer assortimentexports uit StoreOffice. HOPE is de unieke sleutel; "
        "EAN-nummers worden bewust niet opgeslagen."
    )
    st.info(
        "De export is leidend voor de afdeling. De import werkt zowel de tabel "
        "`producten` als de bestaande `product_afdelingen`-mapping bij. "
        "Er wordt pas geschreven nadat je de preview expliciet bevestigt."
    )

    uploads = st.file_uploader(
        "Kies één of meerdere StoreOffice CSV-bestanden",
        type=["csv"],
        accept_multiple_files=True,
        key="storeoffice_csv_uploads",
    )

    def lees_storeoffice_csv(upload):
        # StoreOffice-export gebruikt puntkomma's en kan UTF-8-BOM bevatten.
        raw = upload.getvalue()
        fouten = []
        for encoding in ("utf-8-sig", "cp1252", "latin1"):
            try:
                frame = pd.read_csv(BytesIO(raw), sep=";", dtype=str, encoding=encoding)
                break
            except UnicodeDecodeError as exc:
                fouten.append(str(exc))
        else:
            raise ValueError("CSV kon niet gelezen worden met UTF-8 of Windows-1252.")
        frame.columns = frame.columns.astype(str).str.strip()
        vereist = ["Hope", "Beschrijving", "Rayon"]
        ontbrekend = [kolom for kolom in vereist if kolom not in frame.columns]
        if ontbrekend:
            raise ValueError(
                f"{upload.name}: ontbrekende verplichte kolommen: {', '.join(ontbrekend)}"
            )

        frame["hope"] = normalize_hope(frame["Hope"])
        frame["productnaam"] = frame["Beschrijving"].fillna("").astype(str).str.strip()
        frame["afdeling"] = (
            frame["Rayon"].fillna("").astype(str)
            .str.extract(r"-\s*(.*)$")[0]
            .fillna(frame["Rayon"].fillna("").astype(str))
            .str.strip().str.upper()
        )
        # StoreOffice gebruikt soms een uitgebreidere rayonbenaming dan de
        # vaste afdelingsnamen in Shrink Analyzer. Normaliseer die hier.
        afdeling_aliases = {
            # StoreOffice-rayons samenbrengen onder de vaste app-afdelingen.
            "VERS GEVOGELTE & WILD": "GEVOGELTE",
            "VIS & SAURISSERIE": "VIS EN SAURISSERIE",
            "FIJNE VLEESWAREN": "CHARCUTERIE",
            "VERSNIJDINGSSTAND DERDEN": "CHARCUTERIE",
            "FRUIT & GROENTEN": "FRUIT EN GROENTEN",
            # Beide schrijfwijzen uit StoreOffice naar dezelfde aparte afdeling.
            "TEXTIEL - NONFOOD": "TEXTIEL - NONFOOD",
            "TEXTIEL - NON FOOD": "TEXTIEL - NONFOOD",
        }
        frame["afdeling"] = frame["afdeling"].replace(afdeling_aliases)
        frame["categorie"] = (
            frame["Categorie"].fillna("").astype(str).str.strip()
            if "Categorie" in frame else ""
        )
        frame["subcategorie"] = (
            frame["Sub categorie"].fillna("").astype(str).str.strip()
            if "Sub categorie" in frame else ""
        )
        frame["leverancier"] = (
            frame["Leverancier"].fillna("").astype(str).str.strip()
            if "Leverancier" in frame else ""
        )
        frame["bronbestand"] = upload.name

        frame = frame[
            ["hope", "productnaam", "afdeling", "categorie", "subcategorie",
             "leverancier", "bronbestand"]
        ].copy()
        frame = frame[
            frame["hope"].ne("")
            & frame["productnaam"].ne("")
            & frame["afdeling"].ne("")
        ].copy()
        return frame

    if uploads:
        frames, leesfouten = [], []
        for upload in uploads:
            try:
                frames.append(lees_storeoffice_csv(upload))
            except Exception as exc:
                leesfouten.append(str(exc))

        for fout in leesfouten:
            st.error(fout)

        if frames:
            raw_products = pd.concat(frames, ignore_index=True)
            onbekende_afdelingen = sorted(
                set(raw_products["afdeling"]) - set(AFDELINGEN)
            )
            if onbekende_afdelingen:
                st.error(
                    "Deze afdelingen uit Rayon staan niet in de huidige AFDELINGEN-lijst: "
                    + ", ".join(onbekende_afdelingen)
                    + ". Pas de afdelingslijst eerst aan; er wordt niets geïmporteerd."
                )
            else:
                # Controleer of hetzelfde HOPE-nummer in de exports aan meerdere
                # afdelingen of productnamen gekoppeld is.
                controle = raw_products.groupby("hope").agg(
                    aantal_afdelingen=("afdeling", "nunique"),
                    aantal_namen=("productnaam", "nunique"),
                )
                conflicterende_hopes = controle[
                    (controle["aantal_afdelingen"] > 1)
                    | (controle["aantal_namen"] > 1)
                ].index.tolist()

                if conflicterende_hopes:
                    st.error(
                        f"{len(conflicterende_hopes)} HOPE-nummer(s) hebben "
                        "tegenstrijdige productinformatie in de geselecteerde exports. "
                        "Deze worden niet geïmporteerd."
                    )
                    st.dataframe(
                        raw_products[raw_products["hope"].isin(conflicterende_hopes)],
                        use_container_width=True,
                        hide_index=True,
                    )

                klaar = raw_products[
                    ~raw_products["hope"].isin(conflicterende_hopes)
                ].copy()

                # Eén record per HOPE. Meerdere EAN-regels worden dus samengevoegd.
                producten_import = (
                    klaar.sort_values(["hope", "bronbestand"])
                    .drop_duplicates("hope", keep="last")
                    .drop(columns=["bronbestand"])
                    .sort_values(["afdeling", "productnaam"])
                    .reset_index(drop=True)
                )

                st.subheader("Voorbeeld en importcontrole")
                c1, c2, c3 = st.columns(3)
                c1.metric("CSV-regels", f"{len(raw_products):,}".replace(",", "."))
                c2.metric("Unieke HOPE's", f"{len(producten_import):,}".replace(",", "."))
                c3.metric("Niet geïmporteerd wegens conflict", len(conflicterende_hopes))

                st.caption(
                    "Controleer de gegevens hieronder. EAN, prijzen en andere "
                    "niet-noodzakelijke velden worden niet opgeslagen."
                )
                st.dataframe(
                    producten_import.head(100),
                    use_container_width=True,
                    hide_index=True,
                )
                st.download_button(
                    "⬇️ Download import-preview",
                    data=producten_import.to_csv(index=False, sep=";").encode("utf-8-sig"),
                    file_name="storeoffice_producten_preview.csv",
                    mime="text/csv",
                )

                st.session_state["storeoffice_import_preview"] = producten_import

                st.warning(
                    "Let op: de import overschrijft de afdeling in product_afdelingen "
                    "volgens StoreOffice. De historische regels in shrink_data worden "
                    "niet gewijzigd."
                )

                bevestiging = st.checkbox(
                    "Ik heb de preview gecontroleerd en wil deze producten opslaan.",
                    key="storeoffice_import_bevestigd",
                )
                if st.button(
                    "💾 StoreOffice-producten importeren",
                    type="primary",
                    disabled=not bevestiging or producten_import.empty,
                    key="storeoffice_import_save",
                ):
                    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    product_rows = []
                    mapping_rows = []
                    for row in producten_import.to_dict(orient="records"):
                        product_rows.append({
                            "store_id": STORE_ID,
                            "hope": str(row["hope"]),
                            "productnaam": str(row["productnaam"]),
                            "afdeling": str(row["afdeling"]),
                            "categorie": str(row["categorie"]) or None,
                            "subcategorie": str(row["subcategorie"]) or None,
                            "leverancier": str(row["leverancier"]) or None,
                            "laatste_update": now,
                        })
                        mapping_rows.append({
                            "store_id": STORE_ID,
                            "hope": str(row["hope"]),
                            "afdeling": str(row["afdeling"]),
                        })

                    sb = get_supabase()
                    try:
                        with st.spinner("Productinformatie en HOPE-mapping opslaan..."):
                            for start in range(0, len(product_rows), 500):
                                sb.table("producten").upsert(
                                    product_rows[start:start + 500],
                                    on_conflict="store_id,hope",
                                ).execute()
                            for start in range(0, len(mapping_rows), 500):
                                sb.table("product_afdelingen").upsert(
                                    mapping_rows[start:start + 500],
                                    on_conflict="store_id,hope",
                                ).execute()

                        load_mapping.clear()
                        load_products.clear()
                        load_shrink_data.clear()
                        st.session_state.pop("storeoffice_import_preview", None)
                        st.success(
                            f"Import voltooid: {len(product_rows):,} unieke HOPE-producten "
                            "opgeslagen en de afdelingsmapping bijgewerkt."
                        )
                    except Exception as exc:
                        st.error(
                            "Import niet volledig afgerond. Controleer de foutmelding "
                            "en de tabellen in Supabase voordat je opnieuw importeert: "
                            f"{exc}"
                        )
    


    # Actueel overzicht van de volledige StoreOffice-productcatalogus.
    st.divider()
    st.subheader("📊 Aantal toegewezen producten per afdeling")
    st.caption(
        "StoreOffice bevat het volledige vaste assortiment. De shrinktelling toont "
        "hoeveel van die producten al minstens één keer in shrink_data voorkomen."
    )

    catalogus = load_products()
    if catalogus.empty:
        st.info("Er zijn nog geen StoreOffice-producten geïmporteerd.")
    else:
        catalogus = catalogus.copy()
        catalogus["hope"] = normalize_hope(catalogus["hope"])
        catalogus["afdeling"] = catalogus["afdeling"].fillna("ONBEKEND").astype(str).str.strip().str.upper()
        catalogus = catalogus.drop_duplicates("hope", keep="last")

        shrink = load_shrink_data()
        if shrink.empty:
            hopes_met_shrink = set()
        else:
            hopes_met_shrink = set(normalize_hope(shrink["hope"]).loc[lambda x: x.ne("")].unique())

        catalogus["Heeft shrinkdata"] = catalogus["hope"].isin(hopes_met_shrink)
        overzicht = pd.DataFrame({"Afdeling": AFDELINGEN})
        if (catalogus["afdeling"] == "ONBEKEND").any():
            overzicht = pd.concat([overzicht, pd.DataFrame([{"Afdeling": "ONBEKEND"}])], ignore_index=True)

        aantallen = catalogus.groupby("afdeling").agg(
            toegewezen=("hope", "nunique"),
            met_shrink=("Heeft shrinkdata", "sum"),
        )
        overzicht["Toegewezen producten"] = overzicht["Afdeling"].map(aantallen["toegewezen"]).fillna(0).astype(int)
        overzicht["Met shrinkdata"] = overzicht["Afdeling"].map(aantallen["met_shrink"]).fillna(0).astype(int)
        overzicht["Zonder shrinkdata"] = overzicht["Toegewezen producten"] - overzicht["Met shrinkdata"]

        totaal_producten = int(catalogus["hope"].nunique())
        totaal_met_shrink = int(catalogus["Heeft shrinkdata"].sum())
        kol1, kol2, kol3 = st.columns(3)
        kol1.metric("Totaal toegewezen producten", f"{totaal_producten:,}".replace(",", "."))
        kol2.metric("Met shrinkdata", f"{totaal_met_shrink:,}".replace(",", "."))
        kol3.metric("Zonder shrinkdata", f"{totaal_producten - totaal_met_shrink:,}".replace(",", "."))
        st.dataframe(
            overzicht.sort_values(["Toegewezen producten", "Afdeling"], ascending=[False, True]),
            use_container_width=True,
            hide_index=True,
        )


# =====================
# DASHBOARD
# =====================

elif menu == "📊 Dashboard":

    st.title("📊 Wekelijks Shrink Overzicht")
    st.caption("Managementoverzicht · Delhaize Halle")

    df = load_weeks()
    if df.empty:
        st.warning("Geen data")
        st.stop()

    # Compacte afdelingsfilter
    afdeling_opties = sorted(df["afdeling"].dropna().unique())
    with st.container(border=True):
        filter_col1, filter_col2 = st.columns([1, 3])
        with filter_col1:
            select_all = st.checkbox("Alle afdelingen", value=True, key="afd_all")
        with filter_col2:
            selected = afdeling_opties if select_all else st.multiselect(
                "Kies afdeling(en)", afdeling_opties,
                placeholder="Selecteer afdelingen",
                label_visibility="collapsed",
                key="dashboard_afdelingen_v15",
            )

    df = df[df["afdeling"].isin(selected or afdeling_opties)].copy()
    if df.empty:
        st.warning("Geen data voor deze selectie.")
        st.stop()

    # Jaar + week als één sleutel: werkt ook over de jaarwissel heen.
    df["periode"] = df["jaar"] * 100 + df["week"]
    perioden = sorted(df["periode"].unique())
    latest = perioden[-1]
    previous = perioden[-2] if len(perioden) > 1 else None

    total_shrink = df["shrink"].sum()
    total_sales = df["sales"].sum()
    shrink_pct = total_shrink / total_sales * 100 if total_sales > 0 else 0

    current_week = df[df["periode"] == latest]
    previous_week = df[df["periode"] == previous] if previous is not None else df.iloc[0:0]
    current = current_week["shrink"].sum()
    previous_value = previous_week["shrink"].sum()
    delta = current - previous_value

    current_year = int(current_week["jaar"].iloc[0])
    current_week_num = int(current_week["week"].iloc[0])

    st.markdown(
        f'<div style="font-size:13px;color:#718096;margin:2px 0 10px 0;">'
        f'MEEST RECENTE WINKELWEEK · {current_year} · WEEK {current_week_num}</div>',
        unsafe_allow_html=True,
    )

    # KPI's behouden exact de betekenis uit v13: totalen over de volledige selectie,
    # plus de shrink van de meest recente week tegenover de vorige beschikbare week.
    k1, k2, k3, k4 = st.columns([1.2, 1.2, 0.8, 1])
    with k1:
        st.metric("💸 Totale shrink", format_euro(total_shrink))
    with k2:
        st.metric("🛒 Totale sales", format_euro(total_sales))
    with k3:
        st.metric("📊 Shrink %", format_pct(shrink_pct))
    with k4:
        st.metric(
            "📉 Shrink deze week",
            format_euro(current),
            f"{'+' if delta >= 0 else '-'}{format_euro(abs(delta))}" if previous is not None else None,
            delta_color="inverse",
            help="Verschil tegenover de vorige beschikbare winkelweek."
        )

    st.divider()

    # ---------- Jaarvergelijking per winkelweek ----------
    weekly = (
        df.groupby(["jaar", "week"], as_index=False)[["shrink", "sales"]]
        .sum()
        .sort_values(["jaar", "week"])
    )
    weekly["shrink_pct"] = safe_pct(weekly["shrink"], weekly["sales"])

    # Toon ook het huidige en volgende kalenderjaar, zelfs als er nog
    # geen shrinkgegevens voor bestaan. Zo kan het nieuwe jaar vooraf gekozen worden.
    jaren_met_data = sorted(weekly["jaar"].dropna().astype(int).unique().tolist())
    huidig_jaar = pd.Timestamp.today().year
    jaar_opties = sorted({jaar for jaar in jaren_met_data if jaar <= huidig_jaar + 1} | {huidig_jaar, huidig_jaar + 1})
    # Behoud de bestaande standaardselectie: de twee recentste jaren met data.
    standaard_jaren = jaren_met_data[-2:]

    st.subheader("📅 Jaarvergelijking")
    st.caption("Selecteer de jaren die je wilt vergelijken")
    geselecteerde_jaren = st.pills(
        "Jaren",
        options=jaar_opties,
        default=standaard_jaren,
        selection_mode="multi",
        label_visibility="collapsed",
        key="dashboard_jaren",
    )

    weekly_compare = weekly[weekly["jaar"].isin(geselecteerde_jaren or [])].copy()

    if weekly_compare.empty:
        st.info("Selecteer minstens één jaar om de grafieken te bekijken.")
    else:
        # Winkelweek start op donderdag.
        week_datums = weekly_compare[["jaar", "week"]].drop_duplicates().copy()
        week_datums["datum"] = pd.to_datetime(
            week_datums["jaar"].astype(str) + "-01-04"
        )
        week_datums["datum"] = (
            week_datums["datum"]
            - pd.to_timedelta(week_datums["datum"].dt.weekday, unit="D")
            + pd.Timedelta(days=3)
            + pd.to_timedelta((week_datums["week"] - 1) * 7, unit="D")
        )

        shrink_chart = weekly_compare.pivot_table(
            index="week", columns="jaar", values="shrink", aggfunc="sum"
        ).sort_index()
        sales_chart = weekly_compare.pivot_table(
            index="week", columns="jaar", values="sales", aggfunc="sum"
        ).sort_index()
        pct_chart = weekly_compare.pivot_table(
            index="week", columns="jaar", values="shrink_pct", aggfunc="mean"
        ).sort_index()

        shrink_chart.columns = shrink_chart.columns.astype(str)
        sales_chart.columns = sales_chart.columns.astype(str)
        pct_chart.columns = pct_chart.columns.astype(str)

        referentiejaar = max(geselecteerde_jaren)
        datums_referentie = (
            week_datums[week_datums["jaar"] == referentiejaar]
            .set_index("week")["datum"].to_dict()
        )
        labels = [
            f"W{int(w):02d} ({datums_referentie[w]:%d/%m})"
            if w in datums_referentie else f"W{int(w):02d}"
            for w in shrink_chart.index
        ]
        shrink_chart.index = labels
        sales_chart.index = labels
        pct_chart.index = labels

        st.subheader("📉 Shrink per week")
        st.line_chart(
            shrink_chart,
            x_label="Winkelweek (startdatum donderdag)",
            y_label="Shrink (€)",
            use_container_width=True,
        )

        extra1, extra2 = st.columns(2)
        with extra1:
            with st.expander("📈 Sales per week"):
                st.line_chart(
                    sales_chart,
                    x_label="Winkelweek (startdatum donderdag)",
                    y_label="Sales (€)",
                    use_container_width=True,
                )
        with extra2:
            with st.expander("📊 Shrink % per week"):
                st.line_chart(
                    pct_chart,
                    x_label="Winkelweek (startdatum donderdag)",
                    y_label="Shrink (%)",
                    use_container_width=True,
                )

    st.divider()
    st.subheader("⚖️ Verschil vs vorige week per afdeling")
    st.caption("De tabel combineert de laatste week, de vorige week en de volledige historiek.")

    def per_afdeling(data, prefix):
        return data.groupby("afdeling")[["shrink", "sales"]].sum().add_prefix(prefix)

    compare = (
        per_afdeling(current_week, "current_")
        .join(per_afdeling(previous_week, "previous_"), how="outer")
        .fillna(0)
        .join(per_afdeling(df, "total_"), how="left")
    )
    compare["verschil"] = compare["current_shrink"] - compare["previous_shrink"]
    compare["shrink % (week)"] = safe_pct(compare["current_shrink"], compare["current_sales"])
    compare["shrink % (historiek)"] = safe_pct(compare["total_shrink"], compare["total_sales"])

    compare = compare.sort_values("shrink % (historiek)", ascending=False)
    display = compare.rename_axis("Afdeling").reset_index().rename(columns={
        "current_shrink": "Shrink deze week",
        "current_sales": "Sales deze week",
        "previous_shrink": "Shrink vorige week",
        "previous_sales": "Sales vorige week",
        "total_shrink": "Totale shrink historiek",
        "total_sales": "Totale sales historiek",
        "verschil": "Verschil t.o.v. vorige week",
        "shrink % (week)": "Shrink % deze week",
        "shrink % (historiek)": "Shrink % historiek",
    })

    euro_columns = [
        "Shrink deze week", "Sales deze week", "Shrink vorige week",
        "Sales vorige week", "Totale shrink historiek", "Totale sales historiek",
        "Verschil t.o.v. vorige week",
    ]
    for column in euro_columns:
        display[column] = display[column].map(lambda value: format_euro(float(value)))
    for column in ["Shrink % deze week", "Shrink % historiek"]:
        display[column] = display[column].map(lambda value: format_pct(float(value)))

    st.dataframe(
        display,
        use_container_width=True,
        hide_index=True,
        height=min(620, 44 + 38 * len(display)),
    )

# =====================
# AFDELING BEHEER
# =====================

elif menu == "⚙️ Afdeling beheer":

    st.title("⚙️ HOPE → Afdeling beheer")

    df_shrink = load_shrink_data()
    if df_shrink.empty:
        st.warning("Geen data gevonden")
        st.stop()

    df_mapping = load_mapping()
    df_totals = (
        df_shrink.groupby(["hope", "product"], as_index=False)["euro"].sum()
        .sort_values("euro", ascending=False)
    )
    df_onbekend = df_totals[~df_totals["hope"].isin(df_mapping["hope"])]

    if DEBUG:
        st.write("Aantal mapping records:", len(df_mapping))
        st.write("Voorbeeld mapping HOPE:", df_mapping["hope"].head(10).tolist())
        st.write("Voorbeeld totals HOPE:", df_totals["hope"].head(10).tolist())

    if df_onbekend.empty:
        st.success("✅ Alle producten hebben een afdeling toegewezen!")
        st.stop()

    st.metric("🔎 Onbekende producten", len(df_onbekend))

    # Rechtstreekse Delhaize-zoektest op HOPE-nummer (20 producten).
    with st.expander("🌐 Delhaize HOPE-zoektest (gratis test: 20 producten)", expanded=False):
        st.caption(
            "Zoekt maximaal 20 onbekende HOPE-nummers via Delhaize. Per HOPE worden maximaal "
            "2 productcodes gecontroleerd. Er lopen maximaal 4 zoekopdrachten tegelijk, "
            "met kortere time-outs. Dit is enkel een test: er wordt niets automatisch opgeslagen."
        )
        if st.button("Start Delhaize-zoektest voor 20 producten", key="start_delhaize_lookup"):
            te_zoeken = df_onbekend.drop_duplicates("hope").head(20)
            rijen = [
                (str(r.hope).strip(), str(r.product).strip())
                for r in te_zoeken.itertuples(index=False)
            ]
            resultaten = []
            voortgang = st.progress(0)
            status = st.empty()

            def verwerk_hope(hope, naam):
                try:
                    resultaat = test_delhaize_hope_zoek(hope)
                    producten = resultaat.get("producten", [])
                    if producten:
                        return [{
                            "hope": hope, "product": naam, **productinfo,
                            "status": "Resultaat gevonden",
                            "technische info": f"HTTP {resultaat['status']} · {resultaat['response_bytes']} bytes",
                        } for productinfo in producten]
                    return [{
                        "hope": hope, "product": naam,
                        "gevonden product": "Geen passend product gevonden via API",
                        "merk": "", "Delhaize-categorie": "",
                        "webvoorstel": "GEEN DUIDELIJK VOORSTEL", "Delhaize-link": "",
                        "status": "Geen productkaart",
                        "technische info": f"{resultaat['status']} · {resultaat['response_bytes']} bytes · zoekresultaten: {resultaat['aantal_zoekresultaten']} · API-fouten: {len(resultaat['api_errors'])} · {' ; '.join(resultaat['api_errors'])[:160]}",
                    }]
                except Exception as exc:
                    return [{
                        "hope": hope, "product": naam,
                        "gevonden product": "Zoekopdracht mislukt", "merk": "",
                        "Delhaize-categorie": "", "webvoorstel": "GEEN DUIDELIJK VOORSTEL",
                        "Delhaize-link": "", "status": "Fout",
                        "technische info": str(exc)[:250],
                    }]

            # Beperk gelijktijdigheid om Delhaize niet onnodig zwaar te belasten.
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = {
                    executor.submit(verwerk_hope, hope, naam): (hope, naam)
                    for hope, naam in rijen
                }
                afgerond = 0
                for future in as_completed(futures):
                    resultaten.extend(future.result())
                    afgerond += 1
                    status.write(f"Afgewerkt: {afgerond}/{len(rijen)} HOPE-nummers")
                    voortgang.progress(afgerond / len(rijen))

            st.session_state["delhaize_zoekresultaten"] = pd.DataFrame(resultaten)
            status.success("Zoektest afgerond.")

        webresultaten = st.session_state.get("delhaize_zoekresultaten")
        if webresultaten is not None and not webresultaten.empty:
            st.dataframe(
                webresultaten[["hope", "product", "gevonden product", "merk", "Delhaize-categorie", "webvoorstel", "status", "technische info"]],
                use_container_width=True, hide_index=True
            )

            for _, rr in webresultaten[webresultaten["Delhaize-link"].fillna("") != ""].iterrows():
                st.markdown(
                    f"[HOPE {html.escape(str(rr['hope']))} — "
                    f"{html.escape(str(rr['gevonden product']))}]({rr['Delhaize-link']})"
                )

            # Alleen echte API-matches aanbieden voor handmatige controle.
            gevonden = webresultaten[
                (webresultaten["status"] == "Resultaat gevonden")
                & webresultaten["gevonden product"].fillna("").astype(str).str.strip().ne("")
            ].copy()

            if not gevonden.empty:
                st.markdown("**Gevonden producten controleren en toewijzen**")
                st.caption(
                    "Vink alleen de producten aan die correct zijn. Controleer of de voorgestelde "
                    "afdeling klopt; je kunt de afdeling per product aanpassen. Er wordt pas opgeslagen "
                    "wanneer je op de bevestigingsknop klikt."
                )

                review = gevonden[[
                    "hope", "product", "gevonden product", "merk",
                    "Delhaize-categorie", "webvoorstel"
                ]].copy()
                review.insert(0, "bevestigen", False)
                review["afdeling"] = review["webvoorstel"].where(
                    review["webvoorstel"].isin(AFDELINGEN), ""
                )

                reviewed = st.data_editor(
                    review,
                    key="delhaize_review_editor",
                    use_container_width=True,
                    hide_index=True,
                    disabled=[
                        "hope", "product", "gevonden product", "merk",
                        "Delhaize-categorie", "webvoorstel"
                    ],
                    column_config={
                        "bevestigen": st.column_config.CheckboxColumn(
                            "Correct product?", help="Vink aan als de gevonden match klopt."
                        ),
                        "afdeling": st.column_config.SelectboxColumn(
                            "Toe te wijzen afdeling",
                            options=AFDELINGEN,
                            required=True,
                        ),
                    },
                )

                te_bewaren = reviewed[
                    reviewed["bevestigen"].fillna(False)
                    & reviewed["afdeling"].isin(AFDELINGEN)
                ]
                st.caption(f"{len(te_bewaren)} product(en) geselecteerd om op te slaan.")

                if st.button(
                    "💾 Bevestigde Delhaize-resultaten opslaan",
                    key="save_delhaize_confirmed",
                    disabled=te_bewaren.empty,
                ):
                    data = [
                        {
                            "store_id": STORE_ID,
                            "hope": str(row["hope"]),
                            "afdeling": str(row["afdeling"]),
                        }
                        for _, row in te_bewaren.drop_duplicates("hope").iterrows()
                    ]
                    try:
                        get_supabase().table("product_afdelingen").upsert(
                            data, on_conflict="store_id,hope"
                        ).execute()
                        load_mapping.clear()
                        st.session_state.pop("delhaize_zoekresultaten", None)
                        st.session_state.pop("delhaize_review_editor", None)
                        flash(f"✅ {len(data)} gecontroleerde producten toegewezen.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"❌ Opslaan van Delhaize-resultaten mislukt: {exc}")
            else:
                st.info("Er zijn geen bruikbare Delhaize-matches om te bevestigen.")

            st.info(
                "De gevonden resultaten worden niet automatisch opgeslagen. "
                "Alleen aangevinkte producten met een gekozen afdeling worden opgeslagen."
            )

    st.subheader("🤖 Automatische afdelingsvoorstellen")
    st.caption(
        f"De app vergelijkt productnamen met de {len(df_mapping):,} bestaande koppelingen. "
        "Dit zijn voorstellen; er wordt niets opgeslagen zonder jouw bevestiging."
    )
    if st.button("🔍 Analyseer onbekende producten", key="analyse_afdelingen"):
        with st.spinner("Productnamen vergelijken met bestaande afdelingen..."):
            voorstellen = maak_afdelingsvoorstellen(df_shrink, df_mapping, df_onbekend)
            st.session_state["afdelingsvoorstellen"] = voorstellen

    voorstellen = st.session_state.get("afdelingsvoorstellen")
    if voorstellen is not None:
        st.write(
            f"Voorstellen klaar: {len(voorstellen)} producten. "
            f"{(voorstellen['betrouwbaarheid'] == 'Hoog').sum()} hoge, "
            f"{(voorstellen['betrouwbaarheid'] == 'Middel').sum()} middelmatige en "
            f"{(voorstellen['betrouwbaarheid'] == 'Laag').sum()} lage betrouwbaarheid."
        )
        st.dataframe(
            voorstellen.sort_values(["voorstel", "score"], ascending=[True, False]),
            use_container_width=True,
            hide_index=True,
        )

        bruikbare = voorstellen[voorstellen["voorstel"].isin(AFDELINGEN)]
        if not bruikbare.empty:
            st.markdown("**Producten met een voorstel in groep bevestigen**")
            afdeling_voorstel = st.selectbox(
                "Kies voorgestelde afdeling",
                sorted(bruikbare["voorstel"].unique()),
                key="bulk_voorstel_afdeling",
            )
            groep = bruikbare[bruikbare["voorstel"] == afdeling_voorstel]
            st.caption(f"{len(groep)} producten voorgesteld voor {afdeling_voorstel}")
            bevestig_alleen_hoog = st.checkbox(
                "Enkel voorstellen met hoge betrouwbaarheid tonen",
                value=True,
                key="alleen_hoge_voorstellen",
            )
            if bevestig_alleen_hoog:
                groep = groep[groep["betrouwbaarheid"] == "Hoog"]
            st.dataframe(
                groep[["hope", "product", "score", "betrouwbaarheid", "vergelijkbaar product"]],
                use_container_width=True,
                hide_index=True,
            )
            if st.button("Gebruik deze voorgestelde groep in de selectie"):
                st.session_state["selected_hopes"] = groep["hope"].astype(str).tolist()
                st.session_state["suggested_department"] = afdeling_voorstel
                st.rerun()

    st.divider()
    st.subheader("✏️ Afdelingen toewijzen (meerdere tegelijk)")

    zoekterm = st.text_input("Zoek op HOPE of productnaam")
    df_filter = df_onbekend
    if zoekterm:
        df_filter = df_filter[
            df_filter["hope"].str.contains(zoekterm, case=False, na=False, regex=False)
            | df_filter["product"].str.contains(zoekterm, case=False, na=False, regex=False)
        ]
    st.caption(f"{len(df_filter)} resultaten gevonden")

    labels = df_onbekend.drop_duplicates("hope").set_index("hope")["product"].to_dict()
    gefilterde_hopes = df_filter["hope"].drop_duplicates().tolist()

    def selecteer_alles():
        st.session_state["selected_hopes"] = gefilterde_hopes

    st.button("Selecteer alle gefilterde resultaten", on_click=selecteer_alles)

    # Huidige selectie altijd in de opties houden, anders crasht de widget na een nieuwe zoekterm.
    # Waarden die niet meer bestaan (bv. intussen gemapt) eruit halen vóór de widget getekend wordt.
    reeds_gekozen = [h for h in st.session_state.get("selected_hopes", []) if h in labels]
    st.session_state["selected_hopes"] = reeds_gekozen
    opties = list(dict.fromkeys(reeds_gekozen + gefilterde_hopes))

    selected_hopes = st.multiselect(
        "Selecteer HOPE's",
        opties,
        key="selected_hopes",
        format_func=lambda h: f"{h} - {labels.get(h, '')}",
    )

    if selected_hopes:
        voorgestelde_afdeling = st.session_state.get("suggested_department")
        default_index = AFDELINGEN.index(voorgestelde_afdeling) if voorgestelde_afdeling in AFDELINGEN else 0
        nieuwe_afdeling = st.selectbox("Nieuwe afdeling", AFDELINGEN, index=default_index)

        if st.button("💾 Opslaan voor selectie"):
            data = [
                {"store_id": STORE_ID, "hope": hope, "afdeling": nieuwe_afdeling}
                for hope in set(selected_hopes)
            ]
            try:
                get_supabase().table("product_afdelingen").upsert(
                    data, on_conflict="store_id,hope"
                ).execute()
                load_mapping.clear()
                del st.session_state["selected_hopes"]
                st.session_state.pop("suggested_department", None)
                st.session_state.pop("afdelingsvoorstellen", None)
                flash(f"✅ {len(data)} producten toegewezen aan {nieuwe_afdeling}")
                st.rerun()
            except Exception as e:
                st.error(f"❌ Fout bij opslaan: {e}")

# =====================
# PRODUCT ANALYSE
# =====================

elif menu == "📦 Product analyse (PRO)":

    st.title("📦 Shrink Intelligence Dashboard")

    df = load_shrink_data()
    if df.empty:
        st.warning("Geen data")
        st.stop()

    df = with_afdeling(df.dropna(subset=["datum"]))

    # ---------- Compacte filterbalk ----------
    with st.container(border=True):
        st.caption("FILTERS")
        col1, col2, col_supplier = st.columns([1.15, 1.15, 1.15])

        with col1:
            afdeling_keuze = st.selectbox(
                "Afdeling",
                ["Alles"] + sorted(df["afdeling"].dropna().unique()),
                key="productanalyse_afdeling",
            )
        if afdeling_keuze != "Alles":
            df = df[df["afdeling"] == afdeling_keuze]
        if df.empty:
            st.warning("Geen data voor deze afdeling.")
            st.stop()

        with col2:
            reden_opties = sorted(df["reden"].dropna().unique())

            # Bewaar de selectie over Streamlit-reruns heen.
            reden_state_key = "productanalyse_redenen_v9"
            if reden_state_key not in st.session_state:
                st.session_state[reden_state_key] = list(reden_opties)

            # Verwijder redenen die door een andere afdelingsfilter niet meer bestaan.
            huidige_redenen = [
                reden for reden in st.session_state[reden_state_key]
                if reden in reden_opties
            ]
            if not huidige_redenen:
                huidige_redenen = list(reden_opties)
            st.session_state[reden_state_key] = huidige_redenen

            # Initialiseer of vernieuw checkboxstatus wanneer de afdelingsfilter
            # een andere lijst met redenen oplevert.
            reden_options_key = "productanalyse_redenen_options_v9"
            if st.session_state.get(reden_options_key) != tuple(reden_opties):
                for index, reden in enumerate(reden_opties):
                    st.session_state[f"reden_keuze_v9_{index}"] = reden in huidige_redenen
                st.session_state[reden_options_key] = tuple(reden_opties)

            alle_redenen_actief = set(huidige_redenen) == set(reden_opties)
            reden_knop_label = (
                "Alle redenen" if alle_redenen_actief
                else f"{len(huidige_redenen)} van {len(reden_opties)} geselecteerd"
            )

            # Stem labelhoogte en tussenruimte af op de Streamlit-labels
            # boven de selectboxen Afdeling en Leverancier.
            st.markdown(
                '<div style="font-size:16px; font-weight:400; line-height:24px; '
                'margin:0 0 2px 0; padding:0;">Reden</div>',
                unsafe_allow_html=True,
            )
            with st.popover(reden_knop_label, use_container_width=True):
                st.caption("Duid de redenen aan die je wilt opnemen.")

                if st.button(
                    "Selecteer alle redenen",
                    key="selecteer_alle_redenen_v9",
                    use_container_width=True,
                ):
                    st.session_state[reden_state_key] = list(reden_opties)
                    for index in range(len(reden_opties)):
                        st.session_state[f"reden_keuze_v9_{index}"] = True

                reden_cols = st.columns(2)
                nieuwe_selectie = []
                for index, reden in enumerate(reden_opties):
                    key = f"reden_keuze_v9_{index}"
                    if key not in st.session_state:
                        st.session_state[key] = reden in huidige_redenen
                    with reden_cols[index % 2]:
                        if st.checkbox(reden, key=key):
                            nieuwe_selectie.append(reden)

                st.session_state[reden_state_key] = nieuwe_selectie
                if not nieuwe_selectie:
                    st.caption("Geen redenen aangevinkt: alle redenen worden getoond.")
                    geselecteerde_redenen = reden_opties
                else:
                    geselecteerde_redenen = nieuwe_selectie

            # Buiten de popover gebruiken we de opgeslagen selectie.
            geselecteerde_redenen = st.session_state[reden_state_key]
            if not geselecteerde_redenen:
                geselecteerde_redenen = reden_opties

        with col_supplier:
            leveranciers = sorted(
                leverancier for leverancier in df["leverancier"].dropna().astype(str).unique()
                if leverancier.strip()
            )
            leverancier_keuze = st.selectbox(
                "Leverancier",
                ["Alle leveranciers"] + leveranciers,
                key="productanalyse_leverancier",
                help="Typ in het veld om snel een leverancier te zoeken.",
            )
        if leverancier_keuze != "Alle leveranciers":
            df = df[df["leverancier"] == leverancier_keuze]
        if df.empty:
            st.warning("Geen shrinkregistraties gevonden voor deze leverancier.")
            st.stop()

    # ---------- Filters rij 2 ----------
    col3, col4 = st.columns(2)
    filter_mode = st.radio("Filtermodus", ["Winkelweek", "Jaar", "Vrije datums"], horizontal=True)

    with col3:
        if filter_mode == "Jaar":
            st.subheader("📆 Jaar")

            jaren = sorted(
                df["winkeljaar"].dropna().astype(int).unique(),
                reverse=True
            )

            col_jaar, col_week = st.columns(2)

            with col_jaar:
                gekozen_jaar = st.selectbox(
                    "Jaar",
                    jaren,
                    index=0,  # meest recente jaar
                )
            df_jaar = df[df["winkeljaar"] == gekozen_jaar]

            # Winkelweken met data in dit jaar
            weken_jaar = (
                df_jaar.drop_duplicates("week_start")
                .sort_values("week_start")
                .set_index("week_start")["winkelweek"]
            )
            with col_week:
                gekozen_week = st.selectbox(
                    "Week",
                    [None] + weken_jaar.index.tolist(),
                    format_func=lambda d: "Alle weken" if d is None else f"Week {weken_jaar[d]}",
                    key=f"week_in_jaar_{gekozen_jaar}",  # reset naar 'Alle weken' bij ander jaar
                )

            if gekozen_week is None:
                df = df_jaar
                st.caption(f"01/01/{gekozen_jaar} → 31/12/{gekozen_jaar}")
            else:
                # Volledige winkelweek (do → wo), ook als die over de jaarwissel loopt
                df = df[df["week_start"] == gekozen_week]
                st.caption(
                    f"{gekozen_week:%d/%m/%Y} → {gekozen_week + pd.Timedelta(days=6):%d/%m/%Y}"
                )
        elif filter_mode == "Winkelweek":
            st.subheader("📅 Winkelweek")
            weken = (
                df.drop_duplicates("week_start")
                .sort_values("week_start")
                .set_index("week_start")["winkelweek"]
            )
            if weken.empty:
                st.warning("Geen data voor deze selectie")
                st.stop()
            gekozen_start = st.selectbox(
                "Kies week",
                weken.index.tolist(),
                index=len(weken) - 1,
                format_func=lambda d: (
                    f"Week {weken[d]} ({d:%d/%m/%Y} → {d + pd.Timedelta(days=6):%d/%m/%Y})"
                ),
                label_visibility="collapsed",
            )
            df = df[df["week_start"] == gekozen_start]
        else:
            st.subheader("🗓️ Vrije datums")
            date_range = st.date_input(
                "Kies periode",
                [df["datum"].min().date(), df["datum"].max().date()],
                label_visibility="collapsed",
            )
            if isinstance(date_range, (list, tuple)) and len(date_range) == 2:
                # Einddatum volledig meenemen, ook als datum een tijdstip bevat
                van = pd.Timestamp(date_range[0])
                tot = pd.Timestamp(date_range[1]) + pd.Timedelta(days=1)
                df = df[(df["datum"] >= van) & (df["datum"] < tot)]

    with col4:
        st.subheader("🔎 Product zoeken")
        search_hope = st.text_input(
            "Zoek op HOPE-nummer", placeholder="Geef een HOPE-nummer in...",
            label_visibility="collapsed", key="productanalyse_zoek_hope",
        ).strip()
    if search_hope:
        # Toon productmastergegevens onafhankelijk van de gekozen periode.
        # Een product kan immers wel in StoreOffice staan, maar geen shrink hebben
        # binnen de geselecteerde datums/afdeling.
        producten_lookup = load_products()
        product_info = pd.DataFrame()
        if not producten_lookup.empty:
            product_info = producten_lookup[
                producten_lookup["hope"] == search_hope
            ].head(1)

        if not product_info.empty:
            info = product_info.iloc[0]
            st.success(
                f"StoreOffice-product gevonden: **{info.get('productnaam', '')}** "
                f"· Afdeling: **{info.get('afdeling', 'Onbekend')}**"
            )
            extra_info = {
                "HOPE": search_hope,
                "Product": info.get("productnaam", ""),
                "Afdeling": info.get("afdeling", ""),
                "Categorie": info.get("categorie", ""),
                "Subcategorie": info.get("subcategorie", ""),
                "Leverancier": info.get("leverancier", ""),
            }
            st.dataframe(
                pd.DataFrame([extra_info]),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.warning(
                f"HOPE {search_hope} staat niet in de StoreOffice-producttabel. "
                "Controleer of dit HOPE-nummer werd geïmporteerd."
            )

        df = df[df["hope"] == search_hope]
        if df.empty:
            st.info(
                "Dit product is gekend in StoreOffice, maar er zijn geen "
                "shrinkregistraties voor dit HOPE-nummer binnen de huidige "
                "afdeling- en datumfilters. De verliescijfers blijven daarom €0,00."
            )

    # ---------- Afslag analyse (alle redenen binnen de gekozen periode/afdeling) ----------
    # Per product per dag: afslag, verval en TGTG naast elkaar. Verval/TGTG telt enkel mee
    # op dagen waarop dat product ook afgeslagen werd. (Elke dag één keer, ook als er
    # meerdere afslag-redenen zijn.)
    is_afslag = df["reden"].str.contains("AFSLAG", case=False, na=False)
    per_dag = (
        df.assign(
            afslag=df["euro"].where(is_afslag, 0),
            verval=df["euro"].where(df["reden"].str.contains("VERVAL", case=False, na=False), 0),
            tgtg=df["euro"].where(df["reden"] == PAKKET_REDEN, 0),
            heeft_afslag=is_afslag,
        )
        .groupby(["hope", "datum"])[["afslag", "verval", "tgtg", "heeft_afslag"]]
        .agg({"afslag": "sum", "verval": "sum", "tgtg": "sum", "heeft_afslag": "any"})
    )
    per_dag = per_dag[per_dag["heeft_afslag"]]

    afslag_euro = per_dag["afslag"].sum()
    verval_euro = per_dag["verval"].sum()
    tgtg_euro = per_dag["tgtg"].sum()
    effectief_verkocht = afslag_euro - verval_euro - tgtg_euro
    afslag_eff = effectief_verkocht / afslag_euro * 100 if afslag_euro > 0 else 0

    # ---------- Reden-filter pas nu toepassen ----------
    df = df[df["reden"].isin(geselecteerde_redenen)]

    # ---------- KPI's ----------
    verlies_andere = df.loc[df["reden"] == PAKKET_REDEN, "euro"].sum()
    pakketten = verlies_andere / WAARDE_PAKKET
    recup = pakketten * WINST_PER_PAKKET
    bruto = df["euro"].sum()
    netto = bruto - recup

    col1, col2, col3 = st.columns(3)
    col1.metric("💸 Bruto verlies", format_euro(bruto))
    col2.metric("♻️ Too Good to Go", format_euro(recup), f"{int(pakketten)} pakketten")
    col3.metric("💰 Netto verlies", format_euro(netto))

    col4, col5, col6, col7 = st.columns(4)
    col4.metric("📦 Afslag totaal", format_euro(afslag_euro))
    col5.metric("📛 Afslag vuilbak", format_euro(verval_euro))
    col6.metric("♻️ Afslag TGTG", format_euro(tgtg_euro))
    col7.metric("📉 Afslag efficiëntie", format_pct(afslag_eff))

    st.divider()

    st.subheader("📊 Verlies per reden")
    st.bar_chart(df.groupby("reden")["euro"].sum())

    st.subheader("📈 Trend per week")
    trend = df.groupby("week_start")["euro"].sum().sort_index()
    st.line_chart(trend)

    st.subheader("📦 Artikels per afdeling")
    st.bar_chart(df.groupby("afdeling")["product"].nunique().sort_values(ascending=False))

    st.subheader("🏆 Top producten binnen geselecteerde afdeling(en)")
    top_products = (
        df.groupby(["afdeling", "product", "hope"], as_index=False)[["stuks", "euro"]].sum()
        .sort_values(["afdeling", "euro"], ascending=[True, False])
    )
    st.dataframe(top_products, use_container_width=True, hide_index=True)

    # ---------- AI ----------
    st.subheader("🧠 AI inzichten")
    if st.button("Genereer AI inzichten"):
        summary = df.groupby("reden")["euro"].sum().nlargest(5)
        prompt = f"""
        Analyseer deze retail shrink data.

        Top verlies redenen:
        {summary.to_string()}

        Geef:
        - grootste probleem
        - belangrijkste oorzaak
        - 2 concrete acties voor de winkel
        """
        try:
            with st.spinner("AI analyseert..."):
                response = get_openai().responses.create(model="gpt-4o-mini", input=prompt)
            st.success("AI Analyse:")
            st.write(response.output_text)
        except Exception as e:
            st.error(f"AI fout: {e}")

    df_display = df.head(200).drop(columns=["week_start"]).copy()
    df_display["datum"] = format_date_series(df_display["datum"])
    st.dataframe(df_display, hide_index=True)

# =====================
# UPLOAD
# =====================

elif menu == "📤 Upload":

    st.title("📤 Upload shrink_data")
    st.caption("Upload één week of meerdere weken tegelijk. Excel- en CSV-bestanden worden ondersteund.")

    file = st.file_uploader("📎 Kies een shrinkbestand", type=["xlsx", "csv"])

    if file is not None:
        raw_file = file.getvalue()
        file_hash = hashlib.sha256(raw_file).hexdigest()

        try:
            if file.name.lower().endswith(".csv"):
                # StoreOffice/Belgische CSV-bestanden gebruiken vaak ; als scheidingsteken
                # en een komma als decimaalteken.
                try:
                    df = pd.read_csv(
                        BytesIO(raw_file), sep=None, engine="python",
                        decimal=",", encoding="utf-8-sig"
                    )
                except UnicodeDecodeError:
                    df = pd.read_csv(
                        BytesIO(raw_file), sep=None, engine="python",
                        decimal=",", encoding="cp1252"
                    )
            else:
                df = pd.read_excel(BytesIO(raw_file))

            df.columns = df.columns.astype(str).str.strip()

        except Exception as e:
            st.error(f"❌ Het bestand kon niet worden ingelezen: {e}")
            st.stop()

        st.subheader("👀 Preview")
        st.dataframe(df.head(20), use_container_width=True)

        kolommen = {
            "Datum": "datum",
            "Benaming": "product",
            "Reden / Winkel": "reden",
            "Hoeveelheid": "stuks",
            "Totale prijs": "euro",
            "Hope": "hope",
        }
        ontbrekend = [k for k in kolommen if k not in df.columns]
        if ontbrekend:
            st.error(f"❌ Ontbrekende kolommen: {', '.join(ontbrekend)}")
            st.stop()

        df = df.rename(columns=kolommen)
        df["datum"] = pd.to_datetime(df["datum"], errors="coerce", dayfirst=True)
        ongeldige_datums = int(df["datum"].isna().sum())
        df = df[df["datum"].notna()].copy()

        if df.empty:
            st.error("❌ Geen geldige data gevonden.")
            st.stop()
        if len(df) > 10000:
            st.error("❌ Maximaal 10.000 records per upload.")
            st.stop()

        iso = (df["datum"] - pd.Timedelta(days=3)).dt.isocalendar()
        df["week"] = iso.week.astype(int)
        df["jaar"] = iso.year.astype(int)
        df["maand"] = df["datum"].dt.month
        df["stuks"] = to_num(df["stuks"])
        df["euro"] = to_num(df["euro"])
        df["product"] = df["product"].astype(str).str.upper().str.strip()
        df["reden"] = df["reden"].astype(str).str.strip()
        df["hope"] = normalize_hope(df["hope"])
        df = df[df["hope"].ne("")].copy()

        if df.empty:
            st.error("❌ Geen geldige records met een HOPE-nummer gevonden.")
            st.stop()

        df = with_afdeling(df)
        df = df[["datum", "week", "jaar", "maand", "afdeling", "product", "hope", "reden", "stuks", "euro"]]
        df["store_id"] = STORE_ID
        df["categorie"] = "ONBEKEND"
        df["datum"] = df["datum"].dt.strftime("%Y-%m-%d")
        df = df.astype(object).where(df.notna(), None)

        week_info = (
            df[["jaar", "week"]].drop_duplicates()
            .sort_values(["jaar", "week"])
            .apply(lambda r: f"{int(r['jaar'])}-W{int(r['week']):02d}", axis=1)
            .tolist()
        )
        week_label = ", ".join(week_info)

        col1, col2, col3 = st.columns(3)
        col1.metric("📦 Geldige rijen", len(df))
        col2.metric("💸 Totaal €", format_euro(df["euro"].sum()))
        col3.metric("🗓️ Aantal weken", len(week_info))

        if ongeldige_datums:
            st.warning(f"⚠️ {ongeldige_datums} rijen met een ongeldige datum worden niet geïmporteerd.")

        st.info(f"Bestand bevat gegevens voor: **{week_label}**")

        if st.button("🚀 Upload naar database"):
            sb = get_supabase()
            try:
                # Eenmalige registratie per exact bestand. De unieke index in Supabase
                # voorkomt ook dubbele imports wanneer twee uploads tegelijk starten.
                bestaand = (
                    sb.table("shrink_imports")
                    .select("id,status,uploaded_at")
                    .eq("store_id", STORE_ID)
                    .eq("file_hash", file_hash)
                    .limit(1)
                    .execute()
                ).data

                if bestaand:
                    status = bestaand[0].get("status", "onbekend")
                    if status == "completed":
                        st.error("⛔ Dit exacte bestand werd al succesvol geïmporteerd. Er zijn geen records toegevoegd.")
                    else:
                        st.error(
                            "⛔ Dit bestand staat al geregistreerd met status "
                            f"'{status}'. Om dubbele of gedeeltelijke imports te vermijden, "
                            "wordt het niet automatisch opnieuw verwerkt. Controleer eerst de database."
                        )
                else:
                    import_record = {
                        "store_id": STORE_ID,
                        "file_hash": file_hash,
                        "file_name": file.name,
                        "row_count": int(len(df)),
                        "weeks": week_info,
                        "status": "processing",
                    }
                    sb.table("shrink_imports").insert(import_record).execute()

                    data = df.to_dict(orient="records")
                    try:
                        with st.spinner("Uploaden..."):
                            for i in range(0, len(data), 500):
                                sb.table("shrink_data").insert(data[i:i + 500]).execute()

                        sb.table("shrink_imports").update({
                            "status": "completed"
                        }).eq("store_id", STORE_ID).eq("file_hash", file_hash).execute()

                        load_shrink_data.clear()
                        flash(f"✅ {len(data)} records geüpload voor {week_label}")
                        st.rerun()
                    except Exception:
                        sb.table("shrink_imports").update({
                            "status": "failed"
                        }).eq("store_id", STORE_ID).eq("file_hash", file_hash).execute()
                        raise

            except Exception as e:
                st.error(f"❌ De upload is niet volledig afgerond: {e}")
                st.warning(
                    "De import wordt uit voorzorg geblokkeerd voor automatische herhaling. "
                    "Controleer eerst of er al deelbatches in shrink_data staan."
                )

# =====================
# DATA INVOEREN
# =====================

elif menu == "➕ Data invoeren":

    st.title("➕ Weeks invoer")

    today = datetime.date.today()

    with st.form("weeks_invoer"):
        jaar = st.number_input("Jaar", value=today.year, step=1)
        maand = st.number_input("Maand", value=today.month, min_value=1, max_value=12, step=1)
        week = st.number_input("Week", value=today.isocalendar().week, min_value=1, max_value=53, step=1)
        afdeling = st.selectbox("Afdeling", AFDELINGEN)
        shrink = st.number_input("Shrink €")
        sales = st.number_input("Sales €")
        opslaan = st.form_submit_button("💾 Opslaan")

    if opslaan:
        try:
            get_supabase().table("weeks").insert({
                "store_id": STORE_ID,
                "jaar": int(jaar),
                "maand": int(maand),
                "week": int(week),
                "afdeling": afdeling,
                "shrink": float(shrink),
                "sales": float(sales),
            }).execute()
            load_weeks.clear()
            st.success(f"✅ Opgeslagen voor {afdeling}")
        except Exception as e:
            st.error(f"❌ Fout bij opslaan: {e}")

# =====================
# RAPPORT
# =====================

elif menu == "📑 Rapport":

    st.title("🔥 Top 20 terugkerende producten")
    st.write(
        "Producten die in de laatste 4 weken regelmatig terugkomen "
        "en samen minstens het ingestelde verlies hebben."
    )

    col1, col2 = st.columns(2)
    with col1:
        min_weken = st.number_input("Minimum aantal weken", min_value=1, max_value=4, value=3, step=1)
    with col2:
        min_verlies = st.number_input("Minimum totaal verlies (€)", min_value=0.0, value=20.0, step=5.0)

    df = load_shrink_data()
    if df.empty:
        st.warning("Geen productdata beschikbaar.")
        st.stop()

    df = df.dropna(subset=["datum"])

    # Laatste 4 winkelweken op kalender (ook correct rond de jaarwissel)
    laatste_start = df["week_start"].max()
    eerste_start = laatste_start - pd.Timedelta(weeks=3)
    df_4 = df[df["week_start"] >= eerste_start]

    if df_4.empty:
        st.warning("Geen data gevonden voor de laatste 4 weken.")
        st.stop()

    top = (
        df_4.groupby(["hope", "product"], dropna=False)
        .agg(weken=("week_start", "nunique"), totaal_verlies=("euro", "sum"))
        .reset_index()
    )
    top["gemiddeld_verlies"] = top["totaal_verlies"] / top["weken"]

    # Trend: laatste 2 weken vs 2 weken daarvoor
    if df_4["week_start"].nunique() >= 4:
        recent = df_4["week_start"] > laatste_start - pd.Timedelta(weeks=2)
        nieuw = top["hope"].map(df_4[recent].groupby("hope")["euro"].sum()).fillna(0)
        oud = top["hope"].map(df_4[~recent].groupby("hope")["euro"].sum()).fillna(0)
        top["trend"] = np.select([nieuw > oud * 1.10, nieuw < oud * 0.90], ["↑", "↓"], "→")
    else:
        top["trend"] = "→"

    top = top[(top["weken"] >= min_weken) & (top["totaal_verlies"] >= min_verlies)]
    top = with_afdeling(top).nlargest(20, "totaal_verlies")

    st.divider()
    st.subheader("🔥 Top 20 — laatste 4 weken")
    st.caption(
        f"{eerste_start:%d/%m/%Y} → {laatste_start + pd.Timedelta(days=6):%d/%m/%Y} · "
        f"minstens {min_weken}/4 weken aanwezig en minstens {format_euro(min_verlies)} totaal verlies"
    )

    if top.empty:
        st.info("Er zijn geen producten die aan deze voorwaarden voldoen.")
        st.stop()

    top.insert(0, "#", range(1, len(top) + 1))
    top = top.rename(columns={
        "hope": "HOPE",
        "product": "Product",
        "afdeling": "Afdeling",
        "weken": "Weken",
        "totaal_verlies": "Totaal verlies",
        "gemiddeld_verlies": "Gemiddeld verlies",
        "trend": "Trend",
    }).round({"Totaal verlies": 2, "Gemiddeld verlies": 2})

    st.dataframe(
        top[["#", "Product", "HOPE", "Afdeling", "Weken", "Totaal verlies", "Gemiddeld verlies", "Trend"]],
        use_container_width=True,
        hide_index=True,
    )

    rijen = top.drop_duplicates("HOPE").set_index("HOPE")
    gekozen_hope = st.selectbox(
        "🔎 Bekijk productdetail",
        [None] + rijen.index.tolist(),
        format_func=lambda h: "Kies een product..." if h is None else f"{rijen.at[h, 'Product']} ({h})",
    )

    if gekozen_hope is not None:
        rij = rijen.loc[gekozen_hope]
        st.divider()
        st.subheader(f"📦 {rij['Product']}")

        col1, col2, col3, col4 = st.columns(4)
        col1.metric("💸 Totaal verlies", format_euro(rij["Totaal verlies"]))
        col2.metric("📊 Gemiddeld / week", format_euro(rij["Gemiddeld verlies"]))
        col3.metric("📅 Weken", f"{int(rij['Weken'])}/4")
        col4.metric("📈 Trend", rij["Trend"])

        st.write(f"**HOPE:** {gekozen_hope}")
        st.write(f"**Afdeling:** {rij['Afdeling']}")
