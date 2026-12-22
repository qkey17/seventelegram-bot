import {applyLabels, ensureCapacity, filterItems, localItem, makeManifest, MEDIA, mergeRemote, moveToIndex,
    newDraft, parseEmojis, readManifest, safeName} from "./model.mjs";
import {ArchiveWorker, api, fileKind, itemBlob, preview, PreviewQueue} from "./media.mjs";
import {openStore} from "./store.mjs";
import {cancelPreparation, download, filename, jsonBlob, prepare} from "./prepare.mjs";
import {authorize} from "./account.mjs";
import {setupPublication} from "./publish.mjs";

const $ = id => document.getElementById(id);
const text = (node, value) => { node.textContent = value; };
function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) text(node, value);
    return node;
}
const ERRORS = {
    invalid_link: "Нужна прямая ссылка на набор 7TV.", not_found: "Набор или исходник не найден.",
    set_changed: "Набор 7TV изменился. Откройте ссылку ещё раз, чтобы обновить черновик.",
    set_too_large: "За один раз можно открыть до 1 200 элементов.",
    set_incomplete: "Не удалось получить целую версию набора.", deadline: "Истекло время ожидания.",
    busy: "Редактор занят. Попробуйте снова через несколько секунд.", expired: "Подготовка больше недоступна. Запустите её снова.",
    draft_quota: "Лимит черновика: 1 200 элементов и 192 МиБ локальных данных.",
    draft_conflict: "Черновик изменён в другой вкладке. Откройте его заново.",
    storage_failed: "Не удалось сохранить черновик. Проверьте хранилище браузера.",
    emoji_invalid: "Укажите до 20 стандартных эмодзи из Unicode.",
    manifest_invalid: "Манифест ZIP не соответствует содержимому.", manifest_version: "Версия манифеста пока не поддерживается.",
    zip_structure: "Неподдерживаемая или повреждённая структура ZIP.", zip_crc: "Не совпала контрольная сумма записи ZIP.",
    zip_collision: "В архиве есть совпадающие пути или имена.", zip_method: "Метод сжатия или шифрование ZIP не поддерживается.",
    zip_size: "ZIP пуст, повреждён или превышает 128 МиБ.", zip_quota: "Архив превышает лимит размера, числа записей или сжатия.",
    zip_type: "В ZIP обнаружена ссылка или нестандартная запись.", zip_path: "В ZIP обнаружен небезопасный путь.",
    zip_decoder: "Этот браузер не распаковывает Deflate ZIP. Попробуйте выбрать обычные файлы.",
    no_media: "Не найдено поддерживаемых файлов PNG, WebP, GIF, AVIF или WebM.",
    resource_unavailable: "Общий слот v2 недоступен.", timeout: "Истёк дедлайн конвертации.",
    invalid_media: "Медиа повреждено или формат не поддерживается.", invalid_input: "Не удалось подготовить этот формат.",
    decode_failed: "Не удалось декодировать исходник.", asset_missing: "Локальный файл недоступен.",
    cancelled: "Подготовка остановлена.", size: "Исходный файл превышает лимит.",
    network: "Не удалось выполнить операцию. Проверьте соединение и повторите попытку."
};
const board = $("board"), archive = new ArchiveWorker(), previews = new PreviewQueue();
let store, publishing;
let draft, allowed = new Set(), busy = false, conflict = false, saveQueue = Promise.resolve();
let scope = "included", filter = "all", filtered = [], ordering = false, moving = null, dragId = null;
let muted = false, dialogItem = null, emojiScope = "selected", noticeTimer, frame = null, preparation = null;
const marked = new Set(), revisions = new Map(), mounted = new Map(), mediaJobs = new WeakMap();

function notify(message) {
    text($("notice"), message);
    $("notice").hidden = false;
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { $("notice").hidden = true; }, 5000);
}

function errorMessage(error) {
    return ERRORS[error?.message] || ERRORS.network;
}

function saveStatus(value, state = "saved") {
    text($("save-status"), value);
    $("save-status").dataset.state = state;
}

