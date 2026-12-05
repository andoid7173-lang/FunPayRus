"""Private Telegram interface with owner/admin/viewer access boundaries."""
from datetime import datetime, timezone
import os
import re

from bot import __version__
from bot.diagnostics import demo_screen, report, setup_summary
from bot.funpay_probe import status_from_environment
from bot.settings import SettingsError
from bot.orders import OrderMonitorError, order_button
from bot.stock import StockError, StockStore
from bot.order_audit import AuditStore, AuditError
from bot.operator import OperatorError, OperatorStore
from bot.mail_events import MailEventError, MailEventStore
from bot.mail_service import MailService, MailServiceError, ALERT_TEMPLATE
from bot.mail_auth import MailAuthError, connected as mail_connected

_ID = re.compile(r'^[1-9][0-9]{0,18}$')


def role_for(user_id, owner_id, settings=None):
    if settings is not None:
        return settings.role(user_id)
    return 'owner' if type(user_id) is int and user_id == owner_id else None


def allowed(message, admin_id, settings=None):
    user = message.get('from') or {}
    chat = message.get('chat') or {}
    uid = user.get('id')
    return (role_for(uid, admin_id, settings) is not None and
            chat.get('type') == 'private' and chat.get('id') == uid)


def menu(role='owner'):
    rows = [
        [{'text': '📊 Статус', 'callback_data': 'm:status'},
         {'text': '🩺 Диагностика', 'callback_data': 'm:diagnostics'}],
        [{'text': '🔑 FunPay (тест)', 'callback_data': 'm:funpay'},
         {'text': '🎭 Демо', 'callback_data': 'm:demo'}],
        [{'text': '🔔 Уведомления', 'callback_data': 'm:notifications'},
         {'text': '🧭 Настройка', 'callback_data': 'm:setup'}],
    ]
    if role in ('owner', 'admin'):
        rows.append([{'text': '📦 Заказы (тест)', 'callback_data': 'm:orders'},
                     {'text': '🗂 Очередь проверки', 'callback_data': 'm:queue'}])
    if role == 'owner':
        rows.append([{'text': '📚 Склад', 'callback_data': 'm:stock'},
                     {'text': '📈 Сводка', 'callback_data': 'm:stats'}])
        rows.append([{'text': '🔔 Остатки', 'callback_data': 'm:lowstock'},
                     {'text': '✉️ Платформы', 'callback_data': 'm:platforms'}])
        rows.append([{'text': '👥 Администраторы', 'callback_data': 'm:admins'},
                     {'text': '🧩 Плагины', 'callback_data': 'm:plugins'}])
    rows.append([{'text': '🏓 Связь', 'callback_data': 'm:ping'},
                 {'text': '🏠 Главная', 'callback_data': 'm:home'}])
    return {'inline_keyboard': rows}


def alerts_menu(settings, user_id):
    active = bool(settings and settings.startup_enabled(user_id))
    rows = [[{'text': ('✅ ' if active else '⚪ ') + 'Уведомлять о запуске бота',
              'callback_data': 'a:startup'}]]
    if settings and settings.role(user_id) in ('owner', 'admin'):
        orders = settings.order_alert_enabled(user_id)
        rows.append([{'text': ('✅ ' if orders else '⚪ ') + 'Новые оплаченные заказы',
                      'callback_data': 'a:orders'}])
    rows.append([{'text': '⬅️ Главное меню', 'callback_data': 'm:home'}])
    return {'inline_keyboard': rows}


def orders_menu(settings, uid, orders=None):
    rows = []
    if settings and settings.role(uid) == 'owner':
        enabled = settings.monitor_enabled()
        rows.append([{'text': ('⏹ Выключить' if enabled else '▶️ Включить') + ' мониторинг',
                      'callback_data': 'o:toggle'}])
    # Order links come only from validated IDs stored by the read-only monitor.
    if orders is not None and settings and settings.role(uid) in ('owner', 'admin'):
        try:
            _count, _last, items = orders.summary()
            for item in items[:5]:
                button = order_button(item.order_id)
                if button is not None:
                    rows.append([button])
        except OrderMonitorError:
            pass  # Keep the section usable if SQLite is temporarily unavailable.
    rows.append([{'text': '⚡ Проверить сейчас', 'callback_data': 'o:check'}])
    rows.append([{'text': '🔄 Обновить экран', 'callback_data': 'm:orders'}])
    rows.append([{'text': '⬅️ Назад', 'callback_data': 'm:home'}])
    return {'inline_keyboard': rows}


