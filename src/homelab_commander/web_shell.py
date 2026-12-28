"""One Thelyn page layout and navigation for desktop and mobile."""
from contextvars import ContextVar
from html import escape

from . import web_pwa, web_brand

current_shell = ContextVar("commander_web_shell", default=None)

_PATHS = {
    "home": "M3 11l9-8 9 8v9a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z",
    "api": "M8 6l-6 6 6 6m8-12l6 6-6 6m-2-15l-4 18",
    "webhooks": "M12 6a2 2 0 1 0 0-4 2 2 0 0 0 0 4zm-7 12a2 2 0 1 0 0 4 2 2 0 0 0 0-4zm14 0a2 2 0 1 0 0 4 2 2 0 0 0 0-4m-7-12v5m0 0l-6 7m6-7l6 7",
    "mcp": "M12 2l9 5-9 5-9-5zm9 10l-9 5-9-5m18 5l-9 5-9-5",
    "infra": "M3 4h18v6H3zm0 10h18v6H3zm4-7h1m-1 10h1",
    "settings": "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6m0-7v3m0 14v3M2 12h3m14 0h3m-17-7 2 2m10 10 2 2m0-14-2 2M7 17l-2 2",
    "chip": "M7 7h10v10H7zM10 10h4v4h-4zM9 3v4m6-4v4M9 17v4m6-4v4M3 9h4m-4 6h4m10-6h4m-4 6h4",
    "network": "M9 3h6v6H9zM3 15h6v6H3zm12 0h6v6h-6zM12 9v3m-6 3v-3h12v3",
    "stethoscope": "M4 3v6a4 4 0 0 0 8 0V3m-10 0h4m4 0h4M8 13v3a5 5 0 0 0 10 0v-3m0 0a2 2 0 1 0 0-4 2 2 0 0 0 0 4",
    "refresh": "M20 7a8 8 0 0 0-14-3L3 7m0-5v5h5m-4 10a8 8 0 0 0 14 3l3-3m0 5v-5h-5",
    "timeline": "M5 3v18m0-15h4m2-2h10m-16 8h4m2-2h8m-14 8h4m2-2h10",
    "restore": "M3 10a9 9 0 1 1 2 9M3 4v6h6m3-4v6l4 2",

    "menu": "M4 6h16M4 12h16M4 18h16",
    "close": "M5 5l14 14m0-14L5 19",
}


def icon(name):
    path = _PATHS[name]
    return (f'<svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" focusable="false" '
            f'fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" '
            f'stroke-linejoin="round"><path d="{path}"></path></svg>')


BRAND_ICON = web_brand.FAVICON
BRAND_ICON_DARK = web_brand.FAVICON_DARK


