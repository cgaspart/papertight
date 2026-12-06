"""The words of the nudge emails, English and French. Fixed copy only: the data (filename, title, value) comes from
the person's own documents. <b> and <i> are the only markup; {name} fields are escaped when filled in."""
import re


def nb(text: str) -> str:
    """French typography: a non-breaking space before ; : ! ? and » and after «."""
    return re.sub(r" ([;:!?»])", " \\1", text.replace("« ", "« "))


_EN = {
    "unsub_why": "You get these emails because you signed up to papertight.",
    "unsub": "Unsubscribe",
    "upload": "Upload a document",
    "open_doc": "Open the document",
    "open_it": "Open it",
    "page": "(page {page})",
    "remind": "papertight will remind you on {date}.",
    "whats_in": "What's in it?",
    "1a": {
        "subject": "Send papertight one document, get its answer by email",
        "pre": "Reply to this email with a contract, lease or quote attached.",
        "title": "Your papertight is still empty",
        "intro": ["Reply to this email with one document attached: a contract, a lease, a quote or an insurance policy.",
                  "papertight reads it and emails you back what matters in it:"],
        "bullets": ["<b>Dates you could miss:</b> notice periods, renewals, refund windows",
                    "<b>What you've committed to:</b> amounts, durations, penalties",
                    "<b>Where it says so:</b> the page and the clause"],
        "outro": ["Or just hit Reply and attach it."],
    },
    "1b": {
        "subject": "The date hiding in your contracts",
        "pre": "Notice periods. Auto-renewals. Refund windows.",
        "title": "What papertight finds that people miss",
        "intro": ["Notice periods. Auto-renewals. Refund windows. They sit on page 4 of a contract and nobody reads page 4."],
        "example": "Examples:",
        "bullets": ["A lease renews for 3 years unless notice goes out 6 months before.",
                    "An insurance policy you can cancel within 14 days of renewal.",
                    "A quote that expires in 30 days."],
        "outro": ["Reply with one document and papertight will tell you what's in yours."],
    },
    "1c": {
        "subject": "Last note from papertight",
        "pre": "Your account stays open. One reply is all it takes.",
        "title": "This is the last reminder",
        "intro": ["You signed up on {date} and haven't added a document yet. papertight won't email you about this again.",
                  "If there's a contract you're unsure about, reply with it attached. It's the quickest way to find out "
                  "whether papertight is useful to you."],
        "outro": ["Your account stays open, with 30 free documents a month."],
    },
    "2a": {"subject": "{title}: {date}", "title": "{title}", "read": "papertight read <i>{filename}</i>."},
    "4a": {"subject": "{title}: {date}", "title": "One more date worth knowing", "read": "papertight read <i>{filename}</i>."},
    "2b": {
        "subject": "Reminder: {title}, {date}",
        "title": "In {n} days: {title}",
        "title_0": "Today: {title}",
        "title_1": "Tomorrow: {title}",
        "from": "From <i>{filename}</i>, page {page}.",
        "from_nopage": "From <i>{filename}</i>.",
    },
    "filed": {
        "subject": "papertight filed {filename}",
        "title": "Got it",
        "body": "papertight filed <i>{filename}</i>. It's being read now.",
        "subject_n": "papertight filed {n} documents",
        "body_n": "papertight filed these {n} documents. They're being read now.",
        "open_n": "Open them",
    },
    "questions": {
        "notice_deadline": "What happens if I miss the notice deadline?",
        "contract_ends": "What happens when this contract ends?",
        "return_deadline": "How do I make the return?",
        "refund_deadline": "How do I ask for the refund?",
        "warranty_ends": "What does the warranty cover?",
        "_deadline": "What do I need to do before this date?",
    },
}

