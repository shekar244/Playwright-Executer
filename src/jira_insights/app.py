"""
Jira Hub — Streamlit reporting workspace for Amplify QEA Grid.

Pull Jira issues with JQL (or upload a Jira CSV/Excel export), then build
pivot reports and charts from the UI — no code per chart:

  📊 Dashboard       saved reports under one global filter bar
  🧮 Report Builder  pivot + chart configurator, saved to the dashboard
  🎨 Explorer        PyGWalker drag-and-drop canvas
  🗃️ Data            raw issues with Jira links and downloads

Started from the Jira Hub tab, or standalone from the tool root:
  streamlit run src/jira_insights/app.py
"""
from __future__ import annotations

import base64
import html
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]  # repository root
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import streamlit as st  # noqa: E402

from jira_insights.options import allowed_views, get_options, pick_view  # noqa: E402
from jira_insights.settings import workspace_dir  # noqa: E402
from jira_insights.store import Store  # noqa: E402
from jira_insights.ui import builder, dashboard, data_source, data_view, explorer, sprint_view  # noqa: E402
from jira_insights.ui.style import hero, inject_css  # noqa: E402
from amplify_server.branding import load_branding, logo_details  # noqa: E402
from amplify_server.sso import verify_insights_token  # noqa: E402

VIEWS = {"Dashboard": "📊", "Sprint Reports": "🏃", "Report Builder": "🧮", "Explorer": "🎨", "Data": "🗃️"}

_brand = load_branding()
_brand_name = _brand["project_name"]
_brand_logo_path, _brand_logo_mime = logo_details()
st.set_page_config(page_title=f"{_brand_name} — Jira Hub",
                   page_icon=str(_brand_logo_path) if _brand_logo_path else "📈", layout="wide",
                   initial_sidebar_state="expanded")

ss = st.session_state
ss.setdefault("ji_dark_mode", st.query_params.get("theme", "light") == "dark")
inject_css()

# ── Authentication ────────────────────────────────────────────────────────────
# Amplify QEA Grid owns sign-in. Insights trusts exactly two things:
#   1. a short-lived, signed ?sso= token minted by QEA — both the embedded tab and "New tab"
#      go through QEA's /api/insights/open, which redirects here carrying one; or
#   2. the sign-in form below (checked against QEA, or the shared user database).
# Nothing else in the URL is believed: a bare ?user_id= or ?embed=true gets the sign-in form,
# never somebody's workspace.
_sso_token = st.query_params.get("sso")
if _sso_token:
    _claims = verify_insights_token(_sso_token)
    del st.query_params["sso"]                      # keep the token out of history and bookmarks
    if _claims:
        ss["ji_auth_user_id"] = _claims["user_id"]
        ss["ji_auth_username"] = _claims["username"]
        ss["ji_embedded"] = _claims["embedded"]       # shown inside QEA's iframe: QEA owns the session
    else:
        ss["ji_sso_rejected"] = True

_logged_in = "ji_auth_user_id" in ss
_is_embedded = bool(ss.get("ji_embedded"))

# Hide the sidebar/header only while the sign-in form is up. Streamlit keeps injected CSS
# across reruns, so after signing in we must explicitly undo it — but only if we set it,
# otherwise embedded mode's own header handling would be overridden.
if not _logged_in or ss.get("ji_gate_shown"):
    st.markdown(f"""<style>
    section[data-testid="stSidebar"] {{ display:{'block' if _logged_in else 'none'} !important; }}
    [data-testid="stHeader"] {{ display:{'block' if _logged_in else 'none'} !important; }}
    .stForm div[data-testid="InputInstructions"] {{ display:none !important; }}
    </style>""", unsafe_allow_html=True)

