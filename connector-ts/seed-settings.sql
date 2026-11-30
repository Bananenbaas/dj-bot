-- Instellingen voor de headless TS3-client: geen dialogen (licentie, intro, updates, nieuws)
-- en de custom audio-devices van de bridge-plugin als standaardprofiel. Zonder dat laatste
-- blijft de client na "Initiating connection" hangen op een niet-bestaand ALSA-device.
CREATE TABLE IF NOT EXISTS General (timestamp INTEGER UNSIGNED NOT NULL, key VARCHAR NOT NULL UNIQUE, value VARCHAR);
CREATE TABLE IF NOT EXISTS Profiles (timestamp INTEGER UNSIGNED NOT NULL, key VARCHAR NOT NULL UNIQUE, value VARCHAR);
CREATE TABLE IF NOT EXISTS News (timestamp INTEGER UNSIGNED NOT NULL, key VARCHAR NOT NULL UNIQUE, value VARCHAR);
CREATE TABLE IF NOT EXISTS Notifications (timestamp INTEGER UNSIGNED NOT NULL, key VARCHAR NOT NULL UNIQUE, value VARCHAR);
CREATE TABLE IF NOT EXISTS Statistics (timestamp INTEGER UNSIGNED NOT NULL, key VARCHAR NOT NULL UNIQUE, value VARCHAR);

INSERT OR REPLACE INTO General VALUES (strftime('%s','now'), 'LastShownLicense', '__LICENSE__');
INSERT OR REPLACE INTO General VALUES (strftime('%s','now'), 'LastShownLicenseLang', 'en');
INSERT OR REPLACE INTO General VALUES (strftime('%s','now'), 'SyncOverviewShown', '1');
INSERT OR REPLACE INTO General VALUES (strftime('%s','now'), 'LastUpdateCheck', '2099-01-01T00:00:00.000');
INSERT OR REPLACE INTO News VALUES (strftime('%s','now'), 'NextCheck', '2099-01-01T00:00:00.000');
INSERT OR REPLACE INTO News VALUES (strftime('%s','now'), 'NewsClosed', '1');
INSERT OR REPLACE INTO Notifications VALUES (strftime('%s','now'), 'SoundPack', 'nosounds');
INSERT OR REPLACE INTO Statistics VALUES (strftime('%s','now'), 'NextReportingDate', '2099-01-01T00:00:00.000');

INSERT OR REPLACE INTO Profiles VALUES (strftime('%s','now'), 'DefaultCaptureProfile', 'Default');
INSERT OR REPLACE INTO Profiles VALUES (strftime('%s','now'), 'DefaultPlaybackProfile', 'Default');
INSERT OR REPLACE INTO Profiles VALUES (strftime('%s','now'), 'Capture/Default', 'Mode=custom
Device=djbot
DeviceDisplayName=dj-bot');
INSERT OR REPLACE INTO Profiles VALUES (strftime('%s','now'), 'Capture/Default/PreProcessing', 'denoise=false
continous_transmission=true
vad=false
voiceactivation_level=-50
agc=false
echo_canceling=false
vad_over_ptt=false
delay_ptt_msecs=0');
INSERT OR REPLACE INTO Profiles VALUES (strftime('%s','now'), 'Playback/Default', 'Mode=custom
Device=djbot
DeviceDisplayName=dj-bot
VolumeModifier=0
PlayMicClicksOnOwn=false
PlayMicClicksOnOthers=false');