async function syncDrafts() {
    const drafts = await store.list();
    $("draft-select").replaceChildren(...drafts.map(value => {
        const option = element("option", "", value.title);
        option.value = value.id;
        option.selected = value.id === draft.id;
        return option;
    }));
}

function save(snapshot, assets = []) {
    saveStatus("Сохраняется…", "busy");
    const operation = saveQueue.then(async () => {
        if (conflict) throw new Error("draft_conflict");
        const expected = revisions.get(snapshot.id) ?? null;
        if (expected !== null && snapshot.revision <= expected) throw new Error("draft_conflict");
        const revision = await store.save(snapshot, expected, assets);
        revisions.set(snapshot.id, revision);
        await syncDrafts();
        if (draft.id === snapshot.id && draft.revision === revision) saveStatus("Черновик сохранён");
    });
    saveQueue = operation.catch(error => {
        conflict = true;
        saveStatus("Черновик не сохранён", "error");
        notify(errorMessage(error));
    });
    return operation;
}

function change(update, {assets = [], reset = false, separate = false} = {}) {
    if (conflict) { notify(ERRORS.draft_conflict); return false; }
    const next = separate ? newDraft("Моя коллекция") : structuredClone(draft);
    update(next);
    next.revision++;
    next.updatedAt = new Date().toISOString();
    if (separate) startDraft(next);
    else draft = next;
    save(next, assets).catch(() => {});
    refresh(reset);
    return true;
}

function isDemo(current) {
    return current.items.length > 0 && current.items.every(item => item.source.kind === "demo");
}

function startDraft(value) {
    draft = value;
    conflict = false;
    marked.clear();
    ordering = false;
    moving = null;
    scope = "included";
    filter = "all";
    $("search").value = "";
    $("media-filter").value = "all";
    refresh(true);
}

async function demoDraft() {
    const manifest = await (await fetch("/demo.json")).json();
    const value = newDraft("Моя коллекция");
    value.items = manifest.items.map(row => ({
        id: "demo:" + row.key, name: row.name, kind: row.animated ? "animation" : "static", included: true,
        emojis: parseEmojis(row.emojis, allowed), state: "unchecked",
        source: {kind: "demo", file: row.file, poster: row.poster}
    }));
    return value;
}

function locked(value) {
    busy = value;
    for (const id of ["add-menu", "draft-select", "new-draft", "open-demo", "open-set", "choose-files", "choose-folder"]) {
        $(id).disabled = value;
    }
    if (draft) refresh();
}

function refresh(reset = false) {
    if (!draft) return;
    if (document.activeElement !== $("draft-title")) $("draft-title").value = draft.title;
    const included = draft.items.filter(item => item.included).length;
    text($("count"), included + " эмодзи в коллекции");
    text($("in-count"), included);
    text($("out-count"), draft.items.length - included);
    for (const button of document.querySelectorAll("[data-scope]")) {
        button.setAttribute("aria-pressed", String(button.dataset.scope === scope));
    }
    filtered = filterItems(draft.items, $("search").value, filter, scope);
    $("empty").hidden = filtered.length > 0;
    text($("empty"), draft.items.length ? "Здесь пока ничего нет" : "Добавьте набор 7TV или локальные файлы");
    $("selection").hidden = !marked.size || ordering;
    text($("selection-count"), "Выбрано: " + marked.size);
    $("preview-selected").hidden = marked.size !== 1;
    text($("bulk-inclusion"), scope === "included" ? "Исключить" : "Восстановить");
    $("select-visible").disabled = !filtered.length;
    $("order-toggle").hidden = scope === "excluded";
    text($("order-toggle"), ordering ? "Завершить изменение порядка" : "Изменить порядок");
    $("order-help").hidden = !ordering;
    text($("play-toggle"), muted ? "Включить анимацию" : "Приостановить анимацию");
    $("global-labels").hidden = scope === "excluded";
    $("global-labels").disabled = included === 0;
    $("export-plan").disabled = !draft.items.length;
    $("prepare-zip").disabled = busy || included === 0;
    if (reset && window.scrollY > board.offsetTop) window.scrollTo(0, 0);
    renderGrid();
}