def page(title, content, *, language, translate, navigation=(), active="/", signed=False, signin=False, setup=False, username=None, local_signin=False, local_available=False, session_login=None, version_status=None, logout_path=None, logout_csrf=None):
    tr = translate
    title = escape(title)
    brand = ('<a class="brand" href="/">' + web_brand.inline_mark() + '<span><strong>thelyn</strong>'
             f'<small>{escape(tr("Infrastructure Operations", "Infrastruktur im Griff"))}</small></span></a>')
    theme_control = (f'<label class="theme-control" for="thelyn-theme">{tr("Appearance", "Darstellung")}'
                     f'<select id="thelyn-theme"><option value="dark" selected>{tr("Dark", "Dunkel")}</option>'
                     f'<option value="light">{tr("Light", "Hell")}</option></select></label>')

    def link(label, route, glyph=None):
        state = ' aria-current="page"' if route.split("#")[0] == active and "#" not in route else ""
        return f'<a href="{escape(route)}"{state}>{icon(glyph) if glyph else ""}<span>{escape(label)}</span></a>'

    nav = []
    for name, route, glyph, children in navigation:
        if children:
            opened = " open" if active == route or any(url.split("#")[0] == active for _, url in children) else ""
            nav.append(f'<details{opened}><summary>{icon(glyph)}<span>{escape(name)}</span>'
                       '<span class="chevron" aria-hidden="true">⌄</span></summary>'
                       f'<div class="nav-children">{"".join(link(label, url) for label, url in children)}</div></details>')
        else:
            nav.append(link(name, route, glyph))

    status = ""
    if signed:
        language_links = "".join(
            f'<a lang="{key}" href="/language?lang={key}"' +
            (' aria-current="true"' if key == language else '') + f'>{label}</a>'
            for key, label in (("de", "Deutsch"), ("en", "English")))
        logout = ""
        if logout_path and logout_csrf:
            logout = (f'<form method="post" action="{escape(logout_path)}">'
                      f'<input type="hidden" name="csrf" value="{escape(logout_csrf)}">'
                      f'<button type="submit" class="account-logout">{tr("Sign out", "Abmelden")}</button></form>')
        account_name = escape(username) if username else tr("Signed in", "Angemeldet")
        status = (f'<details class="account-menu" id="account-menu"><summary class="operator-state"><span aria-hidden="true"></span>{account_name}<span class="account-chevron" aria-hidden="true">⌄</span></summary>'
                  f'<div class="account-popover"><a href="/operator/account">{tr("Settings", "Einstellungen")}</a>'
                  + theme_control +
                  f'<div class="account-language"><span>{tr("Language", "Sprache")}</span><div class="setting-segments">{language_links}</div></div>' + logout + '</div></details>')

    elif signin and not setup:
        if local_signin:
            status = f'<a class="operator-state" href="/login">{tr("Sign in", "Anmelden")}</a>'
        else:
            status = f'<a class="operator-state" href="/oidc/login">{tr("Sign in with Pocket ID", "Mit Pocket ID anmelden")}</a>'
            if local_available:
                status += f'<a href="/login">{tr("Local sign-in", "Lokale Anmeldung")}</a>'
    controls = "" if setup else (
        f'<button class="mobile-nav-control" id="mobile-nav-toggle" type="button" aria-controls="primary-navigation" '
        f'aria-expanded="false" aria-label="{tr("Open menu", "Menü öffnen")}">{icon("menu")}</button>'
        f'<nav id="primary-navigation" aria-label="{tr("Navigation", "Navigation")}">'
        f'<button class="mobile-nav-control" id="mobile-nav-close" type="button" '
        f'aria-label="{tr("Close menu", "Menü schließen")}">{icon("close")}</button>'
        f'{"".join(nav)}{"" if signed else status}{"" if signed else theme_control}</nav>')
    # Only signed cookie-based browser sessions receive the passive watch.
    watch = bool(signed and not setup and session_login)
    session_script = '<script defer src="/session-watch.js"></script>' if watch else ""
    session_attr = f' data-session-login="{escape(session_login)}"' if watch else ""
    account_script = '<script defer src="/account-menu.js"></script>' if signed and not setup else ""
    version_rows = version_status() if callable(version_status) and signed and not setup else ()
    versions = ('<div class="header-versions">' + "".join(
        f'<a href="{escape(route)}" title="{escape(detail)}" aria-label="{escape(label + " " + version + ": " + detail)}">'
        f'<span>{escape(label)} {escape(version)}</span><i class="version-dot {escape(state)}" aria-hidden="true"></i></a>'
        for label, version, state, route, detail in version_rows) + '</div>') if version_rows else ""

    return (f'<!doctype html><html lang="{language}" data-theme="dark"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} · Thelyn</title>'
            '<link rel="icon" type="image/svg+xml" href="/favicon.svg"><link rel="icon" type="image/svg+xml" media="(prefers-color-scheme: dark)" href="/favicon-dark.svg"><script src="/theme.js"></script><link rel="stylesheet" href="/style.css"><script defer src="/navigation.js"></script>' + session_script + account_script + ('<script defer src="/operation-progress.js"></script>' if signed and (active == "/inventory" or active.startswith(("/operator/triage", "/operator/tune", "/operator/host-agents", "/operator/releases"))) else '') + web_pwa.HEAD + f'</head><body{session_attr}>'
            f'<a class="skip" href="#main">{tr("Skip to content", "Zum Inhalt")}</a>'
            f'<div class="layout"><aside class="sidebar">{brand}{controls}{theme_control if setup else ''}</aside><div id="nav-scrim" hidden></div>'
            f'<main id="main"><header class="page-header"><h1>{title}</h1><div class="header-actions">{status}{versions}'
            f'<button id="pwa-install" type="button" hidden>{tr("Install app", "App installieren")}</button>'
            f'</div></header>{content}</main></div></body></html>')


