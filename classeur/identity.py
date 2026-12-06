"""Who is who: the keys that say two parties are the same company or person, and your own profile ("who I am")."""
import re
import unicodedata
from urllib.parse import urlsplit

from psycopg import Connection
from psycopg.types.json import Jsonb

# Addresses at these domains belong to people, not to a company: a shared one says nothing.
FREE_MAIL = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "outlook.fr", "hotmail.com", "hotmail.fr", "live.com", "live.fr",
    "msn.com", "yahoo.com", "yahoo.fr", "icloud.com", "me.com", "mac.com", "proton.me", "protonmail.com", "gmx.com",
    "gmx.fr", "orange.fr", "wanadoo.fr", "free.fr", "sfr.fr", "laposte.net", "abv.bg", "mail.bg", "dir.bg",
})
# A shared mailbox: several people write from it, so it never identifies a person (a company, yes).
ROLE_MAILBOXES = frozenset({"contact", "info", "hello", "bonjour", "admin", "support", "help", "billing", "facturation",
                            "factures", "invoice", "invoices", "compta", "comptabilite", "accounting", "sales", "office",
                            "team", "service", "noreply", "no-reply"})
LEGAL_FORMS = frozenset("sa sas sasu sarl eurl sci snc scop eood ood ead ad et ltd limited llc inc gmbh ag bv srl spa "
                        "plc co corp еоод оод еад ад ет".split())


def _values(raw: dict, *keys: str) -> list[str]:
    """Every non-empty value under `keys`, whether written as one string or a list."""
    found = []
    for key in keys:
        value = raw.get(key)
        for v in value if isinstance(value, (list, tuple)) else [value]:
            if v is not None and str(v).strip():
                found.append(str(v).strip())
    return found


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


_SIREN_PREFIX = re.compile(r"^(?:sire[nt]\s*[:#№°.\-]?\s*)", re.I)
_EIK_PREFIX = re.compile(r"^(?:eik|uic|bulstat|еик|булстат)\s*[:#№°.\-]?\s*", re.I)
_VAT_PREFIX = re.compile(r"^(?:n°?\s*)?(?:vat|tva|uid|ust-?id(?:\.?-?nr\.?)?)\s*(?:number|id|no\.?|nr\.?)?\s*[:#№°.\-]?\s*", re.I)
_PHONE_PREFIX = re.compile(r"^(?:tel|tél|phone|fax|mob(?:ile)?)\.?\s*[:#]?\s*", re.I)
_EMAIL_RE = re.compile(r"[^\s@]+@[^\s@.]+\.[^\s@]+")
_DOMAIN_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}")


def _siren(values: list[str]) -> str | None:
    for v in values:
        cleaned = _SIREN_PREFIX.sub("", v.strip())
        if not cleaned or not re.fullmatch(r"[\d\s.\-/]+", cleaned):
            continue
        d = _digits(cleaned)
        d = d[:9] if len(d) == 14 else d  # a SIRET is the SIREN plus the establishment's 5 digits
        if len(d) == 9:
            return d
    return None


def _eik(values: list[str]) -> str | None:
    for v in values:
        cleaned = _EIK_PREFIX.sub("", v.strip())
        if not cleaned or not re.fullmatch(r"[\d\s.\-]+", cleaned):
            continue
        d = _digits(cleaned)
        if len(d) in (9, 13):
            return d
    return None


def _vat(values: list[str]) -> str | None:
    for v in values:
        raw = v.strip()
        if not raw or raw.startswith("+") or re.match(r"^00[\s.\-]*\d", raw) or "@" in raw or "://" in raw:
            continue
        cleaned = _VAT_PREFIX.sub("", raw)
        if not cleaned or not re.fullmatch(r"[A-Za-z0-9\s.\-/]+", cleaned):
            continue
        x = re.sub(r"[^A-Z0-9]", "", cleaned.upper())
        if (re.fullmatch(r"[A-Z]{2}[A-Z0-9]{6,13}", x) and sum(c.isdigit() for c in x[2:]) >= 5) or \
                re.fullmatch(r"\d{8,15}[A-Z]?", x):
            return x
    return None


