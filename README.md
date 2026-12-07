# Aura Kalender

Gemeinsamer Familienkalender für das Aura-Tablet in Home Assistant: Google-Kalender von René und Conny, der
Familienkalender, Feiertage, Schulferien und der Müllkalender in einer Wochen-, Tages-, Monats- und Listenansicht.
Termine lassen sich direkt am Tablet anlegen, ändern und löschen. Private Google-Termine erscheinen nur als
„Beschäftigt“.

Das Paket besteht aus zwei Teilen:

- `custom_components/aura_kalender/` – die Home-Assistant-Integration (Google-Anmeldung, Abgleich, Zwischenspeicher)
- `dist/aura-kalender.js` – die Oberfläche, die als Reiter **Kalender** in der Aura-Tablet-Karte erscheint

In diesem Repository liegen nur Programmdateien. Es stehen keine Zugangsdaten, Kalender-IDs oder Adressen darin; alles,
was du unten einträgst, bleibt in deinem Home Assistant.

## Überblick: was du tun musst

1. Einmalig: bei Google ein kleines „Projekt“ anlegen und daraus Zugangsdaten (Client-ID und Client-Geheimnis) erzeugen.
2. Einmalig: Aura Kalender in Home Assistant installieren und die Zugangsdaten eintragen.
3. Pro Person einmal: bei Google anmelden (René, Conny).
4. Kalender zuordnen, Müll und Ferien einstellen.
5. Die Oberfläche als Dashboard-Ressource eintragen.

Das dauert etwa 30 Minuten. Google verlangt dafür kein Geld und keine Kreditkarte.

---

## Teil 1: Google vorbereiten (einmalig)

Mach das mit dem Google-Konto, das du für die Einrichtung benutzen willst (z. B. Renés). Es muss **nicht**
dasselbe Konto sein, mit dem sich später alle anmelden.

### 1.1 Projekt anlegen

1. Öffne <https://console.cloud.google.com/> und melde dich an. Stimme den Nutzungsbedingungen zu, falls Google danach fragt.
2. Oben links neben „Google Cloud“ auf die Projektauswahl klicken, dann **Neues Projekt**.
3. Name: `Aura Kalender`. Organisation/Ordner so lassen. **Erstellen**.
4. Warte kurz und achte darauf, dass oben `Aura Kalender` als aktives Projekt angezeigt wird.

### 1.2 „Google Calendar API“ einschalten

1. Menü (drei Striche oben links) → **APIs und Dienste** → **Bibliothek**.
2. Suche nach `Google Calendar API`, öffne sie und klicke **Aktivieren**.

### 1.3 Zustimmungsbildschirm („OAuth-Consent-Screen“)

Das ist die Seite, die ihr später bei der Anmeldung seht („Aura Kalender möchte auf deinen Google-Kalender zugreifen“).

1. Menü → **APIs und Dienste** → **OAuth-Zustimmungsbildschirm**. In der neueren Oberfläche heißt der Bereich
   **Google Auth Platform**; klicke dort auf **Jetzt starten**.
2. App-Name: `Aura Kalender`. Support-E-Mail: deine eigene Adresse.
3. Zielgruppe: **Extern**. (Intern gibt es nur bei Google Workspace.)
4. Kontakt-E-Mail: deine Adresse. Bedingungen akzeptieren, **Erstellen**.

**Zugriffsbereiche („Scopes“) hinzufügen.** Im Menü links **Datenzugriff** (bzw. beim älteren Assistenten der Schritt
„Bereiche“) → **Bereiche hinzufügen oder entfernen**. Trage diese vier ein:

| Bereich | wofür |
|---|---|
| `https://www.googleapis.com/auth/calendar.events` | Termine lesen, anlegen, ändern, löschen |
| `https://www.googleapis.com/auth/calendar.readonly` | Liste deiner Kalender und deren Namen |
| `https://www.googleapis.com/auth/userinfo.email` | merkt sich, welches Google-Konto verbunden ist |
| `openid` | gehört zur Anmeldung dazu |