STYLE_OVERHAUL = """
:root { color-scheme: light; --bg:#f4f6f7; --paper:#fff; --ink:#142033; --muted:#495a69;
  --line:#dce4e8; --accent:#146b61; --accent-soft:#dcf7f1; --button-bg:#9be8da; --button-ink:#123b35; --button-line:#64bcaf; --shadow:0 6px 24px #17253608;
  background:var(--bg); color:var(--ink); }
a { color:var(--accent); }
a:focus-visible, button:focus-visible, input:focus-visible, summary:focus-visible,
textarea:focus-visible, select:focus-visible { outline:2px solid #007b69; outline-offset:3px; }
.skip { background:var(--paper); color:var(--ink); }
.layout { grid-template-columns: 14rem minmax(0,1fr); min-height:100dvh; }
.sidebar { background:var(--paper); border:0; border-right:1px solid var(--line); padding:1.55rem 1rem; position:sticky; top:0;
  align-self:start; height:100dvh; overflow-y:auto; }
 .brand { display:inline-flex; align-items:center; gap:.50rem; padding:.15rem .35rem; text-decoration:none; color:var(--ink); min-width:0; }
.brand > span { min-width:0; }
.brand strong { font-size:1.3rem; letter-spacing:-.04em; font-weight:740; color:var(--brand-ink,#173140); }
.brand small { color:var(--muted); margin:0; font-size:.72rem; line-height:1.25; overflow-wrap:normal; }
.brand-mark { display:block; flex:none; width:3.1rem; height:auto; }
.brand-ink { fill:var(--brand-ink,#173140); }
.brand-accent { fill:var(--brand-accent,#1ad8c4); }
.theme-control { display:flex; align-items:center; gap:.5rem; color:var(--muted); font-size:.8rem; margin:.9rem .35rem; }
.theme-control select { min-width:0; font-size:.85rem; }
#primary-navigation { display:grid; gap:.2rem; margin-top:1.9rem; }
#primary-navigation a, #primary-navigation summary { color:var(--ink); display:flex; align-items:center; gap:.68rem; padding:.55rem .65rem;
  font-size:.925rem; font-weight:600; min-height:2.5rem; border-radius:.55rem; text-decoration:none; }
#primary-navigation a:hover,#primary-navigation summary:hover { background:#f0f3f5; }
#primary-navigation a[aria-current="page"] { color:var(--accent); background:var(--accent-soft); }
#primary-navigation summary { cursor:pointer; list-style:none; }
#primary-navigation summary::-webkit-details-marker { display:none; }
.chevron { margin-left:auto; }.nav-children { margin-left:1.35rem; padding-left:.2rem; }
#primary-navigation .nav-children a { color:var(--muted); font-weight:450; }
#primary-navigation .nav-children a[aria-current="page"] { color:var(--accent); font-weight:640; }
#primary-navigation .nav-children a[href="/operator/system/uninstall"], a.danger-link { color:#b42318; font-weight:650; }
#primary-navigation .nav-children a[href="/operator/system/uninstall"][aria-current="page"] { color:#b42318; background:#fff1f0; }
.danger-zone { border:2px solid #b42318; border-radius:.6rem; padding:1rem; }
.danger-zone h2 { color:#b42318; }
.login-error { color:#b42318; font-weight:650; }
button.danger-button:not(.mobile-nav-control) { background:#b42318; border-color:#b42318; color:white; }
dialog.uninstall-confirm { position:relative; margin:1rem auto; max-width:min(38rem,95%); color:var(--ink); background:var(--panel,#fff); }

main { width:min(100%,85rem); padding:2.35rem clamp(1.25rem,4vw,3rem); justify-self:center; min-width:0; }
h1 { font-size:clamp(1.85rem,4vw,2.7rem); letter-spacing:-.047em; margin:0; }
.page-header { display:flex; align-items:center; justify-content:space-between; gap:1rem; margin-bottom:1.6rem; }
.operator-state { display:inline-flex; align-items:center; gap:.45rem; color:var(--muted); font-size:.85rem; text-decoration:none; }
.operator-state > span { width:8px; height:8px; border-radius:999px; background:#24804e; }
#primary-navigation .operator-state { color:var(--muted); margin-top:1.2rem; }
section,.card { background:var(--paper); border:1px solid var(--line); border-radius:.8rem; box-shadow:var(--shadow); padding:1.15rem; margin-bottom:1rem; }
section > p,.muted,.sidebar-note { color:var(--muted); }
.notice { color:var(--ink); background:var(--accent-soft); border:1px solid #c5e0d9; margin:1rem 0; }
.dashboard { display:grid; grid-template-columns:repeat(auto-fit,minmax(10.5rem,1fr)); gap:1rem; margin-bottom:1.2rem; }
.dashboard a { display:block; min-height:6.25rem; padding:1rem; color:var(--ink); text-decoration:none;
  background:var(--paper); border:1px solid var(--line); border-radius:.8rem; box-shadow:var(--shadow); }
.dashboard strong { display:block; margin-bottom:.22rem; }.dashboard span { color:var(--muted); font-size:.88rem; }
button:not(.mobile-nav-control) { background:var(--button-bg); border:1px solid var(--button-line); color:var(--button-ink); border-radius:.5rem; padding:.48rem .7rem; }
button:disabled { background:#e9eef0; color:var(--muted); border-color:var(--line); }
input,select,textarea { font:inherit; border:1px solid #aebcc4; color:var(--ink); background:#fff; border-radius:.4rem; padding:.35rem .5rem; }
.audit-entries li { border-color:var(--line); }.audit-entries time { color:var(--muted); }
.badge { color:var(--muted); background:#e8edef; }
#nav-scrim { display:none; }
.mobile-nav-control { color:var(--ink); background:transparent; border:0; padding:.55rem; border-radius:.45rem; }
.mobile-nav-control svg { display:block; }
.agent-grid { width:100%; border-collapse:collapse; text-align:left; font-size:.9rem; }
.agent-grid tr + tr, .agent-grid tbody tr:first-child { border-top:1px solid var(--line); }
.agent-grid th,.agent-grid td { padding:.62rem .7rem; vertical-align:middle; }
.agent-grid thead th { background:#edf2f4; color:var(--muted); white-space:nowrap; }
.agent-grid tbody th { overflow-wrap:anywhere; }
.agent-grid .connected { color:var(--accent); background:var(--accent-soft); padding:.18rem .45rem; border-radius:999px; }
.agent-grid .offline { color:var(--muted); background:#edf0f2; padding:.18rem .45rem; border-radius:999px; }
.agent-grid .agent-action { min-width:8rem; margin:0; }
.agent-grid p,.agent-grid form { margin:0; }
@media (max-width: 700px) {
  .layout { display:block; }
  .sidebar { height:auto; position:static; overflow:visible; border-right:0; border-bottom:1px solid var(--line);
    padding:.45rem .8rem; display:flex; align-items:center; gap:.4rem; flex-wrap:wrap; }
  .sidebar .brand { order:1; }
  #mobile-nav-toggle { display:inline-block; order:0; }
  /* Closed before JavaScript/first paint; animation belongs only to a deliberate toggle. */
  .sidebar #primary-navigation { display:grid; position:fixed; z-index:12; left:0; top:0; bottom:0; width:min(80vw,17rem);
    padding:.85rem; margin:0; box-shadow:12px 0 28px #14203324; background:var(--paper); color:var(--ink); border:0; overflow:auto;
    transform: translateX(-105%); visibility:hidden; pointer-events:none; transition:none; align-content:start; }
  .sidebar #primary-navigation[data-user-toggle] { transition:transform 220ms ease,visibility 220ms; }
  .sidebar #primary-navigation[data-open] { transform:translateX(0); visibility:visible; pointer-events:auto; }
  #mobile-nav-close { display:inline-block; justify-self:end; margin:0; }
  #nav-scrim:not([hidden]) { display:block; position:fixed; inset:0; background:#14203366; z-index:11; }
  main { padding:1.25rem .95rem; }
  .page-header { margin-bottom:1rem; }
  .agent-grid thead { display:none; }
  .agent-grid,.agent-grid tbody { display:block; }
  .agent-grid tr { display:grid; grid-template-columns:1fr 1fr; gap:.45rem .75rem; padding:.85rem .1rem; }
  .agent-grid tbody th { grid-column:1/-1; }
  .agent-grid th,.agent-grid td { display:block; padding:0; }
  .agent-grid td[data-label]::before { content:attr(data-label); font-size:.76rem; color:var(--muted); display:block; }
  .agent-grid .agent-action { grid-column:1/-1; }
}
@media (prefers-reduced-motion: reduce) { .sidebar #primary-navigation[data-user-toggle] { transition:none; } }
"""