function clearMedia(host) {
    const previous = mediaJobs.get(host);
    if (!previous) return;
    previous.controller.abort();
    const video = host.querySelector("video");
    if (video) {
        video.pause();
        video.removeAttribute("src");
        video.load();
    }
    if (previous.url) URL.revokeObjectURL(previous.url);
    mediaJobs.delete(host);
}

function showMedia(host, item, mode) {
    const key = JSON.stringify([item.id, mode, item.source.asset, item.source.error, item.source.version,
        item.included, item.emojis[0]]);
    if (mediaJobs.get(host)?.key === key) return;
    clearMedia(host);
    const placeholder = element("span", "fallback", item.emojis[0] || "✧");
    host.replaceChildren(placeholder);
    const work = {key, controller: new AbortController(), url: null};
    mediaJobs.set(host, work);
    if (!mode) return;
    const signal = work.controller.signal;
    previews.schedule(signal, async () => {
        const timeout = setTimeout(() => work.controller.abort(), 8000);
        try { return await preview(item, mode, store, archive, signal); }
        finally { clearTimeout(timeout); }
    }).then(result => {
        if (!result || signal.aborted || !host.isConnected) return;
        const node = element(result.video ? "video" : "img");
        node.hidden = true;
        if (result.video) {
            node.muted = true;
            node.loop = mode === "play";
            node.playsInline = true;
            node.autoplay = mode === "play";
        } else {
            node.alt = "";
            node.decoding = "async";
        }
        node.addEventListener(result.video ? "loadeddata" : "load", () => {
            if (!signal.aborted) { node.hidden = false; placeholder.hidden = true; }
        }, {once: true});
        work.url = URL.createObjectURL(result.blob);
        node.src = work.url;
        host.append(node);
    }).catch(() => {});
}

function paintCardMedia(record) {
    const {item, host, visible} = record;
    const mode = !item.included || muted || item.kind === "static" ? "poster" : "play";
    showMedia(host, item, visible && !document.hidden ? mode : null);
}

const visibleCards = new IntersectionObserver(entries => {
    for (const entry of entries) {
        const record = mounted.get(entry.target.dataset.id);
        if (record?.card !== entry.target) continue;
        record.visible = entry.isIntersecting;
        paintCardMedia(record);
    }
});

function reorder(id, target) {
    change(next => moveToIndex(next.items, id, next.items.findIndex(item => item.id === target)));
}

function makeCard(item) {
    const card = element("button", "card"), host = element("span", "art");
    card.type = "button";
    const info = element("span", "card-info"), title = element("span", "card-name"), meta = element("span", "card-meta");
    info.append(title, meta);
    card.append(host, info);
    card.dataset.id = item.id;
    card.addEventListener("click", () => {
        if (ordering) {
            if (moving === null) moving = item.id;
            else {
                const id = moving;
                moving = null;
                if (id !== item.id) reorder(id, item.id);
            }
        } else if (marked.has(item.id)) marked.delete(item.id);
        else marked.add(item.id);
        refresh();
    });
    card.addEventListener("dragstart", event => {
        if (!ordering) { event.preventDefault(); return; }
        dragId = item.id;
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", item.id);
    });
    card.addEventListener("dragend", () => { dragId = null; });
    card.addEventListener("dragover", event => { if (ordering && dragId) event.preventDefault(); });
    card.addEventListener("drop", event => {
        if (!dragId || !ordering) return;
        event.preventDefault();
        event.stopPropagation();
        const source = dragId;
        dragId = moving = null;
        if (source !== item.id) reorder(source, item.id);
        refresh();
    });
    return {card, host, title, meta, item, visible: false};
}

