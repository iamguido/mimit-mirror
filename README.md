# MIMIT mirror e storico carburanti

Raccolta nazionale dei CSV ufficiali dei prezzi al pubblico e dell'anagrafica degli impianti attivi.
Fonte: [MIMIT Open Data](https://www.mimit.gov.it/it/open-data/elenco-dataset/carburanti-prezzi-praticati-e-anagrafica-degli-impianti).

## Aggiornamenti

GitHub Actions tenta il download alle **08:42, 09:07 e 12:17 Europe/Rome**. Le esecuzioni possono partire in ritardo. Il workflow si avvia anche dopo le modifiche allo script e può essere lanciato manualmente.
I tre tentativi per esecuzione non sovrascrivono dati validi con file parziali, discordanti, futuri o più vecchi.
I CSV rimangono nel formato originale. Non si presume che la data del commit sia la data MIMIT.

- `latest/prezzo_alle_8.csv`, `latest/anagrafica_impianti_attivi.csv`: ultima coppia valida
- `latest/latest.json`: data estrazione e data pubblicazione sul mirror, checksum e conteggi
- `latest/status.json`: ultimo tentativo, data restituita dal MIMIT (se verificabile), ritardo ed eventuale errore
- `history/AAAA/MM/AAAA-MM-GG/<hash>/`: copie originali dei due CSV e manifest immutabile per coppia esatta; eventuali revisioni nella stessa giornata sono conservate.
- Primo recupero: i commit storici con una coppia coerente vengono importati. I giorni mai acquisiti non possono essere ricostruiti.

## Database SQLite

Da un clone aggiornato con Python 3.11+ (senza dipendenze esterne):

    python3 scripts/mimit.py build-db --out mimit.sqlite

Per limitarsi a un periodo:

    python3 scripts/mimit.py build-db --from 2026-12-01 --to 2026-12-31 --out dicembre.sqlite

In GitHub → Actions → MIMIT - storico prezzi e database → Run workflow, selezionare `rebuild_database`. Al termine, scaricare l'artefatto `mimit-database` (disponibile 7 giorni, rigenerabile). Il database non viene versionato come file binario crescente; lo storico originale rimane nel repository.

Tabelle:
- `snapshots`: data estrazione, revisione, provenienza, data acquisizione e conteggi.
- `stations`: anagrafica completa di ogni rilevazione nazionale.
- `prices`: tutte le comunicazioni, carburanti e modalità; prezzo originale, prezzo in millesimi ove rappresentabile e timestamp originale/normalizzato.
- `import_issues`: righe riparate o non interpretabili (testo originale e motivazione). I CSV originali rimangono intatti. Un alto numero di anomalie blocca la pubblicazione.
- `daily_revisions`: ultima revisione conosciuta per ogni data.
- `daily_prices`: prezzi con anagrafica della stessa revisione, inclusi record senza corrispondenza.

Esempio: prezzo minimo self per marchio e data a Cesena:

```sql
SELECT extraction_date, bandiera, carburante,
       MIN(prezzo_millesimi)/1000.0 AS minimo
FROM daily_prices
WHERE comune='CESENA' AND provincia='FC' AND is_self=1
  AND carburante IN ('Benzina','Gasolio') AND prezzo_millesimi>0
GROUP BY extraction_date, bandiera, carburante
ORDER BY extraction_date, carburante, minimo;
```

Per una media per singolo impianto, deduplicare prima per data, ID e carburante. Le quotazioni GPL/metano possono avere modalità differenti, da distinguere nell'analisi. I record originali non vengono eliminati dal database.

Lo storico aumenta nel tempo: il repository conserva tutti i CSV, sfruttando la deduplicazione dei blob Git per contenuti identici. Monitorare la crescita; se necessario, spostare gli archivi storici in storage dedicato in futuro.
