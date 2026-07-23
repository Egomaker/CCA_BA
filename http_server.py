#!/usr/bin/env python3

# HTTP-basierter Server für Colossal Cave Adventure
# Übersetzung und Ausführung von CC-Befehlen erfolgen serverseitig

# Verwendet adventure 1.7 — Python-Portierung von Colossal Cave Adventure
# Copyright 2010–2015 Brandon Rhodes
# Lizenz: Apache License 2.0 — https://www.apache.org/licenses/LICENSE-2.0
# Quelle: https://pypi.org/project/adventure/

import os
# Deaktiviert SSL-Zertifikatsprüfung (Windows CRL-Problem hinter Firewalls)
os.environ["PYTHONHTTPSVERIFY"] = "0"
os.environ["CURL_CA_BUNDLE"] = ""
os.environ["REQUESTS_CA_BUNDLE"] = ""
import sys
import re
import json
import base64
import zlib
import pickle
import random
import asyncio
import logging
import threading
from pathlib import Path
from typing import Any
from http.server import HTTPServer, BaseHTTPRequestHandler

# MCP SDK
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp import types

# Logging
logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                    format="[cave-mcp] %(levelname)s %(message)s")
log = logging.getLogger("cave-mcp")

# Pfadermittlung der Spielengine von CCA
def _find_adventure_path() -> Path:
    env = os.environ.get("ADVENTURE_PATH")
    if env:
        p = Path(env)
        if (p / "adventure" / "game.py").exists():
            return p
        if (p / "game.py").exists():
            return p.parent
    # Gleicher Ordner wie dieses Skript
    here = Path(__file__).parent
    for candidate in [here, here / "adventure-1.7"]:
        if (candidate / "adventure" / "game.py").exists():
            return candidate
    raise FileNotFoundError(
        "adventure-1.7 nicht gefunden. "
        "Setze die Umgebungsvariable ADVENTURE_PATH."
    )

adventure_root = _find_adventure_path()
sys.path.insert(0, str(adventure_root))
log.info("Adventure geladen aus: %s", adventure_root)

from adventure import load_advent_dat          # noqa: E402
from adventure.game import Game                 # noqa: E402

# Übersetzungsmodul nur für deutsche Ausgabe
try:
    sys.path.insert(0, str(Path(__file__).parent))
    import translator as _de
    _de.load()
    log.info("Übersetzungsmodul geladen.")
except ImportError:
    log.warning("translator.py nicht gefunden — nur Englisch.")
    class _de:
        @staticmethod
        def translate(text, client=None): return text

# Verwaltet Spielzustand
class CaveGame:
    def __init__(self):
        self._game: Game | None = None
        self._history: list[dict] = []
        self._new_game()

    def _new_game(self):
        g = Game()
        load_advent_dat(g)
        g.start()
        self._game = g
        start_out = g.output.strip()
        g.output = ""
        self._history = [{"input": "", "output": start_out}]
        log.info("Neues Spiel gestartet.")

    # Nimmt gültigen CC-Befehl entgegen und leitet direkt an Spielengine weiter
    def send(self, command: str) -> str:
        words = re.findall(r"\w+", command.lower())
        if not words:
            return "(leerer Befehl)"
        output = self._game.do_command(words).strip()
        self._history.append({"input": command, "output": output})
        return output

    # Zeigt ob Spiel zuende ist
    @property
    def is_finished(self) -> bool:
        return self._game.is_finished

    # Gibt Zugzahl zurück
    @property
    def turns(self) -> int:
        return self._game.turns

    # Speichert Spielstand
    def save(self) -> str:
        r = self._game.random_generator
        self._game.random_state = r.getstate()
        del self._game.random_generator
        try:
            data = base64.b64encode(
                zlib.compress(pickle.dumps(self._game), 9)
            ).decode()
        finally:
            self._game.random_generator = r
            del self._game.random_state
        return data

    # Lädt Spielstand
    def load(self, data: str) -> str:
        game = pickle.loads(zlib.decompress(base64.b64decode(data)))
        game.random_generator = random.Random()
        game.random_generator.setstate(game.random_state)
        del game.random_state
        self._game = game
        output = game.output.strip()
        game.output = ""
        log.info("Spielstand geladen.")
        return output or "(Spielstand wiederhergestellt)"

    # Startet neues Spiel
    def reset(self) -> str:
        self._new_game()
        return self._history[0]["output"] if self._history else ""

    # Gibt letzten Spielkontext zurück für Sonnet-Übersetzung 
    # (serverseitiges Äquivalent zu clientHistory in MCP-Version)
    def context_summary(self) -> str:
        if not self._history:
            return "(noch keine Befehle ausgefuehrt)"
        recent = self._history[-5:]
        lines = []
        for h in recent:
            lines.append(f"  > {h['input']}")
            lines.append(f"    {h['output'][:120]}")
        return "\n".join(lines)


