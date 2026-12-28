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
  djbot/scripts/      Script-basis + Field-schema (GUI-formulieren worden hieruit gegenereerd); builtin.py (SinusBot-
                      opvolgers), extra.py (timers, teams/willekeur, weer/wiki, Wist je dat, geplande berichten,
                      peilingen, statistieken). Een script kan `tools` (AI-functies), `commands()` (!help) en `claims_text`
                      (privébericht niet naar de AI-chat) hebben
  djbot/static/scripts-page.js   pagina Scripts: uitklapstand (localStorage), slotje, slepen/pijltjestoetsen →
                      POST /scripts/order (setting `script_order`; onbekende ids weg, nieuwe achteraan)
  djbot/info.py       Open-Meteo (geocoding + verwachting, 15 min cache) en Wikipedia (zoeken + samenvatting; `facts`:
                      sjabloon "Hoofdpagina - wist je dat <dag> <maand>" via action=parse, <li> met "..." en "?", 7 dagen cache)
  djbot/backup.py     dagelijkse back-up via de SQLite-backup-API → /data/backups (tmp + integrity_check + rename),
                      terugzetten in de lopende verbinding (Database.restore_from) na een veiligheidskopie
  djbot/tts/          providers: piper (lokaal), google (onofficieel), gemini (gemini_voice.py: voorleesmodel met de
                      Live-stemmen; opslag in /data/tts-cache op sha256(model, stem, tekst, stijl), LRU 500 bestanden/200 MB;
                      opslag gezocht over alle modellen in de rij). Rij `chain()`: gekozen model, dan de andere uit
                      `MODELS` (setting `tts_gemini_fallback`). 429 → alleen dat model een pauze (`limits`, duur uit
                      RetryInfo/QuotaFailure, `quota_pause`) en door naar het volgende; andere fout → 1 min alles. Logt
                      zelf (`log`, door Bot gezet). `Bot._gemini_voice` → bij elke fout Piper (`tts_voice`) als reserve.
                      `Bot.fill_window`/`fill_candidates`: nachtvulling van Willekeurige berichten (`night_fill`)
  tabel facts                weetjes die Johan kent; said_at = verteld (365 dagen, `_maintenance`). Script Facts: voorraad =
                             onverteld + bewaard met de Gemini-stem (`Bot.voice_cached`), 's nachts `Bot.prefill_voice` (max 40),
                             na vertellen `Bot.forget_voice`. `UNIQUE_SOURCES` (ai, facts): niet bewaren bij het zeggen
  tabel tts_usage            telling Gemini-stem per dag + soort (gemini/cached/local/fallback + fallback_<reden>), altijd
                             (los van het script Statistieken), 366 dagen (`_maintenance`); vroeger instelling `tts_gemini_usage`
                             (`Bot._migrate` zet die om)
  djbot/sounds.py     upload: magic bytes → ffmpeg-decode → opgeslagen als 48 kHz mono WAV
  djbot/importer.py   SinusBot-import (instellingen + geluiden)
  djbot/ai/stt.py         Vosk (vosk-model-small-nl-0.22, sha256-gepind) voor het wake word
  djbot/ai/listener.py    per spreker bufferen → uiting (talk-event / 0,8 s stilte) → 48→16 kHz →
                          transcriptie eerste 5 s → question / wake_only / stop / followup. Stop = `is_stop`: na weglaten
                          van wake word en stopwoordjes moet de hele zin uit stopzinnen bestaan (ook na "Hé Johan": een
                          vervolgvraag ≤ 3 s gaat daarvoor eerst door Vosk; langere direct naar Gemini)
  djbot/ai/gemini.py      REST generateContent (inlineData audio/wav, responseSchema)
  djbot/ai/live.py        gespreksmodus: Gemini Live via websocket (gemini-3.8-live), audio van één spreker
                          (route_voice/route_end in Listener), antwoord 24→48 kHz direct naar de bridge,
                          stilte aanvullen (pacer) + VAD van Gemini (ai_live_pause), lokale barge-in,
                          'interrupted' → clear_audio, tool 'onthoud', sluit na stilte (alleen als niemand aan de beurt is: `_awaiting` tot een beurt mét audio klaar is, max. `AWAIT_MAX_S`, en pas na `_playing_until`)/5 min. Stop: functie 'stop'
                          (Gemini) én `is_stop` op de inputTranscription van de lopende beurt (stopt zodra Gemini antwoordt,
                          anders na pauze + 0,6 s; meer woorden = geen stop); na een stop geen audio meer naar de bridge
  djbot/ai/assistant.py   limieten, gespreksgeheugen, privéchat (chat(): tekstmodel, geschiedenis per UID,
                          zonder wachttijd; Bot._private_chat bij text-mode 1 zonder '!'), prompt (personen als P1/P2 met uitspraak +
                          herinneringen; UID's nooit naar Google), 'remember' → memories, uitspreken
  tabellen people/memories   uitspraaknaam + binnenkomgeluid per UID (Bot.spoken_name), max 20 feiten p.p.
  tabel privacy              opt-out per UID (since, by_admin): `Bot.privacy` (set in het geheugen) → `Assistant._may_listen`
                             weigert hun stem (vóór Vosk), `_people` noemt hen niet, `Database.add_memory` weigert centraal
                             (geeft False). `!privacy` wordt in `Bot._privacy_command` afgehandeld vóór de scripts
                             (als losse taak). Aanzetten: Listener-state weg, gedeelde en privé-geschiedenis van die UID weg
                             (`Assistant.forget_person`; turns hebben daarvoor een uid), Live-gesprek met hen stopt. Een vraag
                             die al onderweg was, controleert opnieuw (`_on_detection`, `answer` na `_busy`, `Listener.arm`).
  tabel timers               herinneringen (uid, due in epoch ms), overleven een herstart
  tabellen stats_presence/stats_events   per dag + UID: seconden online/AFK (elke minuut bemonsterd) en tellers
                             (join/afk/wake/ai via Bot.stat, alleen als het script Statistieken aan staat)
tools/          ontwikkeltools (bridge_probe.py)
deploy/unraid/  templates/ (Unraid Add Container, netwerk `djbot`) en compose voor Unraid (alleen pull, bind mounts in /mnt/user/appdata/dj-bot, uid 1000, GUI op 8087)
.private/       huidige SinusBot-data van de eigenaar — NOOIT committen (in .gitignore)
```

### Bridge-protocol (connector ↔ core)

TCP, frames `[type:1][len:4 BE][payload]`. Eerste frame van de core is `0x00 AUTH` met
`DJBOT_BRIDGE_TOKEN` (min. 16 tekens; zonder token start de bridge niet — fail-safe).

| Type | Richting | Payload |
|---|---|---|
| `0x01` EVENT | plugin → core | JSON: `ready`, `status`, `move` (ook verplaatst/gekickt/geband door anderen), `visible` (client komt in/uit beeld door abonnement of eigen kanaalwissel; geen join), `update` (client-variabelen, o.a. `away`), `text`, `talk`, `speaking`, `clients`, `channels`, `server_error` (`action`, `target`, `msg`), `error` |
| `0x02` VOICE | plugin → core | `[clid:2 LE]` + PCM s16le 48 kHz mono (per spreker, gedecodeerd) |
| `0x10` COMMAND | core → plugin | tekst, velden met `\t`: `clients`, `channels`, `ready`, `subscribe[\t<cid>]` (alle kanalen of één), `move\t<cid>\t<pw>`, `moveclient\t<clid>\t<cid>\t<pw>`, `editchannel\t<cid>\t<name|description>\t<waarde>` (`\\n` = regeleinde), `away\t<0|1>\t<bericht>`, `chanmsg\t<tekst>`, `privmsg\t<clid>\t<tekst>`, `poke\t<clid>\t<tekst>`, `nick\t<naam>` |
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
- **"Maximum number of connections with the same identity exceeded" na een herstart** → de
  client werd hard gekild (runscript stuurde SIGTERM niet door), waardoor de oude sessie op de
  server bleef hangen tot de time-out → de entrypoint `exec`t de binary direct, en de plugin vangt
  SIGTERM af (semaphore → thread → `stopConnection` → `_exit`). De herstart duurt nu ~4 s.
- **Vosk met een beperkte grammatica (alleen "johan") als wake word** → het model drukt alles
  in de grammatica, met vals alarm bij 32 van 55 zinnen → volledige transcriptie en dan zoeken
  op het woord (24/24 herkend bij verstaanbare stemmen, vals alarm 2/55: "Joran"). Gemini's
  `addressed`-veld vangt de rest af.
- **Gemini HTTP 402 "prepayment credits are depleted"** → het Google-project achter de sleutel heeft
  billing met prepaid tegoed aan; dan geldt de gratis tier niet. Dit geldt voor het hele project
  en alle modellen → een sleutel uit een project zonder billing, of tegoed bijkopen. De GUI toont
  dit als "Laatste fout".
- **Oud SinusBot-Twitch-script werkte niet** → het gebruikte de Kraken-API (alleen een Client ID), die
  sinds 2022 uit is, en verwees naar een verwijderd kanaal → Helix met een app-token (client credentials).
- **Gemma 4 traag (12-22 s)** → standaard denkt het lang na → `thinkingConfig.thinkingLevel: "minimal"`
  (±1 s); `thinkingBudget` wordt door Gemma niet ondersteund.
- **Google Search grounding werkt niet gratis** (01-12-2026): Gemini 2.5 is "not available to new users", en
  voor Gemini 3+ is het zoekquotum 0. Voor actuele info alleen eigen tools (bijv. Open-Meteo, Wikipedia).
- **Geen serverfout bij een mislukt `requestClientMove`** → (1) zelfgekozen returnCode-strings worden
  genegeerd; maak ze met `ts3.createReturnCode(pluginID, …)` (pluginID uit `ts3plugin_registerPluginID`).
  (2) Rechtenfouten komen via `ts3plugin_onServerPermissionErrorEvent`, niet via `onServerErrorEvent`.
- **"build-done" terwijl de plugin niet compileerde** → een grep-filter in een pipe verbergt de exitcode
  van `docker build`; controleer `docker build` altijd met `if …; then`.
- **Live API antwoordt niet na de eerste zin** → `audioStreamEnd` sluit geen beurt af; de server-VAD
  herkent het einde aan stilte, en TeamSpeak stuurt geen stilte → stilte aanvullen.
- **Gesprek hapert: Johan antwoordt op een halve vraag, en na onderbreken loopt het stroef** (01-12-2026) →
  (1) na elke talk-stop 1 s nullen sturen beëindigde de beurt al bij een adempauze; (2) Gemini genereert
  sneller dan realtime, dus na het genereren komt er geen `interrupted` meer als je erdoorheen praat →
  (1) `_pacer` vult elke 100 ms stilte aan zoals een echte microfoon en Gemini beslist met
  `silenceDurationMs` (instelling `ai_live_pause`, standaard 800); (2) lokale barge-in: na 0,3 s spraak van
  de gesprekspartner terwijl Johan nog speelt → `clear_audio`, en de rest van een nog lopende beurt weggooien
  (`_discard` tot `interrupted`/`turnComplete`). Getest met `live_flow_test`-scenario's (pauze, erdoorheen).
- **Live: `[SSL: TLSV1_ALERT_INTERNAL_ERROR]` bij het verbinden** → kortstondige fout bij Google → één
  herkansing als het verbinden vóór `setupComplete` mislukt.
- **Live API met `responseModalities: TEXT`** → 1007 "not supported" bij gemini-3.8-live (alleen audio).
  Een eigen stem (Piper) kan dus alleen via de output-transcriptie.
- **Testen met bridge_probe: spreken en opnemen in twee processen tegelijk** → de bridge accepteert maar
  één verbinding, dus het tweede proces wacht tot het eerste klaar is → één verbinding voor spreken en
  luisteren (converse-script).
- **Uitklapblok (`<details>`) zonder pijltje** → `display:flex` op `summary` verbergt de marker →
  summary niet als flex stylen.
- **Na "Hé Johan" pikte de vervolgvraag gelach of ruis op** → Gemini gaf `heard` leeg terug maar
  antwoordde toch → bij lege `heard` niet antwoorden en opnieuw luisteren (`Listener.arm`).
- **Grote Flash-modellen (3.5/3.7/3.8, flash-latest) gaven op de gratis tier 503 "high demand" of
  time-outs (30-11-2026)** → standaard `gemini-flash-lite-latest` met een reservemodel
  (`gemini.retryable`: 429/5xx/time-out) en een time-out van 12 s.
- **Reservemodel gelijk aan het hoofdmodel** → `gemini-flash-lite-latest` is een alias van
  3.5 Flash Lite (dat bleek uit het verbruik in AI Studio), dus de reserve 3.5 Flash Lite gebruikte hetzelfde
  quotum → standaardreserve `gemini-3.1-flash-lite`, met een eigen quotum. Gratis tier op 30-11-2026:
  Lite-modellen 15 per minuut / 500 per dag, 3.8 Flash 5 per minuut / 20 per dag.
- **Wake word werkt goed op testzinnen, maar slecht op echte TS-spraak van sommige mensen** (30-11-2026,
  eigenaar: "euro die de lul", "club vloer leesbril praten"; ook een afgekapt begin bij spraakactivatie)
  → eerst echte gegevens verzamelen met de diagnose per UID (AI-pagina), daarna gericht varianten toevoegen.
  **Whisper (faster-whisper base/small) is geprobeerd en verworpen**: op de testset slechter dan Vosk
  (83–85 % tegen 92 % herkend, 7–8 tegen 2 keer vals alarm; met de hotword-bias maakt het van "Joran" en
  "Johanna" juist "Johan") en veel zwaarder. Code staat in `git stash` ("whisper-experiment").
- **Deze Claude-sessie draait in een VM op de NAS van de eigenaar** → zware tests (modelevaluaties) belasten
  hun server zichtbaar. Klein houden, `--cpus` begrenzen en na een onderbreking resten opruimen.
- **`addressed` wordt door het Lite-model niet streng toegepast** (ook "ik ga koffie halen" kreeg
  true) → het lokale wake word is de echte poort; `addressed` is alleen een extra vangnet.
- **Unraid zonder compose: core vindt de connector niet na een herstart van Docker** → het eigen netwerk
  `djbot` verdwijnt, tenzij *Settings → Docker → Preserve user defined networks* op Yes staat.
- **AFK-verhuizer zette niemand terug** → verplaatst/gekickt/geband door een ander komt niet via
  `onClientMoveEvent` maar via `onClientMoveMovedEvent`, `onClientKickFromChannelEvent`,
  `onClientKickFromServerEvent` en `onClientBanFromServerEvent`; zonder die callbacks dacht de core dat de
  client nog in het oude kanaal zat → alle vier sturen hetzelfde `move`-event.
- **Kanaalrechten heten `b_channel_modify_name`/`_description`** (vinkjes, geen `i_`), plus
  `i_channel_modify_power` ≥ de `i_channel_needed_modify_power` van het kanaal.
- **Na een herstart van de connector reageert Johan op niemand (geen wake word, geen AFK) terwijl hij bij
  iedereen in het kanaal zit** (01-12-2026) → Johan komt binnen in `TS_CHANNEL_ID` en verhuist dan naar zijn
  standaardkanaal; wie daar al zit, komt in beeld via `onClientMoveSubscriptionEvent`, dat niet werd
  doorgegeven → de core kende niemand (detecties en `update`s voor onbekende clients werden stil genegeerd)
  → event `visible`, plus vangnetten in de core: `clients` opnieuw ophalen na elke eigen verhuizing en bij een
  `update` van een onbekende client.
- **Johan ziet niemand buiten zijn eigen kanaal (AFK-verhuizer zet niet terug, welkom/volgen elders werken
  niet)** → de TS-client abonneert zich niet vanzelf op andere kanalen → `requestChannelSubscribeAll` na het
  verbinden (en de core stuurt `subscribe` bij `ready`). Op TS6 (6.0.0-beta14) faalt dat met 2568 als de
  servergroep geen **`i_client_max_channel_subscriptions`** heeft (Guest heeft -1; een eigen kale groep 0) →
  -1 geven. Beschermde kanalen (`i_channel_needed_subscribe_power` > Johans `i_channel_subscribe_power`)
  geven ook 2568, maar de andere kanalen worden dan wél geabonneerd (geen alles-of-niets).
- **Lokale TS6-testserver: de client verbindt met een vreemde openbare server** → een kale hostnaam (`ts6`)
  wordt eerst via de TSDNS-/naamdienst van TeamSpeak opgezocht → altijd het IP-adres als `TS_HOST` gebruiken.
- **Testen tegen de echte server: "client is flooding" (524)** → tientallen verzoeken achter elkaar → test
  zulke dingen op de lokale TS6-server (`teamspeaksystems/teamspeak6-server`, WebQuery op 10080 met de
  apikey uit de log), nooit in bulk op de echte server.
- **Gemini Lite liet een functieparameter leeg (peiling zonder keuzes)** (02-12-2026) → in het JSON-schema laat
  `gemini-flash-lite-latest` ARRAY-velden in het optionele `tool`-object leeg en vult velden die laat in de
  volgorde staan vaak niet → keuzes als STRING met komma's (`split_options`), en het belangrijke veld vóór de
  vraag zetten. Gemma vulde ze wel. Getest met `ai_tools_test` (14 vragen, beide modellen goed).
- **Na een info-functie (weer) negeerde het Lite-model de gegevens** ("dat kan ik zonder internet niet") → de
  vervolgvraag krijgt een eigen korte systeemprompt zonder de regel "geen internet" en zonder geschiedenis
  (`Assistant._tool_result`).
- **Live API: na een `toolResponse` komt eerst een `turnComplete` zonder audio**, daarna pas het gesproken
  antwoord in een nieuwe beurt → niet stoppen bij de eerste `turnComplete` (de gewone `_receive`-lus doet dat goed).
- **Back-upmap vol `-wal`/`-shm`-bestanden** → de SQLite-backup-API neemt de WAL-modus mee, en elke lezer maakt
  dan hulpbestanden → kopie op `journal_mode=DELETE` zetten en back-ups lezen met `immutable=1`.
- **Terugzetten gooide de gekozen back-up weg** → de veiligheidskopie vóór het terugzetten ruimde op (max. 3 met
  label) → opruimen pas ná het terugzetten.
- **Timers met tijdzone-rekenen** → `datetime` met `ZoneInfo` + `timedelta` rekent op de wandklok (60 min om 02:30
  in de wisselnacht = 2 uur) → duur in UTC, alleen tijdstippen (`21:30`) lokaal.
- **Tabel met een keuzelijst-kolom bewaarde lege rijen** → een select heeft altijd een waarde; `parse_form` telt
  select-kolommen niet mee bij het weglaten van lege rijen.
- **Connector bleef uit na een korte storing (Unraid, 02-12-2026)** → na een ping-timeout hing het opnieuw
  verbinden, de watchdog sloot de client na 60 s bewust af, maar de Unraid-templates hadden geen herstartregel
  (compose wel) → `--restart unless-stopped` in `ExtraParams` van beide templates. Bestaande containers krijgen
  dat niet vanzelf: met de hand bij Extra Parameters invullen.
- **Slepen werkte niet op de telefoon** → HTML5 drag-and-drop werkt niet met touch → eigen slepen met
  pointer-events op het pijltje (`touch-action: none`, `setPointerCapture`) en meescrollen bij de schermrand
  (`static/scripts-page.js`).
- **Pijltje over de tekst heen op mobiel** → `width: 1%` (cel zo smal mogelijk in een tabel) wordt in een
  flex-rij echt 1% breed → op mobiel `width: auto`.
- **Willekeurig geluid door een Live-gesprek heen** (02-12-2026) → Live-audio gaat rechtstreeks naar de bridge, buiten
  de Player om, en de opvulscripts wisten niets van een gesprek; ook hadden ze elk een eigen klok → stille momenten
  (zie Bewuste keuzes).
- **Gesprek sloot vlak na een lang antwoord** (12-12-2026) → Live levert audio sneller dan realtime en de watchdog telde de
  stiltetijd vanaf het laatste ontvangen stukje → stilte rekenen vanaf `max(_last_activity, _playing_until)`. Ook niet
  tellen terwijl Gemini nadenkt (`_awaiting`, max. 10 s), anders sluit een korte stiltetijd (min. 2 s) vóór het antwoord.
  Een beurt zonder audio (eerste `turnComplete` na een functie) of een afgebroken beurt is geen antwoord.
- **Gemini-stem sprak de spreekstijl uit** ("Zeg vrolijk: …", 09-12-2026) → Gemini 3.8 TTS leest de tekst letterlijk voor →
  stijl als `speech_metadata.style` in het part (`generate_speech(style=)`); alleen 3.1 (`INLINE_STYLE`) houdt "Zeg <stijl>: ".
  De opslagsleutel bevat de stijl apart (`style=`), zodat oude 3.8-opnames met de voorgelezen aanwijzing niet terugkomen.
  Getest op 3.8 Flash Lite (Vosk-transcriptie zonder stijlwoorden).
- **Gemini-voorleesmodel geeft `audio/wav` (24 kHz, RIFF) terug** (05-12-2026), niet ruwe L16 zoals in de docs →
  op `RIFF` controleren en via ffmpeg (`decode_bytes`) naar 48 kHz; L16 met `rate=` blijft als tweede pad.
- **Standaard Live-stem was `None` op de instellingenpagina** → `ai_live_voice` staat in `AI_DEFAULTS`, niet in
  `DEFAULT_SETTINGS`: lezen via `bot.assistant.setting`, niet `bot.setting`.
- **"Hou je mond" in een gesprek hielp niet** (05-12-2026) → in de gespreksmodus gaat de stem van de gesprekspartner
  rechtstreeks naar Google, dus de lokale stopcontrole (Vosk) zag het nooit; buiten een gesprek alleen ≤ 4 woorden met
  "Johan" vooraan → `is_stop` op Googles transcriptie + functie `stop`, en een ruimere zinnenlijst. Gemini transcribeert
  "Hé" als "Hey" (staat in de stopwoordjes). Vosk verstaat "kappen" als "kopen" (bewust niet toegevoegd). Google
  accepteert een functiedeclaratie zonder `parameters` (getest).
- **Gemini-stem viel vaak terug op Piper** (06-12-2026) → gratis voorleesmodel: 10 per dag en 3 per minuut, per model
  → rij van modellen, elk een eigen limiet. Google zegt in de 429 zelf welke limiet (`QuotaFailure.violations[].quotaId`
  `GenerateRequestsPerDay…`/`…PerMinute…`) en hoe lang (`RetryInfo.retryDelay`, bij de dag tot middernacht Pacific =
  09:00 NL) → `LLMError.details`. Model-ID's: `gemini-3.1-flash-tts-preview` (geeft L16), `gemini-3.8-flash-lite-tts`
  (geeft WAV). `gemini-2.5-flash-preview-tts` werkt, maar deed er 48 s over (eerste poging na 30 s afgebroken): niet in de rij.
- **Nachtvulling alleen in het venster tot de reset** → "Alleen met publiek" uitzetten laat Johan overdag de daglimiet aan
  een leeg kanaal opmaken; daarom een aparte optie die alleen van 00:00 tot de reset en alleen nog niet bewaarde teksten zegt.
- **"Willekeurige berichten loopt vast" na een korte tussentijd (2-10 min)** (06-12-2026) → de gedeelde rusttijd
  (`quiet_gap_minutes`, 10 min) wint, en `wait_quiet` wachtte zonder logregel → elke reden één keer per wachtmoment loggen
  (`Bot._waiting`, alleen opvulling) en een waarschuwing op de scriptpagina (`quiet_gap` in `script_ctx`, `AMBIENT_SOURCES`).
- **Willekeurige Wikipedia-artikelen zijn saai** (09-12-2026: dorpjes, gemeenten) en "vandaag in de geschiedenis" van de
  Wikimedia-feed bestaat niet voor `nl` (404) → de handgekozen "Wist je dat"-sjablonen per dag van de hoofdpagina.
- **Dependabot-PR's voor pip veranderden niets aan het image** (28-12-2026) → het image installeert `core/requirements.lock`,
  Dependabot past alleen `requirements.txt` aan → bijwerken in beide; het lockbestand opnieuw maken in python:3.12-slim
  met de oude lock als constraints (zonder de bijgewerkte pakketten), dan verandert alleen wat nodig is.
- **Python 3.15 (Dependabot-PR #1) bouwt niet**: `onnxruntime` (nodig voor Piper) heeft geen wheel voor 3.15 → bij 3.12 blijven.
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

- **Welkom na het terugzetten uit AFK** is een instelling (`afk_return`, standaard uit), geen vast gedrag:
  `Bot.move_client` onthoudt wie Johan zelf verplaatste (`moved_by_bot`, 10 s), Welkom slaat die over. Kan
  zonder 'mover' uit de connector.

- **AI-functies via het JSON-schema, niet via function calling** (vraag-antwoord en privéchat): het bestaande
  antwoordschema krijgt een optioneel `tool`-object (naam als enum met `geen`, parameters van alle functies samen,
  `gemini.response_schema`). Werkt met Gemma en Lite in één aanroep. Actiefuncties (timer, teams, dobbel, …)
  geven zelf de zin die Johan zegt; bij `info`-functies (weer, wiki) volgt één extra aanroep die er een antwoord
  van maakt. In de gespreksmodus zijn het echte `functionDeclarations` (`LiveSession._tool_call` →
  `Assistant.run_tool`). Alleen functies van scripts die aan staan worden aangeboden.
- **Eén poort voor alle `!`-commando's**: de UID-lijst en wachttijd van Chatcommando's gelden ook voor de
  commando's van andere scripts (`Bot.command_allowed`; zonder Chatcommando's 3 s). Stemmen in een peiling niet.
- **Stille momenten** (`Bot.wait_quiet`, `quiet_reason`): opvulling (`AMBIENT_SOURCES` = random_tts, random_sounds, facts)
  wacht op (1) geen gesprek (`Assistant.engaged()`: Live actief, vraag in behandeling, Johan wacht op een vraag, of
  < 20 s na een `ai`-item in de Player), (2) de gedeelde rusttijd `quiet_gap_minutes` (de eerste die door de poort
  komt, reserveert meteen: geen await tussen controle en `_last_ambient`), (3) optioneel stilte in Johans kanaal
  (`quiet_wait_silence`, talk-events). Daarna max. 10 min extra, dan overslaan. `Bot.say`/`play_sound` controleren
  vlak vóór de wachtrij nog eens (TTS kan een seconde duren). Alle andere bronnen behalve `NO_WAIT_SOURCES`
  (`ai`, `web`) wachten daar op het einde van een gesprek (`_wait_for_conversation`) en spelen daarna alsnog, ook na
  de 10 minuten (een timer mag niet verloren gaan). Een nieuwe vraag of een Live-start roept
  `Bot.drop_ambient` aan: `Player.drop` haalt opvulling uit de wachtrij en breekt een lopend opvul-item af. Geplande
  berichten wachten alleen op (1). PlayItems hebben daarvoor een `source`. Speelt er na de poort toch niets (TTS mislukt, geen geluid, niemand meer in het kanaal), dan geeft het
  script de rusttijd terug (`Bot.release_ambient`). De praatstatus wordt bij elke kanaalwissel vergeten (anders blijft
  "er wordt gepraat" hangen als iemand pratend vertrekt). Een Live-start zet `_engaged_until` vóór de eerste await.
- **Privacy-opt-out is van het lid** (02-12-2026): `!privacy` werkt altijd (geen Chatcommando's-script, geen UID-lijst of
  wachttijd; alleen 2 s tegen spam) en antwoordt privé. Aanzetten wist de herinneringen. De beheerder kan het op verzoek
  wijzigen (de persoon krijgt een privébericht). Persoon verwijderen laat de keuze staan; `restore_backup` zet de huidige
  privacytabel terug ná het terugzetten, zodat een oude back-up geen toestemming terugdraait. Statistieken vallen er
  bewust buiten (eigen uitsluitlijst).
- **Eén stemkeuze** (05-12-2026): de Gemini-spraakmotor gebruikt `ai_live_voice`, dezelfde instelling als de
  gespreksmodus (op Instellingen én de AI-pagina te kiezen). AI-antwoorden (`source == "ai"`) worden niet op schijf
  bewaard (uniek). `_names_privacy_person`: noemt de tekst de naam/uitspraak van iemand met privacy aan, dan Piper.
- **Stop** (`Assistant.stop`, 05-12-2026): Player leeg + afbreken, Live dicht (reden `stop`), `Listener.disarm`, `stopped_at`
  (AI-spraak die vóór de stop begon, vervalt in `Bot.say` en `answer`), optioneel `ai_stop_mute` minuten geen vragen
  (stop zelf werkt altijd; privéchat valt erbuiten; op 0 zetten heft een lopende pauze op). Stopzinnen bewust als hele
  zin, niet als los woord: "Johan, hoe laat stopt de bus" en "stop de timer" zijn vragen. Een los "kop"/"mond" is geen stop
  (in een gesprek is "Kop!" een antwoord bij kop of munt), alleen met "hou" of "dicht"; "ja"/"nee" zijn geen stopwoordjes
  ("Ja, stop maar" als antwoord op "zal ik de timer stoppen?"). Een stop die tijdens een vraag komt, laat ook de functie
  (teams, timer, …), de foutmelding en het opnieuw luisteren vallen. Eerst Live dicht, dan de uitvoer legen.
- **Back-up = alleen de database**, geen geluiden (die kunnen groot zijn en staan los in /data/sounds; de
  Unraid-appdata-back-up dekt alles).

## Volgende stappen

- Andere LLM-providers (Claude/OpenAI/Ollama) hebben eerst tekst nodig: volledige transcriptie
  (Vosk of Whisper) → tekstmodel. De interface in `assistant.answer(text=...)` bestaat al.
- Optioneel: Gemini-TTS-stemmen als extra stemoptie.
- Later: Discord-connector met hetzelfde bridge-protocol.

## Testen

- `tools/bridge_probe.py` voor de bridge (events, commando's, toon, opnemen per client).
- End-to-end: een tweede connector als "luisterbot" in een leeg kanaal neemt op wat de bot
  zegt (`record`), en een FFT of energieprofiel bevestigt de audio.
- Formulieren: per script GET → formulier terugposten → instellingen in de DB moeten exact
  gelijk blijven (roundtrip-test). Geluidenlijsten vergelijken als verzameling.
- AI-luisterlogica offline testen: gesynthetiseerde zinnen in blokjes van 20 ms aan `Listener`
  voeren (zie de geschiedenis van fase 2). Dat is betrouwbaar en raakt geen echte gebruikers.
- **Spraaktests op de echte server alleen in een kanaal waar zeker geen echte gebruikers kunnen
  komen** (met wachtwoord). Op 30-11-2026 kwamen er echte gebruikers in het testkanaal
  terwijl de AI-test liep. Hun spraak werd lokaal verwerkt en er ging één fragment naar de
  lokale nep-Gemini. De test is direct gestopt en alle opnames zijn verwijderd.
- Let op bij testen op de echte server: zet de scripts van de testbot uit. Welkom begroet
  bij elke join op de server, en een geïmporteerd standaardkanaal verplaatst de bot naar
  het kanaal van de echte gebruikers. Zet `home_channel` in de test-DB op een leeg kanaal.
- Vertrek na een harde stop van een client meldt de server pas na de time-out (~20 s).

## Debuggen van de headless client

`x11-apps` zit in het image voor screenshots van het virtuele scherm:
`docker exec <c> sh -c 'xwd -root -display :99 -silent > /tmp/s.xwd'` → `docker cp` → naar PNG
converteren (PIL). Zo zie je welke dialoog de client blokkeert.