function renderGrid() {
    const available = Math.max(board.clientWidth, 90);
    const narrow = matchMedia("(max-width:520px)").matches;
    const gap = narrow ? 8 : 10, row = narrow ? 151 : 177;
    const columns = Math.max(1, Math.floor((available + gap) / (available < 850 ? 116 : 140)));
    const width = (available - (columns - 1) * gap) / columns;
    board.style.height = Math.ceil(filtered.length / columns) * row + "px";
    const top = board.getBoundingClientRect().top;
    const first = Math.max(0, (Math.floor(-top / row) - 1) * columns);
    const last = Math.max(first, Math.min(filtered.length, (Math.ceil((innerHeight - top) / row) + 1) * columns));
    const needed = new Set(filtered.slice(first, last).map(item => item.id));
    for (const [id, record] of mounted) {
        if (needed.has(id)) continue;
        visibleCards.unobserve(record.card);
        clearMedia(record.host);
        record.card.remove();
        mounted.delete(id);
    }
    for (let index = first; index < last; index++) {
        const item = filtered[index];
        let record = mounted.get(item.id);
        if (!record) {
            record = makeCard(item);
            mounted.set(item.id, record);
            board.append(record.card);
            visibleCards.observe(record.card);
        }
        const {card, title, meta} = record;
        record.item = item;
        const adjacent = board.children[index - first];
        if (adjacent !== card) board.insertBefore(card, adjacent || null);
        card.style.width = width + "px";
        card.style.height = row - gap + "px";
        card.style.transform = "translate(" + (index % columns) * (width + gap) + "px," + Math.floor(index / columns) * row + "px)";
        card.draggable = ordering;
        card.setAttribute("aria-pressed", String(marked.has(item.id) || moving === item.id));
        card.setAttribute("aria-label", item.name);
        text(title, item.name);
        text(meta, (item.emojis.join(" ") || "Без эмодзи") +
            (item.state === "unavailable" ? " · недоступен" : item.kind === "animation" ? " · анимация" : ""));
        paintCardMedia(record);
    }
}

function scheduleGrid() {
    if (frame !== null) return;
    frame = requestAnimationFrame(() => { frame = null; if (draft) renderGrid(); });
}

async function addSet(event, source) {
    event?.preventDefault();
    if (busy) return;
    locked(true);
    try {
        const snapshot = await api("set", {link: source || $("set-link").value});
        const replace = isDemo(draft), wasEmpty = !draft.items.length;
        let effect;
        const updated = change(next => {
            if (replace) next.items = [];
            if (replace || wasEmpty) next.title = safeName(snapshot.name, "Набор 7TV").slice(0, 120);
            effect = mergeRemote(next, snapshot);
        }, {reset: true, separate: replace});
        if (updated && $("link-dialog").open) $("link-dialog").close();
        if (effect) notify(effect.changed ? "Метаданные обновлены. Правки прежних элементов сохранены."
            : effect.added ? "Добавлено · " + effect.added : "Набор уже в черновике.");
    } catch (error) { notify(errorMessage(error)); }
    finally { locked(false); refresh(); }
}