Falls ein Bereich nicht in der Liste auftaucht, kannst du ihn unten bei „Bereiche manuell hinzufügen“ einfügen.
Dann **Aktualisieren** und **Speichern**.

> Aura Kalender bekommt damit **keinen** Zugriff auf Mails, Drive oder Kontakte, nur auf Kalender und die E-Mail-Adresse.

### 1.4 Auf „In Produktion“ stellen (wichtig!)

Neue Projekte stehen zuerst auf **„Testing“** (Test). In diesem Zustand lässt Google die Anmeldung **nach 7 Tagen
ablaufen**. Dann müsstest du dich jede Woche neu anmelden und der Kalender bliebe regelmäßig stehen.

1. **Zielgruppe** (bzw. beim älteren Assistenten: OAuth-Zustimmungsbildschirm) öffnen.
2. Unter „Veröffentlichungsstatus“ **App veröffentlichen** klicken und bestätigen. Status danach: **In Produktion**.

Du musst die App **nicht** von Google prüfen lassen: Ein Prüfverfahren ist bis 100 Nutzer nicht nötig, und ihr seid
zwei. Für euch bleibt es bei einer Warnseite bei der Anmeldung (siehe Teil 3), die ihr einmal wegklickt.

### 1.5 OAuth-Client („Webanwendung“) anlegen

1. Menü → **APIs und Dienste** → **Anmeldedaten** (bzw. in der Google Auth Platform: **Clients**).
2. **Anmeldedaten erstellen** → **OAuth-Client-ID** (bzw. **Client erstellen**).
3. Anwendungstyp: **Webanwendung**. Name: `Aura Kalender`.
4. Bei **Autorisierte Weiterleitungs-URIs** → **URI hinzufügen** und genau diese Adresse eintragen (nichts anhängen,
   kein Leerzeichen):

   ```
   https://my.home-assistant.io/redirect/oauth
   ```

5. **Erstellen**. Google zeigt jetzt **Client-ID** und **Client-Geheimnis**. **Speichere beides jetzt**
   (z. B. in einer Notiz oder einem Passwort-Manager): Das Client-Geheimnis zeigt Google nur bei der Erstellung. Das
   Geheimnis ist wie ein Passwort: nicht weitergeben, nicht in dieses Repository schreiben.

> Voraussetzung: „My Home Assistant“ kennt deine Home-Assistant-Adresse. Meist ist das schon so. Falls nicht, öffnet
> `https://my.home-assistant.io/` und trage dort die Adresse deines Home Assistant ein (einmalig im Browser).
> Die Anmeldung muss auf einem Gerät im Heimnetz oder mit Zugriff auf deinen Home Assistant erfolgen.

---

## Teil 2: Aura Kalender in Home Assistant installieren (einmalig)

### 2.1 Integration installieren

1. In HACS: oben rechts Menü → **Benutzerdefinierte Repositories**. Repository
   `ArrestedOps/ha-dashboard-calender`, Kategorie **Integration**, **Hinzufügen**.
2. **Aura Kalender** suchen, **Herunterladen**.
3. Home Assistant **neu starten**.

Ohne HACS: den Ordner `custom_components/aura_kalender` nach `config/custom_components/` kopieren und neu starten.

### 2.2 Google-Zugangsdaten in Home Assistant eintragen

1. **Einstellungen** → **Geräte & Dienste** → Menü (drei Punkte oben rechts) → **Anwendungsanmeldedaten**.
2. **Anmeldedaten hinzufügen**.
3. Integration: **Aura Kalender**. Name: frei (z. B. `Aura Kalender`).
4. **OAuth-Client-ID** und **OAuth-Client-Geheimnis** aus Schritt 1.5 einfügen. **Hinzufügen**.

