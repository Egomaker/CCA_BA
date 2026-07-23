#!/usr/bin/env python3

# MCP Server für Colossal Cave Adventure
# Führt lediglich bereits fertige CC-Befehle aus und enthält keine KI-Übersetzungslogik

# Verwendet adventure 1.7 — Python-Portierung von Colossal Cave Adventure
# Copyright 2010–2015 Brandon Rhodes
# Lizenz: Apache License 2.0 — https://www.apache.org/licenses/LICENSE-2.0
# Quelle: https://pypi.org/project/adventure/

import os
import sys
import re
import json
import base64
import zlib
import pickle
import random
import logging
from pathlib import Path

logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                    format="[mcp-server] %(levelname)s %(message)s")
log = logging.getLogger("mcp-server")

# Pfadermittlung der Spielengine von CCA
def _find_adventure_path() -> Path:
    env = os.environ.get("ADVENTURE_PATH")
    if env:
        p = Path(env)
        if (p / "adventure" / "game.py").exists():
            return p
        if (p / "game.py").exists():
            return p.parent
    here = Path(__file__).parent
    for candidate in [here, here / "adventure-1.7"]:
        if (candidate / "adventure" / "game.py").exists():
            return candidate
    raise FileNotFoundError(
        "adventure-1.7 nicht gefunden. Setze die Umgebungsvariable ADVENTURE_PATH."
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
    log.info("Ausgabe-Übersetzungsmodul geladen.")
except ImportError:
    log.warning("translator.py nicht gefunden — nur Englisch.")
    class _de:
        @staticmethod
        def translate(text, client=None):
            return text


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
        # Zusatz (nicht in BA dargestellt): Überspringt englischen Anleitungsteil über Eingabeeinschränkungen
        _KEEP = "SOMEWHERE NEARBY IS COLOSSAL CAVE"
        _CUT  = "DIRECT ME WITH COMMANDS"
        _KEEP2 = "(SHOULD YOU GET STUCK"
        _CUT2 = "YOU ARE STANDING AT"
        if _KEEP in output and _CUT in output:
            before_cut = output[:output.index(_CUT)].strip()
            rest = output[output.index(_CUT):]
            keep2_part = ""
            if _KEEP2 in rest:
                keep2_part = rest[rest.index(_KEEP2):]
                if _CUT2 in keep2_part:
                    keep2_part = keep2_part[:keep2_part.index(_CUT2)].strip()
                    room = rest[rest.index(_CUT2):]
                    output = before_cut + "\n" + keep2_part + "\n" + room
                else:
                    output = before_cut + "\n" + keep2_part
            else:
                output = before_cut
            output = output.strip()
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

# Globale Spielinstanz (max eine Spielinstanz gleichzeitig)
GAME = CaveGame()

# MCP Server mithilfe von FastMCP (SSE-Transport)
from mcp.server.fastmcp import FastMCP  # noqa: E402

PORT = int(os.environ.get("MCP_PORT", "8766"))
mcp = FastMCP("colossal-cave", host="0.0.0.0", port=PORT)


# Führt bereits übersetzten CC-Befehl aus und gibt Spielantwort zurück
@mcp.tool()
def play(command: str, lang: str = "en") -> dict:
    if GAME.is_finished:
        return {"output": "Spiel beendet. Neues Spiel mit 'new_game' starten.",
                "finished": True, "turns": GAME.turns}

    output = GAME.send(command)

    #Deutsche Übersetzung
    if lang == "de":
        output = _de.translate(output, client=None)

    #Logging
    log.info("play: '%s' -> turns=%d", command, GAME.turns)

    #Dictionary für Browser zum Aktualisieren der Benutzeroberfläche
    return {
        "output": output,
        "finished": GAME.is_finished,
        "turns": GAME.turns,
    }

# Startet neues Spiel
@mcp.tool()
def new_game() -> dict:
    output = GAME.reset()
    return {"output": output, "turns": 0}

# Speichert Spielstand
@mcp.tool()
def save_game() -> dict:
    return {"data": GAME.save()}

# Lädt Spielstand
@mcp.tool()
def load_game(data: str) -> dict:
    output = GAME.load(data)
    return {"output": output, "turns": GAME.turns}

#Gibt Spielstatus zurück
@mcp.tool()
def status() -> dict:
    return {"turns": GAME.turns, "finished": GAME.is_finished}

# Bei direktem Start ausgeführt
if __name__ == "__main__":
    log.info("Starte MCP-Server (SSE) auf Port %d ...", PORT)
    log.info("Browser-Verbindung unter: http://localhost:%d/sse", PORT)
    log.info("HTML-Spieloberflaeche unter: http://localhost:%d/", PORT)

    import uvicorn
    from starlette.middleware.cors import CORSMiddleware
    from starlette.responses import FileResponse, Response
    from starlette.routing import Route


    # Liefert HTML über Server
    async def serve_html(request):
        html_path = Path(__file__).parent / "mcp_client.html"
        if html_path.exists():
            return FileResponse(html_path, media_type="text/html")
        return Response("mcp_client.html nicht gefunden", status_code=404)

    # SSE durch FastMCP
    app = mcp.sse_app()
   
    # HTML-Route hinzufügen
    app.router.routes.insert(0, Route("/", serve_html))

    # CORS-Middleware (Verbindungen beliebiger Ursprünge)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    #Startet Server
    uvicorn.run(app, host="0.0.0.0", port=PORT)
