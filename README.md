# DeepEx PN

Applicazione web per la gestione di part number, revisioni, fornitori e distinte base.

## Requisiti

- Docker e Docker Compose

## Avvio

1. Copia `.env.example` in `.env`.
2. Sostituisci tutti i valori di esempio con credenziali sicure. Per `SECRET_KEY` usa una stringa casuale lunga.
3. Avvia i servizi:

   ```sh
   docker compose up --build
   ```

4. Apri <http://localhost:8088> e accedi con `ADMIN_USERNAME` e `ADMIN_PASSWORD`.

L'utente amministratore viene creato al primo avvio. I dati PostgreSQL restano nella cartella locale `postgres/`, esclusa da Git.

## API di servizio `/api/v1` (sola lettura)

L'API `/api/v1` e' il confine di integrazione machine-to-machine di DeepEx_PN,
pensata per **DeepEx-Orchestrator**. PostgreSQL resta privato dietro DeepEx_PN:
l'Orchestrator deve usare questa API e **non** collegarsi direttamente al database.

E' separata dalla UI browser: non usa la sessione/cookie di login, non serve
template e non modifica dati (tutti gli endpoint sono in sola lettura). La UI e
l'endpoint esistente `/api/pn/search` restano invariati.

### Autenticazione

- Token di servizio letto dall'ambiente: `DEEPEX_PN_API_TOKEN` (vedi `.env.example`).
- Protocollo: header `Authorization: Bearer <token>`, confronto a tempo costante.
- Tutti gli endpoint `/api/v1` richiedono il token, **eccetto** `/api/v1/health`.
- Fail closed: se `DEEPEX_PN_API_TOKEN` non e' configurato (assente o vuoto), gli
  endpoint protetti rispondono `401`. L'applicazione e la UI browser si avviano e
  funzionano comunque.
- Credenziali assenti, malformate o errate ricevono un `401` JSON.

### Endpoint

| Metodo e percorso | Auth | Descrizione |
| --- | --- | --- |
| `GET /api/v1/health` | no | Liveness check minimale per l'Orchestrator |
| `GET /api/v1/parts/search?q=&limit=` | si | Ricerca per P/N, descrizione o codice fornitore (case-insensitive); `limit` tra 1 e 50 |
| `GET /api/v1/parts/{pn}` | si | Dati del P/N; `404` JSON se sconosciuto |
| `GET /api/v1/parts/{pn}/bom` | si | Distinta base diretta; `404` JSON se il padre non esiste |
| `GET /api/v1/parts/{pn}/bom/recursive` | si | Espansione ricorsiva delle assemblee MAKE, con rilevamento cicli e profondita' massima riportati nel JSON |
| `GET /api/v1/parts/{pn}/cost` | si | Costo unitario in EUR, P/N senza costo (`missing_cost_pns`), senza cambio (`missing_rates`) o a costo zero (`zero_cost_pns`), `incomplete`, `cycle_found`, `cycle_path` |

### Esempio

```sh
curl -H "Authorization: Bearer replace-with-a-long-random-service-api-token" \
  "http://localhost:8088/api/v1/parts/search?q=PCB&limit=10"
```

## Costi e valute

- `costo_standard` ha 6 decimali: un componente da 0,003 EUR resta 0,003.
- I costi calcolati sono **sempre in EUR**. Le altre valute si convertono con i
  cambi inseriti a mano nella pagina **Cambi** (`/admin/rates`): nessun servizio
  esterno viene interrogato.
- Un componente in valuta senza cambio resta fuori dal totale, che viene
  indicato come incompleto.
- Un costo esattamente zero viene segnalato: puo essere un vecchio prezzo
  arrotondato. La pagina **Controlli** (`/admin/checks`) ne da l'elenco.
- I P/N che sono documenti (per esempio gli schemi `EL-SCH` e `EL-SPCB`) non
  hanno costo ne massa: restano nella distinta, ma non contano nei totali ne
  nei controlli. Si decide per TIPO nella pagina **Abbreviazioni**.
