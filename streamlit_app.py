# -*- coding: utf-8 -*-
# GA4 dashboard (Streamlit) — secrets-only (без .env и без JSON-файлов)
# Требует secrets:
#   GA4_PROPERTY_ID="..."
#   [gcp_service_account] ... (поля сервис-аккаунта)
# Опционально:
#   APP_PASSWORD="..." (если хочешь закрыть доступ паролем)
#   DASH_LOGO="assets/logo.svg"
#   SIDEBAR_LOGO="assets/internews.svg"

import os
import io
from pathlib import Path
from datetime import date, timedelta
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse

import numpy as np
import pandas as pd
import streamlit as st
from google.oauth2 import service_account
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import (
    RunReportRequest, Dimension, Metric, Filter, FilterExpression, FilterExpressionList
)

# ── Лого (можно переопределить через Secrets или ENV) ────────────────────────
DASH_LOGO = st.secrets.get("DASH_LOGO", os.getenv("DASH_LOGO", "assets/logo.svg"))
SIDEBAR_LOGO = st.secrets.get("SIDEBAR_LOGO", os.getenv("SIDEBAR_LOGO", "assets/internews.svg"))

# ── Опциональный пароль на вход ─────────────────────────────────────────────
def password_gate():
    app_pwd = st.secrets.get("APP_PASSWORD", "").strip()
    if not app_pwd:
        return  # если не задан — доступ открыт

    if st.session_state.get("authed"):
        return

    st.title("Вход")
    pwd = st.text_input("Пароль", type="password")
    if pwd and pwd == app_pwd:
        st.session_state["authed"] = True
        st.rerun()
    st.stop()

def fail_ui(msg: str):
    st.error(msg)
    st.stop()

# ── GA4 client из Streamlit Secrets (без файлов) ────────────────────────────
SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]

@st.cache_resource
def ga_client() -> BetaAnalyticsDataClient:
    sa = st.secrets.get("gcp_service_account")
    if not sa:
        fail_ui("Не найден секрет **gcp_service_account**. Добавь его в Streamlit Secrets.")
    sa_info = dict(sa)  # secrets -> обычный dict
    creds = service_account.Credentials.from_service_account_info(sa_info, scopes=SCOPES)
    return BetaAnalyticsDataClient(credentials=creds)

def default_property_id() -> str:
    pid = str(st.secrets.get("GA4_PROPERTY_ID", "")).strip()
    if not pid:
        fail_ui("Не задан секрет **GA4_PROPERTY_ID**.")
    return pid

# ── Нормализация URL/путей ───────────────────────────────────────────────────
INVISIBLE = ("\ufeff", "\u200b", "\u2060", "\u00a0")

def clean_line(s: str) -> str:
    if not isinstance(s, str):
        s = str(s)
    for ch in INVISIBLE:
        s = s.replace(ch, "")
    return s.strip()

def strip_utm_and_fragment(raw_url: str) -> str:
    p = urlparse(raw_url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
         if not k.lower().startswith("utm_")]
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(q, doseq=True), ""))

def url_to_path_host(u: str) -> tuple[str, str | None]:
    s = clean_line(u)
    if not s:
        return "", None
    if s.lower().startswith(("http://", "https://")):
        s2 = strip_utm_and_fragment(s)
        p = urlparse(s2)
        path = p.path or "/"
        host = p.hostname or None
        return path, host
    if not s.startswith("/"):
        s = "/" + s
    return s, None

def collect_paths_hosts(raw_list: list[str]) -> tuple[list[str], list[str], list[str]]:
    seen = set()
    unique_paths = []
    hosts = set()
    order_list = []

    for raw in raw_list:
        path, host = url_to_path_host(raw)
        if not path:
            continue
        order_list.append(path)
        if path not in seen:
            seen.add(path)
            unique_paths.append(path)
        if host:
            hosts.add(host)

    return unique_paths, sorted(hosts), order_list

# ── GA4 запросы ──────────────────────────────────────────────────────────────
METRICS_URLS = ["screenPageViews", "activeUsers", "userEngagementDuration"]

def make_path_filter(paths_batch: list[str]) -> FilterExpression:
    exprs = [
        FilterExpression(
            filter=Filter(
                field_name="pagePath",
                string_filter=Filter.StringFilter(
                    value=pth,
                    match_type=Filter.StringFilter.MatchType.BEGINS_WITH,
                    case_sensitive=False,
                )
            )
        )
        for pth in paths_batch
    ]
    return FilterExpression(or_group=FilterExpressionList(expressions=exprs))

