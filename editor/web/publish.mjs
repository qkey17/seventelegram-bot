import {api} from "./media.mjs";
import {cancelPreparation} from "./prepare.mjs";

const $ = id => document.getElementById(id);
const pause = () => new Promise(resolve => setTimeout(resolve, 1000));
const active = job => ["queued","running"].includes(job.status);
const labels = {
    quota:"Достигнут лимит публикаций. Попробуйте позже.",
    busy:"Другая подготовка ещё выполняется. Попробуйте снова.",
    publication_exists:"Для этой ревизии уже сохранён план. Измените черновик перед созданием нового набора.",
    publication_plan:"Проверьте название и связанные эмодзи.",
    publication_integrity:"Сохранённый файл не совпал с планом. Подготовьте коллекцию заново.",
    publication_media:"Один из подготовленных файлов не прошёл проверку.",
    publication_changed:"Порядок или содержимое набора в Telegram изменились.",
    publication_uncertain:"Telegram не подтвердил содержимое. Для продолжения нужна сверка набора.",
    publication_telegram:"Telegram отклонил операцию.",
    auth_required:"Сеанс истёк. Откройте редактор из личного чата.",
    cancelled:"Публикация остановлена."
};

function link(part) {
    const a = document.createElement("a");
    a.href = part.url;
    a.rel = "noopener noreferrer";
    a.target = "_blank";
    a.textContent = part.title + " · " + part.count;
    const li = document.createElement("li");
    li.append(a);
    return li;
}

function collect(entries, merge) {
    const unique = new Map();
    for (const row of entries) {
        const previous = unique.get(row.sha256);
        if (previous) {
            if (!merge) return {duplicate:row.name, first:previous.name};
            previous.emojis = [...new Set([...previous.emojis, ...row.emojis])];
            if (previous.emojis.length > 20) throw new Error("publication_plan");
        } else unique.set(row.sha256, {...row});
    }
    return {entries:[...unique.values()]};
}