- In `/api/v1/parts/{pn}/cost` il campo `valuta` e sempre `EUR`. Prima riportava
  la valuta del P/N, anche quando il totale sommava valute diverse.

## Fatture e spese

La pagina **Spese** (`/purchases`) registra fatture, note di credito e spese varie.
Serve a sapere quanto si spende e per che cosa: non è la contabilità ufficiale.

- **Inserimento**: si incollano le righe copiate dalla pagina dell'ordine DigiKey, intestazione
  compresa, oppure si descrive una spesa semplice. Se quantità, prezzi e totale parziale non
  tornano, non viene salvato niente.
- **Progetti e commesse**: ogni riga ha una categoria, un progetto (all'inizio R&D e Generale, gli
  altri si aggiungono da **Categorie e progetti**) e, se serve, un P/N. Il P/N può essere l'articolo comprato o quello che il materiale serve a
  costruire. Una riga si può dividere tra più progetti.
- **Costi**: spedizione e dazi si ripartiscono in proporzione all'importo; il cambio resta
  fissato sul documento. Se non lo si scrive, si prende quello della BCE alla data del documento,
  altrimenti quello della pagina Cambi; può differire di poco da quanto addebita la banca. Salvando le righe,
  un P/N segnato «è questo P/N» e ancora senza costo né distinta prende il costo al pezzo in EUR. Un costo
  già scritto cambia solo con **Usa come costo** nella scheda del P/N. Ogni modifica resta nello storico.
- **Scadenza TD18**: per la merce UE è il 15 del mese dopo la ricezione. È un promemoria,
  la conferma spetta allo studio contabile.
- **Posta**: con `PN_MAIL_USER` e `PN_MAIL_PASSWORD` l'app legge ogni 15 minuti la casella delle
  fatture (IMAP, sola lettura: nessuna mail viene segnata, spostata o cancellata). Le fatture
  DigiKey (UE, in euro), Blue Robotics, Pure Pro Technology, Mouser, APSOparts (Angst+Pfister), Autodesk,
  BotBlox, Arducam e venditori UE su Amazon si registrano da sole e restano da confermare; gli altri file compaiono
  in **In arrivo**, da registrare a mano. Se la lettura si ferma, la pagina lo segnala.
- **Fatture elettroniche**: gli XML ricevuti si registrano da soli (serve `PN_COMPANY_VAT`). L'IVA
  all'importazione anticipata dal corriere non conta come costo. Autofatture e
  ricevute dello SdI vengono ignorate; le fatture emesse vanno nei Ricavi.
- **JLCPCB**: il PDF è un'immagine; si copia il testo della fattura dalla pagina web e si incolla in Spese.
- **Fornitori**: la fattura si associa al fornitore per partita IVA, poi per nome. Se manca viene
  creato in anagrafica; i campi già compilati non cambiano. La sua scheda mostra le spese.
- **Cartella**: con `PN_FOLDER` l'app legge una cartella montata in sola lettura, sottocartelle
  comprese. Registra ciò che riconosce e mostra i nomi dei PDF rimasti fuori.
- **Conferma veloce**: assegnata una fattura, le altre dello stesso fornitore ancora da confermare si
  compilano da sole; «Conferma le già assegnate» le chiude insieme.
- **Categoria e progetto** vengono proposti in base agli acquisti precedenti dello stesso fornitore.
- **Ricavi** (`/sales`): le fatture emesse in XML entrano da sole, con progetto proposto se per quel cliente è
  sempre lo stesso. Da incassare è il totale con IVA, meno ritenute e split payment; gli incassi si segnano a
  mano, anche parziali. Il **Riepilogo** mostra ricavi, spese e margine per progetto.
- **File**: PDF e allegati stanno nel database (massimo 15 MB l'uno), quindi entrano nel backup.

Il repository è pubblico: fatture e prezzi reali stanno solo nel database, mai nei test.

## Struttura

```text
.
|-- app/                 # Applicazione FastAPI
|   |-- static/          # CSS e asset
|   |-- templates/       # Template Jinja
|   |-- Dockerfile
|   `-- requirements.txt
|-- docker-compose.yml
`-- .env.example
```