# Globale Spielinstanz (max eine Spielinstanz gleichzeitig)
GAME = CaveGame()

# Direkter Sonnet-API-Aufruf im Server (HTTP-Exklusiv)

_anthropic_client = None

def _get_client():
    global _anthropic_client
    if _anthropic_client is not None:
        return _anthropic_client
    try:
        import anthropic
        import httpx
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            log.warning("ANTHROPIC_API_KEY nicht gesetzt — nur Regelwerk aktiv.")
            return None
        http_client = httpx.Client(verify=False, timeout=30.0)
        _anthropic_client = anthropic.Anthropic(api_key=key, http_client=http_client)
        log.info("Anthropic Client initialisiert (SSL-Verifikation deaktiviert).")
        return _anthropic_client
    except ImportError as e:
        log.warning("Import fehlgeschlagen: %s", e)
        return None
    except Exception as e:
        log.warning("Client-Initialisierung fehlgeschlagen: %s", e)
        return None


# HTTP-Exklusiv: Serverseitige Eingabe-Übersetzung via Sonnet
def translate_with_ai(text: str, last_output: str = "") -> tuple[str, str, str]:
    client = _get_client()
    if client is None:
        return ("", text, "")

    t = text.strip().lower()

    # CC-Direktbefehl-Bypass
    CC_DIRECT = {"n","s","e","w","u","d","ne","nw","se","sw","back",
                 "look","l","inventory","inv","i","score","quit","help","info","brief","yes","no","y"}
    if t in CC_DIRECT:
        return ("", text, "")

    # Korrekte Zauberwörter
    MAGIC_WORDS = {"xyzzy", "plugh", "plover", "fee", "fie", "foe", "foo"}
    
    if t in MAGIC_WORDS:
        return (t, text, f"Zauberwort: '{t}'")

    # Berechnet Ähnlichkeit (0 = unähnlich, 1 = identisch)
    def _levenshtein_ratio(a, b):
        dp = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
        for i in range(len(a) + 1): dp[i][0] = i
        for j in range(len(b) + 1): dp[0][j] = j
        for i in range(1, len(a) + 1):
            for j in range(1, len(b) + 1):
                dp[i][j] = dp[i-1][j-1] if a[i-1] == b[j-1] else 1 + min(dp[i-1][j], dp[i][j-1], dp[i-1][j-1])
        dist = dp[len(a)][len(b)]
        max_len = max(len(a), len(b))
        return 1 - dist / max_len if max_len else 1

    for magic in MAGIC_WORDS:
        if t != magic and _levenshtein_ratio(t, magic) > 0.75:
            log.info("Falsch geschriebenes Zauberwort '%s' — nicht korrigieren", t)
            return (t, text, f"Zauberwort (falsch): '{t}'")

    system_prompt = (
        "Du bist ein Übersetzer für das Textadventure 'Colossal Cave Adventure' (1976).\n"
        "Deine einzige Aufgabe: Wandle die Benutzereingabe in einen gültigen CC-Spielbefehl um.\n\n"
        "WICHTIG: Wenn die Eingabe bereits ein gültiger CC-Befehl ist, gib ihn UNVERÄNDERT zurück.\n"
        "Beispiele: 'go cave', 'take lamp', 'n', 'look', 'inventory' → unverändert zurückgeben.\n\n"
        "REGELN:\n"
        "- Korrigiere Tippfehler und Umlaute (lammpe→lamp, Scüssel→keys, nemen→take)\n"
        # Fügt neue Befehlsinterpretationen hinzu
        "- 'light on', 'light an', 'licht an' → lamp on\n"
        "- 'light off', 'licht aus' → lamp off\n"
        # Beispiele zum Verständnis von Ja/Nein
        "- 'gerne', 'klar', 'logo', 'natürlich', 'ja bitte', 'mach das', 'jo', 'jap' → yes\n"
        "- 'nö', 'nee', 'noooo', 'auf keinen fall', 'lieber nicht', 'danke nein', 'nope' → no\n"
        "OBJEKTE: lamp, keys, bottle, water, oil, rod, cage, bird, door, pillow,\n"
        # Listet Objekte auf für korrekte Nennung seltener oder mehrdeutiger Begriffe
        "  snake, food, mirror, plant, axe, gold, diamonds, silver, coins, chest,\n"
        "  eggs, vase, emerald, pearl, rug, chain, batteries, trident, dragon,\n"
        "  troll, bear, grate, tablet, magazine, cave, building, stream, road\n"
    )

    context = f"Letzte Züge:\n{last_output}\n\n" if last_output else ""

    try:
        import anthropic
        # API-Aufruf serverseitig via Anthropic SDK
        response = client.messages.create(
            model="claude-sonnet-4-6",
            # Begrenzt Antwortlänge (da CC-Befehle max. 2 Wörter)
            max_tokens=20,
            system=system_prompt,
            messages=[{
                "role": "user",
                "content": f"{context}Spielereingabe: {text}"
            }]
        )
        result = response.content[0].text.strip().lower()
        log.info("Sonnet '%s' → '%s'", text, result)

        if not result or result.strip("?. ") == "":
            return ("", text, "")

        # Wortfilter: Begrenzt auf max. zwei englische Kleinbuchstaben-Wörter
        words = re.findall(r"[a-z]+", result)
        if not words:
            return ("", text, "")

        cc_cmd = " ".join(words[:2])
        return (cc_cmd, text, f"Sonnet: '{text}' → '{cc_cmd}'")

    # Fehlerbehandlung bei fehlgeschlagenem API-Aufruf
    except Exception as e:
        log.warning("Sonnet fehlgeschlagen: %s", e)
        return ("", text, "")