_FR = {
    "unsub_why": "Vous recevez ces e-mails car vous avez créé un compte papertight.",
    "unsub": "Se désabonner",
    "upload": "Envoyer un document",
    "open_doc": "Ouvrir le document",
    "open_it": "L'ouvrir",
    "page": "(page {page})",
    "remind": "papertight vous le rappellera le {date}.",
    "whats_in": "Que contient-il ?",
    "1a": {
        "subject": "Envoyez un document à papertight, recevez sa réponse par e-mail",
        "pre": "Répondez à cet e-mail avec un contrat, un bail ou un devis en pièce jointe.",
        "title": "Votre papertight est encore vide",
        "intro": ["Répondez à cet e-mail avec un document en pièce jointe : un contrat, un bail, un devis ou une police d'assurance.",
                  "papertight le lit et vous renvoie par e-mail l'essentiel :"],
        "bullets": ["<b>Les dates à ne pas rater :</b> préavis, renouvellements, délais de remboursement",
                    "<b>Ce à quoi vous vous êtes engagé :</b> montants, durées, pénalités",
                    "<b>Où c'est écrit :</b> la page et la clause"],
        "outro": ["Ou répondez simplement à cet e-mail en y joignant le fichier."],
    },
    "1b": {
        "subject": "La date cachée dans vos contrats",
        "pre": "Préavis. Reconductions tacites. Délais de remboursement.",
        "title": "Ce que papertight trouve et que les gens ratent",
        "intro": ["Préavis. Reconductions tacites. Délais de remboursement. Tout cela se cache à la page 4 d'un contrat, "
                  "et personne ne lit la page 4."],
        "example": "Exemples :",
        "bullets": ["Un bail se renouvelle pour 3 ans, sauf préavis envoyé 6 mois avant.",
                    "Une assurance que vous pouvez résilier dans les 14 jours suivant son renouvellement.",
                    "Un devis qui expire dans 30 jours."],
        "outro": ["Répondez avec un document et papertight vous dira ce que contient le vôtre."],
    },
    "1c": {
        "subject": "Dernier message de papertight",
        "pre": "Votre compte reste ouvert. Une seule réponse suffit.",
        "title": "C'est le dernier rappel",
        "intro": ["Vous avez créé votre compte le {date} et n'avez pas encore ajouté de document. "
                  "papertight ne vous écrira plus à ce sujet.",
                  "Si un contrat vous laisse un doute, répondez avec ce fichier en pièce jointe. C'est le moyen le plus "
                  "rapide de savoir si papertight vous est utile."],
        "outro": ["Votre compte reste ouvert, avec 30 documents gratuits par mois."],
    },
    "2a": {"subject": "{title} : {date}", "title": "{title}", "read": "papertight a lu <i>{filename}</i>."},
    "4a": {"subject": "{title} : {date}", "title": "Une autre date à connaître", "read": "papertight a lu <i>{filename}</i>."},
    "2b": {
        "subject": "Rappel : {title}, {date}",
        "title": "Dans {n} jours : {title}",
        "title_0": "Aujourd'hui : {title}",
        "title_1": "Demain : {title}",
        "from": "Extrait de <i>{filename}</i>, page {page}.",
        "from_nopage": "Extrait de <i>{filename}</i>.",
    },
    "filed": {
        "subject": "papertight a classé {filename}",
        "title": "C'est reçu",
        "body": "papertight a classé <i>{filename}</i>. Il est en cours de lecture.",
        "subject_n": "papertight a classé {n} documents",
        "body_n": "papertight a classé ces {n} documents. Ils sont en cours de lecture.",
        "open_n": "Les ouvrir",
    },
    "questions": {
        "notice_deadline": "Que se passe-t-il si je rate la date de préavis ?",
        "contract_ends": "Que se passe-t-il à la fin de ce contrat ?",
        "return_deadline": "Comment faire le retour ?",
        "refund_deadline": "Comment demander le remboursement ?",
        "warranty_ends": "Que couvre la garantie ?",
        "_deadline": "Que dois-je faire avant cette date ?",
    },
}


def _fr(node):
    if isinstance(node, str):
        return nb(node)
    if isinstance(node, list):
        return [_fr(x) for x in node]
    return {k: _fr(v) for k, v in node.items()}


COPY = {"en": _EN, "fr": _fr(_FR)}