def _iban(value: str) -> str | None:
    compact = re.sub(r"[\s-]+", "", value).upper()
    return compact if _is_iban(compact) else None


def _email(value: str) -> str | None:
    v = value.strip().lower()
    return v if _EMAIL_RE.fullmatch(v) else None


def _phone(text: str) -> str | None:
    cleaned = _PHONE_PREFIX.sub("", text.strip())
    if not cleaned or not re.fullmatch(r"[\d\s().+\-/]+", cleaned):
        return None
    d = _digits(cleaned)
    international = cleaned.lstrip("( ").startswith("+") or d.startswith("00")
    d = d[2:] if d.startswith("00") else d
    if not (7 <= len(d) <= 15):
        return None
    return f"+{d}" if international else d


def _domain(text: str) -> str | None:
    text = text.strip().lower()
    if not text or any(c.isspace() for c in text):
        return None
    if "@" in text and "://" not in text:
        text = text.rsplit("@", 1)[1]
    try:
        host = (urlsplit(text if "://" in text else f"//{text}").hostname or "").removeprefix("www.")
    except ValueError:
        return None
    return host if _DOMAIN_RE.fullmatch(host) else None


# Accepted keys in the "Who I am" identifiers box (normalized: lowercased, no spaces/punctuation) → canonical key.
_KEY_ALIASES = {
    "siren": "siren", "sirens": "siren",
    "siret": "siret", "sirets": "siret",
    "eik": "eik", "eiks": "eik", "uic": "eik", "bulstat": "eik", "еик": "eik", "булстат": "eik",
    "vat": "vat", "vats": "vat", "vatnumber": "vat", "vatid": "vat",
    "tva": "vat", "ntva": "vat", "numerotva": "vat", "numérotva": "vat",
    "iban": "iban", "ibans": "iban",
    "email": "email", "emails": "email", "mail": "email", "mails": "email",
    "phone": "phone", "phones": "phone", "tel": "phone", "telephone": "phone", "téléphone": "phone", "mobile": "phone",
    "domain": "domain", "domains": "domain", "website": "domain", "web": "domain", "site": "domain", "url": "domain",
}
_MULTI_KEYS = frozenset({"iban", "email", "phone", "domain"})


def _is_iban(value: str) -> bool:
    compact = re.sub(r"[\s-]+", "", value).upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", compact):
        return False
    rearranged = compact[4:] + compact[:4]
    digits = "".join(str(ord(c) - 55) if c.isalpha() else c for c in rearranged)
    return int(digits) % 97 == 1


def _infer_key(value: str) -> str | None:
    """Guess the identifier key for an unlabeled line only when unambiguous."""
    if re.fullmatch(r"[^\s@]+@[^\s@.]+\.[^\s@]+", value):
        return "email"
    if _is_iban(value):
        return "iban"
    if re.match(r"^(?:https?://|www\.)", value, re.I) and _domain(value):
        return "domain"
    if re.fullmatch(r"\(?\s*(?:\+|00)[\d\s().-]+", value):
        d = _digits(value)
        if 7 <= len(d[2:] if d.startswith("00") else d) <= 15:
            return "phone"
    if re.fullmatch(r"[A-Za-z0-9\s-]+", value):
        compact = re.sub(r"[\s-]+", "", value).upper()
        if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{7,12}", compact) and sum(c.isdigit() for c in compact[2:]) >= 7:
            return "vat"
    if re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}", value, re.I):
        return "domain"
    return None


def _norm_key(raw: str) -> str:
    return re.sub(r"[\s_\-°./]+", "", raw.lower())