# Übersetzungslogik

# Raumbewegung
MOVE_COMMANDS = {"n","s","e","w","u","d","ne","nw","se","sw","back","go"}

# HTTP-Exklusiv: Serverseitige Mehrfachbefehl-Erkennung
def translate_multi(text: str, last_output: str = "") -> list:
    client = _get_client()
    if client is None:
        return []
    # Indikatoren für Mehrfachbefehle
    multi_indicators = ["und", "dann", "danach", "anschließend", "außerdem",
                        "zuerst", "zuletzt", "and", "then", "after", ",",
                        "auch", "sowie", "plus", "dazu", "additionally", "also"]
    if not any(ind in text.lower() for ind in multi_indicators):
        return []
    context = f"Letzte Spielausgabe:\n{last_output}\n\n" if last_output else ""
    try:
        import json as _json
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=150,
            system=(
                "Du bist ein Übersetzer für Colossal Cave Adventure.\n"
                "Teile die Eingabe in einzelne CC-Befehle auf.\n"
                "WICHTIG: 'take X, Y and Z' → [\"take X\", \"take Y\", \"take Z\"] — für jedes Objekt ein eigener take-Befehl!\n"
                "Antworte NUR mit einer JSON-Liste, z.B. [\"take food\", \"take water\", \"take keys\"].\n"
                "Jeder Befehl: 1-2 englische Wörter. Kein Text davor oder danach.\n"
                "Beispiele:\n"
                "  'nimm lampe und geh norden' → [\"take lamp\", \"n\"]\n"
                "  'take food, lamp and keys' → [\"take food\", \"take lamp\", \"take keys\"]\n"
                "  'nimm auch die flasche' → [\"take bottle\"]\n"
                "  'take lamp and also the food' → [\"take lamp\", \"take food\"]\n"
                "  'lampe nehmen, anzünden, umschauen' → [\"take lamp\", \"light lamp\", \"look\"]"
            ),
            messages=[{"role": "user", "content": f"{context}Eingabe: {text}"}]
        )
        cmds = _json.loads(response.content[0].text.strip())
        if not isinstance(cmds, list):
            return []
        valid = []
        for cmd in cmds:
            words = re.findall(r"[a-z]+", str(cmd).lower())
            if words:
                valid.append(" ".join(words[:2]))
        return valid if len(valid) > 1 else []
    except Exception as e:
        log.warning("Sonnet multi fehlgeschlagen: %s", e)
        return []