def fetch_ga4_by_urls(property_id: str, paths_in: list[str], hosts_in: list[str],
                      start_date: str, end_date: str, order_keys: list[str],
                      mode: str = "path") -> pd.DataFrame:
    if not property_id:
        property_id = default_property_id()

    if not paths_in:
        cols = (["pagePath", "pageTitle"] if mode == "path" else ["pageLocation", "pageTitle"]) \
               + (["hostName"] if (mode == "path" and hosts_in) else []) + METRICS_URLS
        return pd.DataFrame(columns=cols)

    client = ga_client()
    rows, BATCH = [], 25

    for i in range(0, len(paths_in), BATCH):
        batch = paths_in[i:i+BATCH]

        if mode == "path":
            base = make_path_filter(batch)
            dim_filter = base
            if hosts_in:
                host_expr = FilterExpression(
                    filter=Filter(
                        field_name="hostName",
                        in_list_filter=Filter.InListFilter(values=hosts_in[:50])
                    )
                )
                dim_filter = FilterExpression(
                    and_group=FilterExpressionList(expressions=[base, host_expr])
                )

            dims = [Dimension(name="pagePath"), Dimension(name="pageTitle")]
            if hosts_in:
                dims.append(Dimension(name="hostName"))

            req = RunReportRequest(
                property=f"properties/{property_id}",
                dimensions=dims,
                metrics=[Metric(name=m) for m in METRICS_URLS],
                date_ranges=[{"start_date": start_date, "end_date": end_date}],
                dimension_filter=dim_filter,
                limit=100000,
            )
        else:  # mode == "url"
            dims = [Dimension(name="pageLocation"), Dimension(name="pageTitle")]
            req = RunReportRequest(
                property=f"properties/{property_id}",
                dimensions=dims,
                metrics=[Metric(name=m) for m in METRICS_URLS],
                date_ranges=[{"start_date": start_date, "end_date": end_date}],
                dimension_filter=FilterExpression(
                    filter=Filter(
                        field_name="pageLocation",
                        in_list_filter=Filter.InListFilter(values=batch)
                    )
                ),
                limit=100000,
            )

        resp = client.run_report(req)
        for r in resp.rows:
            rec = {}
            idx = 0
            key_name = "pagePath" if mode == "path" else "pageLocation"
            rec[key_name] = r.dimension_values[idx].value
            idx += 1
            rec["pageTitle"] = r.dimension_values[idx].value
            idx += 1
            if mode == "path" and hosts_in:
                rec["hostName"] = r.dimension_values[idx].value

            for j, m in enumerate(METRICS_URLS):
                rec[m] = r.metric_values[j].value

            rows.append(rec)

    df = pd.DataFrame(rows)

    for m in METRICS_URLS:
        df[m] = pd.to_numeric(df[m], errors="coerce").fillna(0)

    key_col = "pagePath" if mode == "path" else "pageLocation"
    agg = {m: "sum" for m in METRICS_URLS}
    agg["pageTitle"] = "first"
    if "hostName" in df.columns:
        agg["hostName"] = "first"

    if not df.empty:
        df = df.groupby([key_col], as_index=False).agg(agg)

    present = set(df[key_col].tolist()) if not df.empty else set()
    missing_unique = [p for p in paths_in if p not in present]
    if missing_unique:
        base_zero = {
            key_col: None,
            "pageTitle": "",
            "screenPageViews": 0,
            "activeUsers": 0,
            "userEngagementDuration": 0,
        }
        zeros = pd.DataFrame([dict(base_zero, **{key_col: p}) for p in missing_unique])
        if "hostName" in df.columns:
            zeros["hostName"] = hosts_in[0] if hosts_in else ""
        df = pd.concat([df, zeros], ignore_index=True)

    df = df.set_index(key_col).reindex(order_keys).reset_index().rename(columns={"index": key_col})

    if "pageTitle" not in df.columns:
        df["pageTitle"] = ""
    df["pageTitle"] = df["pageTitle"].fillna("")

    for m in METRICS_URLS:
        df[m] = pd.to_numeric(df[m], errors="coerce").fillna(0)

    den = pd.to_numeric(df["activeUsers"], errors="coerce").replace(0, np.nan).astype(float)
    df["viewsPerActiveUser"] = (
        pd.to_numeric(df["screenPageViews"], errors="coerce").astype(float).div(den)
    ).fillna(0).round(2)
    df["avgEngagementTimePerActiveUser_sec"] = (
        pd.to_numeric(df["userEngagementDuration"], errors="coerce").astype(float).div(den)
    ).fillna(0).round(1)

    return df

