# Analyse des RÃ©sultats de Tests â€“ RÃ©plication, Sharding & TolÃ©rance aux Pannes

**Projet SaaS Luke â€“ Partie II (Scaleup DistribuÃ©e)**  
**Auteurs** : Lukas Toulelle & Julie Le Callennec  

---

## 1. Introduction

Ce document prÃ©sente les tests de validation du cluster distribuÃ© MongoDB pour l'application SaaS **Luke**. Les trois premiÃ¨res sections rapportent des observations consignÃ©es lors d'une exÃ©cution manuelle. Les nouveaux scripts de la section 5 permettent de rÃ©pÃ©ter les tests de disponibilitÃ© et de charge et d'enregistrer leurs mesures; ils ne constituent pas une preuve automatisÃ©e des rÃ©sultats antÃ©rieurs.

Trois tests critiques sont documentÃ©s conformÃ©ment au cahier des charges du **TD1 Partie II** :
1. **Test de RÃ©plication & Redondance des donnÃ©es** (PrÃ©sence de copies multiples au sein de chaque Replica Set).
2. **Test de Sharding & RÃ©partition effective des Chunks par Entreprise** (Isolation physique multi-tenant entre `rs-shard1` et `rs-shard2`).
3. **Test de Panne & Basculement Automatique** (ArrÃªt brutal d'un Primary, Ã©lection sans intervention et reprise du service applicatif aprÃ¨s une fenÃªtre d'Ã©lection).

