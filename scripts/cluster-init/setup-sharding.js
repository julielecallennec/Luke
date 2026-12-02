// Idempotently configure the Luke sharded cluster through mongos.
// Any unexpected error is allowed to terminate mongosh with a non-zero status,
// so cluster-init cannot report success after a partially applied setup.

const configDb = db.getSiblingDB("config");
const lukeDb = db.getSiblingDB("luke_db");

function ensureShard(shardName, connectionString) {
    const known = configDb.shards.findOne({ _id: shardName });
    if (!known) {
        const result = sh.addShard(connectionString);
        if (!result.ok) {
            throw new Error(`Could not add ${shardName}: ${JSON.stringify(result)}`);
        }
    }
    if (!configDb.shards.findOne({ _id: shardName })) {
        throw new Error(`Shard ${shardName} is missing from config.shards after registration`);
    }
    print(`Shard ready: ${shardName}`);
}

function ensureDatabaseExists() {
    const databaseMetadata = configDb.databases.findOne({ _id: "luke_db" });
    if (!databaseMetadata) {
        // Pick the Agence shard as the database primary for unsharded metadata
        // collections. Tenant data is still routed by the collection shard keys.
        const result = sh.enableSharding("luke_db", "rs-shard1");
        if (!result.ok) {
            throw new Error(`Could not create luke_db: ${JSON.stringify(result)}`);
        }
    }
    const verified = configDb.databases.findOne({ _id: "luke_db" });
    if (!verified) throw new Error("luke_db was not created in config.databases");
}

function sameShardKey(actual, expected) {
    if (!actual) return false;
    const actualKey = Object.keys(actual).map((field) => [field, actual[field]]);
    const expectedKey = Object.keys(expected).map((field) => [field, expected[field]]);
    return JSON.stringify(actualKey) === JSON.stringify(expectedKey);
}

function ensureShardedCollection(namespace, key, unique = false) {
    const existing = configDb.collections.findOne({ _id: namespace });
    if (existing) {
        if (!sameShardKey(existing.key, key) || Boolean(existing.unique) !== unique) {
            throw new Error(`Existing shard key for ${namespace} does not match the requested configuration`);
        }
        print(`Collection already sharded: ${namespace}`);
        return;
    }

    const result = sh.shardCollection(namespace, key, unique);
    if (!result.ok) {
        throw new Error(`Could not shard ${namespace}: ${JSON.stringify(result)}`);
    }
    const verified = configDb.collections.findOne({ _id: namespace });
    if (!verified || !sameShardKey(verified.key, key) || Boolean(verified.unique) !== unique) {
        throw new Error(`Could not verify shard key for ${namespace}`);
    }
    print(`Collection sharded: ${namespace}`);
}

function ensureShardZone(shardName, zoneName) {
    const shard = configDb.shards.findOne({ _id: shardName });
    if (!shard) throw new Error(`Cannot assign zone to unknown shard ${shardName}`);
    if (!(shard.tags || []).includes(zoneName)) {
        sh.addShardToZone(shardName, zoneName);
    }
    const verified = configDb.shards.findOne({ _id: shardName, tags: zoneName });
    if (!verified) throw new Error(`Zone ${zoneName} is not assigned to ${shardName}`);
}

function ensureZoneRange(namespace, min, max, zoneName) {
    const existing = configDb.tags.findOne({ ns: namespace, min, max, tag: zoneName });
    if (!existing) {
        sh.updateZoneKeyRange(namespace, min, max, zoneName);
    }
    if (!configDb.tags.findOne({ ns: namespace, min, max, tag: zoneName })) {
        throw new Error(`Could not verify zone range for ${namespace}`);
    }
}

function ensureChunkOnShard(namespace, min, targetShard) {
    const collectionMetadata = configDb.collections.findOne({ _id: namespace });
    if (!collectionMetadata) throw new Error(`Missing collection metadata for ${namespace}`);

    // MongoDB 7 stores chunk ownership by collection UUID (not namespace).
    const chunkFilter = { uuid: collectionMetadata.uuid, min };
    let chunk = configDb.chunks.findOne(chunkFilter);
    if (!chunk) {
        sh.splitAt(namespace, min);
        chunk = configDb.chunks.findOne(chunkFilter);
    }
    if (!chunk) throw new Error(`Could not create chunk boundary for ${namespace}`);
    if (chunk.shard !== targetShard) {
        sh.moveChunk(namespace, min, targetShard);
        chunk = configDb.chunks.findOne(chunkFilter);
    }
    if (!chunk || chunk.shard !== targetShard) {
        throw new Error(`Chunk for ${namespace} was not placed on ${targetShard}`);
    }
}

print("[1/5] Registering shard replica sets...");
ensureShard("rs-shard1", "rs-shard1/shard1a:27017,shard1b:27017,shard1c:27017");
ensureShard("rs-shard2", "rs-shard2/shard2a:27017,shard2b:27017,shard2c:27017");

print("[2/5] Ensuring luke_db exists...");
ensureDatabaseExists();

print("[3/5] Creating shard-key indexes and sharding collections...");
lukeDb.companies.createIndex({ _id: "hashed" });
lukeDb.users.createIndex({ company_id: 1, email: 1 }, { unique: true });
lukeDb.projects.createIndex({ company_id: 1, _id: 1 });
lukeDb.tasks.createIndex({ company_id: 1, _id: 1 });

ensureShardedCollection("luke_db.companies", { _id: "hashed" });
ensureShardedCollection("luke_db.users", { company_id: 1, email: 1 }, true);
ensureShardedCollection("luke_db.projects", { company_id: 1, _id: 1 });
ensureShardedCollection("luke_db.tasks", { company_id: 1, _id: 1 });

print("[4/5] Configuring tenant zones and key ranges...");
ensureShardZone("rs-shard1", "ZONE_AGENCE_WEB");
ensureShardZone("rs-shard2", "ZONE_TECHNOVA");

const agenceId = ObjectId("652a1b2c3d4e5f6a7b8c9d01");
const technovaId = ObjectId("652a1b2c3d4e5f6a7b8c9d02");
const zoneRanges = [
    { namespace: "luke_db.tasks", field: "_id" },
    { namespace: "luke_db.projects", field: "_id" },
    { namespace: "luke_db.users", field: "email" },
];

for (const { namespace, field } of zoneRanges) {
    ensureZoneRange(
        namespace,
        { company_id: agenceId, [field]: MinKey },
        { company_id: agenceId, [field]: MaxKey },
        "ZONE_AGENCE_WEB"
    );
    ensureZoneRange(
        namespace,
        { company_id: technovaId, [field]: MinKey },
        { company_id: technovaId, [field]: MaxKey },
        "ZONE_TECHNOVA"
    );
}

print("[5/5] Ensuring initial tenant chunks are on their assigned shards...");
for (const { namespace, field } of zoneRanges) {
    ensureChunkOnShard(namespace, { company_id: technovaId, [field]: MinKey }, "rs-shard2");
}

// Final assertions make a partial initialization fail the one-shot service.
for (const namespace of [
    "luke_db.companies", "luke_db.users", "luke_db.projects", "luke_db.tasks",
]) {
    if (!configDb.collections.findOne({ _id: namespace })) {
        throw new Error(`Final validation failed: ${namespace} is not sharded`);
    }
}
print("Cluster sharding configuration verified successfully.");
