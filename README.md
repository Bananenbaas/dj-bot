# dj-bot

Een TeamSpeak-bot met AI, opvolger van SinusBot. Hij verwelkomt mensen met een eigen tekst,
vult stille momenten op met berichten en geluiden, en straks luistert hij naar **"Hé Johan"**:
je stelt een vraag en de bot antwoordt gesproken in het kanaal.

> Status: connector (TeamSpeak 6/3), web-GUI, scripts, geluiden, lokale TTS en "Hé Johan"
> (lokaal wake word → Gemini → gesproken antwoord) werken.

## Onderdelen

| Map | Image | Wat |
|---|---|---|
| `connector-ts/` | `ghcr.io/bananenbaas/dj-bot-connector-ts` | Officiële TeamSpeak 3-client (headless) + bridge-plugin |
| `core/` | `ghcr.io/bananenbaas/dj-bot-core` | Web-GUI, scripts, geluiden, TTS (Piper, optioneel Gemini) |
| `tools/` | — | Ontwikkeltools, o.a. `bridge_probe.py` |

## Installeren (Docker of Podman)

```bash
git clone https://github.com/Bananenbaas/dj-bot.git && cd dj-bot
cp .env.example .env        # vul TS_HOST, DJBOT_BRIDGE_TOKEN, ADMIN_PASSWORD in en TS3_ACCEPT_LICENSE=yes
docker compose pull         # of: docker compose build
docker compose up -d
```

De GUI staat daarna op `http://<host>:8087` (dezelfde poort als SinusBot; zet SinusBot eerst uit). Bij de eerste start downloadt de connector de
TeamSpeak-client (±110 MB) en de core bij het eerste gebruik een stem (±60 MB).

Met Podman: `podman compose up -d` (of `podman-compose`). De containers draaien als uid 1000
en gebruiken named volumes, dus er zijn geen extra rechten nodig.

### Unraid

**Optie A: zonder plugin (Add Container met templates)**

1. In de Unraid-terminal:
   ```bash
   mkdir -p /mnt/user/appdata/dj-bot/connector /mnt/user/appdata/dj-bot/core
   chown -R 1000:1000 /mnt/user/appdata/dj-bot
   docker network create djbot
   wget -q -P /boot/config/plugins/dockerMan/templates-user \
     https://raw.githubusercontent.com/Bananenbaas/dj-bot/main/deploy/unraid/templates/my-dj-bot-connector.xml \
     https://raw.githubusercontent.com/Bananenbaas/dj-bot/main/deploy/unraid/templates/my-dj-bot.xml
   ```
2. Zet **Settings → Docker → Preserve user defined networks** op **Yes**. Docker moet daarvoor
   even uit. Zonder deze instelling verdwijnt het netwerk `djbot` na een herstart van Docker.
3. **Docker → Add Container → Template: dj-bot-connector**. Vul de server, het bridge-token en
   `TS3_ACCEPT_LICENSE=yes` in en klik **Apply**.
4. **Docker → Add Container → Template: dj-bot**. Gebruik hetzelfde bridge-token, vul het
   GUI-wachtwoord en de Gemini-sleutel in en klik **Apply**.
5. Open de GUI via het WebUI-icoontje (`http://<nas-ip>:8087`).

Updaten gaat via Unraid's eigen **Check for Updates**.

De templates zetten de herstartregel `--restart unless-stopped` (bij **Extra Parameters**). Die is nodig: verliest
de connector langer dan een minuut de verbinding met de TeamSpeak-server, dan stopt hij bewust, zodat Docker hem
vers opnieuw start. Container aangemaakt met een oudere template? Ga naar **Edit**, schakel rechtsboven naar
**Advanced View**, vul bij **Extra Parameters** `--restart unless-stopped` in en klik **Apply**. Doe dat bij
beide containers.

