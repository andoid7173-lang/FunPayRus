"""Non-invasive local checks: never show credentials or private server paths."""
import os
from pathlib import Path
import shutil
import sys

from bot.funpay_probe import KEY_LABELS, key_status


def report(plugins, settings=None, state_dir=Path('/var/lib/funpayrus'), env=None):
    state = key_status(env)
    state_dir = Path(state_dir)
    try:
        free = shutil.disk_usage(state_dir if state_dir.exists() else '/').free // (1024 ** 3)
        disk = f'{free} ГиБ свободно'
    except OSError:
        disk = 'не удалось проверить'
    try:
        storage = 'доступно' if state_dir.is_dir() and os.access(state_dir, os.W_OK) else 'недоступно'
    except OSError:
        storage = 'недоступно'
    errors = len(getattr(plugins, 'errors', []))
    external = 'разрешены вручную' if getattr(plugins, 'allow_external', False) else 'отключены'
    return ('🩺 FunPay Rust — диагностика\n\n'
            '✅ Telegram: бот отвечает (это не внешний мониторинг)\n'
            f'🔑 FunPay: {KEY_LABELS[state]}\n'
            f'💾 Хранилище: {storage}\n'
            f'💽 Диск: {disk}\n'
            f'🐍 Python: {sys.version_info.major}.{sys.version_info.minor}\n'
            f'🧩 Плагины: {len(getattr(plugins, "commands", {}))} активных; ошибок: {errors}\n'
            f'🔒 Сторонние плагины: {external}\n\n'
            'ℹ️ systemd автоматически перезапускает службу при ошибке. '
            'Полное отключение VPS отслеживается только внешним мониторингом.')


def setup_summary(settings=None, env=None):
    state = key_status(env)
    total = len(settings.list_admins()) if settings else 1
    monitoring = settings and settings.monitor_enabled()
    return ('🧭 FunPay Rust — мастер настройки\n\n'
            '✅ Telegram: запущен\n'
            f'✅ Пользователей с доступом: {total}\n'
            f'🔑 FunPay Golden Key: {KEY_LABELS[state]}\n'
            f'📦 Мониторинг заказов: {"включён" if monitoring else "выключен (/orders on)"}\n'
            '⚪ Каталог плагинов: в разработке\n\n'
            '🔐 Чтобы настроить Golden Key, используйте только терминал VPS:\n'
            f'sudo bash /opt/funpayrus/scripts/configure_funpay.sh{" --apply" if state in ("pending", "unreadable") else ""}\n'
            'После изменения ключа скрипт перезапустит службу.\n'
            'Другие настройки ниже применяются без перезапуска.')


def demo_screen():
    return ('🎭 ДЕМОНСТРАЦИЯ — FunPay Rust\n\n'
            'Данные вымышлены. Соединения с FunPay и операций с заказами нет.\n\n'
            '📦 Пример заказа #DEMO-001 — 499 ₽\n'
            '📦 Пример заказа #DEMO-002 — 199 ₽\n'
            '💬 Пример нового сообщения покупателя\n\n'
            'Это только демонстрация интерфейса.')
