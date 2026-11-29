---
name: rpsd-config-bundle
description: Prepara o revisiona con rpsd-tools un bundle di profilo tecnico per rpsd-config. Usala per generare lo ZIP, verificare il riuso fra consegne o diagnosticare conflitti di identità e versione prima del seeding.
---

# Preparare un bundle di profilo tecnico per Rapsodia

Con `rpsd-tools` 0.8.0 ogni ZIP `config-bundle-v1` descrive un profilo completo. Contiene `bundle.json` e, sotto `assets/`, i file dichiarati, compresi quelli che Config potrà riusare. Prepara le modifiche nelle sorgenti di Tools e rigenera lo ZIP. L'archivio verificato in Config è quello da consegnare. [Formato del bundle](https://github.com/Agenzia-TPL/rpsd-tools/blob/2b39cc9d388ccbf5b3f6613121fc9266d6460ee5/contracts/config-bundle.schema.json)

## 1. Definire il profilo e i componenti condivisi

In `inputs/flows.yaml` dichiara il codice di base del profilo, il nome, la descrizione, l'orchestratore e un flow di input per ciascun dataset. Per un nuovo profilo irlandese, ad esempio, usa `profile.code: netex-ireland`. Tools aggiunge il suffisso di versione. La release di Tools, la versione del profilo e la versione di ciascun asset sono distinte.

| Componente | Come prepararlo |
| --- | --- |
| Dataset logico | In `inputs/datasets.yaml`, riusa il `config_code` e i testi canonici del dataset condiviso. Metti le differenze tecniche, come il pacchetto XSD applicabile, nella specifica versionata. Un codice diverso identifica un altro dataset anche nel trasporto. |
| Asset XSD | Fissa il pacchetto e il manifest in `references/xsd/`. Per riusare un asset devono coincidere tipo, codice, versione, metadati e SHA-256 dell'intero ZIP. Anche un diverso confezionamento può cambiare il digest a parità di file XSD. |
| Regole e indicatori | Collega le regole in `rules/` ai requisiti di `inputs/requirements.yaml` e alle fixture in `fixtures/`. Definisci indicatori e dimensioni in `inputs/catalog.yaml`, includendo i prerequisiti. Se cambia la definizione di una regola, aggiorna la sua versione e registra la revisione con `uv run rpsd-tools validation-rules lock` dopo il controllo. |

