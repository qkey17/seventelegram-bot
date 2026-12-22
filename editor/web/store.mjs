import {DRAFT_SCHEMA, VERSION} from "./model.mjs";

function request(result) {
    return new Promise((resolve, reject) => {
        result.onsuccess = () => resolve(result.result);
        result.onerror = () => reject(result.error);
    });
}

export async function openStore(workspace) {
    const open = indexedDB.open(workspace ? "7tg-emoji-editor-" + workspace : "7tg-emoji-editor", 2);
    open.onupgradeneeded = event => {
        if (event.oldVersion === 0) {
            open.result.createObjectStore("drafts", {keyPath: "id"});
            open.result.createObjectStore("assets");
            open.result.createObjectStore("meta");
        }
        open.result.createObjectStore("prepared");
    };
    const db = await request(open);
    db.onversionchange = () => db.close();
    return {
        async list() {
            const drafts = await request(db.transaction("drafts").objectStore("drafts").getAll());
            return drafts.filter(draft => draft.schema === DRAFT_SCHEMA && draft.version === VERSION)
                .sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
        },
        async load(id) { return request(db.transaction("drafts").objectStore("drafts").get(id)); },
        async asset(id) { return request(db.transaction("assets").objectStore("assets").get(id)); },
        async prepared(id) { return request(db.transaction("prepared").objectStore("prepared").get(id)); },
        remember(id, value) {
            return new Promise((resolve, reject) => {
                const tx = db.transaction("prepared", "readwrite");
                tx.oncomplete = resolve;
                tx.onabort = () => reject(tx.error);
                tx.objectStore("prepared").put(value, id);
            });
        },
        async active() { return request(db.transaction("meta").objectStore("meta").get("active")); },
        save(draft, expect, assets = []) {
            return new Promise((resolve, reject) => {
                const tx = db.transaction(["drafts", "assets", "meta"], "readwrite");
                const store = tx.objectStore("drafts");
                let conflict = false;
                tx.oncomplete = () => resolve(draft.revision);
                tx.onabort = () => reject(new Error(conflict ? "draft_conflict" : "storage_failed"));
                const read = store.get(draft.id);
                read.onsuccess = () => {
                    if ((read.result?.revision ?? null) !== expect) {
                        conflict = true;
                        tx.abort();
                        return;
                    }
                    for (const [id, data] of assets) tx.objectStore("assets").add(data, id);
                    store.put(draft);
                    tx.objectStore("meta").put(draft.id, "active");
                };
            });
        },
        select(id) {
            const tx = db.transaction("meta", "readwrite");
            return request(tx.objectStore("meta").put(id, "active"));
        }
    };
}