Geen icoontje bij een bestaande container? Ga naar **Edit** van de container, schakel rechtsboven naar
**Advanced View** en vul bij **Icon URL** in:
`https://raw.githubusercontent.com/Bananenbaas/dj-bot/main/deploy/unraid/icons/dj-bot.png`
(voor de connector `…/icons/dj-bot-connector.png`). Klik **Apply**.

**Optie B: met de plugin Compose Manager Plus** (onder Apps):

1. Maak de appdata-mappen aan in de Unraid-terminal. De containers draaien als uid 1000:
   ```bash
   mkdir -p /mnt/user/appdata/dj-bot/connector /mnt/user/appdata/dj-bot/core
   chown -R 1000:1000 /mnt/user/appdata/dj-bot
   ```
2. Ga naar **Docker → Compose → Add New Stack**, met de naam `dj-bot`.
3. **Edit Stack → Compose File**: plak `deploy/unraid/docker-compose.yml`.
   **Edit Stack → ENV File**: plak je ingevulde `.env` (zie `.env.example`).
   `WEB_BIND=8087` zet de GUI op poort 8087.
4. Kies **Compose Up**. Bij de eerste start downloadt de connector de TeamSpeak-client (±110 MB).
   De GUI staat op `http://<nas-ip>:8087` (ook via het WebUI-icoontje).

Updaten: **Compose Pull** en daarna **Compose Up**, of laat dat aan Watchtower of de Auto Update-plugin over.

## Overstappen van SinusBot

Instellingen en geluiden van de actieve SinusBot-scripts (Welcome TTS, Random Announcement,
Random Sounds, Shutdown Announcement, Follow Me) kun je importeren. Het kanaal uit Sticky Channel
wordt het standaardkanaal van de bot:

```bash
docker compose stop core
docker compose run --rm -v /pad/naar/sinusbot/data:/import:ro core python -m djbot.importer /import
docker compose start core
```

Op Unraid (containernaam `dj-bot`; pas het SinusBot-pad aan):

```bash
docker stop dj-bot
docker run --rm -v /mnt/user/appdata/dj-bot/core:/data \
  -v /mnt/user/appdata/sinusbot/data:/import:ro \
  ghcr.io/bananenbaas/dj-bot-core:latest python -m djbot.importer /import
docker start dj-bot
```

De import is herhaalbaar: opnieuw draaien overschrijft de scriptinstellingen. Controleer daarna
in de GUI welke scripts aan staan, en zet SinusBot uit om dubbele begroetingen te voorkomen.

Verschillen met SinusBot:

- Volumes werken op een andere schaal. Stel ze in via *Instellingen*.
- Een geluid dat twee keer in de Random Sounds-lijst stond, telt nu één keer mee.
- Een ongeldige sluitingstijd wordt bij import leeg gelaten (de importer meldt dat).
- *Willekeurige berichten* en *Willekeurige geluiden* hebben een nieuwe optie: "alleen als er
  iemand in het kanaal is". Na de import staat die uit, net als bij SinusBot.

## Scripts in de GUI

Op de pagina **Scripts** staan twee uitklapblokken: **Aan** en **Uit**. Zet je een script aan of uit, dan
schuift het meteen naar het andere blok. Je browser onthoudt welke blokken open staan.

De volgorde pas je zelf aan, zoals op de Docker-pagina van Unraid:

1. Klik rechtsboven op **Volgorde aanpassen** (het slotje).
2. Sleep een script aan het pijltje links naar een andere plek. Met het toetsenbord: Tab naar het pijltje, dan
   pijltje omhoog of omlaag.
3. Klik op **Volgorde vastzetten**. De volgorde is na elke verplaatsing al opgeslagen; het slotje voorkomt
   alleen dat je per ongeluk iets versleept.

## Privacy: Johan luistert niet naar jou

Elk lid kan zelf kiezen dat Johan niets met hun stem doet. Stuur in de kanaalchat of als privébericht aan Johan:

| Commando | Wat |
|---|---|
| `!privacy` | Laat zien of het aan of uit staat |
| `!privacy aan` | Johan doet niets meer met je stem: geen "Hé Johan", niets naar Google, geen gesprek. Hij vergeet wat hij over je wist, onthoudt niets nieuws en noemt je niet aan de AI als anderen iets vragen |
| `!privacy uit` | Johan luistert weer |

