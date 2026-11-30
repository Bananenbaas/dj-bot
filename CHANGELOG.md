# Changelog

Alle noemenswaardige wijzigingen in dit project. Formaat volgens
[Keep a Changelog](https://keepachangelog.com/nl/1.1.0/), versies volgens
[SemVer](https://semver.org/lang/nl/).

## [Unreleased]

### Toegevoegd
- `core`: web-GUI (FastAPI + HTMX) met login, een overzicht (status, wie er in het kanaal zit,
  "laat Johan iets zeggen", logboek), scripts aan/uit met automatisch gegenereerde
  instellingenformulieren, een geluidenbibliotheek (upload, afspelen, hernoemen, verwijderen)
  en instellingen (naam op TS, standaardkanaal, spraakmotor, stem, volumes).
- Standaardkanaal als vaste instelling: de bot gaat er na het verbinden naartoe en keert terug
  (altijd, als hij alleen zit, of niet), plus een knop "Nu naar het standaardkanaal". Vervangt
  SinusBot's Sticky Channel. Instellingen van het eerdere script "Vast kanaal" worden automatisch
  overgenomen.
- Scripts, overgezet van SinusBot: Welkom (tekst per UID; TTS, privébericht of poke),
  Willekeurige berichten, Willekeurige geluiden, Afsluitbericht (tijd per weekdag) en Volg mij.
- TTS: Piper (lokaal, gratis, Nederlandse en Vlaamse stemmen, waaronder mannenstemmen; stemmen
  worden bij het eerste gebruik gedownload van een gepinde revisie) en de Google
  Translate-stem die SinusBot gebruikte.
- SinusBot-importer (`python -m djbot.importer`): scriptinstellingen en geluiden.
- `docker-compose.yml` met connector en core; CI bouwt beide images naar ghcr.io.
- `connector-ts`: Docker-image met de officiële TeamSpeak 3-client 3.6.2 (headless, Xvfb)
  en een eigen bridge-plugin. Die ontvangt spraak per client en verstuurt audio via een custom
  device, stuurt TS-events als JSON door en voert commando's uit (kanalen/clients opvragen,
  verplaatsen, chat, poke, nickname). Werkt met TeamSpeak 6-servers.
- Watchdog: zonder verbinding herstart de client na `TS_RECONNECT_TIMEOUT` seconden.
- `tools/bridge_probe.py` om de bridge te testen.

### Gewijzigd
- `connector-ts`: de TeamSpeak-client zit niet meer in het image. Hij wordt bij de eerste
  start gedownload (sha256-gecontroleerd, atomisch geïnstalleerd), maar alleen met
  `TS3_ACCEPT_LICENSE=yes`.