Das macht ihr nur **einmal**, auch wenn sich später mehrere Personen anmelden.

---

## Teil 3: Pro Person anmelden (René, Conny)

Wiederhole diesen Teil für jede Person mit **ihrem eigenen** Google-Konto.

1. **Einstellungen** → **Geräte & Dienste** → **Integration hinzufügen** → **Aura Kalender**.
2. Home Assistant öffnet die Google-Anmeldung. Wähle das Google-Konto **der Person** (Renés Konto für René,
   Connys Konto für Conny). Conny muss sich dafür bei ihrem Konto anmelden. Am besten macht ihr das zusammen
   an einem Gerät.
3. Google zeigt: **„Google hat diese App nicht überprüft“**. Das ist normal, weil du die App selbst gebaut hast.
   Klicke auf **Erweitert** (links unten), dann auf **Aura Kalender (unsicher) öffnen** bzw. **Weiter**.
4. Hake die angefragten Berechtigungen für Kalender an (alle Kästchen müssen gesetzt sein) und klicke **Weiter**.
5. Zurück in Home Assistant: **Fertig**. Das Konto steht jetzt unter Aura Kalender.

Es wird immer das ganze Google-Konto verbunden, nicht nur ein einzelner Kalender. Welche Kalender angezeigt werden,
legst du gleich fest.

---

## Teil 4: Kalender zuordnen (Optionen)

Öffne **Einstellungen** → **Geräte & Dienste** → **Aura Kalender** → beim jeweiligen Konto **Konfigurieren**.
Die Optionen sind nur für Administratoren sichtbar.

**Schritt 1: „Kalender zuordnen“ (je Konto).** Es erscheinen alle Google-Kalender dieses Kontos. Wähle bei jedem,
als was er im Aura-Kalender erscheint:

| Auswahl | Farbe | Gedacht für |
|---|---|---|
| René | blau | Renés eigener Kalender |
| Conny | rosa | Connys eigener Kalender |
| Familie | gold | gemeinsamer Familienkalender (neue Termine landen standardmäßig hier) |
| Feiertage und Ferien | grau-blau | optional, siehe unten |
| Nicht anzeigen | nichts | alles, was nicht erscheinen soll |

Jede Zuordnung gibt es **nur einmal** über alle Konten hinweg. Taucht der Familienkalender bei beiden auf, ordne
ihn nur bei dem Konto zu, dem er gehört. Tipp: Renés Kalender bei Renés Konto auf „René“, Connys Kalender bei
Connys Konto auf „Conny“, der geteilte Familienkalender bei einem von beiden auf „Familie“.

Unten kannst du bei **Person** noch die passende Person (z. B. `person.rene`) wählen. Ihr Foto erscheint dann im
Kalender statt eines Buchstabens.

**Feiertage:** Die gesetzlichen Feiertage kommen automatisch aus dem öffentlichen Google-Kalender „Feiertage in
Deutschland“ über das erste verbundene Konto. Dafür musst du nichts zuordnen.

**Schritt 2: „Allgemein“ (gilt für alle).**

- **Müll-Kalender:** die Kalender-Entitäten für den Müll. Vorbelegt sind alle `calendar.mull_*`. Prüfe die Liste
  und entferne, was nicht dazugehört.
- **Ferien-Kalender (ICS-Adresse):** *optional.* Schulferien liefert Google nicht. Wenn du sie im Kalender sehen
  willst, trage hier die Internetadresse eines öffentlichen Ferien-Kalenders im ICS-Format ein (Bundesland beachten).
  Solche Dateien bieten z. B. die Seiten schulferien.org oder ferienwiki.de zum Abonnieren an: suche dort nach
  „Schulferien <Bundesland> ICS“ und kopiere die Adresse des Kalender-Abos. Sie muss mit `https://` anfangen
  (aus `webcal://` einfach `https://` machen). Feld leer lassen = keine Ferien im Kalender.

