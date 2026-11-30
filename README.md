# dj-bot

Een TeamSpeak-bot met AI, opvolger van SinusBot. Hij verwelkomt mensen met een eigen tekst,
vult stille momenten op met berichten en geluiden, en straks luistert hij naar **"Hé Johan"**:
je stelt een vraag en de bot antwoordt gesproken in het kanaal.

> Status: **fase 1**. De connector (TeamSpeak 6/3) en de core met web-GUI, scripts, geluiden
> en lokale TTS werken. De AI-functie ("Hé Johan" → Gemini) volgt in fase 2.

## Onderdelen

| Map | Image | Wat |
|---|---|---|
| `connector-ts/` | `ghcr.io/bananenbaas/dj-bot-connector-ts` | Officiële TeamSpeak 3-client (headless) + bridge-plugin |
| `core/` | `ghcr.io/bananenbaas/dj-bot-core` | Web-GUI, scripts, geluiden, TTS (Piper) |
| `tools/` | — | Ontwikkeltools, o.a. `bridge_probe.py` |

## Installeren (Docker of Podman)

```bash
git clone https://github.com/Bananenbaas/dj-bot.git && cd dj-bot
cp .env.example .env        # vul TS_HOST, DJBOT_BRIDGE_TOKEN, ADMIN_PASSWORD in en TS3_ACCEPT_LICENSE=yes
docker compose pull         # of: docker compose build
docker compose up -d
```

De GUI staat daarna op `http://<host>:8080`. Bij de eerste start downloadt de connector de
TeamSpeak-client (±110 MB) en de core bij het eerste gebruik een stem (±60 MB).

Met Podman: `podman compose up -d` (of `podman-compose`). De containers draaien als uid 1000
en gebruiken named volumes, dus er zijn geen extra rechten nodig.

### Unraid

Gebruik de Compose Manager-plugin met de `docker-compose.yml` en `.env` uit deze repo. Je kunt
de images ook als losse containers toevoegen. Zet ze dan in hetzelfde custom netwerk, geef de
connector de netwerkalias `djbot-connector` (of zet `DJBOT_BRIDGE_HOST` op de containernaam)
en koppel `/data` van elke container aan een eigen appdata-map die van uid 1000 is.

## Overstappen van SinusBot

Instellingen en geluiden van de actieve SinusBot-scripts (Welcome TTS, Random Announcement,
Random Sounds, Shutdown Announcement, Follow Me) kun je importeren. Het kanaal uit Sticky Channel
wordt het standaardkanaal van de bot:

```bash
docker compose stop core
docker compose run --rm -v /pad/naar/sinusbot/data:/import:ro core python -m djbot.importer /import
docker compose start core
```

De import is herhaalbaar: opnieuw draaien overschrijft de scriptinstellingen. Controleer daarna
in de GUI welke scripts aan staan, en zet SinusBot uit om dubbele begroetingen te voorkomen.

Verschillen met SinusBot:

- Volumes werken op een andere schaal. Stel ze in via *Instellingen*.
- Een geluid dat twee keer in de Random Sounds-lijst stond, telt nu één keer mee.
- Een ongeldige sluitingstijd wordt bij import leeg gelaten (de importer meldt dat).
- *Willekeurige berichten* en *Willekeurige geluiden* hebben een nieuwe optie: "alleen als er
  iemand in het kanaal is". Na de import staat die uit, net als bij SinusBot.

## Configuratie (env)

| Variabele | Standaard | Betekenis |
|---|---|---|
| `TS_HOST` | — | TeamSpeak-server (verplicht) |
| `TS_PORT` | `9987` | Voice-poort |
| `TS_SERVER_PASSWORD` | leeg | Serverwachtwoord |
| `TS_CHANNEL_ID` / `TS_CHANNEL_PASSWORD` | leeg | Kanaal waarin de client binnenkomt. Het standaardkanaal stel je in de GUI in (*Instellingen → Kanaal*) |
| `BOT_NICKNAME` | `Huis DJ Johan` | Naam op TS (in de GUI te overschrijven) |
| `TS3_ACCEPT_LICENSE` | `no` | `yes` = de licentie van de TeamSpeak-client accepteren (verplicht) |
| `DJBOT_BRIDGE_TOKEN` | — | Gedeeld geheim tussen connector en core (min. 16 tekens) |
| `ADMIN_PASSWORD` | — | Wachtwoord van de web-GUI; leeg = GUI uit |
| `WEB_BIND` | `8080` | Hostpoort van de GUI |
| `WEB_SECURE_COOKIE` | `false` | `true` achter HTTPS |
| `TZ` | `Europe/Amsterdam` | Tijdzone voor o.a. het afsluitbericht |
| `TS_RECONNECT_TIMEOUT` | `60` | Seconden zonder verbinding voordat de client herstart |
| `TS3_LICENSE_VERSION` | `5` | Geaccepteerde licentieversie van de TS-client |

De bridge-poort (7600) wordt niet gepubliceerd; alleen de core kan erbij via het interne netwerk.

## Ontwikkelen

```bash
docker compose build
python tools/bridge_probe.py --port 7600 cmd channels   # alleen met een gepubliceerde bridge-poort
```

Zie `CLAUDE.md` voor de architectuur, het bridge-protocol en de bekende valkuilen.