Het commando werkt altijd, ook als *Chatcommando's* uit staat of je niet op de UID-lijst staat. Johan antwoordt met
een privébericht. TeamSpeak stuurt je stem nog wel naar Johan (zo werkt TS), maar hij gooit die direct weg. Typen naar
Johan werkt gewoon; statistieken staan hier los van.

Als beheerder zie je onder **Mensen** wie privacy aan heeft (en sinds wanneer). Op de pagina van een persoon kun je het
op hun verzoek aan- of uitzetten; Johan stuurt die persoon dan een privébericht als die online is. De keuze blijft
bewaard als je de persoon verwijdert of een oudere back-up terugzet.

## Overal dezelfde stem

Standaard spreekt Johan met Piper (lokaal, op je eigen server), en in de gespreksmodus met een Google-stem (bijv. Orus).
Wil je overal dezelfde stem, kies dan bij **Instellingen → Stem** de spraakmotor **Gemini**:

- Johan gebruikt dan voor alles (welkom, timers, meldingen, antwoorden) dezelfde stem als in de gespreksmodus. Je kiest
  de stem op één plek; de AI-pagina toont dezelfde keuze.
- Optioneel een **spreekstijl**, bijv. "in plat Rotterdams" of "vrolijk".
- **Model**: 3.8 Flash (aanbevolen, ±3 s per zin), 3.8 Flash Lite (sneller) of 3.1 Flash.
- **Gratis limiet: per model maar 10 zinnen per dag en 3 per minuut** (december 2026; zie AI Studio → *Rate limits*).
  Elk model heeft een eigen limiet. Met **Andere modellen gebruiken als de limiet op is** (standaard aan) probeert Johan
  na het gekozen model de andere twee voordat hij Piper gebruikt: samen 30 per dag. Ze klinken net iets anders.
  2.5 Flash TTS zit er bewust niet bij (48 s per zin). De daglimiet begint om middernacht Pacific-tijd opnieuw: 09:00
  in Nederland.
- De tekst gaat naar Google en elk bericht duurt 2 à 3 seconden langer dan met Piper. Teksten die terugkomen (welkom,
  vaste berichten) worden bewaard in `/data/tts-cache` (max. 500 bestanden / 200 MB) en kosten daarna niets meer.
- Lukt het niet (limiet van alle modellen bereikt, time-out, storing, geen sleutel), dan spreekt Johan met de
  Piper-stem. Bij een limiet slaat hij dat model over zo lang als Google aangeeft (daglimiet: tot 09:00; minuutlimiet:
  meestal minder dan een minuut); na een andere fout probeert hij het 1 minuut niet. Het logboek meldt elke pauze één
  keer, met de eindtijd. Een tekst die met Piper ging, wordt niet bewaard: de volgende keer probeert hij die weer via
  Google. Een bewaarde tekst komt uit de opslag, van welk model ook.
- **Statistieken → Stem (Gemini)** toont of de Gemini-stem werkt of gepauzeerd is (tot wanneer en waarom), per model of
  het beschikbaar is, de laatste fout, en per dag hoe vaak het via Google (ook per model), uit de opslag, via Piper (met
  reden) of lokaal vanwege privacy ging. Dit
  wordt altijd geteld, ook als het script Statistieken uit staat, en een jaar bewaard. Onder de instellingen staat
  hetzelfde voor vandaag.
- Een bericht met de naam van iemand met **privacy aan** gaat niet naar Google, maar wordt met Piper gesproken.
- **Opslag 's nachts vullen**: zet bij *Willekeurige berichten* **'s Nachts ook zonder publiek, om de Gemini-stem te
  vullen** aan. Tussen 00:00 en 09:00 zegt Johan dan, ook in een leeg kanaal, alleen berichten die nog niet bewaard
  zijn. Zo gebruikt hij wat er van de daglimiet over is (anders vervalt dat om 09:00), en kosten die berichten overdag
  niets meer. Zet "Alleen als er iemand in het kanaal van de bot is" dan níét uit: overdag zou hij de limiet anders al
  aan een leeg kanaal opmaken.