# Theme changes are local browser preferences, not extra account state.
# Apply before stylesheet paint; origin-scoped storage survives reload and
# login transitions. Invalid or unavailable storage falls back to dark.
THEME_JS = """
(() => {
  const key = 'thelyn-theme';
  const root = document.documentElement;
  const valid = value => value === 'dark' || value === 'light';
  let theme = 'dark';
  try {
    const saved = localStorage.getItem(key) || localStorage.getItem('thelyn.theme');
    if (valid(saved)) theme = saved;
  } catch (_) {}
  const apply = value => {
    root.dataset.theme = value;
    const select = document.getElementById('thelyn-theme');
    if (select) select.value = value;
    const color = document.querySelector('meta[name="theme-color"]');
    if (color) color.content = value === 'dark' ? '#11181f' : '#f7fafb';
  };
  apply(theme);
  document.addEventListener('DOMContentLoaded', () => {
    apply(theme);
    const select = document.getElementById('thelyn-theme');
    if (!select) return;
    select.addEventListener('change', () => {
      if (!valid(select.value)) return;
      theme = select.value;
      apply(theme);
      try { localStorage.setItem(key, theme); } catch (_) {}
    });
  });
})();
"""

STYLE_OVERHAUL += """
:root { --brand-ink:#173140; --brand-accent:#1ad8c4; }
:root[data-theme="dark"] {
  color-scheme:dark; --bg:#11181f; --paper:#18232c; --ink:#eaf6fa; --muted:#a9bac5;
  --line:#334650; --accent:#33d1cf; --accent-soft:#173b40; --shadow:none;
  --brand-ink:#eaf6fa; --brand-accent:#3ad0cb; --panel:var(--paper);
  background:var(--bg); color:var(--ink);
}
:root[data-theme="dark"] #primary-navigation a:hover,
:root[data-theme="dark"] #primary-navigation summary:hover { background:#253641; }
:root[data-theme="dark"] #primary-navigation a[aria-current="page"] { background:var(--accent-soft); }
:root[data-theme="dark"] .notice { border-color:#315f63; }
:root[data-theme="dark"] button:not(.mobile-nav-control) { background:#71d9ca; border-color:#75e3d3; color:#12332f; }
:root[data-theme="dark"] button:disabled { background:#283943; color:var(--muted); border-color:var(--line); }
:root[data-theme="dark"] input, :root[data-theme="dark"] select, :root[data-theme="dark"] textarea { color:var(--ink); background:#111b23; border-color:#50636d; }
:root[data-theme="dark"] .badge, :root[data-theme="dark"] .agent-grid .offline { background:#283943; }
:root[data-theme="dark"] .agent-grid thead th { background:#22323b; }
:root[data-theme="dark"] .danger-zone { border-color:#e68780; }
:root[data-theme="dark"] .login-error { color:#ffb4ad; }
:root[data-theme="dark"] .danger-zone h2,
:root[data-theme="dark"] #primary-navigation .nav-children a[href="/operator/system/uninstall"],
:root[data-theme="dark"] a.danger-link { color:#ffb4ad; }
:root[data-theme="dark"] #primary-navigation .nav-children a[href="/operator/system/uninstall"][aria-current="page"] { background:#4a2628; }
:root[data-theme="dark"] button.danger-button:not(.mobile-nav-control) { background:#9e332d; border-color:#ca6359; color:white; }
@media (max-width:700px) {
  .sidebar .theme-control { order:3; margin:.2rem .35rem; }
}
"""