# Verarbeitet CC-Befehlsliste und führt Befehle nacheinander aus
def execute_multi(cmds: list) -> list:
    results = []
    moves = 0
    for cmd in cmds:
        first_word = cmd.split()[0] if cmd.split() else ""
        # Max. eine Raumbewegung
        if first_word in MOVE_COMMANDS:
            if moves >= 1:
                log.info("Multi: '%s' übersprungen (max. 1 Bewegung)", cmd)
                break
            moves += 1
        output = GAME.send(cmd)
        results.append({"cmd": cmd, "output": output})
        if GAME.is_finished:
            break
    return results

# HTTP-Exklusiv: Bekannte CC-Verben für Regelwerk (nur zu Testzwecken)
CC_VERBS = {
    "nehmen","nimm","holen","aufheben","mitnehmen","take","get","carry","pick",
    "legen","ablegen","fallen lassen","drop","leave","discard",
    "gehen","bewegen","move","go","walk","run",
    "norden","sueden","osten","westen","oben","unten","rauf","runter",
    "north","south","east","west","up","down","ne","nw","se","sw",
    "n","s","e","w","u","d",
    "umschauen","schauen","look","examine","describe",
    "inventar","inventory","inven","trage","was habe ich",
    "oeffnen","open","unlock","schliessen","close","lock",
    "angreifen","attack","kill","fight","hit",
    "essen","eat","trinken","drink",
    "light","on","off",
    "punkte","score","zuege","turns",
    "aufhoeren","beenden","quit","ende",
    "hilfe","help","info",
    "werfen","throw","toss",
    "lesen","read",
    "fuettern","feed",
    "wellen","wave",
    "sprechen","say",
    "brief","kurz",
    "zurueck","back",
}

# HTTP-Exklusiv: Ja/Nein-Mapping für Regelwerk (nur zu Testzwecken)
YESNO_MAP = {
    # Ja
    "ja": "yes", "j": "yes", "jа": "yes", "jep": "yes", "jap": "yes",
    "jo": "yes", "jepp": "yes", "jawohl": "yes", "jaaa": "yes",
    "gerne": "yes", "klar": "yes", "logo": "yes", "natuerlich": "yes",
    "natürlich": "yes", "sicher": "yes", "ok": "yes", "okay": "yes",
    "bitte": "yes", "ja bitte": "yes", "gerne doch": "yes",
    "auf jeden fall": "yes", "unbedingt": "yes", "selbstverstaendlich": "yes",
    "selbstverständlich": "yes", "stimmt": "yes", "richtig": "yes",
    "genau": "yes", "absolut": "yes", "definitiv": "yes",
    "ja klar": "yes", "ja natuerlich": "yes", "ja natürlich": "yes",
    "ja gerne": "yes", "ja bitte ja": "yes", "mach das": "yes",
    "yep": "yes", "yeah": "yes", "yap": "yes",
    # Nein
    "nein": "no", "n": "n", "noe": "no", "nö": "no", "ne": "no",
    "nope": "no", "niemals": "no", "nie": "no", "keinesfalls": "no",
    "auf keinen fall": "no", "auf gar keinen fall": "no",
    "nein danke": "no", "lieber nicht": "no", "nein bitte nicht": "no",
    "danke nein": "no", "verzichte": "no", "lass es": "no",
    "nee": "no", "nein nein": "no",
}

# HTTP-Exklusiv: Richtungs-Mapping für Regelwerk (nur zu Testzwecken)
DIRECTION_MAP = {
    "norden": "n", "nach norden": "n", "nordwaerts": "n",
    "sueden": "s", "nach sueden": "s", "suedwaerts": "s",
    "osten": "e", "nach osten": "e", "ostwaerts": "e",
    "westen": "w", "nach westen": "w", "westwaerts": "w",
    "nordosten": "ne", "nordwesten": "nw",
    "suedosten": "se", "suedwesten": "sw",
    "oben": "u", "hoch": "u", "rauf": "u", "hinauf": "u", "aufwaerts": "u",
    "unten": "d", "runter": "d", "hinunter": "d", "abwaerts": "d",
    "links": None,   # CC kennt kein links
    "rechts": None,  # CC kennt kein rechts
    "vorwaerts": None,
    "rueckwaerts": "back",
    "zurueck": "back",
}