## Wist je dat

Het script **Wist je dat** vertelt op willekeurige momenten een weetje uit "Wist je dat..." van de hoofdpagina van de
Nederlandse Wikipedia, bijvoorbeeld *"Wist je dat hagelslag eerst van anijs was, en pas later van chocolade?"*. Er zijn
5 weetjes per dag van het jaar, samen ongeveer 1.800.

- **Welke weetjes**: van een willekeurige dag (de meeste afwisseling, ook meerdere per dag) of alleen die van vandaag.
- Een verteld weetje komt pas na een jaar terug. Johan onthoudt dat in de database (tabel `facts`).
- Alleen de datum gaat naar Wikipedia; per dag wordt de pagina een week onthouden.
- **Stem**: zoals ingesteld, dus de Gemini-stem met reservemodellen en Piper als laatste reserve. Een weetje komt
  bijna nooit terug, dus Johan bewaart het niet na het vertellen.
- **'s Nachts alvast weetjes maken met de Gemini-stem**: tussen 00:00 en 09:00 maakt Johan zonder publiek alvast
  weetjes met wat er van de daglimiet over is, zonder iets te zeggen. Overdag vertelt hij die eerst, en dan kosten ze
  niets. Na het vertellen gooit hij ze weg. Hooguit 40 op voorraad (± 0,8 MB per weetje, samen ± 30 MB); de opslag
  van de Gemini-stem blijft daarnaast begrensd op 500 bestanden / 200 MB.
- Het hoort bij de stille momenten hieronder: zelfde rusttijd, wacht op stilte, stopt bij "Hé Johan".

## Stille momenten

*Willekeurige berichten*, *Willekeurige geluiden* en *Wist je dat* zijn op elkaar en op Johan afgestemd:

- **Nooit tijdens een gesprek met Johan.** Van "Hé Johan" tot 20 seconden na het antwoord (en in de gespreksmodus
  het hele gesprek) wachten ze. Speelt er al iets als iemand Johan aanspreekt, dan stopt het.
- **De andere scripts wachten ook** (welkom, doei, timers, AFK- en Twitch-meldingen, geplande berichten, peilingen,
  ...): ze praten niet door een gesprek met Johan heen, maar komen daarna alsnog. Duurt een gesprek langer dan
  10 minuten, dan speelt het toch. Knoppen in de GUI (testen, geluid afspelen) wachten niet.
- **Gedeelde rusttijd** (*Instellingen → Stille momenten*, standaard 10 minuten): na een willekeurig bericht óf
  geluid komt er zolang niets willekeurigs. Die wint van de tussentijd in het script: met 2-10 minuten in het script
  en 10 minuten rusttijd komt er hooguit elke 10 minuten iets. De scriptpagina waarschuwt daarvoor.
- **Wachten tot het stil is** (standaard aan): pas als er een paar seconden niemand in Johans kanaal praat.

Moet Johan wachten, dan staat in het logboek waarop en (bij de rusttijd) tot hoe laat, bijvoorbeeld *"wacht op de
rusttijd (tot 15:07)"* of *"wacht: er wordt gepraat"*. Lukt het niet binnen 10 minuten na de rusttijd, dan slaat hij
die keer over (*"overgeslagen: …"*) en kiest het script een nieuw moment.

## Chatcommando's

Zet onder **Scripts** het script "Chatcommando's" aan. Daarna werken in de kanaalchat (of als privébericht
aan Johan): `!zeg <tekst>`, `!geluid <naam>`, `!geluiden`, `!johan <vraag>`, `!stop` en `!help`.
`!help` noemt ook de commando's van de andere scripts die aan staan (hieronder). De UID-lijst en wachttijd van
Chatcommando's gelden ook voor die commando's.