STYLE_OVERHAUL += """
/* Mint glass cards use opaque theme-colored fallbacks for readable controls. */
.policy-category,.settings-card,.agent-profile { background:var(--paper); border:1px solid var(--line); border-radius:.72rem;
  margin:.48rem 0; box-shadow:var(--shadow); }
.policy-category,.agent-profile { overflow:hidden; }
.policy-category > summary,.agent-profile > summary { cursor:pointer; display:flex; align-items:center; gap:.4rem;
  padding:.55rem .68rem; min-height:2.55rem; font-weight:650; list-style:none;
  background:var(--accent-soft); color:var(--ink); }
.policy-category > summary::-webkit-details-marker,.agent-profile > summary::-webkit-details-marker { display:none; }
.agent-profile > summary::after { content:"⌄"; margin-left:auto; }
.agent-profile[open] > summary::after { transform:rotate(180deg); }
.agent-profile > :not(summary) { margin:.5rem .68rem; }
.policy-category > summary > span:first-child { flex:1; min-width:0; overflow-wrap:anywhere; }
.policy-status { display:grid; place-items:center; font-size:.95rem; min-width:1.55rem; min-height:1.55rem;
  border-radius:.45rem; color:var(--accent); background:var(--paper); font-weight:750; }
.policy-forbidden { color:#b42318; }
.policy-chevron { font-size:1rem; line-height:1; margin-left:.15rem; }
.policy-category[open] .policy-chevron { transform:rotate(180deg); }
.policy-category form { padding:.3rem .6rem .5rem; margin:0; }
.policy-legend { display:flex; flex-wrap:wrap; gap:.4rem .8rem; font-size:.78rem; color:var(--muted); margin:.6rem 0; }
.policy-bulk,.policy-action,.policy-footer { display:flex; align-items:center; gap:.4rem; }
.policy-bulk { flex-wrap:wrap; padding:.38rem .12rem; border-bottom:1px solid var(--line); font-size:.8rem; color:var(--muted); }
.policy-bulk > span { flex:1; }
.policy-bulk button { min-width:2rem; min-height:2rem; padding:.2rem .45rem; }
.policy-action { border-bottom:1px solid var(--line); padding:.38rem .15rem; }
.policy-action-name { flex:1; min-width:0; overflow-wrap:anywhere; font-size:.88rem; }
.policy-action-controls { display:inline-flex; gap:.24rem; flex:none; }
.policy-switch { display:inline-flex; position:relative; cursor:pointer; margin:0; }
.policy-switch input { position:absolute; opacity:0; width:100%; height:100%; margin:0; cursor:pointer; }
.policy-switch span { display:grid; place-items:center; width:2.05rem; min-height:2.05rem;
  border:1px solid var(--line); border-radius:.42rem; color:var(--muted); background:var(--paper); font-weight:750; font-size:1.05rem; }
.policy-switch input:checked + span { background:var(--button-bg); border-color:var(--button-line); color:var(--button-ink); }
.policy-switch input:disabled { cursor:not-allowed; }
.policy-switch input:disabled + span { color:var(--muted); background:var(--bg); opacity:.58; border-color:var(--line); }
.policy-switch input:focus-visible + span { outline:2px solid var(--accent); outline-offset:2px; }
.policy-prohibition input:checked + span { color:#fff; background:#b42318; border-color:#b42318; }
.policy-footer { justify-content:flex-end; padding:.48rem .08rem 0; }
.policy-footer [data-policy-dirty] { color:var(--muted); margin-right:auto; font-size:.78rem; }
.policy-footer [hidden] { display:none; }
.policy-footer button:disabled:not(.mobile-nav-control) { background:var(--bg); color:var(--muted); border-color:var(--line); }
#approval-pause { margin-bottom:.65rem; }
#approval-pause .policy-pause-presets { display:flex; flex-wrap:wrap; gap:.55rem; }

.settings-card { padding:.65rem .82rem; background:linear-gradient(120deg,var(--paper),var(--accent-soft)); }
.settings-card h2 { font-size:1.02rem; margin:.1rem 0 .45rem; }
.settings-card p,.settings-card form { margin:.3rem 0; }
.setting-row { display:flex; align-items:center; justify-content:space-between; gap:.5rem; flex-wrap:wrap; }
.setting-row h2 { margin:0; }
.setting-segments,.setting-actions { display:flex; align-items:center; flex-wrap:wrap; gap:.34rem; }
.setting-segments a,.setting-actions a,.settings-danger .danger-link { text-decoration:none; padding:.3rem .5rem;
  border:1px solid var(--line); border-radius:.35rem; font-size:.86rem; }
.setting-segments a[aria-current="true"] { background:var(--button-bg); color:var(--button-ink); border-color:var(--button-line); font-weight:650; }
.settings-danger { border-width:1px; background:var(--paper); }
.settings-danger .danger-link { border-color:#b42318; }
.mcp-copy-row { display:flex; align-items:center; gap:.3rem; max-width:100%; }
.mcp-copy-row input { flex:1; width:100%; min-width:0; }
.mcp-copy-row .icon-button { flex:none; width:auto; padding:.35rem .5rem; }
:root[data-theme="dark"] { --button-bg:#71d9ca; --button-ink:#12332f; --button-line:#75e3d3; }
:root[data-theme="dark"] .policy-forbidden { color:#ffb4ad; }
:root[data-theme="dark"] .policy-prohibition input:checked + span { color:white; background:#9e332d; border-color:#ca6359; }
:root[data-theme="dark"] .settings-danger .danger-link { border-color:#ca6359; }
@media (max-width:380px) {
  .policy-category form { padding:.3rem .36rem .45rem; }
  .policy-switch span { width:1.9rem; min-height:1.9rem; }
}
"""