def fetch_ga4_site_totals(property_id: str, start_date: str, end_date: str) -> pd.DataFrame:
    if not property_id:
        property_id = default_property_id()

    client = ga_client()
    req = RunReportRequest(
        property=f"properties/{property_id}",
        metrics=[Metric(name="sessions"), Metric(name="totalUsers"), Metric(name="screenPageViews")],
        date_ranges=[{"start_date": start_date, "end_date": end_date}],
        limit=1,
    )
    resp = client.run_report(req)
    row = resp.rows[0].metric_values if resp.rows else []
    return pd.DataFrame([{
        "sessions": int(row[0].value) if row else 0,
        "totalUsers": int(row[1].value) if row else 0,
        "screenPageViews": int(row[2].value) if row else 0,
    }])

# ── Вспом: отрисовка SVG/PNG ────────────────────────────────────────────────
def render_logo(path: str, width: int | None = None):
    if not Path(path).exists():
        return
    ext = Path(path).suffix.lower()
    if ext == ".svg":
        try:
            from urllib.parse import quote
            svg_txt = Path(path).read_text(encoding="utf-8")
            data_uri = f"data:image/svg+xml;utf8,{quote(svg_txt)}"
            w_attr = f' style="width:{width}px;"' if width else ""
            st.markdown(f'<img src="{data_uri}"{w_attr}>', unsafe_allow_html=True)
        except Exception:
            st.write("")
    else:
        st.image(path, use_column_width=width is None, width=width)

# ── UI ───────────────────────────────────────────────────────────────────────
st.set_page_config(page_title="GA4 Dashboard", layout="wide")

password_gate()

left, right = st.columns([1, 0.18])
with left:
    st.title("GA4 Dashboard")
with right:
    render_logo(DASH_LOGO)

with st.sidebar:
    st.header("Параметры")

    today = date.today()
    date_from = st.date_input("Дата с", value=today - timedelta(days=30))
    date_to = st.date_input("Дата по", value=today)

    # Property ID можно оставить редактируемым (но дефолт из secrets)
    property_id = st.text_input("GA4 Property ID", value=default_property_id())

    st.divider()
    st.caption("Разработка: **Алексей Терехов** (terekhov.digital@gmail.com)")
    render_logo(SIDEBAR_LOGO, width=140)

# Блок 1. GA4 по ссылкам
st.subheader("GA4: по списку ссылок")

mode = st.radio(
    "Как искать:",
    options=["По pagePath (начинается с)", "По полному URL (точное совпадение)"],
    index=0,
    horizontal=True,
)
mode_key = "path" if "pagePath" in mode else "url"

c1, c2 = st.columns(2)
with c1:
    urls_text = st.text_area(
        "Вставьте ссылки (по одной в строке)",
        height=200,
        placeholder="https://example.com/path...\n/just/path (можно и просто путь)",
    )
with c2:
    uploaded = st.file_uploader("Или .txt/.csv (1 URL в строке)", type=["txt", "csv"])

def _lines_norm(seq):
    return [clean_line(x) for x in seq if clean_line(x)]

urls_raw = []
if urls_text:
    urls_raw.extend(_lines_norm(urls_text.splitlines()))
if uploaded is not None:
    if uploaded.name.lower().endswith(".txt"):
        urls_raw.extend(_lines_norm([b.decode("utf-8", errors="ignore") for b in uploaded.readlines()]))
    else:
        dfu = pd.read_csv(uploaded, header=None)
        urls_raw.extend(_lines_norm(dfu.iloc[:, 0].tolist()))

if mode_key == "path":
    page_paths, hostnames, order_keys = collect_paths_hosts(urls_raw)
    st.caption(
        f"Найдено строк: {len(urls_raw)} | уникальных путей: {len(page_paths)} | "
        f"хосты: {', '.join(hostnames) if hostnames else '—'}"
    )
