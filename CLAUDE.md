# CLAUDE.md — dj-bot

Opvolger van SinusBot voor de TeamSpeak-server van de eigenaar (**TeamSpeak 6**; adres staat in `.env`).
Bot heet op TS standaard **Huis DJ Johan** (instelbaar via `BOT_NICKNAME`), wake word **"Hé Johan"**.
Repo: `github.com/Bananenbaas/dj-bot` — **publiek**: nooit UUID's, nicknames, wachtwoorden of de
bot-identiteit committen.

## Doel

- Wat SinusBot nu doet vervangen: WelcomeTTS (welkomsttekst per client-UUID), scripts voor stille
  momenten (RandomTTS, random-sounds, Claude_Goodbye_Message, …), sticky channel, volume.
- AI: "Hé Johan" → spraak-naar-tekst → LLM (Gemini gratis tier eerst, provider selecteerbaar) →
  TTS (mannenstem, gratis) → terugpraten in het kanaal.
- Web-GUI voor scripts/addons en providers, zoals SinusBot.
- Draait op Unraid (Docker), moet ook op een andere host met Docker/Podman draaien.
- Later eventueel Discord: platform zit achter een connector, de core is platform-agnostisch.

## Architectuur

```
connector-ts/   officiële TS3-client 3.6.2 headless (Xvfb) + eigen C-plugin "bridge"
                (custom audio-device, TCP-bridge naar de core). Client wordt bij eerste start
                naar /data gedownload (niet in het image: licentie), alleen met TS3_ACCEPT_LICENSE=yes.
core/           Python 3.12: FastAPI + Jinja2 + HTMX (gevendord, geen CDN), SQLite, scripts, TTS
  djbot/bridge.py     async client voor het bridge-protocol
  djbot/runtime.py    Bot: TS-status (clients/kanalen), events → scripts, say/play/move
  djbot/audio.py      ffmpeg-decode/resample, volume, Player (streamt in realtime, 0,6 s vooruit)
  djbot/scripts/      Script-basis + Field-schema (GUI-formulieren worden hieruit gegenereerd)
  djbot/tts/          providers: piper (lokaal), google (onofficieel)
  djbot/sounds.py     upload: magic bytes → ffmpeg-decode → opgeslagen als 48 kHz mono WAV
  djbot/importer.py   SinusBot-import (instellingen + geluiden)
tools/          ontwikkeltools (bridge_probe.py)
.private/       huidige SinusBot-data van de eigenaar — NOOIT committen (in .gitignore)
```

### Bridge-protocol (connector ↔ core)

TCP, frames `[type:1][len:4 BE][payload]`. Eerste frame van de core is `0x00 AUTH` met
`DJBOT_BRIDGE_TOKEN` (min. 16 tekens; zonder token start de bridge niet — fail-safe).

| Type | Richting | Payload |
|---|---|---|
| `0x01` EVENT | plugin → core | JSON: `ready`, `status`, `move`, `text`, `talk`, `speaking`, `clients`, `channels`, `error` |
| `0x02` VOICE | plugin → core | `[clid:2 LE]` + PCM s16le 48 kHz mono (per spreker, gedecodeerd) |
| `0x10` COMMAND | core → plugin | tekst, velden met `\t`: `clients`, `channels`, `ready`, `move\t<cid>\t<pw>`, `chanmsg\t<tekst>`, `privmsg\t<clid>\t<tekst>`, `poke\t<clid>\t<tekst>`, `nick\t<naam>` |
| `0x11` AUDIO_OUT | core → plugin | PCM s16le 48 kHz mono; wordt in realtime (20 ms-frames) verzonden |
| `0x12` AUDIO_CLEAR | core → plugin | uitvoerbuffer legen (onderbreken) |

## Waarom de officiële TS3-client (en geen protocol-library)

- TS3AudioBot/TSLib en andere open-source libs verbinden niet met TS6 ("Invalid license block type 8").
- De officiële TS3-client ≥ 3.6 verbindt wél met TS6 — zo werkt SinusBot ook (gamer92000/sinusbot-docker).
- Fase 0 (30-11-2026) bewees: verbinden met de TS6-server, per-client audio ontvangen en audio
  verzenden (440 Hz-toon van bot A exact teruggemeten bij bot B).
- TS3-servers werken daarmee automatisch ook.

## Valkuilen (symptoom → oorzaak → fix)

- **Client blijft na "Initiating connection" hangen, geen UDP-pakket naar 9987** → de client
  probeert een ALSA-device te openen dat in de container niet bestaat → in `settings.db` de
  profielen `Capture/Default` en `Playback/Default` op `Mode=custom`, `Device=djbot` zetten
  (`connector-ts/seed-settings.sql`). Het custom device wordt in `ts3plugin_init` geregistreerd,
  dus vóór het verbinden.
- **`guiConnect` vanuit een eigen pthread: "Connect to server" en "Initiating connection",
  daarna niets** → Qt-timers hebben een event loop nodig op de aanroepende thread → verbinden
  via een `ts3server://`-URL als argument (wordt op de GUI-thread afgehandeld), net als SinusBot.
  `guiConnect` tijdens `ts3plugin_init` geeft `ERROR_currently_not_possible` (0x0704).