STYLE_OVERHAUL += """
.ssh-create { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:.55rem .8rem; }
.ssh-create label { display:grid; gap:.2rem; min-width:0; color:var(--ink); }
.ssh-create input { width:100%; min-width:0; box-sizing:border-box; }
.ssh-full { grid-column:1/-1; }
.ssh-create button { justify-self:start; }
.ssh-target-row { background:var(--paper); border:1px solid var(--line); border-radius:.72rem;
  padding:.55rem .7rem; margin:.48rem 0; overflow-wrap:anywhere; }
.ssh-summary { display:grid; grid-template-columns:minmax(5rem,1fr) minmax(7rem,1fr) minmax(6rem,1fr) auto;
  align-items:center; gap:.5rem; font-size:.84rem; }
.ssh-summary > strong { color:var(--ink); }
.ssh-summary > span,.ssh-summary > time { color:var(--muted); }
.ssh-target-actions { display:flex; gap:.32rem; align-items:center; flex-wrap:wrap; }
.ssh-target-actions form { margin:0; }
.ssh-target-row details { margin:.4rem 0 0; padding:.25rem .4rem; border-radius:.42rem; background:var(--accent-soft); }
.ssh-target-row summary { cursor:pointer; font-size:.84rem; font-weight:600; }
.ssh-target-row details p { margin:.35rem 0; color:var(--muted); }
.ssh-copy { display:flex; gap:.35rem; align-items:start; }
.ssh-copy textarea { min-width:0; flex:1; width:100%; font-family:monospace; }
.ssh-copy button { flex:none; }
@media (max-width:700px) {
  .ssh-summary { grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:.32rem; }
  .ssh-summary strong,.ssh-target-actions { grid-column:1/-1; }
  .ssh-target-actions { justify-content:flex-start; }
}
@media (max-width:400px) {
  .ssh-create { grid-template-columns:1fr; }
}
"""

