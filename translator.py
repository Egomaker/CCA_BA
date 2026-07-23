# Deutsch-Übersetzungsmodul für Colossal Cave Adventure
# JSON kann jederzeit manuell in einem Editor bearbeitet werden.

import json
import logging
import os
import re
from pathlib import Path

log = logging.getLogger("cave-mcp")

# Pfad zur JSON-Datei
DE_FILE = Path(__file__).parent / "translations.json"

_translations: dict = {}
_dirty = False  # Muss Wörterbuch aktualisiert werden?


def load():
    # Lädt die Übersetzungsdatei
    global _translations
    if DE_FILE.exists():
        try:
            with open(DE_FILE, "r", encoding="utf-8") as f:
                _translations = json.load(f)
            log.info("translations.json geladen: %d Einträge", len(_translations))
        except Exception as e:
            log.warning("translations.json Ladefehler: %s", e)
            _translations = {}
    else:
        log.warning("translations.json nicht gefunden — wird neu erstellt.")
        _translations = {}


def save():
    # Speichert neue Übersetzungen in JSON
    global _dirty
    if not _dirty:
        return
    try:
        with open(DE_FILE, "w", encoding="utf-8") as f:
            json.dump(_translations, f, indent=2, ensure_ascii=False)
        _dirty = False
        log.info("translations.json aktualisiert.")
    except Exception as e:
        log.warning("translations.json Speicherfehler: %s", e)


def _lookup(text: str) -> str | None:
    # Gibt None zurück wenn Eintrag leer
    # Gibt deutschen Text zurück wenn gesetzt
    key = text.strip()
    if key not in _translations:
        return None
    value = _translations[key]
    return value if value else None  # Leerer String = noch nicht übersetzt


def _translate_via_sonnet(text: str, client) -> str | None:
    # Übersetzt unbekannten Text via Sonnet
    global _dirty
    if client is None:
        return None

    # Validierungsliste: ungültige Antworten von Sonnet
    INVALID_RESPONSES = {
        "verstanden", "ich bin bereit", "bereit zu übersetzen",
        "ich übersetze", "natürlich", "gerne", "selbstverständlich",
        "hier ist die übersetzung", "die übersetzung lautet",
    }

    # Few-Shot-Prompting: Beispielpaare zeigen Modell erwartetes Übersetzungsformat
    # Letzter Eintrag ist eigentlich zu übersetzender Text
    try:
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=500,
            messages=[
                {"role": "user",    "content": "YOU ARE STANDING AT THE END OF A ROAD BEFORE A SMALL BRICK BUILDING."},
                {"role": "assistant","content": "SIE STEHEN AM ENDE EINER STRASSE VOR EINEM KLEINEN BACKSTEINGEBÄUDE."},
                {"role": "user",    "content": "THERE IS A SHINY BRASS LAMP NEARBY."},
                {"role": "assistant","content": "EINE GLÄNZENDE MESSINGLAMPE IST IN DER NÄHE."},
                {"role": "user",    "content": "OK"},
                {"role": "assistant","content": "OK"},
                {"role": "user",    "content": "I DON'T UNDERSTAND THAT!"},
                {"role": "assistant","content": "DAS VERSTEHE ICH NICHT!"},
                {"role": "user",    "content": "THERE IS FOOD HERE."},
                {"role": "assistant","content": "HIER IST NAHRUNG."},
                {"role": "user",    "content": text}
            ]
        )
        de = response.content[0].text.strip()

        # Prüft ob Sonnet ungültige Meta-Antwort gibt
        de_lower = de.lower()
        if any(invalid in de_lower for invalid in INVALID_RESPONSES):
            log.warning("Sonnet ungültige Antwort für '%s': '%s'", text[:40], de[:60])
            return None

        # Prüft ob Antwort plausibel ist (nicht leer, nicht zu lang)
        if not de or len(de) > len(text) * 3:
            return None

        _translations[text.strip()] = de
        _dirty = True
        log.info("Sonnet übersetzt + gespeichert: '%s' → '%s'", text[:40], de[:40])
        save()
        return de
    except Exception as e:
        log.warning("Sonnet Übersetzung fehlgeschlagen: %s", e)
    return None

# Gibt deutschen Text zurück:
# Exakter Treffer im Dictionary → sofort
# Unbekannt → Sonnet (Nur in HTTP-Version)
# Sonst → Original-Englisch
def translate(text: str, client=None) -> str:

    if not text or not text.strip():
        return text

    # Initialisiert falls noch nicht geladen
    if not _translations:
        load()

    # 1. Übersetzt zeilenweise
    lines = text.split("\n")
    translated_lines = []
    all_known = True

    for line in lines:
        stripped = line.strip()
        if not stripped:
            translated_lines.append(line)
            continue

        de = _lookup(stripped)
        if de:
            translated_lines.append(de)
        else:
            all_known = False
            translated_lines.append(line)

    if all_known:
        return "\n".join(translated_lines)

    # 2. Unbekannte Teile → gesamten Text an Sonnet (HTTP-Version)
    key = text.strip()
    if key in _translations and _translations[key]:
        # Gesamter Text bereits im Wörterbuch
        return _translations[key]

    de_full = _translate_via_sonnet(text, client)
    if de_full:
        return de_full

    # 3. Fallback
    return "\n".join(translated_lines)