## Timers, teams, weer en peilingen

Elk onderdeel is een eigen script onder **Scripts**, dat je los aan of uit zet. Wat aan staat, werkt met een
`!`-commando én via "Hé Johan" (ook in de gespreksmodus en de privéchat). Johan kiest dan zelf de juiste functie;
de uitkomst (dobbelsteen, teams, weer) verzint hij niet, die komt uit het script.

| Script | Commando's | Of zeg |
|---|---|---|
| **Timers en herinneringen** | `!timer 20 pizza`, `!timer 1u30`, `!timer 21:30 raid`, `!timers`, `!timer weg [nr]` | "Hé Johan, herinner me over tien minuten aan de pizza" |
| **Teams en willekeur** | `!teams 2`, `!teams 2 verplaats`, `!samen`, `!dobbel`, `!dobbel 2d6`, `!muntje`, `!kies pizza, sushi` | "Hé Johan, verdeel ons in twee teams" / "gooi een dobbelsteen" |
| **Weer en Wikipedia** | `!weer`, `!weer Utrecht morgen`, `!wiki Eiffeltoren` | "Hé Johan, moet ik vandaag een jas aan?" |
| **Peilingen** | `!poll Wat spelen we? \| CS \| Rust`, stemmen met `!stem 2` of alleen `2`, `!poll stop` | "Hé Johan, start een peiling: pizza of shoarma" |
| **Geplande berichten** | — | tekst en/of geluid op vaste dagen en tijden |
| **Statistieken** | — | menu **Statistieken** |

- **Timers** blijven bewaard bij een herstart. Zit je in Johans kanaal, dan zegt hij het hardop; daarnaast
  krijg je een poke. Was je offline, dan krijg je hem bij binnenkomst (tot 12 uur later).
- **Teams** worden gemaakt uit wie in jouw kanaal zit (AFK telt standaard niet mee). Verplaatsen gebeurt alleen
  met `verplaats` en als je bij het script teamkanalen hebt ingesteld; `!samen` haalt iedereen terug. Wie dat mag,
  stel je in met een UID-lijst. Nodig: `i_client_move_power` (net als de AFK-verhuizer).
