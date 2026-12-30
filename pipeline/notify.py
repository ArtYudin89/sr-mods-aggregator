#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Telegram-уведомления автообновления. Текст здесь (UTF-8), чтобы кодировка раннера
не калечила кириллицу.

Режимы (argv[1]):
  manual  — алерт: тяжёлый manual-юнит (redux_base) изменился, нужен локальный прогон.
  summary — итог прогона: какие паки обновились, какие юниты и шаги упали, что нашла
            проверка содержимого модов. Нечего сказать — не шлём.

Env: TG_BOT_TOKEN, TG_CHAT_ID, NOTIFY_TEST; дополнительно TG_EXTRA_CHAT_IDS (через
запятую) и TG_EXTRA_BOT_TOKEN (по умолчанию TG_BOT_TOKEN). Для summary ещё JOB_STATUS (job.status) и
STEP_OUTCOMES («id=outcome;…» шагов с continue-on-error — их провал иначе не виден).
Источники: SR_CLOUD_SUMMARY (локально state/cloud_summary.json), state/failures.log.
Код выхода 0 — отправлено/нечего слать; 1 — ошибка доставки."""
import os, json, sys, urllib.request, urllib.parse, urllib.error

TG_LIMIT = 4000          # у Telegram предел 4096 символов на сообщение
STEP_NAMES = {'rclone': 'установка rclone', 'detect': 'проверка юнитов',
              'manual': 'уведомление о базе', 'assets': 'ассеты на HF', 'code': 'код на HF', 'descriptors': 'дескрипторы и индекс'}


def read_failures(path):
    """Сбои юнитов из state/failures.log (JSON на строку), без повторов, по порядку."""
    out, seen = [], set()
    try:
        with open(path, encoding='utf-8') as fh:
            lines = fh.read().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            f = json.loads(line)
        except ValueError:
            continue
        key = (f.get('name'), f.get('stage'))
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def failed_steps(outcomes):
    """'assets=failure;code=success' -> ['ассеты на HF']."""
    names = []
    for part in (outcomes or '').split(';'):
        name, _, outcome = part.rpartition('=')
        if name.strip() and outcome.strip() == 'failure':
            names.append(STEP_NAMES.get(name.strip(), name.strip()))
    return names


def summary_text(summary, failures, steps, job_status, *, truncate=True):
    """Текст итога прогона или None, если сообщать нечего."""
    changed = summary.get('changed', [])
    content = summary.get('content', {})
    known = {f.get('name') for f in failures}
    failures = list(failures) + [
        {'name': name, 'stage': 'обработка', 'error': 'см. журнал GitHub Actions'}
        for name in summary.get('failed_units', []) if name not in known]
    job_failed = job_status not in ('', None, 'success')
    if not (changed or failures or steps or content or job_failed):
        return None
    bad = failures or steps or job_failed
    parts = ['❌ SR Mods: автообновление с ошибками' if bad
             else '⚠️ SR Mods: в обновлённых модах ошибки' if content
             else f'✅ SR Mods: автообновление отработало — обновлено паков: {len(changed)}']
    if job_failed:
        parts.append(f'Прогон: {job_status} — см. журнал GitHub Actions '
                     '(в т.ч. не прошёл ли push в master).')
    if steps:
        parts.append('Шаги с ошибкой: ' + ', '.join(steps))
    if failures:
        parts.append('Юниты со сбоем:\n' + '\n'.join(
            f'• {f.get("name")} ({f.get("stage")}): {f.get("error")}' for f in failures))
    if content:
        lines = [f'• {unit}: {f["file"]} — {f["rule"]}: {f["message"]}'
                 for unit, found in content.items() for f in found]
        parts.append('Проверка содержимого (файлы авторов, мы их не правим):\n' + '\n'.join(lines))
    if changed and (bad or content):
        label = 'Обработано паков' if bad else 'Обновлено паков'
        parts.append(f'{label}: {len(changed)} — ' + ', '.join(changed))
    elif changed:
        parts.append(', '.join(changed) + '\n\nИсходники и ассеты на HF обновлены автоматически.')
    text = '\n\n'.join(parts)
    return text if not truncate or len(text) <= TG_LIMIT else text[:TG_LIMIT - 1] + '…'


def send_report(token, chat, text):
    # Keep whole lines when possible. A long error list must not hide content findings.
    first_error = None
    while text:
        end = len(text)
        if end > TG_LIMIT:
            end = text.rfind('\n', 0, TG_LIMIT) + 1 or TG_LIMIT
        error = send_message(token, chat, text[:end])
        first_error = first_error or error
        text = text[end:]
    return first_error


def send_message(token, chat, message):
    """None при успехе, иначе причина без URL и содержимого ответа."""
    data = urllib.parse.urlencode({'chat_id': chat, 'text': message}).encode('utf-8')
    url = f'https://api.telegram.org/bot{token}/sendMessage'
    try:
        with urllib.request.urlopen(url, data=data, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        return f'HTTP {error.code}'
    except urllib.error.URLError as error:
        return f'сетевая ошибка ({type(error.reason).__name__})'
    except Exception as error:
        return f'ошибка запроса или ответа ({type(error).__name__})'

    if not isinstance(payload, dict):
        return 'неожиданный ответ Telegram'
    if payload.get('ok') is True:
        return None
    code = payload.get('error_code')
    return f'ошибка Telegram {code}' if type(code) is int else 'ошибка Telegram'


def main():
    # stdout раннера = cp1252 -> кириллица в print() роняет процесс (UnicodeEncodeError).
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding='utf-8')
        except Exception:
            pass

    kind = sys.argv[1] if len(sys.argv) > 1 else 'summary'
    tok = os.environ.get('TG_BOT_TOKEN', '').strip()
    chat = os.environ.get('TG_CHAT_ID', '').strip()
    test = os.environ.get('NOTIFY_TEST') == 'true'
    summary_error = None
    try:
        path = os.environ.get('SR_CLOUD_SUMMARY') or 'state/cloud_summary.json'
        with open(path, encoding='utf-8') as fh:
            s = json.load(fh)
            if not isinstance(s, dict):
                raise ValueError('invalid summary')
    except (OSError, ValueError) as exc:
        s = {'changed': [], 'manual': []}
        if os.environ.get('SR_CLOUD_SUMMARY') and not test:
            summary_error = {'name': '—', 'stage': 'сводка прогона',
                             'error': f'нет данных текущего запуска ({type(exc).__name__})'}

    if kind == 'manual':
        units = ['redux_base_installer'] if test else s.get('manual', [])
        if not units:
            print('Тяжёлых юнитов к обновлению нет — не шлём.')
            return 0
        msg = ('🛰 SR Mods: тяжёлый юнит обновился на GDrive и требует ЛОКАЛЬНОГО прогона:\n'
               + ', '.join(units)
               + '\n\nЗапусти update_base.bat в репозитории и дождись завершения.')
    else:  # summary
        if test:
            s = {**s, 'changed': ['redux_fixes', 'universe_fixes_130325']}
        failures = read_failures('state/failures.log')
        if summary_error:
            failures.append(summary_error)
        msg = summary_text(s, failures, failed_steps(os.environ.get('STEP_OUTCOMES')),
                           os.environ.get('JOB_STATUS', ''), truncate=False)
        if not msg:
            print('Изменений и ошибок нет — итог не шлём.')
            return 0
        units = s.get('changed', [])

    if not tok or not chat:
        print('TG_BOT_TOKEN/TG_CHAT_ID не заданы — уведомление не доставлено')
        return 1
    primary_error = send_report(tok, chat, msg)
    if primary_error:
        print(f'Telegram НЕ доставлено [{kind}]: {primary_error}')
    else:
        print(f'Telegram доставлено [{kind}]:', ', '.join(units) or msg.splitlines()[0])

    extra_token = os.environ.get('TG_EXTRA_BOT_TOKEN', '').strip() or tok
    extra_ids = os.environ.get('TG_EXTRA_CHAT_IDS', '').split(',')
    extra_chats = dict.fromkeys(value.strip() for value in extra_ids)
    for number, extra_chat in enumerate(filter(None, extra_chats), 1):
        error = send_report(extra_token, extra_chat, msg)
        if error:
            print(f'Telegram НЕ доставлено [{kind}, дополнительный получатель {number}]: {error}')

    return 1 if primary_error else 0


if __name__ == '__main__':
    sys.exit(main())
