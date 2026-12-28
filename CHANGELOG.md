# Changelog

Alle noemenswaardige wijzigingen in dit project. Formaat volgens
[Keep a Changelog](https://keepachangelog.com/nl/1.1.0/), versies volgens
[SemVer](https://semver.org/lang/nl/).

## [Unreleased]

### Opgelost
- In de gespreksmodus begon de stiltetijd ("gesprek sluit na zoveel seconden stilte") al te lopen terwijl Johan nog
  praatte: Google levert het antwoord sneller aan dan Johan het uitspreekt. Na een lang verhaal was het gesprek dan
  (bijna) voorbij en reageerde hij niet meer op je antwoord. De stiltetijd telt nu alleen als niemand aan de beurt is:
  niet terwijl je praat, niet terwijl Johan nadenkt (max. 10 seconden) en niet terwijl hij praat. Daardoor kan de
  stiltetijd nu ook kort: minimaal 2 seconden (was 5).
- Met een spreekstijl (Instellingen) las de Gemini-stem de stijl hardop voor (*"Zeg vrolijk: …"*): de 3.8-modellen
  lezen de tekst letterlijk voor. De stijl gaat nu als los veld mee naar Google; alleen het oudere reservemodel 3.1 krijgt
  hem nog in de tekst. Opnames met de voorgelezen stijl worden niet meer gebruikt en worden vanzelf opnieuw gemaakt.
- Willekeurige berichten leken vast te lopen als de tussentijd in het script korter was dan de gedeelde rusttijd
  (standaard 10 minuten): Johan wachtte dan zonder iets te melden. Het logboek zegt nu waarop hij wacht en tot hoe laat
  (*"wacht op de rusttijd (tot 15:07)"*, *"wacht: er wordt gepraat"*), één keer per reden. De pagina van Willekeurige
  berichten en Willekeurige geluiden waarschuwt als de minimale tussentijd korter is dan de rusttijd.
- Na "limiet bereikt" pauzeerde de Gemini-stem altijd 10 minuten en probeerde hij het daarna steeds opnieuw, ook als de
  daglimiet op was. Johan gebruikt nu de wachttijd die Google meegeeft: bij de minuutlimiet meestal minder dan een
  minuut, bij de daglimiet tot 09:00. Het logboek en Statistieken tonen per model welke limiet op is en tot wanneer.
- "Hou je mond" of "kop dicht" tegen Johan hielp niet: in een gesprek bleef hij luisteren en antwoorden, en buiten een
  gesprek werkten alleen korte zinnen die met "Johan" begonnen. Stoppen werkt nu met veel meer zinnen ("Johan, houd je
  mond dicht", "hou je bek, Johan", "stop met praten"), ook direct na "Hé Johan" en midden in een gesprek (zonder
  "Johan"; Gemini herkent ook varianten als "laat maar"). Stop breekt af, sluit het gesprek, wacht niet meer op een
  vraag en laat een antwoord dat nog onderweg was vallen.
- Willekeurige berichten en geluiden kwamen soms dwars door een gesprek met Johan heen (in de gespreksmodus zelfs
  door zijn antwoord heen), en de twee scripts kwamen soms vlak na elkaar. Ze wachten nu tot een gesprek met Johan
  voorbij is, een lopend bericht of geluid stopt zodra iemand Johan aanspreekt, en ze delen één rusttijd.
- Welkom, doei, timers, AFK- en Twitch-meldingen en de andere scripts praatten in de gespreksmodus door Johans
  antwoord heen. Ze wachten nu tot het gesprek klaar is en komen dan alsnog (na 10 minuten toch).
- De Unraid-templates zetten nu `--restart unless-stopped`. Zonder herstartregel bleef de connector uit nadat
  hij zichzelf had afgesloten (na een minuut zonder verbinding met de TeamSpeak-server). Bestaande containers:
  zie README (Extra Parameters).
- Na een herstart van de connector reageerde Johan op niemand (geen "Hé Johan", geen AFK), terwijl hij bij
  iedereen in het kanaal zat: wie al in zijn standaardkanaal zat, kwam niet bij de core aan. `connector-ts`
  geeft dat nu door (`visible`), en de core haalt de lijst opnieuw op na een eigen verhuizing of bij een
  onbekende client.
- Johan ziet nu ook mensen in andere kanalen (abonnement op alle kanalen), zodat de AFK-verhuizer mensen ook
  vanuit het AFK-kanaal terugzet. Nodig: `i_client_max_channel_subscriptions` -1 en `i_channel_subscribe_power`;
  ontbreken die, dan staat dat in het logboek.
- Gespreksmodus: Johan antwoordde al bij een adempauze midden in je vraag, en na onderbreken liep het gesprek
  stroef (soms een rest van het oude antwoord). Stiltes worden nu doorlopend aangevuld zoals bij een echte
  microfoon, en Gemini bepaalt het einde van je beurt. Praat je door Johan heen, dan stopt hij direct (na 0,3 s),
  ook als Google het antwoord al af had.
- Gespreksmodus: na een kortstondige verbindingsfout (bijv. een TLS-fout bij Google) volgt één nieuwe poging.
- `connector-ts`: wie door een ander (of door Johan) verplaatst, uit een kanaal gekickt, van de server gekickt
  of geband werd, kwam niet als `move` bij de core aan. Daardoor zette de AFK-verhuizer niemand terug, en bleven
  gekickte clients in de lijst staan. Een admin die Johan wegsleept, wordt nu ook opgemerkt (standaardkanaal).
- Juiste rechtennamen voor kanaalnamen in de uitleg: `b_channel_modify_name`/`b_channel_modify_description`
  plus `i_channel_modify_power`.

### Toegevoegd
- **Script Wist je dat**: Johan vertelt op willekeurige momenten een weetje uit "Wist je dat..." van de Nederlandse
  Wikipedia (5 per dag van het jaar), van een willekeurige dag of van vandaag. Een weetje komt pas na een jaar terug.
  Gebruikt de gewone stem (Gemini met reservemodellen, Piper als laatste reserve) en hoort bij de stille momenten.
  Optie: 's nachts zonder publiek alvast weetjes maken met wat er van de daglimiet over is (hooguit 40), die overdag
  niets kosten en na het vertellen weggegooid worden.
- **Reservemodellen voor de Gemini-stem** (*Instellingen → Gemini-stem*, standaard aan): het gratis voorleesmodel mag
  maar 10 zinnen per dag. Is de limiet van het gekozen model op, dan probeert Johan 3.8 Flash Lite en 3.1 Flash (elk
  een eigen limiet) voordat hij Piper gebruikt. 3.1 Flash is ook als hoofdmodel te kiezen. Een bewaarde tekst komt uit
  de opslag, van welk model ook.
- *Willekeurige berichten*: **'s Nachts ook zonder publiek, om de Gemini-stem te vullen** (standaard uit). Van 00:00
  tot de daglimiet van Google opnieuw begint (09:00) zegt Johan in een leeg kanaal alleen berichten die nog niet
  bewaard zijn; daarmee gebruikt hij wat er van de limiet over is.
- **Statistieken → Stem (Gemini)**: per dag hoe vaak de Gemini-stem via Google, uit de opslag, via Piper als reserve (met
  reden: limiet bereikt, time-out, fout bij Google, pauze na eerdere fout, geen sleutel) of lokaal vanwege privacy sprak,
  met een staafgrafiek per periode. Bovenaan staat of de Gemini-stem werkt of gepauzeerd is (tot wanneer en waarom) en
  de laatste fout; dezelfde status staat bij *Instellingen → Gemini-stem*. De telling van vandaag gaat mee over.
- Logboek: begint de Gemini-stem een pauze, dan staat er één regel met de duur, reden en eindtijd ("Gemini-stem 10 min
  gepauzeerd (limiet bereikt), tot 21:40 Piper").
- AI-pagina: **Na "stop" zoveel minuten niet reageren** (0–60, standaard 0). Johan negeert dan even elke vraag;
  "stop" zelf werkt altijd.
- **Overal dezelfde stem**: spraakmotor **Gemini** bij *Instellingen → Stem* gebruikt het Gemini-voorleesmodel met
  dezelfde stem als de gespreksmodus (één stemkeuze voor beide), met optionele spreekstijl ("in plat Rotterdams") en
  modelkeuze (3.8 Flash of Flash Lite). Terugkerende teksten worden bewaard (`/data/tts-cache`); lukt Gemini niet, dan
  spreekt Piper. Namen van leden met privacy aan gaan niet naar Google.
- **Privacy-opt-out per lid**: `!privacy aan` (in de chat of privé aan Johan) → Johan doet niets met je stem, vergeet
  wat hij over je wist, onthoudt niets nieuws en noemt je niet aan de AI; `!privacy uit` zet het terug. Werkt altijd, ook
  zonder Chatcommando's. Onder **Mensen** zie je wie het aan heeft; de beheerder kan het per persoon aan- of uitzetten
  (de persoon krijgt dan een privébericht). Blijft staan bij verwijderen van de persoon en bij het terugzetten van een
  back-up.
- *Instellingen → Stille momenten*: rusttijd tussen willekeurige berichten en geluiden (standaard 10 minuten, 0 = uit)
  en "wachten tot er even niemand praat" (standaard aan).
- Pagina **Scripts**: uitklapblokken **Aan** en **Uit** (een script schuift direct mee bij aan/uit), en een
  eigen volgorde: na het ontgrendelen met het slotje sleep je scripts aan het pijltje links (muis, touch of
  pijltjestoetsen). De volgorde wordt opgeslagen (`script_order`); nieuwe scripts komen achteraan.
- Script **Timers en herinneringen**: `!timer 20 pizza`, `!timer 21:30 raid`, `!timers`, `!timer weg`, of "Hé Johan,
  herinner me over tien minuten …". Johan zegt het hardop (in zijn kanaal) en port je; bewaard bij een herstart,
  gemiste herinneringen komen bij binnenkomst.
- Script **Teams en willekeur**: `!teams 2 [verplaats]`, `!samen`, `!dobbel [2d6]`, `!muntje`, `!kies …`;
  teams kunnen naar ingestelde kanalen verplaatst worden (UID-lijst voor wie dat mag).
- Script **Weer en Wikipedia**: `!weer [plaats] [dag]` via Open-Meteo, `!wiki <onderwerp>`; geen sleutel nodig.
- Script **Geplande berichten**: tekst en/of geluid op vaste dagen (elke dag, werkdagen, weekend of een weekdag)
  en tijden.
- Script **Peilingen**: `!poll vraag | keuze | keuze`, stemmen met `!stem 2` of alleen het nummer, ook privé;
  Johan zegt de uitslag.
- Script **Statistieken** met een eigen pagina: tijd online (en AFK) per persoon, binnenkomen, AFK, "Hé Johan" en
  AI-gebruik, met een grafiek per dag (7/30/90/365 dagen). Oude gegevens worden opgeruimd (standaard 180 dagen).
- **Functies voor de AI**: wat aan staat (timer, teams, dobbelen, muntje, kiezen, weer, Wikipedia, peiling) kan
  Johan zelf inzetten bij "Hé Johan", in de gespreksmodus en in de privéchat. Bij weer en Wikipedia maakt het
  taalmodel van de opgezochte gegevens een antwoord.
- **Automatische back-ups** van de database (Instellingen): dagelijks, instelbaar aantal, handmatig maken,
  downloaden en terugzetten (met eerst een veiligheidskopie).
- `!help` noemt ook de commando's van andere scripts die aan staan.
- **Chatten met Johan via privéberichten** (AI-pagina, standaard uit): een privébericht zonder `!` krijgt een
  antwoord van het tekstmodel (Gemma 4, met reserve), met een eigen korte gespreksgeschiedenis per persoon en
  "onthoud dat …". Telt mee voor de daglimiet, zonder wachttijd per bericht. `!`-commando's en de kanaalchat
  blijven zoals ze waren.
- AFK-verhuizer: Johan zegt wat er gebeurt, zodat iedereen het hoort zonder op TeamSpeak te kijken
  ("%n is even weg" / "%n is er weer", aan te passen), met eigen teksten per UID (lege tekst = niets zeggen).
  Standaard alleen voor mensen in Johans kanaal (instelbaar).
- Welkom: schakelaar "Ook begroeten als de AFK-verhuizer iemand terugzet" (standaard uit).
- Icoon voor de Unraid-templates (`deploy/unraid/icons/`), ook voor de connector.
- AI-instelling **Pauze voordat Johan antwoordt** (gespreksmodus, 300–3000 ms, standaard 800).
- Script **Twitch**: controleert elke paar minuten (Helix-API, app-token met automatische vernieuwing) of
  streamers live zijn. Johan kondigt het aan (zelf verzonnen door AI of een vaste tekst), zet een bericht met
  link in de chat en hernoemt het TS-kanaal van de streamer (bijv. "[LIVE] Sanne - DayZ"), met beschrijving.
  Bij offline gaat de oorspronkelijke naam terug. Dubbele aankondigingen worden voorkomen, ook na een herstart.
  Nodig: `TWITCH_CLIENT_ID`/`TWITCH_CLIENT_SECRET`.
- AI: apart model voor getypte vragen (`!johan`, testvraag) en aankondigingen, standaard **Gemma 4 26B**
  (gratis 14.400 per dag; met `thinkingLevel: minimal` ±1 s). Bij een fout volgen het gewone model en de reserve.
- `connector-ts`: commando `editchannel` (naam/beschrijving), serverfouten per actie (`move`/`channel`).
- Script **AFK-verhuizer**: wie zichzelf op AFK (away) zet, gaat naar het ingestelde AFK-kanaal, eventueel na
  een wachttijd. Bij terugkomst gaat die persoon terug naar het vorige kanaal, maar alleen als die nog in het
  AFK-kanaal zit. Uitzonderingen per UID; het vorige kanaal blijft bewaard bij een herstart. Mislukt het
  verplaatsen (geen rechten), dan staat dat met uitleg in het logboek.
- `connector-ts`: away-status in client-events (`update`, plus `away` in `clients`/`move`), commando's
  `moveclient` en `away`, en serverfouten op eigen verzoeken als `server_error` (via `createReturnCode`).
- Script **Chatcommando's** (kanaalchat of privébericht aan Johan): `!zeg <tekst>`, `!geluid <naam>`
  (een deel van de naam is genoeg), `!geluiden`, `!johan <vraag>` (AI, telt mee voor de daglimiet), `!stop` en
  `!help`. Per commando aan of uit te zetten, met wachttijd per persoon en een optionele UID-lijst. BBCode
  in berichten wordt genegeerd.
- AI-gespreksmodus (Gemini Live): na "Hé Johan" kun je doorpraten, ook zonder wake word, en Johan onderbreken.
  Hij antwoordt binnen ±1 s met een Google-stem (standaard Orus). Alleen de audio van de persoon die Johan
  aansprak gaat live naar Google; het gesprek sluit na een instelbare stilte (standaard 15 s, maximaal 5 min).
  "Onthoud dat …" werkt via een functie-aanroep. Kies "Gesprek (Live)" of "Vraag-antwoord" op de AI-pagina.
- AI-diagnose: op de AI-pagina een of meer UID's kiezen. Johan logt dan alleen voor die personen wat het
  lokale spraakmodel per zin verstond, en of het wake word gevonden werd. Het resultaat staat op de AI-pagina.
- Pagina **Mensen**: iedereen die Johan op de server zag, met UID, een **uitspraaknaam** (gebruikt bij
  Welkom, Doei en de AI), een **binnenkomgeluid** per persoon en wat Johan over die persoon onthoudt
  (bekijken, toevoegen, wissen).
- Script **Doei**: tekst bij vertrek van de server, per UID (meerdere regels = willekeurige keuze), standaard
  alleen voor wie uit het kanaal van de bot vertrekt.
- AI: Johan weet wie er in het kanaal zit (uitspraaknamen; UID's gaan niet naar Google) en onthoudt dingen
  als iemand "onthoud dat …" zegt (maximaal 20 feiten per persoon). Beide zijn uit te zetten.
- AI "Hé Johan": lokaal wake word (Vosk, Nederlands klein model, gedownload met checksum) per
  spreker. Daarna gaat het audiofragment naar Gemini (REST, JSON-schema: verstaan / echt aangesproken /
  antwoord), en het antwoord wordt uitgesproken. Verder: "Hé Johan" → "Ja?" → vervolgvraag,
  "Johan, stop" onderbreekt, gespreksgeheugen van 5 minuten, wachttijd per persoon, daglimiet,
  optionele UID-lijst (anderen worden ook lokaal niet verwerkt) en het antwoord desgewenst in de chat.
  Standaardmodel `gemini-flash-lite-latest` met een instelbaar reservemodel bij overbelasting,
  quotum of time-out (12 s). Live gemeten: ~1,5 s per antwoord van Gemini.
- GUI-pagina "AI": instellingen, status (sleutel, spraakmodel, verbruik vandaag, laatste fout), testvraag en de
  lijst met beschikbare modellen voor je sleutel.
- `DJBOT_LOG_LEVEL` (DEBUG toont wat het lokale spraakmodel verstaat).
- Standaardpoort van de GUI op de host is 8087, dezelfde als SinusBot.
- Unraid: templates voor Add Container (zonder plugin) en `deploy/unraid/docker-compose.yml` voor Compose Manager Plus, met instructies.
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
- Dependencies bijgewerkt: FastAPI 0.168.5, Uvicorn 0.58.0, python-multipart 0.0.37 en Piper 1.9.2, ook in
  `requirements.lock` (daaruit bouwt het image; Dependabot werkt alleen `requirements.txt` bij).
- Welkom: gebruikt de uitspraaknaam en speelt het binnenkomgeluid af. Een UID met een lege tekst zegt niets
  (zoals bij SinusBot).
- AI: na alleen "Hé Johan" negeert Johan geluid zonder verstaanbare vraag en blijft hij luisteren. Bij een
  netwerkfout probeert hij eerst hetzelfde model nog een keer. Hij belooft geen muziek meer, en een daglimiet
  van 0 betekent onbeperkt. Het standaard-reservemodel is `gemini-3.1-flash-lite`, met een eigen gratis quotum
  (het vorige was via de alias hetzelfde model als het hoofdmodel).
- Het uitklapblok "Online gebruikers en hun UID" toont weer een pijltje plus "klik om te tonen".
- `connector-ts`: de client logt bij stoppen of herstarten netjes uit (SIGTERM-afhandeling in de plugin,
  en de client draait direct als hoofdproces). Daardoor is hij na een herstart binnen ~4 s terug in
  plaats van na ruim een minuut ("maximum number of connections with the same identity").
- `connector-ts`: de TeamSpeak-client zit niet meer in het image. Hij wordt bij de eerste
  start gedownload (sha256-gecontroleerd, atomisch geïnstalleerd), maar alleen met
  `TS3_ACCEPT_LICENSE=yes`.