def orders_screen(settings, orders):
    if not settings or orders is None:
        return '📦 Хранилище заказов не настроено.'
    enabled = settings.monitor_enabled()
    result = ['📦 Заказы FunPay — тест только на чтение',
              'Мониторинг: ' + ('✅ включён' if enabled else '⏸ выключен'),
              'Первый успешный опрос сохраняет историю без уведомлений.',
              'Опрос: примерно каждые 30 секунд, только первая страница продаж.']
    if orders.last_error:
        result.append('⚠️ Последняя ошибка: ' + orders.last_error)
    try:
        count, last, items = orders.summary()
        result.append(f'Сохранено заказов: {count}')
        result.append('Последняя проверка: ' +
                      (datetime.fromtimestamp(last, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
                       if last else 'ещё не проводилась'))
        for order in items[:5]:
            result.append(f'#{order.order_id}: {order.status} — {order.description[:65]}')
    except OrderMonitorError:
        result.append('⚠️ Не удалось прочитать историю заказов.')
    try:
        pending, _, _ = orders.review_counts()
        result.append(f'Ручная проверка: {pending} в очереди; см. /queue.')
    except OrderMonitorError:
        result.append('Очередь проверки временно недоступна.')
    result.append('Для владельца: /orders on или /orders off.\n'
                  'Уведомления включаются отдельно в 🔔 Уведомления.\n'
                  'Никаких сообщений покупателям и автовыдачи.')
    return '\n'.join(result)[:3800]


def review_screen(settings, orders):
    if settings is None or orders is None:
        return 'Очередь проверки недоступна.'
    try:
        pending, done, blocked = orders.review_counts()
        items = orders.pending_reviews(limit=7)
    except OrderMonitorError:
        return 'Не удалось прочитать очередь. Проверь /diagnostics и журнал VPS.'
    lines = ['🗂 Очередь ручной проверки',
             f'Ожидают: {pending} · Отмечены: {done} · Заблокированы: {blocked}',
             'HTML-статус FunPay НЕ подтверждает получение оплаты.']
    if items:
        for item in items:
            lines.append(f'#{item.order_id} · {item.description[:65] or "Без описания"}')
    else:
        lines.append('Активных заявок нет.')
    lines.extend(['', '1. Открой заказ на официальном сайте FunPay.',
                  '2. Проверь оплату, условия заказа и отсутствие возврата.',
                  '3. Самостоятельно выполни заказ.',
                  '4. После исполнения: /queue done НОМЕР_ЗАКАЗА',
                  'Команда только сохраняет отметку в SQLite.',
                  'Сообщений или товаров покупателю бот НЕ отправляет.'])
    return '\n'.join(lines)[:3800]


def review_menu(settings, uid, orders):
    rows = []
    if settings and settings.role(uid) in ('owner', 'admin') and orders is not None:
        try:
            for order in orders.pending_reviews(limit=5):
                button = order_button(order.order_id)
                if button:
                    rows.append([button])
        except OrderMonitorError:
            pass
    rows.append([{'text': '📦 Все заказы', 'callback_data': 'm:orders'}])
    rows.append([{'text': '🏠 Главное меню', 'callback_data': 'm:home'}])
    return {'inline_keyboard': rows}


def stock_screen(orders):
    if orders is None:
        return 'Склад недоступен.'
    try:
        stock = StockStore(orders.filename)
        data = stock.summary()
    except StockError:
        return 'Ошибка локального склада. Проверь /diagnostics.'
    lines = ['📚 Локальный склад цифровых товаров (только учёт)']
    for sku, states in sorted(data.items())[:30]:
        lines.append(f'{sku}: доступно {states["available"]}, резерв {states["reserved"]}, '
                     f'выдано {states["issued"]}, списано {states["void"]}')
    if not data:
        lines.append('Склад пуст. Добавь товары через SSH; не в Telegram.')
    lines.extend(['', '/stock reserve ID SKU — зарезервировать код после ручной проверки оплаты',
                  '/stock issue ID — отметить самостоятельную выдачу покупателю',
                  '/stock void ID — окончательно списать резерв',
                  '/verify ID — отметить проверку оплаты на FunPay',
                  '/audit ID — последние события заказа без секретов',
                  'Код товара бот никогда не показывает в Telegram.',
                  'SSH: sudo -u funpayrus python3 -m bot.stock_cli add SKU'])
    return '\n'.join(lines)[:3800]



def platform_screen(orders):
    """Only safe aggregate metadata; no emails, subjects or login codes."""
    if orders is None:
        return 'Центр платформ недоступен.'
    try:
        total, rows = MailEventStore(orders.filename).summary()
    except MailEventError:
        return 'Центр платформ: не удалось прочитать журнал.'
    lines = ['✉️ Центр уведомлений платформ — подготовлен',
             'Outlook: /mailstatus (необязательное подключение на своём VPS).',
             'Gmail и другие почтовые провайдеры: пока НЕ подключены.',
             'Нужны отдельные OAuth-адаптеры с правами только на метаданные.',
             f'Сохранено безопасных событий: {total}']
    for provider, platform, kind, count in rows[:10]:
        lines.append(f'{platform} / {provider}: {kind} × {count}')
    lines.extend(['', 'Steam Guard-коды, пароли, токены и тексты писем здесь не хранятся.',
                  'Без собственного OAuth и /mailalerts on почта не проверяется.',
                  'Действий со Steam и другими аккаунтами нет.'])
    return '\n'.join(lines)[:3500]


def stats_screen(orders):
    if orders is None:
        return 'Сводка недоступна.'
    try:
        data = OperatorStore(orders.filename).stats()
    except OperatorError:
        return 'Не удалось составить локальную сводку.'
    last = data['last_poll']
    timestamp = (datetime.fromtimestamp(last, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
                 if last else 'ещё не было')
    return ('📈 Сводка локальных наблюдений\n'
            f'Заказы: paid={data["orders"].get("paid", 0)}, '
            f'closed={data["orders"].get("closed", 0)}, '
            f'refunded={data["orders"].get("refunded", 0)}\n'
            f'Проверка: ожидают={data["reviews"].get("pending", 0)}, '
            f'выполнено={data["reviews"].get("done", 0)}, '
            f'заблокировано={data["reviews"].get("blocked", 0)}\n'
            f'Склад: доступно={data["stock"].get("available", 0)}, '
            f'резерв={data["stock"].get("reserved", 0)}, '
            f'выдано={data["stock"].get("issued", 0)}\n'
            f'Непереданных Telegram-уведомлений: {data["undelivered_alerts"]}\n'
            f'Локальных заметок: {data["notes"]}\n'
            f'Последний опрос: {timestamp}\n\n'
            'Это НЕ отчёт о продажах или доходе: статус paid получен из HTML.')


def lowstock_screen(orders):
    if orders is None:
        return 'Контроль остатков недоступен.'
    try:
        rows = OperatorStore(orders.filename).low_stock()
    except OperatorError:
        return 'Не удалось прочитать остатки.'
    if not rows:
        return ('🔔 Порог остатков: сейчас нет товаров ниже порога.\n'
                'По умолчанию порог — 3; /lowstock set SKU ЧИСЛО меняет его.')
    lines = ['🔔 Товары с низким остатком (или на границе порога):']
    for sku, available, threshold in rows[:30]:
        lines.append(f'{sku}: {available} шт. (порог ≤ {threshold})')
    lines.append('Изменить порог: /lowstock set SKU ЧИСЛО')
    return '\n'.join(lines)[:3500]


def plugin_menu(plugins):
    rows = [[{'text': ('✅ ' if enabled else '⚪ ') + info.name,
              'callback_data': 'p:toggle:' + info.command}]
            for info, enabled in plugins.list_all_plugins()[:20]]
    rows.append([{'text': '⬅️ Назад', 'callback_data': 'm:home'}])
    return {'inline_keyboard': rows}


def plugins_text(plugins):
    items = plugins.list_all_plugins()
    if not items:
        return '🧩 Плагинов пока нет.'
    return ('🧩 Мои плагины:\n\n' + '\n'.join(
        ('✅ ' if enabled else '⚪ ') + info.name + ' — /' + info.command
        for info, enabled in items) + '\n\nНажми кнопку, чтобы переключить плагин.')


def admins_text(settings):
    if settings is None:
        return 'Управление пользователями сейчас недоступно.'
    lines = [f'• {uid}: {role}' for uid, role in settings.list_admins()]
    return ('👥 Доступ к FunPay Rust\n\n' + '\n'.join(lines) + '\n\n'
            'Добавить: /addadmin 123456789 viewer\n'
            'Роль admin: /addadmin 123456789 admin\n'
            'Удалить: /removeadmin 123456789\n\n'
            'Только владелец меняет роли. Друг должен сам открыть бота и нажать /start.\n'
            'Админы и наблюдатели не могут управлять доступом или исполнять плагины.')


def notifications_text(settings, uid):
    active = bool(settings and settings.startup_enabled(uid))
    return ('🔔 Центр уведомлений\n\n'
            f'Уведомление о запуске бота: {"включено" if active else "выключено"}\n'
            f'Уведомления о заказах: {"включены" if settings and settings.order_alert_enabled(uid) else "выключены"}.\n'
            'Внешняя проверка доступности VPS: ещё не подключена.\n\n'
            'Настройки применяются сразу, без перезапуска.')


def _add_admin(args, settings):
    parts = args.split()
    if len(parts) not in (1, 2) or not _ID.fullmatch(parts[0]):
        return 'Используй: /addadmin <Telegram ID> [viewer|admin]'
    role = parts[1] if len(parts) == 2 else 'viewer'
    if role not in ('admin', 'viewer'):
        return 'Роль должна быть viewer или admin.'
    try:
        ok = settings.add(int(parts[0]), role)
    except SettingsError:
        return '❌ Не удалось безопасно сохранить настройки.'
    return ('✅ Доступ настроен. Попроси пользователя открыть бота и нажать /start.'
            if ok else '❌ Нельзя добавить пользователя. Проверь ID и лимит (5).')


def _remove_admin(args, settings):
    if not _ID.fullmatch(args.strip()):
        return 'Используй: /removeadmin <Telegram ID>'
    try:
        ok = settings.remove(int(args.strip()))
    except SettingsError:
        return '❌ Не удалось безопасно сохранить настройки.'
    return '✅ Доступ отозван.' if ok else '❌ Пользователь не найден или владелец.'


def reply_for(message, admin_id, plugins, started_at,
              funpay_status=status_from_environment, settings=None, orders=None, poll_now=None):
    if not allowed(message, admin_id, settings):
        return None
    text = message.get('text')
    if not isinstance(text, str) or not text.strip().startswith('/'):
        return None
    parts = text.strip().split(maxsplit=1)
    command = parts[0][1:].split('@')[0].lower()
    args = parts[1] if len(parts) == 2 else ''
    uid = message['from']['id']
    role = role_for(uid, admin_id, settings)

    if command in ('start', 'help', 'menu'):
        return (f'🐱 FunPay Rust v{__version__}\n\n'
                f'Твоя роль: {role}\n\n'
                '/status — состояние\n/diagnostics — диагностика VPS\n'
                '/notifications — центр уведомлений\n/demo — демо-режим\n'
                '/setup — мастер настройки\n/funpay — тест соединения\n'
                + ('/orders — мониторинг продаж (только чтение)\n'
                   '/queue — ручная проверка и учёт выполнения\n' if role in ('owner', 'admin') else '')
                + ('/stock — склад и резервирование кодов\n'
                   '/verify — ручная проверка оплаты\n'
                   '/audit — журнал действий\n'
                   '/stats — сводка локальных наблюдений\n'
                   '/lowstock — контроль остатков\n'
                   '/platforms — центр платформ\n'
                   '/mailstatus — безопасный статус Outlook\n'
                   '/mailalerts on|off — мониторинг почты\n'
                   '/mailconnect — инструкция OAuth на VPS\n'
                   '/note — заметка по заказу\n' if role == 'owner' else '')
                + ('/admins — управление доступом\n/plugins — плагины\n' if role == 'owner' else '')
                + '\n⚠️ Автовыдача и отправка сообщений покупателям отключены.')
    if command == 'status':
        seconds = max(0, int((datetime.now(timezone.utc) - started_at).total_seconds()))
        return (f'✅ FunPay Rust v{__version__} работает\n'
                f'⏱ Время работы: {seconds // 60} мин.\n'
                f'👤 Роль: {role}\n'
                f'🧩 Активных плагинов: {len(plugins.commands)}')
    if command == 'ping':
        return '🏓 Pong! Бот на связи.'
    if command == 'diagnostics':
        return report(plugins, settings)
    if command == 'setup':
        return setup_summary(settings)
    if command == 'demo':
        return demo_screen()
    if command == 'notifications':
        return notifications_text(settings, uid)
    if command == 'funpay':
        return funpay_status() if role in ('owner', 'admin') else '🔒 Проверка FunPay доступна администраторам.'
    if command == 'testalert':
        if role not in ('owner', 'admin'):
            return '🔒 Тест доступен только администраторам.'
        return ('🧪 ТЕСТ УВЕДОМЛЕНИЯ FunPay Rust\\n\\n'
                'Это проверка доставки в Telegram. Реальной покупки нет, '
                'к FunPay запрос не отправлялся.')
    if command == 'findorder':
        if role not in ('owner', 'admin'):
            return '🔒 Поиск заказов доступен только администраторам.'
        if not 1 <= len(args.strip()) <= 80:
            return 'Используй: /findorder <номер заказа, покупатель или товар>'
        try:
            matches = orders.find(args.strip()) if orders else []
        except OrderMonitorError:
            return '⚠️ Поиск временно недоступен.'
        if not matches:
            return '🔎 Совпадений в сохранённой истории нет. Это не поиск на сервере FunPay.'
        return ('🔎 Результаты поиска (локальная история):\\n\\n'
                + '\\n\\n'.join(
                    f'#{x.order_id}: {x.status} — {x.description[:70]}'
                    for x in matches))
    if command in ('mailstatus', 'mailalerts', 'mailconnect', 'maildisconnect', 'mailtest'):
        if role != 'owner':
            return '🔒 Почтой может управлять только владелец.'
        if orders is None:
            return 'Локальная база пока недоступна.'
        client_id = os.environ.get('MAIL_CLIENT_ID', '').strip()
        if command == 'mailconnect':
            return ('Подключение Outlook выполняется владельцем ТОЛЬКО в SSH-терминале VPS.\n'
                    'cd /opt/funpayrus\n'
                    'sudo -u funpayrus /opt/funpayrus/.venv/bin/python -m bot.mail_auth connect\n'
                    'Не отправляй OAuth-код или токены в Telegram. '
                    'После авторизации: /mailalerts on.')
        if command == 'mailtest':
            return ('ТЕСТ: Steam — обнаружено уведомление в Outlook. '
                    'Проверяй события самостоятельно. Реальной проверки почты не было.')
        if not client_id:
            return 'Outlook не настроен. Сначала прочитай README и запусти setup_outlook.sh на VPS.'
        try:
            monitor = MailService(orders.filename)
            if command == 'mailstatus':
                state = monitor.status()
                try:
                    cache_present = mail_connected(client_id)
                except MailAuthError:
                    cache_present = False
                return ('✉️ Outlook\n'
                        + ('Кэш авторизации существует.' if cache_present else 'Авторизация не настроена.')
                        + '\nМониторинг: ' + ('включён' if state['enabled'] else 'выключен')
                        + f'\nОчередь уведомлений: {state["pending"]}'
                        + '\nНе показывает email, токены, темы или коды.')
            if command == 'maildisconnect':
                monitor.disable()
                return ('Мониторинг отключён. Для удаления локальных OAuth-токенов '
                        'выполни в SSH:\n'
                        'sudo -u funpayrus /opt/funpayrus/.venv/bin/python '
                        '-m bot.mail_auth disconnect\n'
                        'Затем отзови согласие приложения в настройках Microsoft.')
            if command == 'mailalerts':
                if args.strip() == 'on':
                    try:
                        if not mail_connected(client_id):
                            return 'Сначала авторизуй Outlook через SSH: /mailconnect.'
                    except MailAuthError:
                        return 'Не удаётся прочитать OAuth-кэш. Проверь настройки на VPS.'
                    monitor.enable()
                    return 'Мониторинг Outlook включён. Содержимое писем и коды не читаются.'
                if args.strip() == 'off':
                    monitor.disable()
                    return 'Мониторинг Outlook отключён; ожидавшие уведомления сброшены.'
                return 'Используй /mailalerts on или /mailalerts off.'
        except (MailServiceError, OSError):
            return 'Центр почты не настроен или его данные недоступны.'
    if command in ('stats', 'lowstock', 'platforms', 'note'):
        if role != 'owner':
            return '🔒 Только владелец может использовать эту команду.'
        if orders is None:
            return 'Хранилище не настроено.'
        if command == 'stats':
            return stats_screen(orders)
        if command == 'platforms':
            return platform_screen(orders)
        if command == 'lowstock':
            parts = args.strip().split()
            if parts:
                if len(parts) != 3 or parts[0] != 'set' or not parts[2].isascii() or not parts[2].isdecimal():
                    return 'Используй: /lowstock или /lowstock set SKU ЧИСЛО'
                try:
                    outcome = OperatorStore(orders.filename).set_threshold(
                        parts[1], int(parts[2]))
                except OperatorError:
                    return 'Не удалось сохранить порог остатков.'
                return {'saved': 'Порог обновлён.\n', 'missing': 'Товар не найден.\n',
                        'invalid': 'Неверный SKU или порог.\n'}[outcome] + lowstock_screen(orders)
            return lowstock_screen(orders)
        if command == 'note':
            pieces = args.strip().split(maxsplit=2)
            if not pieces:
                return ('Заметки только для владельца. /note ID — посмотреть; '
                        '/note ID текст — сохранить; /note clear ID — удалить.\n'
                        'Не записывай сюда пароли, ключи, email или Steam Guard-коды.')
            try:
                db = OperatorStore(orders.filename)
                if len(pieces) == 2 and pieces[0] == 'clear':
                    return {'cleared': 'Заметка удалена.', 'missing': 'Заметка не найдена.',
                            'invalid': 'Некорректный номер заказа.'}[db.clear_note(pieces[1])]
                if len(pieces) == 1:
                    note = db.note(pieces[0])
                    return ('Заметка: ' + note) if note else 'Заметка не найдена.'
                if len(pieces) >= 2:
                    value = args.strip().split(maxsplit=1)[1]
                    if value.lower().startswith('clear '):
                        return 'Используй /note clear ID для удаления.'
                    outcome = db.set_note(pieces[0], value, uid)
                    return {'saved': 'Заметка сохранена только в локальной базе.',
                            'missing': 'Заказ не найден в локальной истории.',
                            'invalid': 'Неверный номер заказа или текст заметки.'}[outcome]
            except OperatorError:
                return 'Ошибка сохранения заметки.'
    if command in ('verify', 'audit'):
        if role != 'owner':
            return '🔒 Только владелец подтверждает оплату и читает аудит.'
        if orders is None:
            return 'Хранилище заказов недоступно.'
        parts = args.strip().split()
        if len(parts) != 1:
            return ('Используй: /verify НОМЕР_ЗАКАЗА'
                    if command == 'verify' else 'Используй: /audit НОМЕР_ЗАКАЗА')
        try:
            audit = AuditStore(orders.filename)
            if command == 'verify':
                outcome = audit.verify(parts[0], uid)
                return {
                    'verified': 'Проверка зафиксирована. Это твоё ручное подтверждение, '
                                'а не независимое доказательство оплаты. '
                                'Теперь можно /stock reserve ID SKU.',
                    'already': 'Этот заказ уже отмечен проверенным.',
                    'blocked': 'Заказ не ожидает проверку или статус изменился.',
                    'missing': 'Заказ не найден в очереди.',
                    'invalid': 'Некорректный номер заказа.'
                }[outcome]
            history = audit.history(parts[0])
            if not history:
                return 'Событий по заказу нет.'
            names = {
                'verified': 'Ручная проверка',
                'verification_revoked': 'Проверка отозвана: смена статуса',
                'reserved': 'Резервирование товара',
                'issued': 'Отметка ручной выдачи',
                'void': 'Резерв списан',
                'manual_done': 'Отметка завершения без склада',
            }
            result = ['Журнал заказа #' + parts[0], 'Без цифровых кодов и личных данных:']
            for action, actor, timestamp in history:
                result.append(str(timestamp) + ': ' + names.get(action, 'Событие') +
                              ((' · оператор ' + str(actor)) if actor else ''))
            return '\n'.join(result)[:3700]
        except AuditError:
            return 'Не удалось прочитать журнал действий. Проверь базу на VPS.'
    if command == 'stock':
        if role != 'owner':
            return '🔒 Только владелец управляет складом.'
        if orders is None:
            return 'Склад недоступен.'
        pieces = args.strip().split()
        if not pieces:
            return stock_screen(orders)
        try:
            stock = StockStore(orders.filename)
            if len(pieces) == 3 and pieces[0] == 'reserve':
                outcome = stock.reserve(pieces[1], pieces[2])
                msgs = {
                    'reserved': 'Код зарезервирован на VPS. В Telegram он не выводится. '
                                'Проверь заказ и получи код в SSH: '
                                'sudo -u funpayrus python3 -m bot.stock_cli show ID',
                    'already': 'Этот заказ уже зарезервирован; повторной выдачи нет.',
                    'conflict': 'Заказ уже связан с другим SKU.',
                    'missing': 'Нет заказа в очереди проверки.',
                    'blocked': 'Заказ заблокирован или не имеет статуса paid.',
                    'unverified': 'Сначала проверь оплату на FunPay и отметь /verify ID.',
                    'empty': 'На складе нет доступных кодов для этого SKU.',
                    'invalid': 'Некорректный номер заказа или SKU.'
                }
                return msgs.get(outcome, 'Неизвестное состояние.') + '\n' + stock_screen(orders)
            if len(pieces) == 2 and pieces[0] == 'issue':
                outcome = stock.complete(pieces[1], uid)
                return {
                    'done': 'Выдача отмечена в локальной базе. Покупателю ничего не отправлено.',
                    'already': 'Товар уже отмечен выданным.',
                    'missing': 'Резерв для заказа не найден.',
                    'blocked': 'Статус изменён или обработка запрещена.',
                    'invalid': 'Некорректный номер заказа.'
                }[outcome]
            if len(pieces) == 2 and pieces[0] == 'void':
                outcome = stock.void(pieces[1])
                return {
                    'void': 'Резерв списан. Код больше не попадёт в другие заказы.',
                    'already': 'Резерв уже списан.',
                    'missing': 'Резерв не найден.',
                    'blocked': 'Списать можно только резерв, не выданный товар.',
                    'invalid': 'Некорректный номер заказа.'
                }[outcome]
        except StockError:
            return 'Не удалось безопасно прочитать или изменить склад.'
        return 'Используй: /stock | /stock reserve ID SKU | /stock issue ID | /stock void ID'
    if command == 'queue':
        if role not in ('owner', 'admin'):
            return '🔒 Очередь доступна только администраторам.'
        parts = args.strip().split()
        if parts:
            if len(parts) != 2 or parts[0] != 'done':
                return 'Используй: /queue или /queue done НОМЕР_ЗАКАЗА'
            if role != 'owner':
                return '🔒 Только владелец отмечает выполненные заказы.'
            if orders is None:
                return 'Очередь проверки не настроена.'
            try:
                state = orders.mark_reviewed(parts[1], uid)
            except OrderMonitorError:
                return 'Не удалось сохранить отметку. Проверь журнал VPS.'
            if state == 'updated':
                return ('✅ Заказ отмечен как обработанный ТОЛЬКО в локальной базе.\n'
                        'Это НЕ отправка товара покупателю.\n\n'
                        + review_screen(settings, orders))
            if state == 'done':
                return 'Заказ уже отмечен как обработанный; повтор не требуется.'
            if state == 'reserved':
                return 'Для заказа зарезервирован товар. После ручной передачи используй /stock issue ID.'
            if state == 'blocked':
                return 'Обработка заблокирована: заказ изменил статус или уже отменён.'
            return 'Заказ не найден в очереди или номер некорректен.'
        return review_screen(settings, orders)
    if command == 'orders':
        if role not in ('owner', 'admin'):
            return '🔒 Заказы доступны только администраторам.'
        if args.strip() == 'now':
            if settings is None or not settings.monitor_enabled():
                return '⚠️ Сначала включи мониторинг: /orders on'
            if poll_now is None:
                return '⚠️ Ручная проверка недоступна в этом режиме.'
            poll_now()
        elif args.strip() in ('on', 'off'):
            if role != 'owner' or settings is None:
                return '🔒 Только владелец включает мониторинг.'
            try:
                settings.set_monitor(args.strip() == 'on')
            except SettingsError:
                return '❌ Не удалось сохранить режим мониторинга.'
        elif args.strip():
            return 'Используй: /orders [on|off|now]'
        return orders_screen(settings, orders)
    if command == 'admins':
        return admins_text(settings) if role == 'owner' else '🔒 Только владелец управляет доступом.'
    if command == 'addadmin':
        return _add_admin(args, settings) if role == 'owner' and settings else '🔒 Только владелец управляет доступом.'
    if command == 'removeadmin':
        return _remove_admin(args, settings) if role == 'owner' and settings else '🔒 Только владелец управляет доступом.'
    if command == 'plugins':
        return plugins_text(plugins) if role == 'owner' else '🔒 Доступ к плагинам ограничен владельцем.'
    return plugins.execute(command, args) if role == 'owner' else None


def keyboard_for_command(text, plugins, settings=None, user_id=None, owner_id=None, orders=None):
    command = text.strip().split(maxsplit=1)[0].split('@')[0].lower() if text and text.strip() else ''
    if command == '/plugins' and role_for(user_id, owner_id, settings) == 'owner':
        return plugin_menu(plugins)
    if command == '/notifications':
        return alerts_menu(settings, user_id)
    if command == '/orders':
        return orders_menu(settings, user_id, orders)
    if command == '/queue':
        return review_menu(settings, user_id, orders)
    if command == '/stock':
        return {'inline_keyboard': [[{'text': '🗂 Очередь', 'callback_data': 'm:queue'}],
                                    [{'text': '🏠 Главное меню', 'callback_data': 'm:home'}]]}
    if command == '/findorder' and orders and settings and settings.role(user_id) in ('owner', 'admin'):
        return {'inline_keyboard': [[b] for b in (
            order_button(o.order_id) for o in orders.find(text.partition(' ')[2])
        ) if b] + [[{'text': '⬅️ Назад', 'callback_data': 'm:orders'}]]}
    if command in ('/stats', '/lowstock', '/platforms', '/mailstatus', '/mailalerts', '/mailconnect'):
        return {'inline_keyboard': [[{'text': '🏠 Главное меню', 'callback_data': 'm:home'}]]}
    return menu(role_for(user_id, owner_id, settings))


def callback_for(callback, admin_id, plugins, started_at,
                 funpay_status=status_from_environment, settings=None, orders=None, poll_now=None):
    check = {'from': callback.get('from'), 'chat': (callback.get('message') or {}).get('chat')}
    if not allowed(check, admin_id, settings):
        return None
    uid = check['from']['id']
    role = role_for(uid, admin_id, settings)
    data = callback.get('data')
    sections = {'m:home': '/start', 'm:help': '/start', 'm:status': '/status',
                'm:ping': '/ping', 'm:funpay': '/funpay',
                'm:plugins': '/plugins', 'm:diagnostics': '/diagnostics',
                'm:setup': '/setup', 'm:demo': '/demo',
                'm:notifications': '/notifications', 'm:admins': '/admins',
                'm:orders': '/orders', 'm:queue': '/queue', 'm:stock': '/stock',
                 'm:stats': '/stats', 'm:lowstock': '/lowstock',
                 'm:platforms': '/platforms'}
    if data in sections:
        command = sections[data]
        output = reply_for({**check, 'text': command}, admin_id, plugins, started_at,
                           funpay_status=funpay_status, settings=settings, orders=orders, poll_now=poll_now)
        return output, keyboard_for_command(command, plugins, settings, uid, admin_id, orders)
    if data == 'o:check':
        if role not in ('owner', 'admin') or settings is None:
            return '🔒 Проверка доступна администраторам.', menu(role)
        if not settings.monitor_enabled():
            return '⚠️ Сначала включи мониторинг.', orders_menu(settings, uid, orders)
        if poll_now is not None:
            poll_now()
        return orders_screen(settings, orders), orders_menu(settings, uid, orders)
    if data == 'o:toggle':
        if role != 'owner' or settings is None:
            return '🔒 Только владелец включает мониторинг.', menu(role)
        try:
            settings.set_monitor(not settings.monitor_enabled())
        except SettingsError:
            return '❌ Не удалось сохранить режим мониторинга.', orders_menu(settings, uid, orders)
        return orders_screen(settings, orders), orders_menu(settings, uid, orders)
    if data == 'a:orders':
        if role not in ('owner', 'admin') or settings is None:
            return '🔒 Уведомления о заказах недоступны.', menu(role)
        try:
            settings.toggle_order_alert(uid)
        except SettingsError:
            return '❌ Не удалось сохранить уведомления.', alerts_menu(settings, uid)
        return notifications_text(settings, uid), alerts_menu(settings, uid)
    if data == 'a:startup':
        try:
            if not settings or not settings.toggle_startup(uid):
                return '❌ Не удалось изменить настройки.', alerts_menu(settings, uid)
        except SettingsError:
            return '❌ Не удалось сохранить настройки.', alerts_menu(settings, uid)
        return notifications_text(settings, uid), alerts_menu(settings, uid)
    if isinstance(data, str) and data.startswith('p:toggle:'):
        if role != 'owner':
            return '🔒 Только владелец управляет плагинами.', menu(role)
        command = data[len('p:toggle:'):]
        if command not in plugins.available:
            return '❌ Плагин не найден.', plugin_menu(plugins)
        if not plugins.set_enabled(command, command not in plugins.commands):
            return '❌ Не удалось сохранить состояние плагина.', plugin_menu(plugins)
        return plugins_text(plugins), plugin_menu(plugins)
    return None