- **Weer** komt van [Open-Meteo](https://open-meteo.com), uitleg van Wikipedia; geen sleutel nodig. Alleen de
  plaats of het onderwerp gaat naar die diensten. Stel een standaardplaats in voor "!weer" zonder plaats.
- **Peilingen**: één tegelijk, standaard 60 seconden. Stemmen kan in Johans kanaalchat of via een privébericht;
  wie opnieuw stemt, wijzigt zijn stem. Johan zegt de uitslag.
- **Statistieken** houdt per persoon bij: tijd online (en hoeveel daarvan AFK), hoe vaak iemand binnenkwam,
  AFK ging, "Hé Johan" zei en de AI gebruikte. Standaard 180 dagen bewaard; andere bots sluit je uit met hun UID.

## Back-ups

Onder **Instellingen → Back-up** maakt Johan elke dag een back-up van zijn database (instellingen, scripts,
mensen, herinneringen, timers, statistieken) in `/data/backups`; standaard blijven de laatste 7 bewaard. Je kunt
er ook zelf een maken, er een downloaden of terugzetten. Terugzetten maakt eerst een kopie van de huidige stand
("voor-terugzetten"), zodat je het altijd ongedaan kunt maken. Geluidsbestanden zitten er niet in; die staan in
`/data/sounds` (neem `/mnt/user/appdata/dj-bot` mee in je Unraid-back-up voor alles).

## AFK-verhuizer

Zet onder **Scripts** de "AFK-verhuizer" aan en kies het AFK-kanaal. Wie in TeamSpeak de status Away
aanzet, gaat naar dat kanaal; na terugkomst weer naar het vorige kanaal. Johans servergroep heeft
daarvoor het recht **`i_client_move_power`** nodig (minstens zo hoog als `i_client_needed_move_power`
van de mensen die verplaatst moeten worden). Ontbreekt dat, dan meldt het logboek dat.

Johan zegt hardop wat er gebeurt ("%n is even weg" en "%n is er weer"), zodat de anderen in het kanaal
het horen zonder op TeamSpeak te kijken. De teksten zijn aan te passen, ook per persoon (UID); een lege tekst
betekent niets zeggen. Bij **Welkom** staat "Ook begroeten als de AFK-verhuizer iemand terugzet" standaard uit,
zodat Johan na terugkomst niet twee dingen zegt.

Johan moet daarvoor ook mensen in **andere kanalen** kunnen zien (het AFK-kanaal, en wie elders AFK gaat).
Geef zijn servergroep daarom ook **`i_client_max_channel_subscriptions` = -1** en
**`i_channel_subscribe_power`** (bijv. 75). Dat geldt ook voor welkom en volgen. Kanalen met een hogere
`i_channel_needed_subscribe_power` blijven onzichtbaar; het logboek meldt dan "niet alle kanalen zichtbaar".
Hiervoor moeten **beide** containers bijgewerkt zijn.

## Twitch

1. Maak een gratis app op [dev.twitch.tv/console/apps](https://dev.twitch.tv/console/apps) (OAuth Redirect
   URL `http://localhost`, categorie Chat Bot). Zet de **Client ID** en een nieuw **Client Secret** als
   `TWITCH_CLIENT_ID` en `TWITCH_CLIENT_SECRET` bij de container `dj-bot` en herstart hem.
2. Zet onder **Scripts** het script "Twitch" aan en vul per streamer de Twitch-naam, de naam voor Johan en
   eventueel het eigen TS-kanaal in.
3. Voor het hernoemen van kanalen heeft Johans servergroep `b_channel_modify_name`,
   `b_channel_modify_description` en `i_channel_modify_power` (bijv. 75) nodig, of maak hem channel
   admin van die kanalen. Beide containers moeten bijgewerkt zijn.

## AI: "Hé Johan"

1. Maak een gratis API-sleutel in [Google AI Studio](https://aistudio.google.com), in een project
   **zonder billing** (anders geldt de gratis tier niet, en is het tegoed op dan krijg je HTTP 402).
   Zet de sleutel als `GEMINI_API_KEY` in `.env` en herstart de core.
2. Zet in de GUI onder **AI** het vinkje "Johan luistert" aan. Kies daar ook het model, de
   persoonlijkheid, de wake words en de limieten.
   Standaard wordt `gemini-flash-lite-latest` gebruikt (snel, ruim gratis), met
   `gemini-3.1-flash-lite` als reserve bij overbelasting, quotum of time-outs. Elk model heeft een eigen
   gratis quotum (AI Studio → Rate limits; op 30-11-2026 voor beide Lite-modellen 15 per minuut en 500 per dag).
3. Zeg in het kanaal van de bot: "Hé Johan, hoe laat is het?" Johan antwoordt met de ingestelde
   stem. Zeg je alleen "Hé Johan", dan zegt hij "Ja?" en wacht hij 8 seconden op je vraag.
4. Stoppen: "Johan, stop", "Johan, hou je mond", "kop dicht, Johan" en dergelijke. Johan breekt dan af, sluit
   het gesprek en wacht niet meer op een vraag; een antwoord dat nog onderweg was, zegt hij niet meer. In een
   gesprek (Live) is "hou je mond" zonder "Johan" genoeg, en Gemini begrijpt ook varianten als "laat maar".
   Wil je daarna even rust, stel dan op de AI-pagina **Na "stop" zoveel minuten niet reageren** in (standaard 0:
   tot het volgende "Hé Johan").

Twee modi (AI-pagina):

- **Vraag-antwoord:** elke vraag begint met "Hé Johan"; Johan antwoordt met de ingestelde stem (±2 s; met de
  Gemini-stem 2 à 3 s langer).
- **Gesprek (Live):** na één "Hé Johan" kun je doorpraten en Johan onderbreken. Hij antwoordt binnen ±1 s
  met een Google-stem (bijv. Orus). Een accent vraag je via de persoonlijkheid ("praat plat Rotterdams …").
  Praat je door hem heen, dan stopt hij meteen (alleen de gesprekspartner kan hem onderbreken, anderen niet).
  Met **Pauze voordat Johan antwoordt** (standaard 800 ms) stel je in hoe lang je stil moet zijn voordat je
  vraag klaar is: hoger als hij je bij een adempauze al onderbreekt. Het gesprek sluit na een stilte (minimaal 2 seconden); die telt alleen als niemand aan de beurt is, dus pas als Johan uitgesproken is en niet terwijl hij nadenkt.

Extra:

- **Mensen** (menu): geef iemand met een lastige naam een uitspraak, bijv. `Sn1p3r_0wn3d` → "Sniper".
  Kies daar ook een binnenkomgeluid en bekijk wat Johan over die persoon onthoudt.
- "Hé Johan, onthoud dat Sanne altijd thee drinkt": Johan onthoudt dat en gebruikt het later.
- Johan weet wie er in het kanaal zit ("Hé Johan, wie zijn er allemaal?").
- **Chatten via privéberichten:** zet op de AI-pagina "Chatten met Johan via privéberichten" aan. Stuur Johan
  dan gewoon een privébericht (zonder `!`); hij antwoordt binnen een paar seconden en onthoudt het gesprek
  ±5 minuten. Telt mee voor de daglimiet. In de kanaalchat reageert hij alleen op `!`-commando's.

Reageert Johan niet op iemand? Zet onder **AI → Diagnose** de UID van die persoon (staat bij Mensen).
Op de AI-pagina zie je dan per zin wat het lokale spraakmodel verstond. Maak het veld daarna weer leeg.

Privacy:

- Johan luistert lokaal mee. Een klein Nederlands spraakmodel (Vosk) zoekt in de eerste
  seconden van elke zin naar het wake word.
- Alleen een zin met het wake word gaat als audiofragment naar Google. In de gespreksmodus gaat daarna de
  stem van die ene persoon live naar Google, tot het gesprek sluit; anderen niet. Bij de gratis versie mag
  Google die gebruiken om hun modellen te verbeteren.
- Audio wordt nergens opgeslagen. Het logboek bevat wel de vraag en het antwoord in tekst.
- Met een vraag gaan ook de uitspraaknamen van de mensen in het kanaal mee, plus wat Johan over hen onthoudt.
  UID's gaan niet mee. Beide zijn uit te zetten op de AI-pagina.
- Met een UID-lijst onder **AI** worden alleen die mensen verwerkt; anderen worden ook lokaal
  overgeslagen.
- Vertel de mensen op je server dat de bot meeluistert.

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
| `WEB_BIND` | `8087` | Hostpoort van de GUI (zelfde als SinusBot) |
| `WEB_SECURE_COOKIE` | `false` | `true` achter HTTPS |
| `GEMINI_API_KEY` | — | Sleutel voor "Hé Johan"; leeg = AI uit |
| `TWITCH_CLIENT_ID` / `TWITCH_CLIENT_SECRET` | — | Voor het script Twitch |
| `TZ` | `Europe/Amsterdam` | Tijdzone voor o.a. het afsluitbericht |
| `DJBOT_LOG_LEVEL` | `INFO` | `DEBUG` toont o.a. wat het lokale spraakmodel verstaat |
| `TS_RECONNECT_TIMEOUT` | `60` | Seconden zonder verbinding voordat de client herstart |
| `TS3_LICENSE_VERSION` | `5` | Geaccepteerde licentieversie van de TS-client |

De bridge-poort (7600) wordt niet gepubliceerd; alleen de core kan erbij via het interne netwerk.

## Ontwikkelen

```bash
docker compose build
python tools/bridge_probe.py --port 7600 cmd channels   # alleen met een gepubliceerde bridge-poort
```

Zie `CLAUDE.md` voor de architectuur, het bridge-protocol en de bekende valkuilen.