def parse_identifiers(text: str) -> tuple[dict, list[str]]:
    """Parse lines from the 'Who I am' identifiers box without silently dropping invalid or unrecognized lines."""
    found: dict[str, list[str]] = {}
    singles: dict[str, str] = {}
    errors: list[str] = []
    for raw_line in text.splitlines():
        line = re.sub(r"^[-*•]\s+", "", raw_line.strip())
        if not line:
            continue
        key: str | None = None
        value = ""
        if re.match(r"^https?://", line, re.I):
            key, value = "domain", line
        elif m := re.match(r"^([^:=：.@]+?)\s*[:=：]\s*(.*)$", line):
            raw_key, value = m.group(1).strip(), m.group(2).strip()
            key = _KEY_ALIASES.get(_norm_key(raw_key))
            if key is None:
                errors.append(f'"{line}" (unknown key "{raw_key}")')
                continue
            if not value:
                errors.append(f'"{line}" (missing value)')
                continue
        else:
            if m := re.match(r"^(\S+)\s+(.+)$", line):
                if (alias := _KEY_ALIASES.get(_norm_key(m.group(1)))) is not None:
                    key, value = alias, m.group(2).strip()
            if key is None:
                key, value = _infer_key(line), line
                if key is None:
                    if _digits(line) and re.fullmatch(r"[\d\s.-]+", line):
                        errors.append(f'"{line}" (add a key prefix, e.g. siren:, siret:, eik: or phone:)')
                    else:
                        errors.append(f'"{line}" (write as key: value, e.g. siren:, eik:, vat:, iban:, email:, phone:, domain:)')
                    continue

        items = [x.strip() for x in re.split(r"[,;]", value) if x.strip()] if key in _MULTI_KEYS else [value]
        for item in items:
            if key in ("siren", "siret"):
                norm = _siren([item])
                if norm is None:
                    errors.append(f'"{line}" ({"SIRET needs 14 digits or 9 for SIREN" if key == "siret" else "SIREN needs 9 digits or 14 for SIRET"})')
                    continue
                if "siren" in singles and singles["siren"] != norm:
                    errors.append(f'"{line}" (only one SIREN per entry, already have {singles["siren"]})')
                    continue
                singles["siren"] = norm
            elif key == "eik":
                norm = _eik([item])
                if norm is None:
                    errors.append(f'"{line}" (EIK needs 9 or 13 digits)')
                    continue
                if "eik" in singles and singles["eik"] != norm:
                    errors.append(f'"{line}" (only one EIK per entry, already have {singles["eik"]})')
                    continue
                singles["eik"] = norm
            elif key == "vat":
                norm = _vat([item])
                if norm is None:
                    errors.append(f'"{line}" (VAT number is too short)')
                    continue
                if "vat" in singles and singles["vat"] != norm:
                    errors.append(f'"{line}" (only one VAT number per entry, already have {singles["vat"]})')
                    continue
                singles["vat"] = norm
            elif key == "iban":
                if _iban(item) is None:
                    errors.append(f'"{line}" (not a valid IBAN)')
                    continue
            elif key == "email":
                if _email(item) is None:
                    errors.append(f'"{line}" (not a valid email address)')
                    continue
            elif key == "phone":
                if _phone(item) is None:
                    errors.append(f'"{line}" (phone needs digits)')
                    continue
            elif key == "domain":
                if _domain(item) is None:
                    errors.append(f'"{line}" (domain needs a dot, e.g. example.com)')
                    continue
            found.setdefault(key, []).append(item)
    return normalize_identifiers(found), errors


def normalize_identifiers(raw: dict) -> dict:
    raw = raw or {}
    found = {"siren": _siren(_values(raw, "siren", "siret")), "eik": _eik(_values(raw, "eik")),
             "vat": _vat(_values(raw, "vat")),
             "iban": sorted({i for v in _values(raw, "iban") if (i := _iban(v))}),
             "emails": sorted({e for v in _values(raw, "emails", "email") if (e := _email(v))}),
             "phones": sorted({p for v in _values(raw, "phones", "phone") if (p := _phone(v))}),
             "domains": sorted({d for v in _values(raw, "domains", "domain") if (d := _domain(v))})}
    return {k: v for k, v in found.items() if v}