Usa lo stesso `bundle/versions.lock.yaml` per le consegne che devono convivere. Tools conserva i campi di identità registrati alla prima consegna e assegna le versioni in base alle impronte. Quando cambia un componente versionato, controlla anche i riferimenti nelle specifiche, nelle regole, negli indicatori, nei flow e nel profilo. [Regole di versione e di identità](https://github.com/Agenzia-TPL/rpsd-tools/blob/2b39cc9d388ccbf5b3f6613121fc9266d6460ee5/openspec/specs/config-bundle/spec.md#requirement-registro-delle-consegne)

## Preparare un bundle per un'istanza con la 042

Usa l'export locale di Config oppure acquisisci la baseline dalla base API dell'istanza con `rpsd-tools config-bundle fetch-baseline`. In entrambi i casi puoi fermarti dopo aver letto il file. Per riprendere esegui `generate --target <istanza> --baseline <file> --out profilo.zip`. Tools verifica l'istanza e l'integrità dello snapshot, cerca i riusi anche fra le versioni più vecchie e riporta le chiavi che richiedono una scelta esplicita. Con `--choices scelte.json` puoi fissare la corrispondenza prima di ripetere il comando. La modalità per destinazione ricava le versioni dal file selezionato.

Usa `--report validazione.json` per il report di controllo. Per conservare la consegna, passa lo ZIP e la baseline originale a `config-bundle archive`. Per verificare lo stato corrente di Config prosegui con l'anteprima del punto 3. Il punto 2 descrive il percorso con il registro globale. [Export locale e autorizzazioni](../../USAGE.md#esportare-il-catalogo-tecnico-per-il-seeding-042)

## 2. Generare lo ZIP in Tools

Esegui dalla radice di `rpsd-tools` con gli input del profilo pronti. Nell'esempio la consegna precedente è FID 0.8.0. Sostituisci il percorso con la consegna pertinente. Per la prima consegna ometti `--previous`.

```bash
out=$(mktemp -d)
bundle="$out/profilo.zip"
uv run rpsd-tools config-input check
uv run rpsd-tools validation-rules check
uv run rpsd-tools config-bundle generate --out "$bundle" \
  --previous bundle/deliveries/fid-0.8.0.zip --report "$out/tools.json"
```

Verifica l'esito del comando e il report, inclusi gli avvisi sulla provenienza del produttore. Per controllare uno ZIP già ricevuto usa `uv run rpsd-tools config-bundle check "$bundle" --format json`, aggiungendo `--previous` con il percorso del bundle da confrontare, quando disponibile. Questo controllo confronta le consegne su disco. Il confronto con i record installati avviene in Config.

## 3. Verificare lo ZIP sul catalogo di destinazione

Dall'ambiente di `rpsd-config`, imposta `bundle` al percorso dello stesso ZIP e `actor` al nome di un amministratore di piattaforma. Se Tools e Config girano in container distinti, rendi lo ZIP leggibile nel container Config.

```bash
uv run manage preview_technical_profile_bundle \
  --bundle "$bundle" --actor "$actor" --report /tmp/config-preview.json
```

L'anteprima è in sola lettura e salta il controllo remoto Prefect. Per un profilo nuovo, verifica che `processing_profile` abbia azione `create`, che i componenti condivisi risultino `reuse` e che il report sia accettato. Se Config segnala un conflitto, leggi sezione, chiave e campo nel report.

- **Stesso dataset, testi diversi.** Confronta nome e descrizione nel catalogo e nel registro Tools. Concorda i valori canonici dei dati preesistenti prima di rigenerare. Per una chiave già registrata, il generatore riprende i testi dal registro anche se hai modificato lo YAML degli input.
- **Stesso asset e versione, checksum diverso.** Confronta gli archivi completi. Per riusare la versione esistente occorre riprodurre l'asset registrato. Per consegnare byte diversi nella stessa famiglia, verifica prima che il registro Tools rifletta le versioni già occupate in Config. Risolvi con i due referenti eventuali divergenze storiche, quindi rigenera e verifica la nuova versione e i riferimenti che la usano.

Nel collaudo FID 0.8.0 i cinque conflitti sui dataset riguardavano i testi di `netex`, `siri-et`, `siri-pt`, `siri-sx` e `siri-vm`. I due conflitti sugli XSD riguardavano `netex-it-lev5-schema@1` e `siri-2-2-1-schema@1`. Gli XSD interni coincidevano, ma gli ZIP già in Config contenevano anche `manifest.json`. Il derivato locale ha riusato i testi esistenti e dichiarato gli ZIP di Tools come asset versione 2. La numerazione di una nuova consegna dipende dal registro e dal catalogo su cui dovrà convivere.

Dopo la verifica e l'approvazione della consegna, dalla radice di Tools registra **lo stesso ZIP** con `uv run rpsd-tools config-bundle lock "$bundle"`. Conserva la consegna, il registro aggiornato e il report per il confronto successivo.

## 4. Collaudare la convivenza di più bundle

Per verificare il ciclo di vita, usa un DB di prova appena migrato. Nell'admin **Import bundle**, importa e applica in modalità Test le consegne in ordine. Conserva gli ID degli import. [Operazioni disponibili in Config](../../USAGE.md#import-di-un-bundle-di-profilo-tecnico-041)

| Prova | Esito atteso |
| --- | --- |
| Applica `001`, poi `002` e `003` con componenti in comune | Ogni profilo nuovo viene creato in bozza. I componenti identici già presenti vengono riusati. Una nuova anteprima dello stesso ZIP mostra solo riusi. |
| Esegui l'anteprima di pulizia di `001`, esamina i candidati e applicala | I record di bozza esclusivi ed eliminabili di `001` vengono rimossi. I componenti richiesti da `002` o `003` restano. |
| Ripeti l'anteprima degli ZIP `002` e `003` | Entrambi i report sono accettati, con solo riusi, zero creazioni e zero conflitti. |

Config conserva il registro, i report, lo ZIP importato e gli asset salvati, anche quando un file era usato soltanto da `001`. La rimozione fisica degli asset inutilizzati richiede una funzione ulteriore. La pubblicazione operativa del profilo richiede anche la verifica dei deployment in Prefect.
