"""Serving the React app's built files (web/dist), optional prerendered pages, crawler files, and the SPA fallback."""
import gzip
import re
from pathlib import Path

import pytest


@pytest.fixture
def built(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    (dist / "assets" / "app-1a2b.js").write_text("console.log('classeur')")
    (tmp_path / "secret.txt").write_text("outside the built folder")
    monkeypatch.setenv("WEB_DIST", str(dist))
    return dist


def test_before_the_app_is_built_every_page_says_so(anon, tmp_path, monkeypatch):
    monkeypatch.setenv("WEB_DIST", str(tmp_path / "nothing-here"))
    for path in ("/", "/documents/3"):
        r = anon.get(path)
        assert r.status_code == 503 and r.headers["content-type"].startswith("text/plain")
        assert r.text == "papertight's web app is not built yet: run `npm run build` in web/."


def test_built_files_are_served_and_any_other_path_gets_the_apps_page(anon, built):
    home = anon.get("/")
    assert home.status_code == 200 and home.text == "<!doctype html><div id=root></div>"
    assert home.headers["content-type"].startswith("text/html") and home.headers["cache-control"] == "no-cache"
    script = anon.get("/assets/app-1a2b.js")
    assert script.text == "console.log('classeur')" and "javascript" in script.headers["content-type"]
    for path in ("/documents/3", "/invite/some-token", "/chat", "/who-i-am?saved=1", "/assets/missing.js"):
        assert anon.get(path).text == home.text, path  # the app's own router shows the screen, signed in or not


def test_built_scripts_are_kept_a_year_and_sent_gzipped_to_a_browser_that_takes_it(anon, built):
    (built / "assets" / "app-1a2b.js.gz").write_bytes(gzip.compress(b"console.log('classeur')"))
    packed = anon.get("/assets/app-1a2b.js", headers={"accept-encoding": "gzip, br"})
    assert packed.headers["content-encoding"] == "gzip" and "javascript" in packed.headers["content-type"]
    assert packed.text == "console.log('classeur')"  # the client unpacks it, as a browser does
    plain = anon.get("/assets/app-1a2b.js", headers={"accept-encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.text == "console.log('classeur')"
    for r in (packed, plain):
        assert r.headers["cache-control"] == "public, max-age=31536000, immutable" and r.headers["vary"] == "Accept-Encoding"


def test_every_answer_names_the_web_build_so_an_open_tab_sees_a_deploy(anon, built):
    first = anon.get("/api/session").headers["x-papertight-build"]
    assert anon.get("/documents/3").headers["x-papertight-build"] == first
    (built / "index.html").write_text("<!doctype html><script src=/assets/app-9z8y.js></script>")
    assert anon.get("/api/session").headers["x-papertight-build"] != first


def test_a_shared_invite_link_shows_a_card_that_says_you_are_invited(anon, built):
    page = (Path(__file__).parent.parent / "web" / "index.html").read_text(encoding="utf-8")  # the real page's tags
    (built / "index.html").write_text(page, encoding="utf-8")
    home, invite = anon.get("/").text, anon.get("/invite/some-token").text
    assert 'property="og:title" content="papertight"' in home and "invited" not in home
    assert '<meta property="og:title" content="You’re invited to papertight" />' in invite
    assert "<title>You’re invited to papertight</title>" in invite
    for tag in ('name="description"', 'property="og:description"'):
        assert tag in home and tag in invite, tag


def test_signed_out_homepage_serves_prerendered_landing_and_signed_in_gets_app(anon, client, built):
    (built / "landing.html").write_text("<!doctype html><h1>Drop in your paperwork.</h1>", encoding="utf-8")
    visitor = anon.get("/")
    assert visitor.status_code == 200
    assert "Drop in your paperwork." in visitor.text
    assert "x-robots-tag" not in visitor.headers

    member = client.get("/")
    assert member.status_code == 200
    assert member.text == "<!doctype html><div id=root></div>"
    assert member.headers.get("x-robots-tag") == "noindex, nofollow"

    # The internal landing template is never exposed at /landing.html.
    raw = anon.get("/landing.html")
    assert "Drop in your paperwork." not in raw.text
    assert raw.headers.get("x-robots-tag") == "noindex, nofollow"


def test_prerendered_topic_pages_and_canonical_trailing_slash(anon, client, built):
    (built / "invoices").mkdir()
    (built / "invoices" / "index.html").write_text("<!doctype html><h1>Invoice tracking</h1>", encoding="utf-8")

    for http in (anon, client):
        r = http.get("/invoices")
        assert r.status_code == 200 and "Invoice tracking" in r.text
        assert r.headers["cache-control"] == "no-cache"
        assert "x-robots-tag" not in r.headers

    slash = anon.get("/invoices/", follow_redirects=False)
    assert slash.status_code == 301 and slash.headers["location"] == "/invoices"


def test_crawler_files_are_served_with_proper_media_types(anon, built):
    # Without a custom robots.txt, self-hosted instances disallow crawling by default.
    default_robots = anon.get("/robots.txt")
    assert default_robots.status_code == 200 and default_robots.text == "User-agent: *\nDisallow: /\n"

    (built / "robots.txt").write_text("User-agent: *\nAllow: /\nSitemap: https://docs.example.test/sitemap.xml\n")
    (built / "sitemap.xml").write_text('<?xml version="1.0" encoding="UTF-8"?><urlset></urlset>\n')
    (built / "llms.txt").write_text("# papertight\n")

    robots = anon.get("/robots.txt")
    assert robots.status_code == 200 and robots.headers["content-type"].startswith("text/plain")
    assert "Sitemap:" in robots.text

    sitemap = anon.get("/sitemap.xml")
    assert sitemap.status_code == 200 and sitemap.headers["content-type"].startswith("application/xml")
    assert "<urlset" in sitemap.text

    llms = anon.get("/llms.txt")
    assert llms.status_code == 200 and llms.headers["content-type"].startswith("text/plain")
    assert "# papertight" in llms.text


def test_private_and_auth_routes_are_marked_noindex(anon, built):
    page = (Path(__file__).parent.parent / "web" / "index.html").read_text(encoding="utf-8")
    (built / "index.html").write_text(page, encoding="utf-8")

    for path in ("/", "/sign-in", "/sign-up", "/invite/some-token", "/documents/3", "/chat"):
        r = anon.get(path)
        assert r.headers.get("x-robots-tag") == "noindex, nofollow", path
        assert '<meta name="robots" content="noindex, nofollow" />' in r.text, path

    assert "<title>Sign in · papertight</title>" in anon.get("/sign-in").text
    assert "<title>Create an account · papertight</title>" in anon.get("/sign-up").text


def test_noindex_env_blocks_crawlers_on_every_public_page(anon, built, monkeypatch):
    page = (Path(__file__).parent.parent / "web" / "index.html").read_text(encoding="utf-8")
    (built / "landing.html").write_text(page, encoding="utf-8")
    (built / "robots.txt").write_text("User-agent: *\nAllow: /\n")
    (built / "sitemap.xml").write_text('<?xml version="1.0" encoding="UTF-8"?><urlset></urlset>\n')
    monkeypatch.setenv("NOINDEX", "on")

    robots = anon.get("/robots.txt")
    assert robots.status_code == 200 and robots.text == "User-agent: *\nDisallow: /\n"
    assert robots.headers.get("x-robots-tag") == "noindex, nofollow"

    home = anon.get("/")
    assert home.status_code == 200
    assert home.headers.get("x-robots-tag") == "noindex, nofollow"
    assert '<meta name="robots" content="noindex, nofollow" />' in home.text

    sitemap = anon.get("/sitemap.xml")
    assert sitemap.headers.get("x-robots-tag") == "noindex, nofollow"


def test_public_pages_come_in_the_visitors_language(anon, built):
    (built / "landing.html").write_text("<h1>Drop in your paperwork.</h1>", encoding="utf-8")
    (built / "landing.fr.html").write_text("<h1>Déposez votre paperasse.</h1>", encoding="utf-8")
    (built / "invoices").mkdir()
    (built / "invoices" / "index.html").write_text("<h1>Invoice tracking</h1>", encoding="utf-8")
    (built / "invoices" / "index.fr.html").write_text("<h1>Suivi des factures</h1>", encoding="utf-8")
    french = {"Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8"}

    home = anon.get("/", headers=french)
    assert "Déposez votre paperasse." in home.text and "Accept-Language" in home.headers["vary"]
    assert "Suivi des factures" in anon.get("/invoices", headers=french).text
    # The first language decides: French listed later does not change the page.
    assert "Drop in" in anon.get("/", headers={"Accept-Language": "en-GB,fr;q=0.9"}).text
    assert "Drop in" in anon.get("/").text
    # A shared ?lang= link, then the visitor's own choice, beat the browser.
    assert "Drop in" in anon.get("/?lang=en", headers=french).text
    assert "Suivi des factures" in anon.get("/invoices?lang=fr").text
    anon.cookies.set("papertight_lang", "fr")
    assert "Suivi des factures" in anon.get("/invoices").text
    anon.cookies.set("papertight_lang", "en")
    assert "Invoice tracking" in anon.get("/invoices", headers=french).text
    anon.cookies.clear()
    # The French file is never served under its own name.
    assert "Déposez" not in anon.get("/landing.fr.html").text


def test_a_french_browser_gets_the_apps_page_in_french(anon, built):
    page = (Path(__file__).parent.parent / "web" / "index.html").read_text(encoding="utf-8")
    (built / "index.html").write_text(page, encoding="utf-8")
    french = {"Accept-Language": "fr"}
    invite = anon.get("/invite/some-token", headers=french).text
    assert '<html lang="fr">' in invite
    assert '<meta property="og:title" content="Votre invitation à papertight" />' in invite
    assert "<title>Connexion · papertight</title>" in anon.get("/sign-in", headers=french).text
    assert "<title>Créer un compte · papertight</title>" in anon.get("/sign-up", headers=french).text


def test_the_api_and_the_gpu_pages_are_never_answered_with_the_apps_page(anon, client, built):
    for path in ("/api", "/api/", "/api/nope", "/api/documents/1/nope", "/gpu/nope"):
        r = client.get(path)
        assert r.status_code == 404 and "root" not in r.text, path
    assert anon.get("/gpu").status_code == 404  # the owner's page: 404 for anyone else
    assert anon.get("/api/documents").status_code == 401
    assert client.post("/documents/3").status_code == 405  # only GET falls back


def test_nothing_outside_the_built_folder_is_served(anon, built):
    for path in ("/../secret.txt", "/assets/../../secret.txt", "/%2e%2e/secret.txt", "/assets/%2e%2e/%2e%2e/secret.txt",
                 "//etc/passwd"):
        r = anon.get(path)
        assert "outside the built folder" not in r.text and "root:" not in r.text, path


def test_html_responses_are_gzipped_and_carry_strict_security_headers(anon, built, monkeypatch):
    page = (Path(__file__).parent.parent / "web" / "index.html").read_text(encoding="utf-8")
    (built / "landing.html").write_text(
        page.replace("</head>", '<script type="application/ld+json">{"@context":"https://schema.org"}</script></head>'),
        encoding="utf-8",
    )
    (built / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'>" + " " * 600 + "</svg>", encoding="utf-8")
    monkeypatch.setenv("PUBLIC_HOSTS", "docs.example.test")

    r = anon.get("https://docs.example.test/", headers={"accept-encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers.get("content-encoding") == "gzip"
    assert "Accept-Encoding" in r.headers.get("vary", "")
    assert r.headers.get("cross-origin-opener-policy") == "same-origin"
    assert r.headers.get("x-frame-options") == "DENY"
    assert r.headers.get("referrer-policy") == "same-origin"
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert "max-age=31536000" in r.headers.get("strict-transport-security", "")
    # Spoofing X-Forwarded-Proto over plain HTTP must not trigger HSTS.
    spoofed = anon.get("http://docs.example.test/", headers={"x-forwarded-proto": "https"})
    assert spoofed.status_code == 200 and "strict-transport-security" not in spoofed.headers

    csp = r.headers.get("content-security-policy", "")
    m = re.search(r"'nonce-([^']+)'", csp)
    assert m and "'strict-dynamic'" in csp and "object-src 'none'" in csp and "base-uri 'none'" in csp
    assert "frame-ancestors 'none'" in csp and "require-trusted-types-for 'script'" in csp
    nonce = m.group(1)
    assert f'<script nonce="{nonce}"' in r.text
    assert f'<script nonce="{nonce}" type="application/ld+json">' not in r.text
    assert '<script type="application/ld+json">' in r.text

    # Localhost never emits HSTS.
    local = anon.get("/", headers={"accept-encoding": "gzip"})
    assert "strict-transport-security" not in local.headers

    # Static assets outside /assets (favicon) and versioned telemetry script carry long cache lifetimes.
    fav = anon.get("/favicon.svg", headers={"accept-encoding": "gzip"})
    assert fav.status_code == 200 and fav.headers.get("content-encoding") == "gzip"
    assert fav.headers.get("cache-control") == "public, max-age=31536000"

    tel_plain = anon.get("/telemetry-browser.js", headers={"accept-encoding": "gzip"})
    assert tel_plain.status_code == 200 and tel_plain.headers.get("content-encoding") == "gzip"
    assert tel_plain.headers.get("cache-control") == "public, max-age=86400"

    from classeur.app import _telemetry_version
    tel_ver = anon.get(f"/telemetry-browser.js?v={_telemetry_version()}", headers={"accept-encoding": "gzip"})
    assert tel_ver.status_code == 200 and tel_ver.headers.get("cache-control") == "public, max-age=31536000, immutable"

    # Missing /.well-known/* endpoints return 404, never the SPA HTML shell.
    for path in ("/.well-known/ard.json", "/.well-known/ai-catalog.json"):
        miss = anon.get(path)
        assert miss.status_code == 404 and "<!doctype" not in miss.text.lower(), path