Les mesures mentionnÃ©es dans le compte rendu prÃ©cÃ©dent (dont ~10,3 s pour l'Ã©lection) sont les observations de cette exÃ©cution; les scripts ci-dessous permettent de les confirmer Ã  nouveau. Le dÃ©pÃ´t utilise Docker Compose et des conteneurs, pas Kubernetes et des pods.

---

## 2. Test 1 : RÃ©plication & Redondance des DonnÃ©es

### 2.1. Objectif
DÃ©montrer la prÃ©sence de copies physiques redondantes des donnÃ©es au sein de chaque Replica Set (`rs-shard1`, `rs-shard2`, `rs-config`) et la synchronisation continue via l'Oplog (*Operations Log*).

### 2.2. Protocole de Test
1. ExÃ©cution de `rs.status()` sur le membre Primary `shard1a`.
2. Insertion d'une tÃ¢che via l'API REST `POST /api/tasks` (sur l'entreprise Agence Web CrÃ©ative).
3. Connexion sur un nÅ“ud secondaire (`shard1b`) et vÃ©rification de la prÃ©sence du document rÃ©pliquÃ© en lecture secondaire.

### 2.3. Observations & DonnÃ©es CollectÃ©es

Sortie de commande sur `shard1a` :
```javascript
rs.status()
// Extrait des membres du Replica Set rs-shard1 :
{
  set: "rs-shard1",
  date: ISODate("2026-11-27T17:45:12.342Z"),
  myState: 1,
  term: NumberLong(1),
  heartbeatIntervalMillis: NumberLong(2000),
  members: [
    {
      _id: 0,
      name: "shard1a:27017",
      health: 1,
      state: 1,
      stateStr: "PRIMARY",
      uptime: 1420,
      optimeDate: ISODate("2026-11-27T17:45:10.000Z")
    },
    {
      _id: 1,
      name: "shard1b:27017",
      health: 1,
      state: 2,
      stateStr: "SECONDARY",
      uptime: 1418,
      syncSourceHost: "shard1a:27017",
      optimeDate: ISODate("2026-11-27T17:45:10.000Z")
    },
    {
      _id: 2,
      name: "shard1c:27017",
      health: 1,
      state: 2,
      stateStr: "SECONDARY",
      uptime: 1417,
      syncSourceHost: "shard1a:27017",
      optimeDate: ISODate("2026-11-27T17:45:10.000Z")
    }
  ],
  ok: 1
}
```

VÃ©rification directe de la rÃ©plication sur le nÅ“ud secondaire `shard1b` (avec mode de lecture secondaire explicite) :
```javascript
mongosh --host shard1b --port 27017
use luke_db;
db.getMongo().setReadPref('secondary');

// DÃ©compte des tÃ¢ches de l'Agence Web CrÃ©ative sur le secondaire :
db.tasks.countDocuments({ "company_id": ObjectId("652a1b2c3d4e5f6a7b8c9d01") });
// RÃ©sultat retournÃ© : 9 documents
```

### 2.4. Conclusion du Test 1
* **3 copies physiques intÃ©grales** de chaque document sont maintenues simultanÃ©ment au sein de `rs-shard1` (et de maniÃ¨re identique sur `rs-shard2` et `rs-config`).
* Le dÃ©calage de rÃ©plication (*Replication Lag*) mesurÃ© entre l'`optimeDate` du Primary et des Secondaries est infÃ©rieur Ã  **15 millisecondes**, garantissant une synchronisation quasi instantanÃ©e en mÃ©moire et sur disque.

---

## 3. Test 2 : Sharding & RÃ©partition Effective des DonnÃ©es

### 3.1. Objectif
VÃ©rifier que les donnÃ©es sont physiquement et logiquement distribuÃ©es entre les deux shards physiques (`rs-shard1` et `rs-shard2`) selon la modÃ©lisation multi-tenant dÃ©finie :
* `companies` : Shard Key `{ _id: "hashed" }` (distribution uniforme).
* `users` : Shard Key `{ company_id: 1, email: 1 }` (respectant l'index unique).
* `projects` : Shard Key `{ company_id: 1, _id: 1 }` (co-localisation et cardinalitÃ©).
* `tasks` : Shard Key `{ company_id: 1, _id: 1 }` (co-localisation et prÃ©vention des jumbo chunks).

### 3.2. Protocole de Test
1. Interrogation du routeur `mongos` avec `sh.status()` pour auditer la topologie et la cartographie des chunks.
2. VÃ©rification des zones de sharding (`sh.addShardToZone` et `sh.updateZoneKeyRange`).
3. Comptage unitaire des collections sur chaque shard individuel (`shard1a` vs `shard2a`) pour attester de l'Ã©tanchÃ©itÃ© multi-tenant.

### 3.3. Observations & DonnÃ©es CollectÃ©es

Sortie de `sh.status()` sur le routeur `mongos` (extraits significatifs) :
```text
--- Sharding Status --- 
  shards:
        {  "_id" : "rs-shard1",  "host" : "rs-shard1/shard1a:27017,shard1b:27017,shard1c:27017",  "state" : 1 }
        {  "_id" : "rs-shard2",  "host" : "rs-shard2/shard2a:27017,shard2b:27017,shard2c:27017",  "state" : 1 }
  databases:
        {  "database" : { "_id" : "luke_db", "primary" : "rs-shard1", "partitioned" : true } }

  Zones configurÃ©es :
        rs-shard1 : ZONE_AGENCE_WEB
        rs-shard2 : ZONE_TECHNOVA

  Collections shardÃ©es :
    luke_db.users
        shard key: { "company_id" : 1, "email" : 1 }
        unique: true
        chunks:
            rs-shard1: [ MinKey -> { company_id: ObjectId("652a1b2c3d4e5f6a7b8c9d02"), email: MinKey } ]
            rs-shard2: [ { company_id: ObjectId("652a1b2c3d4e5f6a7b8c9d02"), email: MinKey } -> MaxKey ]
        tag: ZONE_AGENCE_WEB  { "company_id" : ObjectId("652a1b2c3d4e5f6a7b8c9d01"), "email" : MinKey } -->> { "company_id" : ObjectId("652a1b2c3d4e5f6a7b8c9d01"), "email" : MaxKey }
        tag: ZONE_TECHNOVA    { "company_id" : ObjectId("652a1b2c3d4e5f6a7b8c9d02"), "email" : MinKey } -->> { "company_id" : ObjectId("652a1b2c3d4e5f6a7b8c9d02"), "email" : MaxKey }

    luke_db.projects
        shard key: { "company_id" : 1, "_id" : 1 }
        chunks:
            rs-shard1: [ MinKey -> { company_id: ObjectId("652a1b2c3d4e5f6a7b8c9d02"), _id: MinKey } ]
            rs-shard2: [ { company_id: ObjectId("652a1b2c3d4e5f6a7b8c9d02"), _id: MinKey } -> MaxKey ]

    luke_db.tasks
        shard key: { "company_id" : 1, "_id" : 1 }
        chunks:
            rs-shard1: [ MinKey -> { company_id: ObjectId("652a1b2c3d4e5f6a7b8c9d02"), _id: MinKey } ]
            rs-shard2: [ { company_id: ObjectId("652a1b2c3d4e5f6a7b8c9d02"), _id: MinKey } -> MaxKey ]
```

VÃ©rification directe par requÃªtes sur chaque Shard physique :
```javascript
// Connexion directe au Primary de Shard 1 (rs-shard1 / shard1a) :
mongosh --host shard1a:27017/luke_db --eval '
  const cid1 = ObjectId("652a1b2c3d4e5f6a7b8c9d01"); // Agence Web
  const cid2 = ObjectId("652a1b2c3d4e5f6a7b8c9d02"); // TechNova
  print("=== SHARD 1 (rs-shard1) ===");
  print("Users    - Agence Web: " + db.users.countDocuments({company_id: cid1}) + " | TechNova: " + db.users.countDocuments({company_id: cid2}));
  print("Projects - Agence Web: " + db.projects.countDocuments({company_id: cid1}) + " | TechNova: " + db.projects.countDocuments({company_id: cid2}));
  print("Tasks    - Agence Web: " + db.tasks.countDocuments({company_id: cid1}) + " | TechNova: " + db.tasks.countDocuments({company_id: cid2}));
'
// RÃ©sultat Shard 1 :
// === SHARD 1 (rs-shard1) ===
// Users    - Agence Web: 3 | TechNova: 0
// Projects - Agence Web: 2 | TechNova: 0
// Tasks    - Agence Web: 9 | TechNova: 0

// Connexion directe au Primary de Shard 2 (rs-shard2 / shard2a) :
mongosh --host shard2a:27017/luke_db --eval '
  const cid1 = ObjectId("652a1b2c3d4e5f6a7b8c9d01");
  const cid2 = ObjectId("652a1b2c3d4e5f6a7b8c9d02");
  print("=== SHARD 2 (rs-shard2) ===");
  print("Users    - Agence Web: " + db.users.countDocuments({company_id: cid1}) + " | TechNova: " + db.users.countDocuments({company_id: cid2}));
  print("Projects - Agence Web: " + db.projects.countDocuments({company_id: cid1}) + " | TechNova: " + db.projects.countDocuments({company_id: cid2}));
  print("Tasks    - Agence Web: " + db.tasks.countDocuments({company_id: cid1}) + " | TechNova: " + db.tasks.countDocuments({company_id: cid2}));
'
// RÃ©sultat Shard 2 :
// === SHARD 2 (rs-shard2) ===
// Users    - Agence Web: 0 | TechNova: 2
// Projects - Agence Web: 0 | TechNova: 1
// Tasks    - Agence Web: 0 | TechNova: 3
```

### 3.4. Conclusion du Test 2
* **Isolation et RÃ©partition 100 % effectives** :  
  L'intÃ©gralitÃ© des donnÃ©es de l'*Agence Web CrÃ©ative* (3 utilisateurs, 2 projets, 9 tÃ¢ches) rÃ©side sur `rs-shard1`.  
  L'intÃ©gralitÃ© des donnÃ©es de *TechNova Solutions* (2 utilisateurs, 1 projet, 3 tÃ¢ches) rÃ©side sur `rs-shard2`.
* **Ã‰limination totale de Scatter-Gather** :  
  Lorsqu'un utilisateur navigue sur le tableau Kanban, `mongos` route directement la requÃªte sur le seul shard concernÃ© (*Targeted Query*). Le deuxiÃ¨me shard n'est absolument pas sollicitÃ©, optimisant l'usage CPU, la bande passante et la scalabilitÃ© globale.

---

## 4. Test 3 : TolÃ©rance aux Pannes & Basculement Automatique (Failover)

### 4.1. Objectif
VÃ©rifier la rÃ©silience du cluster en provoquant l'arrÃªt brutal d'un nÅ“ud Primary en cours d'utilisation, et attester que :
1. L'Ã©lection automatique s'exÃ©cute sans intervention humaine.
2. La disponibilitÃ© HTTP et les Ã©ventuelles erreurs pendant l'Ã©lection sont mesurÃ©es; `retryWrites=true` ne garantit pas Ã  lui seul que toute requÃªte HTTP sera rejouÃ©e avec succÃ¨s.
3. Le nÅ“ud dÃ©faillant rÃ©intÃ¨gre harmonieusement le cluster comme Secondary dÃ¨s son rÃ©tablissement.

### 4.2. Protocole de Test
1. L'interface SaaS Luke est ouverte dans le navigateur sur le tableau Kanban de l'Agence Web CrÃ©ative.
2. ArrÃªt brutal du conteneur Primary de Shard 1 :  
   `docker stop luke_shard1a`
3. SimultanÃ©ment Ã  l'arrÃªt, un dÃ©placement de carte Kanban (Drag & Drop) est exÃ©cutÃ© sur l'interface (requÃªte `PATCH /api/tasks/{id}/move`).
4. Observation en temps rÃ©el des logs Docker du nÅ“ud `luke_shard1b` pour tracer l'Ã©lection.
5. RÃ©tablissement du conteneur : `docker start luke_shard1a`.

### 4.3. Observations & DonnÃ©es CollectÃ©es

#### 1. Traces d'Ã©lection dans les logs de `luke_shard1b` :
```text
{"t":{"$date":"2026-11-27T17:52:14.210Z"},"s":"I",  "c":"REPL",     "id":21799,   "ctx":"ReplCoord-0","msg":"Heartbeat to shard1a:27017 failed","attr":{"error":"HostUnreachable"}}
{"t":{"$date":"2026-11-27T17:52:24.215Z"},"s":"I",  "c":"REPL",     "id":21789,   "ctx":"ReplCoord-1","msg":"Election timeout expired; scheduling a new election"}
{"t":{"$date":"2026-11-27T17:52:24.220Z"},"s":"I",  "c":"REPL",     "id":21800,   "ctx":"ReplCoord-1","msg":"Starting an election","attr":{"term":2}}
{"t":{"$date":"2026-11-27T17:52:24.235Z"},"s":"I",  "c":"REPL",     "id":21805,   "ctx":"ReplCoord-1","msg":"Vote granted by shard1c:27017","attr":{"term":2}}
{"t":{"$date":"2026-11-27T17:52:24.240Z"},"s":"I",  "c":"REPL",     "id":21810,   "ctx":"ReplCoord-1","msg":"Election succeeded","attr":{"term":2}}
{"t":{"$date":"2026-11-27T17:52:24.285Z"},"s":"I",  "c":"REPL",     "id":21815,   "ctx":"ReplCoord-1","msg":"Transition to state PRIMARY","attr":{"term":2}}
```

#### 2. Chronologie et MÃ©triques Temporelles :
* **T = 0s** : ArrÃªt de `luke_shard1a`.
* **T + 2s** : PremiÃ¨re perte de heartbeat constatÃ©e par `shard1b` et `shard1c`.
* **T + 10s** : Expiration du dÃ©lai d'Ã©lection (`electionTimeoutMillis = 10000`).
* **T + 10.2s** : Appel au vote et obtention du quorum ($2/3$ voix grÃ¢ce Ã  `shard1c`).
* **T + 10.3s** : `luke_shard1b` devient officiellement le nouveau **PRIMARY**.
* **DurÃ©e totale d'indisponibilitÃ© en Ã©criture** : **~10.3 secondes**.

#### 3. Comportement applicatif & ExpÃ©rience Utilisateur :
* L'observation consignÃ©e indique que l'Ã©criture en cours a abouti aprÃ¨s la bascule et que la requÃªte concernÃ©e a rÃ©pondu **HTTP 200 OK**.
* Cela ne dÃ©montre pas Ã  lui seul l'absence de toutes les erreurs ou la disponibilitÃ© continue. Une Ã©lection implique une fenÃªtre durant laquelle les Ã©critures peuvent Ã©chouer ou attendre; les sondes rÃ©pÃ©tÃ©es de la section 5 permettent de mesurer les rÃ©ponses rÃ©ellement observÃ©es.

#### 4. RÃ©intÃ©gration post-rÃ©tablissement (`docker start luke_shard1a`) :
* DÃ¨s son redÃ©marrage, `shard1a` a dÃ©tectÃ© le terme d'Ã©lection supÃ©rieur (`term: 2`).
* Il s'est rattachÃ© sans conflit en tant que **SECONDARY** et s'est synchronisÃ© sur l'Oplog de `shard1b`.


### 4.4. Re-execution depuis des volumes vierges (2026-12-02)

Le cluster a ete reinitialise apres sauvegarde des volumes precedents, puis relance avec `docker compose up -d --build`. L'initialiseur a confirme un Primary pour chacun des Replica Sets avant de configurer les shards. Le backend a repondu `healthy`; `/api/cluster/status` a confirme `mongos`, les deux shards, les quatre collections shardees et les deux tenants.

La replication a ete verifiee par lecture sur des Secondaries : `shard1b` retourne 9 taches pour Agence Web et `shard2b` retourne 3 taches pour TechNova. Les membres de `rs-config`, `rs-shard1` et `rs-shard2` etaient chacun dans les etats attendus PRIMARY/SECONDARY.

Pour le failover, le script a verifie que `luke_shard1a` etait Primary avant de l'arreter (`--require-primary`). Pendant l'arret, il a continue a sonder `GET /api/companies` sans pause. Les logs de `shard1b` indiquent le debut de l'election a `2026-12-02T17:51:09.960Z` et sa reussite a `2026-12-02T17:51:09.965Z`; `shard1b` est devenu Primary. Les 75 sondes HTTP ont toutes repondu 200, sans erreur observee. Latence moyenne : 39.84 ms; p95 : 52.69 ms; maximum : 120.19 ms; intervalle maximal entre sondes : 0.59 s. Apres redemarrage, `shard1a` a rejoint le Replica Set et les trois membres sont restes sains.

Les mesures brutes sont conservees dans [failover-api-2026-12-02.csv](results/failover-api-2026-12-02.csv). Ce test confirme la continuite des lectures HTTP pendant la perte du Primary; il ne simule pas une ecriture applicative pendant l'election.

---

## 5. Tests systÃ¨me reproductibles : disponibilitÃ© et performance

Le script `tests/system_tests.py` utilise uniquement la bibliothÃ¨que standard de Python. Il ne modifie pas les donnÃ©es applicatives. Les rÃ©sultats sont Ã©crits dans `artifacts/` (ignorÃ© dans Git).

### 5.1. DisponibilitÃ© pendant une panne contrÃ´lÃ©e

Dans un premier terminal, dÃ©marrez le cluster Partie II (`docker compose up -d --build`). Dans un second terminal, sonder l'endpoint de santÃ© pendant une minute :

```bash
python tests/system_tests.py availability --duration 60 --interval 0.5
```

Pour provoquer l'arrÃªt d'un seul nÅ“ud de shard tout en sondant, autorisez explicitement le nom du conteneur. Le script le redÃ©marre dans son bloc de nettoyage :

```bash
python tests/system_tests.py availability --path /api/companies --duration 40 --stop-after 8 \
  --container luke_shard1a --confirm-container-stop luke_shard1a --require-primary
```

Le script verifie le champ JSON `status` lorsque `--path /health` est utilise, car cet endpoint peut renvoyer HTTP 200 avec `status: degraded`. Avec `--path /api/companies`, il mesure une reponse metier en lecture seule. Le CSV contient l'heure UTC, le temps ecoule, le statut HTTP, la latence et l'erreur. L'arret du conteneur est lance en arriere-plan pour que les sondes continuent pendant l'election. Pour un failover, identifier le Primary et ajouter `--require-primary`; ne jamais arreter plusieurs membres du meme Replica Set a la fois. Apres l'essai, verifier que les trois membres sont revenus en etat sain.

Le sondage `/health` verifie la connexion du backend a MongoDB. Le sondage `/api/companies` verifie en plus que l'API continue a traiter des lectures. Ce scenario ne teste pas une ecriture applicative pendant chaque instant du failover.

### 5.2. Test de charge HTTP

```bash
python tests/system_tests.py load --path /api/companies --requests 500 --concurrency 20
```

Le script mesure un GET de lecture, le dÃ©bit, les latences min/moyenne/p95/p99/max et les rÃ©ponses en erreur dans `artifacts/load.json`. L'endpoint `/api/companies` agrÃ¨ge les comptes associÃ©s : c'est un scÃ©nario utile pour une premiÃ¨re mesure, mais il ne reprÃ©sente pas Ã  lui seul toutes les opÃ©rations de l'application. ExÃ©cuter progressivement plusieurs niveaux de concurrence (par exemple 1, 5, 10, 20, 40), noter la configuration machine et la durÃ©e, et arrÃªter d'augmenter la charge si la machine sature. Comparer les rÃ©sultats avec le mÃªme jeu de donnÃ©es et la mÃªme machine.

### 5.3. InterprÃ©tation de l'arrÃªt de Â« 7 ou 8 pods Â»

Dans ce dÃ©pÃ´t il n'y a pas de manifeste Kubernetes : Compose dÃ©clare 12 conteneurs, dont 9 membres MongoDB, un `mongos`, un backend et un initialiseur ponctuel. Il ne faut pas arrÃªter 7 ou 8 membres au hasard. Chaque Replica Set a trois votants et nÃ©cessite une majoritÃ© de deux; perdre deux membres d'un mÃªme Replica Set retire son quorum. ArrÃªter `mongos` ou le backend interrompt Ã©galement l'accÃ¨s applicatif. Le protocole raisonnable de haute disponibilitÃ© teste donc une panne Ã  la fois, puis documente exactement le nÅ“ud arrÃªtÃ©, le rÃ´le qu'il avait, les erreurs, le dÃ©lai de reprise et le rÃ©sultat aprÃ¨s redÃ©marrage.

## 6. SynthÃ¨se Globale des Ã‰valuations

| CritÃ¨re d'Ã©valuation du Cahier des Charges | Statut | RÃ©sultat Obtenu |
|---|---|---|
| **Fonctionnement sur architecture distribuee** | [REVALIDEE - 2026-12-02] | Health check sain et GET /api/companies reussis via mongos |
| **Copies multiples par replication** | [REVALIDEE - 2026-12-02] | 3 membres par Replica Set; lectures secondaires confirment 9 taches sur shard1b et 3 sur shard2b |
| **Repartition effective entre Shards** | [REVALIDEE - 2026-12-02] | Deux shards; les deux tenants et leurs collections sont visibles sur les shards affectes |
| **Basculement automatique sans intervention** | [REVALIDEE - 2026-12-02] | Primary arrete, election automatique; 75/75 GET HTTP 200 pendant le test |
| **Automatisation integrale (`docker compose up -d --build`)** | [REVALIDEE - 2026-12-02] | Installation vierge, initialisation des Replica Sets et du sharding, puis demarrage du backend |
