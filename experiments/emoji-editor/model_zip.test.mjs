import test from "node:test";
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {applyLabels, ensureCapacity, filterItems, makeManifest, mergeRemote, moveBefore, moveToIndex,
    newDraft, parseEmojis, readManifest} from "../../editor/web/model.mjs";
import {buildZip, extractZip, indexZip} from "../../editor/web/zip.mjs";

const allowed = new Set(JSON.parse(await readFile(new URL("../../editor/web/emoji.json", import.meta.url))).items);
const id = "01M5SXSSG9QE3YT2P21T4HVJGH";
const makeSet = size => ({setId: id, version: "2026-12-20", fingerprint: "one", total: size,
    items: Array.from({length: size}, (_, key) => ({key: String(key), name: "Emoji " + key,
        emoteId: id, animated: key % 2 === 0, variants: [], error: null}))});

test("large 7TV collection, refresh, exclusion, labels, and order", () => {
    const draft = newDraft("Example");
    const original = makeSet(583);
    assert.equal(mergeRemote(draft, original).added, 583);
    const first = draft.items[0].id;
    applyLabels(draft.items, new Set([first]), "👩🏽‍💻 ❤️ 🇰🇿", false, allowed);
    draft.items[0].included = false;
    assert.equal(filterItems(draft.items, "👩🏽‍💻", "7tv", "excluded").length, 1);
    assert.equal(moveToIndex(draft.items, first, 582), true);
    const update = makeSet(584);
    update.fingerprint = "two";
    update.items[0].name = "Renamed";
    assert.equal(mergeRemote(draft, update).changed, true);
    assert.equal(draft.items[582].id, first);
    assert.equal(draft.items[582].name, "Renamed");
    assert.equal(draft.items[582].included, false);
    assert.deepEqual(draft.items[582].emojis, ["👩🏽‍💻", "❤️", "🇰🇿"]);
    moveBefore(draft.items, first, draft.items[0].id);
    assert.equal(draft.items[0].id, first);
    const replacement = makeSet(584);
    replacement.items[0] = {...replacement.items[0], key: "different"};
    mergeRemote(draft, replacement);
    assert.equal(draft.items[0].state, "unavailable");
    assert.throws(() => ensureCapacity(draft, 1200, 0), /draft_quota/);
});

test("emoji lists reject broken graphemes and bulk operations are atomic", () => {
    assert.deepEqual(parseEmojis("👩🏽‍💻, ❤️ 🇰🇿", allowed), ["👩🏽‍💻", "❤️", "🇰🇿"]);
    for (const input of ["a", "🏽", "❤", "👩🏽‍"]) assert.throws(() => parseEmojis(input, allowed), /emoji_invalid/);
    const first = {id: "a", emojis: []}, second = {id: "b", emojis: [...allowed].slice(0, 20)};
    assert.throws(() => applyLabels([first, second], new Set(["a", "b"]), ["💜"], true, allowed), /emoji_invalid/);
    assert.deepEqual(first.emojis, []);
});

test("ordered portable manifest, ZIP roundtrip and bounded verified extraction", async () => {
    const draft = newDraft("Example");
    mergeRemote(draft, makeSet(2));
    const blob = new Blob([new Uint8Array([7, 84, 71])]);
    const result = new Map([[draft.items[1].id, {file: "party.webp", status: "ready", hash: "same"}]]);
    const manifest = makeManifest(draft, result);
    assert.deepEqual(manifest.items.map(item => item.status), ["pending", "ready"]);
    const archive = await buildZip([{name: "party.webp", blob},
        {name: "manifest.json", blob: new Blob([JSON.stringify(manifest)])}]);
    const index = await indexZip(archive);
    assert.equal(readManifest(index.manifest, allowed).files.size, 1);
    assert.deepEqual(await (await extractZip(archive, index.entries[0])).arrayBuffer(), await blob.arrayBuffer());
    const bytes = new Uint8Array(await archive.arrayBuffer());
    bytes[index.entries[0].data] ^= 1;
    await assert.rejects(extractZip(new Blob([bytes]), index.entries[0]), /zip_crc/);
    await assert.rejects(buildZip([{name: "../escape.webp", blob}]), /zip_path/);
    await assert.rejects(buildZip([{name: "A.webp", blob}, {name: "a.webp", blob}]), /zip_quota/);
    assert.throws(() => readManifest(JSON.stringify({...manifest, version: 2}), allowed), /manifest_version/);
});