# HTTP-Exklusiv: Verben-Mapping für Regelwerk (nur zu Testzwecken)
VERB_MAP = {
    "nimm": "take", "nehme": "take", "nehmen": "take",
    "aufheben": "take", "mitnehmen": "take", "holen": "take",
    "lass fallen": "drop", "lege": "drop", "ablegen": "drop",
    "wirf weg": "drop", "fallen lassen": "drop",
    "schau": "look", "schaue": "look", "umschauen": "look",
    "betrachte": "examine", "untersuche": "examine",
    "inventar": "inventory", "was trage ich": "inventory",
    "was habe ich dabei": "inventory", "was habe ich": "inventory",
    "oeffne": "open", "aufmachen": "open",
    "schliesse": "close", "zumachen": "close",
    "entsperre": "unlock", "aufschliessen": "unlock",
    "verschliesse": "lock",
    "greife an": "attack", "angreifen": "attack", "toete": "kill",
    "esse": "eat", "trinke": "drink",
    "zuende an": "light", "mache an": "on",
    "mache aus": "off", "loesche": "off",
    "lies": "read", "lesen": "read",
    "wirf": "throw", "schmeisse": "throw",
    "sage": "say", "sprich": "say",
    "fuettere": "feed",
    "punkte": "score", "punktestand": "score",
    "zuege": "score",
    "aufhoeren": "quit", "beenden": "quit", "ende": "quit",
    "hilfe": "help", "info": "info",
    "kurz": "brief",
    "zurueck": "back",
    "fuell": "fill", "befuelle": "fill",
    "brich": "break", "zerbreche": "break",
    "zerstoe": "break",
    "winke": "wave", "schwinge": "wave",
    "schiesse": "blast", "explodiere": "blast",
}

# HTTP-Exklusiv: Objekt-Mapping für Regelwerk (nur zu Testzwecken)
OBJECT_MAP = {
    "lampe": "lamp", "laterne": "lamp", "licht": "lamp",
    "schluessel": "keys", "schlüssel": "keys",
    "flasche": "bottle", "wasserflasche": "bottle",
    "wasser": "water",
    "oel": "oil", "öl": "oil",
    "stab": "rod", "schwarzer stab": "rod",
    "kaefig": "cage", "koerbchen": "cage",
    "vogel": "bird", "kleiner vogel": "bird",
    "schlange": "snake",
    "drache": "dragon",
    "troll": "troll",
    "baer": "bear",
    "gitter": "grate",
    "tuer": "door",
    "spiegel": "mirror",
    "kissen": "pillow",
    "tablette": "tablet", "tafel": "tablet",
    "magazin": "magazine", "zeitschrift": "magazine",
    "muenzen": "coins", "muenze": "coins",
    "gold": "gold", "goldnugget": "gold",
    "diamanten": "diamonds", "diamant": "diamonds",
    "silber": "silver",
    "schmuck": "jewelry",
    "schatztruhe": "chest", "truhe": "chest",
    "eier": "eggs", "goldene eier": "eggs",
    "dreizack": "trident",
    "vase": "vase",
    "smaragd": "emerald",
    "platin": "platinum", "pyramide": "platinum",
    "perle": "pearl",
    "teppich": "rug",
    "gewoerzе": "spices", "gewuerze": "spices",
    "kette": "chain",
    "batterien": "batteries",
    "nahrung": "food", "essen": "food", "rationen": "food",
    "axt": "axe",
    "pflanze": "plant", "bohnenranke": "plant",
    "maschine": "machine", "automat": "machine",
}