STYLE_OVERHAUL += """
/* Keep the native remember checkbox horizontal even under the mobile form rule. */
form .remember-session { display:flex; align-items:center; gap:.45rem; width:max-content; max-width:100%;
  margin-bottom:.45rem; }
form .remember-session input[type="checkbox"] { display:inline-block; flex:none; width:auto; height:auto;
  min-width:0; max-width:none; margin:0; padding:0; }
"""

ACCOUNT_MENU_JS = """
(() => {
  const menu = document.getElementById('account-menu');
  if (!menu) return;
  document.addEventListener('click', event => {
    if (menu.open && !menu.contains(event.target)) menu.open = false;
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && menu.open) {
      menu.open = false;
      menu.querySelector('summary')?.focus();
    }
  });
})();
"""

STYLE_OVERHAUL += """
.page-header { flex-wrap:wrap; }
.header-actions { display:flex; align-items:center; justify-content:flex-end; gap:.65rem; flex-wrap:wrap; margin-left:auto; min-width:0; max-width:100%; }
.account-menu { position:relative; min-width:0; }
.account-menu summary { list-style:none; cursor:pointer; padding:.35rem .2rem; overflow-wrap:anywhere; }
.account-menu summary::-webkit-details-marker { display:none; }
.account-menu .account-chevron { background:transparent; width:auto; height:auto; border-radius:0; }
.account-popover { position:absolute; right:0; top:calc(100% + .35rem); z-index:8; width:min(15rem,calc(100vw - 2rem)); max-width:calc(100vw - 2rem); box-sizing:border-box; display:grid; gap:.7rem; padding:.8rem; background:var(--paper); border:1px solid var(--line); border-radius:.6rem; box-shadow:0 6px 24px #0003; }
.account-menu:not([open]) .account-popover { display:none; }
.account-popover .theme-control { margin:0; justify-content:space-between; }
.account-popover .account-language { display:grid; gap:.35rem; font-size:.85rem; color:var(--muted); }
.account-popover form { margin:0; }
button.account-logout:not(.mobile-nav-control) { background:transparent; color:#b42318; border-color:#b42318; width:100%; }
:root[data-theme="dark"] button.account-logout:not(.mobile-nav-control) { color:#ffb4a9; border-color:#ffb4a9; }
.header-versions { display:grid; gap:.15rem; min-width:0; }
.header-versions a { display:flex; gap:.4rem; align-items:center; justify-content:flex-end; color:var(--muted); text-decoration:none; font-size:.76rem; overflow-wrap:anywhere; }
.header-versions a:hover { color:var(--accent); text-decoration:underline; }
.version-dot { display:inline-block; flex:none; width:.55rem; height:.55rem; border-radius:50%; background:#87939e; }
.version-dot.current { background:#2eaa74; }
.version-dot.update { background:#d89a29; }
@media (max-width:700px) {
  .header-actions { gap:.45rem; }
  .header-versions a { font-size:.72rem; }
  .header-actions { position:relative; }
  .account-menu { position:static; }
  .account-popover { right:0; left:auto; }
  .page-header h1 { flex:1 1 auto; min-width:0; }
}
"""