async function importFiles(input) {
    if (busy || !input.length) return;
    if (input.length > 1200) { notify(ERRORS.draft_quota); return; }
    locked(true);
    try {
        const assets = [], items = [];
        let ignored = 0, suggestedTitle = null, bytes = 0;
        const replace = isDemo(draft), wasEmpty = !draft.items.length;
        const base = replace ? newDraft(draft.title) : draft;
        for (const file of input) {
            const asset = crypto.randomUUID();
            const name = file.webkitRelativePath || file.name;
            if (file.size <= 0 || !(/\.zip$/iu.test(name) || MEDIA.test(name))) { ignored++; continue; }
            if (!/\.zip$/iu.test(name) && file.size > 12 * 1024 ** 2) { ignored++; continue; }
            bytes += file.size;
            ensureCapacity(base, items.length, bytes);
            if (name.toLowerCase().endsWith(".zip")) {
                const indexed = await archive.run("index", {blob: file});
                const manifest = readManifest(indexed.manifest, allowed);
                ignored += indexed.ignored;
                const remaining = new Map(indexed.entries.map(entry => [entry.name, entry]));
                ensureCapacity(base, items.length + remaining.size, bytes);
                if (!remaining.size) { bytes -= file.size; continue; }
                const append = (entry, metadata = null) => {
                    const item = localItem(entry.name, {kind: "zip", asset, size: entry.size, path: entry.name, entry},
                        metadata?.emojis, metadata?.kind);
                    if (metadata) {
                        item.name = metadata.name;
                        item.provenance = metadata.provenance;
                    }
                    items.push(item);
                    remaining.delete(entry.name);
                };
                if (manifest) {
                    suggestedTitle ||= manifest.title;
                    for (const [path, metadata] of manifest.files) {
                        if (!remaining.has(path)) throw new Error("manifest_invalid");
                        append(remaining.get(path), metadata);
                    }
                }
                for (const entry of remaining.values()) append(entry);
                suggestedTitle ||= safeName(file.name.slice(0, -4));
            } else {
                ensureCapacity(base, items.length + 1, bytes);
                items.push(localItem(name, {kind: "file", asset, size: file.size, path: safeName(name)}, [], await fileKind(file)));
            }
            assets.push([asset, file]);
        }
        if (!items.length) throw new Error("no_media");
        const updated = change(next => {
            if (replace) next.items = [];
            if (replace || wasEmpty && next.title === "Новый набор") next.title = safeName(suggestedTitle, "Локальный набор").slice(0, 120);
            next.items.push(...items);
            for (const [id, file] of assets) next.assets[id] = file.size;
        }, {assets, reset: true, separate: replace});
        if (updated) {
            notify("Добавлено · " + items.length + (ignored ? " · Пропущено · " + ignored : ""));
        }
    } catch (error) { notify(errorMessage(error)); }
    finally { locked(false); refresh(); }
}


function closeMenus() {
    for (const [button, panel] of [["add-menu", "sources"], ["more-menu", "actions"]]) {
        $(panel).hidden = true;
        $(button).setAttribute("aria-expanded", "false");
    }
}

function menu(button, panel) {
    const open = $(panel).hidden;
    closeMenus();
    $(panel).hidden = !open;
    $(button).setAttribute("aria-expanded", String(open));
}

function selected() { return draft.items.filter(item => marked.has(item.id)); }

function openLabels(which) {
    const edit = which === "included" ? draft.items.filter(item => item.included) : selected();
    if (!edit.length) return;
    closeMenus();
    emojiScope = which;
    text($("emoji-scope"), "Выбрано элементов: " + edit.length);
    $("bulk-mode").value = "replace";
    $("bulk-input").value = edit.length === 1 ? edit[0].emojis.join(" ") : "";
    $("emoji-dialog").showModal();
}

function playPreview() {
    const [item] = selected();
    if (!item) return;
    dialogItem = item;
    text($("preview-name"), item.name);
    $("preview-dialog").showModal();
    showMedia($("preview-art"), item, muted ? "poster" : "play");
}

async function exportReady(event) {
    event.preventDefault();
    if (preparation) return;
    const control = {cancelled: false, token: null, cancelling: null};
    preparation = control;
    const snapshot = structuredClone(draft), progress = $("export-progress");
    progress.hidden = false;
    progress.value = 0;
    progress.max = Math.max(1, snapshot.items.filter(item => item.included).length);
    $("start-export").disabled = true;
    text($("cancel-export"), "Остановить");
    $("export-errors").hidden = true;
    text($("export-status"), "Проверяем черновик…");
    try {
        await saveQueue;
        const result = await prepare(snapshot, store, archive, control, (step, total, phase, name) => {
            progress.value = step;
            text($("export-status"), step + " / " + total + " · " + phase + " · " + name);
        });
        const failures = result.failures || [];
        if (result.zip) {
            download(result.zip, filename(snapshot.title) + ".zip");
            text($("export-status"), "Готово: " + result.count + " из " + result.total +
                " · без перекодирования: " + result.unchanged + " · из сохранённых: " + result.cached);
        } else text($("export-status"), "Подготовить файлы не удалось. План коллекции можно скачать отдельно.");
        if (result.cacheFailed) text($("export-status"), $("export-status").textContent + " · Хранилище заполнено.");
        $("export-errors").replaceChildren(...failures.map(item => element("li", "", item.name + " — " +
            (ERRORS[item.reason] || ERRORS.invalid_media))));
        $("export-errors").hidden = !failures.length;
    } catch (error) { text($("export-status"), errorMessage(error)); }
    finally {
        preparation = null;
        $("start-export").disabled = false;
        text($("cancel-export"), "Закрыть");
        progress.hidden = true;
    }
}