# HTTP-Exklusiv: Regelbasierte Übersetzung ohne KI (nur zu Testzwecken)
def translate_natural_to_cc(text: str) -> tuple[str, str]:
    
    t = text.lower().strip()
    t = t.rstrip("?!.")

    # Korrekte Zauberwörter
    _MAGIC = {"xyzzy", "plugh", "plover", "fee", "fie", "foe", "foo"}
    if t in _MAGIC:
        return (t, f"Zauberwort: '{t}'")

    # 0. Ja/Nein zuerst prüfen
    if t in YESNO_MAP:
        cc = YESNO_MAP[t]
        return (cc, f"Ja/Nein: '{text}' → '{cc}'")

    # 1. Direkte Richtung?
    for de, cc in DIRECTION_MAP.items():
        if t == de or t == f"geh {de}" or t == f"gehe {de}" or t == f"nach {de.split()[-1]}":
            if cc is None:
                return ("", f"CC kennt '{de}' nicht — nur Himmelsrichtungen: n/s/e/w/ne/nw/se/sw/u/d")
            return (cc, f"Richtung: '{text}' → '{cc}'")

    # 2. Verb + Objekt kombiniert?
    best_verb = ""
    best_obj = ""

    for de_verb, cc_verb in VERB_MAP.items():
        if de_verb in t:
            best_verb = cc_verb
            t_rest = t.replace(de_verb, "").strip()
            for de_obj, cc_obj in OBJECT_MAP.items():
                if de_obj in t_rest:
                    best_obj = cc_obj
                    break
            break

    # Falls nur Objekt erkannt (kein Verb)
    if not best_verb:
        for de_obj, cc_obj in OBJECT_MAP.items():
            if de_obj in t:
                best_obj = cc_obj
                break

    if best_verb and best_obj:
        cmd = f"{best_verb} {best_obj}"
        return (cmd, f"'{text}' → '{cmd}'")
    if best_verb:
        return (best_verb, f"'{text}' → '{best_verb}'")

    # 3. CC-Direktbefehl-Bypass
    words = re.findall(r"\w+", t)
    if words and words[0] in CC_VERBS:
        return (" ".join(words[:2]), f"Bereits CC-Befehl: '{text}'")

    # 4. Kein Match (Sonnet übernimmt)
    return ("", f"Nicht automatisch uebersetzt: '{text}'")


# MCP Server:  HTTP-Exklusiv: Nutzt MCP SDK statt FastMCP
server = Server("colossal-cave")

# Tool-Registrierung und Tool-Ausführung für Claude Desktop
# Wird nur genutzt wenn Claude Desktop direkt mit dem Server interagiert (Entwicklung).
# Für die Probandenstudie wird ausschließlich do_POST() über die HTML-Datei genutzt.
# Auskommentiert da nicht Teil des eigentlichen Spielpfads.
# # Tool-Registrierung für MCP-Protokoll (HTTP-Exklusiv: via MCP SDK statt @mcp.tool() Decorator)
# # Description wird von Claude Desktop genutzt um zu verstehen wann und wie das Tool aufzurufen wird
# @server.list_tools()
# async def list_tools() -> list[types.Tool]:
#     return [
#         # Führt bereits übersetzten CC-Befehl aus und gibt Spielantwort zurück
#         types.Tool(
#             name="play",
#             description=(
#                 "Spiele Colossal Cave Adventure mit natuerlicher Sprache. "
#                 "Du kannst Befehle auf Deutsch oder Englisch eingeben. "
#                 "Der Server uebersetzt sie automatisch in die Spielsprache. "
#                 "Beispiele: 'Nimm die Lampe', 'Geh nach Norden', "
#                 "'Was habe ich dabei?', 'Schau dich um', 'Oeffne das Gitter'."
#             ),
#             inputSchema={
#                 "type": "object",
#                 "properties": {
#                     "command": {
#                         "type": "string",
#                         "description": "Dein Spielbefehl auf Deutsch oder Englisch"
#                     }
#                 },
#                 "required": ["command"]
#             }
#         ),
#         types.Tool(
#             name="save_game",
#             description="Speichert den aktuellen Spielstand als Base64-String.",
#             inputSchema={
#                 "type": "object",
#                 "properties": {}
#             }
#         ),
#         types.Tool(
#             name="load_game",
#             description="Laedt einen gespeicherten Spielstand.",
#             inputSchema={
#                 "type": "object",
#                 "properties": {
#                     "save_data": {
#                         "type": "string",
#                         "description": "Base64-kodierter Spielstand"
#                     }
#                 },
#                 "required": ["save_data"]
#             }
#         ),
#         types.Tool(
#             name="new_game",
#             description="Startet ein komplett neues Spiel (aktueller Fortschritt geht verloren).",
#             inputSchema={
#                 "type": "object",
#                 "properties": {}
#             }
#         ),
#     ]
#
#
# @server.call_tool()
# async def call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
#
#     # Führt CC-Befehl aus (HTTP-Exklusiv: Übersetzung serverseitig)
#     if name == "play":
#         if GAME.is_finished:
#             return [types.TextContent(type="text", text=(
#                 "Das Spiel ist beendet. Starte ein neues mit dem Tool 'new_game'."
#             ))]
#
#         raw = arguments.get("command", "").strip()
#         if not raw:
#             return [types.TextContent(type="text", text="Bitte gib einen Befehl ein.")]
#
#         # HTTP-Exklusiv: Regelwerk-Bypass vor Sonnet-Aufruf (nur wenn use_rules aktiv)
#         cc_cmd, explanation = translate_natural_to_cc(raw)
#         corrected = raw
#         ai_explanation = explanation
#
#         # Sonnet-Fallback
#         if not cc_cmd:
#             cc_cmd, corrected, ai_explanation = translate_with_ai(raw, last_output=last_out)
#
#         # Letzter Fallback: direkt weiterleiten
#         if not cc_cmd:
#             cc_cmd = raw
#             ai_explanation = f"Direkt weitergeleitet: '{raw}'"
#
#         log.info("play: '%s' → '%s'", raw, cc_cmd)
#         output = GAME.send(cc_cmd)
#         # Deutsche Übersetzung
#         if lang == "de":
#             output = _de.translate(output, client=_get_client())
#
#         lines = []
#         if corrected.lower() != raw.lower():
#             lines.append(f"**Eingabe:** {raw}  →  {corrected}")
#         else:
#             lines.append(f"**Befehl:** {raw}")
#         lines.append(f"**CC-Befehl:** `{cc_cmd}`")
#         lines.append("─" * 40)
#         lines.append(output)
#         result = "\n".join(lines)
#
#         if GAME.is_finished:
#             result += "\n\n*Das Spiel ist beendet.*"
#
#         return [types.TextContent(type="text", text=result)]
#
#     elif name == "save_game":
#         data = GAME.save()
#         return [types.TextContent(type="text", text=(
#             f"Spielstand gespeichert ({len(data)} Zeichen).\n\n"
#             f"```\n{data}\n```\n\n"
#             f"Kopiere diesen String, um ihn spaeter mit 'load_game' wiederherzustellen."
#         ))]
#
#     elif name == "load_game":
#         data = arguments.get("save_data", "").strip()
#         if not data:
#             return [types.TextContent(type="text", text="Kein Spielstand-String angegeben.")]
#         try:
#             output = GAME.load(data)
#             return [types.TextContent(type="text", text=f"Spielstand geladen!\n\n{output}")]
#         except Exception as e:
#             return [types.TextContent(type="text", text=f"Fehler beim Laden: {e}")]
#
#     elif name == "new_game":
#         output = GAME.reset()
#         return [types.TextContent(type="text", text=f"Neues Spiel gestartet!\n\n{output}")]
#
#     else:
#         return [types.TextContent(type="text", text=f"Unbekanntes Tool: {name}")]
#
#
# HTTP REST API (HTTP-Exklusiv)
HTTP_PORT = 8765