Mit **Absenden** werden die Einstellungen gespeichert. Nach spätestens fünf Minuten (oder sofort beim Öffnen des
Kalender-Reiters) sind die Termine da.

---

## Teil 5: Oberfläche im Dashboard eintragen

1. **Einstellungen** → **Dashboards** → Menü (drei Punkte) → **Ressourcen**. (Falls nicht sichtbar: im Benutzerprofil
   den **Erweiterten Modus** einschalten.)
2. **Ressource hinzufügen**.
3. Als **URL** diese Adresse eintragen, dabei `<Version>` durch die Versionsnummer (Tag) bzw. die lange Commit-Kennung
   aus den Releases dieses Repositorys ersetzen (die konkrete Version steht bei der Inbetriebnahme fest):

   ```
   https://cdn.jsdelivr.net/gh/ArrestedOps/ha-dashboard-calender@<Version>/dist/aura-kalender.js
   ```

   Immer eine feste Version eintragen, **nie** `@main`: Sonst ändert sich die Datei unbemerkt und der Browser hält
   womöglich eine veraltete Kopie. Für ein Update trägst du einfach die neue Version ein.
4. Typ: **JavaScript-Modul**. **Erstellen**.
5. Dashboard im Browser/Tablet einmal komplett neu laden (Aktualisieren erzwingen).

Der Reiter **Kalender** in der Aura-Tablet-Karte zeigt jetzt den echten Kalender. Solange die Ressource fehlt, zeigt
der Reiter nur den Platzhalter „Die Kalender-Anbindung folgt.“

**Ausweichlösung ohne Internet-Adresse:** Die Datei `dist/aura-kalender.js` nach `config/www/aura-kalender.js`
kopieren (Ordner `www` anlegen, falls es ihn nicht gibt) und als URL `/local/aura-kalender.js?v=1` eintragen. Bei jedem
Update die Datei ersetzen und die Zahl hinter `?v=` erhöhen (`?v=2`, `?v=3` …), damit der Browser die neue Datei lädt.

---

## Wenn etwas nicht klappt

**„Anmeldung abgelaufen“ / ein Kalender zeigt nichts mehr.** Google hat die Anmeldung eines Kontos zurückgezogen
(Passwort geändert, Zugriff in den Google-Kontoeinstellungen entfernt, oder das Projekt steht noch auf „Testing“).
Home Assistant meldet das als Benachrichtigung („Neu konfigurieren“) und zeigt bei *Einstellungen → Geräte & Dienste →
Aura Kalender* den Hinweis **Neu authentifizieren**. Einmal anklicken und mit **demselben** Konto erneut anmelden
(inkl. „Erweitert → Weiter“). Die Kalender der anderen Konten laufen in der Zwischenzeit normal weiter, am Tablet steht,
welcher Kalender betroffen ist. Läuft die Anmeldung alle sieben Tage ab: Teil 1.4 prüfen (**In Produktion**).

**„Google hat diese App nicht überprüft“.** Normal, siehe Teil 3. **Erweitert → Weiter**.

**Am Tablet steht „Stand 14:32“ oder „Kalender nicht erreichbar“.** Google ist gerade nicht erreichbar (Internet
weg, Störung). Angezeigt wird der zuletzt bekannte Stand. Solange das so ist, kannst du keine Termine anlegen,
ändern oder löschen; sobald die Verbindung wieder steht, aktualisiert sich alles von selbst. Beim allerersten Start
ohne Internet bleibt der Kalender leer, bis Google erreichbar ist.

**Private Termine heißen „Beschäftigt“.** Das ist Absicht. Termine, die in Google als „privat“ oder „vertraulich“
markiert sind, zeigen nur Zeit und „Beschäftigt“, ohne Titel, Ort und Beschreibung, und lassen sich am Tablet nicht ändern.