function configure() {
    window.addEventListener("scroll", scheduleGrid, {passive: true});
    window.addEventListener("resize", scheduleGrid);
    new ResizeObserver(scheduleGrid).observe(board);
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) {
            clearMedia($("preview-art"));
            $("preview-art").replaceChildren();
        } else if (dialogItem && $("preview-dialog").open) showMedia($("preview-art"), dialogItem, muted ? "poster" : "play");
        refresh();
    });
    const mini = globalThis.Telegram?.WebApp;
    if (mini?.initData) {
        mini.ready?.();
        mini.onEvent?.("deactivated", () => $("preview-dialog").close());
    }
    $("add-menu").onclick = () => menu("add-menu", "sources");
    $("more-menu").onclick = () => menu("more-menu", "actions");
    document.addEventListener("click", event => { if (!event.target.closest(".menu-wrap")) closeMenus(); });
    document.addEventListener("keydown", event => { if (event.key === "Escape") closeMenus(); });
    $("from-7tv").onclick = () => { closeMenus(); $("link-dialog").showModal(); };
    $("set-form").onsubmit = addSet;
    $("choose-files").onclick = () => { closeMenus(); $("files").click(); };
    $("choose-folder").onclick = () => { closeMenus(); $("folder").click(); };
    $("choose-folder").hidden = !("webkitdirectory" in $("folder"));
    for (const id of ["files", "folder"]) $(id).onchange = event => {
        const files = Array.from(event.target.files);
        event.target.value = "";
        importFiles(files);
    };
    const area = document.querySelector("main");
    area.ondragover = event => {
        if (!event.dataTransfer.types.includes("Files")) return;
        event.preventDefault();
        area.dataset.drop = "true";
    };
    area.ondragleave = event => { if (!area.contains(event.relatedTarget)) delete area.dataset.drop; };
    area.ondrop = event => {
        if (!event.dataTransfer.files.length) return;
        event.preventDefault();
        delete area.dataset.drop;
        importFiles(Array.from(event.dataTransfer.files));
    };

    $("draft-menu").onclick = () => { closeMenus(); $("draft-dialog").showModal(); };
    $("draft-select").onchange = async event => {
        if (busy) return;
        const id = event.target.value;
        locked(true);
        try {
            await saveQueue;
            const target = await store.load(id);
            if (target) {
                revisions.set(id, target.revision);
                await store.select(id);
                startDraft(target);
                saveStatus("Черновик сохранён");
                $("draft-dialog").close();
            }
        } catch (error) { notify(errorMessage(error)); }
        finally { locked(false); }
    };
    const replaceDraft = async make => {
        if (busy) return;
        locked(true);
        try {
            await saveQueue;
            startDraft(await make());
            await save(draft);
            $("draft-dialog").close();
        } catch (error) { notify(errorMessage(error)); }
        finally { locked(false); }
    };
    $("new-draft").onclick = () => replaceDraft(() => newDraft("Моя коллекция"));
    $("open-demo").onclick = () => replaceDraft(demoDraft);
    $("draft-title").onchange = event => {
        const title = safeName(event.target.value, "Моя коллекция").slice(0, 120);
        event.target.value = title;
        if (title !== draft.title) change(next => { next.title = title; });
    };
    $("search").oninput = () => refresh(true);
    $("media-filter").onchange = event => { filter = event.target.value; refresh(true); };
    for (const button of document.querySelectorAll("[data-scope]")) button.onclick = () => {
        scope = button.dataset.scope;
        marked.clear();
        moving = null;
        ordering = false;
        refresh(true);
    };
    $("select-visible").onclick = () => {
        closeMenus();
        ordering = false;
        moving = null;
        for (const item of filtered) marked.add(item.id);
        refresh();
    };
    $("clear-selection").onclick = () => { marked.clear(); refresh(); };
    const toggleOrder = () => {
        closeMenus();
        ordering = !ordering;
        moving = null;
        marked.clear();
        refresh();
    };
    $("order-toggle").onclick = toggleOrder;
    $("finish-order").onclick = toggleOrder;
    $("play-toggle").onclick = () => { muted = !muted; closeMenus(); refresh(); };
    $("preview-selected").onclick = playPreview;
    $("preview-dialog").addEventListener("close", () => {
        clearMedia($("preview-art"));
        $("preview-art").replaceChildren();
        dialogItem = null;
    });
    $("bulk-inclusion").onclick = () => {
        if (change(next => {
            for (const item of next.items) if (marked.has(item.id)) item.included = scope === "excluded";
        })) {
            marked.clear();
            refresh();
        }
    };
    $("bulk-labels").onclick = () => openLabels("selected");
    $("global-labels").onclick = () => openLabels("included");
    $("bulk-form").onsubmit = event => {
        event.preventDefault();
        try {
            const ids = new Set((emojiScope === "included" ? draft.items.filter(item => item.included) : selected()).map(item => item.id));
            if (change(next => applyLabels(next.items, ids, $("bulk-input").value, $("bulk-mode").value === "append", allowed))) {
                $("emoji-dialog").close();
            }
        } catch (error) { notify(errorMessage(error)); }
    };
    $("export-plan").onclick = () => {
        closeMenus();
        download(jsonBlob(makeManifest(draft)), filename(draft.title) + "-manifest.json");
    };
    const openExport = () => {
        closeMenus();
        text($("export-status"), "");
        $("export-errors").hidden = true;
        $("export-dialog").showModal();
    };
    $("prepare-zip").onclick = () => publishing ? publishing.open() : openExport();
    $("export-from-menu").onclick = openExport;
    $("export-form").onsubmit = exportReady;
    const cancel = () => {
        cancelPreparation(preparation);
        text($("export-status"), "Останавливаем текущий элемент…");
    };
    $("cancel-export").onclick = () => { if (preparation) cancel(); else $("export-dialog").close(); };
    $("export-dialog").addEventListener("cancel", event => {
        if (preparation) { event.preventDefault(); cancel(); }
    });
    for (const button of document.querySelectorAll("[data-close]")) button.onclick = () => $(button.dataset.close).close();
}