STYLE_OVERHAUL += '\n/* Compact overview: actionable rows instead of large destination tiles. */\n.overview-summary,.overview-messages { padding:.85rem 1rem; }\n.overview-summary h2,.overview-messages h2 { margin:0 0 .45rem; font-size:1.05rem; }\n.overview-summary ul,.overview-messages > ul { margin:0; padding:0; list-style:none; }\n.overview-summary li,.overview-messages > ul > li { padding:.48rem 0; overflow-wrap:anywhere; }\n.overview-summary li + li,.overview-messages > ul > li + li { border-top:1px solid var(--line); }\n.overview-summary li a { font-weight:650; }\n.overview-messages time { color:var(--muted); font-size:.84rem; }\n.overview-filter { margin:.3rem 0 .55rem; }\n.overview-filter summary { cursor:pointer; color:var(--muted); }\n.overview-filter form { display:flex; flex-wrap:wrap; align-items:center; gap:.4rem .8rem; margin:.45rem 0; }\n.overview-filter label { display:inline-flex; align-items:center; gap:.35rem; }\n.overview-filter input[type=checkbox] { width:auto; margin:0; }\n.overview-messages > p { font-size:.82rem; margin:.45rem 0 0; }\n@media (max-width:700px) { .overview-summary,.overview-messages { padding:.65rem .75rem; } .overview-filter form { gap:.4rem .6rem; } }\n'

# Use the two original logo polygons in every expandable details control.
# Existing spans are retained for layout, hidden generic marker replaced only
# where those spans already provide the indicator. Native details semantics stay.
_FOLD_DOWN, _FOLD_DOWN_RATIO = web_brand.fold_geometry(False)
_FOLD_UP, _FOLD_UP_RATIO = web_brand.fold_geometry(True)
STYLE_OVERHAUL += f"""
:root {{
  --thelyn-fold-down: {_FOLD_DOWN};
  --thelyn-fold-up: {_FOLD_UP};
  --thelyn-fold-down-ratio: {_FOLD_DOWN_RATIO};
  --thelyn-fold-up-ratio: {_FOLD_UP_RATIO};
  --thelyn-fold-mint: {web_brand.LIGHT_ACCENT};
  --thelyn-fold-ink: {web_brand.LIGHT_INK};
}}
:root[data-theme="dark"] {{
  --thelyn-fold-mint: {web_brand.DARK_ACCENT};
  --thelyn-fold-ink: {web_brand.DARK_INK};
}}
details > summary {{ list-style:none; cursor:pointer; }}
details > summary::-webkit-details-marker {{ display:none; }}
details > summary::after,
details > summary > .chevron,
details > summary > .policy-chevron,
details > summary > .account-chevron {{
  content:""; display:inline-block; flex:none; height:.95rem; width:auto;
  aspect-ratio:var(--thelyn-fold-down-ratio);
  clip-path:var(--thelyn-fold-down); background:var(--thelyn-fold-mint);
  font-size:0; line-height:0; vertical-align:middle; transform:none;
  margin-left:auto; border-radius:0;
}}
details > summary::after {{ float:right; margin-inline-start:.5rem; }}
details.agent-profile > summary::after {{ float:none; margin-left:auto; }}
#primary-navigation details > summary::after,
details.policy-category > summary::after,
details.account-menu > summary::after {{ content:none; display:none; }}
details[open] > summary::after,
details[open] > summary > .chevron,
details[open] > summary > .policy-chevron,
details[open] > summary > .account-chevron {{
  clip-path:var(--thelyn-fold-up);
  aspect-ratio:var(--thelyn-fold-up-ratio);
  background:var(--thelyn-fold-ink); transform:none;
}}
details.account-menu > summary > .account-chevron {{
  display:inline-block; height:.95rem; width:auto;
  background:var(--thelyn-fold-mint); border-radius:0;
}}
details.account-menu[open] > summary > .account-chevron {{ background:var(--thelyn-fold-ink); }}
"""