**Datenschutz: was am Tablet zu sehen ist.** Nur Termine, die in Google ausdrücklich als **„Privat“** (oder „Vertraulich“)
markiert sind, erscheinen als „Beschäftigt“. Hat ein Kalender als Standard-Sichtbarkeit „Privat“, die einzelnen Termine
aber keine eigene Markierung, lässt sich das über die Google-Schnittstelle nicht erkennen: Diese Termine erscheinen
dann **mit Titel und Ort**. Wer das nicht möchte, markiert die betroffenen Termine in Google einzeln als „Privat“
oder legt sie in einen Kalender, den du Aura Kalender nicht zuordnest. Termine, die du abgelehnt hast (Einladung mit
„Nein“ beantwortet), blendet Aura Kalender wie Google selbst aus.

**„Kalender von … nicht abrufbar“ (kleiner Punkt unter dem Titel).** Google lehnt den Abruf genau dieses Kalenders ab
(zum Beispiel weil er gelöscht wurde oder du keinen Zugriff mehr hast). Die anderen Kalender laufen weiter. Prüfe in
*Teil 4*, ob der Kalender noch existiert und zugeordnet ist; beim nächsten Abgleich (spätestens nach 5 Minuten)
verschwindet der Hinweis von selbst. **„Kalender noch nicht zugeordnet“** heißt: Es ist noch kein Kalender für René,
Conny oder Familie zugeordnet, siehe *Teil 4*.

**Home Assistant meldet „Google Calendar API ist nicht aktiviert“ (Reparaturen).** Die Schnittstelle ist im Google-Projekt
nicht eingeschaltet: Teil 1.2 (im **selben** Projekt wie die Zugangsdaten) nachholen. Der Hinweis verschwindet von selbst,
sobald die Kalender wieder abgerufen werden. Meldet Google nur „zu viele Anfragen“, wird es beim nächsten Abgleich
automatisch erneut versucht; Schreiben ist dann kurz gesperrt wie bei fehlender Verbindung.

**Ein Termin lässt sich nicht bearbeiten.** Das gilt für Termine, zu denen du nur eingeladen bist (ein anderes Konto
ist Veranstalter), für Kalender mit reinem Leserecht sowie für Müll, Feiertage und Ferien.

**Termine erscheinen doppelt oder fehlen.** In *Teil 4* prüfen, dass jeder Kalender nur einmal zugeordnet ist und der
Familienkalender nicht bei beiden Konten auf „Familie“ steht.

**Beim Hinzufügen der Integration steht „Lege zuerst … Anwendungsanmeldedaten an“.** Teil 2.2 fehlt noch.

**Fehlermeldung „redirect_uri_mismatch“ bei Google.** Die Weiterleitungs-URI in Schritt 1.5 stimmt nicht exakt.
Sie muss genau `https://my.home-assistant.io/redirect/oauth` lauten.

## Technik in Kürze

- Abgleich mit Google alle 5 Minuten, sofort nach eigenen Änderungen und beim Öffnen des Reiters (wenn der letzte
  Abgleich älter als eine Minute ist). Fenster: 3 Monate zurück, 13 Monate voraus, weiter entfernte Zeiträume bei Bedarf,
  höchstens aber 2 Jahre zurück und 5 Jahre voraus.
- Der letzte Stand liegt im Home-Assistant-Speicher, daher bleibt der Kalender auch nach einem Neustart sichtbar.
- Lesen und Schreiben darf jeder angemeldete Home-Assistant-Benutzer; die Einrichtung nur Administratoren.
- Beim Ändern einer Serie fragt der Dialog „Nur dieser Termin“ oder „Ganze Serie“. Wiederholungsregeln, die der Dialog
  nicht kennt, bleiben unverändert und werden als „Benutzerdefiniert“ angezeigt.
- Der Quellcode der Oberfläche und die Tests liegen in einem privaten Projekt; dieses Repository enthält nur das
  fertige Paket.