# HTTP-Exklusiv: Verarbeitet HTTP-Anfragen der HTML-Datei
class CaveHTTPHandler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        log.debug("HTTP %s", format % args)

    # Sendet JSON-Antwort mit CORS-Headern
    def _send_json(self, obj: dict, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, ngrok-skip-browser-warning")
        self.send_header("ngrok-skip-browser-warning", "true")
        self.end_headers()
        self.wfile.write(body)

    # Liest JSON-Body aus HTTP-Request  
    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    # Beantwortet CORS-Preflight-Anfragen
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, ngrok-skip-browser-warning")
        self.end_headers()

    # Verarbeitet GET-Anfragen
    def do_GET(self):
        if self.path == "/status":
            self._send_json({
                "turns": GAME.turns,
                "finished": GAME.is_finished,
            })
        elif self.path == "/ngrok-url":  # HTTP-Exklusiv: Gibt Ngrok-URL zurück
            try:
                import urllib.request
                with urllib.request.urlopen("http://127.0.0.1:4040/api/tunnels", timeout=2) as resp:
                    data = json.loads(resp.read())
                tunnels = data.get("tunnels", [])
                url = next(
                    (t["public_url"] for t in tunnels if t["public_url"].startswith("https")),
                    tunnels[0]["public_url"] if tunnels else None
                )
                self._send_json({"url": url})
            except Exception:
                self._send_json({"url": None})
        else:
            self._send_json({"error": "Not found"}, 404)

    # Verarbeitet POST-Anfragen
    def do_POST(self):
        try:
            body = self._read_json()
        except Exception as e:
            self._send_json({"error": f"JSON parse error: {e}"}, 400)
            return

        if self.path == "/command":
            cmd = body.get("command", "").strip()
            if not cmd:
                self._send_json({"error": "command fehlt"}, 400)
                return
            if GAME.is_finished:
                self._send_json({"output": "Spiel beendet. /new aufrufen.", "finished": True})
                return

            # Einstellungen aus Request
            lang      = body.get("lang", "en")         # "de" | "en"
            use_api   = body.get("use_api", True)      # Sonnet für Eingabe ein/aus
            use_rules = body.get("use_rules", True)    # Regelwerk ein/aus

            last_out = GAME._history[-1]["output"] if GAME._history else ""

            # Sicherer Kontext: letzte 2 Züge, begrenzte Länge (verhindert NetworkError)
            recent = GAME._history[-2:] if GAME._history else []
            context_lines = []
            for h in recent:
                if h["input"]:
                    context_lines.append(f"> {h['input'][:50]}")
                if h["output"]:
                    context_lines.append(h["output"][:150])
            last_out = "\n".join(context_lines) if context_lines else last_out
            cc_cmd = ""
            corrected = cmd
            ai_explanation = ""

            # Prüft Mehrfachbefehle
            multi_cmds = []
            if use_api:
                multi_cmds = translate_multi(cmd, last_output=last_out)

            if multi_cmds:
                results = execute_multi(multi_cmds)
                output = "\n".join(r["output"] for r in results if r["output"])
                cc_cmd = " → ".join(r["cmd"] for r in results)
                ai_explanation = f"Sonnet: Multi {multi_cmds}"
                log.info("HTTP multi: '%s' → %s", cmd, multi_cmds)
            else:
                # Regelwerk (Nur zu Testzwecken)
                if use_rules:
                    cc_cmd, ai_explanation = translate_natural_to_cc(cmd)
                    corrected = cmd

                # Sonnet (nur wenn Regelwerk keinen Match oder deaktiviert)
                if not cc_cmd and use_api:
                    cc_cmd, corrected, ai_explanation = translate_with_ai(cmd, last_output=last_out)

                # Letzter Fallback
                if not cc_cmd:
                    cc_cmd = cmd
                    corrected = cmd

                output = GAME.send(cc_cmd)

            # Ausgabe-Übersetzung
            if lang == "de":
                should_translate = True
            elif lang == "en":
                should_translate = False
            else:
                should_translate = False

            if should_translate:
                output = _de.translate(output, client=_get_client())

            log.info("HTTP play: '%s' → '%s'", cmd, cc_cmd)
            self._send_json({
                "output": output,
                "cc_command": cc_cmd,
                "corrected": corrected if corrected.lower() != cmd.lower() else None,
                "explanation": ai_explanation,
                "finished": GAME.is_finished,
                "turns": GAME.turns,
            })

        elif self.path == "/save":
            data = GAME.save()
            self._send_json({"data": data})

        elif self.path == "/load":
            data = body.get("data", "").strip()
            if not data:
                self._send_json({"error": "data fehlt"}, 400)
                return
            try:
                output = GAME.load(data)
                self._send_json({"output": output})
            except Exception as e:
                self._send_json({"error": str(e)}, 400)

        elif self.path == "/new":
            output = GAME.reset()
            # Default: Englisch. Nur übersetzen wenn explizit Deutsch gewünscht.
            req_lang = body.get("lang", "en") if isinstance(body, dict) else "en"
            if req_lang == "de":
                output = _de.translate(output, client=_get_client())
            self._send_json({"output": output})

        else:
            self._send_json({"error": "Not found"}, 404)


# HTTP-Exklusiv: Startet HTTP-Server in eigenem Thread neben dem MCP-Server
def _start_http_server():
    httpd = HTTPServer(("localhost", HTTP_PORT), CaveHTTPHandler)
    log.info("HTTP API gestartet auf http://localhost:%d", HTTP_PORT)
    httpd.serve_forever()


# Main
async def main():
    # Startnachricht ins Spiel ausgeben
    start_output = GAME._game.output.strip()
    GAME._game.output = ""
    log.info("Spiel bereit. Startnachricht: %s", start_output[:80])

    # HTTP Server in eigenem Thread starten (teilt dieselbe GAME-Instanz)
    http_thread = threading.Thread(target=_start_http_server, daemon=True)
    http_thread.start()

    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options()
        )


if __name__ == "__main__":
    asyncio.run(main())