else:
    urls_clean = []
    seen = set()
    for u in urls_raw:
        if not u.lower().startswith(("http://", "https://")):
            continue
        u2 = strip_utm_and_fragment(u)
        if u2 not in seen:
            seen.add(u2)
            urls_clean.append(u2)
    page_paths, hostnames, order_keys = urls_clean, [], urls_clean
    st.caption(f"Найдено URL: {len(urls_clean)}")

if st.button("Собрать по ссылкам (GA4)"):
    target_list = page_paths
    if not target_list:
        fail_ui("Добавьте хотя бы один URL/путь.")

    with st.spinner("Запрашиваем GA4 по ссылкам..."):
        df_urls = fetch_ga4_by_urls(
            property_id=property_id,
            paths_in=target_list,
            hosts_in=hostnames,
            start_date=str(date_from),
            end_date=str(date_to),
            order_keys=order_keys,
            mode=mode_key
        )

    st.success("Готово.")
    st.subheader("Результат по ссылкам")

    key_col = "pagePath" if mode_key == "path" else "pageLocation"
    cols_show = [
        key_col, "pageTitle",
        "screenPageViews", "activeUsers",
        "viewsPerActiveUser",
        "avgEngagementTimePerActiveUser_sec",
    ]
    show = df_urls.reindex(columns=[c for c in cols_show if c in df_urls.columns]).rename(columns={
        key_col: "URL/путь",
        "screenPageViews": "Просмотры",
        "activeUsers": "Активные пользователи",
        "viewsPerActiveUser": "Просмотры на активного пользователя",
        "avgEngagementTimePerActiveUser_sec": "Среднее время взаимодействия на активного (сек)",
    })

    show_indexed = show.set_index(pd.RangeIndex(1, len(show) + 1))
    st.dataframe(show_indexed, use_container_width=True)

    tot_views = int(pd.to_numeric(df_urls["screenPageViews"], errors="coerce").sum())
    tot_users = int(pd.to_numeric(df_urls["activeUsers"], errors="coerce").sum())
    ratio = (pd.to_numeric(df_urls["screenPageViews"], errors="coerce").sum()
             / max(pd.to_numeric(df_urls["activeUsers"], errors="coerce").sum(), 1))
    avg_eng = (pd.to_numeric(df_urls["userEngagementDuration"], errors="coerce").sum()
               / max(pd.to_numeric(df_urls["activeUsers"], errors="coerce").sum(), 1))

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Просмотры", f"{tot_views:,}".replace(",", " "))
    k2.metric("Активные пользователи", f"{tot_users:,}".replace(",", " "))
    k3.metric("Просмотры/активного", f"{ratio:.2f}")
    k4.metric("Среднее взаимодействие/активного (сек)", f"{avg_eng:.1f}")

    buf = io.StringIO()
    show.to_csv(buf, index=False)
    st.download_button(
        "Скачать CSV (по ссылкам)",
        data=buf.getvalue(),
        file_name="ga4_by_urls.csv",
        mime="text/csv"
    )

st.markdown("---")

# Блок 2. GA4: сайт за период
st.subheader("GA4: сайт за период")
with st.expander("Итоги: сессии, уникальные пользователи, просмотры", expanded=True):
    ca, cb, cc = st.columns(3)
    with ca:
        cb_sessions = st.checkbox("Сессии", True)
    with cb:
        cb_users = st.checkbox("Уникальные пользователи", True)
    with cc:
        cb_views = st.checkbox("Просмотры страниц", True)

    if st.button("Собрать итоги (GA4)"):
        site_df = fetch_ga4_site_totals(property_id, str(date_from), str(date_to))
        pretty = site_df.rename(columns={
            "sessions": "Сессии",
            "totalUsers": "Уникальные пользователи",
            "screenPageViews": "Просмотры страниц",
        })

        pretty_indexed = pretty.set_index(pd.RangeIndex(1, len(pretty) + 1))
        st.dataframe(pretty_indexed, use_container_width=True)

        cols = []
        if cb_sessions:
            cols.append("sessions")
        if cb_users:
            cols.append("totalUsers")
        if cb_views:
            cols.append("screenPageViews")
        if not cols:
            cols = ["sessions", "totalUsers", "screenPageViews"]

        buf2 = io.StringIO()
        site_df[cols].to_csv(buf2, index=False)
        st.download_button(
            "Скачать CSV (итоги по сайту)",
            data=buf2.getvalue(),
            file_name="ga4_site_totals.csv",
            mime="text/csv"
        )
