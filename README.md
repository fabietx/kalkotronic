# Kalko Tronic Integration v0.7.2

Integrazione custom per Home Assistant che monitora un addolcitore d'acqua Kalkotronic tramite il webserver ESP8266 integrato (scraping delle pagine locali, nessun cloud).

## Funzionalità
- **Sensori**: temperatura impianto, efficienza, giorni di lavoro, giorni alla manutenzione, ritardo manutenzione, allarmi temperatura e fusibile, messaggio di stato, energia consumata.
- **Sensore binario** "System Problem" basato sull'indicatore di stato della home page.
- **Sensore** "Riattivazione allarme manutenzione": giorni mancanti alla riattivazione dell'allarme manutenzione dopo un rinvio.
- **Pulsante** "Rinvio allarme manutenzione (7 giorni)", tra i controlli di configurazione del dispositivo: equivale a *RESET ALLARME MANUTENZIONE* della pagina di diagnostica. Silenzia l'allarme manutenzione per 7 giorni (dopo 180 giorni di ritardo l'impianto si blocca comunque) e **non** azzera i contatori degli allarmi temperatura e fusibile.
- **Servizio** `kalkotronic.update_datetime` per sincronizzare data e ora del dispositivo (che non supporta NTP).
- **Recupero automatico del wifi**: se dopo un crash l'ESP torna al portale di configurazione (pagina *KT_config_AP / WiFiManager*), l'integrazione lo riconfigura da sola. Vedi [Recupero automatico del wifi](#recupero-automatico-del-wifi).

## Aggiornamento dei dati
Il webserver dell'ESP8266 è il punto debole dell'impianto: troppe richieste lo portano a riavviarsi e a perdere il wifi. Per questo le pagine sono lette a intervalli diversi, una alla volta e con almeno 2 secondi di pausa.

| Pagina | Dati | Intervallo predefinito |
|---|---|---|
| CaricaDatiImp | temperatura, allarmi temperatura e fusibile, messaggio di stato, efficienza, giorni di lavoro, giorni alla manutenzione, ritardo manutenzione | 2 minuti |
| Home | System Problem | 10 minuti, più una rilettura immediata se cambiano messaggio di stato o contatori allarmi |
| Consumielettrici | energia consumata | 30 minuti |
| TipoImpianto, ResAll | modello, seriale, versioni, giorni alla riattivazione dell'allarme manutenzione | ogni notte alle 00:01 e dopo ogni rinvio; se una pagina non risponde, nuovo tentativo dopo 30 minuti |

Con i valori predefiniti si passa da 90 a circa 38 richieste l'ora rispetto alla v0.6. Gli intervalli si regolano da *Impostazioni > Dispositivi e servizi > Kalkotronic > Configura*: Home ed energia non vengono mai letti più spesso del ciclo base.

In caso di errore sporadico dell'ESP ogni sensore mantiene l'ultimo valore valido per tre volte l'intervallo della sua pagina (minimo 10 minuti); oltre, diventa "Non disponibile".

## Recupero automatico del wifi
Dopo un crash l'ESP-01 può restare connesso al wifi ma servire, al posto dei dati, la pagina principale del portale WiFiManager (*KT_config_AP*, pulsanti *Configura WiFi*, *Info*, *Reset*, *Connessione Diretta*). L'integrazione la riconosce e:

1. legge il form wifi (`/0wifi`, senza scansione delle reti; se non esiste, `/wifi`) per recuperare i valori già salvati sull'ESP (server, porta, token);
2. compila SSID e password impostati in *Configura*, lascia invariati gli altri campi già presenti (gateway, subnet, server, porta, token), imposta l'IP a quello interrogato da Home Assistant e invia il form come il pulsante *save*;
3. attende 30 secondi il riavvio e rilegge la pagina.

Per attivarlo vanno compilati in *Impostazioni > Dispositivi e servizi > Kalkotronic > Configura* almeno SSID, password e gateway. Tra due tentativi passano almeno 5 minuti. Ogni recupero viene registrato nel log come avviso.

## Sincronizzazione dell'orario
Il dispositivo non supporta NTP. Il servizio `kalkotronic.update_datetime` invia data e ora di Home Assistant con lo stesso formato del pulsante *Invia* della pagina di diagnostica (`gg.mm.aaaa hh:mm`).

Dopo l'invio il servizio attende 5 secondi e rilegge la riga *Ora e data KT* dalla Home. Se l'orario letto si discosta da quello di Home Assistant di oltre 2 minuti (ad esempio un anno nel 2020, che manda la centralina in protezione), ripete l'impostazione dopo 10 secondi, fino a 3 tentativi. Se nemmeno il terzo va a buon fine il servizio termina con un errore, utile per farsi avvisare da un'automazione. Al termine System Problem viene riletto subito.

Il servizio restituisce l'esito per ogni dispositivo (`verified`, `attempts`, `device_datetime`), utilizzabile con `response_variable`. Esempio di automazione giornaliera:

```yaml
automation:
  - alias: "Kalkotronic - sincronizza orario"
    triggers:
      - trigger: time
        at: "03:00:00"
    actions:
      - action: kalkotronic.update_datetime
        continue_on_error: true
        response_variable: esito
      - if:
          - condition: template
            value_template: "{{ esito is not defined or not esito.devices[0].verified }}"
        then:
          - action: persistent_notification.create
            data:
              title: Kalkotronic
              message: "Sincronizzazione dell'orario non confermata: controlla la centralina."
```

## Installazione
Tramite HACS come repository personalizzato (tipo *Integration*), oppure copiando `custom_components/kalkotronic/` nella cartella `config/custom_components/` di Home Assistant. Riavviare e aggiungere l'integrazione da *Impostazioni > Dispositivi e servizi*.

Richiede Home Assistant 2024.11 o successivo.

## Diagnostica
Per il log dettagliato aggiungere a `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.kalkotronic: debug
```

## Changelog
Vedi [CHANGELOG.md](CHANGELOG.md).

Sito produttore: https://www.kalkotronic.com/