- **ts3server://-URL doet niets** → een modale dialoog (licentie of TS5-intro) blokkeert →
  `General.LastShownLicense=5`, `LastShownLicenseLang=en`, `SyncOverviewShown=1` vooraf zetten.
  Bij een nieuwe TS-licentieversie: `TS3_LICENSE_VERSION` ophogen.
- **`openCaptureDevice` geeft 0x0908 (`sound_handler_has_device`)** → het profiel heeft het
  device al geopend → eerst `getCurrentCaptureMode`/`DeviceName` controleren (`ensure_device`).
- **De client verbindt niet vanzelf opnieuw na een kick of serverherstart** → watchdog in de
  plugin: na `TS_RECONNECT_TIMEOUT` (standaard 60 s) zonder verbinding `_exit(1)`, waarna de
  container-restartpolicy een verse client start.
- **Nickname krijgt een "1" erachter** → de vorige sessie hangt nog (time-out) op de server.
  Verdwijnt na de time-out van de server.
- **Client-installatie in de entrypoint stopt zonder melding (container herstart steeds)** →
  `yes | ./ts3.run` met `set -o pipefail`: `yes` krijgt SIGPIPE (141) → `{ yes || true; } | …`.
- **Core resolvede `connector` naar een vreemd IP (10.0.99.9)** → een kale servicenaam kan via
  de DNS-zoekdomeinen van de host resolven als de container (nog) niet bestaat → unieke
  netwerkalias `djbot-connector`.
- **Script-handlers in de leeslus van de bridge** → een trage TTS-call blokkeert alle volgende
  events → `Bot._dispatch` start handlers als losse taak; de status wordt eerst synchroon bijgewerkt.
- **htmx swapt standaard geen 4xx/5xx-responses** → `responseHandling` in de `htmx-config`
  meta-tag (base.html) zodat foutmeldingen in `#flash` verschijnen. `includeIndicatorStyles:false`
  is nodig voor de CSP zonder `unsafe-inline`.
- **TS3 plugin-SDK-headers zijn © TeamSpeak** → niet vendoren; worden bij het bouwen gepind
  (commit-SHA) gedownload.

## Bewuste keuzes

- **Nieuwe TS-identiteit** (eigenaar akkoord, 30-11-2026): de SinusBot-identiteit wordt niet
  overgenomen. De identiteit staat in het connector-volume (`/data/home/.ts3client`) en blijft
  daardoor behouden bij updates.
- **Niet overgezet als script**: Sticky Channel (is het standaardkanaal geworden), AloneMode (alleen zinvol voor muziek), Volume Keeper (vervangen door
  volume-instellingen), Reconnect (watchdog), OKlib/command/sinusbot-commands (SinusBot-intern).
- **Standaardkanaal is een kerninstelling, geen script** (wens eigenaar): `home_channel`,
  `home_password` en `home_mode` (always/when_alone/never) in de settings-tabel, logica in
  `Bot.go_home`/`_keep_home`. `Bot._migrate` zet een oude `sticky`-scriptrij idempotent om.
  `TS_CHANNEL_ID` bepaalt alleen waar de client binnenkomt.
- **Volume**: 0-100, kwadratisch naar amplitude (`audio.volume_to_gain`). Andere schaal dan SinusBot.
- **Web-auth**: één beheerderswachtwoord (`ADMIN_PASSWORD`, leeg = GUI uit), stateless
  HMAC-sessiecookie (sleutel in `/data/session.key`), CSRF via Origin-check + SameSite=Strict,
  rate limit op de login.

## Volgende fasen

- Fase 2: wake word ("Hé Johan", openWakeWord) → Gemini (audio rechtstreeks) → TTS.
  VOICE-frames komen al per spreker binnen (`Bridge.on_voice`).
- Later: Discord-connector met hetzelfde bridge-protocol.

## Testen

- `tools/bridge_probe.py` voor de bridge (events, commando's, toon, opnemen per client).
- End-to-end: een tweede connector als "luisterbot" in een leeg kanaal neemt op wat de bot
  zegt (`record`), en een FFT of energieprofiel bevestigt de audio.
- Formulieren: per script GET → formulier terugposten → instellingen in de DB moeten exact
  gelijk blijven (roundtrip-test). Geluidenlijsten vergelijken als verzameling.
- Let op bij testen op de echte server: zet de scripts van de testbot uit. Welkom begroet
  bij elke join op de server, en een geïmporteerd standaardkanaal verplaatst de bot naar
  het kanaal van de echte gebruikers. Zet `home_channel` in de test-DB op een leeg kanaal.
- Vertrek na een harde stop van een client meldt de server pas na de time-out (~20 s).

## Debuggen van de headless client

`x11-apps` zit in het image voor screenshots van het virtuele scherm:
`docker exec <c> sh -c 'xwd -root -display :99 -silent > /tmp/s.xwd'` → `docker cp` → naar PNG
converteren (PIL). Zo zie je welke dialoog de client blokkeert.