try {
    const account = await authorize();
    store = await openStore(account?.workspace).catch(() => null);
    if (!store) throw new Error("storage_failed");
    const unicode = await (await fetch("/emoji.json")).json();
    allowed = new Set(unicode.items);
    if (unicode.version !== "17.0" || allowed.size < 3900) throw new Error("emoji_invalid");
    const active = await store.active();
    const drafts = await store.list();
    const loaded = drafts.find(value => value.id === active) || drafts[0];
    configure();
    if (loaded) {
        revisions.set(loaded.id, loaded.revision);
        startDraft(loaded);
        await syncDrafts();
        saveStatus("Черновик сохранён");
    } else {
        startDraft(await demoDraft());
        await save(draft);
    }
    if (account) {
        publishing = setupPublication({
            snapshot: () => structuredClone(draft),
            prepare: (value, run, progress) => prepare(value, store, archive, run, progress, {buildZip:false}),
            notify
        });
        text($("prepare-zip"), "Создать набор");
        $("export-from-menu").hidden = $("publication-history-button").hidden = false;
        $("publication-history-button").addEventListener("click", closeMenus);
        if (account.source) {
            const opened = "7tg-editor-source:" + account.workspace;
            if (sessionStorage.getItem(opened) !== account.source) {
                await addSet(null, "https://7tv.app/emote-sets/" + account.source);
                if (draft.sets.some(set => set.setId.toLowerCase() === account.source.toLowerCase())) {
                    sessionStorage.setItem(opened, account.source);
                }
            }
        }
        publishing.restore().catch(() => {});
    }
} catch (error) {
    saveStatus("Редактор не открылся", "error");
    notify(errorMessage(error));
}