def match_keys(identifiers: dict, kind: str) -> set[str]:
    """Keys two parties share only when they are the same company or person."""
    ids = normalize_identifiers(identifiers)
    keys = {f"{k}:{ids[k]}" for k in ("siren", "eik", "vat") if k in ids}
    vat = ids.get("vat", "")
    if vat.startswith("FR") and len(vat) == 13:
        keys.add(f"siren:{vat[-9:]}")
    if vat.startswith("BG") and len(vat) == 11 and vat[2:].isdigit():
        keys.add(f"eik:{vat[2:]}")
    person = kind.strip().lower() == "person"
    keys |= {f"iban:{v}" for v in ids.get("iban", [])}
    keys |= {f"email:{v}" for v in ids.get("emails", [])
             if "*" not in v and not (person and v.split("@")[0] in ROLE_MAILBOXES)}
    # ponytail: last 9 digits match FR and BG numbers across formats; a country-aware parser if two ever collide
    keys |= {f"phone:{d[-9:]}" for v in ids.get("phones", []) if len(d := _digits(v)) >= 9}
    if kind.strip().lower() == "company":
        domains = set(ids.get("domains", [])) | {e.rsplit("@", 1)[1] for e in ids.get("emails", []) if "@" in e}
        keys |= {f"domain:{d}" for d in domains if d not in FREE_MAIL}
    return keys


def norm_name(name: str) -> str:
    """A name as compared: no case, accents, punctuation or legal form ("Lumen Studio S.A.S." → "lumen studio")."""
    text = "".join(c for c in unicodedata.normalize("NFKD", name or "") if not unicodedata.combining(c))
    text = text.casefold().replace(".", "")
    text = "".join(" " if unicodedata.category(c)[0] in "PS" else c for c in text)
    # A scan can read the O of a legal form as a zero ("NordicData E00D"): such a word goes too, and only such a word.
    # Three letters at least, so "Studio C0" keeps its C0.
    return " ".join(w for w in text.split()
                    if w not in LEGAL_FORMS and not (len(w) >= 3 and w.replace("0", "o") in LEGAL_FORMS))


def load_me(conn: Connection) -> list[dict]:
    """Your entities, oldest first, each with the name of the one of you that owns it (or None)."""
    return conn.execute(
        """select e.id, e.kind, e.name, e.aliases, e.identifiers,
                  (select o.name from links l join entities o on o.id = l.from_entity
                   where l.type = 'owns' and l.to_entity = e.id order by l.id limit 1) as owned_by
           from entities e where e.is_me order by e.id""").fetchall()


def save_me(conn: Connection, entities: list[dict]) -> None:
    """Replaces your profile, and who owns which of your entities ("owned_by": another entry's name). What was read
    from documents is rebuilt from it by resolve_all."""
    with conn.transaction():
        conn.execute("delete from entities where is_me")  # their owns links go with them
        ids = {}
        for e in entities:
            ids[e["name"].strip()] = conn.execute(
                "insert into entities (kind, name, is_me, aliases, identifiers) values (%s, %s, true, %s, %s) "
                "returning id",
                [e["kind"].strip(), e["name"].strip(), [a.strip() for a in e.get("aliases") or [] if a.strip()],
                 Jsonb(normalize_identifiers(e.get("identifiers") or {}))]).fetchone()["id"]
        for e in entities:
            owner = (e.get("owned_by") or "").strip()
            if owner in ids and owner != e["name"].strip():
                conn.execute("insert into links (type, from_entity, to_entity) values ('owns', %s, %s)",
                             [ids[owner], ids[e["name"].strip()]])