if not _logged_in:
    ss["ji_gate_shown"] = True
    import urllib.request, urllib.error, json as _json, ssl as _ssl

    def _qea_api(endpoint, payload):
        _qea_url = os.environ.get("QEA_API_URL", "").rstrip("/")
        if not _qea_url:
            return None, "QEA_API_URL not configured"
        _ctx = _ssl._create_unverified_context()
        _req = urllib.request.Request(
            f"{_qea_url}{endpoint}",
            data=_json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(_req, timeout=10, context=_ctx) as _resp:
                return _json.loads(_resp.read()), None
        except urllib.error.HTTPError as _he:
            _body = _he.read().decode()
            try:
                return None, _json.loads(_body).get("error", _body)
            except Exception:
                return None, _body
        except Exception as _ex:
            return None, str(_ex)

    _sp1, _login_col, _sp2 = st.columns([1, 1, 1])
    with _login_col:
        if _brand_logo_path and _brand_logo_mime:
            try:
                _logo_data = base64.b64encode(_brand_logo_path.read_bytes()).decode("ascii")
                _login_logo = (
                    f'<img src="data:{_brand_logo_mime};base64,{_logo_data}" alt="" '
                    'style="display:block;width:100%;height:100%;object-fit:contain;padding:2px;">'
                )
            except OSError:
                _login_logo = "⚡"
                st.warning("The configured project logo could not be read; showing the default logo.")
        else:
            _login_logo = "⚡"
        st.markdown(f"""
        <div style="text-align:center;margin:12vh 0 24px;">
            <div style="width:48px;height:48px;border-radius:13px;margin:0 auto 14px;
                 background:linear-gradient(135deg,#0071e3,#0a7f99);color:#fff;
                 display:flex;align-items:center;justify-content:center;font-size:22px;
                 box-shadow:0 2px 8px rgba(0,113,227,.3);">{_login_logo}</div>
            <div style="font-size:24px;font-weight:800;letter-spacing:-0.03em;">{html.escape(_brand_name)}</div>
            <div style="color:#6e6e73;font-size:13px;margin-top:6px;">Jira Hub</div>
        </div>
        """, unsafe_allow_html=True)

        if ss.pop("ji_sso_rejected", False):
            st.info("That sign-in link has expired or was already used. Sign in below, "
                    f"or reopen Jira Hub from {_brand_name}. If this keeps happening, ask an admin to "
                    f"check that {_brand_name} and Jira Hub are set up with the same JWT_SECRET_KEY.")

        _login_tab, _register_tab = st.tabs(["Sign In", "Create Account"])

        with _login_tab:
            with st.form("login_form"):
                l_user = st.text_input("Username", key="l_user")
                l_pass = st.text_input("Password", type="password", key="l_pass")
                l_submit = st.form_submit_button("Sign In", use_container_width=True, type="primary")
            if l_submit and l_user and l_pass:
                _qea_url = os.environ.get("QEA_API_URL", "").rstrip("/")
                if _qea_url:
                    _data, _err = _qea_api("/api/auth/login", {"username": l_user, "password": l_pass})
                    if _data and _data.get("ok"):
                        ss["ji_auth_user_id"] = _data["user"]["id"]
                        ss["ji_auth_username"] = _data["user"]["username"]
                        st.rerun()
                    else:
                        st.error(_err or "Invalid credentials")
                else:
                    from amplify_server.models.user import User
                    user = User.verify_credentials(l_user, l_pass)
                    if user:
                        ss["ji_auth_user_id"] = user.id
                        ss["ji_auth_username"] = user.username
                        st.rerun()
                    else:
                        st.error("Invalid credentials")

        with _register_tab:
            with st.form("register_form"):
                r_user = st.text_input("Username (min 3 chars)", key="r_user")
                r_email = st.text_input("Email (optional)", key="r_email")
                r_pass = st.text_input("Password (min 6 chars)", type="password", key="r_pass")
                r_submit = st.form_submit_button("Create Account", use_container_width=True, type="primary")
            if r_submit and r_user and r_pass:
                _qea_url = os.environ.get("QEA_API_URL", "").rstrip("/")
                if _qea_url:
                    _payload = {"username": r_user, "password": r_pass}
                    if r_email:
                        _payload["email"] = r_email
                    _data, _err = _qea_api("/api/auth/register", _payload)
                    if _data and _data.get("ok"):
                        ss["ji_auth_user_id"] = _data["user"]["id"]
                        ss["ji_auth_username"] = _data["user"]["username"]
                        st.rerun()
                    else:
                        st.error(_err or "Registration failed")
                else:
                    from amplify_server.models.user import User
                    try:
                        user = User.create(r_user, r_pass, r_email or None)
                        ss["ji_auth_user_id"] = user.id
                        ss["ji_auth_username"] = user.username
                        from amplify_server.storage import initialize_user_workspace
                        initialize_user_workspace(user.id)
                        st.rerun()
                    except ValueError as _ve:
                        st.error(str(_ve))

    st.stop()
_user_id = ss["ji_auth_user_id"]

store = Store(workspace_dir(_user_id))
ss["ji_category_colors"] = store.get_setting("category_colors", {}) or {}   # 🎨 field defaults

# Show logged-in user + logout in sidebar (standalone mode only)
if not _is_embedded and "ji_auth_username" in ss:
    with st.sidebar:
        cols = st.columns([3, 1])
        cols[0].caption(f"👤 **{ss['ji_auth_username']}**")
        if cols[1].button("Logout", key="ji_logout", type="secondary"):
            del ss["ji_auth_user_id"]
            del ss["ji_auth_username"]
            st.rerun()

ds = data_source.render_sidebar(store)

_opts = get_options()          # admin-controlled: which options and views are enabled

if ds is None:
    hero("Jira Hub", ["Pull issues with JQL", "Build pivot reports", "No code per chart"])
    _sources = [text for key, text in (
        ("src_jql", "**New dataset from JQL** — pulls issues straight from Jira"),
        ("src_zephyr", "**New dataset from Zephyr** — test runs and executions"),
        ("src_sprint", "**New dataset from Sprint** — the issues in a board's sprint"),
        ("src_upload", "**Upload Jira export** — a CSV / Excel export from Jira's issue navigator"),
    ) if _opts[key]]
    _intro = "Create a dataset from the sidebar to get started:\n\n" + \
             "\n".join(f"{i}. {t}" for i, t in enumerate(_sources, 1))
    if _opts["view_builder"] and _opts["view_dashboard"]:
        _intro += "\n\nThen build reports in **🧮 Report Builder** and pin them to the **📊 Dashboard**."
    st.markdown(_intro)
    st.stop()

_views = allowed_views(VIEWS, _opts)
ss["view"] = pick_view(ss.pop("view_pending", None), ss.get("view", "Dashboard"), _views)

head, nav, theme_col = st.columns([1.2, 2, 0.5], vertical_alignment="center")
with head:
    meta = ds.meta
    source = meta.get("source")
    origin = {"jql": "⚡ JQL", "zephyr": "🧪 Zephyr", "sprint": "🏃 Sprint"}.get(source, "📄 Upload")
    unit = "test runs" if source == "zephyr" else "sprint items" if source == "sprint" else "issues"
    hero(meta.get("name", ds.slug), [f"🧾 {meta.get('rows', len(ds.df)):,} {unit}", origin,
                                     f"🕒 {meta.get('fetched_at', '')[:16].replace('T', ' ')} UTC"])
view = nav.segmented_control("View", _views, key="view", required=True,
                             format_func=lambda v: f"{VIEWS[v]} {v}", label_visibility="collapsed")
with theme_col:
    mode_label = "🌙 Dark" if ss.get("ji_dark_mode", False) else "☀️ Light"
    dark = st.toggle(mode_label, value=ss.get("ji_dark_mode", False), key="ji_theme_toggle",
                     help="Toggle dark / light theme")
    if dark != ss.get("ji_dark_mode", False):
        ss["ji_dark_mode"] = dark
        st.rerun()

if view == "Report Builder":
    builder.render(store, ds)
elif view == "Sprint Reports":
    sprint_view.render(store, ds)
elif view == "Explorer":
    explorer.render(store, ds)
elif view == "Data":
    data_view.render(ds)
else:
    dashboard.render(store, ds)
