# PAYBACK für Home Assistant

Custom Integration für [PAYBACK](https://www.payback.de), die

- deinen **aktuellen Punktestand** anzeigt,
- die **verfügbaren** und die **gesperrten (ausstehenden) Punkte** als eigene Sensoren liefert,
- alle **Coupons auflistet** (aktiviert / offen),
- und alle offenen Coupons **automatisch aktiviert** – per Button, Service oder im Hintergrund.

> **Hinweis:** PAYBACK bietet keine offizielle API. Diese Integration nutzt dieselben
> Endpunkte wie das Coupon-Center auf payback.de. Sie kann jederzeit durch Änderungen
> bei PAYBACK brechen. Nutzung auf eigenes Risiko.

---

## Funktionen

| Sensor | Bedeutung |
| --- | --- |
| `sensor.payback_punktestand` | Gesamter Punktestand |
| `sensor.payback_verfuegbare_punkte` | Sofort einlösbare Punkte |
| `sensor.payback_gesperrte_punkte` | Gesperrte / ausstehende Punkte (z. B. aus Online-Einkäufen) |
| `sensor.payback_coupons` | Anzahl aller Coupons; alle Coupons als Attribut `coupons` |
| `sensor.payback_aktivierte_coupons` | Anzahl aktivierter Coupons |
| `sensor.payback_offene_coupons` | Anzahl noch nicht aktivierter Coupons |

Zusätzlich:

- **`button.payback_alle_coupons_aktivieren`** – aktiviert sofort alle offenen Coupons.
- **Service `payback.activate_all_coupons`** – gleiche Funktion für Automationen, optional mit `config_entry_id`, mit Antwort `{activated, failed, already_active}`.
- **Option „Neue Coupons automatisch aktivieren“** – aktiviert bei jedem Update alle offenen Coupons im Hintergrund.
- **Diagnose-Download** mit redigiertem Cookie.

Alle Entitäten hängen an einem Gerät `PAYBACK` und werden gemeinsam aktualisiert.

---

## Installation

### HACS (empfohlen)

1. HACS → Drei-Punkte-Menü → **Benutzerdefinierte Repositories**.
2. URL dieses Repositories eintragen, Kategorie **Integration**.
3. „PAYBACK“ installieren und Home Assistant neu starten.

### Manuell

Ordner `custom_components/payback` nach `<config>/custom_components/payback` kopieren
und Home Assistant neu starten.

---

## Einrichtung

1. **Einstellungen → Geräte & Dienste → Integration hinzufügen → PAYBACK**.
2. Anmeldedaten eingeben – mindestens einer der beiden Wege ist nötig:
   - **E-Mail-Adresse bzw. Kundennummer + Passwort**: Die Integration meldet sich
     über die PAYBACK-App-API an (`POST /pb/v1/sessions`) und holt Punkte, Coupons
     und Aktivierungen anschließend mit `Bearer`-Token.
   - **Session-Cookie** (siehe unten): übernimmt eine bestehende Browser-Sitzung.
3. Aktualisierungsintervall und optionale Auto-Aktivierung wählen.
4. Fertig – die Sensoren erscheinen sofort.

Sind beide Wege hinterlegt, versucht die Integration zuerst den App-Login und fällt
bei einem Fehler automatisch auf den Cookie zurück. Beim späteren Ändern der Optionen
darf das Passwortfeld leer bleiben, dann gilt das gespeicherte Passwort.

### Session-Cookie auslesen

PAYBACK ist durch eine Imperva/Incapsula-Bot-Prüfung geschützt. Der Cookie ist der
robustere Weg, wenn die App-API blockiert wird (`waf_blocked`).

1. Im Browser auf [payback.de](https://www.payback.de) einloggen und `/coupons` öffnen.
2. **F12** → Tab **Netzwerk** → Seite mit **F5** neu laden.
3. Einen Request auf `www.payback.de` anklicken (z. B. `coupons`).
4. Unter **Request Headers** den kompletten `Cookie:`-Wert kopieren
   (`BIGipServerpool_...; visid_incap_...; incap_ses_...; bbst=...; ...`).
5. Diesen String in Home Assistant einfügen – mit oder ohne führendes `Cookie:`.

Der Cookie läuft irgendwann ab. Die Integration meldet das als „Sitzung abgelaufen“
und fordert über **Erneut authentifizieren** einen frischen Cookie an. Alternativ
lässt er sich jederzeit unter **Konfigurieren** aktualisieren.

---

## Optionen

| Option | Standard | Bedeutung |
| --- | --- | --- |
| Aktualisierungsintervall | 60 min | Abfrageintervall (15–1440 min) |
| Neue Coupons automatisch aktivieren | aus | Aktiviert bei jedem Update alle offenen Coupons |

Zwischen zwei Aktivierungen liegt eine kurze Pause (ca. 1,5 s), damit PAYBACK die
Anfragen nicht als Bot-Verkehr wertet.

---

## Automationen

Alle offenen Coupons täglich um 06:00 aktivieren:

```yaml
automation:
  - alias: "PAYBACK Coupons aktivieren"
    triggers:
      - trigger: time
        at: "06:00:00"
    actions:
      - action: payback.activate_all_coupons
```

Punkte-Änderung melden:

```yaml
automation:
  - alias: "PAYBACK Punkte geändert"
    triggers:
      - trigger: state
        entity_id: sensor.payback_punktestand
    actions:
      - action: notify.notify
        data:
          message: >-
            Neuer Punktestand: {{ states('sensor.payback_punktestand') }}
            (gesperrt: {{ states('sensor.payback_gesperrte_punkte') }})
```

Template-Beispiel für die Coupon-Liste:

```jinja
{% for coupon in state_attr('sensor.payback_coupons', 'coupons') %}
  {{ coupon.partner }}: {{ coupon.name }} ({{ coupon.status }})
{% endfor %}
```

---

## Bekannte Einschränkungen

- **Inoffiziell:** Endpunkte können sich ändern; dann hilft nur ein Update der Integration.
- **App-API:** Der Login der App-API kann von PAYBACK jederzeit gesperrt werden. Mit hinterlegtem Cookie läuft die Integration dann automatisch über den Cookie weiter.
- **Cookie-Ablauf:** Der Cookie muss regelmäßig erneuert werden. Das ist keine Fehlfunktion.
- **Bot-Schutz:** Bei einer Imperva-Challenge (`waf_blocked`) hilft ein frischer Cookie aus dem Browser.
- **Gesperrte Punkte:** Werden die Punkte auf der Seite nicht ausgewiesen, zeigt der Sensor `0`.
- **Coupon-Typen:** Coupons, die nur offline (Papier) oder über einen externen Shop funktionieren, lassen sich nicht per API „aktivieren“; sie bleiben im Sensor sichtbar.

---

## Deinstallation

Integration entfernen, danach den Ordner `custom_components/payback` löschen und
Home Assistant neu starten.
