"""Render representative cards with the same HTML strings used by the bot."""

import argparse
from collections import Counter
from html import escape
from pathlib import Path
from types import SimpleNamespace
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot.cards import BAD_LINK, INTRO, SUBMISSION_MESSAGES, final_card, progress_card
from jobs.scheduler import JobResult
from seven_tv.api import Target

SET = Target("set", "01M5SXSSG9QE3YT2P21T4HVJGH")
EMOTE = Target("emote", "01G6REDHHR00068806HB3KD81P")


def ongoing(state, *, name="Эмоуты сообщества", target=SET, processed=0, sent=0, waiting=0):
    active = SimpleNamespace(target=target, name=name, status=state, status_since=0, processed=processed,
                             counts=Counter(success=processed), total=582 if target.kind == "set" else 1,
                             delivery_state="sending", stopped=SimpleNamespace(is_set=lambda: False),
                             processing_done=SimpleNamespace(is_set=lambda: False),
                             planned_items=sent * 200, planned_parts=sent, sent_parts=sent)
    return progress_card(active, waiting)


def finished(*, target=SET, name="Эмоуты сообщества", state="finished", total=582, ready=582, parts=3,
             code=None, failed=0, unprocessed=0):
    return final_card(JobResult("preview", target, state, Counter(success=ready, failed=failed,
                      unprocessed=unprocessed), code=code, delivery="sent" if parts else "no_files",
                      sent_parts=parts, sent_items=ready, total=total, name=name))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output
    cards = [
        ("Приветствие", INTRO, False),
        ("Получение данных", ongoing("metadata", name=None), True),
        ("Ожидание в очереди", ongoing("queued"), True),
        ("Одиночный эмоут", ongoing("converting", target=EMOTE, name="SHTO"), True),
        ("Конвертация набора", ongoing("converting", processed=247, sent=1), True),
        ("Длительное ожидание ресурса", ongoing("waiting_conversion", processed=247, sent=1, waiting=6), True),
        ("Отправка порции", ongoing("delivery_backpressure", processed=400, sent=1), True),
        ("Одиночный документ готов", finished(target=EMOTE, name="SHTO", ready=1, total=1, parts=1), False),
        ("Один ZIP", finished(ready=38, total=38, parts=1), False),
        ("Несколько ZIP", finished(), False),
        ("Часть элементов пропущена", finished(ready=580, failed=2), False),
        ("Отмена с выдачей", finished(state="cancelled", code="cancelled", ready=247, parts=2, unprocessed=335), False),
        ("Ошибка 7TV", finished(state="failed", code="not_found", ready=0, total=None, parts=0), False),
        ("Некорректная ссылка", BAD_LINK, False),
        ("Очередь заполнена", SUBMISSION_MESSAGES["queue_full"], False),
    ]
    fragments = []
    for label, card, cancel in cards:
        button = "<div class='button'>🚫 Отменить</div>" if cancel else ""
        fragments.append(f"<section><h2>{escape(label)}</h2><div class='message'>{card}</div>{button}</section>")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Карточки 7TG</title><style>
body { margin: 3rem auto; padding: 0 1rem; max-width: 75rem; font: 16px/1.45 system-ui; color: #182135;
       background: #f1f3f8 }
main { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 19rem), 1fr)); gap: 1.1rem }
section { padding: 1rem; border: 1px solid #dbe0eb; background: #fdfdff; border-radius: 14px }
h1 { font-size: 1.65rem } h2 { margin: 0 0 .7rem; font-size: .875rem; color: #474f61 }
.message { white-space: pre-line; padding: .85rem; background: #edf1fa; border-radius: 10px }
.button { margin-top: .25rem; border-radius: 8px; text-align: center; background: #f3e9ef; padding: .4rem }
</style><h1>7TG · Карточки заданий</h1><main>""" + "\n".join(fragments)
                      + "</main></html>\n", encoding="utf-8")


if __name__ == "__main__":
    main()