export function setupPublication({snapshot, prepare, notify}) {
    const form = $("publish-form"), dialog = $("publish-dialog"), meter = $("publish-progress");
    const status = $("publish-status"), stop = $("stop-publication");
    const fields = $("publication-fields"), submit = $("confirm-publication"), history = $("publication-history");
    let control = null, watched = null;

    function render(job) {
        const parts = $("published-links");
        parts.replaceChildren(...job.parts.map(link));
        parts.hidden = !job.parts.length;
        meter.hidden = false;
        meter.max = job.total;
        meter.value = job.sent;
        stop.textContent = active(job) ? "Остановить" : "Закрыть";
        const caption = {done:"Наборы готовы", cancelled:"Публикация остановлена",
            review:"Нужна сверка", failed:"Публикация прервана"};
        status.textContent = (caption[job.status] || (job.stopped ? "Останавливаем публикацию"
            : job.waiting ? "Ожидаем ответ Telegram" : "Публикуем")) + " · " + job.sent + " из " + job.total;
        if (labels[job.reason]) status.textContent += ". " + labels[job.reason];
    }

    async function watch(job) {
        watched = job;
        fields.hidden = submit.hidden = true;
        render(job);
        while (active(watched) && dialog.open) {
            await pause();
            if (!dialog.open) break;
            try {
                watched = await api("publication/" + job.id + "/status", {});
                render(watched);
            } catch (error) {
                status.textContent = labels[error.message] || "Связь прервалась. Статус обновится после восстановления.";
                if (error.message === "auth_required") break;
            }
        }
        if (!active(watched) && control?.job === job.id) control = null;
    }

    function open() {
        const draft = snapshot();
        if (!draft) return;
        const chosen = draft.items.filter(item => item.included);
        if (!chosen.length) return;
        fields.hidden = submit.hidden = false;
        $("published-links").hidden = meter.hidden = $("merge-row").hidden = true;
        $("publication-title").value = draft.title.slice(0,64);
        $("publication-consent").checked = $("merge-publication").checked = false;
        const parts = Math.ceil(chosen.length / 200);
        status.textContent = chosen.length + " эмодзи" + (parts > 1 ? " · частей " + parts : "");
        stop.textContent = "Закрыть";
        watched = null;
        if (!dialog.open) dialog.showModal();
    }

    form.onsubmit = async event => {
        event.preventDefault();
        if (control || submit.hidden) return;
        const draft = snapshot(), title = $("publication-title").value.trim();
        if (!draft || !title || !$("publication-consent").checked) return;
        if (draft.items.some(item => item.included && !item.emojis.length)) {
            status.textContent = "Назначьте хотя бы один связанный эмодзи каждому элементу набора.";
            return;
        }
        const run = {cancelled:false, token:null, job:null};
        control = run;
        submit.disabled = true;
        stop.textContent = "Остановить";
        try {
            const existing = (await api("publication/list", {})).jobs.find(job =>
                job.draft === draft.id && job.revision === draft.revision);
            if (existing) {
                control = null;
                await watch(existing);
                return;
            }
            if (run.cancelled) throw new Error("cancelled");
            const prepared = await prepare(draft, run, (step,total,stage,name) => {
                status.textContent = step + " / " + total + " · " + stage + " · " + name;
                meter.hidden = false;
                meter.max = total;
                meter.value = step;
            });
            if (run.cancelled) throw new Error("cancelled");
            if (prepared.failures.length) {
                status.textContent = "Не удалось подготовить " + prepared.failures.length +
                    " из " + prepared.total + ". Проверьте файл «" + prepared.failures[0].name + "» или исключите его.";
                return;
            }
            const consolidated = collect(prepared.entries, $("merge-publication").checked);
            if (!consolidated.entries) {
                $("merge-row").hidden = false;
                status.textContent = "Одинаковые файлы: «" + consolidated.first + "» и «" + consolidated.duplicate + "».";
                return;
            }
            const {entries} = consolidated;
            const items = entries.map(entry => ({sha256:entry.sha256, format:entry.format,
                size:entry.size, emojis:entry.emojis}));
            let job = await api("publication/stage", {draft:draft.id, revision:draft.revision, title, items});
            run.job = job.id;
            if (job.status === "staging") {
                for (const [index, row] of entries.entries()) {
                    if (run.cancelled) throw new Error("cancelled");
                    status.textContent = "Сохраняем файлы · " + (index + 1) + " из " + entries.length;
                    await api("publication/" + job.id + "/file/" + index, row.blob, undefined, row.receipt);
                }
                if (run.cancelled) throw new Error("cancelled");
                job = await api("publication/" + job.id + "/confirm", {consent:true});
            }
            await watch(job);
        } catch (error) {
            if (run.cancelled && run.job) {
                const done = await api("publication/" + run.job + "/cancel", {}).catch(() => null);
                if (done?.title) render(done);
                else status.textContent = labels.cancelled;
            } else status.textContent = labels[error.message] || "Не удалось начать публикацию. Попробуйте снова.";
        } finally {
            if (control === run) control = null;
            submit.disabled = false;
            if (!watched || !active(watched)) stop.textContent = "Закрыть";
        }
    };

    stop.onclick = async () => {
        if (watched && active(watched)) {
            try { render(await api("publication/" + watched.id + "/cancel", {})); }
            catch { status.textContent = "Не удалось отправить отмену. Попробуйте ещё раз."; }
        } else if (control) {
            cancelPreparation(control);
            status.textContent = "Останавливаем подготовку…";
        } else dialog.close();
    };
    dialog.addEventListener("cancel", event => {
        if (control || (watched && active(watched))) {
            event.preventDefault();
            stop.click();
        }
    });
    $("publication-history-button").onclick = async () => {
        try {
            const {jobs} = await api("publication/list", {});
            history.replaceChildren();
            for (const job of jobs) {
                const button = document.createElement("button");
                button.type = "button";
                button.dataset.publication = job.id;
                const when = new Intl.DateTimeFormat("ru", {dateStyle:"short", timeStyle:"short"}).format(job.created * 1000);
                button.textContent = job.title + " · " + job.sent + " из " + job.total + " · " + when;
                button.onclick = () => {
                    $("history-dialog").close();
                    dialog.showModal();
                    watch(job);
                };
                const row = document.createElement("li");
                row.append(button);
                history.append(row);
            }
            if (!jobs.length) {
                const row = document.createElement("li");
                row.textContent = "Публикаций пока нет.";
                history.append(row);
            }
            $("history-dialog").showModal();
        } catch (error) { notify(labels[error.message] || "История пока недоступна."); }
    };
    async function restore() {
        const {jobs} = await api("publication/list", {});
        const ongoing = jobs.find(active);
        if (ongoing && !dialog.open) {
            dialog.showModal();
            watch(ongoing);
        }
    }
    return {open, restore};
}
